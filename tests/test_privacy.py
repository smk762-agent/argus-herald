import pytest
from conftest import DENY_TERM

from argus_herald.models import APPROVED, PENDING
from argus_herald.platforms import TwitterPublisher
from argus_herald.privacy import Gate, GateUnavailable, load_gate, segments
from argus_herald.store import Store
from argus_herald.workflow import PrivacyRefused, ReviewError, accept_hit, approve, edit_draft, publish_draft

# Public, well-known addresses (the Bitcoin genesis address and a documented bech32 example).
GENESIS = "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa"
BECH32 = "bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq"
EVM = "0x" + "ab" * 20


def rules(gate, text):
    return [(hit.rule, hit.match) for hit in gate.scan(text)]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("served from 192.168.0.10.", [("private-ip", "192.168.0.10")]),
        ("10.1.2.3 and 172.16.5.4", [("private-ip", "10.1.2.3"), ("private-ip", "172.16.5.4")]),
        ("link-local 169.254.1.1", [("private-ip", "169.254.1.1")]),
        ("ula fd12:3456::1", [("private-ip", "fd12:3456::1")]),
        ("public 8.8.8.8, loopback 127.0.0.1, version 1.2.3.4", []),
        ("see /home/alice/project", [("home-path", "/home/alice")]),
        (r"C:\Users\bob\file", [("home-path", "C:\\Users\\bob")]),
        ("mail bob@corp.test", [("email", "bob@corp.test")]),
        ("alice@example.org and 1+dev@users.noreply.github.com", []),
        ("host printer.lan answered", [("lan-host", "printer.lan")]),
        (f"tip {EVM}", [("crypto-address", EVM)]),
        (f"btc {GENESIS}", [("crypto-address", GENESIS)]),
        (f"btc {GENESIS[:-1]}b", []),  # bad checksum: not an address
        (f"bech32 {BECH32}", [("crypto-address", BECH32)]),
        ("send to example-name.eth", [("crypto-address", "example-name.eth")]),
        ("send to example-name.eth. Thanks", [("crypto-address", "example-name.eth")]),
        ("send to example-name.eth.", [("crypto-address", "example-name.eth")]),
        ("see example-name.eth.limo", [("crypto-address", "example-name.eth")]),
        ("see example-name.eth.link.", [("crypto-address", "example-name.eth")]),
        ("see example-name.eth.example and example-name.eth.limousine", []),
        ("pay pay.example-name.eth now", [("crypto-address", "pay.example-name.eth")]),
        ("so...example-name.eth", [("crypto-address", "example-name.eth")]),
        ("on db.nas.lan today", [("lan-host", "db.nas.lan")]),
        ("in my_x.db.nas.lan", [("lan-host", "db.nas.lan")]),
        (r"in C:\Users\bob\x", [("home-path", r"C:\Users\bob")]),
        (r"in C:\Users\Bob Smith\x", [("home-path", r"C:\Users\Bob Smith")]),
        ("in C:\\Users\\", [("home-path", "C:\\Users\\")]),
        ("send to _example-name.eth_", [("crypto-address", "example-name.eth")]),
        ("send to __example-name.eth.__", [("crypto-address", "example-name.eth")]),
        ("call my_name.eth and name.eth_call", []),
        ("on _nas.lan_ and __box.local__", [("lan-host", "nas.lan"), ("lan-host", "box.local")]),
        ("set config.local_settings in my_config.local", []),
        ("at _fe80::1_", [("private-ip", "fe80::1")]),
        ("in _/home/bob/x_", [("home-path", "/home/bob")]),
        ("at 9, _UTC+5_", [("tz-offset", "UTC+5")]),
        ("Date: 17:58:06 2026 -0500", [("tz-offset", "-0500")]),
        ("at 2026-11-15T09:00:00+05:30 it broke", [("tz-offset", "+05:30")]),
        ("UTC+5 evening", [("tz-offset", "UTC+5")]),
        ("2026-11-15T09:00:00+00:00 or 09:00:00Z or UTC+0", []),
        (f"from {DENY_TERM.upper()} today", [("deny-term", DENY_TERM.upper())]),
        (f"x{DENY_TERM}y", []),  # part of a longer word
        ("argus-atlas 0.2.0 is out. https://pypi.org/project/argus-atlas/0.2.0/", []),
    ],
)
def test_builtin_checks(gate, text, expected):
    assert rules(gate, text) == expected


