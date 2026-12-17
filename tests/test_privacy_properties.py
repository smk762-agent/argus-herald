"""Property tests for the privacy gate (#89): example tests pin the cases someone thought of, these generate
the rest. What must hold for any text: a scan never raises and reports spans that are really in the text, the
highlighted pieces join back into the text, a private value set apart by punctuation is reported wherever it
sits, and a scrub copies nothing from inside a reported span.

``_base58check`` is compared with a second decoder (a differential test). No Base58 library is a dependency,
so the reference is written here, on purpose in a different way: byte-wise long multiplication, where the
code builds one big integer."""

from __future__ import annotations

import hashlib
import re
import unicodedata

from hypothesis import assume, example, given
from hypothesis import strategies as st

from argus_herald.privacy import Gate, Hit, _base58check, segments

TERMS = ["zz-private-term", "Projekt Übermut", "codename#7", "q_internal"]
GATE = Gate(
    deny_terms=TERMS,
    patterns={"ticket": r"TICKET-\d+", "maybe-empty": r"x*"},
    allow_addresses=["0x" + "ab" * 20],
)

any_text = st.text(st.characters(codec="utf-8", exclude_categories=["Cs"]), max_size=200)
# Pieces the rules react to, so generated text is dense with hits, near-hits and overlaps.
PIECES = [
    "192.168.1.9", "10.0.0.1", "100.64.3.2", "8.8.8.8", "999.1.1.1", "127.0.0.1", "fe80::1", "fd12:3456::1",
    "/home/bob", "/mnt/data", "C:\\Users\\", "bob@corp.io", "bob@example.com", "nas.lan", "printer.local",
    "0x" + "ab" * 20, "0x" + "cd" * 20, "bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq", "vitalik.eth",
    "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa", "17:58:06 -0500", "10:00+05:30", "09:00:00+00:00", "UTC+5", "GMT-0",
    "zz-private-term", "ZZ-PRIVATE-TERM", "Projekt Übermut", "codename#7", "TICKET-12", "xxx",
    ".", ":", " ", "\n", "-", "+", "@", "1", "a", "_", "/", "é",
]  # fmt: skip
dense_text = st.lists(st.one_of(st.sampled_from(PIECES), any_text.filter(lambda s: len(s) < 6)), max_size=10).map(
    "".join
)
texts = st.one_of(any_text, dense_text)


# ── scan and segments ───────────────────────────────────────────────────────


@given(texts)
def test_scan_never_raises_and_reports_spans_that_are_in_the_text(text: str) -> None:
    hits = GATE.scan(text)
    for hit in hits:
        assert 0 <= hit.start < hit.end <= len(text)
        assert hit.match == text[hit.start : hit.end]
        assert hit.field == "body"
    assert [h.start for h in hits] == sorted(h.start for h in hits)


@given(texts, st.data())
def test_segments_join_back_into_the_text(text: str, data: st.DataObject) -> None:
    hits = GATE.scan(text)
    if hits:  # any subset, in any order: the UI passes the hits it chose to show
        hits = data.draw(st.permutations(hits))[: data.draw(st.integers(0, len(hits)))]
    pieces = segments(text, list(hits))
    assert "".join(piece for piece, _hit in pieces) == text
    for piece, hit in pieces:
        assert piece  # no empty pieces to render
        if hit is not None:
            assert piece == hit.match and hit in hits


# ── a private value is reported wherever it sits ────────────────────────────

# What may touch the value: punctuation, symbols and spaces of any script. A letter or digit there makes it
# part of a longer word or number, which the rules leave alone on purpose.
separators = st.characters(codec="utf-8", categories=["P", "S", "Z"]) | st.sampled_from(["\n", "\t", "_", ".", "-"])
edge = st.one_of(st.just(""), st.tuples(any_text, separators).map("".join))
edge_after = st.one_of(st.just(""), st.tuples(separators, any_text).map("".join))


def _covering(text: str, rule: str, start: int, end: int) -> list[Hit]:
    return [h for h in GATE.scan(text) if h.rule == rule and h.start <= start and h.end >= end]


def _one_to_one_case(char: str) -> bool:
    """A character whose upper and lower forms are single characters that fold back to it. The gate matches
    case one character at a time, so a form that changes length (``ß`` to "SS") is left as written here."""
    return all(len(f) == 1 and f.casefold() == char.casefold() for f in (char.upper(), char.lower()))


