"""A tag publishes a GitHub Release only after PyPI, with that version's changelog section as its notes."""

from __future__ import annotations

import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
RELEASE = ROOT / ".github" / "workflows" / "release.yml"


def _job() -> dict:
    workflow = yaml.safe_load(RELEASE.read_text())
    assert workflow["permissions"]["contents"] == "read"
    writers = [
        name for name, job in workflow["jobs"].items() if (job.get("permissions") or {}).get("contents") == "write"
    ]
    assert writers == ["github-release"]
    return workflow["jobs"]["github-release"]


def _runs(job: dict) -> str:
    return "\n".join(step.get("run", "") for step in job.get("steps", []))


def test_a_tag_gets_a_github_release_after_pypi() -> None:
    """v0.4.0 was tagged and published with no GitHub Release: release.yml had no job for one."""
    job = _job()
    assert job["needs"] == "publish-pypi"
    assert job["if"] == "!cancelled() && needs.publish-pypi.result == 'success'"
    assert job["permissions"] == {"contents": "write"}
    run = _runs(job)
    assert "CHANGELOG.md" in run
    assert "gh release create" in run and "gh release edit" in run
    assert "dist/*" in run
    checkout = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["persist-credentials"] is False


def _release_notes(changelog: str, version: str) -> str:
    """The workflow's awk extraction of one version's section, run on *changelog*."""
    [step] = [s for s in _job()["steps"] if "awk" in s.get("run", "")]
    awk = next(line for line in step["run"].splitlines() if "awk" in line).strip().removesuffix("\\").strip()
    program = awk.split("'")[1]
    return subprocess.run(
        ["awk", "-v", f"head=## [{version}]", program], input=changelog, capture_output=True, text=True, check=True
    ).stdout


def test_release_notes_are_the_versions_changelog_section() -> None:
    changelog = "# Changelog\n\n## [Unreleased]\n\n## [1.2.0] - 2026-01-02\n\n- New thing\n\n## [1.1.0]\n\n- Old\n"
    assert _release_notes(changelog, "1.2.0").strip() == "- New thing"
    assert _release_notes(changelog, "9.9.9").strip() == ""  # no section: the job fails rather than publish nothing
    text = (ROOT / "CHANGELOG.md").read_text()
    assert "## [Unreleased]" in text
    for version in ("0.2.0", "0.3.0", "0.4.0", "0.4.1", "0.5.0"):
        notes = _release_notes(text, version)
        assert notes.strip()
        # A neighbouring version must not be swallowed: 0.4.0 is a prefix of neither 0.4.1 nor 0.5.0,
        # and the section ends at the next version's heading.
        assert "\n## [" not in "\n" + notes
