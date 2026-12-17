"""Property tests for the checks on a model's reply (#89): ``clean``, ``problems`` and ``repair`` read text a
model wrote, so they must take anything. None of them raises, cleaning twice is cleaning once, a repaired
digest lists at most ``MAX_ITEMS`` items and keeps every other line in order, and a reply with nothing wrong
comes back from repair as it went in."""

from __future__ import annotations

import re

from hypothesis import example, given
from hypothesis import strategies as st

from argus_herald.config import Audience, Destination
from argus_herald.drafting import MAX_ITEMS, Request, clean, problems, repair
from argus_herald.platforms import DiscordPublisher, Publisher, TwitterPublisher

OPENING = "Argus digest, 16–29 Nov 2026: 2 releases across 2 packages."
LINK = "https://example.org/d/"

any_text = st.text(st.characters(codec="utf-8", exclude_categories=["Cs"]), max_size=200)
# What a model's reply is made of: reasoning tags, code fences, quotes, bold, list markers, emoji, links.
PIECES = [
    "<think>", "</think>", "<THINK>", "</th", "ink>", "```", "```text\n", "\n```", "`", "**", "*", '"', "\n", "\n\n",
    " ", "  ", "\t", "\r", "\r\n", "• ", "- ", "* ", "1. ", "2) ", "-", "•", "lens 0.13.0: caption facets",
    "atlas 0.4.0: painted coastlines", "a", "word", "🚀", "❤️", "#python", "https://x.org/a", "www.x.org",
    OPENING, "That's all.", "  continued on the next line",
]  # fmt: skip
reply_text = st.lists(st.sampled_from(PIECES), max_size=16).map("".join)
item_lines = st.sampled_from(
    ["• lens 0.13.0: facets", "- atlas 0.4.0: coasts", "* quill 1.0: ink", "3. proof 2.1: seals"]
)
other_lines = st.sampled_from([OPENING, "", "That's all.", "  and a second line for it", "More next time.", "-", " "])
digests = st.lists(st.one_of(item_lines, item_lines, other_lines), max_size=12).map("\n".join)
texts = st.one_of(any_text, reply_text, digests)

audiences = st.sampled_from([None, Audience(), Audience(emoji=True), Audience(hashtags=("python", "release"))])
publishers = st.builds(
    lambda cls, audience: cls().configure(Destination(audience=audience)),
    st.sampled_from([TwitterPublisher, DiscordPublisher]),
    audiences,
)
requests = st.builds(Request, st.sampled_from(["digest", "headline"]), st.just("facts"), st.sampled_from(["", OPENING]))
link_or_none = st.sampled_from(["", LINK])

# The test's own reading of "an item": a line that starts with a list marker, a space and then some text.
_ITEM_LINE = re.compile(r"[^\S\n]*(?:[•\-*]|\d+[.)])[^\S\n]+(?=\S)")


def _items(text: str) -> int:
    return sum(1 for line in text.split("\n") if _ITEM_LINE.match(line))


# ── nothing raises ──────────────────────────────────────────────────────────


@given(texts, publishers, link_or_none, requests)
def test_clean_problems_and_repair_take_any_text(text: str, publisher: Publisher, link: str, request: Request) -> None:
    cleaned = clean(text)
    assert isinstance(cleaned, str)
    assert all(isinstance(p, str) and p for p in problems(text, publisher, link, request))
    repaired, done = repair(text, publisher, link, request)
    assert isinstance(repaired, str) and all(isinstance(d, str) and d for d in done)


# ── clean ───────────────────────────────────────────────────────────────────


@given(texts)
# Pinned (#89): a second pass used to find more to remove after the first.
@example("</think></think>")
@example("first thoughts</think>second thoughts</think>the post")
@example("a</thi`nk>b")
@example('"<think>x</think>"')
def test_cleaning_twice_is_cleaning_once(text: str) -> None:
    once = clean(text)
    assert clean(once) == once
    assert once == once.strip() and "`" not in once and "**" not in once


# ── repair ──────────────────────────────────────────────────────────────────


