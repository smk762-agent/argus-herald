"""The containers can read the suite file, and herald does not copy the rest of it into the environment."""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SUITE_MOUNT = "/etc/argus:/etc/argus:ro"


def _services(path: Path) -> dict:
    return yaml.safe_load(path.read_text())["services"]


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


def test_herald_does_not_copy_the_suite_file_into_the_environment() -> None:
    """The one shared value, mint's address, is read by peer_url. apply() would hand every suite value to publishers."""
    sources = list((ROOT / "src" / "argus_herald").rglob("*.py"))
    assert sources
    assert all("settings.apply" not in path.read_text() for path in sources)
