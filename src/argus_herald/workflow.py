"""Poll PyPI and move drafts through review."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

from packaging.utils import canonicalize_name

from argus_herald.config import Config
from argus_herald.feeds import FeedItem, FeedSource, read_feed
from argus_herald.http import Http, HttpError, check_url, send_json
from argus_herald.models import (
    APPROVED,
    FAILED,
    HANDED_OFF,
    KINDS,
    PENDING,
    POST_KINDS,
    PUBLISHED,
    PUBLISHING,
    REJECTED,
    Draft,
    Post,
    PublishResult,
    Release,
)
from argus_herald.notes import fetch_notes
from argus_herald.platforms import Publisher
from argus_herald.privacy import Gate, GateUnavailable, Hit, describe, load_gate
from argus_herald.pypi import fetch_release, list_versions
from argus_herald.store import Store

log = logging.getLogger(__name__)

REMINDER_AFTER = timedelta(hours=24)
REMINDER_KEY = "pending_reminder_at"
BASELINE_KEY = "baselined_at"
STALE_NOTE = "stale backlog"


class ReviewError(Exception):
    pass


class PostRefused(ReviewError):
    """The post itself can't be drafted (no text, a link that isn't public https), so trying again won't help."""


class PrivacyRefused(ReviewError):
    def __init__(self, hits: list[Hit]) -> None:
        super().__init__(describe(hits))
        self.hits = hits


def draft_fields(draft: Draft) -> dict[str, str]:
    """The text of a draft the privacy gate reads."""
    return {"title": draft.title, "body": draft.body, "link": draft.link, "reply": draft.reply}


def gate_hits(store: Store, gate: Gate, draft: Draft) -> list[Hit]:
    """Hits in this draft (text and alt text) that haven't been accepted for it."""
    fields = draft_fields(draft)
    for index, item in enumerate(store.media(draft.id), start=1):
        fields[f"alt text {index}"] = item["alt"]
    return gate.check(fields, store.accepted(draft.id))


def media_problems(store: Store, publisher: Publisher, draft: Draft) -> list[str]:
    """Why this draft's attachments can't be approved or published yet."""
    from argus_herald.media import UNSTRIPPED, MediaError, check_limits

    media = store.media(draft.id)
    problems = [f"{m['name']} needs alt text" for m in media if not m["alt"].strip()]
    problems += [
        f"{m['name']}: video metadata wasn't stripped (install ffmpeg and attach it again)"
        for m in media
        if m["removed"] == UNSTRIPPED
    ]
    problems += [f"{m['name']}: the cleaned file is missing" for m in media if not Path(m["path"]).is_file()]
    try:
        check_limits(publisher.media_limits, publisher.label, media)
    except MediaError as exc:
        problems.append(str(exc))
    return problems


def attach_media(
    store: Store,
    media_root: Path,
    draft_id: int,
    source: Path,
    alt: str,
    *,
    all_drafts: bool = False,
    name: str | None = None,
    clip_id: str | None = None,
) -> list[int]:
    """Clean a file and attach it to a draft (or every draft of its post). Returns media ids."""
    from argus_herald.media import MediaError, clean

    draft = _require_draft(store, draft_id)
    if draft.status not in (PENDING, APPROVED, FAILED):
        raise ReviewError(f"Draft {draft_id} is {draft.status}; media can't change now")
    try:
        cleaned = clean(source, media_root / "clean")
    except MediaError as exc:
        raise ReviewError(str(exc)) from exc
    targets = [draft]
    if all_drafts:
        targets = [d for d in store.list_drafts(post_key=draft.post_key) if d.status in (PENDING, APPROVED, FAILED)]
    ids = []
    for target in targets:
        ids.append(
            store.add_media(
                target.id,
                kind=cleaned.kind,
                path=str(cleaned.path),
                name=name or source.name,
                alt=alt.strip(),
                size=cleaned.bytes,
                removed=cleaned.removed,
                clip_id=clip_id,
            )
        )
        if target.status == APPROVED:  # new media needs a fresh look
            store.transition(target.id, (APPROVED,), PENDING)
    return ids


def remove_media(store: Store, media_id: int) -> bool:
    """Take an attachment off its draft. An approved draft goes back to review: the post changed."""
    item = store.media_item(media_id)
    if item is None or not store.remove_media(media_id):
        return False
    store.transition(item["draft_id"], (APPROVED,), PENDING)
    return True


def set_media_alt(store: Store, media_id: int, alt: str) -> bool:
    """Change an attachment's alt text. An approved draft goes back to review."""
    item = store.media_item(media_id)
    if item is None or not store.set_alt(media_id, alt):
        return False
    store.transition(item["draft_id"], (APPROVED,), PENDING)
    return True


def enforce_gate(store: Store, gate: Gate, draft: Draft) -> None:
    hits = gate_hits(store, gate, draft)
    if hits:
        raise PrivacyRefused(hits)


