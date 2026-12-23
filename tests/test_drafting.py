import json
import types

import pytest
from conftest import DENY_TERM

from argus_herald.config import Audience, ConfigError, Destination, DraftingSettings, load_config
from argus_herald.digest import build_digest, regenerate
from argus_herald.drafting import (
    AnthropicBackend,
    Backend,
    DraftingError,
    OpenAICompatible,
    Request,
    backend_from,
    clean,
    configured_backend,
    draft,
    problems,
)
from argus_herald.platforms import PatreonPublisher, TwitterPublisher
from argus_herald.privacy import Gate
from argus_herald.store import Store

OPENING = "Argus digest, 16–29 Nov 2026: 2 releases across 2 packages."
GOOD = OPENING + "\n\n• lens 0.13.0: caption facets for every image\n• atlas 0.4.0: painted coastlines"


class Chat:
    """An OpenAI-compatible server that answers with the queued replies, in order."""

    def __init__(self, *replies, status=200):
        self.replies, self.status, self.prompts = list(replies), status, []

    def request(self, method, url, body=None, headers=None):
        payload = json.loads(body)
        self.prompts.append(payload["messages"])
        text = self.replies.pop(0) if self.replies else ""
        return self.status, json.dumps({"choices": [{"message": {"content": text}}]}).encode()


def x(audience=None):
    return TwitterPublisher().configure(Destination(audience=audience))


def test_rules_and_cleaning():
    req = Request("digest", "facts", OPENING)
    assert problems(GOOD, x(), "https://e.org/d/", req) == []
    bad = OPENING + " 🚀\n\n• a\n• b\n• c\n• d https://x.org #python"
    found = problems(bad, x(), "https://e.org/d/", req)
    assert any("emoji" in p for p in found) and any("link" in p for p in found)
    assert any("hashtags" in p for p in found) and any("4 items" in p for p in found)
    assert any("didn't start with" in p for p in problems("Hello", x(), "", req))
    assert any("too long" in p for p in problems(OPENING + " " + "word " * 60, x(), "https://e.org", req))
    assert problems(GOOD + " 🙂", x(Audience(emoji=True)), "", req) == []
    assert clean('<think>plan it</think>\n"Hello"') == "Hello"
    assert clean("• lens 0.12.0: `serve` binds **localhost**") == "• lens 0.12.0: serve binds localhost"
    assert clean("reasoning without an opening tag</think>Hi") == "Hi"
    assert any("empty" in p for p in problems(clean("<think>only</think>"), x(), "", req))


def test_one_retry_names_the_rule_then_falls_back():
    req = Request("digest", "facts", OPENING)
    chat = Chat(GOOD + " 🚀")  # emoji is removed without asking again
    backend = OpenAICompatible(chat, "http://192.168.0.9:11434/v1", "m")
    assert draft(backend, x(), req, "https://e.org", None) == GOOD and len(chat.prompts) == 1
    chat = Chat(GOOD + " see https://x.org", GOOD)  # a link can't be repaired: one retry naming it
    backend = OpenAICompatible(chat, "http://192.168.0.9:11434/v1", "m")
    assert draft(backend, x(), req, "https://e.org", None) == GOOD
    assert "included a link" in chat.prompts[1][1]["content"]
    five = OPENING + "\n\n" + "\n".join(f"• pkg{i} 0.{i}.0: a short change" for i in range(5))
    trimmed = draft(OpenAICompatible(Chat(five), "http://localhost/v1", "m"), x(), req, "https://e.org", None)
    assert trimmed.count("•") == 3 and trimmed.endswith("pkg2 0.2.0: a short change")
    long_items = OPENING + "\n\n" + "\n".join(f"• pkg{i} 0.{i}.0: " + "longword " * 9 for i in range(3))
    fitted = draft(OpenAICompatible(Chat(long_items), "http://localhost/v1", "m"), x(), req, "https://e.org", None)
    assert 1 <= fitted.count("•") < 3
    with pytest.raises(DraftingError, match="twice"):
        draft(OpenAICompatible(Chat("Hello #python", "Hi #python"), "http://localhost/v1", "m"), x(), req, "", None)
    with pytest.raises(DraftingError, match="HTTP 500"):
        draft(OpenAICompatible(Chat(status=500), "http://localhost/v1", "m"), x(), req, "", None)


