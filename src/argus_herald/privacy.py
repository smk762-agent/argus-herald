"""Privacy gate: refuse drafts that would broadcast something private.

Runs on approve and again on publish. A hit refuses the draft. Text is never rewritten:
the reviewer edits it, or accepts one specific hit for one draft with a note.

The built-in checks follow the ai-code-auditor public-export gate (smk762/ai-code-auditor,
wiki/public.py): private or link-local IPs, home and mount paths, email addresses, LAN
hostnames and a private deny-list of literal terms. Herald adds crypto addresses (with an
allow-list for known public contracts), timezone offsets attached to timestamps, and
regexes from config.

The deny-list is a private file, one term per line. A line starting with ``#`` is a comment, and
so is whitespace then ``#`` after a term; a term that starts with ``#`` is written ``\\#tag``.
It lives outside any repository and is never committed. Without it the gate cannot be built, and approve and
publish are refused (fail closed).
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

DENYLIST_ENV = "ARGUS_HERALD_OPSEC_DENYLIST"
DEFAULT_DENYLIST = Path.home() / ".config" / "argus-herald" / "opsec-denylist.txt"
# The auditor keeps its own list. Terms added to either list are enforced by both tools.
AUDITOR_DENYLIST_ENV = "AI_AUDIT_OPSEC_DENYLIST"
AUDITOR_DENYLIST = Path.home() / ".config" / "ai-code-auditor" / "opsec-denylist.txt"

# Where a value starts and ends. Underscores around it (Markdown emphasis) are not part of it; one that joins
# it to a word ("my_name.eth", "config.local_settings") is.
_START = r"(?<![^\W_])(?<![^\W_]_)"
_END = r"(?!_*[^\W_])"
# An address may end a sentence ("... at 192.168.200.9."), so only a dot followed by a digit
# means "part of a longer dotted number".
_IPV4 = re.compile(r"(?<!\d)(?<!\d\.)(\d{1,3}(?:\.\d{1,3}){3})(?!\d)(?!\.\d)")
_SHARED = ipaddress.IPv4Network("100.64.0.0/10")  # RFC 6598: neither private nor global to ipaddress
_IPV6_LOCAL = re.compile(rf"(?i){_START}(fe80|fc[0-9a-f]{{2}}|fd[0-9a-f]{{2}}):[0-9a-f:]+")
_PATHS = re.compile(
    _START + r"(?<!\.)(/home/[\w.-]+|/Users/[\w.-]+|/root/|/mnt/[\w.-]+|/media/[\w.-]+"
    # The user name is part of the hit, so a scrub doesn't leave it behind; one with spaces ends at the next backslash.
    r"|[A-Za-z]:\\Users\\(?:[^\\/:*?\"<>|\r\n]{1,64}(?=\\)|[\w.-]*))"
)
# The address ends where its letters end: an underscore after it (Markdown emphasis) is not part of it.
# Addresses that run into each other ("a@b.c.d@e.f") are one hit, so none of them is left half-matched.
_EMAIL = re.compile(r"\b[\w.+-]+@(?:[\w.+-]+@)*([\w-]+\.)+[A-Za-z]{2,}(?![A-Za-z0-9])")
_EMAIL_OK = re.compile(r"(?i)@(example\.(com|org|net)|[\w.-]+\.invalid|users\.noreply\.github\.com)$")
# The labels before a host's last ones: a scrub that kept them would leave part of the name.
_LABELS = r"(?:[a-z0-9-]+\.){0,20}"
_LAN_HOST = re.compile(rf"(?i){_START}{_LABELS}[a-z0-9-]+\.(lan|local|internal|home\.arpa|localdomain){_END}")
_EVM = re.compile(r"(?<![0-9A-Za-z])0x[0-9a-fA-F]{40}(?![0-9A-Za-z])")
_BASE58 = re.compile(r"(?<![0-9A-Za-z])[1-9A-HJ-NP-Za-km-z]{26,35}(?![0-9A-Za-z])")
_BECH32 = re.compile(r"(?i)(?<![0-9a-z])(bc|ltc|tb)1[02-9ac-hj-np-z]{11,71}(?![0-9a-z])")
# Like an IPv4 address, a name may end a sentence. A subname ("pay.x.eth") and the name inside a public ENS
# gateway's host ("x.eth.limo") are hits too; a dot with any other name after it ("x.eth.example") is a longer host.
_ENS = re.compile(
    rf"(?i){_START}(?<!-){_LABELS}[a-z0-9-]{{3,}}\.eth{_END}(?!-)(?!\.(?!(?:limo|link){_END}(?!-))[^\W_])"
)
# A clock time followed by a non-zero numeric offset: "17:58:06 -0500", "10:00+05:30",
# "2026-11-15T09:00:00-05:00", git's default "17:58:06 2026 -0500", or "UTC+5" / "GMT-5".
# +00:00 and Z are fine.
_TZ_AFTER_TIME = re.compile(r"\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:\s\d{4})?\s?([+-])(\d{2}):?(\d{2})(?!\d)")
_TZ_NAMED = re.compile(rf"{_START}(?:UTC|GMT)\s?[+-]\s?(\d{{1,2}})(?::?(\d{{2}}))?{_END}")
# What scrub() leaves in the text, as a remote model may repeat it.
PLACEHOLDER = re.compile(r"\[(?:address|path|email|host|name|redacted)\]")
# Deny-list comments: a whole line starting with '#', or whitespace then '#' after a term.
_INLINE_COMMENT = re.compile(r"\s#")
_HASHTAG_LINE = re.compile(r"#\w+")


class GateUnavailable(Exception):
    """The gate can't be built, so nothing may be approved or published."""


