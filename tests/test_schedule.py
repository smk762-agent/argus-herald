import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from argus_herald.config import ConfigError, Destination, Schedule, load_config
from argus_herald.models import Post, PublishResult
from argus_herald.platforms import DiscordPublisher, PatreonPublisher, TwitterPublisher
from argus_herald.schedule import choose, free_slots, iso, next_due_in, parse, publish_due, slot_times, suggest
from argus_herald.store import Store
from argus_herald.workflow import approve, compose, edit_draft

UTC = UTC
NOW = datetime(2026, 11, 23, 9, 0, tzinfo=UTC)  # a Monday
TUE_FRI = Schedule(slots=((1, 8, 0), (4, 8, 0)), min_gap_hours=24)


def x(schedule=TUE_FRI):
    return TwitterPublisher().configure(Destination(schedule=schedule))


def test_config(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text(
        "pypi: {projects: [a]}\ndestinations:\n  twitter:\n    schedule:\n"
        "      slots: [Tue 08:00, friday 8:00]\n      offset_minutes: 15\n",
        encoding="utf-8",
    )
    sched = load_config(path).destinations["twitter"].schedule
    assert sched.slots == ((1, 8, 0), (4, 8, 0)) and sched.offset_minutes == 15 and sched.grace_hours == 6
    for bad in (
        "{slots: []}",
        "{slots: [Tue 25:00]}",
        "{slots: [Someday 08:00]}",
        "{slots: [Tue 08:00], grace_hours: -1}",
    ):
        path.write_text(f"pypi: {{projects: [a]}}\ndestinations:\n  twitter:\n    schedule: {bad}\n", encoding="utf-8")
        with pytest.raises(ConfigError):
            load_config(path)


def test_slots_respect_gap_and_offset(tmp_path):
    assert [w.isoformat() for w in list(slot_times(TUE_FRI, NOW))[:3]] == [
        "2026-11-24T08:00:00+00:00",
        "2026-11-27T08:00:00+00:00",
        "2026-12-01T08:00:00+00:00",
    ]
    store = Store(tmp_path / "s.sqlite")
    draft_id, _ = store.add_draft(project="p", version="1", platform="twitter", title="", body="b", link="l")
    store.transition(draft_id, ("pending",), "approved")
    store.set_publish_at(draft_id, "2026-11-24T08:00:00+00:00")
    assert free_slots(store, "twitter", TUE_FRI, NOW, count=2)[0].isoformat() == "2026-11-27T08:00:00+00:00"
    assert free_slots(store, "twitter", TUE_FRI, NOW, ignore=draft_id)[0].isoformat() == "2026-11-24T08:00:00+00:00"
    shifted = Schedule(slots=TUE_FRI.slots, offset_minutes=30)
    assert free_slots(store, "patreon", shifted, NOW)[0].isoformat() == "2026-11-24T08:30:00+00:00"
    store.close()


def test_choosing_again_for_a_scheduled_draft_does_not_count_its_own_slot_as_taken(tmp_path):
    store = Store(tmp_path / "s.sqlite")
    draft_id, _ = store.add_draft(project="p", version="1", platform="twitter", title="", body="b", link="l")
    store.transition(draft_id, ("pending",), "approved")
    store.set_publish_at(draft_id, "2026-11-24T08:00:00+00:00")
    assert choose(store, store.get(draft_id), TUE_FRI, NOW).isoformat() == "2026-11-24T08:00:00+00:00"
    store.close()


def test_approve_schedules_and_siblings_line_up(tmp_path, gate):
    store = Store(tmp_path / "s.sqlite")
    ids = compose(store, [TwitterPublisher(), PatreonPublisher()], Post("demo", "Atlas", "Coastlines", "https://e.org"))
    tw = approve(store, x(), ids[0], None, gate=gate)
    assert tw.publish_at is not None and parse(tw.publish_at).weekday() in (1, 4)
    patreon_sched = Schedule(slots=((2, 12, 0),), offset_minutes=20, min_gap_hours=1)
    pa = PatreonPublisher().configure(Destination(schedule=patreon_sched))
    pa_approved = approve(store, pa, ids[1], None, gate=gate, schedules={"twitter": TUE_FRI})
    assert parse(pa_approved.publish_at) == parse(tw.publish_at) + timedelta(minutes=20)  # together, own offset
    edit_draft(store, x(), ids[0], "", "Coastlines, painted")
    assert store.get(ids[0]).publish_at is None and store.get(ids[0]).status == "pending"
    assert approve(store, x(), ids[0], None, gate=gate, schedule=False).publish_at is None
    store.close()


def test_publish_due_hands_off_posts_and_skips_missed(tmp_path, gate):
    store = Store(tmp_path / "s.sqlite")
    made = {}
    for platform in ("twitter", "patreon", "discord"):
        made[platform], _ = store.add_draft(
            project="p", version="1", platform=platform, title="t", body="hello", link="l"
        )
        store.transition(made[platform], ("pending",), "approved")
    store.set_publish_at(made["twitter"], iso(NOW - timedelta(minutes=10)))
    store.set_publish_at(made["patreon"], iso(NOW - timedelta(hours=7)))  # beyond the 6 h grace
    store.set_publish_at(made["discord"], iso(NOW + timedelta(hours=2)))
    pubs = {"twitter": TwitterPublisher(), "patreon": PatreonPublisher(), "discord": DiscordPublisher()}
    results = publish_due(store, pubs, {}, {}, None, gate, NOW)
    assert {(r.draft.platform, r.kind) for r in results} == {("twitter", "handed_off"), ("patreon", "missed")}
    assert store.get(made["twitter"]).status == "handed_off"
    missed = store.get(made["patreon"])
    assert missed.status == "approved" and missed.publish_at is None
    assert missed.error.startswith("Missed its slot") and "the watcher wasn't running" in missed.error
    assert store.get(made["discord"]).status == "approved"
    assert next_due_in(store, NOW) == pytest.approx(7200)
    later = publish_due(store, pubs, {}, {}, None, None, NOW + timedelta(hours=3))
    assert [(r.kind, r.detail.split(";")[0]) for r in later] == [("failed", "privacy gate unavailable")]
    store.close()


def test_one_due_draft_failing_does_not_stop_the_rest(tmp_path, gate):
    """A timeout (HttpError) or a publisher's own bug costs that draft alone: the drafts after it are
    still published, and every result is reported."""
    from argus_herald.http import HttpError

    class TimesOut(TwitterPublisher):
        def publish(self, draft, env, http):
            raise HttpError("POST", "https://api.x.com/2/tweets", 0)

    class Broken(DiscordPublisher):
        def publish(self, draft, env, http):
            raise KeyError("id")

    store = Store(tmp_path / "s.sqlite")
    made = {}
    for minutes, platform in ((30, "twitter"), (20, "discord"), (10, "patreon")):
        made[platform], _ = store.add_draft(
            project="p", version="1", platform=platform, title="t", body="hello", link="l"
        )
        store.transition(made[platform], ("pending",), "approved")
        store.set_publish_at(made[platform], iso(NOW - timedelta(minutes=minutes)))
    pubs = {"twitter": TimesOut("api"), "discord": Broken(), "patreon": PatreonPublisher()}
    results = publish_due(store, pubs, {}, {}, None, gate, NOW)
    assert [(r.draft.platform, r.kind) for r in results] == [
        ("twitter", "failed"),
        ("discord", "failed"),
        ("patreon", "handed_off"),
    ]
    assert "HTTP" in results[0].detail and "KeyError" in results[1].detail
    assert [store.get(made[p]).status for p in ("twitter", "discord", "patreon")] == ["failed", "failed", "handed_off"]
    store.close()


def test_cli_schedule_commands(tmp_path, capsys):
    from argus_herald.cli import main

    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "pypi: {projects: [demo]}\ndestinations:\n  twitter:\n    schedule: {slots: [Tue 08:00, Fri 08:00]}\n",
        encoding="utf-8",
    )
    base = ["--config", str(cfg), "--env", str(tmp_path / "no.env"), "--store", str(tmp_path / "s.sqlite")]
    store = Store(tmp_path / "s.sqlite")
    draft_id, _ = store.add_draft(project="demo", version="1", platform="twitter", title="", body="hello", link="l")
    store.close()
    assert main([*base, "schedule", str(draft_id)]) == 2  # not approved yet
    assert main([*base, "approve", str(draft_id)]) == 0
    assert "scheduled for 20" in capsys.readouterr().out
    assert main([*base, "schedule", str(draft_id), "--at", "2099-01-02T03:04Z"]) == 0
    assert main([*base, "scheduled"]) == 0 and "2099-01-02T03:04:00+00:00  #1" in capsys.readouterr().out
    assert main([*base, "schedule", str(draft_id), "--at", "2001-01-01T00:00Z"]) == 2
    assert main([*base, "schedule", str(draft_id), "--clear"]) == 0
    assert main([*base, "scheduled"]) == 0 and "Nothing scheduled." in capsys.readouterr().out


