"""Unit tests for scansort.cli.root module (main_cli, version flags, logging level)."""

import argparse
import logging
import os
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scansort.cli.parser import build_parser
from scansort.cli.root import _COMMAND_TO_HANDLER, _resolve_handler, main_cli
from scansort.core.config import AppConfig


@contextmanager
def _granted_guard(*args, **kwargs):
    yield True


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_cli_version_flags(capsys, flag):
    from scansort import __version__

    with pytest.raises(SystemExit) as exc_info:
        main_cli([flag])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert f"scansort {__version__}" in captured.out


def test_spec_version_resource_synchronization(tmp_path: Path):
    """Verify scansort.spec generates version metadata dynamically from scansort.__version__."""
    import re

    from scansort import __version__

    spec_path = Path(__file__).resolve().parent.parent.parent / "scansort.spec"
    assert spec_path.is_file()
    spec_content = spec_path.read_text(encoding="utf-8")

    assert "scansort" in spec_content
    assert "__version__" in spec_content
    assert "ProductVersion" in spec_content
    assert "FileVersion" in spec_content
    assert "version=" in spec_content

    spec_globals = {
        "SPECPATH": str(tmp_path),
        "workpath": str(tmp_path / "build"),
        "Path": Path,
        "re": re,
    }
    (tmp_path / "scansort").mkdir()
    (tmp_path / "scansort" / "__init__.py").write_text(
        f'__version__ = "{__version__}"\n', encoding="utf-8"
    )

    start_marker = "# Synchronize version_info.txt"
    end_marker = "datas = []"
    block = spec_content[
        spec_content.index(start_marker) : spec_content.index(end_marker)
    ]
    exec(compile(block, "scansort.spec", "exec"), spec_globals)

    generated_file = tmp_path / "build" / "version_info.txt"
    assert generated_file.is_file()
    text = generated_file.read_text(encoding="utf-8")
    assert f"StringStruct('ProductVersion', '{__version__}')" in text
    assert f"StringStruct('FileVersion', '{__version__}.0')" in text
    assert "StringStruct('ProductName', 'ScanSort')" in text


def test_spec_packs_every_module_and_keeps_tesseract_apart(tmp_path: Path, monkeypatch):
    """Run scansort.spec with stand-ins for the build classes of PyInstaller."""
    import sys
    import types

    spec_path = Path(__file__).resolve().parents[2] / "scansort.spec"
    package = spec_path.parent / "scansort"
    modules = {
        ".".join(path.relative_to(spec_path.parent).with_suffix("").parts)
        for path in package.rglob("*.py")
        if path.name not in ("__init__.py", "__main__.py")
    }

    hooks = types.ModuleType("PyInstaller.utils.hooks")
    hooks.collect_data_files = lambda name: []
    hooks.collect_submodules = lambda name: (
        sorted(modules) if name == "scansort" else []
    )
    for name in ("PyInstaller", "PyInstaller.utils", "PyInstaller.utils.hooks"):
        monkeypatch.setitem(sys.modules, name, hooks)

    tesseract_dir = tmp_path / "Tesseract-OCR"
    (tesseract_dir / "tessdata").mkdir(parents=True)
    programs = ("tesseract.exe", "libffi-8.dll", "libtesseract-5.dll")
    for name in (*programs, "unins000.dat", "tessdata/eng.traineddata"):
        (tesseract_dir / name).write_bytes(b"x")
    monkeypatch.setenv("TESSERACT_DIR", str(tesseract_dir))

    built: dict[str, dict] = {}

    def stand_in(name: str):
        def build(*args, **kwargs):
            built[name] = {"args": args, **kwargs}
            parts = ("pure", "zipped_data", "scripts", "binaries", "zipfiles", "datas")
            return types.SimpleNamespace(**dict.fromkeys(parts, ()))

        return build

    spec_globals = {"SPECPATH": str(spec_path.parent), "workpath": str(tmp_path / "w")}
    for name in ("Analysis", "PYZ", "EXE", "COLLECT"):
        spec_globals[name] = stand_in(name)
    exec(
        compile(spec_path.read_text(encoding="utf-8"), str(spec_path), "exec"),
        spec_globals,
    )

    # PyInstaller cannot see modules that are imported by name at run time.
    assert modules <= set(built["Analysis"]["hiddenimports"])
    # As binaries, the DLLs would be analysed, doubled and compressed.
    assert built["Analysis"]["binaries"] == []
    assert built["Analysis"]["datas"] == [
        (str(tesseract_dir / "tessdata" / "eng.traineddata"), "tesseract/tessdata")
    ]
    collected = [
        entry
        for part in built["COLLECT"]["args"]
        if isinstance(part, list)
        for entry in part
    ]
    assert sorted(collected) == sorted(
        (f"tesseract/{name}", str(tesseract_dir / name), "DATA") for name in programs
    )


