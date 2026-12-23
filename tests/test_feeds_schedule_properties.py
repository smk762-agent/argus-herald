"""Property tests for reading feeds and for choosing publish times (#89).

``parse_atom`` reads bytes from a server: whatever they are, it returns entries oldest first or raises
``ValueError``, the one error the pollers skip a feed on. ``free_slots`` is compared with a brute-force search
over every minute-slot in the look-ahead (a differential test): each offered time is later than now plus the
lead, on a configured slot, and at least the minimum gap from every time already taken. ``choose`` keeps the
same distances when it gives a draft its post's shared time."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from random import Random
from xml.sax.saxutils import escape, quoteattr

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from argus_herald.config import Schedule
from argus_herald.feeds import FeedSource, parse_atom
from argus_herald.schedule import LEAD, LOOKAHEAD_WEEKS, choose, free_slots, iso
from argus_herald.store import Store
from argus_herald.workflow import poll_feeds

# ── parse_atom ──────────────────────────────────────────────────────────────

# Text an XML 1.0 document may hold.
xml_text = st.text(
    st.characters(codec="utf-8", exclude_categories=["Cs", "Cc"], exclude_characters="￾￿") | st.sampled_from("\n\t"),
    max_size=30,
)  # fmt: skip
stamps = st.one_of(
    st.datetimes(
        min_value=datetime(1, 1, 2), max_value=datetime(9999, 12, 30), timezones=st.timezones() | st.none()
    ).map(lambda when: when.isoformat()),
    st.datetimes(min_value=datetime(2020, 1, 1), max_value=datetime(2030, 1, 1)).map(lambda w: w.isoformat() + "Z"),
    st.sampled_from(["", "2026-11-23", "not a date", "0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00",
                     "2024-01-01T06:00:00Z", "2024-01-01T10:00:00+05:00", "2024-01-01T05:00:00"]),
)  # fmt: skip


@st.composite
def entries(draw: st.DrawFn) -> dict:
    return {
        "id": draw(st.one_of(st.just(""), st.from_regex(r"[a-z]{1,6}:[a-z0-9]{1,6}", fullmatch=True))),
        "title": draw(xml_text),
        "link": draw(st.one_of(st.none(), st.just(""), st.from_regex(r"https://[a-z]{1,8}\.org/[a-z0-9]{0,6}", fullmatch=True))),
        "rel": draw(st.sampled_from([None, "alternate", "self", "enclosure"])),
        "published": draw(st.one_of(st.none(), stamps)),
        "updated": draw(st.one_of(st.none(), stamps)),
        "summary": draw(st.one_of(st.none(), xml_text)),
        "categories": draw(st.lists(st.sampled_from(["note", "Release", " digest ", ""]), max_size=3)),
    }  # fmt: skip


def _entry_xml(entry: dict) -> str:
    parts = [f"<id>{escape(entry['id'])}</id>", f"<title>{escape(entry['title'])}</title>"]
    if entry["link"] is not None:
        rel = f" rel={quoteattr(entry['rel'])}" if entry["rel"] else ""
        parts.append(f"<link{rel} href={quoteattr(entry['link'])}/>")
    for tag in ("published", "updated", "summary"):
        if entry[tag] is not None:
            parts.append(f"<{tag}>{escape(entry[tag])}</{tag}>")
    parts += [f"<category term={quoteattr(term)}/>" for term in entry["categories"]]
    return "<entry>" + "".join(parts) + "</entry>"


def _feed_xml(items: list[dict]) -> bytes:
    body = "".join(_entry_xml(entry) for entry in items)
    return f'<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom">{body}</feed>'.encode()


def _instant(stamp: str) -> datetime | None:
    """The test's own reading of a timestamp: an instant, or None when it isn't one."""
    try:
        when = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _kept(entry: dict) -> bool:
    return bool(entry["id"].strip() and entry["link"] and entry["rel"] in (None, "alternate"))


_BARE = {"title": "", "link": "https://a.org/", "rel": None, "updated": None, "summary": None, "categories": []}


@given(st.lists(entries(), max_size=8), st.randoms(use_true_random=False))
# Pinned (#89): the earliest instant a timestamp can name still comes after an entry with no date.
@example(
    [{"id": "a:0", "published": "0001-01-01T00:00:00+14:00", **_BARE}, {"id": "a:1", "published": None, **_BARE}],
    Random(0),
)
def test_a_feed_comes_back_oldest_first_whatever_order_it_was_written_in(items: list[dict], rnd) -> None:
    got = parse_atom(_feed_xml(items))
    # Every entry with an id and a link is there, and no other.
    assert sorted(item.id for item in got) == sorted(entry["id"].strip() for entry in items if _kept(entry))
    for item in got:
        assert item.title == " ".join(item.title.split())
        assert all(term == term.strip().lower() for term in item.categories)
    # Undated entries first, then by instant: an offset never puts a later entry before an earlier one.
    whens = [_instant(item.published) for item in got]
    dated = [when for when in whens if when is not None]
    assert whens == [None] * (len(whens) - len(dated)) + dated
    assert dated == sorted(dated)
    # The order in the document doesn't decide the result (ties aside).
    shuffled = list(items)
    rnd.shuffle(shuffled)
    again = parse_atom(_feed_xml(shuffled))
    assert sorted(map(repr, again)) == sorted(map(repr, got))
    assert [_instant(i.published) for i in again] == whens


ENCODINGS = ["utf-8", "UTF-16", "latin-1", "ascii", "rot13", "hex", "base64", "utf-7", "big5", "idna", "undefined",
             "punycode", "cp037", "mbcs", "unicode_escape", "nope", ""]  # fmt: skip
XML_PIECES = [
    b'<feed xmlns="http://www.w3.org/2005/Atom">', b"</feed>", b"<entry>", b"</entry>", b"<id>a</id>", b"<feed>",
    b'<link href="https://e.org/a"/>', b"<published>2026-01-01T00:00:00Z</published>", b"<!DOCTYPE feed>",
    b'<!DOCTYPE x [<!ENTITY a "b">]>', b"&a;", b"<![CDATA[", b"]]>", b"<!--", b"-->", b"<html><body>502 Bad Gateway",
    b"\xff\xfe", b"\xef\xbb\xbf", b"\x00", b"<", b">", b"&", b" ", b"<title>t</title>", b"<?xml version='1.0'?>",
]  # fmt: skip
declarations = st.sampled_from(ENCODINGS).map(lambda enc: f'<?xml version="1.0" encoding="{enc}"?>'.encode())
documents = st.one_of(
    st.binary(max_size=200),
    st.lists(st.one_of(st.sampled_from(XML_PIECES), declarations, st.binary(max_size=8)), max_size=12).map(b"".join),
    st.tuples(declarations, st.lists(entries(), max_size=3).map(_feed_xml)).map(b"".join),
    # A real feed with a piece cut out or a few bytes dropped in.
    st.tuples(st.lists(entries(), max_size=3).map(_feed_xml), st.integers(0, 400), st.integers(0, 40), st.binary(max_size=6)).map(
        lambda t: t[0][: t[1]] + t[3] + t[0][t[1] + t[2] :]
    ),
)  # fmt: skip


# Python's unicode_escape codec warns about "\]" when expat tries it on every byte; that is not what is tested.
_quiet = pytest.mark.filterwarnings("ignore:invalid escape sequence:DeprecationWarning")


@_quiet
@given(documents)
# Pinned (#89): a body that isn't XML, and an encoding name Python has no text codec for, are refused the
# same way as every other feed that can't be read.
@example(b"<html><body>502 Bad Gateway")
@example(b'<?xml version="1.0" encoding="rot13"?><feed xmlns="http://www.w3.org/2005/Atom"/>')
@example(b'<?xml version="1.0" encoding="hex"?><feed xmlns="http://www.w3.org/2005/Atom"/>')
@example(b"")
@example(b"<feed/>")
def test_parse_atom_reads_any_bytes_or_raises_value_error(body: bytes) -> None:
    try:
        items = parse_atom(body)
    except ValueError:
        return
    whens = [_instant(item.published) for item in items]
    dated = [when for when in whens if when is not None]
    assert whens == [None] * (len(whens) - len(dated)) + dated and dated == sorted(dated)
    assert all(item.id and item.link for item in items)


_EMPTY_FEED = b'<feed xmlns="http://www.w3.org/2005/Atom"/>'


class _OneBody:
    """Serves the body under test at the first feed's URL and a readable, empty feed everywhere else."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    def request(self, method, url, body=None, headers=None):
        return 200, self.body if url == "https://example.org/feed.xml" else _EMPTY_FEED