def accept_hit(store: Store, gate: Gate, draft_id: int, key: str, note: str | None) -> None:
    """Let one specific hit through for one draft. The note says why and is required."""
    draft = _require_draft(store, draft_id)
    if not (note or "").strip():
        raise ReviewError("Accepting a privacy hit needs a note saying why it is safe to publish")
    current = {hit.key for hit in gate_hits(store, gate, draft)}
    if key not in current:
        raise ReviewError(f"Draft {draft_id} has no open privacy hit {key!r}")
    store.accept_hit(draft_id, key, note.strip())


@dataclass
class PollEvent:
    kind: str
    project: str
    version: str | None = None
    detail: str = ""
    draft_ids: list[int] = field(default_factory=list)


def tracked_projects(config: Config) -> list[str]:
    ignored = {canonicalize_name(name) for name in config.ignore}
    return [name for name in config.projects if canonicalize_name(name) not in ignored]


def poll(
    config: Config,
    store: Store,
    http: Http,
    publishers: list[Publisher],
    *,
    now: datetime | None = None,
    env: Mapping[str, str] | None = None,
) -> list[PollEvent]:
    from argus_herald.mint import poll_mint  # mint builds on this module

    env = os.environ if env is None else env
    projects = tracked_projects(config)
    if not projects and not config.feeds and not config.github and not config.mint:
        raise ReviewError(
            "Nothing to watch. Add pypi.projects or sources. PyPI does not publish a per-user release feed."
        )
    events: list[PollEvent] = []
    if not publishers:
        for project in projects:
            if not store.is_baselined(project):
                events.extend(_baseline_only(store, http, project))
        events.extend(poll_feeds(config, store, http, [], draft=False))
        events.extend(poll_github(config, store, http, [], draft=False))
        events.extend(poll_mint(config, store, http, [], env, draft=False))
        if projects:
            subject = projects[0]
        elif config.feeds:
            subject = config.feeds[0].name
        elif config.mint and not config.github:
            subject = "mint"
        else:
            subject = f"github {config.github.owner}" if config.github else "herald"
        events.append(
            PollEvent(
                "error",
                subject,
                detail="No destinations are enabled, so new releases were left unseen",
            )
        )
        return events
    for project in projects:
        try:
            versions = list_versions(http, project)
        except (HttpError, OSError, ValueError) as exc:
            events.append(PollEvent("error", project, detail=str(exc)))
            continue
        if not store.is_baselined(project):
            store.baseline(project, [item.version for item in versions])
            latest = versions[-1].version if versions else None
            events.append(
                PollEvent(
                    "baseline",
                    project,
                    latest,
                    detail=_version_count(len(versions)),
                )
            )
            continue
        fresh = [item for item in versions if not store.seen(project, item.version)]
        fresh.sort(key=lambda item: item.upload_time)
        for item in fresh:
            if item.yanked:
                store.mark_seen(project, item.version)
                events.append(PollEvent("skip", project, item.version, detail="yanked"))
                continue
            try:
                if config.digest is not None:
                    events.append(_collect_release(store, http, project, item.version, item.upload_time))
                else:
                    events.append(_draft_release(store, http, publishers, project, item.version))
            except (HttpError, OSError, ValueError) as exc:
                events.append(PollEvent("error", project, item.version, detail=str(exc)))
    events.extend(poll_github(config, store, http, publishers))
    events.extend(poll_feeds(config, store, http, publishers))
    events.extend(poll_mint(config, store, http, publishers, env))
    if config.digest is not None:
        events.extend(close_digests(config, store, publishers, now=now))
    return events


def poll_github(
    config: Config,
    store: Store,
    http: Http,
    publishers: list[Publisher],
    *,
    draft: bool = True,
    env: Mapping[str, str] | None = None,
) -> list[PollEvent]:
    """GitHub Releases. The first read of a repo baselines it; later releases are collected
    (digest mode) or drafted. Prereleases are never drafted on their own."""
    from argus_herald.discover import _github_repos
    from argus_herald.github import list_releases

    source = config.github
    if source is None:
        return []
    token = ((env if env is not None else os.environ).get("GITHUB_TOKEN") or "").strip()
    events: list[PollEvent] = []
    repos = list(source.repos)
    if not repos:
        try:
            repos = [r for r in _github_repos(http, source.owner, token) if r.startswith(source.prefix)]
        except (HttpError, OSError, ValueError) as exc:
            return [PollEvent("error", f"github {source.owner}", detail=str(exc))]
    for repo in repos:
        try:
            releases = list_releases(http, source.owner, repo, token)
        except (HttpError, OSError, ValueError) as exc:
            events.append(PollEvent("error", f"{repo} (github)", detail=str(exc)))
            continue
        if not source.include_prereleases:
            releases = [r for r in releases if not r.prerelease]
        if not store.is_baselined(repo, "github"):
            store.baseline(repo, [r.version for r in releases], "github")
            events.append(
                PollEvent(
                    "baseline",
                    f"{repo} (github)",
                    releases[-1].version if releases else None,
                    detail=_version_count(len(releases)).replace("PyPI", "GitHub"),
                )
            )
            continue
        if not draft:
            continue
        for rel in releases:
            if store.seen(repo, rel.version, "github"):
                continue
            try:
                events.append(_github_release(config, store, publishers, repo, rel))
            except (HttpError, OSError, ValueError, ReviewError) as exc:
                # As in the PyPI loop: this release is reported and tried again on the next poll, and
                # the releases, repos, feeds and digests after it are still handled.
                events.append(PollEvent("error", f"{repo} (github)", rel.version, detail=str(exc)))
                continue
            store.mark_seen(repo, rel.version, "github")
    return events


