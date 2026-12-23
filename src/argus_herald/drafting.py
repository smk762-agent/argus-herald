"""Assisted drafting: a model writes the first draft of a digest or headline post.

A person still edits and approves every word. The model writes only the post's text; herald
adds the link and hashtags itself, then checks the rules in code, because a model doesn't
reliably follow them: no emoji unless the audience allows them, no links or hashtags of its
own, at most three items, and the post must fit the platform without clipping. A broken rule
gets one retry naming it; after that the template is used instead.

Backends:
- ``openai_compatible``: a local server (Ollama's ``/v1``, llama.cpp, vLLM). Preferred, because
  draft inputs stay on the machine. ``ARGUS_HERALD_LLM_BASE_URL`` and ``ARGUS_HERALD_LLM_MODEL``
  live in ``.env``. Each model call holds an argus-cortex GPU lease (kind ``draft`` in
  ``gpu-tenant.yaml``, batch priority), so argus-iris can place it and queue it behind a person's
  work; the coordinator is ``ARGUS_GPU_COORDINATOR`` and its siblings, off by default. When the
  grant names a node, the call goes there, still only to this machine or the LAN. The call stays
  on herald's stdlib ``LanHttpClient`` rather than cortex's ``RemoteBackend``: that needs httpx,
  and the LAN check would have to sit in front of it anyway.
- ``anthropic``: Claude, through the official SDK (``pip install 'argus-herald[claude]'``).
  Everything sent, instructions included, is scrubbed by the privacy gate first; without a gate
  nothing is sent.
"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

from argus_cortex.gpu import GpuCoordinator, GpuLeaseRefused, GpuLeaseTimeout, NullCoordinator, coordinator_from_env

from argus_herald.config import Audience, DraftingSettings
from argus_herald.http import Http, HttpClient, HttpError, LanHttpClient, check_lan_url
from argus_herald.models import Post
from argus_herald.platforms import Publisher
from argus_herald.privacy import PLACEHOLDER, Gate

MAX_ITEMS = 3
MIN_BUDGET = 80  # fewer characters than this and a model can't write a useful post
DEFAULT_CLAUDE_MODEL = "claude-opus-5-5"
_THINK = re.compile(r"(?is)<think>.*?</think>|^.*?</think>")
_EMOJI = re.compile("[\U0001f000-\U0001faff\U00002600-\U000027bf\U0001f1e6-\U0001f1ff\U00002b00-\U00002bff️]")
_URL = re.compile(r"https?://\S+|www\.\S+")
_HASHTAG = re.compile(r"(?<![\w&])#\w+")
# One line: the marker, the space after it and the first character of its text are on the line they
# start, so a lone "-" above a paragraph (with or without spaces or a carriage return after it) is not
# an item, and problems and repair count the same lines.
_ITEM = re.compile(r"(?m)^[^\S\n]*(?:[•\-*]|\d+[.)])[^\S\n]+(?=\S)")

# The ``draft`` kind of gpu-tenant.yaml (tests/test_drafting.py holds the two to each other). The
# footprint is the default model's; the broker uses its learned peak when a lease runs larger.
GPU_CALLER = "argus-herald"
GPU_KIND = "draft"
GPU_PRIORITY = "batch"  # a digest or announcement can wait for a person's work
GPU_VRAM_MB = 6300
GPU_MODEL_MB = 4800


class DraftingError(Exception):
    pass


@dataclass(frozen=True)
class Request:
    task: str  # digest | headline
    facts: str  # what happened, for the model
    opening: str = ""  # a line the post must start with (digest: period and counts)


class Backend:
    name = "template"
    remote = False

    def __init__(self, model: str) -> None:
        self.model = model

    @property
    def label(self) -> str:
        return f"{self.name}:{self.model}"

    def generate(self, system: str, prompt: str) -> str:  # pragma: no cover - overridden
        raise NotImplementedError


class OpenAICompatible(Backend):
    name = "openai_compatible"

    def __init__(
        self, http: Http, base_url: str, model: str, api_key: str = "", gpu: GpuCoordinator | None = None
    ) -> None:
        super().__init__(model)
        self.http, self.base_url, self.api_key = http, base_url.rstrip("/"), api_key
        self.gpu = gpu or NullCoordinator()

    def generate(self, system: str, prompt: str) -> str:
        """One model call, holding a GPU lease for exactly that call. A lease that is refused or not
        granted in time is a DraftingError, so the template is used instead."""
        try:
            with self.gpu.lease(
                caller=GPU_CALLER,
                kind=GPU_KIND,
                target=f"ollama:{self.model}",
                min_vram_mb=GPU_VRAM_MB,
                model_mb=GPU_MODEL_MB,
                priority=GPU_PRIORITY,
                preemptible=False,
            ) as lease:
                return self._chat(_on_node(self.base_url, lease.base_url), system, prompt)
        except (GpuLeaseRefused, GpuLeaseTimeout) as exc:
            raise DraftingError(f"no GPU lease for {self.model}: {exc}") from exc

    def _chat(self, base_url: str, system: str, prompt: str) -> str:
        url = f"{base_url}/chat/completions"
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key and base_url == self.base_url:  # the key is the configured server's, not a node's
            headers["Authorization"] = f"Bearer {self.api_key}"
        body = {
            "model": self.model,
            "stream": False,
            "temperature": 0.2,
            "max_tokens": 1200,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        }
        try:
            status, raw = self.http.request("POST", url, json.dumps(body).encode(), headers)
        except (HttpError, OSError) as exc:
            raise DraftingError(f"{self.name} unreachable: {exc}") from exc
        if status != 200:
            raise DraftingError(f"{self.name} answered HTTP {status}")
        try:
            content = json.loads(raw.decode("utf-8"))["choices"][0]["message"].get("content") or ""
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise DraftingError(f"{self.name} returned an unexpected response") from exc
        if not isinstance(content, str):
            raise DraftingError(f"{self.name} returned an unexpected response")
        return content


class AnthropicBackend(Backend):
    name = "anthropic"
    remote = True

    def __init__(self, model: str, effort: str, timeout: int) -> None:
        super().__init__(model)
        self.effort, self.timeout = effort, timeout

    def generate(self, system: str, prompt: str) -> str:
        try:
            import anthropic
        except ImportError as exc:
            raise DraftingError("drafting.backend anthropic needs: pip install 'argus-herald[claude]'") from exc
        try:
            client = anthropic.Anthropic(timeout=float(self.timeout), max_retries=2)
            # On a policy decline the API re-runs the request on a fallback model in the same call.
            response = client.beta.messages.create(
                model=self.model,
                max_tokens=16000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                output_config={"effort": self.effort},
                system=system,
                messages=[{"role": "user", "content": prompt}],
            )
        except anthropic.AuthenticationError as exc:
            raise DraftingError("Claude rejected the credentials (ANTHROPIC_API_KEY or `ant auth login`)") from exc
        except anthropic.RateLimitError as exc:
            raise DraftingError("Claude rate limit reached") from exc
        except anthropic.APIStatusError as exc:
            raise DraftingError(f"Claude answered HTTP {exc.status_code}") from exc
        except anthropic.APIConnectionError as exc:
            raise DraftingError("Claude unreachable") from exc
        if response.stop_reason == "refusal":
            raise DraftingError("Claude declined to draft this post")
        return "".join(block.text for block in response.content if block.type == "text")


def backend_from(settings: DraftingSettings, env: Mapping[str, str], http: Http) -> Backend | None:
    """The configured backend, or None for templates. Raises DraftingError when misconfigured."""
    if settings.backend == "openai_compatible":
        base = (env.get("ARGUS_HERALD_LLM_BASE_URL") or "").strip()
        model = (env.get("ARGUS_HERALD_LLM_MODEL") or "").strip() or settings.model
        if not base or not model:
            raise DraftingError("Set ARGUS_HERALD_LLM_BASE_URL and ARGUS_HERALD_LLM_MODEL in .env")
        _check_local_url(base)
        client = LanHttpClient(timeout=settings.timeout) if isinstance(http, HttpClient) else http
        try:
            gpu = coordinator_from_env()
        except ValueError as exc:  # an unknown ARGUS_GPU_COORDINATOR
            raise DraftingError(str(exc)) from exc
        return OpenAICompatible(client, base, model, (env.get("ARGUS_HERALD_LLM_API_KEY") or "").strip(), gpu)
    if settings.backend == "anthropic":
        return AnthropicBackend(settings.model or DEFAULT_CLAUDE_MODEL, settings.effort, settings.timeout)
    return None


def configured_backend(settings: DraftingSettings, env: Mapping[str, str], http: Http) -> tuple[Backend | None, str]:
    """(backend or None, a warning when assisted drafting is configured but can't run)."""
    try:
        return backend_from(settings, env, http), ""
    except DraftingError as exc:
        return None, f"assisted drafting is off: {exc}"


RESOLVE: Callable[[str], list[str]] | None = None  # how a node's name is resolved; None: the system resolver
# Cloud metadata services at private addresses, which the link-local test doesn't cover (AWS over IPv6, Alibaba).
_METADATA = frozenset(ipaddress.ip_address(ip) for ip in ("fd00:ec2::254", "100.100.100.200"))


def _system_resolve(host: str) -> list[str]:
    return [str(info[4][0]) for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)]