def test_remote_backend_gets_scrubbed_facts_and_needs_a_gate(gate):
    class Remote(Backend):
        name, remote = "remote", True

        def generate(self, system, prompt):
            self.seen = prompt
            return "A plain sentence about the release."

    backend = Remote("m")
    facts = f"Built on {DENY_TERM} at /home/alice/x, ping bob@corp.test from 192.168.200.20"
    draft(backend, x(), Request("headline", facts), "", gate)
    assert DENY_TERM not in backend.seen and "/home/alice" not in backend.seen and "bob@corp.test" not in backend.seen
    assert "[name]" in backend.seen and "[email]" in backend.seen and "[address]" in backend.seen
    backend.seen = None
    with pytest.raises(DraftingError, match="privacy gate unavailable"):
        draft(backend, x(), Request("headline", facts), "", None)
    assert backend.seen is None  # nothing reached the remote backend


def test_a_remote_backend_gets_no_private_text_in_any_part_of_a_call(tmp_path, gate):
    """The audience's description and tone come from the config and go into the system prompt."""
    calls = []

    class Remote(Backend):
        name, remote = "remote", True

        def generate(self, system, prompt):
            calls.append((system, prompt))
            return "see https://x.org"  # breaks a rule, so the retry is sent too

    settings, store, digest_id = _digest(tmp_path)
    audience = Audience(description=f"the {DENY_TERM} team", tone="like bob@corp.test")
    ids, _ = build_digest(store, settings, [x(audience)], digest_id, gate, Remote("m"))
    assert store.get(ids[0]).drafted_by == "template"
    store.close()
    assert len(calls) == 2
    for system, prompt in calls:
        assert DENY_TERM not in system + prompt and "bob@corp.test" not in system + prompt
        assert "the [name] team" in system and "like [email]" in system

    calls.clear()
    with pytest.raises(DraftingError, match="opening line has private text"):
        draft(Remote("m"), x(), Request("digest", "facts", f"News from {DENY_TERM}."), "", gate)
    assert calls == []


def test_text_added_around_a_private_value_does_not_hide_it_from_the_gate():
    """A pattern anchored to the end of the text, before the prompt's own full stop, at the end of a line of
    the facts, and at the end of the facts on the retry."""
    calls = []

    class Remote(Backend):
        name, remote = "remote", True

        def generate(self, system, prompt):
            calls.append((system, prompt))
            return "see https://x.org"  # breaks a rule, so the retry is sent too

    gate = Gate(patterns={"ticket": r"ticket-\d+$"})
    audience = Audience(description="fans of example-name.eth", tone="as in ticket-12")
    with pytest.raises(DraftingError, match="twice"):
        draft(Remote("m"), x(audience), Request("headline", "Summary: ticket-56\nFixes ticket-34"), "", gate)
    assert len(calls) == 2
    for system, prompt in calls:
        assert "fans of [address]." in system and "as in [redacted]." in system
        assert prompt.startswith("Summary: [redacted]\nFixes [redacted]")


def test_backend_config_and_urls(tmp_path):
    settings = DraftingSettings(backend="openai_compatible")
    assert configured_backend(settings, {}, Chat())[1].startswith(
        "assisted drafting is off: Set ARGUS_HERALD_LLM_BASE_URL"
    )
    env = {"ARGUS_HERALD_LLM_BASE_URL": "http://192.168.0.9:11434/v1", "ARGUS_HERALD_LLM_MODEL": "mistral-nemo"}
    assert backend_from(settings, env, Chat()).label == "openai_compatible:mistral-nemo"
    for url in ("http://example.com/v1", "ftp://192.168.0.9/v1", "http://user:pw@localhost/v1"):
        with pytest.raises(DraftingError):
            backend_from(settings, {**env, "ARGUS_HERALD_LLM_BASE_URL": url}, Chat())
    assert backend_from(DraftingSettings(), env, Chat()) is None
    assert backend_from(DraftingSettings(backend="anthropic"), {}, Chat()).label == "anthropic:claude-opus-5-5"
    path = tmp_path / "c.yaml"
    for bad in (
        "drafting: {backend: gpt}\n",
        "drafting: {models: {summary: x}}\n",
        "drafting: {timeout: 1}\n",
        "drafting: {effort: extreme}\n",
    ):
        path.write_text("pypi: {projects: [a]}\n" + bad, encoding="utf-8")
        with pytest.raises(ConfigError):
            load_config(path)
    path.write_text(
        "pypi: {projects: [a]}\ndrafting: {backend: openai_compatible, models: {digest: big}}\n", encoding="utf-8"
    )
    assert load_config(path).drafting.model_for("digest") == "big"


