import os
import warnings

import pytest
from hypothesis import settings as _hyp

# Property tests (hypothesis): CI runs a fixed set of examples, so a red run is the same run on a re-try and a
# green one doesn't hide a flake behind luck; a local run explores new ones. HYPOTHESIS_PROFILE=deep hunts
# (thousands of examples per test) when the gate, a parser or the draft lifecycle changes.
_hyp.register_profile("ci", derandomize=True, deadline=None, print_blob=True, database=None)
_hyp.register_profile("dev", deadline=None)
_hyp.register_profile("deep", deadline=None, max_examples=3000)
_default = "ci" if os.environ.get("CI") else "dev"
_asked = os.environ.get("HYPOTHESIS_PROFILE") or _default
if _asked not in ("ci", "dev", "deep"):  # the variable is a common one: another project's name is not an error here
    warnings.warn(f"HYPOTHESIS_PROFILE={_asked!r} is not ci, dev or deep; using {_default}", stacklevel=1)
    _asked = _default
_hyp.load_profile(_asked)

# A deny-list term that appears in no fixture text. Tests never read the real private files.
DENY_TERM = "zz-private-term"


@pytest.fixture(autouse=True)
def private_denylist(tmp_path, monkeypatch):
    path = tmp_path / "opsec-denylist.txt"
    path.write_text(f"# test deny-list\n{DENY_TERM}\n", encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv("ARGUS_HERALD_OPSEC_DENYLIST", str(path))
    # An empty auditor list, so the real one is never read. It has to exist: a list named in
    # the environment but missing makes the gate unavailable.
    auditor = tmp_path / "auditor-denylist.txt"
    auditor.write_text("", encoding="utf-8")
    auditor.chmod(0o600)
    monkeypatch.setenv("AI_AUDIT_OPSEC_DENYLIST", str(auditor))
    return path


@pytest.fixture(autouse=True)
def no_github_token(monkeypatch):
    # A token in the shell switches GitHub polling from the feed to the API; tests that want it pass one.
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)


@pytest.fixture(autouse=True)
def no_suite_settings(monkeypatch):
    # A developer's suite file or shell may name a real mint; tests never read either.
    monkeypatch.setenv("ARGUS_ENV_FILE", "off")
    monkeypatch.delenv("ARGUS_MINT_URL", raising=False)
    for name in ("ARGUS_GPU_COORDINATOR", "ARGUS_GPU_BROKER_URL", "ARGUS_GPU_TENANT_MANIFEST"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def gate(private_denylist):
    from argus_herald.privacy import load_gate

    return load_gate({})


@pytest.fixture(autouse=True)
def no_dns(monkeypatch):
    # Tests never resolve a real name: every host a collector checks reads as one public address.
    # A GPU lease's node reads as one LAN address.
    from argus_herald import drafting, engagement

    monkeypatch.setattr(engagement, "RESOLVE", lambda host, port: ["93.184.215.14"])
    monkeypatch.setattr(drafting, "RESOLVE", lambda host: ["192.168.0.7"])
