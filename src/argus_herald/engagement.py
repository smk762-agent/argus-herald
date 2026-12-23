"""Engagement per post, and site traffic. Rows go to metrics.sqlite (see metrics.py for the schema).

- Bluesky, Mastodon and dev.to: public read APIs, no login. Each published post is sampled at
  +1h, +24h, +72h and +7d after it went out, so the dashboard can draw an engagement curve. After
  the 7-day sample a post isn't fetched again. dev.to page views are private to the author: with
  DEVTO_API_KEY set they are read from the author's own article list and kept as impressions.
- X: no free API. `argus-herald import x-analytics <file.csv>` reads the analytics export: per-post
  rows are matched to broadcasts by post id, daily account rows go to account_engagement. A
  week's totals can be entered by hand with `import x-week`.
- Site traffic: Cloudflare Web Analytics through the GraphQL Analytics API (CF_API_TOKEN with
  Account Analytics: read, CF_ACCOUNT_ID, CF_SITE_TAG), daily per path and per referrer.
"""

from __future__ import annotations

import csv
import io
import ipaddress
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from urllib.parse import quote, urlparse

from argus_cortex import net
from argus_cortex.net import UrlRefused, check_url

from argus_herald.http import _LAN_SUFFIXES, USER_AGENT, Http, HttpClient, HttpError, send_json

CHECKPOINTS = (timedelta(hours=1), timedelta(hours=24), timedelta(hours=72), timedelta(days=7))
BSKY = "https://public.api.bsky.app/xrpc"
CF_GRAPHQL = "https://api.cloudflare.com/client/v4/graphql"
CF_LIMIT = 5000  # rows per group query, put into CF_QUERY when it is sent
X_PLATFORMS = ("twitter", "x")
BSKY_PLATFORMS = ("bluesky", "bsky")
MASTODON_PLATFORMS = ("mastodon",)
DEVTO = "https://dev.to/api"
DEVTO_PLATFORMS = ("devto", "dev.to")


def _parse(value: str) -> datetime:
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).replace(microsecond=0).isoformat()


# ---- which posts are due a sample --------------------------------------------------------


@dataclass(frozen=True)
class Post:
    platform: str
    url: str
    at: datetime


def due_posts(conn, platforms: Iterable[str], now: datetime) -> list[Post]:
    """Broadcasts whose latest passed checkpoint has no sample at or after it yet."""
    platforms = tuple(platforms)
    marks = ", ".join("?" for _ in platforms)
    out = []
    for row in conn.execute(
        f"SELECT source, url, at FROM events WHERE kind = 'broadcast' AND source IN ({marks})", platforms
    ):
        if str(row["url"]).startswith("draft:"):
            continue
        try:
            at = _parse(row["at"])
        except ValueError:
            continue
        passed = [c for c in CHECKPOINTS if now - at >= c]
        if not passed:
            continue
        since = _iso(at + passed[-1])
        sampled = conn.execute(
            "SELECT 1 FROM post_metrics WHERE platform = ? AND external_id = ? AND fetched_at >= ? LIMIT 1",
            (row["source"], row["url"], since),
        ).fetchone()
        if not sampled:
            out.append(Post(row["source"], row["url"], at))
    return out


# ---- Bluesky -----------------------------------------------------------------------------

_BSKY_WEB = re.compile(r"^/profile/([^/]+)/post/([A-Za-z0-9]+)/?$")
_AT_URI = re.compile(r"^at://([^/]+)/app\.bsky\.feed\.post/([A-Za-z0-9]+)$")


def bluesky_ref(url: str) -> tuple[str, str] | None:
    """(handle or DID, record key) from an at:// URI or a bsky.app post link."""
    match = _AT_URI.match(url)
    if match:
        return match.group(1), match.group(2)
    try:
        parsed = urlparse(url)
        host = parsed.hostname
    except ValueError:  # a malformed host, such as an unclosed IPv6 bracket
        return None
    if parsed.scheme == "https" and host in ("bsky.app", "www.bsky.app"):
        match = _BSKY_WEB.match(parsed.path)
        if match:
            return match.group(1), match.group(2)
    return None