def _github_release(config: Config, store: Store, publishers: list[Publisher], repo: str, rel) -> PollEvent:
    """Collect (digest mode) or draft one GitHub release; the caller marks it seen."""
    if config.digest is not None:
        added = store.add_release(
            source="github",
            project=repo,
            version=rel.version,
            released_at=rel.published_at,
            summary=rel.name,
            notes=rel.notes,
            url=rel.url,
        )
        detail = "kept for the next digest" if added else "notes added to the PyPI release"
        return PollEvent("collect", f"{repo} (github)", rel.version, detail=detail)
    if rel.prerelease:
        return PollEvent("skip", f"{repo} (github)", rel.version, detail="prerelease")
    release = Release(
        project=repo,
        version=rel.version,
        summary=rel.name,
        url=rel.url,
        author=None,
        project_urls={},
        yanked=False,
        notes=rel.notes,
    )
    ids = _drafts_for(store, publishers, release)
    detail = ", ".join(f"#{i}" for i in ids) or "drafts already existed"
    return PollEvent("draft" if ids else "skip", f"{repo} (github)", rel.version, detail=detail, draft_ids=ids)


def _drafts_for(store: Store, publishers: list[Publisher], release: Release) -> list[int]:
    """Per-release drafts, for the destinations whose audience wants this package."""
    # As in compose: every text is made before any draft is stored, so a destination that can't take the
    # release leaves no drafts behind that nobody is told about.
    shaped = []
    for publisher in publishers:
        if not publisher.wants([release.project]):
            continue
        rendered = publisher.render(release)
        publisher.validate(rendered.title, rendered.body)
        shaped.append((publisher, *publisher.shape(rendered, release.url)))
    ids: list[int] = []
    with store.transaction():
        for publisher, rendered, reply in shaped:
            draft_id, created = store.add_draft(
                project=release.project,
                version=release.version,
                platform=publisher.id,
                title=rendered.title,
                body=rendered.body,
                link=release.url,
                reply=reply,
            )
            if created:
                ids.append(draft_id)
    return ids


def _release_with_notes(http: Http, project: str, version: str):
    release = fetch_release(http, project, version)
    if release.yanked:
        return release
    try:
        notes = fetch_notes(http, release.project_urls, release.version)
    except (HttpError, OSError, ValueError):
        log.warning("Release notes for %s %s were skipped", project, version, exc_info=True)
        notes = ""
    return replace(release, notes=notes)


def _collect_release(store: Store, http: Http, project: str, version: str, uploaded: str) -> PollEvent:
    """Digest mode: record the release for its window instead of drafting it."""
    try:
        release = _release_with_notes(http, project, version)
    except (HttpError, OSError, ValueError) as exc:
        return PollEvent("error", project, version, detail=str(exc))
    if release.yanked:
        store.mark_seen(project, version)
        return PollEvent("skip", project, version, detail="yanked")
    released_at = uploaded or datetime.now(UTC).replace(microsecond=0).isoformat()
    store.add_release(
        project=project,
        version=version,
        released_at=released_at.replace("Z", "+00:00"),
        summary=release.summary,
        notes=release.notes,
        url=release.url,
    )
    store.mark_seen(project, version)
    return PollEvent("collect", project, version, detail="kept for the next digest")


def close_digests(
    config: Config, store: Store, publishers: list[Publisher], *, now: datetime | None = None
) -> list[PollEvent]:
    """Create a digest for every window that has closed and has none yet."""
    from argus_herald.digest import build_digest, closed_windows

    settings = config.digest
    if settings is None:
        return []
    now = now or datetime.now(UTC)
    done = {row["period_from"] for row in store.digests()}
    events: list[PollEvent] = []
    for window in closed_windows(settings, now):
        if window.start.isoformat() in done:
            continue
        digest_id = store.create_digest(window.start.isoformat(), window.period_to.isoformat(), window.closes_at)
        from argus_herald.drafting import configured_backend
        from argus_herald.http import HttpClient

        try:
            # Without a gate the drafts are still made (approve and publish refuse them until the gate
            # is back) but the site page isn't written; build_digest says so in its status.
            try:
                gate: Gate | None = load_gate(config.privacy)
            except GateUnavailable:
                gate = None
            backend, warning = configured_backend(config.drafting, os.environ, HttpClient())
            ids, status = build_digest(store, settings, publishers, digest_id, gate, backend)
        except Exception as exc:
            # A digest that failed to build would otherwise count as done and never be retried.
            log.warning("The digest for %s failed to build", window.start, exc_info=True)
            store.drop_digest(digest_id)
            events.append(PollEvent("error", f"digest {window.start}", str(window.period_to), detail=str(exc)))
            continue
        if warning:
            status = f"{status}; {warning}"
        events.append(
            PollEvent("digest", f"digest {window.start}", str(window.period_to), detail=status, draft_ids=ids)
        )
    return events


