"""Log inspection, streaming, and maintenance CLI subcommand handler."""

import argparse
import contextlib
import errno
import itertools
import os
import sys
import time
from collections.abc import Iterable
from pathlib import Path

from scansort.cli.args import CliArgs
from scansort.core.config import get_default_app_dir
from scansort.core.constants import LOG_FILENAME
from scansort.core.fs import iter_lines_reversed
from scansort.logging import release_log_file

_LEVEL_SEVERITY = {
    "DEBUG": 10,
    "INFO": 20,
    "WARNING": 30,
    "WARN": 30,
    "ERROR": 40,
    "CRITICAL": 50,
}

_LEVEL_SUBSTRINGS: tuple[tuple[str, int], ...] = (
    ("CRITICAL", 50),
    ("ERROR", 40),
    ("WARNING", 30),
    ("WARN", 30),
    ("INFO", 20),
    ("DEBUG", 10),
)


def _extract_line_severity(line: str) -> int | None:
    """Attempt to extract standard logging level from a formatted log line."""
    # Only a line that starts with a date opens a record. All others (tracebacks,
    # wrapped messages) inherit the severity of the record they belong to.
    if not line[:4].isdigit():
        return None
    tokens = line.split(maxsplit=4)
    if len(tokens) >= 3:
        candidate = tokens[2].upper()
        if candidate in _LEVEL_SEVERITY:
            return _LEVEL_SEVERITY[candidate]
    # Fallback to token search in first 50 chars
    upper_head = line[:50].upper()
    for lvl, sev in _LEVEL_SUBSTRINGS:
        if lvl in upper_head:
            return sev
    return None


def _line_passes(
    line: str, min_severity: int | None, last_matched: bool
) -> tuple[bool, bool]:
    """Return ``(updated_last_matched, should_emit)`` for a log-level filter."""
    if min_severity is None:
        return last_matched, True
    severity = _extract_line_severity(line)
    if severity is not None:
        last_matched = severity >= min_severity
    return last_matched, last_matched


def _emit(lines: Iterable[str]) -> bool:
    """Print log lines; return False once the reader of our output has gone."""
    try:
        # Line by line: one the console cannot encode must not hide those before it.
        for line in lines:
            print(line, end="")
        sys.stdout.flush()
    except OSError as e:
        # A closed pipe is reported as EINVAL on Windows.
        if e.errno not in (errno.EPIPE, errno.EINVAL):
            raise
        # The interpreter flushes stdout again at exit, which must not fail.
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)
        return False
    return True


def _read_from(path: Path, position: int) -> tuple[list[str], int]:
    """Return the lines of *path* after *position* and the position reached."""
    with open(path, encoding="utf-8", errors="replace") as f:
        f.seek(position)
        return f.readlines(), f.tell()


def _follow_log(log_file: Path, min_severity: int | None, tail: int = 50) -> None:
    """Stream appended log lines, following across rotations/truncation.

    The output starts with the last ``tail`` matching lines already in the log.

    The file handle is opened only for the duration of each read and closed
    before the poll sleep: on Windows an open handle blocks the writer's
    ``RotatingFileHandler`` rename (WinError 32), which would defeat log
    rotation for as long as the follower runs (F24).
    """
    last_matched = False
    inode: int | None = None
    position = 0
    first_iteration = True
    while True:
        try:
            stat = os.stat(log_file)
        except OSError:
            if first_iteration:
                raise
            time.sleep(0.2)
            continue

        new_lines: list[str] = []
        if inode is not None and stat.st_ino != inode:
            # Lines written between the last poll and the rotation are in the backup.
            backup = log_file.with_name(f"{log_file.name}.1")
            with contextlib.suppress(OSError):
                if os.stat(backup).st_ino == inode:
                    new_lines, _ = _read_from(backup, position)

        if inode is None or stat.st_ino != inode or stat.st_size < position:
            # Fresh file, rotation, or truncation: read from the beginning.
            inode = stat.st_ino
            position = 0
        elif stat.st_size == position:
            first_iteration = False
            time.sleep(0.2)
            continue

        try:
            appended, position = _read_from(log_file, position)
            new_lines += appended
        except OSError:
            if first_iteration:
                raise

        matching: list[str] = []
        for line in new_lines:
            last_matched, emit = _line_passes(line, min_severity, last_matched)
            if emit:
                matching.append(line)
        if first_iteration:
            matching = matching[-tail:] if tail > 0 else []
            first_iteration = False
        if matching and not _emit(matching):
            return
        time.sleep(0.2)


def handle_logs(parsed: argparse.Namespace) -> int:
    """Handle 'logs' command to view, filter, tail, or clear scansort.log."""
    args = CliArgs.from_namespace(parsed)
    app_dir = get_default_app_dir()
    log_file = app_dir / LOG_FILENAME

    if args.clear:
        if not log_file.exists():
            print(f"Log file does not exist: {log_file}")
            return 0
        try:
            with open(log_file, "w", encoding="utf-8"):
                pass
            print(f"Log file cleared: {log_file}")
            return 0
        except OSError as e:
            print(f"Error clearing log file: {e}", file=sys.stderr)
            return 1

    if sys.stdout is None:
        # Windowed build started without a console: nobody can read the log here.
        return 0

    if not log_file.exists():
        print(f"No log file found at: {log_file}")
        return 0

    target_level_str = args.level
    min_severity = (
        _LEVEL_SEVERITY.get(target_level_str.upper()) if target_level_str else None
    )

    if args.follow:
        release_log_file(app_dir)
        try:
            _follow_log(log_file, min_severity, args.lines)
        except KeyboardInterrupt:
            return 0
        except OSError as e:
            print(f"Error reading log file: {e}", file=sys.stderr)
            return 1
        return 0

    count = args.lines
    if min_severity is None:
        if count <= 0:
            if not log_file.exists():
                print(f"Error reading log file: {log_file}", file=sys.stderr)
                return 1
            return 0
        try:
            tail_lines = list(itertools.islice(iter_lines_reversed(log_file), count))
        except OSError as e:
            print(f"Error reading log file: {e}", file=sys.stderr)
            return 1
        if not tail_lines:
            print(f"Log file is empty: {log_file}")
            return 0
        _emit(f"{line}\n" for line in reversed(tail_lines))
        return 0

    try:
        with open(log_file, encoding="utf-8", errors="replace") as f:
            filtered = []
            last_matched = False
            line = ""
            for line in f:
                last_matched, emit = _line_passes(line, min_severity, last_matched)
                if emit:
                    filtered.append(line)
    except OSError as e:
        print(f"Error reading log file: {e}", file=sys.stderr)
        return 1

    if not line:
        print(f"Log file is empty: {log_file}")
        return 0

    _emit(filtered[-count:] if count > 0 else [])
    return 0