def bluesky_samples(http: Http, posts: list[Post], now: datetime) -> tuple[list[dict], list[str]]:
    rows, problems = [], []
    dids: dict[str, str] = {}
    wanted: dict[str, list[Post]] = {}  # a list: a handle link and a DID link can name the same post
    for post in posts:
        ref = bluesky_ref(post.url)
        if ref is None:
            problems.append(f"bluesky: can't read a post id from {post.url}")
            continue
        actor, rkey = ref
        if not actor.startswith("did:"):
            if actor not in dids:
                # A renamed or deleted handle costs its own posts only, and is asked about once.
                try:
                    data = _get(http, f"{BSKY}/com.atproto.identity.resolveHandle?handle={quote(actor, safe='')}")
                    did = data.get("did") if isinstance(data, dict) else None
                except (HttpError, OSError, ValueError):
                    did = None
                dids[actor] = str(did) if did else ""
            if not dids[actor]:
                problems.append(f"bluesky: can't resolve handle {actor} for {post.url}")
                continue
            actor = dids[actor]
        wanted.setdefault(f"at://{actor}/app.bsky.feed.post/{rkey}", []).append(post)
    uris = list(wanted)
    for start in range(0, len(uris), 25):
        batch = uris[start : start + 25]
        query = "&".join(f"uris={quote(u, safe='')}" for u in batch)
        # A failed batch costs its own posts only; the rows already gathered are kept.
        try:
            data = _get(http, f"{BSKY}/app.bsky.feed.getPosts?{query}")
            listed = data.get("posts") if isinstance(data, dict) else None
            found = {str(p.get("uri")): p for p in listed or [] if isinstance(p, dict)}
        except (HttpError, OSError, ValueError) as exc:
            problems.extend(f"bluesky: can't fetch {post.url}: {exc}" for uri in batch for post in wanted[uri])
            continue
        for uri in batch:
            item = found.get(uri)
            for post in wanted[uri]:
                if item is None:
                    problems.append(f"bluesky: {post.url} not found (deleted?)")
                    continue
                rows.append(
                    _row(
                        post,
                        now,
                        likes=item.get("likeCount"),
                        reposts=item.get("repostCount"),
                        replies=item.get("replyCount"),
                        quotes=item.get("quoteCount"),
                    )
                )
    return rows, problems


# ---- Mastodon ----------------------------------------------------------------------------

_MASTODON_ID = re.compile(r"^/(?:@[^/]+|users/[^/]+/statuses)/(\d+)/?$")


def mastodon_ref(url: str) -> tuple[str, str] | None:
    """(https://instance, status id) from a status link."""
    try:
        parsed = urlparse(url)  # raises ValueError for a malformed host, such as an unclosed IPv6 bracket
        if parsed.scheme != "https" or not parsed.hostname:
            return None
        parsed.port  # noqa: B018 - raises ValueError for a port that isn't a number
    except ValueError:
        return None
    if not _public_host(parsed.hostname):
        return None
    host = parsed.netloc.rsplit("@", 1)[-1]  # keeps the port and an IPv6 literal's brackets, drops userinfo
    match = _MASTODON_ID.match(parsed.path)
    return (f"https://{host}", match.group(1)) if match else None


def _public_host(host: str) -> bool:
    """False for a host that names this machine or a private network: the instance is fetched from the
    post's own URL, so a logged URL must not point the collector at a local service."""
    host = host.lower().rstrip(".")
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    last = host.rsplit(".", 1)[-1]
    # A name needs a dot and a top-level label that starts with a letter: "localhost", "intranet",
    # and numeric forms the resolver reads as an address (127.1, 0x7f.1) are not instances.
    # *.localhost and localhost.localdomain resolve to loopback (RFC 6761, nss-myhostname, /etc/hosts).
    return "." in host and last[:1].isalpha() and not host.endswith(_LAN_SUFFIXES + _LOOPBACK_SUFFIXES)