@dataclass(frozen=True)
class Hit:
    rule: str
    label: str
    field: str
    start: int
    end: int
    match: str

    @property
    def key(self) -> str:
        """What an acceptance names: this rule and this exact text, case-insensitive."""
        return f"{self.rule}:{self.match.lower()}"


@dataclass
class Gate:
    deny_terms: list[str] = field(default_factory=list)
    patterns: dict[str, str] = field(default_factory=dict)
    allow_addresses: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._allowed = {item.strip().lower() for item in self.allow_addresses if item.strip()}
        # A blank term would match the empty space between any two characters.
        self._terms = [
            (term, re.compile(rf"(?i)(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])"))
            for term in (t.strip() for t in self.deny_terms)
            if term
        ]
        self._custom = []
        for name, pattern in self.patterns.items():
            try:
                self._custom.append((name, re.compile(pattern)))
            except re.error as exc:
                raise GateUnavailable(f"privacy.patterns.{name} is not a valid regex: {exc}") from exc

    def scan(self, text: str, field: str = "body") -> list[Hit]:
        """Every hit in the text, in order of position."""
        hits: list[Hit] = []

        def add(rule: str, label: str, start: int, end: int) -> None:
            hits.append(Hit(rule, label, field, start, end, text[start:end]))

        for m in _IPV4.finditer(text):
            try:
                ip = ipaddress.IPv4Address(m.group(1))
            except ValueError:
                continue
            internal = ip.is_private or ip.is_link_local or ip in _SHARED  # shared: Tailscale and CGNAT
            if internal and not ip.is_loopback and not ip.is_unspecified:
                add("private-ip", "private or link-local IP", m.start(1), m.end(1))
        for m in _IPV6_LOCAL.finditer(text):
            add("private-ip", "private or link-local IP", m.start(), m.end())
        for m in _PATHS.finditer(text):
            add("home-path", "home or mount path", m.start(), m.end())
        for m in _EMAIL.finditer(text):
            # A run of addresses is never allow-listed by how its last one ends.
            if m.group(0).count("@") > 1 or not _EMAIL_OK.search(m.group(0)):
                add("email", "email address", m.start(), m.end())
        for m in _LAN_HOST.finditer(text):
            add("lan-host", "LAN hostname", m.start(), m.end())
        for m in _EVM.finditer(text):
            if m.group(0).lower() not in self._allowed:
                add("crypto-address", "crypto address", m.start(), m.end())
        for m in _BECH32.finditer(text):
            if m.group(0).lower() not in self._allowed:
                add("crypto-address", "crypto address", m.start(), m.end())
        for m in _BASE58.finditer(text):
            if _base58check(m.group(0)) and m.group(0).lower() not in self._allowed:
                add("crypto-address", "crypto address", m.start(), m.end())
        for m in _ENS.finditer(text):
            if m.group(0).lower() not in self._allowed:
                add("crypto-address", "ENS name", m.start(), m.end())
        for m in _TZ_AFTER_TIME.finditer(text):
            if m.group(2) != "00" or m.group(3) != "00":
                add("tz-offset", "timezone offset", m.start(1), m.end())
        for m in _TZ_NAMED.finditer(text):
            if int(m.group(1)) or (m.group(2) and int(m.group(2))):
                add("tz-offset", "timezone offset", m.start(), m.end())
        for _term, pattern in self._terms:
            for m in pattern.finditer(text):
                if m.end() > m.start():
                    add("deny-term", "deny-listed term", m.start(), m.end())
        for name, pattern in self._custom:
            for m in pattern.finditer(text):
                if m.end() > m.start():
                    add(f"pattern:{name}", f"pattern {name}", m.start(), m.end())
        hits.sort(key=lambda hit: (hit.start, -hit.end))
        return hits

    _PLACEHOLDERS = {
        "private-ip": "[address]",
        "home-path": "[path]",
        "email": "[email]",
        "lan-host": "[host]",
        "crypto-address": "[address]",
        "tz-offset": "",
        "deny-term": "[name]",
    }

    def scrub(self, text: str) -> str:
        """Replace every hit with a neutral placeholder, for text sent to a remote model."""
        out, pos = [], 0
        done = [m.span() for m in PLACEHOLDER.finditer(text)]
        for hit in sorted(self.scan(text), key=lambda h: (h.start, -h.end)):
            if any(start <= hit.start and hit.end <= end for start, end in done):
                continue  # a term such as "name" inside a placeholder from an earlier pass: nothing private
            if hit.start < pos:
                # Overlaps the span just redacted: extend it, so the tail isn't copied out.
                pos = max(pos, hit.end)
                continue
            out.append(text[pos : hit.start])
            out.append(self._PLACEHOLDERS.get(hit.rule, "[redacted]"))
            pos = hit.end
        out.append(text[pos:])
        return "".join(out)

    def check(self, fields: Mapping[str, str], accepted: Iterable[str] = ()) -> list[Hit]:
        """Hits across several fields that haven't been accepted for this draft."""
        allowed = set(accepted)
        found: list[Hit] = []
        for name, text in fields.items():
            found.extend(hit for hit in self.scan(text or "", name) if hit.key not in allowed)
        return found