def test_suggest(tmp_path):
    db = tmp_path / "metrics.sqlite"
    assert "run argus-herald collect" in suggest(db)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE events (kind, source, project, version, at, url, detail)")
    assert "No post engagement" in suggest(db)
    conn.execute(
        "CREATE TABLE post_metrics (platform, external_id, fetched_at, likes, reposts, replies, quotes, impressions)"
    )
    # Four Friday-morning posts that did well, three Tuesday-evening posts that didn't.
    posts = [(datetime(2026, 12, 4, 8, tzinfo=UTC) + timedelta(weeks=w), 10) for w in range(4)]
    posts += [(datetime(2026, 12, 1, 18, tzinfo=UTC) + timedelta(weeks=w), 1) for w in range(3)]
    for i, (when, likes) in enumerate(posts):
        url = f"https://bsky.app/p/{i}"
        conn.execute("INSERT INTO events VALUES ('broadcast', 'bluesky', '', '', ?, ?, '')", (when.isoformat(), url))
        conn.execute("INSERT INTO post_metrics VALUES ('bluesky', ?, 't', ?, 0, 0, 0, 0)", (url, likes))
    conn.commit()
    report = suggest(db)
    assert report.startswith("bluesky: 7 posts") and "Try a slot around Fri 08:00 UTC (based on 4 posts" in report