_LOOPBACK_SUFFIXES = (".localhost", ".localdomain")
RESOLVE = None  # how _get_public resolves a host (None: the system resolver); tests set their own


def _get_public(http: Http, url: str) -> dict:
    """GET JSON from a host named by a logged post. A public name can resolve to 127.0.0.1 (127.0.0.1.nip.io)
    or a private address, so every address must be global (UrlRefused if not), and the connection goes to the
    address that was checked: a second lookup could be answered differently (DNS rebinding)."""
    if not isinstance(http, HttpClient):  # a stand-in with no connection to pin: the addresses are still checked
        check_url(url, resolve=RESOLVE)
        return _get(http, url)
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    reply = net.fetch(url, headers=headers, timeout=http.timeout, max_redirects=0, resolve=RESOLVE)
    if reply.status != 200:
        raise HttpError("GET", url, reply.status)
    return json.loads(reply.body.decode("utf-8"))


def mastodon_samples(http: Http, posts: list[Post], now: datetime) -> tuple[list[dict], list[str]]:
    rows, problems = [], []
    for post in posts:
        ref = mastodon_ref(post.url)
        if ref is None:
            problems.append(f"mastodon: can't read a status id from {post.url}")
            continue
        base, status_id = ref
        url = f"{base}/api/v1/statuses/{status_id}"
        try:
            item = _get_public(http, url)
        except UrlRefused as exc:  # not a public address, but also a failed lookup or connection: *exc* says which
            problems.append(f"mastodon: not sampled, {post.url}: {exc}")
            continue
        except (HttpError, OSError, ValueError) as exc:
            # One status that can't be read (rate limited, private, a server error) costs that sample
            # alone: the rest are still taken, and this one is due again on the next run.
            if isinstance(exc, HttpError) and exc.status in (404, 410):
                problems.append(f"mastodon: {post.url} not found (deleted?)")
            else:
                problems.append(f"mastodon: can't fetch {post.url}: {exc}")
            continue
        rows.append(
            _row(
                post,
                now,
                likes=item.get("favourites_count"),
                reposts=item.get("reblogs_count"),
                replies=item.get("replies_count"),
                quotes=item.get("quotes_count"),
            )
        )
    return rows, problems


# ---- dev.to ------------------------------------------------------------------------------

_DEVTO_PATH = re.compile(r"^/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)/?$")


def devto_ref(url: str) -> tuple[str, str] | None:
    """(username, slug) from an article link."""
    try:
        parsed = urlparse(url)
        host = parsed.hostname
    except ValueError:  # a malformed host, such as an unclosed IPv6 bracket
        return None
    if parsed.scheme != "https" or host not in ("dev.to", "www.dev.to"):
        return None
    match = _DEVTO_PATH.match(parsed.path)
    return (match.group(1), match.group(2)) if match else None


DEVTO_PAGES = 10


def _devto_views(http: Http, api_key: str) -> tuple[dict[str, int], str | None]:
    """Page views per article path ("/user/slug") for the key's owner, or a problem line.

    Only the author can see views, so a failed or refused list costs the views and nothing else."""
    views: dict[str, int] = {}
    for page in range(1, DEVTO_PAGES + 1):  # the cap keeps a runaway list finite
        url = f"{DEVTO}/articles/me/all?per_page=100&page={page}"
        try:
            status, body = http.request("GET", url, headers={"Accept": "application/json", "api-key": api_key})
            if status != 200:
                raise HttpError("GET", url, status)
            items = json.loads(body.decode("utf-8"))
        except (HttpError, OSError, ValueError) as exc:
            return views, f"devto: can't read page views: {exc}"
        if not isinstance(items, list):
            return views, "devto: can't read page views: the article list isn't a list"
        for item in items:
            if isinstance(item, dict) and item.get("path") and item.get("page_views_count") is not None:
                views[str(item["path"]).rstrip("/")] = item["page_views_count"]
        if len(items) < 100:
            return views, None
    return views, f"devto: page views stop at the first {DEVTO_PAGES * 100} articles; later ones have none"


