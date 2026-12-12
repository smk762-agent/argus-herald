"""Property tests for fitting text to a platform's limit and for reading a changelog (#89).

Fitting: the result is within the limit whenever the link alone fits, the link is whole and last, and what is
kept of the text is a prefix of it, cut between whole characters where the code promises that (``fit_weighted``).
Changelog: a round trip. Build a changelog from generated versions and bodies, then each version gives back
exactly its own body, also when one version is the start of another (1.2, 1.2.1, 1.20, 1.2-rc1)."""

from __future__ import annotations

from hypothesis import assume, example, given
from hypothesis import strategies as st

from argus_herald.textutil import (
    _clusters,
    clip,
    clip_lines,
    extract_changelog,
    fit_body,
    fit_weighted,
    weighted_length,
)

any_text = st.text(st.characters(codec="utf-8", exclude_categories=["Cs"]), max_size=120)
# Text where one "character" is several code points, and where weights differ: emoji, flags, keycaps, ZWJ
# families, combining accents, CJK, and URLs (23 whatever their length).
RICH = [
    "a", "b", " ", "  ", "\n", "word", "é", "́", "👍", "👍🏽", "🇦🇺", "🇦", "1️⃣", "👨‍👩‍👧",
    "‍", "️", "❤️", "漢字", "…", "—", "https://example.org/a/long/path?x=1", "http://x.io", "é",
]  # fmt: skip
rich_text = st.lists(st.sampled_from(RICH), max_size=60).map("".join)
texts = st.one_of(any_text, rich_text)
links = st.one_of(
    st.just(""),
    st.from_regex(r"https://[a-z]{1,10}\.[a-z]{2,3}(/[a-zA-Z0-9._~%-]{0,12}){0,3}", fullmatch=True),
    st.text(st.characters(codec="utf-8", exclude_categories=["Cs", "Z", "Cc"]), max_size=30),
)
limits = st.integers(0, 320)


def _norm(text: str) -> str:
    return " ".join(text.split())


def _is_cut_of(out: str, full: str, mark: str) -> bool:
    """`out` is `full`, nothing, or a prefix of `full` (less trailing space) with the cut mark after it."""
    if out in (full, ""):
        return True
    kept = out.removesuffix(mark)
    return out.endswith(mark) and full.startswith(kept) and kept == kept.rstrip() and len(kept) < len(full)


# ── clip and clip_lines ─────────────────────────────────────────────────────


@given(texts, limits)
def test_clip_keeps_a_prefix_within_the_limit(text: str, limit: int) -> None:
    out = clip(text, limit)
    assert len(out) <= limit
    assert _is_cut_of(out, _norm(text), "...")
    if len(_norm(text)) <= limit:
        assert out == _norm(text)


@given(texts, limits)
def test_clip_lines_keeps_a_prefix_within_the_limit(text: str, limit: int) -> None:
    out = clip_lines(text, limit)
    assert len(out) <= limit
    assert _is_cut_of(out, text.strip(), "\n...")
    if len(text.strip()) <= limit:
        assert out == text.strip()


# ── fit_body ────────────────────────────────────────────────────────────────


@given(head=texts, notes=texts, link=links, limit=limits)
@example(head="a headline", notes="", link="https://example.org/x", limit=4)
@example(head="", notes="line one\nline two\nline three", link="https://example.org/x", limit=40)
def test_fit_body_stays_in_the_limit_and_never_cuts_the_link(head: str, notes: str, link: str, limit: int) -> None:
    out = fit_body(head, notes, link, limit)
    link, head, notes = link.strip(), _norm(head), notes.strip()
    assert out.endswith(link)  # whole and last, even when the link alone is over the limit
    if len(link) <= limit:
        assert len(out) <= limit
    if not link:
        body = out
    elif out == link:
        body = ""
    else:
        assert out.endswith("\n\n" + link)
        body = out[: -len(link) - 2]
        assert body
    # What comes before the link: the headline (whole or cut), then the notes (whole or cut) if there was room.
    if not head:
        assert _is_cut_of(body, notes, "\n...")
        return
    first, gap, rest = body.partition("\n\n")
    if gap:
        assert first == head and rest and _is_cut_of(rest, notes, "\n...")
    else:
        assert _is_cut_of(first, head, "...")


# ── fit_weighted and weighted_length ────────────────────────────────────────