def test_anthropic_request_shape_and_refusal(monkeypatch):
    anthropic = pytest.importorskip("anthropic")  # the optional claude extra

    calls = []

    class FakeClient:
        def __init__(self, **kwargs):
            self.beta = types.SimpleNamespace(messages=types.SimpleNamespace(create=self.create))

        def create(self, **kwargs):
            calls.append(kwargs)
            stop = "refusal" if "decline" in kwargs["messages"][0]["content"] else "end_turn"
            return types.SimpleNamespace(stop_reason=stop, content=[types.SimpleNamespace(type="text", text="Done.")])

    monkeypatch.setattr(anthropic, "Anthropic", FakeClient)
    backend = AnthropicBackend("claude-opus-5-5", "low", 30)
    assert backend.generate("sys", "facts") == "Done."
    sent = calls[0]
    assert sent["model"] == "claude-opus-5-5" and sent["fallbacks"] == "default"
    assert sent["betas"] == ["server-side-fallback-2026-07-01"] and sent["output_config"] == {"effort": "low"}
    assert "temperature" not in sent
    with pytest.raises(DraftingError, match="declined"):
        backend.generate("sys", "please decline")


def _digest(tmp_path):
    from datetime import date

    from argus_herald.config import DigestSettings

    settings = DigestSettings(anchor=date(2026, 11, 16), site_url="https://example.org/updates/", site_dir=tmp_path)
    store = Store(tmp_path / "s.sqlite")
    for project, version, day in (("argus-lens", "0.13.0", 18), ("argus-atlas", "0.4.0", 19)):
        store.add_release(
            project=project,
            version=version,
            released_at=f"2026-11-{day}T00:00:00+00:00",
            summary="s",
            notes="### Added\n- Something new\n",
            url=f"https://pypi.org/project/{project}/{version}/",
        )
    return settings, store, store.create_digest("2026-11-16", "2026-11-29", "2026-11-30T00:00:00+00:00")


def test_digest_uses_the_model_and_falls_back_with_a_note(tmp_path, gate):
    settings, store, digest_id = _digest(tmp_path)
    backend = OpenAICompatible(Chat(GOOD, "#news", "#news"), "http://localhost/v1", "nemo")
    ids, _ = build_digest(store, settings, [TwitterPublisher(), PatreonPublisher()], digest_id, gate, backend)
    x_draft, patreon = store.get(ids[0]), store.get(ids[1])
    assert x_draft.drafted_by == "openai_compatible:nemo"
    assert x_draft.body == GOOD + "\n\nhttps://example.org/updates/2026-11-30-digest/"
    assert patreon.drafted_by == "template" and patreon.note.startswith(
        "Template used: assisted draft broke the rules twice"
    )

    store.update_text(ids[0], "", "My words", ("pending",))
    with pytest.raises(ValueError, match="edited by a person"):
        regenerate(store, settings, TwitterPublisher(), ids[0], backend, gate)
    backend.http.replies = [GOOD]
    regenerate(store, settings, TwitterPublisher(), ids[0], backend, gate, force=True)
    assert store.get(ids[0]).body.startswith(OPENING) and not store.get(ids[0]).edited
    store.close()


def test_regenerate_keeps_an_edit_made_while_the_model_was_drafting(tmp_path, gate):
    settings, store, digest_id = _digest(tmp_path)
    ids, _ = build_digest(store, settings, [TwitterPublisher()], digest_id, gate)

    class EditMeanwhile(Chat):
        def request(self, method, url, body=None, headers=None):
            store.update_text(ids[0], "", f"Written during call {len(self.prompts) + 1}", ("pending",))
            return super().request(method, url, body, headers)

    backend = OpenAICompatible(EditMeanwhile(GOOD), "http://localhost/v1", "nemo")
    with pytest.raises(ValueError, match="changed while it was being regenerated"):
        regenerate(store, settings, TwitterPublisher(), ids[0], backend, gate)
    assert store.get(ids[0]).body == "Written during call 1"
    backend.http.replies = [GOOD]  # with force, an edit made before regenerating is replaced; one made during it isn't
    with pytest.raises(ValueError, match="changed while"):
        regenerate(store, settings, TwitterPublisher(), ids[0], backend, gate, force=True)
    assert store.get(ids[0]).body == "Written during call 2"
    store.close()