def devto_samples(http: Http, posts: list[Post], now: datetime, api_key: str = "") -> tuple[list[dict], list[str]]:
    rows, problems = [], []
    views: dict[str, int] = {}
    if api_key:
        views, problem = _devto_views(http, api_key)
        if problem:
            problems.append(problem)
    for post in posts:
        ref = devto_ref(post.url)
        if ref is None:
            problems.append(f"devto: can't read an article from {post.url}")
            continue
        user, slug = ref
        try:
            item = _get(http, f"{DEVTO}/articles/{quote(user, safe='')}/{quote(slug, safe='')}")
        except (HttpError, OSError, ValueError) as exc:
            # As for Mastodon: one article that can't be read doesn't cost the others their samples.
            if isinstance(exc, HttpError) and exc.status in (404, 410):
                problems.append(f"devto: {post.url} not found (deleted or unpublished?)")
            else:
                problems.append(f"devto: can't fetch {post.url}: {exc}")
            continue
        if not isinstance(item, dict):
            problems.append(f"devto: can't read {post.url}: the answer isn't an object")
            continue
        rows.append(
            _row(
                post,
                now,
                likes=item.get("public_reactions_count"),
                replies=item.get("comments_count"),
                impressions=views.get(f"/{user}/{slug}"),
            )
        )
    return rows, problems


_POST_METRICS = frozenset(
    {"likes", "reposts", "replies", "quotes", "impressions", "engagements", "link_clicks", "profile_visits"}
)


def _row(post: Post, now: datetime, **counts) -> dict:
    row = {
        "platform": post.platform,
        "external_id": post.url,
        "fetched_at": _iso(now),
        "likes": None,
        "reposts": None,
        "replies": None,
        "quotes": None,
        "impressions": None,
        "engagements": None,
        "link_clicks": None,
        "profile_visits": None,
        "source": "api",
    }
    # Only the metric columns: a misspelled metric would be lost, and "platform" or "fetched_at" would
    # overwrite the sample's identity.
    unknown = sorted(set(counts) - _POST_METRICS)
    if unknown:
        raise ValueError(f"not a post metric: {', '.join(unknown)}")
    row.update({k: (int(v) if v is not None else None) for k, v in counts.items()})
    return row


@dataclass
class PostReport:
    lines: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def collect_posts(metrics, http: Http, now: datetime | None = None, env: Mapping[str, str] | None = None) -> PostReport:
    """Sample every Bluesky, Mastodon and dev.to post that has reached a checkpoint. Cheap when none have."""
    now = now or datetime.now(UTC)
    report = PostReport()
    devto_key = ((env or {}).get("DEVTO_API_KEY") or "").strip()
    for name, platforms, fetch in (
        ("bluesky", BSKY_PLATFORMS, bluesky_samples),
        ("mastodon", MASTODON_PLATFORMS, mastodon_samples),
        ("devto", DEVTO_PLATFORMS, lambda h, p, n: devto_samples(h, p, n, devto_key)),
    ):
        posts = due_posts(metrics.conn, platforms, now)
        if not posts:
            continue
        try:
            rows, problems = fetch(http, posts, now)
        except HttpError as exc:
            report.errors.append(f"post_metrics {name}: {exc}")
            continue
        except (OSError, ValueError, KeyError) as exc:
            report.errors.append(f"post_metrics {name}: {exc}")
            continue
        metrics.upsert("post_metrics", rows)
        report.skipped.extend(problems)
        report.lines.append(f"post_metrics {name}: {len(rows)} of {len(posts)} due posts sampled")
    return report


# ---- X analytics import ------------------------------------------------------------------