def test_tailscale_and_cgnat_addresses_are_internal():
    gate = Gate()
    assert rules(gate, "tailscale 100.101.102.103") == [("private-ip", "100.101.102.103")]
    assert rules(gate, "public 100.63.255.255 and 100.128.0.1") == []  # either side of 100.64.0.0/10


def test_allow_list_and_custom_patterns(private_denylist):
    gate = load_gate({"allow_addresses": [EVM.upper().replace("0X", "0x")], "patterns": {"ticket": r"TICKET-\d+"}})
    assert rules(gate, f"contract {EVM}, see TICKET-42") == [("pattern:ticket", "TICKET-42")]
    with pytest.raises(GateUnavailable, match="not a valid regex"):
        load_gate({"patterns": {"bad": "("}})


def test_fails_closed_without_the_denylist(tmp_path, monkeypatch):
    monkeypatch.setenv("ARGUS_HERALD_OPSEC_DENYLIST", str(tmp_path / "missing.txt"))
    with pytest.raises(GateUnavailable, match="deny-list is missing"):
        load_gate({})


def test_merges_the_auditor_list_and_warns_on_loose_permissions(private_denylist, tmp_path, monkeypatch):
    auditor = tmp_path / "auditor.txt"
    auditor.write_text("other-secret # comment\n", encoding="utf-8")
    auditor.chmod(0o600)
    monkeypatch.setenv("AI_AUDIT_OPSEC_DENYLIST", str(auditor))
    private_denylist.chmod(0o644)
    gate = load_gate({})
    assert rules(gate, "an other-secret here") == [("deny-term", "other-secret")]
    assert any("chmod 600" in warning for warning in gate.warnings)


def test_segments_mark_hits_and_skip_overlaps(gate):
    text = "a bob@corp.test b"
    hits = gate.scan(text)
    assert segments(text, hits) == [("a ", None), ("bob@corp.test", hits[0]), (" b", None)]


def _store_with(tmp_path, body):
    store = Store(tmp_path / "state.sqlite")
    draft_id, _ = store.add_draft(
        project="argus-atlas",
        version="1",
        platform="twitter",
        title="",
        body=body,
        link="https://pypi.org/project/argus-atlas/1/",
    )
    return store, draft_id


def test_approve_refuses_until_edited_or_accepted(tmp_path, gate):
    store, draft_id = _store_with(tmp_path, f"ping bob@corp.test or {EVM}")
    with pytest.raises(PrivacyRefused) as refused:
        approve(store, TwitterPublisher(), draft_id, None, gate=gate)
    assert {hit.rule for hit in refused.value.hits} == {"email", "crypto-address"}
    assert store.get(draft_id).status == PENDING

    with pytest.raises(ReviewError, match="needs a note"):
        accept_hit(store, gate, draft_id, f"crypto-address:{EVM}", "  ")
    with pytest.raises(ReviewError, match="no open privacy hit"):
        accept_hit(store, gate, draft_id, "email:someone@else.test", "why")
    accept_hit(store, gate, draft_id, f"crypto-address:{EVM}", "the public demo contract")
    edit_draft(store, TwitterPublisher(), draft_id, "", f"ping us or {EVM}")
    assert approve(store, TwitterPublisher(), draft_id, None, gate=gate).status == APPROVED
    assert store.accepted(draft_id) == {f"crypto-address:{EVM}": "the public demo contract"}


def test_publish_checks_again(tmp_path, gate, private_denylist):
    store, draft_id = _store_with(tmp_path, "argus-atlas 1 is out, built on newterm")
    approve(store, TwitterPublisher(), draft_id, None, gate=gate)
    private_denylist.write_text(f"{DENY_TERM}\nnewterm\n", encoding="utf-8")
    with pytest.raises(PrivacyRefused):
        publish_draft(store, TwitterPublisher(), store.get(draft_id), {}, None, gate=load_gate({}))
    assert store.get(draft_id).status == APPROVED