def test_regenerate_keeps_a_draft_that_left_pending_and_came_back_while_the_model_was_drafting(
    tmp_path, gate, monkeypatch
):
    import argus_herald.store as store_module

    settings, store, digest_id = _digest(tmp_path)
    ids, _ = build_digest(store, settings, [TwitterPublisher()], digest_id, gate)
    before = store.get(ids[0]).body

    class ApproveAndWithdrawMeanwhile(Chat):
        def request(self, method, url, body=None, headers=None):
            # Its text is untouched, but it was approved and sent back: a later updated_at.
            monkeypatch.setattr(store_module, "utc_now_iso", lambda: "2999-01-01T00:00:00+00:00")
            store.transition(ids[0], ("pending",), "approved")
            store.transition(ids[0], ("approved",), "pending")
            return super().request(method, url, body, headers)

    backend = OpenAICompatible(ApproveAndWithdrawMeanwhile(GOOD), "http://localhost/v1", "nemo")
    with pytest.raises(ValueError, match="changed while it was being regenerated"):
        regenerate(store, settings, TwitterPublisher(), ids[0], backend, gate)
    assert store.get(ids[0]).body == before
    store.close()


def test_dropping_an_item_keeps_the_closing_line():
    from argus_herald.drafting import repair

    req = Request("digest", "facts", OPENING)
    outro = "Full notes on the site."
    five = OPENING + "\n\n" + "\n".join(f"• pkg{i} 0.{i}.0: a short change" for i in range(5)) + "\n\n" + outro
    text, done = repair(five, x(), "https://e.org", req)
    assert text.count("•") == 3 and text.endswith("\n\n" + outro) and "\n\n\n" not in text
    assert done == ["dropped 2 items to fit"]
    # A wrapped item goes as a whole, and the closing line still counts toward the fit.
    wrapped = (
        OPENING
        + "\n\n• a 0.1.0: one\n• b 0.2.0: two\n• c 0.3.0: three\n• d 0.4.0: four\n  and its second line\n\n"
        + outro
    )
    text, _ = repair(wrapped, x(), "https://e.org", req)
    assert "second line" not in text and text.endswith("• c 0.3.0: three\n\n" + outro)
    long_items = (
        OPENING + "\n\n" + "\n".join(f"• pkg{i} 0.{i}.0: " + "longword " * 9 for i in range(3)) + "\n\n" + outro
    )
    text, _ = repair(long_items, x(), "https://e.org", req)
    assert 1 <= text.count("•") < 3 and text.endswith(outro)
    assert problems(text, x(), "https://e.org", req) == [] or text.count("•") == 1
    # An LLM often puts the closing line straight after the list, with no blank line.
    tight = OPENING + "\n\n" + "\n".join(f"• pkg{i} 0.{i}.0: a short change" for i in range(5)) + "\n" + outro
    text, done = repair(tight, x(), "https://e.org", req)
    assert text.count("•") == 3 and text.endswith("pkg2 0.2.0: a short change\n" + outro)
    assert done == ["dropped 2 items to fit"]


def test_clean_only_unwraps_a_wrapping_pair_of_quotes():
    assert clean('Just finished "Dune"') == 'Just finished "Dune"'
    assert clean('"Fast" is the word for 0.3') == '"Fast" is the word for 0.3'
    assert clean(' "Hello there" ') == "Hello there"
    assert clean('"') == '"'
    assert clean('"Foo" ships today, read "Bar"') == '"Foo" ships today, read "Bar"'


@pytest.mark.parametrize(
    "payload",
    [
        [],
        "text",
        {"choices": None},
        {"choices": [{"message": "x"}]},
        {"choices": [{"message": None}]},
        {"choices": [5]},
    ],
)
def test_a_200_with_the_wrong_shape_is_a_drafting_error(payload):
    from argus_herald.drafting import OpenAICompatible

    class Odd:
        def request(self, method, url, body=None, headers=None):
            return 200, json.dumps(payload).encode()

    with pytest.raises(DraftingError, match="unexpected response"):
        OpenAICompatible(Odd(), "http://localhost:1/v1", "m").generate("system", "prompt")


# ---- GPU lease (#77) ------------------------------------------------------------------------


class Coordinator:
    """Records each lease: its options, and whether it was released and how."""

    name = "test"

    def __init__(self, base_url=None, refuse=None):
        self.base_url, self.refuse, self.leases = base_url, refuse, []

    def lease(self, **options):
        import contextlib

        from argus_cortex.gpu import GpuLease

        @contextlib.contextmanager
        def held():
            if self.refuse:
                raise self.refuse
            record = {"options": options, "released": None}
            self.leases.append(record)
            try:
                yield GpuLease(via="broker", base_url=self.base_url)
            except BaseException:
                record["released"] = "failed"
                raise
            record["released"] = "ok"

        return held()