_ALIASES = {
    "post_id": ("postid", "tweetid", "id"),
    "link": ("postlink", "tweetpermalink", "permalink", "link", "url"),
    "date": ("date", "time", "createdat", "postdate"),
    "impressions": ("impressions",),
    "engagements": ("engagements",),
    "likes": ("likes",),
    "reposts": ("reposts", "retweets"),
    "replies": ("replies",),
    "quotes": ("quotes", "quoteposts"),
    "link_clicks": ("urlclicks", "linkclicks"),
    "profile_visits": ("profilevisits", "userprofileclicks"),
    "new_follows": ("newfollows", "follows"),
}
_COUNTS = (
    "impressions",
    "engagements",
    "likes",
    "reposts",
    "replies",
    "quotes",
    "link_clicks",
    "profile_visits",
    "new_follows",
)
_X_STATUS = re.compile(r"/status(?:es)?/(\d{1,25})")
_DATE_FORMATS = ("%a, %b %d, %Y", "%b %d, %Y", "%Y-%m-%d %H:%M %z", "%Y-%m-%d %H:%M:%S %z")
_SLASH_DATE = re.compile(r"^(\d{1,2})/(\d{1,2})/\d{4}$")
MONTH_FIRST, DAY_FIRST = "%m/%d/%Y", "%d/%m/%Y"


def _key(header: str) -> str:
    return re.sub(r"[^a-z0-9]", "", header.lower())


def _columns(headers: list[str]) -> dict[str, str]:
    by_key = {_key(h): h for h in headers}
    out = {}
    for name, aliases in _ALIASES.items():
        for alias in aliases:
            if alias in by_key:
                out[name] = by_key[alias]
                break
    return out


def _number(value: str | None) -> int | None:
    text = (value or "").strip().replace(",", "")
    if not text or text in ("-", "—"):
        return None
    try:
        try:
            return int(text)  # exact, however large: a float loses whole numbers past 2**53
        except ValueError:
            return int(float(text))  # "12.0", "1e3"; int() of inf raises OverflowError, of nan ValueError
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"not a number: {value!r}") from exc


def _slash_order(values: Iterable[str]) -> str:
    """Month-first or day-first for a whole export's dd/dd/yyyy dates, which no single date can tell apart.

    X writes month first, so that holds unless a first number over 12 shows the file is day-first
    (say, re-saved by a spreadsheet in such a locale). A file showing both orders is refused.
    """
    firsts, seconds = [], []
    for value in values:
        match = _SLASH_DATE.match(value.strip())
        if match:
            firsts.append(int(match.group(1)))
            seconds.append(int(match.group(2)))
    day_first, month_first = any(n > 12 for n in firsts), any(n > 12 for n in seconds)
    if day_first and month_first:
        raise ValueError("the export mixes month-first and day-first dates")
    return DAY_FIRST if day_first else MONTH_FIRST


def _date(value: str, slash: str = MONTH_FIRST) -> str:
    text = value.strip()
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        pass
    for fmt in (*_DATE_FORMATS, slash):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"can't read the date {value!r}")


@dataclass
class XImport:
    posts: int = 0
    matched: int = 0
    days: int = 0
    skipped: list[str] = field(default_factory=list)