def test_suggest_reads_a_metrics_file_whose_path_has_uri_characters(tmp_path):
    folder = tmp_path / "metrics" / "odd?name#100%"
    folder.mkdir(parents=True)
    db = folder / "metrics.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE events (kind, source, project, version, at, url, detail)")
    conn.execute("CREATE TABLE post_metrics (platform, external_id, likes, reposts, replies, quotes)")
    conn.close()
    assert suggest(db) == "No published posts have engagement data yet."
    assert [p.name for p in folder.parent.iterdir()] == [folder.name]  # nothing opened by mistake


def test_suggest_closes_its_connection_on_every_return(tmp_path, monkeypatch):
    db = tmp_path / "metrics.sqlite"
    sqlite3.connect(db).close()  # no post_metrics table: an early return
    opened = []
    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        opened.append(real_connect(*args, **kwargs))
        return opened[-1]

    monkeypatch.setattr("argus_herald.schedule.sqlite3.connect", connect)
    assert "No post engagement" in suggest(db)
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].execute("SELECT 1")


def test_a_due_draft_that_cannot_be_sent_alerts_once_per_reason(tmp_path, monkeypatch, gate):
    """The watcher passes every 30 s while a draft is overdue. A draft with no publisher, or with the
    gate missing, stays due within its grace, but its reason is reported once, not on every pass."""
    import types

    from argus_herald import cli
    from argus_herald.privacy import GateUnavailable

    store = Store(tmp_path / "s.sqlite")
    draft_id, _ = store.add_draft(project="p", version="1", platform="twitter", title="t", body="hello", link="l")
    store.transition(draft_id, ("pending",), "approved")
    store.set_publish_at(draft_id, iso(datetime.now(UTC) - timedelta(minutes=10)))
    alerts, gates = [], [gate]

    def load_gate(privacy, env):
        if gates[0] is None:
            raise GateUnavailable("missing")
        return gates[0]

    monkeypatch.setattr(cli, "configured_publishers", lambda config: {})
    monkeypatch.setattr(cli, "_schedules", lambda config: {})
    monkeypatch.setattr(cli, "load_gate", load_gate)
    monkeypatch.setattr(cli, "_notify_text", lambda title, text: alerts.append((title, text)))
    config = types.SimpleNamespace(privacy=None)
    for _ in range(3):
        cli._publish_due(config, store, None)
    assert alerts == [("Scheduled post needs you", "twitter: p 1: failed")]
    assert store.get(draft_id).error.endswith(" UTC not sent: no publisher for twitter")
    assert store.get(draft_id).publish_at is not None  # still tried again until its grace ends
    monkeypatch.setattr(cli, "configured_publishers", lambda config: {"twitter": TwitterPublisher()})
    gates[0] = None
    cli._publish_due(config, store, None)
    cli._publish_due(config, store, None)
    assert len(alerts) == 2  # a new reason is a new alert, once
    store.close()