# Site categories that may become posts, and the draft kind each one gets.
_SITE_KINDS = {"note": "note", "release": "headline", "digest": "digest"}
# Kinds only a source may create; `compose` on the command line offers POST_KINDS.
_SOURCE_KINDS = {*_SITE_KINDS.values(), "teaser"}


def compose(store: Store, publishers: list[Publisher], post: Post, *, post_key: str | None = None) -> list[int]:
    """One pending draft per destination for a post that isn't a release. Returns new ids."""
    if post.kind not in POST_KINDS and post.kind not in _SOURCE_KINDS:
        raise ReviewError(f"Unknown post kind {post.kind!r}. Use one of: {', '.join(POST_KINDS)}")
    if not post.text.strip() and not post.link.strip():
        raise PostRefused("A post needs text, a link, or both")
    if post.link.strip():
        try:
            check_url(post.link.strip())
        except ValueError as exc:
            raise PostRefused(f"Link: {exc}") from exc
    if not publishers:
        raise ReviewError("No destinations are enabled")
    key = post_key or f"post:{uuid4().hex[:12]}"
    # Every destination's text is made before any draft is stored, and the drafts are stored
    # together: a destination that can't render the post leaves no half-made set behind.
    shaped = [(publisher, *publisher.shape(publisher.render_post(post), post.link.strip())) for publisher in publishers]
    ids: list[int] = []
    with store.transaction():
        for publisher, rendered, reply in shaped:
            draft_id, created = store.add_draft(
                kind=post.kind,
                post_key=key,
                subject=post.subject or post.title or post.text.strip().split("\n", 1)[0][:80],
                platform=publisher.id,
                title=rendered.title,
                body=rendered.body,
                link=post.link.strip(),
                reply=reply,
            )
            if created:
                ids.append(draft_id)
    return ids


def poll_feeds(
    config: Config, store: Store, http: Http, publishers: list[Publisher], *, draft: bool = True
) -> list[PollEvent]:
    """Read each feed. The first read baselines it; later new items become posts."""
    events: list[PollEvent] = []
    for feed in config.feeds:
        try:
            items = read_feed(http, feed.url)
        except (HttpError, OSError, ValueError) as exc:
            events.append(PollEvent("error", feed.name, detail=str(exc)))
            continue
        if not store.feed_baselined(feed.name):
            store.baseline_feed(feed.name, [item.id for item in items])
            events.append(PollEvent("baseline", feed.name, detail=f"{len(items)} items already in the feed"))
            continue
        if not draft:
            continue
        targets = [p for p in publishers if not feed.platforms or p.id in feed.platforms]
        for item in items:
            if store.feed_seen(feed.name, item.id):
                continue
            post = feed_post(feed, item)
            if post is None:
                store.mark_feed_seen(feed.name, item.id)
                continue
            if not targets:
                events.append(
                    PollEvent("error", feed.name, item.title, detail="no enabled destination for this source")
                )
                continue
            try:
                ids = compose(store, targets, post, post_key=f"{feed.name}:{item.id}")
            except PostRefused as exc:  # the item can't become a post: said once, not on every poll
                store.mark_feed_seen(feed.name, item.id)
                events.append(PollEvent("error", feed.name, item.title, detail=f"{exc}; not tried again"))
                continue
            except (HttpError, OSError, ValueError, ReviewError) as exc:  # this item alone; tried again next poll
                events.append(PollEvent("error", feed.name, item.title, detail=str(exc)))
                continue
            store.mark_feed_seen(feed.name, item.id)
            labels = ", ".join(f"#{i}" for i in ids) or "drafts already existed"
            events.append(PollEvent("draft", feed.name, item.title, detail=labels, draft_ids=ids))
    return events


def feed_post(feed: FeedSource, item: FeedItem) -> Post | None:
    """The post for a feed item, or None when this source skips it."""
    if feed.name == "site":
        matched = [c for c in item.categories if c in feed.categories]
        if not matched:
            return None
        kind = _SITE_KINDS.get(matched[0], feed.kind)
        text = item.title if not item.summary else f"{item.title}\n\n{item.summary}"
        return Post(kind=kind, subject=item.title, text=text, link=item.link)
    return Post(kind=feed.kind, subject=item.title, text=f"New video: {item.title}", link=item.link)