class Seen(Chat):
    def request(self, method, url, body=None, headers=None):
        self.urls = [*getattr(self, "urls", []), url]
        self.keyed = "Authorization" in (headers or {})
        return super().request(method, url, body, headers)


def test_local_draft_takes_one_lease_and_releases_it():
    from argus_herald import drafting

    gpu = Coordinator()
    req = Request("digest", "facts", OPENING)
    assert draft(OpenAICompatible(Chat(GOOD), "http://localhost/v1", "nemo", gpu=gpu), x(), req, "", None) == GOOD
    assert len(gpu.leases) == 1 and gpu.leases[0]["released"] == "ok"
    assert gpu.leases[0]["options"] == {
        "caller": "argus-herald",
        "kind": drafting.GPU_KIND,
        "target": "ollama:nemo",
        "min_vram_mb": drafting.GPU_VRAM_MB,
        "model_mb": drafting.GPU_MODEL_MB,
        "priority": "batch",
        "preemptible": False,
    }
    gpu = Coordinator()
    with pytest.raises(DraftingError, match="HTTP 500"):
        draft(OpenAICompatible(Chat(status=500), "http://localhost/v1", "m", gpu=gpu), x(), req, "", None)
    assert [lease["released"] for lease in gpu.leases] == ["failed"]


def test_lease_node_refusal_and_timeout():
    from argus_cortex.gpu import GpuLeaseRefused, GpuLeaseTimeout

    chat = Seen(GOOD)
    node = Coordinator("http://192.168.0.7:11434/")
    backend = OpenAICompatible(chat, "http://localhost:11434/v1", "m", "key", gpu=node)
    draft(backend, x(), Request("digest", "facts", OPENING), "", None)
    assert chat.urls == ["http://192.168.0.7:11434/v1/chat/completions"] and not chat.keyed
    chat = Seen(GOOD)
    OpenAICompatible(chat, "http://localhost:11434/v1", "m", "key", gpu=Coordinator()).generate("s", "p")
    assert chat.urls == ["http://localhost:11434/v1/chat/completions"] and chat.keyed
    chat = Seen(GOOD)
    OpenAICompatible(chat, "http://localhost/v1", "m", gpu=Coordinator("https://gpu2.lan")).generate("s", "p")
    assert chat.urls == ["https://gpu2.lan/v1/chat/completions"]
    for node in (
        "http://example.com:11434",
        "https://example.com",
        "http://169.254.169.254",
        "http://[::ffff:169.254.169.254]",
        "http://[fe80::1]",
        "ftp://localhost",
    ):
        chat = Seen(GOOD)
        gpu = Coordinator(node)
        with pytest.raises(DraftingError, match="isn't on this machine or the LAN"):
            OpenAICompatible(chat, "http://localhost/v1", "m", gpu=gpu).generate("s", "p")
        assert not getattr(chat, "urls", None) and gpu.leases[0]["released"] == "failed"
    for refusal in (GpuLeaseRefused("full"), GpuLeaseTimeout("waited")):
        chat = Seen(GOOD)
        with pytest.raises(DraftingError, match="no GPU lease"):
            OpenAICompatible(chat, "http://localhost/v1", "m", gpu=Coordinator(refuse=refusal)).generate("s", "p")
        assert not getattr(chat, "urls", None)


def test_other_backends_take_no_lease(monkeypatch):
    import argus_herald.drafting as drafting

    calls, real = [], drafting.coordinator_from_env
    monkeypatch.setattr(drafting, "coordinator_from_env", lambda: calls.append(1) or Coordinator())
    assert backend_from(DraftingSettings(), {}, Chat()) is None
    assert backend_from(DraftingSettings(backend="anthropic"), {}, Chat()) is not None
    assert not hasattr(AnthropicBackend("m", "low", 5), "gpu") and calls == []
    env = {"ARGUS_HERALD_LLM_BASE_URL": "http://localhost/v1", "ARGUS_HERALD_LLM_MODEL": "m"}
    assert isinstance(backend_from(DraftingSettings(backend="openai_compatible"), env, Chat()).gpu, Coordinator)
    assert calls == [1]
    monkeypatch.setattr(drafting, "coordinator_from_env", real)
    monkeypatch.setenv("ARGUS_GPU_COORDINATOR", "nonsense")
    assert (
        "unknown GPU coordinator" in configured_backend(DraftingSettings(backend="openai_compatible"), env, Chat())[1]
    )