def import_x_analytics(metrics, text: str, account: str, now: datetime | None = None) -> XImport:
    """Per-post rows (with a post id or link) or daily account rows (date, no post id)."""
    now = now or datetime.now(UTC)
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    cols = _columns(list(reader.fieldnames or []))
    if not ({"impressions", "engagements", "likes"} & set(cols)):
        raise ValueError("this doesn't look like an X analytics export (no impressions, engagements or likes column)")
    per_post = "post_id" in cols or "link" in cols
    if not per_post and "date" not in cols:
        raise ValueError("the export has neither a post id nor a date column")
    # Broadcasts by X status id, so a post is stored under the same URL the dashboard knows it by.
    known: dict[str, tuple[str, str]] = {}
    for row in metrics.conn.execute(
        f"SELECT source, url FROM events WHERE kind = 'broadcast' AND source IN ({', '.join('?' for _ in X_PLATFORMS)})",
        X_PLATFORMS,
    ):
        match = _X_STATUS.search(str(row["url"]))
        if match:
            known[match.group(1)] = (row["source"], row["url"])
    result = XImport()
    post_rows, day_rows = [], []
    raws = list(reader)
    slash = MONTH_FIRST if per_post else _slash_order(r.get(cols["date"]) or "" for r in raws)
    for line, raw in enumerate(raws, start=2):
        get = lambda name, raw=raw: raw.get(cols[name]) if name in cols else None  # noqa: E731
        try:
            counts = {name: _number(get(name)) for name in _COUNTS}
            if per_post:
                post_id = (get("post_id") or "").strip()
                if not post_id.isdigit():
                    match = _X_STATUS.search(get("link") or "")
                    post_id = match.group(1) if match else ""
                if not post_id:
                    result.skipped.append(f"line {line}: no post id")
                    continue
                platform, url = known.get(post_id, ("twitter", f"https://x.com/{account}/status/{post_id}"))
                result.matched += post_id in known
                counts.pop("new_follows")
                post_rows.append(
                    {
                        "platform": platform,
                        "external_id": url,
                        "fetched_at": _iso(now),
                        **counts,
                        "source": "x-analytics",
                    }
                )
                result.posts += 1
            else:
                day = _date(get("date") or "", slash)
                day_rows.append(
                    {
                        "platform": "twitter",
                        "account": account,
                        "start_date": day,
                        "end_date": day,
                        **{k: v for k, v in counts.items() if k != "quotes"},
                        "source": "x-analytics",
                    }
                )
                result.days += 1
        except ValueError as exc:
            result.skipped.append(f"line {line}: {exc}")
    metrics.upsert("post_metrics", post_rows)
    metrics.upsert("account_engagement", day_rows)
    return result


def record_x_week(metrics, account: str, start: date, end: date, **counts: int | None) -> None:
    """A period's totals entered by hand, for when only the overview numbers are at hand."""
    row = {"platform": "twitter", "account": account, "start_date": start.isoformat(), "end_date": end.isoformat()}
    row.update({k: counts.get(k) for k in _COUNTS if k != "quotes"})
    metrics.upsert("account_engagement", [{**row, "source": "manual"}])


# ---- site traffic (Cloudflare Web Analytics) ---------------------------------------------

CF_QUERY = """
query ($account: String!, $filter: AccountRumPageloadEventsAdaptiveGroupsFilter_InputObject) {
  viewer {
    accounts(filter: {accountTag: $account}) {
      paths: rumPageloadEventsAdaptiveGroups(limit: {limit}, filter: $filter) {
        count
        sum { visits }
        dimensions { date requestHost requestPath }
      }
      referrers: rumPageloadEventsAdaptiveGroups(limit: {limit}, filter: $filter) {
        count
        sum { visits }
        dimensions { date refererHost }
      }
    }
  }
}
"""


def _cf_groups(http: Http, token: str, account: str, site: str, first: date, last: date) -> tuple[list, list]:
    """One Cloudflare query: (page view rows, referrer rows) for the days first..last."""
    variables = {
        "account": account,
        "filter": {
            "AND": [
                {"date_geq": first.isoformat()},
                {"date_leq": last.isoformat()},
                {"siteTag": site},
                {"bot": 0},
            ]
        },
    }
    query = CF_QUERY.replace("{limit}", str(CF_LIMIT))
    status, body = send_json(
        http, CF_GRAPHQL, {"query": query, "variables": variables}, {"Authorization": f"Bearer {token}"}
    )
    if status != 200:
        raise HttpError("POST", CF_GRAPHQL, status)
    data = json.loads(body.decode("utf-8"))
    if data.get("errors"):
        raise ValueError("Cloudflare: " + "; ".join(str(e.get("message", e)) for e in data["errors"])[:300])
    accounts = ((data.get("data") or {}).get("viewer") or {}).get("accounts") or []
    if not accounts:
        raise ValueError("Cloudflare returned no account (check CF_ACCOUNT_ID and the token's scope)")
    paths, refs = [], []
    for item in accounts[0].get("paths") or []:
        dims = item.get("dimensions") or {}
        paths.append(
            {
                "date": str(dims["date"]),
                "host": str(dims.get("requestHost") or "").lower(),
                "path": str(dims.get("requestPath") or "/"),
                "pageviews": int(item.get("count") or 0),
                "visits": int((item.get("sum") or {}).get("visits") or 0),
            }
        )
    for item in accounts[0].get("referrers") or []:
        dims = item.get("dimensions") or {}
        refs.append(
            {
                "date": str(dims["date"]),
                "referrer": str(dims.get("refererHost") or "") or "(direct)",
                "pageviews": int(item.get("count") or 0),
                "visits": int((item.get("sum") or {}).get("visits") or 0),
            }
        )
    return paths, refs