@given(texts, publishers, link_or_none, st.sampled_from(["", OPENING]))
@example("• a 1: x\n• b 2: y\n• c 3: z\n• d 4: w\n• e 5: v", TwitterPublisher(), LINK, "")
# Pinned (#89): markers alone on their lines, and lines a model ended with a bare carriage return.
@example("-\r•\r•\r• 0", TwitterPublisher(), "", "")
@example("-\na\n-\nb\n-\nc\n-\nd", TwitterPublisher(), "", "")
# Pinned (review of #90): a marker with only spaces, or a carriage return, after it is not an item.
@example("- a\n- b\n- \n- d", TwitterPublisher(), "", "")
@example("-\r\na\r\n-\r\nb\r\n-\r\nc\r\n-\r\nd", TwitterPublisher(), "", "")
# Removing emoji can empty an item ("- 🚀" becomes "-"), which no drop accounts for: the baseline below.
@example("- 🚀\n- a", TwitterPublisher(), "", "")
def test_a_repaired_digest_lists_at_most_three_items(text: str, publisher: Publisher, link: str, opening: str) -> None:
    request = Request("digest", "facts", opening)
    repaired, done = repair(text, publisher, link, request)
    assert _items(repaired) <= MAX_ITEMS
    assert not any("items; list at most" in p for p in problems(repaired, publisher, link, request))
    # The baseline is the same text after the steps a digest repair takes before dropping: a headline's
    # repair is exactly those (emoji removal), so the difference counts only the items that were dropped.
    before = _items(repair(text, publisher, link, Request("headline", "facts", opening))[0].strip())
    dropped = before - _items(repaired)
    assert dropped >= 0
    assert (f"dropped {dropped} item{'s' if dropped != 1 else ''} to fit" in done) == (dropped > 0)


def test_a_marker_with_no_text_after_it_is_not_counted_or_dropped() -> None:
    """Pinned (review of #90): three real items and an empty bullet are within the limit, on any line ending;
    and markers with only a carriage return after them are not items at all."""
    request = Request("digest", "facts", "")
    for text in (
        "- a\n- b\n- \n- d",
        "- a\n- b\n-\t\n- d",
        "- a\r\n- b\r\n- \r\n- d",
        "- a\r\n- b\r\n-\r\n- d",
        "-\r\na\r\n-\r\nb\r\n-\r\nc\r\n-\r\nd",
    ):
        assert not any("items; list at most" in p for p in problems(text, TwitterPublisher(), "", request))
        assert repair(text, TwitterPublisher(), "", request) == (text, [])


def _is_subsequence(short: list[str], long: list[str]) -> bool:
    rest = iter(long)
    return all(line in rest for line in short)


@given(texts, publishers, link_or_none, st.sampled_from(["", OPENING]))
@example("- a\n- b\n- \n- d", TwitterPublisher(), "", "")
def test_repair_only_drops_whole_lines_and_keeps_the_rest_in_order(
    text: str, publisher: Publisher, link: str, opening: str
) -> None:
    # A headline repair only removes emoji, so it is the text the digest repair starts from.
    start = repair(text, publisher, link, Request("headline", "facts", opening))[0].strip()
    repaired, _done = repair(text, publisher, link, Request("digest", "facts", opening))
    before, after = start.split("\n"), repaired.split("\n")
    assert _is_subsequence([line.rstrip() for line in after], [line.rstrip() for line in before])

    def standing(lines: list[str]) -> list[str]:
        """Lines that are not items, not an item's indented continuation and not blank: never dropped."""
        return [
            line.rstrip() for line in lines if line.strip() and not line[0].isspace() and not _ITEM_LINE.match(line)
        ]

    assert standing(after) == standing(before)
    assert after[0].rstrip() == before[0].rstrip()  # the opening line stays first


@given(texts.map(clean), publishers, link_or_none, requests)
@example(OPENING + "\n\n• lens 0.13.0: caption facets\n• atlas 0.4.0: painted coastlines", TwitterPublisher(), LINK,
         Request("digest", "facts", OPENING))  # fmt: skip
@example("one line\rand another", DiscordPublisher(), "", Request("digest", "facts", ""))
def test_repairing_a_reply_with_nothing_wrong_changes_nothing(
    text: str, publisher: Publisher, link: str, request: Request
) -> None:
    if problems(text, publisher, link, request):
        return
    assert repair(text, publisher, link, request) == (text, [])
