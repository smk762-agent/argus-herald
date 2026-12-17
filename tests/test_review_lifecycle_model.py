"""Model-based test of the draft review lifecycle (#89): hypothesis runs random sequences of approve, reject,
edit, accept, publish and confirm against a small model of what each should do, with a publisher that
succeeds, fails, hands off or dies mid-post, a gate whose deny-list can change, and a clock the test moves.
After every step the store must agree with the model. Each action reads its draft fresh, as the UI and CLI do.

Example tests cover the known paths one by one; this checks that no order of them breaks the rules:
- a draft is sent to its platform at most once, unless that attempt failed or its run died; after one that may
  have posted anyway (no clear refusal, or a run that died), only when a person says it isn't out (retry_unknown)
- ``rejected`` and ``published`` are final, and ``handed_off`` becomes ``published`` only through confirm
- an edit applies only to a pending, approved or failed draft, and a draft back in review has no publish time
- nothing is sent that the gate, as it stands at that moment, would refuse
- while a post is in flight it can't be rejected, edited, approved, confirmed or sent a second time
- a refused action changes nothing, and no action changes another draft
"""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

from argus_herald import store as store_module
from argus_herald import workflow
from argus_herald.config import Schedule
from argus_herald.http import HttpError
from argus_herald.models import Draft, PublishResult, Rendered
from argus_herald.platforms import LengthError, Publisher
from argus_herald.privacy import Gate
from argus_herald.schedule import LEAD, parse
from argus_herald.store import Store
from argus_herald.workflow import (
    PrivacyRefused,
    ReviewError,
    accept_hit,
    approve,
    confirm,
    edit_draft,
    publish_draft,
    reject,
)

# The model's own copies of the rules, not the code's constants.
EDITABLE = frozenset({"pending", "approved", "failed"})
REJECTABLE = frozenset({"pending", "approved", "failed", "handed_off"})
PUBLISHABLE = frozenset({"approved", "failed"})
FINAL = frozenset({"rejected", "published"})
STALE_AFTER = timedelta(minutes=10)  # a claim this old was left by a run that died
LIMIT = 100

CLEAN, CLEAN_TOO = "argus-atlas 0.4.0 is out. Painted coastlines.", "argus-lens 0.13.0 is out."
NAMED, MAILED = "Thanks to zz-private-term for the fix.", "Questions to bob@corp.io please."
LATE = "Built on codename-late."  # fine until the deny-list gains the name
LONG = "x" * (LIMIT + 1)
# What the gate should say about each text: the keys of its hits, and the keys it has only when strict.
HITS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "": (frozenset(), frozenset()),
    CLEAN: (frozenset(), frozenset()),
    CLEAN_TOO: (frozenset(), frozenset()),
    NAMED: (frozenset({"deny-term:zz-private-term"}), frozenset()),
    MAILED: (frozenset({"email:bob@corp.io"}), frozenset()),
    LATE: (frozenset(), frozenset({"deny-term:codename-late"})),
    LONG: (frozenset(), frozenset()),
}
KEYS = ["deny-term:zz-private-term", "email:bob@corp.io", "deny-term:codename-late", "email:nobody@corp.io"]
LOOSE = Gate(deny_terms=["zz-private-term"])
STRICT = Gate(deny_terms=["zz-private-term", "codename-late"])

MAX_DRAFTS = 6
IDS = st.integers(0, MAX_DRAFTS - 1)  # any draft, whatever state it is in
texts = st.sampled_from([CLEAN, CLEAN_TOO, NAMED, MAILED, LATE, LONG])
short_texts = st.sampled_from([CLEAN, CLEAN_TOO, NAMED, LATE])
OUTCOMES = st.sampled_from(["posted", "posted", "handed_off", "error", "refused", "died"])


class _Died(BaseException):
    """The publishing run was killed mid-post: nothing after the call runs, as with a real kill."""


@dataclass
class _Expected:
    """What the model says one draft is."""

    status: str = "pending"
    title: str = ""
    body: str = CLEAN
    reply: str = ""
    edited: bool = False
    accepted: set[str] = field(default_factory=set)
    external_id: str | None = None
    claimed_at: datetime | None = None
    sends: int = 0  # times the platform was called for it
    retries_earned: int = 0  # attempts that failed or died: each allows one more send
    ambiguous: bool = False  # the last attempt failed without a clear refusal: the post may be out
    out: bool = False  # posted, or handed to a person to post