def _local_node(address: str) -> bool:
    """True for an address of this machine or a private network that isn't a metadata service's."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    # ::ffff:169.254.169.254 reaches the metadata address; early 3.12 releases don't unwrap it.
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return not (ip.is_link_local or ip.is_global or ip in _METADATA)


def _on_node(base_url: str, node_url: str | None) -> str:
    """*base_url* moved to the node a GPU lease names (its scheme, host and port; our path kept), or
    unchanged without one. Draft inputs stay local: the node must be this machine or the LAN over
    either scheme (https to anywhere is only for a URL the operator configured), and never a cloud
    metadata service. A LAN name is resolved and each of its addresses checked, since
    metadata.google.internal looks like one."""
    if not node_url:
        return base_url
    node, ours = urlsplit(node_url), urlsplit(base_url)
    refused = DraftingError("the GPU broker named a model node that isn't on this machine or the LAN")
    try:
        check_lan_url(urlunsplit(("http", node.netloc, "", "", "")))
    except ValueError as exc:
        raise refused from exc
    host = node.hostname or ""
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        addresses = [host]
    except ValueError:  # a host name: check_lan_url allowed only localhost and LAN suffixes
        try:
            addresses = (RESOLVE or _system_resolve)(host)
        except (OSError, UnicodeError) as exc:
            raise DraftingError(f"the GPU broker's model node {host} can't be resolved") from exc
    if node.scheme not in ("http", "https") or not addresses or not all(map(_local_node, addresses)):
        raise refused
    return urlunsplit((node.scheme, node.netloc, ours.path, "", "")).rstrip("/")


def _check_local_url(url: str) -> None:
    """https anywhere; plain http only to this machine or a private network address."""
    try:
        check_lan_url(url)
    except ValueError as exc:
        if "credentials" in str(exc):
            raise DraftingError("The model URL must not include credentials") from exc
        raise DraftingError(
            "ARGUS_HERALD_LLM_BASE_URL must be https://, or http:// to this machine or the LAN"
        ) from exc


# ---- prompting and checking ------------------------------------------------------------


def budget(publisher: Publisher, link: str) -> int:
    """Characters the model may use, leaving room for the link and hashtags. Never more than the
    platform leaves: where that is under MIN_BUDGET, draft() doesn't ask a model at all."""
    audience = publisher.audience
    limit = getattr(publisher, "limit", 10000)
    room = limit
    if link and not (audience and audience.link_placement == "reply"):
        room -= 25
    if audience and audience.hashtags and publisher.max_hashtags:
        room -= 2 + sum(len(t) + 2 for t in audience.hashtags[: publisher.max_hashtags])
    return max(0, min(room, 600))


