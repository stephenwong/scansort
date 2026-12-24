"""Audit logger maintaining dual JSONL and CSV execution logs for all processed scans."""

import contextlib
import csv
import errno
import io
import json
import logging
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from scansort.core.config import get_default_app_dir
from scansort.core.constants import HISTORY_CSV_NAME, HISTORY_JSONL_NAME
from scansort.core.fs import atomic_write, interprocess_file_lock
from scansort.core.timeutil import SYDNEY_TZ

logger = logging.getLogger(__name__)

CSV_FIELD_MAPPING: list[tuple[str, str]] = [
    ("Timestamp", "timestamp"),
    ("Local Time", "local_time"),
    ("Original File", "original_filename"),
    ("New Filename", "new_filename"),
    ("Folder", "destination_folder"),
    ("Destination Path", "destination_path"),
    ("SHA256", "sha256"),
    ("Summary", "summary"),
    ("Status", "status"),
    ("Ocr Engine", "ocr_engine"),
    ("Ocr Confidence", "ocr_confidence"),
]

CSV_HEADERS: list[str] = [header for header, _ in CSV_FIELD_MAPPING]

_FORMULA_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r", "\n")

# Encoded CSV lines that could not be appended, for example while Excel has the file
# open. They are kept per file, because undo and the windows use loggers of their own.
_PENDING_LINES: dict[Path, bytes] = {}
_PENDING_LINES_LOCK = threading.Lock()


# How long a history record is retried while another program holds history.jsonl.
JSONL_RETRY_S = 1.0
_JSONL_RETRY_STEP_S = 0.1


def _append_line(path: Path, line: bytes, *, is_csv: bool = False) -> None:
    """Append a complete line in one write, never onto the end of a cut-off line."""
    with open(path, "ab+", buffering=0) as f:
        size = f.seek(0, os.SEEK_END)
        if size:
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                f.seek(0)
                # A quoted cell that the cut has left open would swallow the line.
                open_cell = is_csv and f.read().count(b'"') % 2
                line = (b'"\n' if open_cell else b"\n") + line
        if f.write(line) < len(line):
            # The drive is full. Without the fragment the line can be repeated.
            f.truncate(size)
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        # The line is in the file: an error here must not make a caller repeat it.
        with contextlib.suppress(OSError):
            os.fsync(f.fileno())


def _csv_line(row: list[str]) -> bytes:
    """Return *row* as one encoded CSV line."""
    buffer = io.StringIO()
    csv.writer(buffer).writerow(row)
    return buffer.getvalue().encode("utf-8")


def _sanitize_csv_cell(value: object) -> str:
    """Neutralize spreadsheet formula prefixes and undecodable surrogates in CSV cells."""
    cell = str(value).encode("utf-8", "replace").decode("utf-8")
    if cell.startswith(_FORMULA_PREFIXES):
        cell = "'" + cell
    return cell