@pytest.fixture(scope="module")
def store(tmp_path_factory) -> Store:
    made = Store(tmp_path_factory.mktemp("properties") / "state.sqlite")
    yield made
    made.close()


@_quiet
@given(documents)
@example(b"<html><body>502 Bad Gateway")
def test_a_feed_that_cannot_be_read_is_one_error_event_not_the_end_of_the_poll(store: Store, body: bytes) -> None:
    store.conn.execute("DELETE FROM feed_items")
    store.conn.execute("DELETE FROM feed_sources")  # a first read each time
    feeds = [
        FeedSource("site", "https://example.org/feed.xml", "note"),
        FeedSource("after", "https://example.org/after.xml", "note"),  # the poll must still reach this one
    ]
    config = type("Config", (), {"feeds": feeds})()
    events = poll_feeds(config, store, _OneBody(body), [], draft=False)
    assert [(event.kind, event.project) for event in events] in (
        [("error", "site"), ("baseline", "after")],
        [("baseline", "site"), ("baseline", "after")],
    )


# ── free_slots and choose ───────────────────────────────────────────────────

slot_lists = st.lists(
    st.tuples(st.integers(0, 6), st.integers(0, 23), st.sampled_from([0, 15, 30, 59])), min_size=1, max_size=4
).map(lambda slots: tuple(sorted(set(slots))))  # sorted and unique, as the config loader stores them
schedules = st.builds(
    Schedule,
    slots=slot_lists,
    min_gap_hours=st.sampled_from([0, 0.5, 1, 6, 12, 24, 36, 72, 168]).map(float),
    offset_minutes=st.integers(-180, 180),
)
zones = st.sampled_from([UTC, timezone(timedelta(hours=5, minutes=30)), timezone(timedelta(hours=-8))])
nows = st.datetimes(min_value=datetime(2026, 1, 1), max_value=datetime(2027, 12, 31), timezones=zones)
# When other posts are: minutes from now, from three days back to five weeks ahead.
minutes_away = st.integers(-3 * 24 * 60, 35 * 24 * 60)
others = st.lists(
    st.tuples(st.sampled_from(["x", "x", "y"]), st.sampled_from(["approved", "published", "handed_off", "pending"]), minutes_away),
    max_size=8,
)  # fmt: skip