@st.composite
def recased(draw: st.DrawFn, value: str) -> str:
    flips = draw(st.lists(st.booleans(), min_size=len(value), max_size=len(value)))
    return "".join(c.swapcase() if flip and _one_to_one_case(c) else c for c, flip in zip(value, flips, strict=True))


@given(before=edge, term=st.sampled_from(TERMS).flatmap(recased), after=edge_after)
def test_a_deny_listed_term_is_reported_anywhere_in_any_case(before: str, term: str, after: str) -> None:
    text = before + term + after
    hits = _covering(text, "deny-term", len(before), len(before) + len(term))
    assert hits, text
    assert any(h.match == term for h in hits)


local_parts = st.from_regex(r"[a-z0-9]{1,8}([.+_-][a-z0-9]{1,6}){0,2}", fullmatch=True)
domains = st.from_regex(r"([a-z0-9]{1,8}(-[a-z0-9]{1,4})?\.){1,3}[a-z]{2,6}", fullmatch=True)
_OK_DOMAIN = re.compile(r"(?i)(^|\.)(example\.(com|org|net)|[\w.-]+\.invalid|users\.noreply\.github\.com)$")
emails = st.tuples(local_parts, domains.filter(lambda d: not _OK_DOMAIN.search(d))).map("@".join).flatmap(recased)


@given(before=edge, email=emails, after=edge_after)
# Pinned (#89): an underscore straight after the address, as Markdown emphasis writes it.
@example(before="", email="bob@corp.io", after="_")
@example(before="write to _", email="bob@corp.io", after="_ today")
# Pinned (review of #90): another address, or the start of one, straight before or after it.
@example(before="a@b.", email="bob@corp.io", after="")
@example(before="alice@corp.io.", email="bob@corp.io", after="")
@example(before="", email="bob@corp.io", after=".carol@example.com")
@example(before="a@", email="bob@corp.io", after="")
def test_an_email_address_is_reported_anywhere_in_any_case(before: str, email: str, after: str) -> None:
    # Text that carries the domain on into an allow-listed one ("bob@corp.io" + ".invalid") makes a different,
    # allowed address. Another "@" in that run is a second address, which is never allowed.
    run = re.match(r"[\w.+@-]*", after).group()
    assume("@" in run or not re.search(r"(?i)\.(invalid|com|org|net)", run))
    text = before + email + after
    assert _covering(text, "email", len(before), len(before) + len(email)), text


private_ips = st.one_of(
    st.tuples(st.just(10), st.integers(0, 255), st.integers(0, 255), st.integers(0, 255)),
    st.tuples(st.just(172), st.integers(16, 31), st.integers(0, 255), st.integers(0, 255)),
    st.tuples(st.just(192), st.just(168), st.integers(0, 255), st.integers(0, 255)),
    st.tuples(st.just(169), st.just(254), st.integers(0, 255), st.integers(0, 255)),
    st.tuples(st.just(100), st.integers(64, 127), st.integers(0, 255), st.integers(0, 255)),
).map(lambda parts: ".".join(map(str, parts)))


def _digit(char: str) -> bool:
    return unicodedata.category(char) == "Nd"


@given(before=edge, ip=private_ips, after=edge_after)
@example(before="", ip="192.168.200.9", after=".")  # an address may end a sentence
@example(before="(", ip="10.0.0.1", after=")")
def test_a_private_ipv4_address_is_reported_anywhere(before: str, ip: str, after: str) -> None:
    # A dot with a digit beyond it makes a longer dotted number (a version, an OID), which is not an address.
    assume(not (len(before) >= 2 and before[-1] == "." and _digit(before[-2])))
    assume(not (len(after) >= 2 and after[0] == "." and _digit(after[1])))
    text = before + ip + after
    hits = _covering(text, "private-ip", len(before), len(before) + len(ip))
    assert [h.match for h in hits] == [ip], text


def test_the_separators_are_never_letters_or_digits() -> None:
    """The three tests above lean on this: what they put next to a value never extends it."""
    for char in ("\n", "\t", "_", ".", "-"):
        assert not char.isalnum()
    assert all(not unicodedata.category(c).startswith(("L", "N")) for c in "!?,;:()[]{}<>\"'`*~|/\\ \u00a0\u2014\u3001")