def _baseline_only(store: Store, http: Http, project: str) -> list[PollEvent]:
    if store.is_baselined(project):
        return []
    try:
        versions = list_versions(http, project)
    except (HttpError, OSError, ValueError) as exc:
        return [PollEvent("error", project, detail=str(exc))]
    store.baseline(project, [item.version for item in versions])
    return [
        PollEvent(
            "baseline",
            project,
            versions[-1].version if versions else None,
            detail=_version_count(len(versions)),
        )
    ]


def _draft_release(
    store: Store,
    http: Http,
    publishers: list[Publisher],
    project: str,
    version: str,
) -> PollEvent:
    try:
        release = fetch_release(http, project, version)
    except (HttpError, OSError, ValueError) as exc:
        return PollEvent("error", project, version, detail=str(exc))
    if release.yanked:
        store.mark_seen(project, version)
        return PollEvent("skip", project, version, detail="yanked")
    try:
        notes = fetch_notes(http, release.project_urls, release.version)
    except (HttpError, OSError, ValueError):
        log.warning("Release notes for %s %s were skipped", project, version, exc_info=True)
        notes = ""
    release = replace(release, notes=notes)
    ids = _drafts_for(store, publishers, release)
    labels = [f"#{draft_id}" for draft_id in ids]
    store.mark_seen(project, version)
    if not ids:
        return PollEvent("skip", project, version, detail="drafts already existed")
    return PollEvent("draft", project, version, detail=", ".join(labels), draft_ids=ids)


def reminder_due(last: str | None, now: datetime, interval: timedelta = REMINDER_AFTER) -> bool:
    """True when pending drafts should be raised again."""

    if not last:
        return True
    try:
        previous = datetime.fromisoformat(last)
    except ValueError:
        return True
    if previous.tzinfo is None:
        previous = previous.replace(tzinfo=UTC)
    return now - previous >= interval


def desktop_notice(drafts: list[Draft], review_url: str, *, still_waiting: bool = False) -> tuple[str, str] | None:
    """Summary and body for a desktop notification. None when there is nothing to say."""

    if not drafts:
        return None
    releases: list[str] = []
    for draft in drafts:
        label = draft.label
        if label not in releases:
            releases.append(label)
    count = len(drafts)
    if still_waiting:
        summary = "Draft still waiting" if count == 1 else f"{count} drafts still waiting"
    else:
        summary = "Draft waiting" if count == 1 else f"{count} drafts waiting"
    lines = releases[:6]
    extra = len(releases) - len(lines)
    if extra:
        lines.append(f"and {extra} more")
    if review_url:
        lines.append(review_url)
    return summary, "\n".join(lines)


def notify_review(http: Http, env: Mapping[str, str], drafts: list[Draft], *, event: str = "drafts.created") -> None:
    url = (env.get("ARGUS_HERALD_REVIEW_WEBHOOK") or "").strip()
    if not url or not drafts:
        return
    check_url(url)
    payload = {
        "event": event,
        "drafts": [
            {
                "id": draft.id,
                "kind": draft.kind,
                "subject": draft.label,
                "project": draft.project,
                "version": draft.version,
                "platform": draft.platform,
                "title": draft.title,
                "body": draft.body,
            }
            for draft in drafts
        ],
    }
    review_url = (env.get("ARGUS_HERALD_UI_URL") or "").strip()
    if review_url:
        payload["review_url"] = review_url
    status, _body = send_json(http, url, payload)
    if status not in (200, 201, 202, 204):
        raise HttpError("POST", url, status)


def rebaseline(config: Config, store: Store, http: Http, projects: list[str] | None = None) -> list[PollEvent]:
    """Mark every current version of each project as seen, without drafting.

    Same effect as the first poll, on demand and for projects already baselined.
    Records BASELINE_KEY when every project was read.
    """
    tracked = tracked_projects(config)
    if projects:
        known = {canonicalize_name(name): name for name in tracked}
        unknown = [name for name in projects if canonicalize_name(name) not in known]
        if unknown:
            raise ReviewError(f"Not tracked: {', '.join(unknown)}")
        targets = [known[canonicalize_name(name)] for name in projects]
    else:
        targets = tracked
    if not targets:
        raise ReviewError("No projects to baseline. Add pypi.projects.")
    events: list[PollEvent] = []
    started = datetime.now(UTC).replace(microsecond=0).isoformat()
    for project in targets:
        try:
            versions = list_versions(http, project)
        except (HttpError, OSError, ValueError) as exc:
            events.append(PollEvent("error", project, detail=str(exc)))
            continue
        fresh = sum(1 for item in versions if not store.seen(project, item.version))
        store.baseline(project, [item.version for item in versions])
        events.append(
            PollEvent(
                "baseline",
                project,
                versions[-1].version if versions else None,
                detail=f"{_version_count(len(versions))}, {fresh} newly marked seen",
            )
        )
    # Baselining some of the projects isn't a baseline of all of them.
    if set(targets) == set(tracked) and not any(event.kind == "error" for event in events):
        store.set_meta(BASELINE_KEY, started)
    return events


