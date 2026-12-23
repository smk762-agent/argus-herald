import re

import pytest
from starlette.testclient import TestClient

from argus_herald.cli import main
from argus_herald.config import load_config
from argus_herald.platforms import load_publishers
from argus_herald.store import Store
from argus_herald.ui.app import _public_url, account_links, assert_ui_bind, create_app


def _config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        """
pypi:
  user: dragonhound_dev
  projects: [argus-atlas]
destinations:
  twitter:
    enabled: true
    username: dragonhound3
  patreon:
    enabled: true
    name: AtlasRealms
    url: https://www.patreon.com/c/AtlasRealms
""",
        encoding="utf-8",
    )
    config = load_config(path)
    config.store_path = tmp_path / "state.sqlite"
    return config


def _seed(config) -> None:
    store = Store(config.store_path)
    store.add_draft(
        project="argus-atlas",
        version="0.2.0",
        platform="twitter",
        title="",
        body="argus-atlas 0.2.0 is out.\n\nhttps://pypi.org/project/argus-atlas/0.2.0/",
        link="https://pypi.org/project/argus-atlas/0.2.0/",
    )
    store.add_draft(
        project="argus-atlas",
        version="0.2.0",
        platform="patreon",
        title="argus-atlas 0.2.0",
        body="argus-atlas 0.2.0 is out.\n\nhttps://pypi.org/project/argus-atlas/0.2.0/",
        link="https://pypi.org/project/argus-atlas/0.2.0/",
    )
    store.close()


def _env(token: str = "") -> dict:
    import os

    env = {
        "ARGUS_HERALD_UI_SECRET": "test-secret",
        "ARGUS_HERALD_UI_URL": "http://testserver/",  # the name TestClient sends in Host
        "ARGUS_HERALD_OPSEC_DENYLIST": os.environ["ARGUS_HERALD_OPSEC_DENYLIST"],
        "AI_AUDIT_OPSEC_DENYLIST": os.environ["AI_AUDIT_OPSEC_DENYLIST"],
    }
    if token:
        env["ARGUS_HERALD_UI_TOKEN"] = token
    return env


def _app(tmp_path, token: str = ""):
    config = _config(tmp_path)
    _seed(config)
    return create_app(config, _env(token)), config