def system_prompt(publisher: Publisher, request: Request, chars: int, scrub: Callable[[str], str] = str) -> str:
    """The instructions. *scrub* runs on the config's text by itself: the full stop added after it here
    would hide a value that a rule only matches at the end of the text (a config pattern ending in ``$``)."""
    audience: Audience | None = publisher.audience
    lines = [
        f"You write short posts for {publisher.label} announcing releases of open-source software.",
        "Write only the post text, in plain language. Be specific; no hype words.",
    ]
    if audience and audience.description:
        lines.append(f"The people reading it: {scrub(audience.description)}.")
    if audience and audience.tone:
        lines.append(f"Tone: {scrub(audience.tone)}.")
    lines += [
        "Do not include any links, URLs or hashtags; they are added separately.",
        "Do not use emoji." if not (audience and audience.emoji) else "Emoji are fine, sparingly.",
        f"Keep it under {chars} characters.",
    ]
    if request.task == "digest":
        lines += [
            f"After the opening line, pick the 1 to {MAX_ITEMS} releases that matter most to these readers; fewer is fine.",
            "One line per release, in this form: • <package short name> <version>: <what changed, under 12 words>",
            "Mention each package at most once. No sub-points, no headings, nothing after the list.",
        ]
    else:
        lines.append("One or two sentences on what someone can now do with this release.")
    if request.opening:
        lines.append(f"Start with exactly this line: {request.opening}")
    return "\n".join(lines)