def _fill(store: Store, now: datetime, rows: list[tuple[str, str, int]]) -> list[tuple[int, str, str, datetime]]:
    """Put drafts in the store as (platform, status, minutes from now). Returns (id, platform, status, time)."""
    store.conn.execute("DELETE FROM drafts")
    made = []
    for index, (platform, status, minutes) in enumerate(rows):
        when = (now + timedelta(minutes=minutes)).astimezone(UTC).replace(second=0, microsecond=0)
        draft_id, _created = store.add_draft(
            platform=platform, title="", body="text", link="", kind="note", post_key=f"other:{index}"
        )
        # approved: scheduled for `when`. published or handed_off: went out at `when`. pending: no time at all.
        store.conn.execute(
            "UPDATE drafts SET status = ?, publish_at = ?, updated_at = ? WHERE id = ?",
            (status, when.isoformat() if status == "approved" else None, when.isoformat(), draft_id),
        )
        made.append((draft_id, platform, status, when))
    return made


def _taken(made: list[tuple[int, str, str, datetime]], platform: str, statuses: tuple[str, ...]) -> list[datetime]:
    return [when for _id, where, status, when in made if where == platform and status in statuses]


def _every_slot(schedule: Schedule, now: datetime) -> list[datetime]:
    """Brute force: each day of the look-ahead, each configured slot that falls on that weekday, shifted by the
    offset."""
    start = (now + LEAD - timedelta(minutes=schedule.offset_minutes)).astimezone(UTC)
    monday = (start - timedelta(days=start.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    found = []
    for day in range(7 * (LOOKAHEAD_WEEKS + 1)):
        date = monday + timedelta(days=day)
        for weekday, hour, minute in schedule.slots:
            if date.weekday() == weekday:
                found.append(date.replace(hour=hour, minute=minute) + timedelta(minutes=schedule.offset_minutes))
    return sorted(found)


@given(schedule=schedules, now=nows, rows=others, count=st.integers(1, 6))
@example(schedule=Schedule(slots=((1, 8, 0), (4, 8, 0)), min_gap_hours=24.0), now=datetime(2026, 11, 23, 9, tzinfo=UTC),
         rows=[("x", "approved", 23 * 60), ("x", "published", -60)], count=6)  # fmt: skip
def test_free_slots_are_after_the_lead_and_clear_of_every_taken_time(
    store: Store, schedule: Schedule, now: datetime, rows: list, count: int
) -> None:
    made = _fill(store, now, rows)
    taken = _taken(made, "x", ("approved", "published", "handed_off"))
    gap = timedelta(hours=schedule.min_gap_hours)
    slots = free_slots(store, "x", schedule, now, count=count)
    for slot in slots:
        assert slot > now + LEAD
        assert all(abs(slot - other) >= gap for other in taken)
        on_slot = slot - timedelta(minutes=schedule.offset_minutes)
        assert (on_slot.weekday(), on_slot.hour, on_slot.minute) in schedule.slots and on_slot.second == 0
    assert slots == sorted(set(slots)) and len(slots) <= count
    # And none is passed over: they are the first free ones a search of every slot finds.
    free = [s for s in _every_slot(schedule, now) if s > now + LEAD and all(abs(s - o) >= gap for o in taken)]
    assert slots == free[:count]


@given(schedule=schedules, now=nows, rows=others, own=st.one_of(st.none(), minutes_away))
def test_free_slots_ignore_the_draft_being_rescheduled(
    store: Store, schedule: Schedule, now: datetime, rows: list, own: int | None
) -> None:
    made = _fill(store, now, [*rows, ("x", "approved", own if own is not None else 0)])
    mine = made[-1][0]
    without = free_slots(store, "x", schedule, now, ignore=mine)
    store.conn.execute("DELETE FROM drafts WHERE id = ?", (mine,))
    assert without == free_slots(store, "x", schedule, now)


@given(
    schedule=schedules,
    now=nows,
    rows=others,
    sibling=st.one_of(st.none(), st.tuples(st.sampled_from(["approved", "pending", "published"]), minutes_away)),
    sibling_offset=st.integers(-60, 60),
)
# A post already out blocks every slot ahead (a gap longer than the lookahead), but the sibling's time only has to
# clear drafts still scheduled: it is offered, not None.
@example(schedule=Schedule(slots=((1, 8, 0),), min_gap_hours=24.0 * 7 * 52), now=datetime(2026, 11, 23, 9, tzinfo=UTC),
         rows=[("x", "published", -60)], sibling=("approved", 120), sibling_offset=0)  # fmt: skip
def test_choose_offers_a_time_after_the_lead_and_clear_of_the_platforms_other_drafts(
    store: Store, schedule: Schedule, now: datetime, rows: list, sibling: tuple[str, int] | None, sibling_offset: int
) -> None:
    made = _fill(store, now, rows)
    gap = timedelta(hours=schedule.min_gap_hours)
    draft_id, _created = store.add_draft(platform="x", title="", body="text", link="", kind="note", post_key="post:1")
    store.conn.execute("UPDATE drafts SET status = 'approved' WHERE id = ?", (draft_id,))
    shared = None
    if sibling is not None:
        status, minutes = sibling
        theirs = (now + timedelta(minutes=minutes)).astimezone(UTC).replace(second=0, microsecond=0)
        sibling_id, _created = store.add_draft(
            platform="y", title="", body="text", link="", kind="note", post_key="post:1"
        )
        store.conn.execute(
            "UPDATE drafts SET status = ?, publish_at = ? WHERE id = ?", (status, iso(theirs), sibling_id)
        )
        if status == "approved":
            shared = theirs - timedelta(minutes=sibling_offset) + timedelta(minutes=schedule.offset_minutes)
    schedules_by_platform = {"y": Schedule(slots=((0, 0, 0),), offset_minutes=sibling_offset)}
    when = choose(store, store.get(draft_id), schedule, now, schedules_by_platform)
    scheduled = _taken(made, "x", ("approved",))
    next_free = free_slots(store, "x", schedule, now, count=1, ignore=draft_id)
    takes_shared = shared is not None and shared > now + LEAD and all(abs(shared - o) >= gap for o in scheduled)
    if when is None:
        # No time only when neither the sibling's shared time nor a free slot is open.
        assert not takes_shared and not next_free
        return
    assert when > now + LEAD
    assert all(abs(when - other) >= gap for other in scheduled)
    # With its post's other draft already scheduled it goes out with it (shifted by its own offset); otherwise
    # at the platform's next free slot, which also keeps its distance from posts already out.
    assert when == (shared if takes_shared else next_free[0])


def test_a_feed_item_compose_refuses_is_one_error_event_not_the_end_of_the_poll(tmp_path, monkeypatch) -> None:
    """compose raises ReviewError (a bad link, an empty post): that item is reported and tried again,
    and the feeds after it are still read."""
    from argus_herald import workflow
    from argus_herald.feeds import FeedItem
    from argus_herald.models import Post
    from argus_herald.workflow import ReviewError

    made = Store(tmp_path / "s.sqlite")
    feeds = [
        FeedSource("site", "https://example.org/feed.xml", "note"),
        FeedSource("after", "https://example.org/after.xml", "note"),
    ]
    for feed in feeds:
        made.baseline_feed(feed.name, [])
    item = FeedItem(id="1", title="one", link="http://localhost/x", published="")
    monkeypatch.setattr(workflow, "read_feed", lambda http, url: [item])
    monkeypatch.setattr(workflow, "feed_post", lambda feed, it: Post(kind="note", subject="", text="t", link=it.link))

    def compose(store, targets, post, *, post_key=None):
        if post_key.startswith("site:"):
            raise ReviewError("Link: not a public https URL")
        return [7]

    monkeypatch.setattr(workflow, "compose", compose)
    config = type("Config", (), {"feeds": feeds})()
    events = poll_feeds(config, made, None, [object()])
    assert [(e.kind, e.project) for e in events] == [("error", "site"), ("draft", "after")]
    assert not made.feed_seen("site", "1") and made.feed_seen("after", "1")
    made.close()


def test_a_feed_item_that_can_never_be_a_post_is_reported_once(tmp_path, monkeypatch) -> None:
    """A link that isn't public https won't become one: the item is said once and not tried on every poll."""
    from argus_herald import workflow
    from argus_herald.feeds import FeedItem
    from argus_herald.models import Post

    made = Store(tmp_path / "s.sqlite")
    feed = FeedSource("site", "https://example.org/feed.xml", "note")
    made.baseline_feed("site", [])
    item = FeedItem(id="1", title="one", link="http://example.org/x", published="")
    monkeypatch.setattr(workflow, "read_feed", lambda http, url: [item])
    monkeypatch.setattr(workflow, "feed_post", lambda feed, it: Post(kind="note", subject="", text="t", link=it.link))
    config = type("Config", (), {"feeds": [feed]})()
    (event,) = poll_feeds(config, made, None, [object()])
    assert event.kind == "error" and "HTTPS" in event.detail and "not tried again" in event.detail
    assert poll_feeds(config, made, None, [object()]) == []
    made.close()