def _csrf(html: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', html)
    assert match is not None
    return match.group(1)


def test_queue_lists_the_release_and_save_edits_the_draft(tmp_path):
    app, config = _app(tmp_path)
    client = TestClient(app)
    page = client.get("/")
    assert page.status_code == 200
    assert "argus-atlas" in page.text
    assert "0.2.0" in page.text
    assert "Approve 2 pending" in page.text
    assert 'href="https://pypi.org/user/dragonhound_dev/"' in page.text
    assert 'href="https://x.com/dragonhound3"' in page.text
    assert 'href="https://www.patreon.com/c/AtlasRealms"' in page.text
    draft_page = client.get("/drafts/1")
    assert 'href="https://x.com/dragonhound3"' in draft_page.text

    draft = client.get("/drafts/1")
    assert "Post" in draft.text
    updated = "argus-atlas 0.2.0 is out. Smaller note.\n\nhttps://pypi.org/project/argus-atlas/0.2.0/"
    saved = client.post(
        "/drafts/1/save",
        data={"csrf": _csrf(draft.text), "title": "", "body": updated},
        follow_redirects=True,
    )
    assert saved.status_code == 200
    assert "Saved" in saved.text
    store = Store(config.store_path)
    assert store.get(1).body == updated
    assert store.get(1).status == "pending"
    store.close()


def test_approve_publish_and_confirm_patreon(tmp_path):
    app, config = _app(tmp_path)
    client = TestClient(app)
    draft = client.get("/drafts/2")
    client.post(
        "/drafts/2/approve",
        data={"csrf": _csrf(draft.text), "title": "argus-atlas 0.2.0", "body": store_body()},
        follow_redirects=True,
    )
    publish = client.post(
        "/drafts/2/publish",
        data={"csrf": _csrf(client.get("/drafts/2").text)},
        follow_redirects=True,
    )
    assert "Paste into Patreon" in publish.text
    assert "patreon.com/c/AtlasRealms" in publish.text
    confirmed = client.post(
        "/drafts/2/confirm",
        data={"csrf": _csrf(publish.text)},
        follow_redirects=True,
    )
    assert "published on Patreon" in confirmed.text
    store = Store(config.store_path)
    assert store.get(2).status == "published"
    open_queue = client.get("/?status=open")
    assert "/drafts/2" not in open_queue.text
    store.close()


def _status(config, draft_id):
    store = Store(config.store_path)
    try:
        return store.get(draft_id).status
    finally:
        store.close()


def test_reject_then_approve_is_refused_as_stale(tmp_path):
    app, config = _app(tmp_path)
    client = TestClient(app)
    draft = client.get("/drafts/1")
    token = _csrf(draft.text)
    rejected = client.post("/drafts/1/reject", data={"csrf": token, "note": "hold"}, follow_redirects=True)
    assert "Rejected" in rejected.text
    assert "hold" in rejected.text
    # A valid token and a valid form: only the draft's state is in the way.
    stale = client.post("/drafts/1/approve", data={"csrf": token, "title": "", "body": "x"}, follow_redirects=True)
    assert "This form expired" not in stale.text
    assert _status(config, 1) == "rejected"


@pytest.mark.parametrize("csrf", [None, "not-the-token"])
def test_approve_without_the_csrf_token_is_refused(tmp_path, csrf):
    app, config = _app(tmp_path)
    client = TestClient(app)
    page = client.get("/drafts/2")  # still pending, and the form below is the page's own
    form = {"title": "argus-atlas 0.2.0", "body": "argus-atlas 0.2.0 is out."}
    refused = client.post("/drafts/2/approve", data=form if csrf is None else {**form, "csrf": csrf})
    assert refused.status_code == 400 and "This form expired" in refused.text
    assert _status(config, 2) == "pending"
    # The same form with the token goes through, so the token was the only thing missing.
    client.post("/drafts/2/approve", data={**form, "csrf": _csrf(page.text)})
    assert _status(config, 2) == "approved"


def test_a_non_ascii_token_or_csrf_is_refused_not_a_crash(tmp_path):
    app, _config = _app(tmp_path, token="s3cret")
    client = TestClient(app, follow_redirects=False)
    login = client.get("/login")
    bad = client.post("/login", data={"csrf": _csrf(login.text), "token": "s3cret\u201d"})
    assert bad.status_code == 401 and "That token does not match." in bad.text
    stale = client.post("/login", data={"csrf": "\u00e9t\u00e9", "token": "s3cret"})
    assert stale.status_code == 400 and "This form expired" in stale.text


def test_token_gates_the_queue(tmp_path):
    app, _config = _app(tmp_path, token="s3cret")
    client = TestClient(app, follow_redirects=False)
    assert client.get("/").headers["location"] == "/login"
    login = client.get("/login")
    bad = client.post("/login", data={"csrf": _csrf(login.text), "token": "nope"})
    assert bad.status_code == 401
    good = client.post(
        "/login",
        data={"csrf": _csrf(bad.text), "token": "s3cret"},
        follow_redirects=False,
    )
    assert good.status_code == 303
    page = client.get("/")
    assert page.status_code == 200 and "Tracking" in page.text and "dragonhound3" in page.text


def test_sign_in_page_shows_nothing_about_the_queue(tmp_path):
    app, _config = _app(tmp_path, token="s3cret")
    text = TestClient(app).get("/login").text
    for leak in ("Tracking", "Publishing", "argus-atlas", "dragonhound3", "AtlasRealms", 'href="/compose"'):
        assert leak not in text


def test_theme_cookie_is_rendered(tmp_path):
    app, _config = _app(tmp_path)
    client = TestClient(app)
    assert "data-theme" not in client.get("/").text.split(">", 2)[1]
    client.cookies.set("theme", "dark")
    assert '<html lang="en" data-theme="dark">' in client.get("/").text
    client.cookies.set("theme", '"><script>')
    assert "data-theme" not in client.get("/").text.split(">", 2)[1]


def test_account_links_skip_disabled_channels_and_unsafe_urls(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        """
pypi:
  projects: [argus-atlas]
destinations:
  twitter:
    enabled: true
    username: "@dragonhound3"
  discord:
    enabled: false
    url: https://discord.com/channels/1/2
  telegram:
    enabled: true
    username: atlas_news
    url: "javascript:alert(1)"
  patreon:
    enabled: true
    name: AtlasRealms
    url: https://user:secret@www.patreon.com/c/AtlasRealms
""",
        encoding="utf-8",
    )
    config = load_config(path)
    links = account_links(config, {item.id: item for item in load_publishers()})
    assert links["profiles"] == [{"label": "argus-atlas", "href": "https://pypi.org/project/argus-atlas/"}]
    hrefs = [item["href"] for item in links["destinations"]]
    assert hrefs == [
        "https://x.com/dragonhound3",
        "https://t.me/atlas_news",
        "https://www.patreon.com/c/AtlasRealms",
    ]
    assert all("discord" not in href for href in hrefs)
    assert all("secret" not in href for href in hrefs)


def test_public_bind_requires_a_token():
    with pytest.raises(PermissionError, match="ARGUS_HERALD_UI_TOKEN"):
        assert_ui_bind("0.0.0.0", {})
    assert_ui_bind("127.0.0.1", {})
    assert_ui_bind("0.0.0.0", {"ARGUS_HERALD_UI_TOKEN": "x"})


def test_cli_refuses_a_public_ui_without_a_token(tmp_path, capsys):
    path = tmp_path / "config.yaml"
    path.write_text("pypi:\n  projects: [demo]\ndestinations: {}\n", encoding="utf-8")
    code = main(
        [
            "--config",
            str(path),
            "--env",
            str(tmp_path / "missing.env"),
            "ui",
            "--host",
            "0.0.0.0",
        ]
    )
    assert code == 2
    assert "ARGUS_HERALD_UI_TOKEN" in capsys.readouterr().err


def store_body() -> str:
    return "argus-atlas 0.2.0 is out.\n\nhttps://pypi.org/project/argus-atlas/0.2.0/"


def test_x_draft_hands_off_to_an_intent_link_and_records_the_post_url(tmp_path):
    app, config = _app(tmp_path)
    client = TestClient(app)
    page = client.get("/drafts/1")
    body = Store(config.store_path).get(1).body
    client.post("/drafts/1/approve", data={"csrf": _csrf(page.text), "title": "", "body": body}, follow_redirects=True)
    publish = client.post(
        "/drafts/1/publish", data={"csrf": _csrf(client.get("/drafts/1").text)}, follow_redirects=True
    )
    assert "ready to post on Twitter / X" in publish.text
    assert 'href="https://x.com/intent/post?text=' in publish.text
    assert 'data-copy="handoff-text"' in publish.text

    bad = client.post(
        "/drafts/1/confirm", data={"csrf": _csrf(publish.text), "url": "https://example.com/x"}, follow_redirects=True
    )
    assert "https://x.com/&lt;user&gt;/status/&lt;id&gt;" in bad.text
    good = client.post(
        "/drafts/1/confirm",
        data={"csrf": _csrf(bad.text), "url": "https://x.com/dragonhound3/status/777"},
        follow_redirects=True,
    )
    assert "with its post URL" in good.text
    store = Store(config.store_path)
    assert (store.get(1).status, store.get(1).external_id) == ("published", "https://x.com/dragonhound3/status/777")
    store.close()


def _put_hit(config):
    store = Store(config.store_path)
    store.update_text(1, "", "argus-atlas 0.2.0, ask bob@corp.test", ("pending",))
    store.close()


def test_privacy_hit_is_marked_and_blocks_approve_until_accepted(tmp_path):
    app, config = _app(tmp_path)
    _put_hit(config)
    client = TestClient(app)
    page = client.get("/drafts/1")
    assert "Refused by the privacy gate" in page.text
    assert '<mark title="email address">bob@corp.test</mark>' in page.text
    assert 'formaction="/drafts/1/approve" disabled' in page.text

    refused = client.post("/drafts/1/approve", data={"csrf": _csrf(page.text)}, follow_redirects=True)
    assert "The privacy gate refused this draft" in refused.text
    no_note = client.post(
        "/drafts/1/accept",
        data={"csrf": _csrf(refused.text), "key": "email:bob@corp.test", "note": ""},
        follow_redirects=True,
    )
    assert "needs a note" in no_note.text
    accepted = client.post(
        "/drafts/1/accept",
        data={"csrf": _csrf(no_note.text), "key": "email:bob@corp.test", "note": "public support address"},
        follow_redirects=True,
    )
    assert "Refused by the privacy gate" not in accepted.text
    assert "1 accepted privacy hit" in accepted.text
    approved = client.post("/drafts/1/approve", data={"csrf": _csrf(accepted.text)}, follow_redirects=True)
    assert "Approved twitter" in approved.text


def test_missing_denylist_disables_approve_and_publish(tmp_path):
    app, config = _app(tmp_path)
    import os

    os.remove(os.environ["ARGUS_HERALD_OPSEC_DENYLIST"])
    client = TestClient(app)
    page = client.get("/drafts/1")
    assert "Privacy gate unavailable" in page.text
    assert 'formaction="/drafts/1/approve" disabled' in page.text
    refused = client.post("/drafts/1/approve", data={"csrf": _csrf(page.text)}, follow_redirects=True)
    assert "deny-list is missing" in refused.text
    store = Store(config.store_path)
    assert store.get(1).status == "pending"
    store.close()


def test_bulk_approve_skips_refused_drafts(tmp_path):
    app, config = _app(tmp_path)
    _put_hit(config)
    client = TestClient(app)
    page = client.get("/")
    result = client.post(
        "/releases/approve",
        data={"csrf": _csrf(page.text), "project": "argus-atlas", "version": "0.2.0"},
        follow_redirects=True,
    )
    assert "Approved 1 draft" in result.text and "refused twitter" in result.text
    store = Store(config.store_path)
    assert (store.get(1).status, store.get(2).status) == ("pending", "approved")
    store.close()


def test_bulk_approve_reports_what_it_approved_when_one_draft_fails(tmp_path):
    app, config = _app(tmp_path)
    store = Store(config.store_path)
    store.add_draft(
        project="argus-atlas", version="0.2.0", platform="forum", title="", body="b", link="https://example.org/"
    )
    store.close()
    client = TestClient(app)
    page = client.get("/")
    result = client.post(
        "/releases/approve",
        data={"csrf": _csrf(page.text), "project": "argus-atlas", "version": "0.2.0"},
        follow_redirects=True,
    )
    assert "Approved 2 drafts" in result.text and "Not approved: forum (No publisher named forum)" in result.text
    store = Store(config.store_path)
    assert [store.get(i).status for i in (1, 2, 3)] == ["approved", "approved", "pending"]
    store.close()


def test_compose_form_creates_a_post_group_in_the_queue(tmp_path):
    app, config = _app(tmp_path)
    client = TestClient(app)
    form = client.get("/compose")
    assert 'name="platform" value="twitter" checked' in form.text
    missing = client.post(
        "/compose", data={"csrf": _csrf(form.text), "kind": "demo", "text": "Hex map clip"}, follow_redirects=True
    )
    assert "Pick at least one destination" in missing.text and "Hex map clip" in missing.text
    made = client.post(
        "/compose",
        data={
            "csrf": _csrf(missing.text),
            "kind": "demo",
            "subject": "Realms demo",
            "text": "Hex map clip",
            "link": "https://example.org/realms",
            "platform": ["twitter", "patreon"],
        },
        follow_redirects=True,
    )
    assert "Created 2 pending drafts" in made.text
    assert "Realms demo" in made.text and 'class="kind">demo<' in made.text
    store = Store(config.store_path)
    post = [d for d in store.list_drafts() if d.kind == "demo"]
    store.close()
    assert len(post) == 2 and post[0].post_key == post[1].post_key
    approved = client.post(
        "/releases/approve", data={"csrf": _csrf(made.text), "post_key": post[0].post_key}, follow_redirects=True
    )
    assert "Approved 2 drafts for Realms demo" in approved.text


def test_digests_page_lists_releases_and_actions(tmp_path):
    from datetime import date

    from argus_herald.config import DigestSettings

    app, config = _app(tmp_path)
    off = TestClient(app).get("/digests")
    assert "Digest mode is off" in off.text

    config.digest = DigestSettings(
        anchor=date(2026, 11, 16), site_url="https://example.org/updates/", site_dir=tmp_path
    )
    store = Store(config.store_path)
    store.mark_seen("argus-lens", "0.12.0")
    store.add_release(
        project="argus-lens",
        version="0.13.0",
        released_at="2026-11-18T00:00:00+00:00",
        summary="",
        notes="### Added\n- Caption facets\n",
        url="https://pypi.org/project/argus-lens/0.13.0/",
    )
    digest_id = store.create_digest("2026-11-16", "2026-11-29", "2026-11-30T00:00:00+00:00")
    rid = store.release("argus-lens", "0.13.0")["id"]
    store.close()
    client = TestClient(app)
    page = client.get("/digests")
    assert "16–29 Nov 2026" in page.text and "suggested headline" in page.text and "Caption facets" in page.text

    rebuilt = client.post(f"/digests/rebuild/{digest_id}", data={"csrf": _csrf(page.text)}, follow_redirects=True)
    assert "Rebuilt: 2 new drafts" in rebuilt.text and (tmp_path / "2026-11-30-digest.md").exists()
    dropped = client.post(f"/digests/exclude/{rid}", data={"csrf": _csrf(rebuilt.text)}, follow_redirects=True)
    assert "Excluded argus-lens 0.13.0. Rebuild" in dropped.text and "badge-off" in dropped.text
    promoted = client.post(f"/digests/promote/{rid}", data={"csrf": _csrf(dropped.text)}, follow_redirects=True)
    assert "Promoted argus-lens 0.13.0: 2 headline drafts." in promoted.text


def test_logged_posts_page_add_edit_delete(tmp_path):
    app, config = _app(tmp_path)
    client = TestClient(app)
    page = client.get("/broadcasts")
    bad = client.post("/broadcasts", data={"csrf": _csrf(page.text), "platform": "reddit", "url": "http://x.org"})
    assert bad.status_code == 400 and "plain https://" in bad.text and 'value="reddit"' in bad.text
    added = client.post(
        "/broadcasts",
        data={
            "csrf": _csrf(bad.text),
            "platform": "reddit",
            "url": "https://www.reddit.com/r/gis/comments/abc/",
            "kind": "demo",
            "subject": "r/gis post",
        },
        follow_redirects=True,
    )
    assert "Logged the reddit post." in added.text and "r/gis post" in added.text
    edited = client.post(
        "/broadcasts/edit/1", data={"csrf": _csrf(added.text), "subject": "Atlas on r/gis"}, follow_redirects=True
    )
    assert "Atlas on r/gis" in edited.text
    deleted = client.post("/broadcasts/delete/1", data={"csrf": _csrf(edited.text)}, follow_redirects=True)
    assert "Deleted." in deleted.text and "Atlas on r/gis" not in deleted.text


def test_editing_a_logged_post_keeps_a_kind_that_left_the_list(tmp_path):
    app, config = _app(tmp_path)
    store = Store(config.store_path)
    store.log_broadcast(
        platform="reddit",
        url="https://www.reddit.com/r/gis/comments/abc/",
        kind="roundup",  # what an earlier version could have stored
        project="",
        subject="",
        text="",
        at="2026-11-20T00:00:00+00:00",
    )
    store.close()
    client = TestClient(app)
    page = client.get("/broadcasts").text
    form = page[page.index('action="/broadcasts/edit/1"') :]
    options = re.findall(r'<option value="([^"]*)"( selected)?>', form)
    # What a browser submits for the select: the selected option, else the first.
    kind = next((value for value, selected in options if selected), options[0][0])
    data = {"csrf": _csrf(page), "kind": kind, "subject": "Atlas on r/gis"}
    saved = client.post("/broadcasts/edit/1", data=data, follow_redirects=True).text
    assert "Updated." in saved and "Atlas on r/gis" in saved and "reddit · roundup" in saved
    refused = client.post("/broadcasts/edit/1", data={**data, "kind": "made-up"}, follow_redirects=True).text
    assert "Kind is one of" in refused and "reddit · roundup" in refused


def test_media_upload_alt_serve_and_handoff(tmp_path):
    from io import BytesIO

    from PIL import Image

    app, config = _app(tmp_path)
    client = TestClient(app)
    page = client.get("/drafts/1")
    assert "Add an image, GIF or clip" in page.text
    buf = BytesIO()
    exif = Image.Exif()
    exif[0x010F] = "PhoneMaker"
    Image.new("RGB", (16, 16), (0, 90, 0)).save(buf, "JPEG", exif=exif)
    added = client.post(
        "/drafts/1/media",
        data={"csrf": _csrf(page.text), "alt": "", "all_drafts": "1"},
        files={"file": ("my photo.jpg", buf.getvalue(), "image/jpeg")},
        follow_redirects=True,
    )
    assert "Attached my-photo.jpg to 2 drafts. Metadata removed: EXIF" in added.text
    assert "my-photo.jpg needs alt text" in added.text and 'formaction="/drafts/1/approve" disabled' in added.text
    store = Store(config.store_path)
    media_id = store.media(1)[0]["id"]
    store.close()
    served = client.get(f"/media/{media_id}")
    assert served.status_code == 200 and b"PhoneMaker" not in served.content
    saved = client.post(
        f"/media/{media_id}/alt", data={"csrf": _csrf(added.text), "alt": "A green square"}, follow_redirects=True
    )
    assert "Alt text saved." in saved.text and "needs alt text" not in saved.text
    client.post("/drafts/1/approve", data={"csrf": _csrf(saved.text)}, follow_redirects=True)
    published = client.post(
        "/drafts/1/publish", data={"csrf": _csrf(client.get("/drafts/1").text)}, follow_redirects=True
    )
    assert (
        "Attach these files" in published.text and f'href="/media/{media_id}" download="my-photo.jpg"' in published.text
    )
    assert client.get("/media/99999").status_code == 404


def test_reply_is_editable_and_x_shows_the_reply_step(tmp_path):

    app, config = _app(tmp_path)
    store = Store(config.store_path)
    store.conn.execute("UPDATE drafts SET reply = 'https://pypi.org/project/argus-atlas/0.2.0/' WHERE id = 1")
    store.close()
    client = TestClient(app)
    page = client.get("/drafts/1")
    assert 'name="reply"' in page.text
    saved = client.post(
        "/drafts/1/save",
        data={
            "csrf": _csrf(page.text),
            "title": "",
            "body": "Painted coastlines",
            "reply": "More: https://example.org/a",
        },
        follow_redirects=True,
    )
    assert "More: https://example.org/a" in saved.text
    client.post("/drafts/1/approve", data={"csrf": _csrf(saved.text)}, follow_redirects=True)
    published = client.post(
        "/drafts/1/publish", data={"csrf": _csrf(client.get("/drafts/1").text)}, follow_redirects=True
    )
    assert "a second step to post the link as a reply" in published.text
    done = client.post(
        "/drafts/1/confirm",
        data={"csrf": _csrf(published.text), "url": "https://x.com/dragonhound3/status/55"},
        follow_redirects=True,
    )
    assert "Post the link as a reply" in done.text and "in_reply_to=55" in done.text


def test_regenerate_is_only_for_digest_and_headline_drafts(tmp_path):
    app, config = _app(tmp_path)
    client = TestClient(app)
    page = client.get("/drafts/1")
    assert "/drafts/1/regenerate" not in page.text  # a release draft has no Regenerate button
    result = client.post("/drafts/1/regenerate", data={"csrf": _csrf(page.text)}, follow_redirects=True)
    assert "Only digest and headline drafts can be regenerated" in result.text


def test_schedule_on_approve_and_change_it(tmp_path):
    from dataclasses import replace

    from argus_herald.config import Schedule

    _app_unused, config = _app(tmp_path)
    config.destinations["twitter"] = replace(
        config.destinations["twitter"], schedule=Schedule(slots=((1, 8, 0), (4, 8, 0)))
    )
    app = create_app(config, _env())
    client = TestClient(app)
    page = client.get("/drafts/1")
    approved = client.post("/drafts/1/approve", data={"csrf": _csrf(page.text)}, follow_redirects=True)
    assert "; scheduled for " in approved.text and "Scheduled for <strong>" in approved.text
    assert 'name="when"' in approved.text
    custom = client.post(
        "/drafts/1/schedule", data={"csrf": _csrf(approved.text), "at": "2099-03-04T05:06"}, follow_redirects=True
    )
    assert "Scheduled for Wed 04 Mar 05:06 UTC." in custom.text
    past = client.post(
        "/drafts/1/schedule", data={"csrf": _csrf(custom.text), "at": "2001-01-01T00:00"}, follow_redirects=True
    )
    assert "That time has passed" in past.text
    cleared = client.post("/drafts/1/schedule", data={"csrf": _csrf(past.text), "when": "clear"}, follow_redirects=True)
    assert "Unscheduled." in cleared.text and "Not scheduled" in cleared.text


def test_removing_media_sends_an_approved_draft_back_to_review(tmp_path):
    from PIL import Image

    from argus_herald.models import APPROVED, PENDING
    from argus_herald.workflow import attach_media

    app, config = _app(tmp_path)
    client = TestClient(app)
    Image.new("RGB", (16, 16), (0, 90, 0)).save(tmp_path / "shot.png")
    store = Store(config.store_path)
    (media_id,) = attach_media(store, config.media_root, 1, tmp_path / "shot.png", "A green square")
    assert store.transition(1, (PENDING,), APPROVED) is not None
    store.close()
    page = client.get("/drafts/1")
    removed = client.post(f"/media/{media_id}/remove", data={"csrf": _csrf(page.text)}, follow_redirects=True)
    assert "Removed shot.png" in removed.text
    store = Store(config.store_path)
    assert store.media(1) == [] and store.get(1).status == PENDING  # the post changed: approve it again
    store.close()


def test_public_url_drops_a_url_that_does_not_parse():
    assert _public_url("http://[::1") is None
    assert _public_url("https://[zz]/x") is None
    assert _public_url("https://example.org/a?b=1") == "https://example.org/a?b=1"


def test_an_unknown_action_is_refused_rather_than_approved(tmp_path):
    from argus_herald.ui.app import _perform
    from argus_herald.workflow import ReviewError

    config = _config(tmp_path)
    _seed(config)
    store = Store(config.store_path)
    try:
        publishers = {p.id: p for p in load_publishers()}
        draft = store.get(2)
        with pytest.raises(ReviewError, match="Unknown action"):
            _perform(store, publishers["patreon"], draft, {}, "aprove", {"env": _env()}, config)
        assert store.get(2).status == "pending"
    finally:
        store.close()


def test_changing_the_reviewer_token_signs_out_existing_sessions(tmp_path):
    config = _config(tmp_path)
    _seed(config)
    client = TestClient(create_app(config, _env("old-token")), follow_redirects=False)
    login = client.get("/login")
    client.post("/login", data={"csrf": _csrf(login.text), "token": "old-token"})
    assert client.get("/").status_code == 200
    cookies = dict(client.cookies)
    rotated = TestClient(create_app(config, _env("new-token")), follow_redirects=False, cookies=cookies)
    assert rotated.get("/").headers["location"] == "/login"
    same = TestClient(create_app(config, _env("old-token")), follow_redirects=False, cookies=cookies)
    assert same.get("/").status_code == 200


def test_a_generated_session_secret_survives_a_restart(tmp_path):
    config = _config(tmp_path)
    _seed(config)
    env = {k: v for k, v in _env("s3cret").items() if k != "ARGUS_HERALD_UI_SECRET"}
    client = TestClient(create_app(config, env), follow_redirects=False)
    login = client.get("/login")
    client.post("/login", data={"csrf": _csrf(login.text), "token": "s3cret"})
    restarted = TestClient(create_app(config, env), follow_redirects=False, cookies=dict(client.cookies))
    assert restarted.get("/").status_code == 200
    kept = config.store_path.parent / "ui-secret"
    assert kept.stat().st_mode & 0o777 == 0o600


def test_an_empty_session_secret_file_is_replaced_not_given_up_on(tmp_path):
    from argus_herald.ui.app import _session_secret

    config = _config(tmp_path)
    kept = config.store_path.parent / "ui-secret"
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_text("", encoding="utf-8")  # a crash between creating the file and writing it
    first = _session_secret(config, {})
    assert first and _session_secret(config, {}) == first  # kept from now on, not one per process
    assert kept.read_text(encoding="utf-8").strip() == first
    assert kept.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in kept.parent.iterdir() if p.name.startswith(".ui-secret-")] == []