def collect_site(metrics, http: Http, env: Mapping[str, str], today: date | None = None, days: int = 7) -> str:
    """The last `days` days of page views per host and path, and per referrer. Re-fetching a day replaces it."""
    missing = site_configured(env)
    if missing:
        # A blank site tag can answer with no rows, and no rows would replace the stored days.
        raise ValueError(f"Cloudflare site traffic isn't configured: set {', '.join(missing)}")
    token, account, site = (env.get(k, "").strip() for k in ("CF_API_TOKEN", "CF_ACCOUNT_ID", "CF_SITE_TAG"))
    today = today or datetime.now(UTC).date()
    start = today - timedelta(days=days - 1)
    # Cloudflare answers at most CF_LIMIT groups and says nothing when it stops there, and the stored
    # days are replaced: a window that comes back full is asked again a day at a time.
    paths, refs, cut = [], [], []
    windows = [(start, today)]
    while windows:
        first, last = windows.pop(0)
        got_paths, got_refs = _cf_groups(http, token, account, site, first, last)
        if max(len(got_paths), len(got_refs)) >= CF_LIMIT:
            if first < last:
                windows[:0] = [(first + timedelta(days=i),) * 2 for i in range((last - first).days + 1)]
                continue
            cut.append(first.isoformat())
        paths += got_paths
        refs += got_refs
    with metrics.transaction():
        for table, rows, keys in (
            ("site_traffic", paths, ("host", "path")),
            ("site_referrers", refs, ("referrer",)),
        ):
            # Only the fetched window: a backfill of earlier days must not erase later ones.
            metrics.conn.execute(
                f"DELETE FROM {table} WHERE date BETWEEN ? AND ?", (start.isoformat(), today.isoformat())
            )
            columns = ("date", *keys, "pageviews", "visits")
            # Cloudflare groups by the raw values, so "Example.com" and "example.com" (or "" and "/")
            # arrive as two rows that land on one key here: add them up rather than keep the last.
            metrics.conn.executemany(
                f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)}) "
                f"ON CONFLICT (date, {', '.join(keys)}) DO UPDATE SET "
                "pageviews = pageviews + excluded.pageviews, visits = visits + excluded.visits",
                [tuple(r[c] for c in columns) for r in rows],
            )
    views = sum(p["pageviews"] for p in paths)
    hosts = len({p["host"] for p in paths if p["host"]})
    pages = len({(p["host"], p["path"]) for p in paths})
    referrers = len({(r["date"], r["referrer"]) for r in refs})
    summary = f"{days} days, {hosts} hosts, {pages} paths, {views} page views, {referrers} referrer rows"
    if cut:
        summary += f"; Cloudflare's {CF_LIMIT}-row limit cut {', '.join(cut)} short (those days undercount)"
    return summary


def site_configured(env: Mapping[str, str]) -> list[str]:
    """Names of the missing Cloudflare settings (empty when site traffic can be collected)."""
    return [k for k in ("CF_API_TOKEN", "CF_ACCOUNT_ID", "CF_SITE_TAG") if not env.get(k, "").strip()]


def _get(http: Http, url: str) -> dict:
    status, body = http.request("GET", url, headers={"Accept": "application/json"})
    if status != 200:
        raise HttpError("GET", url, status)
    return json.loads(body.decode("utf-8"))