def test_scrub_redacts_the_whole_of_overlapping_hits(private_denylist):
    private_denylist.write_text("alpha bravo\nbravo charlie-delta\n", encoding="utf-8")
    gate = load_gate({"patterns": {"ticket": r"delta TICKET-\d+"}})
    scrubbed = gate.scrub("start alpha bravo charlie-delta TICKET-42 end")
    for leaked in ("alpha", "bravo", "charlie", "delta", "TICKET", "42"):
        assert leaked not in scrubbed
    assert scrubbed.startswith("start ") and scrubbed.endswith(" end")
    assert gate.scrub("plain text stays") == "plain text stays"


def test_fails_closed_when_the_named_auditor_list_is_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_AUDIT_OPSEC_DENYLIST", str(tmp_path / "moved-away.txt"))
    with pytest.raises(GateUnavailable, match="auditor deny-list named by AI_AUDIT_OPSEC_DENYLIST is missing"):
        load_gate({})
    # The default place may be absent: only a list someone named has to exist.
    monkeypatch.delenv("AI_AUDIT_OPSEC_DENYLIST")
    monkeypatch.setattr("argus_herald.privacy.AUDITOR_DENYLIST", tmp_path / "not-installed.txt")
    assert load_gate({}).deny_terms


def test_deny_terms_can_hold_a_hash_and_comments_still_work(private_denylist):
    private_denylist.write_text(
        "# a comment line\n  # an indented one\nname#tag\n\\#hashtagterm\nplain-term # a trailing comment\n#lonelytag\n",
        encoding="utf-8",
    )
    private_denylist.chmod(0o600)
    gate = load_gate({})
    assert gate.deny_terms == ["name#tag", "name", "#hashtagterm", "plain-term"]
    found = rules(gate, "see name#tag and #hashtagterm and plain-term")
    for term in ("name#tag", "#hashtagterm", "plain-term"):
        assert ("deny-term", term) in found
    # A list written when '#' always began a comment meant "name#tag" to deny "name"; it still does.
    assert rules(gate, "a name alone") == [("deny-term", "name")]
    # The hashtag-shaped comment is flagged by line number, without repeating it.
    assert [w for w in gate.warnings if "line 6" in w and "\\#tag" in w and "lonelytag" not in w]


def test_blank_deny_terms_match_nothing_and_the_others_still_work():
    gate = Gate(deny_terms=["", "  ", " spaced-term "])
    assert rules(gate, "a plain, harmless line.") == []
    assert gate.scrub("a plain, harmless line.") == "a plain, harmless line."
    assert rules(gate, "the spaced-term here") == [("deny-term", "spaced-term")]


def test_a_byte_order_mark_does_not_disable_the_first_deny_term(private_denylist):
    private_denylist.write_bytes(b"\xef\xbb\xbfbom-first-term\n")
    assert rules(load_gate({}), "a bom-first-term here") == [("deny-term", "bom-first-term")]


def test_a_deny_list_that_is_not_utf8_fails_closed_without_showing_it(private_denylist):
    private_denylist.write_bytes("caf\u00e9-secret\n".encode("latin-1"))
    with pytest.raises(GateUnavailable, match="isn't UTF-8") as caught:
        load_gate({})
    assert "caf" not in str(caught.value) and caught.value.__cause__ is None


def test_scrub_leaves_no_part_of_a_longer_host_or_windows_path_and_keeps_its_own_placeholders():
    text = r"db.nas.lan, C:\Users\Bob Smith\notes, pay.example-name.eth"
    assert Gate().scrub(text) == r"[host], [path]\notes, [address]"
    names = Gate(deny_terms=["name", "zz-term"])  # the term is also what a placeholder says
    once = names.scrub("zz-term and a name")
    assert once == "[name] and a [name]"
    assert names.scrub(once) == once