@given(head=texts, link=links, limit=st.integers(0, 320))
@example(head="word " * 80, link="https://example.org/x", limit=280)
@example(head="👨‍👩‍👧" * 60, link="https://example.org/x", limit=280)
# Pinned (#89): with no link there is nothing to put a blank line before.
@example(head="word " * 80, link="", limit=280)
def test_fit_weighted_stays_in_the_limit_and_cuts_between_whole_characters(head: str, link: str, limit: int) -> None:
    out = fit_weighted(head, link, limit)
    link, head = link.strip(), _norm(head)
    assert out.endswith(link)
    if weighted_length(link) <= limit:
        assert weighted_length(out) <= limit
    if out == link:
        return
    kept = out.removesuffix(link).removesuffix("\n\n") if link else out
    assert out == "\n\n".join(part for part in (kept, link) if part)
    assert kept and kept == kept.rstrip() and head.startswith(kept)
    # The cut falls between two units a reader sees as one character, never inside one.
    units = _clusters(head)
    assert kept in {"".join(units[:count]).rstrip() for count in range(1, len(units) + 1)}
    if weighted_length("\n\n".join(part for part in (head, link) if part)) <= limit:
        assert kept == head  # nothing is cut when it all fits


plain = st.text(st.characters(min_codepoint=0x20, max_codepoint=0x7E), max_size=80)


@given(plain)
def test_weighted_length_of_plain_ascii_is_its_length(text: str) -> None:
    assume("http" not in text)
    assert weighted_length(text) == len(text)


@given(texts, texts)
def test_weighted_length_adds_up_across_a_space(left: str, right: str) -> None:
    assert weighted_length(left + " " + right) == weighted_length(left) + 1 + weighted_length(right)


@given(plain, st.from_regex(r"https?://[a-z0-9./?=&%-]{1,200}", fullmatch=True))
def test_a_url_weighs_23_whatever_its_length(before: str, url: str) -> None:
    assume("http" not in before)
    assert weighted_length(f"{before} {url}") == len(before) + 1 + 23


# ── extract_changelog ───────────────────────────────────────────────────────

# Versions that are the start of one another, and the forms a release takes around them.
CORES = ["1.2", "1.2.1", "1.20", "1.2.10", "0.1", "0.1.0", "2", "2.0", "10.0.0", "1.2.3.4"]
TAILS = ["", "-rc1", "rc1", ".post1", ".dev0", "+local", "a1", "-beta.2", "+local.1"]
versions = st.tuples(st.sampled_from(CORES), st.sampled_from(TAILS)).map("".join)
body_lines = st.one_of(
    st.sampled_from(["", "### Added", "### Fixed", "- a change", "* another", "#hashtag", "# not a section", "1.2"]),
    versions.map(lambda v: f"- see {v}"),
    versions,  # a bare version on its own line is not a heading
    st.text(st.characters(codec="utf-8", exclude_categories=["Cs", "Cc"]), max_size=40).filter(
        lambda line: not line.startswith("##")
    ),
)
bodies = st.lists(body_lines, max_size=6).map("\n".join)
DATES = ["", " - 2026-11-23", " (2026-11-23)", " – yanked", "  "]


@st.composite
def changelogs(draw: st.DrawFn) -> tuple[str, dict[str, str]]:
    names = draw(st.lists(versions, min_size=1, max_size=6, unique=True))
    parts = [draw(st.sampled_from(["", "# Changelog\n\nAll notable changes.\n\n", "## [Unreleased]\n\n- soon\n\n"]))]
    want: dict[str, str] = {}
    for name in names:
        body = draw(bodies)
        bracket = draw(st.booleans())
        date = draw(st.sampled_from(DATES))
        gap = draw(st.sampled_from(["\n", "\n\n"]))
        parts.append(f"## {f'[{name}]' if bracket else name}{date}\n{body}{gap}")
        want[name] = body.strip()
    return "".join(parts), want


@given(changelogs())
@example(("## 1.2.1\n\nthe patch\n\n## 1.2\n\nthe minor\n\n## 1.20\n\nthe twentieth\n\n## 1.2-rc1\n\nthe candidate\n", {
    "1.2": "the minor", "1.2.1": "the patch", "1.20": "the twentieth", "1.2-rc1": "the candidate"}))  # fmt: skip
def test_each_version_gets_back_exactly_its_own_changelog_section(case: tuple[str, dict[str, str]]) -> None:
    markdown, want = case
    for version, body in want.items():
        assert extract_changelog(markdown, version) == body, version


@given(changelogs(), versions)
def test_a_version_the_changelog_does_not_have_gets_nothing(case: tuple[str, dict[str, str]], version: str) -> None:
    markdown, want = case
    assume(version not in want)
    assert extract_changelog(markdown, version) == ""