def approve(
    store: Store,
    publisher: Publisher,
    draft_id: int,
    note: str | None,
    *,
    gate: Gate,
    schedule: bool = True,
    schedules: dict | None = None,
) -> Draft:
    """Approve a draft. With a destination schedule, it also gets its next slot (schedule=False:
    leave it for Publish)."""
    draft = _require_draft(store, draft_id)
    publisher.validate(draft.title, draft.body)
    problems = media_problems(store, publisher, draft)
    if problems:
        raise ReviewError("; ".join(problems))
    enforce_gate(store, gate, draft)
    updated = store.transition(draft_id, (PENDING,), APPROVED, note=note, error=None)
    if updated is None:
        raise ReviewError(f"Draft {draft_id} is {draft.status} and cannot be approved")
    if schedule and publisher.schedule is not None:
        from argus_herald.schedule import choose, iso

        # Choosing and taking the slot is one write-locked step: two approvals at once (the UI and
        # the CLI) would otherwise both see the same slot free and both take it.
        with store.transaction(immediate=True):
            when = choose(store, updated, publisher.schedule, datetime.now(UTC), schedules or {})
            if when is not None:
                store.set_publish_at(draft_id, iso(when))
        if when is not None:
            updated = store.get(draft_id) or updated
    return updated


STALE_PUBLISH = timedelta(minutes=10)


def _stale_claim(draft: Draft) -> bool:
    """True when a publishing draft's claim is older than STALE_PUBLISH: the run that made it died."""
    try:
        claimed = datetime.fromisoformat(draft.updated_at)
    except ValueError:
        return False
    if claimed.tzinfo is None:
        claimed = claimed.replace(tzinfo=UTC)
    return datetime.now(UTC) - claimed >= STALE_PUBLISH


def _claim_check(draft: Draft) -> dict[str, object] | None:
    """What a transition out of publishing must still find: the same stale claim that was read.
    A run that claims the draft again in between refreshes updated_at, so the transition misses."""
    return {"updated_at": draft.updated_at} if draft.status == PUBLISHING else None


def reject(store: Store, draft_id: int, note: str | None) -> Draft:
    draft = _require_draft(store, draft_id)
    # handed_off waits on a person, so it can be dropped. publishing is a post in flight:
    # rejecting it wouldn't stop the post and would lose its result, so only a claim left
    # behind by a run that died (older than STALE_PUBLISH) can be rejected.
    sources: tuple[str, ...] = (PENDING, APPROVED, FAILED, HANDED_OFF)
    if draft.status == PUBLISHING:
        if not _stale_claim(draft):
            raise ReviewError(
                f"Draft {draft_id} is being published and cannot be rejected. If the publish run died, "
                f"it can be rejected {int(STALE_PUBLISH.total_seconds() // 60)} minutes after it started."
            )
        sources = (PUBLISHING,)
    updated = store.transition(draft_id, sources, "rejected", expect=_claim_check(draft), note=note)
    if updated is None:
        raise ReviewError(f"Draft {draft_id} is {draft.status} and cannot be rejected")
    return updated


def edit_draft(
    store: Store, publisher: Publisher, draft_id: int, title: str, body: str, reply: str | None = None
) -> Draft:
    draft = _require_draft(store, draft_id)
    publisher.validate(title, body)
    if reply:
        publisher.validate("", reply)
    updated = store.update_text(draft_id, title, body, (PENDING, APPROVED, FAILED), reply=reply)
    if updated is None:
        raise ReviewError(f"Draft {draft_id} is {draft.status} and cannot be edited")
    return updated