def test_paste_handoff_without_a_url_does_not_point_at_patreon(tmp_path):
    from argus_herald.platforms import PatreonPublisher
    from argus_herald.ui.app import _draft_context

    class Forum(PatreonPublisher):
        id = "forum"
        label = "Forum"
        home_url = None

    config = _config(tmp_path)
    store = Store(config.store_path)
    try:
        draft_id, _ = store.add_draft(
            project="argus-atlas", version="0.2.0", platform="forum", title="t", body="b", link="l"
        )
        store.conn.execute("UPDATE drafts SET status = 'handed_off' WHERE id = ?", (draft_id,))
        store.conn.commit()
        draft = store.get(draft_id)
    finally:
        store.close()
    assert _draft_context(config, draft, Forum())["handoff"]["url"] is None
    assert _draft_context(config, draft, PatreonPublisher())["handoff"]["url"] == "https://www.patreon.com"


def test_an_unknown_action_is_refused_before_any_edit_is_stored(tmp_path):
    import pytest

    from argus_herald.platforms import TwitterPublisher
    from argus_herald.ui.app import _perform
    from argus_herald.workflow import ReviewError

    config = _config(tmp_path)
    _seed(config)
    store = Store(config.store_path)
    try:
        draft = store.get(1)
        form = {"title": draft.title, "body": "Changed by a stale form", "reply": draft.reply}
        with pytest.raises(ReviewError, match="Unknown action"):
            _perform(store, TwitterPublisher(), draft, form, "aprove", {}, config)
        after = store.get(1)
        assert (after.body, after.edited) == (draft.body, draft.edited)
    finally:
        store.close()


