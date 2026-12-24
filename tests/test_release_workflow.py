"""Checks of the release workflow that protect clients which update themselves."""

import re
import tomllib
from pathlib import Path

import pytest

from scansort.cli import main_cli
from scansort.updater import parse_version

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")


def _step(name: str) -> str:
    """Return the text of one step of the release job."""
    steps = re.split(r"^      - name: ", WORKFLOW, flags=re.MULTILINE)[1:]
    (step,) = (step for step in steps if step.startswith(name))
    return step


@pytest.mark.parametrize(
    "tag",
    ["v2.2.0", "v10.0.12", "v2.3.0-rc1", "v2.3.0rc1", "v2.3.x", "v2.3.0.1", "2.3.0"],
)
def test_release_job_runs_only_for_tags_that_the_updater_accepts(tag: str):
    (tag_filter,) = re.findall(r"^ +- '(v.+)'$", WORKFLOW, flags=re.MULTILINE)
    # In a GitHub filter "." is literal, "*" stops at "/" and "+" repeats.
    pattern = tag_filter.replace(".", r"\.").replace("*", "[^/]*")
    published = re.fullmatch(pattern, tag) is not None
    offered = tag.startswith("v") and parse_version(tag) is not None
    assert published is offered


def test_release_job_compares_the_tag_with_the_version_before_the_build():
    check = _step("Check that the tag matches the version")
    assert "scansort.__version__" in check
    assert '-ne "v$ver") { throw' in check
    assert WORKFLOW.index(check) < WORKFLOW.index("pyinstaller scansort.spec")


def test_release_job_marks_only_the_newest_version_as_latest():
    comparison = _step("Compare with the latest release")
    step_id = re.search(r"id: (\w+)", comparison)[1]
    output = re.search(r'"(\w+)=\$', comparison)[1]
    assert "[version]" in comparison
    publish = _step("Publish GitHub Release")
    assert f"make_latest: ${{{{ steps.{step_id}.outputs.{output} }}}}" in publish


def test_release_job_fails_when_the_packaged_program_fails():
    lines = [line.strip() for line in _step("Test compiled binary").splitlines()]
    starts = [n for n, line in enumerate(lines) if line.startswith("dist\\ScanSort")]
    assert len(starts) >= 2
    for n in starts:
        # Without the pipe PowerShell neither waits nor sets $LASTEXITCODE.
        assert lines[n].endswith("| Out-Host")
        assert lines[n + 1].startswith("if ($LASTEXITCODE -ne 0) { throw")
    assert any(line.startswith("timeout-minutes:") for line in lines)


def test_release_job_starts_the_monitor_of_the_packaged_program(capsys, monkeypatch):
    """Only the normal start loads the watcher, the Gemini client and the windows."""
    lines = [line.strip() for line in _step("Test compiled binary").splitlines()]
    starts = [
        n for n, line in enumerate(lines) if "dist\\ScanSort\\ScanSort.exe " in line
    ]
    (watch,) = (n for n in starts if "ScanSort.exe watch " in lines[n])
    # GitHub ends the step with the exit code of the last start; this one ends with 1.
    assert watch != starts[-1]
    command = re.search(r"ScanSort\.exe (watch .+?) 2>&1", lines[watch])[1]
    expected = re.search(r'-notmatch "(.+?)"\) { throw', lines[watch + 1])[1]
    monkeypatch.chdir(ROOT)
    assert main_cli(command.split()) == 1
    assert expected in capsys.readouterr().err


def test_one_sync_command_installs_the_build_tools():
    """A second command in the step would hide a failure of the first."""
    assert "run: uv sync --all-extras\n" in _step("Install dependencies")
    assert "uv add" not in WORKFLOW
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert any(
        requirement.startswith("pyinstaller")
        for requirement in project["dependency-groups"]["dev"]
    )