def test_gpu_tenant_manifest_matches_the_lease():
    from pathlib import Path

    from argus_cortex.gpu_wire import load_tenant_manifest

    import argus_herald.drafting as drafting

    manifest = load_tenant_manifest(Path(__file__).resolve().parent.parent / "gpu-tenant.yaml")
    assert manifest.tenant == drafting.GPU_CALLER
    (kind,) = manifest.kinds
    assert (kind.kind, kind.vram_mb, kind.model_mb) == (drafting.GPU_KIND, drafting.GPU_VRAM_MB, drafting.GPU_MODEL_MB)
    assert (kind.priority, kind.preemptible) == (drafting.GPU_PRIORITY, False)
    assert kind.target.startswith("ollama:")


def test_no_model_call_when_the_link_and_hashtags_leave_no_room():
    """X's 280 characters, less the link and two long hashtags, leave 9: asking a model for 80 would
    only fail the length rule twice. budget() never claims more than the platform leaves."""
    from argus_herald.drafting import budget

    publisher = x(Audience(hashtags=("a" * 120, "b" * 120)))
    assert budget(publisher, "https://e.org") == 9
    chat = Chat(GOOD)
    with pytest.raises(DraftingError, match="leave 9 characters"):
        draft(
            OpenAICompatible(chat, "http://localhost/v1", "m"),
            publisher,
            Request("headline", "facts"),
            "https://e.org",
            None,
        )
    assert chat.prompts == []
    assert budget(x(), "https://e.org") == 255


@pytest.mark.parametrize(
    "addresses",
    [
        ["169.254.169.254"],  # metadata.google.internal
        ["192.168.0.7", "169.254.169.254"],
        ["::ffff:169.254.169.254"],
        ["fe80::1%eth0"],
        ["fd00:ec2::254"],
        ["93.184.215.14"],  # a LAN name that leaves the LAN
        [],
        None,
    ],
)
def test_a_lease_node_name_must_resolve_to_the_lan(monkeypatch, addresses):
    from argus_herald import drafting

    def resolve(host):
        assert host == "metadata.google.internal"
        if addresses is None:
            raise OSError("unknown")
        return addresses

    monkeypatch.setattr(drafting, "RESOLVE", resolve)
    chat, gpu = Seen(GOOD), Coordinator("http://metadata.google.internal")
    with pytest.raises(DraftingError, match="isn't on this machine or the LAN|can't be resolved"):
        OpenAICompatible(chat, "http://localhost/v1", "m", gpu=gpu).generate("s", "p")
    assert not getattr(chat, "urls", None)


class RemoteModel(Backend):
    remote = True

    def __init__(self, *replies):
        super().__init__("m")
        self.replies, self.calls = list(replies), []

    def generate(self, system, prompt):
        self.calls.append((system, prompt))
        return self.replies.pop(0) if self.replies else "#news"


def test_notes_are_scrubbed_before_they_are_cut(tmp_path):
    """A private value across the cut would lose its end, and with it the part the gate knows it by."""
    from argus_herald.digest import _digest_facts, _headline_facts
    from argus_herald.digest import window_of as window

    settings, store, digest_id = _digest(tmp_path)
    term = "zz private codename"
    gate = Gate(deny_terms=[term])
    row = dict(store.release("argus-lens", "0.13.0"))
    for cut, facts in (
        (1500, lambda r, s: _headline_facts(r, s)),
        (500, lambda r, s: _digest_facts(store, window(store.digest(digest_id)), [r], s)),
        (118, lambda r, s: _digest_facts(store, window(store.digest(digest_id)), [r], s)),
    ):
        notes = "- " + ("word " * 400)[: cut - 13] + " " + term + " tail"
        row["notes"] = notes
        assert "zz priv" in facts(row, str)  # the cut falls inside the term
        assert "zz priv" not in facts(row, gate.scrub)
    store.close()


def test_a_remote_draft_that_repeats_a_placeholder_is_refused():
    gate = Gate(deny_terms=["zz-term"])
    req = Request("headline", "Fixes a bug zz-term found")
    model = RemoteModel("Fixes a bug [name] found.", "Fixes a bug.")
    assert draft(model, x(), req, "", gate) == "Fixes a bug."
    assert "[placeholder]" in model.calls[1][1]
    # A local model's text is its own: nothing was replaced in what it was sent.
    local = OpenAICompatible(Chat("Adds [name] fields."), "http://localhost/v1", "m")
    assert draft(local, x(), req, "", None) == "Adds [name] fields."