@pytest.mark.parametrize(
    ("host", "served"),
    [
        ("127.0.0.1:8787", True),
        ("localhost:8787", True),
        ("[::1]:8787", True),
        ("testserver", True),
        ("rebound.example:8787", False),
        ("127.0.0.1.rebound.example", False),
        ("", False),
    ],
)
def test_without_a_token_only_this_machines_own_names_are_answered(tmp_path, host, served):
    """DNS rebinding: a page whose own name now resolves to 127.0.0.1 sends that name in Host."""
    app, _config = _app(tmp_path)
    client = TestClient(app)
    page = client.get("/drafts/1", headers={"host": host})
    assert (page.status_code == 200) is served
    if not served:
        csrf = _csrf(client.get("/drafts/1").text)
        refused = client.post("/drafts/1/approve", data={"csrf": csrf}, headers={"host": host})
        assert refused.status_code == 400
        store = Store(_config.store_path)
        assert store.get(1).status == "pending"
        store.close()


def test_with_a_token_any_host_reaches_the_login(tmp_path):
    app, _config = _app(tmp_path, token="tok")
    page = TestClient(app, follow_redirects=False).get("/", headers={"host": "herald.example:8787"})
    assert page.status_code == 303 and page.headers["location"] == "/login"


def test_a_malformed_ui_url_still_starts_the_ui_on_loopback_names(tmp_path):
    config = _config(tmp_path)
    _seed(config)
    app = create_app(config, _env() | {"ARGUS_HERALD_UI_URL": "http://[::1"})
    assert TestClient(app).get("/drafts/1", headers={"host": "127.0.0.1:8787"}).status_code == 200