def problems(text: str, publisher: Publisher, link: str, request: Request) -> list[str]:
    """Rules the generated text breaks."""
    found = []
    audience = publisher.audience
    if not text.strip():
        found.append("it was empty")
    if not (audience and audience.emoji) and _EMOJI.search(text):
        found.append("it used emoji; use none")
    if _URL.search(text):
        found.append("it included a link; leave links out")
    if _HASHTAG.search(text):
        found.append("it included hashtags; leave them out")
    items = len(_ITEM.findall(text))
    if items > MAX_ITEMS:
        found.append(f"it listed {items} items; list at most {MAX_ITEMS}")
    if request.opening and not text.strip().startswith(request.opening):
        found.append(f"it didn't start with: {request.opening}")
    rendered = publisher.render_post(Post(kind=request.task, subject="", text=text.strip(), link=link))
    if text.strip() and text.strip() not in rendered.body:
        found.append(f"it was too long; keep it under {budget(publisher, link)} characters")
    return found


def clean(raw: str) -> str:
    """The post text in a model's reply. Cleaned until nothing changes: removing one wrapper (a quote
    pair, a backtick inside a tag) can leave another for the next pass."""
    text = raw
    while (cleaned := _clean_once(text)) != text:
        text = cleaned
    return text


def _clean_once(raw: str) -> str:
    text = _THINK.sub("", raw).strip()
    text = re.sub(r"^```\w*\n|\n```$", "", text).strip()
    # Social posts are plain text: backticks and bold markers would show literally.
    text = text.replace("`", "").replace("**", "")
    text = text.strip()
    # Only a wrapping pair: a post may start or end on a quoted title.
    if len(text) >= 2 and text[0] == text[-1] == '"' and '"' not in text[1:-1]:
        text = text[1:-1]
    return text.strip()