class AuditLogger:
    """Manages appending audit logs in JSONL and CSV formats."""

    def __init__(
        self,
        jsonl_path: Path | None = None,
        csv_path: Path | None = None,
        mirror_csv_path: Path | None = None,
    ) -> None:
        app_dir = get_default_app_dir()
        self.jsonl_path = jsonl_path or (app_dir / HISTORY_JSONL_NAME)
        self.csv_path = csv_path or (app_dir / HISTORY_CSV_NAME)
        self.mirror_csv_path = mirror_csv_path
        self._migration_attempted: set[Path] = set()
        self._bootstrapped_csvs: set[Path] = set()

    def _ensure_csv_headers_unlocked(self, path: Path) -> None:
        if path in self._bootstrapped_csvs:
            try:
                if os.stat(path).st_size > 0:
                    return
            except OSError:
                pass
            self._bootstrapped_csvs.discard(path)

        path.parent.mkdir(parents=True, exist_ok=True)
        if (
            path == self.mirror_csv_path
            and self.csv_path.exists()
            and (not path.exists() or path.stat().st_size == 0)
        ):
            # A new mirror also holds the filings from before it was switched on.
            atomic_write(path, self.csv_path.read_bytes())
            # The copy lacks exactly the rows that history.csv still lacks.
            _PENDING_LINES[path] = _PENDING_LINES.get(self.csv_path, b"")
        # Append-only open never truncates a file another process
        # populated; the added row is only written for an empty file. Excel needs
        # the byte order mark to recognise UTF-8.
        with open(path, "a", newline="", encoding="utf-8-sig") as f:
            if os.fstat(f.fileno()).st_size == 0:
                csv.writer(f).writerow(CSV_HEADERS)
                f.flush()
                self._bootstrapped_csvs.add(path)
                return
        self._migrate_csv_header(path)
        self._bootstrapped_csvs.add(path)

    def _ensure_csv_headers(self, path: Path) -> None:
        if path in self._bootstrapped_csvs:
            try:
                if os.stat(path).st_size > 0:
                    return
            except OSError:
                pass
            self._bootstrapped_csvs.discard(path)

        # Serialize header initialization across processes: without a lock two
        # writers can both observe a zero-byte file and emit duplicate headers.
        lock_path = path.parent / (path.name + ".lock")
        try:
            with interprocess_file_lock(lock_path):
                self._ensure_csv_headers_unlocked(path)
        except OSError as e:
            logger.error("Failed to initialize CSV header at %s: %s", path, e)

    def _migrate_csv_header(self, path: Path) -> None:
        """Pad a legacy short-header CSV up to the canonical column schema.

        Only a strict prefix of the canonical header (a trailing column append)
        is migrated; unrecognized shapes are left untouched.
        """
        if path in self._migration_attempted:
            return
        self._migration_attempted.add(path)
        try:
            with open(path, newline="", encoding="utf-8-sig") as f:
                first_line = f.readline()
            existing = next(csv.reader([first_line]), []) if first_line else []
        except (OSError, UnicodeError, csv.Error) as e:
            logger.error("Failed to inspect CSV header at %s: %s", path, e)
            return
        if not existing or existing == CSV_HEADERS:
            return
        if existing != CSV_HEADERS[: len(existing)]:
            return

        try:
            with open(path, newline="", encoding="utf-8-sig") as f:
                rows = list(csv.reader(f))
        except (OSError, UnicodeError, csv.Error) as e:
            logger.error("Failed to read legacy CSV at %s: %s", path, e)
            return

        width = len(CSV_HEADERS)
        migrated = [CSV_HEADERS]
        migrated.extend((row + [""] * width)[:width] for row in rows[1:])
        buffer = io.StringIO()
        csv.writer(buffer).writerows(migrated)
        try:
            atomic_write(path, buffer.getvalue().encode("utf-8-sig"))
        except OSError as e:
            logger.error("Failed to migrate CSV header at %s: %s", path, e)

    def _append_jsonl(self, line: bytes) -> None:
        """Append a history record, retrying while another program has the file."""
        deadline = time.monotonic() + JSONL_RETRY_S
        while True:
            try:
                self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
                _append_line(self.jsonl_path, line)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(_JSONL_RETRY_STEP_S)

    def _append_csv(self, path: Path, line: bytes) -> None:
        """Prepare the header and append the waiting rows and *line* under one lock.

        Without the lock they are still written. The caller holds
        ``_PENDING_LINES_LOCK``.
        """
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(
                    interprocess_file_lock(path.parent / (path.name + ".lock"))
                )
            except OSError as e:
                logger.error("Failed to lock %s: %s", path, e)
            self._ensure_csv_headers_unlocked(path)
            _append_line(path, _PENDING_LINES.get(path, b"") + line, is_csv=True)
            _PENDING_LINES.pop(path, None)

    def log_scan(self, entry: dict[str, Any]) -> bool:
        """Record a scan event to JSONL and CSV log files.

        The caller holds ``operations.lock``: on Windows two processes that append
        at the same moment can overwrite each other's record. A CSV row that cannot
        be written now is written before the next one.

        Args:
            entry: Log record dictionary.

        Returns:
            True if the record is in ``history.jsonl``. Errors are logged, never
            raised, because the document has already been moved.
        """
        record = dict(entry)
        now_utc = datetime.now(UTC)
        record.setdefault("timestamp", now_utc.isoformat())
        record.setdefault(
            "local_time", now_utc.astimezone(SYDNEY_TZ).strftime("%Y-%m-%d %H:%M:%S")
        )

        # Write to JSONL
        recorded = False
        try:
            self._append_jsonl((json.dumps(record, default=str) + "\n").encode("utf-8"))
            recorded = True
        except (OSError, UnicodeError, TypeError, ValueError) as e:
            logger.error("Failed to append to history.jsonl: %s", e)

        # Write to CSV
        csv_line = _csv_line(
            [
                _sanitize_csv_cell(record.get(field_key, ""))
                for _, field_key in CSV_FIELD_MAPPING
            ]
        )

        # The mirror comes first: a new one starts as a copy of history.csv, which
        # must not contain this record yet.
        for target_csv in [self.mirror_csv_path, self.csv_path]:
            if target_csv:
                with _PENDING_LINES_LOCK:
                    try:
                        self._append_csv(target_csv, csv_line)
                    except (OSError, UnicodeError) as e:
                        waiting = _PENDING_LINES.get(target_csv, b"")
                        _PENDING_LINES[target_csv] = waiting + csv_line
                        logger.error("Failed to append to %s: %s", target_csv, e)
        return recorded