def publish_draft(
    store: Store,
    publisher: Publisher,
    draft: Draft,
    env: Mapping[str, str],
    http: Http,
    *,
    gate: Gate,
    dry_run: bool = False,
    retry_unknown: bool = False,
) -> PublishResult:
    """Publish an approved draft. A draft whose last attempt may have posted (it failed in a way that
    doesn't say nothing went out, or a run died holding its claim) is published again only with
    retry_unknown: a person has looked and the post isn't there. Without it, it could go out twice."""
    if draft.status not in (APPROVED, FAILED, PUBLISHING):
        raise ReviewError(f"Draft {draft.id} is {draft.status}. Approve it before publishing.")
    # Checked again here: the deny-list or config may have changed since approval.
    enforce_gate(store, gate, draft)
    problems = media_problems(store, publisher, draft)
    if problems:
        raise ReviewError("; ".join(problems))
    if dry_run:
        return PublishResult(external_id=None, detail=draft.body, handed_off=publisher.manual)
    # The claim is exclusive: a draft another run is publishing can't be claimed again, or both
    # would post. Only a claim left by a run that died (see reject) can be taken over.
    if draft.status == PUBLISHING and not _stale_claim(draft):
        raise ReviewError(
            f"Draft {draft.id} is already being published. If that run died, it can be published again "
            f"{int(STALE_PUBLISH.total_seconds() // 60)} minutes after it started."
        )
    if not retry_unknown and outcome_unknown(publisher, draft):
        raise ReviewError(
            f"Draft {draft.id}'s last publish may have gone out on {draft.platform}. Check there first: "
            "if it is out, reject this draft; if it isn't, publish again with retry_unknown "
            '(argus-herald publish --retry-unknown, or tick "It isn\'t out" in the review UI).'
        )
    sources = (PUBLISHING,) if draft.status == PUBLISHING else (APPROVED, FAILED)
    locked = store.transition(draft.id, sources, PUBLISHING, expect=_claim_check(draft), error=None)
    if locked is None:
        raise ReviewError(f"Draft {draft.id} changed before it could be published")
    # Only the run holding the claim records the result.
    claim = _claim_check(locked)
    try:
        result = publisher.publish(locked, env, http)
    except Exception as exc:
        store.transition(draft.id, (PUBLISHING,), FAILED, expect=claim, error=_publish_error(locked, exc))
        raise
    status = HANDED_OFF if result.handed_off else PUBLISHED
    done = store.transition(
        draft.id,
        (PUBLISHING,),
        status,
        expect=claim,
        external_id=result.external_id,
        error=None,
        note=result.detail if result.handed_off else locked.note,
    )
    if done is None and not result.handed_off:
        # The post is out but the draft moved on meanwhile (another run failed or took over the claim,
        # or a person rejected it). The post is still recorded, or it would look unpublished and be
        # posted again; only a draft that already holds a result of its own is left alone.
        done = store.transition(
            draft.id,
            (PENDING, APPROVED, FAILED, PUBLISHING, REJECTED),
            PUBLISHED,
            external_id=result.external_id,
            error=None,
        )
        if done is not None:
            log.warning("Draft %s changed while it was being published; recorded its post anyway", draft.id)
    if done is None:
        # Nothing could be recorded; keep the post's id in the log so it isn't lost.
        log.error(
            "Draft %s went out (%s) but changed while it was being published, so it wasn't marked %s",
            draft.id,
            result.external_id or "no post id",
            status,
        )
    elif not result.handed_off:
        _queue_mint_report(store, draft.id)
    return result


def outcome_unknown(publisher: Publisher, draft: Draft) -> bool:
    """True when the draft's last publish may have posted: it failed without a clear refusal, or the
    run holding its claim died (a stale publishing claim). A manual publisher never posts itself."""
    if publisher.manual:
        return False
    if draft.status == PUBLISHING:
        return _stale_claim(draft)
    return draft.status == FAILED and _MAY_BE_OUT in (draft.error or "")


_MAY_BE_OUT = "the post may have gone out anyway"


def _publish_error(draft: Draft, exc: Exception) -> str:
    """The error kept on a FAILED draft. Only a 4xx is a clear refusal; after a timeout, a dropped
    connection, a 5xx or an answer that couldn't be read, the post may be out, and publishing again
    would post it twice. The person who retries is told to look first."""
    text = str(exc)
    if isinstance(exc, HttpError) and 400 <= exc.status < 500:
        return text[:500]
    return f"{text[:300]} ({_MAY_BE_OUT}: check {draft.platform} before publishing again)"


def _queue_mint_report(store: Store, draft_id: int, at: str | None = None) -> None:
    """A published mint teaser gets a report queued for mint; the next poll (or confirm) sends it.
    Never fails the publish or confirm it follows: the post is already out."""
    from argus_herald.mint import record_post

    try:
        draft = store.get(draft_id)
        if draft is not None:
            record_post(store, draft, at=at)
    except Exception:  # the report is bookkeeping; the post itself went out
        log.warning("Couldn't queue the mint report for draft %s", draft_id, exc_info=True)


def confirm(store: Store, draft_id: int, url: str | None = None) -> Draft:
    """Record that a person posted a handed-off draft, with the post URL when known."""
    draft = _require_draft(store, draft_id)
    fields: dict[str, object] = {}
    if url and url.strip():
        fields["external_id"] = post_url(draft.platform, url)
    # A published draft without a URL can still get one afterwards. The transition must still find
    # the draft as it was read (same status, same empty URL): two confirms racing on one draft
    # then can't both write a URL, and `at` below is right for the row that was changed.
    allowed = (HANDED_OFF, PUBLISHED) if fields and not draft.external_id else (HANDED_OFF,)
    if draft.status in allowed:
        allowed = (draft.status,)
    updated = store.transition(draft_id, allowed, PUBLISHED, expect={"external_id": draft.external_id}, **fields)
    if updated is None:
        current = store.get(draft_id) or draft
        if current.status == PUBLISHED and current.external_id:
            raise ReviewError(f"Draft {draft_id} is already published at {current.external_id}")
        raise ReviewError(f"Draft {draft_id} is {current.status}. Confirm is for a manual handoff (X, Patreon).")
    if updated.external_id:
        # Mint is told once the post has its URL. A URL added afterwards belongs to the post made
        # when the draft was first marked published.
        _queue_mint_report(store, draft_id, at=draft.updated_at if draft.status == PUBLISHED else None)
    return updated