@pytest.mark.skipif(
    os.environ.get("GITHUB_REF_TYPE") != "tag", reason="Only a release has a tag"
)
def test_release_tag_matches_the_version():
    from scansort import __version__

    assert os.environ["GITHUB_REF_NAME"] == f"v{__version__}"


def test_cli_root_flags_inherited_by_watch(capsys):
    with (
        patch("scansort.cli.watch.DropFolderWatcher"),
        patch("scansort.cli.watch.ScanSortPipeline"),
        patch("scansort.cli.watch.instance_guard", _granted_guard),
        patch("scansort.cli.watch.SystemTrayApp"),
    ):
        # Root --minimized before watch
        exit_code = main_cli(["--minimized", "watch"])
        assert exit_code == 0
        captured = capsys.readouterr()
        assert "Starting ScanSort monitor" not in captured.out

        # Root --dry-run before watch
        exit_code = main_cli(["--dry-run", "watch"])
        assert exit_code == 0
        captured = capsys.readouterr()
        assert "DRY-RUN MODE ACTIVE" in captured.out

        # Root --dry-run without subcommand defaults to watch
        exit_code = main_cli(["--dry-run"])
        assert exit_code == 0
        captured = capsys.readouterr()
        assert "DRY-RUN MODE ACTIVE" in captured.out


def test_main_cli_attaches_console_on_entry():
    with (
        patch("scansort.cli.root.attach_parent_console") as mock_attach,
        patch("scansort.cli.config.get_api_key", return_value="AIzaSyTestKey123456"),
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
        patch("scansort.cli.config.is_autorun_enabled", return_value=False),
    ):
        exit_code = main_cli(["config", "--show"])
    assert exit_code == 0
    mock_attach.assert_called_once()


def test_main_cli_verbose_sets_debug_logging(monkeypatch):
    captured_level = []

    def fake_configure(log_dir=None, level=None):
        captured_level.append(level)

    monkeypatch.setattr("scansort.cli.root.configure_file_logging", fake_configure)
    undo = MagicMock(return_value=0)
    check_update = MagicMock(return_value=0)
    monkeypatch.setattr("scansort.cli.root.handle_undo", undo)
    monkeypatch.setattr("scansort.cli.root.handle_check_update", check_update)

    # Prefix flag
    main_cli(["-v", "undo"])
    assert captured_level[-1] == logging.DEBUG

    # Trailing flag on subcommands
    main_cli(["undo", "-v"])
    assert captured_level[-1] == logging.DEBUG

    main_cli(["check-update", "--verbose"])
    assert captured_level[-1] == logging.DEBUG

    # Default without verbose flag is INFO
    main_cli(["undo"])
    assert captured_level[-1] == logging.INFO

    assert undo.call_count == 3
    assert check_update.call_count == 1


