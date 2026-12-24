"""Unit tests for scansort.cli.logs module."""

import contextlib
import errno
import io
import logging
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from scansort.cli.root import main_cli
from scansort.core.config import get_default_app_dir
from scansort.core.constants import LOG_FILENAME
from scansort.logging import configure_file_logging


def _make_follow_breaker(append_lines: list[str], target_file: Path):
    def _generator():
        for line in append_lines:
            with open(target_file, "a", encoding="utf-8") as f:
                f.write(line)
            yield None
        raise KeyboardInterrupt

    gen = _generator()
    return lambda _: next(gen)


def test_logs_no_file_found(mock_app_dir: Path, capsys):
    exit_code = main_cli(["logs"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "No log file found" in captured.out


def test_logs_default_tail(mock_app_dir: Path, capsys):
    log_file = mock_app_dir / LOG_FILENAME
    lines = [f"2026-09-07 10:00:{i:02d} INFO test: Log line {i}\n" for i in range(70)]
    log_file.write_text("".join(lines), encoding="utf-8")

    exit_code = main_cli(["logs"])
    assert exit_code == 0
    captured = capsys.readouterr()
    # Should display last 50 lines (line 20 to 69)
    assert "Log line 69" in captured.out
    assert "Log line 20" in captured.out
    assert "Log line 19" not in captured.out


def test_logs_custom_lines(mock_app_dir: Path, capsys):
    log_file = mock_app_dir / LOG_FILENAME
    lines = [f"2026-09-07 10:00:{i:02d} INFO test: Log line {i}\n" for i in range(20)]
    log_file.write_text("".join(lines), encoding="utf-8")

    exit_code = main_cli(["logs", "-n", "5"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "Log line 19" in captured.out
    assert "Log line 15" in captured.out
    assert "Log line 14" not in captured.out


def test_logs_level_filter(mock_app_dir: Path, capsys):
    log_file = mock_app_dir / LOG_FILENAME
    log_file.write_text(
        "2026-09-07 10:00:01 DEBUG test: Debug detail\n"
        "2026-09-07 10:00:02 INFO test: Routine notice\n"
        "2026-09-07 10:00:03 WARNING test: Caution warning\n"
        "2026-09-07 10:00:04 ERROR test: Critical error\n",
        encoding="utf-8",
    )

    # Filter for ERROR
    exit_code = main_cli(["logs", "--level", "ERROR"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "Critical error" in captured.out
    assert "Caution warning" not in captured.out
    assert "Routine notice" not in captured.out

    # Filter for WARNING (includes WARNING and ERROR)
    exit_code = main_cli(["logs", "--level", "WARNING"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "Critical error" in captured.out
    assert "Caution warning" in captured.out
    assert "Routine notice" not in captured.out


def test_logs_clear(mock_app_dir: Path, capsys):
    log_file = mock_app_dir / LOG_FILENAME
    log_file.write_text("Old log content\n", encoding="utf-8")

    exit_code = main_cli(["logs", "--clear"])
    assert exit_code == 0
    assert log_file.stat().st_size == 0
    captured = capsys.readouterr()
    assert "Log file cleared" in captured.out


def test_logs_clear_os_error(mock_app_dir: Path, capsys):
    log_file = mock_app_dir / LOG_FILENAME
    log_file.touch()

    orig_open = open

    def guarded_open(file, *args, **kwargs):
        if str(file) == str(log_file):
            raise PermissionError("Permission denied")
        return orig_open(file, *args, **kwargs)

    with patch("builtins.open", guarded_open):
        exit_code = main_cli(["logs", "--clear"])
        assert exit_code == 1
        assert "Error clearing log file" in capsys.readouterr().err


def test_logs_follow(mock_app_dir: Path, capsys):
    log_file = mock_app_dir / LOG_FILENAME
    log_file.write_text("Initial line\n", encoding="utf-8")

    breaker = _make_follow_breaker(["Appended line\n"], log_file)

    with patch("time.sleep", side_effect=breaker):
        exit_code = main_cli(["logs", "-f"])
        assert exit_code == 0
        captured = capsys.readouterr()
        assert "Initial line" in captured.out
        assert "Appended line" in captured.out


def test_logs_clear_nonexistent(mock_app_dir: Path, capsys):
    exit_code = main_cli(["logs", "--clear"])
    assert exit_code == 0
    assert "Log file does not exist" in capsys.readouterr().out


def test_logs_read_os_error(mock_app_dir: Path, capsys):
    log_file = mock_app_dir / LOG_FILENAME
    log_file.touch()

    orig_open = open

    def guarded_open(file, *args, **kwargs):
        if str(file) == str(log_file):
            raise PermissionError("Locked")
        return orig_open(file, *args, **kwargs)

    with patch("builtins.open", guarded_open):
        exit_code = main_cli(["logs"])
        assert exit_code == 1
        assert "Error reading log file" in capsys.readouterr().err


def test_logs_level_filter_reports_a_log_that_cannot_be_read(
    mock_app_dir: Path, capsys
):
    log_file = mock_app_dir / LOG_FILENAME
    log_file.touch()

    orig_open = open

    def guarded_open(file, *args, **kwargs):
        if str(file) == str(log_file):
            raise PermissionError("Locked")
        return orig_open(file, *args, **kwargs)

    with patch("builtins.open", guarded_open):
        assert main_cli(["logs", "--level", "ERROR"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "Error reading log file: Locked\n"


def test_logs_with_zero_lines_prints_nothing(mock_app_dir: Path, capsys):
    (mock_app_dir / LOG_FILENAME).write_text("Old line\n", encoding="utf-8")
    assert main_cli(["logs", "-n", "0"]) == 0
    assert capsys.readouterr() == ("", "")


def test_logs_follow_os_error(mock_app_dir: Path, capsys):
    log_file = mock_app_dir / LOG_FILENAME
    log_file.touch()

    orig_open = open

    def guarded_open(file, *args, **kwargs):
        if str(file) == str(log_file):
            raise PermissionError("Locked")
        return orig_open(file, *args, **kwargs)

    with patch("builtins.open", guarded_open):
        exit_code = main_cli(["logs", "-f"])
        assert exit_code == 1
        assert "Error reading log file" in capsys.readouterr().err


def test_logs_follow_level_filter(mock_app_dir: Path, capsys):
    log_file = mock_app_dir / LOG_FILENAME
    log_file.write_text(
        "2026-09-07 INFO test: initial info\n2026-09-07 ERROR test: initial error\n",
        encoding="utf-8",
    )

    appends = ["2026-09-07 DEBUG test: app debug\n2026-09-07 ERROR test: app error\n"]
    breaker = _make_follow_breaker(appends, log_file)

    with patch("time.sleep", side_effect=breaker):
        exit_code = main_cli(["logs", "-f", "--level", "ERROR"])
        assert exit_code == 0
        captured = capsys.readouterr()
        assert "initial info" not in captured.out
        assert "initial error" in captured.out
        assert "app debug" not in captured.out
        assert "app error" in captured.out


def test_logs_handles_undecodable_utf8(mock_app_dir: Path, capsys):
    log_file = mock_app_dir / LOG_FILENAME
    log_file.write_bytes(b"2026-09-07 INFO test: valid\n\xff\xfe\xfa\n")

    exit_code = main_cli(["logs"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "valid" in captured.out


def test_extract_line_severity_ignores_indented_continuation():
    from scansort.cli.logs import _extract_line_severity

    assert _extract_line_severity("  error count is zero\n") is None


def test_follow_log_releases_handle_during_poll(tmp_path, capsys):
    """F24: the follower must not hold the log open across the poll sleep."""
    import scansort.cli.logs as logs

    log = tmp_path / "scansort.log"
    log.write_text("first line\n", encoding="utf-8")

    real_open = open
    open_handles: list = []

    class _Tracked:
        def __init__(self, fh):
            self._fh = fh

        def __enter__(self):
            open_handles.append(self)
            return self._fh

        def __exit__(self, *exc):
            if self in open_handles:
                open_handles.remove(self)
            return self._fh.__exit__(*exc)

    def tracking_open(file, *args, **kwargs):
        if str(file) == str(log):
            return _Tracked(real_open(file, *args, **kwargs))
        return real_open(file, *args, **kwargs)

    calls = {"n": 0}

    def sleep_spy(_seconds):
        calls["n"] += 1
        assert open_handles == [], "log handle held open during poll sleep"
        if calls["n"] == 1:
            with real_open(log, "a", encoding="utf-8") as f:
                f.write("second line\n")
            return
        raise KeyboardInterrupt

    with (
        patch("builtins.open", tracking_open),
        patch("time.sleep", side_effect=sleep_spy),
        contextlib.suppress(KeyboardInterrupt),
    ):
        logs._follow_log(log, None)

    assert calls["n"] == 2
    out = capsys.readouterr().out
    assert "first line" in out
    assert "second line" in out


def _log_lines(count: int) -> list[str]:
    return [f"2026-09-07 10:00:00,000 INFO test: line {i}\n" for i in range(count)]


@pytest.mark.parametrize(("args", "expected"), [(["-n", "5"], 5), ([], 50)])
def test_logs_follow_starts_with_the_last_lines(
    mock_app_dir: Path, capsys, args, expected
):
    log_file = mock_app_dir / LOG_FILENAME
    lines = _log_lines(100)
    log_file.write_text("".join(lines), encoding="utf-8")
    breaker = _make_follow_breaker(["Appended line\n"], log_file)
    with patch("time.sleep", side_effect=breaker):
        assert main_cli(["logs", "-f", *args]) == 0
    printed = capsys.readouterr().out.splitlines(keepends=True)
    assert printed == [*lines[-expected:], "Appended line\n"]


def test_logs_follow_shows_the_lines_written_before_a_rotation(
    mock_app_dir: Path, capsys
):
    log_file = mock_app_dir / LOG_FILENAME
    lines = _log_lines(4)
    log_file.write_text(lines[0], encoding="utf-8")
    polls = iter(["rename", "create", "stop"])

    def rotate_then_stop(_seconds):
        match next(polls):
            case "rename":
                with open(log_file, "a", encoding="utf-8") as f:
                    f.writelines(lines[1:3])
                log_file.rename(log_file.with_name(f"{LOG_FILENAME}.1"))
            case "create":
                log_file.write_text(lines[3], encoding="utf-8")
            case "stop":
                raise KeyboardInterrupt

    with patch("time.sleep", side_effect=rotate_then_stop):
        assert main_cli(["logs", "-f"]) == 0
    assert capsys.readouterr().out == "".join(lines)


def test_logs_follow_goes_on_after_the_log_was_removed_and_created_again(
    mock_app_dir: Path, capsys
):
    log_file = mock_app_dir / LOG_FILENAME
    lines = _log_lines(6)
    log_file.write_text("".join(lines[:4]), encoding="utf-8")
    polls = iter(["remove", "still gone", "create", "append", "stop"])

    def recreate_then_stop(_seconds):
        match next(polls):
            case "remove":
                log_file.unlink()
            case "create":
                log_file.write_text(lines[4], encoding="utf-8")
            case "append":
                with open(log_file, "a", encoding="utf-8") as f:
                    f.write(lines[5])
            case "stop":
                raise KeyboardInterrupt

    with patch("time.sleep", side_effect=recreate_then_stop):
        assert main_cli(["logs", "-f"]) == 0
    assert capsys.readouterr().out == "".join(lines)


def test_logs_follow_repeats_nothing_while_the_log_is_quiet(mock_app_dir: Path, capsys):
    log_file = mock_app_dir / LOG_FILENAME
    lines = _log_lines(3)
    log_file.write_text("".join(lines[:2]), encoding="utf-8")
    # The first two polls find nothing new.
    breaker = _make_follow_breaker(["", "", lines[2]], log_file)
    with patch("time.sleep", side_effect=breaker):
        assert main_cli(["logs", "-f"]) == 0
    assert capsys.readouterr().out == "".join(lines)


@pytest.mark.parametrize("args", [[], ["-f"], ["--level", "ERROR"]])
def test_logs_ends_quietly_without_output_streams(
    mock_app_dir: Path, monkeypatch, args
):
    """The windowed app started from Explorer has neither stdout nor stderr."""
    (mock_app_dir / LOG_FILENAME).write_text(_log_lines(1)[0], encoding="utf-8")
    monkeypatch.setattr("sys.stdout", None)
    monkeypatch.setattr("sys.stderr", None)
    with patch("time.sleep", side_effect=AssertionError("follows without a reader")):
        assert main_cli(["logs", *args]) == 0


def test_logs_level_filter_keeps_a_traceback_with_its_record(
    mock_app_dir: Path, capsys
):
    record = (
        "2026-09-07 10:00:03,000 WARNING test: could not read the scan\n"
        "Traceback (most recent call last):\n"
        '  File "error.py", line 1, in <module>\n'
        "OSError: x\n"
        "  an unexpected error occurred\n"
    )
    (mock_app_dir / LOG_FILENAME).write_text(record, encoding="utf-8")
    assert main_cli(["logs", "--level", "ERROR"]) == 0
    assert capsys.readouterr().out == ""
    assert main_cli(["logs", "--level", "WARNING"]) == 0
    assert capsys.readouterr().out == record


@pytest.mark.parametrize(("level", "shown"), [("WARNING", True), ("ERROR", False)])
def test_logs_level_filter_keeps_a_line_that_only_starts_with_a_date(
    mock_app_dir: Path, capsys, level: str, shown: bool
):
    """Text of a document in a message can look like the start of a record."""
    record = (
        "2026-09-07 10:00:03,000 WARNING test: text of the scan:\n"
        "2026-08-31 is the due date of this invoice from the electricity company\n"
    )
    (mock_app_dir / LOG_FILENAME).write_text(record, encoding="utf-8")
    assert main_cli(["logs", "--level", level]) == 0
    assert capsys.readouterr().out == (record if shown else "")


@pytest.mark.parametrize("args", [[], ["-f"], ["--level", "INFO"]])
def test_logs_shows_the_lines_before_one_that_cannot_be_encoded(
    mock_app_dir: Path, monkeypatch, args
):
    """A console code page such as 850 has no arrow; the start must still appear."""
    lines = _log_lines(3)
    lines[2] = lines[2].replace("line", "Bills \u2192 line")
    (mock_app_dir / LOG_FILENAME).write_text("".join(lines), encoding="utf-8")
    console = io.BytesIO()
    stdout = io.TextIOWrapper(console, encoding="cp850", newline="\n")
    monkeypatch.setattr("sys.stdout", stdout)
    with (
        patch("time.sleep", side_effect=KeyboardInterrupt),
        pytest.raises(UnicodeEncodeError),
    ):
        main_cli(["logs", *args])
    stdout.flush()
    assert console.getvalue().decode("cp850") == "".join(lines[:2])


@pytest.mark.parametrize("args", [[], ["--level", "INFO"]])
def test_logs_says_that_the_log_is_empty(mock_app_dir: Path, monkeypatch, capsys, args):
    """The command itself creates the file, so an empty log is the usual case."""
    monkeypatch.setattr(
        "scansort.logging.setup.get_default_app_dir", lambda: mock_app_dir
    )
    monkeypatch.setattr(
        "scansort.cli.root.configure_file_logging", configure_file_logging
    )
    assert main_cli(["logs", *args]) == 0
    assert str(mock_app_dir / LOG_FILENAME) in capsys.readouterr().out


def test_logs_follow_releases_the_log_file_of_its_own_process(
    mock_app_dir: Path, capsys
):
    """On Windows an open handle would stop the running app from rotating the log."""
    handler = configure_file_logging(mock_app_dir)
    with patch("time.sleep", side_effect=KeyboardInterrupt):
        assert main_cli(["logs", "-f"]) == 0
    assert handler not in logging.getLogger().handlers
    assert handler.stream is None


@pytest.mark.parametrize("args", [[], ["-f"], ["--level", "INFO"]])
def test_logs_accepts_a_closed_pipe(mock_app_dir: Path, monkeypatch, args):
    (mock_app_dir / LOG_FILENAME).write_text(_log_lines(1)[0], encoding="utf-8")
    read_end, write_end = os.pipe()
    os.close(read_end)
    with open(write_end, "w", encoding="utf-8") as output:
        monkeypatch.setattr("sys.stdout", output)
        with patch("time.sleep", side_effect=AssertionError("keeps following")):
            assert main_cli(["logs", *args]) == 0


@pytest.mark.parametrize("args", [[], ["--level", "INFO"]])
def test_logs_does_not_take_a_full_disk_for_a_closed_pipe(
    mock_app_dir: Path, monkeypatch, args
):
    """``scansort logs > file`` must not report success for a cut-off file."""

    class _FullDisk(io.StringIO):
        def flush(self) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

    (mock_app_dir / LOG_FILENAME).write_text(_log_lines(1)[0], encoding="utf-8")
    monkeypatch.setattr("sys.stdout", _FullDisk())
    with pytest.raises(OSError, match="No space left on device"):
        main_cli(["logs", *args])


@pytest.mark.parametrize("args", [["-f"], ["-n", "9000"], ["-f", "-n", "9000"]])
def test_logs_ends_when_its_reader_has_gone(args):
    log_file = get_default_app_dir() / LOG_FILENAME
    log_file.parent.mkdir(parents=True)
    log_file.write_text("".join(_log_lines(9000)), encoding="utf-8")
    with subprocess.Popen(
        [sys.executable, "-W", "ignore", "-m", "scansort", "logs", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            assert "INFO test: line" in process.stdout.readline()
            process.stdout.close()
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("one more line\n")
            exit_code = process.wait(timeout=10)
            assert (exit_code, process.stderr.read()) == (0, "")
        finally:
            process.kill()