_X_HOSTS = {"x.com", "twitter.com", "www.x.com", "www.twitter.com", "mobile.x.com", "mobile.twitter.com"}
_X_STATUS = re.compile(r"^/([A-Za-z0-9_]{1,15})/status/([0-9]{1,25})/?$")  # ASCII digits: \d takes any script's
_NOT_IN_A_URL = re.compile(r"[\s\x00-\x1f\x7f-\x9f]")


def post_url(platform: str, raw: str) -> str:
    """Check a pasted post URL and return it in canonical form (X posts as https://x.com/<user>/status/<id>)."""
    url = raw.strip()
    try:
        parsed = urlparse(url)
        plain = parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password
    except ValueError:  # a host urlparse won't read at all, such as an unclosed "["
        plain = False
    if _NOT_IN_A_URL.search(url):
        # urlparse drops some of these before it reads the scheme and host, and the URL is stored as pasted.
        plain = False
    if not plain:
        raise ReviewError("The post URL must be a plain https:// link")
    if platform == "twitter":
        match = _X_STATUS.match(parsed.path)
        if parsed.hostname.lower() not in _X_HOSTS or not match:
            raise ReviewError("An X post URL looks like https://x.com/<user>/status/<id>")
        return f"https://x.com/{match.group(1)}/status/{match.group(2)}"
    return url


def _version_count(count: int) -> str:
    noun = "version" if count == 1 else "versions"
    return f"{count} {noun} already on PyPI"


def _require_draft(store: Store, draft_id: int) -> Draft:
    draft = store.get(draft_id)
    if draft is None:
        raise ReviewError(f"No draft {draft_id}")
    return draft


# ---- broadcasts made outside herald ----------------------------------------------------

_PLATFORM = re.compile(r"^[a-z0-9][a-z0-9.-]{0,39}$")
LOGGED_KINDS = (*KINDS, "other")
# Other spellings of one platform, so their posts share a name. X posts' URLs are then checked and
# normalised like X posts; dev.to posts get their engagement collected.
_PLATFORM_NAMES = {"x": "twitter", "dev.to": "devto"}


def logged_fields(
    *,
    platform: str,
    url: str,
    kind: str = "other",
    project: str = "",
    subject: str = "",
    text: str = "",
    at: str | None = None,
    stored_kind: str = "",
) -> dict[str, str]:
    """Validate and normalise one logged broadcast. *stored_kind* is the kind an edited row already has:
    it may stay, even when it is no longer one of LOGGED_KINDS."""
    platform = platform.strip().lower()
    if not _PLATFORM.match(platform):
        raise ReviewError("Platform is a short name like reddit, hn, youtube or newsletter")
    if kind not in LOGGED_KINDS and (not stored_kind or kind != stored_kind):
        raise ReviewError(f"Kind is one of: {', '.join(LOGGED_KINDS)}")
    platform = _PLATFORM_NAMES.get(platform, platform)
    canonical = post_url(platform, url)
    return {
        "platform": platform,
        "url": canonical,
        "kind": kind,
        "project": project.strip(),
        "subject": subject.strip()[:200],
        "text": text.strip()[:5000],
        "at": _utc(at) if at else datetime.now(UTC).replace(microsecond=0).isoformat(),
    }


def _utc(value: str) -> str:
    try:
        if len(value.strip()) == 10:
            stamp = datetime.fromisoformat(value.strip() + "T12:00:00")
        else:
            stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ReviewError(f"--at must be an ISO date or timestamp, not {value!r}") from exc
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return stamp.astimezone(UTC).replace(microsecond=0).isoformat()


def log_broadcast(store: Store, **fields: str) -> int:
    try:
        return store.log_broadcast(**logged_fields(**fields))
    except ValueError as exc:
        raise ReviewError(str(exc)) from exc


def edit_logged(store: Store, broadcast_id: int, **changes: str) -> None:
    row = store.logged_broadcast(broadcast_id)
    if row is None:
        raise ReviewError(f"No logged broadcast {broadcast_id}")
    merged = {k: row[k] for k in ("platform", "url", "kind", "project", "subject", "text", "at")}
    merged.update({k: v for k, v in changes.items() if v is not None})
    try:
        store.update_logged(broadcast_id, **logged_fields(**merged, stored_kind=row["kind"]))
    except ValueError as exc:
        raise ReviewError(str(exc)) from exc