def load_gate(privacy: Mapping[str, object] | None = None, env: Mapping[str, str] | None = None) -> Gate:
    """Build the gate from config's `privacy` block and the private deny-list file(s)."""
    env = os.environ if env is None else env
    privacy = privacy or {}
    warnings: list[str] = []
    path = Path(env.get(DENYLIST_ENV) or DEFAULT_DENYLIST).expanduser()
    if not path.is_file():
        raise GateUnavailable(
            f"The privacy deny-list is missing ({path}). Approve and publish stay refused until it "
            f"exists: one private term per line, outside any repository. {DENYLIST_ENV} overrides the path."
        )
    terms = _read_terms(path, warnings)
    auditor = Path(env.get(AUDITOR_DENYLIST_ENV) or AUDITOR_DENYLIST).expanduser()
    if env.get(AUDITOR_DENYLIST_ENV) and not auditor.is_file():
        # A list someone named must be read. Only the default place may be absent.
        raise GateUnavailable(
            f"The auditor deny-list named by {AUDITOR_DENYLIST_ENV} is missing ({auditor}). Approve and "
            f"publish stay refused until it exists, or {AUDITOR_DENYLIST_ENV} is unset."
        )
    if auditor.is_file() and auditor.resolve() != path.resolve():
        terms.extend(_read_terms(auditor, warnings))
    patterns = privacy.get("patterns") or {}
    allow = privacy.get("allow_addresses") or []
    if not isinstance(patterns, Mapping) or not all(isinstance(v, str) for v in patterns.values()):
        raise GateUnavailable("privacy.patterns must map names to regex strings")
    if not isinstance(allow, list) or not all(isinstance(v, str) for v in allow):
        raise GateUnavailable("privacy.allow_addresses must be a list of strings")
    return Gate(
        deny_terms=list(dict.fromkeys(terms)),
        patterns={str(k): v for k, v in patterns.items()},
        allow_addresses=list(allow),
        warnings=warnings,
    )