def test_main_cli_routes_all_subcommands():
    subcommand_handlers = [
        ("file", "scansort.cli.root.handle_file"),
        ("logs", "scansort.cli.root.handle_logs"),
        ("history", "scansort.cli.root.handle_history"),
        ("stats", "scansort.cli.root.handle_stats"),
        ("help", "scansort.cli.root.handle_help"),
        ("completion", "scansort.cli.root.handle_completion"),
    ]
    for subcmd, handler_path in subcommand_handlers:
        with patch(handler_path, return_value=0) as mock_handler:
            extra_args = (
                ["test.pdf"]
                if subcmd == "file"
                else (["bash"] if subcmd == "completion" else [])
            )
            assert main_cli([subcmd, *extra_args]) == 0
            assert mock_handler.called


def test_every_subcommand_has_a_handler():
    """A command without one would silently start the monitor."""
    (subcommands,) = [
        action.choices
        for action in build_parser()._actions
        if isinstance(action, argparse._SubParsersAction)
    ]
    assert {*_COMMAND_TO_HANDLER, "help"} == set(subcommands)
    for name in _COMMAND_TO_HANDLER.values():
        assert callable(_resolve_handler(name))


def test_cli_help_does_not_import_heavy_dependencies():
    import subprocess
    import sys

    code = """
import sys
from scansort.cli.root import main_cli
rc = main_cli(["help"])
assert rc == 0
loaded = [
    m for m in ("google.genai", "pypdf", "pikepdf", "img2pdf", "keyring", "pystray", "tkinter")
    if m in sys.modules
]
assert not loaded, f"Unexpected eager heavy imports: {loaded}"
"""
    res = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert res.returncode == 0, res.stderr + res.stdout


def test_commands_work_without_a_display(tmp_path: Path):
    """On Linux pystray opens the X display as soon as it is imported."""
    import os
    import subprocess
    import sys

    (tmp_path / "pystray.py").write_text("raise RuntimeError('no display')")
    code = """
import scansort.core.config
# The stub in conftest.py does not reach this process.
scansort.core.config._windows_documents_folder = lambda: None

import scansort.ui.review
from scansort.cli import watch
from scansort.cli.root import main_cli

assert main_cli(["undo"]) == 0
watch.DropFolderWatcher.start = lambda self: print("monitoring")
assert main_cli(["watch", "--minimized"]) == 0
"""
    path = os.pathsep.join([str(tmp_path), os.environ.get("PYTHONPATH", "")])
    res = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONPATH": path},
        timeout=120,
    )
    assert res.returncode == 0, res.stderr
    assert "monitoring" in res.stdout
    assert "Could not initialize system tray" in res.stderr
    # The child must use the temporary home, not the real Documents folder.
    assert (Path.home() / "Documents" / "_Review_Needed").is_dir()


def test_main_cli_logs_an_unexpected_error_with_its_traceback(monkeypatch, caplog):
    secret = "AIzaSySuperSecretKey1234567890abcdef"
    error = RuntimeError(f"request with {secret} failed")
    monkeypatch.setattr("scansort.cli.root.handle_undo", MagicMock(side_effect=error))
    with pytest.raises(RuntimeError):
        main_cli(["undo"])
    (record,) = caplog.records
    assert record.levelno == logging.ERROR
    assert "'undo'" in record.getMessage()
    assert "Traceback (most recent call last)" in record.getMessage()
    assert "RuntimeError: request with" in record.getMessage()
    assert secret not in caplog.text


def test_reader_that_closes_the_pipe_is_not_logged_as_an_error(monkeypatch, caplog):
    """``scansort history | head`` ends the output early on purpose."""
    monkeypatch.setattr(
        "scansort.cli.root.handle_history", MagicMock(side_effect=BrokenPipeError)
    )
    with pytest.raises(BrokenPipeError):
        main_cli(["history"])
    assert not caplog.records


def test_main_cli_ends_quietly_on_ctrl_c(monkeypatch, caplog):
    monkeypatch.setattr(
        "scansort.cli.root.handle_undo", MagicMock(side_effect=KeyboardInterrupt)
    )
    try:
        exit_code = main_cli(["undo"])
    except KeyboardInterrupt:
        pytest.fail("Ctrl+C ends with a traceback")
    assert exit_code == 130
    assert not caplog.records