class _FakePublisher(Publisher):
    """Posts nowhere. The machine sets what the next call does and checks what it was given."""

    id = "fake"
    label = "Fake"
    limit = LIMIT
    schedule = Schedule(slots=((0, 9, 0), (2, 9, 0), (4, 9, 0)), min_gap_hours=1.0)

    def __init__(self, machine: ReviewLifecycle) -> None:
        self.machine = machine
        self.outcome = "posted"
        self.calls: list[int] = []
        self.in_flight = False

    def render(self, release) -> Rendered:  # pragma: no cover - drafts are made directly
        raise NotImplementedError

    def missing_secrets(self, env) -> list[str]:
        return []

    def validate(self, title: str, body: str) -> None:
        if len(body) > self.limit:
            raise LengthError("too long")

    def publish(self, draft: Draft, env, http) -> PublishResult:
        assert not self.in_flight, "a second send started while the first was in flight"
        self.in_flight = True
        try:
            self.calls.append(draft.id)
            self.machine.check_in_flight(draft)
        finally:
            self.in_flight = False
        if self.outcome == "died":
            raise _Died
        if self.outcome == "error":
            raise ValueError("boom: the connection dropped")
        if self.outcome == "refused":
            raise HttpError("POST", "https://platform.example.org/post", 403)
        if self.outcome == "handed_off":
            return PublishResult(external_id=None, detail="Post it by hand.", handed_off=True)
        return PublishResult(external_id=f"post-{len(self.calls)}", detail="Posted")