def describe(hits: list[Hit]) -> str:
    parts = [f"{hit.label} in {hit.field}: {hit.match!r} (accept as {hit.key!r})" for hit in hits]
    return "Refused by the privacy gate: " + "; ".join(parts)


def segments(text: str, hits: list[Hit]) -> list[tuple[str, Hit | None]]:
    """Split text into plain and hit pieces for highlighting. Overlapping hits keep the first."""
    out: list[tuple[str, Hit | None]] = []
    pos = 0
    for hit in sorted(hits, key=lambda h: (h.start, -h.end)):
        if hit.start < pos:
            continue
        if hit.start > pos:
            out.append((text[pos : hit.start], None))
        out.append((text[hit.start : hit.end], hit))
        pos = hit.end
    if pos < len(text):
        out.append((text[pos:], None))
    return out


def _read_terms(path: Path, warnings: list[str]) -> list[str]:
    try:
        mode = path.stat().st_mode
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            warnings.append(f"{path} is readable by other users. Run: chmod 600 {path}")
        # utf-8-sig: a byte-order mark (some editors save one) would otherwise stick to the first term.
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        raise GateUnavailable(f"Can't read the deny-list {path}: {exc}") from exc
    except UnicodeDecodeError:
        # No "from exc": the decode error carries the file's bytes, and a deny-list is never printed.
        raise GateUnavailable(f"Can't read the deny-list {path}: it isn't UTF-8 text. Save it as UTF-8.") from None
    # A '#' starts a comment only at the start of a line or after whitespace, so a term can hold
    # one (name#tag). A term that starts with '#' (a hashtag) is written \#tag.
    terms = []
    for number, line in enumerate(lines, start=1):
        text = line.strip()
        if text.startswith("#"):
            if _HASHTAG_LINE.fullmatch(text):
                warnings.append(
                    f"{path} line {number} looks like a hashtag but starts with '#', so it is a comment. "
                    "To deny a hashtag, write it as \\#tag."
                )
            continue
        term = _INLINE_COMMENT.split(text, maxsplit=1)[0].strip()
        # Lists written when every '#' started a comment meant "name#note" to deny "name". Deny that
        # part too, so no existing list denies less than it used to.
        head = _UNESCAPED_HASH.split(term, maxsplit=1)[0].strip()
        for value in (term, head):
            value = value.replace("\\#", "#")
            if value and value not in terms:
                terms.append(value)
    return terms


_UNESCAPED_HASH = re.compile(r"(?<!\\)#")


_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _base58check(value: str) -> bool:
    """True for a Base58Check string with a valid checksum (BTC, LTC, DOGE, KMD... addresses)."""
    number = 0
    for char in value:
        index = _B58.find(char)
        if index < 0:
            return False
        number = number * 58 + index
    pad = len(value) - len(value.lstrip("1"))
    raw = b"\0" * pad + number.to_bytes((number.bit_length() + 7) // 8, "big")
    if len(raw) < 5:
        return False
    body, checksum = raw[:-4], raw[-4:]
    return hashlib.sha256(hashlib.sha256(body).digest()).digest()[:4] == checksum