# ── scrub ───────────────────────────────────────────────────────────────────

_PLACEHOLDER = r"(?:\[address\]|\[path\]|\[email\]|\[host\]|\[name\]|\[redacted\])"


@given(texts)
def test_scrub_copies_nothing_from_inside_a_reported_span(text: str) -> None:
    """The scrubbed text is the text outside every reported span, in order, with only placeholders between the
    pieces. (A second scan of the result is not the property: a placeholder changes what its neighbours touch.)"""
    hits = GATE.scan(text)
    scrubbed = GATE.scrub(text)
    if not hits:
        assert scrubbed == text
        return
    covered = [False] * len(text)
    for hit in hits:
        covered[hit.start : hit.end] = [True] * (hit.end - hit.start)
    kept, run = [], []
    for char, hidden in zip(text, covered, strict=True):
        if hidden:
            kept.append("".join(run))
            run = []
        else:
            run.append(char)
    kept.append("".join(run))
    kept = [kept[0], *[piece for piece in kept[1:-1] if piece], kept[-1]]
    pattern = f"{_PLACEHOLDER}*".join(re.escape(piece) for piece in kept)
    assert re.fullmatch(pattern, scrubbed, re.DOTALL), (text, scrubbed)


# ── Base58Check ─────────────────────────────────────────────────────────────

_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _checksum(payload: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]


def _ref_decode(value: str) -> bytes | None:
    """Base58 to bytes by long multiplication on a byte list; None for a character outside the alphabet."""
    digits: list[int] = []
    for char in value:
        carry = _ALPHABET.find(char)
        if carry < 0:
            return None
        for i in range(len(digits) - 1, -1, -1):
            carry += digits[i] * 58
            digits[i] = carry & 0xFF
            carry >>= 8
        while carry:
            digits.insert(0, carry & 0xFF)
            carry >>= 8
    zeros = len(value) - len(value.lstrip("1"))
    return bytes(zeros) + bytes(digits)


def _ref_encode(raw: bytes) -> str:
    number, out = int.from_bytes(raw, "big"), ""
    while number:
        number, rem = divmod(number, 58)
        out = _ALPHABET[rem] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + out


def _ref_is_address(value: str) -> bool:
    """A version byte or more, then a four-byte checksum of what came before."""
    raw = _ref_decode(value)
    return raw is not None and len(raw) >= 5 and _checksum(raw[:-4]) == raw[-4:]


payloads = st.binary(min_size=1, max_size=40)
valid_addresses = payloads.map(lambda p: _ref_encode(p + _checksum(p)))
base58_text = st.text(_ALPHABET, max_size=50)


@st.composite
def near_addresses(draw: st.DrawFn) -> str:
    """A valid address with one character swapped, dropped or added: a typo, which the checksum is for."""
    value = draw(valid_addresses)
    index = draw(st.integers(0, len(value) - 1))
    how = draw(st.sampled_from(["swap", "drop", "add"]))
    if how == "drop":
        return value[:index] + value[index + 1 :]
    choices = _ALPHABET + "0OIl "
    if how == "swap":
        char = draw(st.sampled_from(choices.replace(value[index], "")))
        return value[:index] + char + value[index + 1 :]
    char = draw(st.sampled_from(choices))
    return value[:index] + char + value[index:]


@given(st.one_of(valid_addresses, near_addresses(), base58_text, any_text))
@example("1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa")  # the Bitcoin genesis address
@example("")
@example("1111")
# A checksum of nothing decodes and matches, but there is no version byte, so it is not an address.
@example(_ref_encode(_checksum(b"")))
def test_base58check_agrees_with_a_second_decoder(value: str) -> None:
    assert _base58check(value) == _ref_is_address(value)


@given(payloads)
def test_base58check_accepts_every_well_formed_address(payload: bytes) -> None:
    address = _ref_encode(payload + _checksum(payload))
    assert _ref_decode(address) == payload + _checksum(payload)  # the reference round-trips, so it can judge
    assert _base58check(address)


@given(near_addresses())
def test_base58check_rejects_every_near_address(candidate: str) -> None:
    assert not _base58check(candidate)
