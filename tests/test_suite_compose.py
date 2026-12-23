"""The containers can read the suite file, and herald does not copy the rest of it into the environment."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SUITE_MOUNT = "/etc/argus:/etc/argus:ro"


def _services(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["services"]


def test_both_compose_files_mount_the_suite_directory_and_join_its_group() -> None:
    """A file mount would pin a replaced inode and refuse to start when the host has no file (#78)."""
    for name in ("compose.yaml", "compose.suite.yaml"):
        services = _services(ROOT / name)
        assert set(services) >= {"watcher", "review"}
        for service in services.values():
            volumes = [item if isinstance(item, str) else "" for item in service["volumes"]]
            assert any(item.endswith(":/etc/argus:ro") for item in volumes)
            assert "8120" in [str(gid) for gid in service["group_add"]]
            assert all("/etc/argus/suite.env" not in item for item in volumes)
    # The default file names the host directory. The override may point somewhere else, at the same target.
    assert SUITE_MOUNT in _services(ROOT / "compose.yaml")["watcher"]["volumes"]


# Calls that look an attribute up by its name, under these names or as a module's attribute (operator.attrgetter).
_LOOKUPS = {"getattr", "hasattr", "getattr_static", "attrgetter", "methodcaller"}


def _apply_calls(source: str | bytes, filename: str = "<unknown>") -> list[int]:
    """Lines that reach the settings module's apply() in any of the usual spellings.

    These count: any `.apply` attribute; `apply` or `*` imported from a settings module; "apply" passed to one of
    _LOOKUPS; and any string containing "settings.apply" or "settings:apply" (a dotted attrgetter, resolve_name,
    exec). Herald has no other apply to call, so there is nothing to tell apart. A name built at run time, or a lookup
    in vars() or __dict__, is not seen.
    """
    lines = []
    for node in ast.walk(ast.parse(source, filename=filename)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if "settings.apply" in node.value or "settings:apply" in node.value:
                lines.append(node.lineno)
        elif isinstance(node, ast.Attribute) and node.attr == "apply":
            lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom) and "settings" in (node.module or ""):
            lines.extend(node.lineno for alias in node.names if alias.name in ("apply", "*"))
        elif (
            isinstance(node, ast.Call)
            and (node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")) in _LOOKUPS
            and any(isinstance(arg, ast.Constant) and arg.value == "apply" for arg in node.args)
        ):
            lines.append(node.lineno)
    return lines


@pytest.mark.parametrize(
    "source",
    [
        "from argus_cortex import settings\nsettings.apply()",
        "from argus_cortex.settings import apply\napply()",
        "from argus_cortex.settings import apply as load\nload()",
        "from argus_cortex.settings import *\napply()",
        "from argus_cortex import settings\ns = settings\ns.apply()",
        "import argus_cortex.settings as suite\nsuite.apply()",
        "from argus_cortex import settings\ngetattr(settings, 'apply')()",
        "import argus_cortex, operator\noperator.attrgetter('settings.apply')(argus_cortex)()",
        "import operator\nfrom argus_cortex import settings\noperator.attrgetter('apply')(settings)()",
        "from operator import methodcaller\nfrom argus_cortex import settings\nmethodcaller('apply')(settings)",
        "import inspect\nfrom argus_cortex import settings\ninspect.getattr_static(settings, 'apply')()",
        "import pkgutil\npkgutil.resolve_name('argus_cortex.settings:apply')()",
    ],
)
def test_the_guard_sees_the_usual_spellings_of_apply(source: str) -> None:
    assert _apply_calls(source)


@pytest.mark.parametrize(
    "source",
    [
        "from argus_cortex.peers import peer_url\npeer_url('mint')",
        "from argus_cortex.settings import Setting\nSetting",
        "x = 'apply'",
    ],
)
def test_the_guard_leaves_other_settings_use_alone(source: str) -> None:
    assert _apply_calls(source) == []


def test_herald_does_not_copy_the_suite_file_into_the_environment() -> None:
    """The one shared value, mint's address, is read by peer_url. apply() would hand every suite value to publishers."""
    sources = list((ROOT / "src" / "argus_herald").rglob("*.py"))
    assert sources
    found = {str(path.relative_to(ROOT)): _apply_calls(path.read_bytes(), str(path)) for path in sources}
    assert {name: lines for name, lines in found.items() if lines} == {}