def test_two_approvals_at_once_never_take_the_same_slot(tmp_path, gate, monkeypatch):
    """The UI and the CLI are two connections to one store. While one approval is choosing its slot,
    the other waits for it, then sees that slot taken and keeps the gap."""
    import threading

    from argus_herald import schedule

    path = tmp_path / "s.sqlite"
    store = Store(path)
    ids = []
    for version in ("1", "2"):
        draft_id, _ = store.add_draft(project="p", version=version, platform="twitter", title="", body="hi", link="l")
        ids.append(draft_id)
    store.close()
    real, chose, go = schedule.choose, threading.Event(), threading.Event()

    def slow_choose(*args):
        when = real(*args)
        if threading.current_thread().name == "first":
            chose.set()
            go.wait(5)  # hold the slot it chose while the second approval runs
        return when

    monkeypatch.setattr(schedule, "choose", slow_choose)
    errors = []

    def run(draft_id):
        own = Store(path)
        try:
            approve(own, x(), draft_id, None, gate=gate)
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)
        finally:
            own.close()

    first = threading.Thread(target=run, args=(ids[0],), name="first")
    second = threading.Thread(target=run, args=(ids[1],), name="second")
    first.start()
    assert chose.wait(5)
    second.start()
    second.join(0.5)  # unguarded, the second approval finishes here with the same slot
    go.set()
    first.join(10)
    second.join(10)
    assert errors == []
    store = Store(path)
    slots = sorted(parse(store.get(i).publish_at) for i in ids)
    store.close()
    assert slots[1] - slots[0] >= timedelta(hours=24)


def _due(store, note=None, minutes=10):
    draft_id, _ = store.add_draft(project="p", version="1", platform="twitter", title="", body="hello", link="l")
    store.transition(draft_id, ("pending",), "approved", note=note)
    store.set_publish_at(draft_id, iso(NOW - timedelta(minutes=minutes)))
    return draft_id


def test_a_late_send_keeps_the_approvers_note_and_drops_the_reason_it_was_late(tmp_path, gate):
    store = Store(tmp_path / "s.sqlite")
    draft_id = _due(store, note="checked by a person")
    publish_due(store, {}, {}, {}, None, gate, NOW)
    waiting = store.get(draft_id)
    assert waiting.note == "checked by a person" and "no publisher for twitter" in waiting.error

    class Posts(TwitterPublisher):
        def publish(self, draft, env, http):
            return PublishResult(external_id="1", detail="Posted")

    results = publish_due(store, {"twitter": Posts("api")}, {}, {}, None, gate, NOW)
    sent = store.get(draft_id)
    assert [r.kind for r in results] == ["published"]
    assert (sent.status, sent.note, sent.error) == ("published", "checked by a person", None)
    store.close()


def test_the_same_reason_at_a_new_slot_is_a_new_alert_and_a_missed_slot_names_it(tmp_path, gate):
    store = Store(tmp_path / "s.sqlite")
    draft_id = _due(store, note="mine")
    assert [publish_due(store, {}, {}, {}, None, gate, NOW)[0].repeat for _ in range(2)] == [False, True]
    store.set_publish_at(draft_id, iso(NOW - timedelta(minutes=5)))
    assert store.get(draft_id).error is None  # rescheduled: the old slot's reason is gone
    assert [publish_due(store, {}, {}, {}, None, gate, NOW)[0].repeat for _ in range(2)] == [False, True]
    (missed,) = publish_due(store, {}, {}, {}, None, gate, NOW + timedelta(hours=7))
    draft = store.get(draft_id)
    assert missed.kind == "missed" and draft.error == missed.detail and draft.note == "mine"
    assert "(no publisher for twitter)" in draft.error and "wasn't running" not in draft.error
    store.close()


def test_a_due_draft_the_gate_refuses_is_reported_once(tmp_path, private_denylist):
    """The deny-list can gain a term after approval: the draft stays due, and the refusal isn't a new alert
    on every pass."""
    from argus_herald.privacy import Gate

    store = Store(tmp_path / "s.sqlite")
    draft_id = _due(store)
    pubs = {"twitter": TwitterPublisher()}
    results = [publish_due(store, pubs, {}, {}, None, Gate(deny_terms=["hello"]), NOW)[0] for _ in range(2)]
    assert [(r.kind, r.repeat) for r in results] == [("failed", False), ("failed", True)]
    assert store.get(draft_id).status == "approved"
    store.close()