def test_a_publish_that_may_be_out_asks_before_publishing_again(tmp_path, monkeypatch):
    from argus_herald.models import PublishResult
    from argus_herald.ui import app as ui_app

    app, config = _app(tmp_path)
    store = Store(config.store_path)
    store.conn.execute("UPDATE drafts SET status = 'failed' WHERE id = 1")
    store.close()
    client = TestClient(app)
    assert "It isn't out: publish again" not in client.get("/drafts/1").text
    monkeypatch.setattr(ui_app, "outcome_unknown", lambda publisher, draft: True)
    page = client.get("/drafts/1")
    assert 'name="retry_unknown" value="1"' in page.text
    asked = []

    def publish(store, publisher, draft, env, http, *, gate, retry_unknown=False):
        asked.append(retry_unknown)
        return PublishResult(external_id=None, detail="Posted")

    monkeypatch.setattr(ui_app, "publish_draft", publish)
    client.post("/drafts/1/publish", data={"csrf": _csrf(page.text)}, follow_redirects=True)
    client.post("/drafts/1/publish", data={"csrf": _csrf(page.text), "retry_unknown": "1"}, follow_redirects=True)
    assert asked == [False, True]


def test_a_link_that_is_not_http_is_never_rendered_as_an_href(tmp_path):
    """A feed or GitHub item's link reaches the draft as data. A "javascript:" link must not become a
    clickable href in the review UI, on the draft page or in the queue."""
    app, config = _app(tmp_path)
    store = Store(config.store_path)
    draft_id, _ = store.add_draft(
        project="feed-item",
        version="1",
        platform="twitter",
        title="",
        body="hello",
        link="javascript:alert(document.cookie)",
    )
    store.close()
    client = TestClient(app)
    for page in (client.get(f"/drafts/{draft_id}"), client.get("/")):
        assert page.status_code == 200
        assert "<span" in page.text and "javascript:alert(document.cookie)</span>" in page.text  # shown as text
        assert 'href="javascript' not in page.text and 'href=""' not in page.text
    assert 'href="https://pypi.org/project/argus-atlas/0.2.0/"' in client.get("/drafts/1").text
    from argus_herald.ui.app import http_url

    for bad in ("javascript:x", " https://e.org", "https://e.org\n", "data:text/html,x", "//e.org", None, 3):
        assert http_url(bad) == ""
    assert http_url("HTTPS://e.org/a?b=1") == "HTTPS://e.org/a?b=1"


def test_a_websocket_from_a_foreign_host_is_closed_not_answered_with_http(tmp_path):
    """The Host guard covers websockets too: a rebinding page's socket is closed with 1008 (policy),
    not sent HTTP response messages, which a websocket scope can't carry."""
    from starlette.websockets import WebSocketDisconnect

    app, _config = _app(tmp_path)
    client = TestClient(app)
    with (
        pytest.raises(WebSocketDisconnect) as closed,
        client.websocket_connect("/ws", headers={"host": "attacker.example"}),
    ):
        pass
    assert closed.value.code == 1008
