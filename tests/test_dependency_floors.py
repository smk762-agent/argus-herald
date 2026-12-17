"""The lowest versions pyproject allows must not include releases with known flaws in code herald runs."""

import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"

# The first release with each fix: the review UI parses forms (python-multipart) and serves media
# with FileResponse (starlette); media.py decodes attached and mint images, WebP included (Pillow).
PATCHED = {
    "Pillow": Version("10.0.1"),  # CVE-2023-4863: bundled libwebp heap overflow
    "python-multipart": Version("0.0.18"),  # CVE-2024-53981: multipart header parsing ReDoS
    "starlette": Version("0.49.1"),  # FileResponse Range header DoS
}


def _floors() -> dict[str, Version]:
    deps = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["dependencies"]
    floors = {}
    for dep in deps:
        req = Requirement(dep)
        lows = [Version(s.version) for s in req.specifier if s.operator in (">=", "==", "~=")]
        floors[req.name] = max(lows) if lows else Version("0")
    return floors


@pytest.mark.parametrize(("name", "patched"), sorted(PATCHED.items()))
def test_no_allowed_version_predates_a_known_fix(name, patched):
    assert _floors()[name] >= patched, f"{name}'s floor admits releases before {patched}"