class ReviewLifecycle(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.dir = Path(tempfile.mkdtemp(prefix="review-model-"))
        self.now = datetime(2026, 11, 23, 9, 0, tzinfo=UTC)
        machine = self

        class _Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return machine.now

        # The two places the lifecycle reads the time: the store stamps rows, the workflow ages claims.
        self.patches = [
            mock.patch.object(store_module, "utc_now_iso", lambda: machine.now.isoformat(timespec="seconds")),
            mock.patch.object(workflow, "datetime", _Clock),
        ]
        for patch in self.patches:
            patch.start()
        self.store = Store(self.dir / "state.sqlite")
        self.publisher = _FakePublisher(self)
        self.gate, self.strict = LOOSE, False
        self.ids: list[int] = []
        self.model: dict[int, _Expected] = {}

    def teardown(self) -> None:
        self.store.close()
        for patch in self.patches:
            patch.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    @initialize(bodies=st.lists(st.sampled_from([CLEAN, CLEAN, NAMED, LATE]), min_size=3, max_size=3))
    def seed(self, bodies: list[str]) -> None:
        for body in bodies:
            self._add(body)

    def _add(self, body: str) -> None:
        draft_id, created = self.store.add_draft(
            platform="fake",
            title="",
            body=body,
            link="https://example.org/r",
            kind="note",
            post_key=f"post:{len(self.ids)}",
        )
        assert created
        self.ids.append(draft_id)
        self.model[draft_id] = _Expected(body=body)

    @precondition(lambda self: len(self.ids) < MAX_DRAFTS)
    @rule(body=st.sampled_from([CLEAN, CLEAN_TOO, NAMED, LATE]))
    def a_new_draft_arrives(self, body: str) -> None:
        before = self.store.list_drafts()
        self._add(body)
        assert self.store.list_drafts()[: len(before)] == before

    # ---- what the model knows -------------------------------------------------------------

    def _open_hits(self, want: _Expected) -> set[str]:
        found: set[str] = set()
        for text in (want.title, want.body, want.reply):
            always, when_strict = HITS[text]
            found |= always | (when_strict if self.strict else frozenset())
        return found - want.accepted

    def _stale(self, want: _Expected) -> bool:
        return want.claimed_at is not None and self.now - want.claimed_at >= STALE_AFTER

    def _any(self, index: int) -> tuple[int, _Expected]:
        draft_id = self.ids[index % len(self.ids)]
        return draft_id, self.model[draft_id]

    def _where(self, test) -> list[int]:
        return [draft_id for draft_id in self.ids if test(self.model[draft_id])]

    def _ready(self, want: _Expected) -> bool:
        return want.status == "pending" and want.body != LONG and not self._open_hits(want)

    def _sendable(self, want: _Expected) -> bool:
        claim_is_stale = want.status == "publishing" and self._stale(want)
        return (want.status in PUBLISHABLE or claim_is_stale) and not self._open_hits(want)

    def _refused(self, draft_id: int, action, errors=ReviewError) -> None:
        """The action is refused, and neither this draft nor any other changes."""
        before = self.store.list_drafts()
        sends = len(self.publisher.calls)
        with pytest.raises(errors):
            action()
        assert self.store.list_drafts() == before, f"a refused action changed draft {draft_id}"
        assert len(self.publisher.calls) == sends

    def _others_untouched(self, draft_id: int, before: list[Draft]) -> None:
        assert [d for d in self.store.list_drafts() if d.id != draft_id] == [d for d in before if d.id != draft_id]

    def check_in_flight(self, draft: Draft) -> None:
        """Called by the publisher while a post is in flight, as another request would arrive."""
        want = self.model[draft.id]
        assert draft.status == "publishing"
        # What is sent is what the model holds, and the gate as it stands passes it.
        assert (draft.title, draft.body, draft.reply) == (want.title, want.body, want.reply)
        assert not self._open_hits(want), "sent without passing the gate"
        assert not want.out, "sent again after it was posted or handed off"
        assert want.sends <= want.retries_earned, "sent again without a failed attempt before it"
        row = self.store.get(draft.id)
        for other_request in (
            lambda: reject(self.store, draft.id, "no"),
            lambda: publish_draft(self.store, self.publisher, row, {}, None, gate=self.gate),
            lambda: edit_draft(self.store, self.publisher, draft.id, "", CLEAN),
            lambda: approve(self.store, self.publisher, draft.id, None, gate=self.gate),
            lambda: confirm(self.store, draft.id, "https://example.org/p/1"),
        ):
            with pytest.raises(ReviewError):
                other_request()
        assert self.store.get(draft.id) == row

    # ---- actions ----------------------------------------------------------------------------

    # Each action comes twice: aimed at any draft (most are refusals, which must change nothing), and aimed at
    # a draft the model says is ready for it, so runs reach approval and publishing.

    @rule(index=IDS, note=st.sampled_from([None, "ok"]), schedule=st.booleans())
    def approve(self, index: int, note: str | None, schedule: bool) -> None:
        self._approve(self._any(index)[0], note, schedule)

    @precondition(lambda self: self._where(self._ready))
    @rule(data=st.data(), schedule=st.booleans())
    def approve_a_ready_draft(self, data: st.DataObject, schedule: bool) -> None:
        self._approve(data.draw(st.sampled_from(self._where(self._ready))), "ok", schedule)

    def _approve(self, draft_id: int, note: str | None, schedule: bool) -> None:
        want = self.model[draft_id]

        def act() -> Draft:
            return approve(self.store, self.publisher, draft_id, note, gate=self.gate, schedule=schedule)

        hits = self._open_hits(want)
        if want.status != "pending" or want.body == LONG or hits:
            self._refused(draft_id, act, (ReviewError, LengthError))
            if want.body != LONG and hits:
                with pytest.raises(PrivacyRefused) as refusal:
                    act()
                assert {hit.key for hit in refusal.value.hits} == hits
            return
        before = self.store.list_drafts()
        got = act()
        want.status = "approved"
        assert got.status == "approved" and got.note == note and got.error is None
        if schedule:
            assert got.publish_at is not None and parse(got.publish_at) > self.now + LEAD
        else:
            assert got.publish_at is None
        self._others_untouched(draft_id, before)

    @rule(index=IDS, note=st.sampled_from([None, "not this one"]))
    def reject(self, index: int, note: str | None) -> None:
        draft_id, want = self._any(index)
        allowed = want.status in REJECTABLE or (want.status == "publishing" and self._stale(want))
        if not allowed:
            self._refused(draft_id, lambda: reject(self.store, draft_id, note))
            return
        before = self.store.list_drafts()
        got = reject(self.store, draft_id, note)
        want.status, want.claimed_at = "rejected", None
        assert got.status == "rejected" and got.note == note
        self._others_untouched(draft_id, before)

    @rule(index=IDS, title=st.sampled_from(["", CLEAN_TOO, NAMED]), body=texts, reply=st.none() | st.just("") | texts)
    def edit(self, index: int, title: str, body: str, reply: str | None) -> None:
        self._edit(self._any(index)[0], title, body, reply)

    @precondition(lambda self: self._where(lambda want: want.status in EDITABLE))
    @rule(data=st.data(), body=st.sampled_from([CLEAN, CLEAN_TOO, LATE]))
    def edit_a_draft_in_review(self, data: st.DataObject, body: str) -> None:
        draft_id = data.draw(st.sampled_from(self._where(lambda want: want.status in EDITABLE)))
        self._edit(draft_id, "", body, "")

    def _edit(self, draft_id: int, title: str, body: str, reply: str | None) -> None:
        want = self.model[draft_id]

        def act() -> Draft:
            return edit_draft(self.store, self.publisher, draft_id, title, body, reply)

        if want.status not in EDITABLE or LONG in (body, reply):
            self._refused(draft_id, act, (ReviewError, LengthError))
            return
        before = self.store.list_drafts()
        got = act()
        want.status, want.title, want.body, want.edited = "pending", title, body, True
        if reply is not None:
            want.reply = reply
        # Back in review: its time slot is released, and the last failure no longer describes it.
        assert got.status == "pending" and got.publish_at is None and got.error is None
        self._others_untouched(draft_id, before)

    @rule(index=IDS, key=st.sampled_from(KEYS), note=st.sampled_from(["", "  ", "public already"]))
    def accept(self, index: int, key: str, note: str) -> None:
        self._accept(self._any(index)[0], key, note)

    @precondition(lambda self: self._where(self._open_hits))
    @rule(data=st.data())
    def accept_an_open_hit(self, data: st.DataObject) -> None:
        draft_id = data.draw(st.sampled_from(self._where(self._open_hits)))
        self._accept(
            draft_id, data.draw(st.sampled_from(sorted(self._open_hits(self.model[draft_id])))), "public already"
        )

    def _accept(self, draft_id: int, key: str, note: str) -> None:
        want = self.model[draft_id]

        def act() -> None:
            accept_hit(self.store, self.gate, draft_id, key, note)

        if not note.strip() or key not in self._open_hits(want):
            self._refused(draft_id, act)
            assert set(self.store.accepted(draft_id)) == want.accepted
            return
        before = self.store.list_drafts()
        act()
        want.accepted.add(key)
        assert self.store.list_drafts() == before  # accepting a hit changes no draft's text or status

    @rule(index=IDS, outcome=OUTCOMES, retry=st.booleans())
    def publish(self, index: int, outcome: str, retry: bool) -> None:
        self._publish(self._any(index)[0], outcome, retry)

    @precondition(lambda self: self._where(self._sendable))
    @rule(data=st.data(), outcome=OUTCOMES, retry=st.booleans())
    def publish_a_draft_that_may_go_out(self, data: st.DataObject, outcome: str, retry: bool) -> None:
        self._publish(data.draw(st.sampled_from(self._where(self._sendable))), outcome, retry)

    def _publish(self, draft_id: int, outcome: str, retry: bool = False) -> None:
        want = self.model[draft_id]
        self.publisher.outcome = outcome
        draft = self.store.get(draft_id)

        def act() -> PublishResult:
            return publish_draft(self.store, self.publisher, draft, {}, None, gate=self.gate, retry_unknown=retry)

        hits = self._open_hits(want)
        takeover = want.status == "publishing" and self._stale(want)
        if not (want.status in PUBLISHABLE or takeover) or hits:
            self._refused(draft_id, act)
            if hits and (want.status in PUBLISHABLE or want.status == "publishing"):
                with pytest.raises(PrivacyRefused):
                    act()
            return
        if (takeover or (want.status == "failed" and want.ambiguous)) and not retry:
            self._refused(draft_id, act)  # the last attempt may be out: only a person who checked sends again
            return
        before = self.store.list_drafts()
        sends = len(self.publisher.calls)
        if outcome == "died":
            with pytest.raises(_Died):
                act()
            want.status, want.claimed_at = "publishing", self.now
            want.retries_earned += 1
        elif outcome in ("error", "refused"):
            with pytest.raises(ValueError if outcome == "error" else HttpError):
                act()
            want.status, want.claimed_at, want.ambiguous = "failed", None, outcome == "error"
            want.retries_earned += 1
            error = self.store.get(draft_id).error or ""
            # Only a clear refusal by the platform means the post is not out.
            assert ("may have gone out" in error) == (outcome == "error")
        else:
            result = act()
            want.status, want.claimed_at, want.out = outcome if outcome == "handed_off" else "published", None, True
            want.external_id = result.external_id
            assert result.handed_off == (outcome == "handed_off")
            assert self.store.get(draft_id).error is None
        want.sends += 1
        assert self.publisher.calls[sends:] == [draft_id]  # the platform was called once, for this draft
        self._others_untouched(draft_id, before)

    @rule(index=IDS)
    def dry_run(self, index: int) -> None:
        draft_id, want = self._any(index)
        draft = self.store.get(draft_id)

        def act() -> PublishResult:
            return publish_draft(self.store, self.publisher, draft, {}, None, gate=self.gate, dry_run=True)

        if want.status not in PUBLISHABLE | {"publishing"} or self._open_hits(want):
            self._refused(draft_id, act)
            return
        before, sends = self.store.list_drafts(), len(self.publisher.calls)
        assert act().detail == want.body
        assert self.store.list_drafts() == before and len(self.publisher.calls) == sends  # a dry run sends nothing

    @rule(index=IDS, url=st.sampled_from([None, "", "https://example.org/p/7", " https://example.org/p/8 ", "http://example.org/p/9", "nope"]))  # fmt: skip
    def confirm(self, index: int, url: str | None) -> None:
        self._confirm(self._any(index)[0], url)

    @precondition(lambda self: self._where(lambda want: want.status in ("handed_off", "published")))
    @rule(data=st.data(), url=st.sampled_from([None, "https://example.org/p/7", "https://example.org/p/8"]))
    def confirm_a_draft_that_went_out(self, data: st.DataObject, url: str | None) -> None:
        self._confirm(data.draw(st.sampled_from(self._where(lambda w: w.status in ("handed_off", "published")))), url)

    def _confirm(self, draft_id: int, url: str | None) -> None:
        want = self.model[draft_id]
        given_url = (url or "").strip()
        bad_url = bool(given_url) and not given_url.startswith("https://")
        # A manual handoff is confirmed once; a published draft with no URL can still be given one.
        allowed = want.status == "handed_off" or (want.status == "published" and given_url and not want.external_id)
        if bad_url or not allowed:
            self._refused(draft_id, lambda: confirm(self.store, draft_id, url))
            return
        before = self.store.list_drafts()
        got = confirm(self.store, draft_id, url)
        want.status = "published"
        if given_url:
            want.external_id = given_url
        assert got.status == "published"
        self._others_untouched(draft_id, before)

    @rule(minutes=st.integers(1, 12))
    def time_passes(self, minutes: int) -> None:
        self.now += timedelta(minutes=minutes)

    @precondition(lambda self: self._where(lambda want: want.status == "publishing" and not self._stale(want)))
    @rule(minutes=st.integers(10, 15))
    def a_dead_runs_claim_goes_stale(self, minutes: int) -> None:
        self.now += timedelta(minutes=minutes)

    @rule(strict=st.booleans())
    def deny_list_changes(self, strict: bool) -> None:
        self.gate, self.strict = (STRICT if strict else LOOSE), strict

    # ---- what holds after every step ----------------------------------------------------------

    @invariant()
    def store_matches_the_model(self) -> None:
        for draft_id, want in self.model.items():
            got = self.store.get(draft_id)
            assert got is not None
            assert got.status == want.status, draft_id
            assert (got.title, got.body, got.reply, got.edited) == (want.title, want.body, want.reply, want.edited)
            assert got.external_id == want.external_id
            assert set(self.store.accepted(draft_id)) == want.accepted
            if got.status == "pending":
                assert got.publish_at is None, "a draft back in review kept its publish time"
            if got.status == "publishing":
                assert datetime.fromisoformat(got.updated_at) == want.claimed_at

    @invariant()
    def a_draft_is_sent_once_unless_an_attempt_failed(self) -> None:
        for draft_id, want in self.model.items():
            assert self.publisher.calls.count(draft_id) == want.sends
            assert want.sends <= 1 + want.retries_earned
            if want.out:
                assert want.status in ("published", "handed_off", "rejected")  # rejected: a handoff that was dropped

    @invariant()
    def final_statuses_stay_final(self) -> None:
        if not hasattr(self, "finals"):
            self.finals: dict[int, tuple[str, str | None]] = {}
        for draft_id, want in self.model.items():
            got = self.store.get(draft_id)
            if draft_id in self.finals:
                status, external_id = self.finals[draft_id]
                assert got.status == status, f"draft {draft_id} left {status}"
                if external_id:
                    assert got.external_id == external_id, "a recorded post URL was replaced"
            if got.status in FINAL:
                self.finals[draft_id] = (got.status, got.external_id)
            del want  # the store's own word is what is checked here


def test_no_sequence_of_review_actions_breaks_the_lifecycle() -> None:
    deep = settings().max_examples >= 1000  # HYPOTHESIS_PROFILE=deep
    run_state_machine_as_test(
        ReviewLifecycle,
        settings=settings(max_examples=3000 if deep else 300, stateful_step_count=50, deadline=None),
    )