def repair(text: str, publisher: Publisher, link: str, request: Request) -> tuple[str, list[str]]:
    """Fix what can be fixed without rewriting: remove emoji, and for a digest drop whole items
    from the end while there are too many or the post doesn't fit. Returns (text, what was done)."""
    done: list[str] = []
    audience = publisher.audience
    if not (audience and audience.emoji) and _EMOJI.search(text):
        text = re.sub(r"[ \t]*" + _EMOJI.pattern + r"+", "", text)
        done.append("removed emoji")
    if request.task != "digest":
        return text, done
    lines = text.strip().split("\n")  # the lines _ITEM sees; other separators stay as the model wrote them
    dropped = 0

    def too_long(candidate: str) -> bool:
        rendered = publisher.render_post(Post(kind="digest", subject="", text=candidate, link=link))
        return candidate not in rendered.body

    while True:
        joined = "\n".join(lines).strip()
        item_rows = [i for i, line in enumerate(lines) if _ITEM.match(line)]
        if len(item_rows) <= 1 or (len(item_rows) <= MAX_ITEMS and not too_long(joined)):
            break
        # The item runs over its indented continuation lines. What follows it (a closing line,
        # with or without a blank line before it) is kept, and still has to fit.
        start = item_rows[-1]
        end = start + 1
        while end < len(lines) and lines[end].strip() and lines[end][0].isspace() and not _ITEM.match(lines[end]):
            end += 1
        del lines[start:end]
        while start < len(lines) and not lines[start].strip() and (start == 0 or not lines[start - 1].strip()):
            del lines[start]
        dropped += 1
    if dropped:
        done.append(f"dropped {dropped} item{'s' if dropped != 1 else ''} to fit")
    return "\n".join(lines).strip(), done


def scrubber(backend: Backend, gate: Gate | None) -> Callable[[str], str]:
    """What private text goes through before *backend* sees it: the gate's scrub for a remote model, nothing
    for a local one. Facts are scrubbed with it before they are cut to length, so no value is cut in half first."""
    return gate.scrub if backend.remote and gate is not None else str


def draft(backend: Backend, publisher: Publisher, request: Request, link: str, gate: Gate | None) -> str:
    """Generate the post text, checked against the rules. Raises DraftingError to fall back."""
    scrub = scrubber(backend, gate)
    if backend.remote:
        if gate is None:
            raise DraftingError("privacy gate unavailable; nothing is sent to a remote model without it")
        if scrub(request.opening) != request.opening:  # the post must start with it, so no draft could pass
            raise DraftingError("the opening line has private text; it is not sent to a remote model")

    def ask(system: str, prompt: str) -> str:
        """The one way to the model. Private values are scrubbed before they are joined to other text, which
        could hide them from a rule anchored to the end; this pass covers the whole of what is sent."""
        return clean(backend.generate(scrub(system), scrub(prompt)))

    def broken_rules(text: str) -> list[str]:
        found = problems(text, publisher, link, request)
        if backend.remote and PLACEHOLDER.search(text):
            found.append("it repeated a [placeholder] that stands for removed text; leave that out")
        return found

    chars = budget(publisher, link)
    if chars < MIN_BUDGET:
        raise DraftingError(f"the link and hashtags leave {chars} characters on {publisher.label}; too few to draft")
    system = system_prompt(publisher, request, chars, scrub)
    # The facts are already joined, one value to a line end: scrub each line too, for the same anchored rules.
    facts = "\n".join(scrub(line) for line in scrub(request.facts).split("\n"))
    text = ask(system, facts)
    broken = broken_rules(text)
    if broken:
        text, _done = repair(text, publisher, link, request)
        broken = broken_rules(text)
    if broken:
        retry = (
            facts
            + "\n\nYour last draft broke these rules: "
            + "; ".join(broken)
            + ". Write it again, following every rule."
        )
        text = ask(system, retry)
        broken = broken_rules(text)
        if broken:
            text, _done = repair(text, publisher, link, request)
            broken = broken_rules(text)
    if broken:
        raise DraftingError("assisted draft broke the rules twice: " + "; ".join(broken))
    return text
