"""Persistent rotating file and console logging configuration for ScanSort."""

import contextlib
import logging
import logging.handlers
import os
import shutil
from pathlib import Path

from scansort.core.config import get_default_app_dir
from scansort.core.constants import LOG_FILENAME

_LOG_MAX_BYTES = 1_048_576
_LOG_BACKUP_COUNT = 3
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_CONSOLE_MARKER = "_scansort_console_handler"


class _LogFileHandler(logging.handlers.RotatingFileHandler):
    """Rotating handler that keeps appending while the log cannot be renamed.

    Windows refuses to rename a file that another process has open. The live log
    is therefore renamed first, to ``.0``, and nothing else changes when that
    fails: the record is appended past ``maxBytes`` and the backups stay. When a
    backup cannot be moved, the live log is put back.
    """

    def doRollover(self) -> None:
        """Rotate the log, or reopen it unchanged when it cannot be renamed."""
        if self.stream:
            self.stream.close()
            self.stream = None
        aside = f"{self.baseFilename}.0"
        try:
            os.replace(self.baseFilename, aside)
        except OSError:
            self.stream = self._open()
            return
        try:
            super().doRollover()
        except OSError:
            self._put_back(aside)

    def _put_back(self, aside: str) -> None:
        """Make the log set aside the live log again, because a backup is in use."""
        try:
            os.rename(aside, self.baseFilename)
        except OSError:
            # Another process has already opened a new log: add the records to it.
            self.stream = self._open()
            with open(aside, encoding=self.encoding, errors=self.errors) as old_log:
                shutil.copyfileobj(old_log, self.stream)
            with contextlib.suppress(OSError):
                os.remove(aside)
        else:
            self.stream = self._open()

    def rotate(self, source: str, dest: str) -> None:
        """Move the log that ``doRollover`` has set aside to the first backup."""
        super().rotate(f"{source}.0", dest)


def _root_file_handlers(log_dir: Path) -> list[logging.Handler]:
    """Return root-logger file handlers already bound to ``log_dir``'s file."""
    target = (log_dir / LOG_FILENAME).resolve()
    return [
        handler
        for handler in logging.getLogger().handlers
        if isinstance(handler, logging.handlers.RotatingFileHandler)
        and Path(handler.baseFilename).resolve() == target
    ]


def release_log_file(log_dir: Path | None = None) -> None:
    """Detach and close this process's own handle on the log file.

    Windows cannot rotate the log while a long-running reader has it open.
    """
    for handler in _root_file_handlers(log_dir or get_default_app_dir()):
        logging.getLogger().removeHandler(handler)
        handler.close()


def _root_console_handlers() -> list[logging.Handler]:
    """Return the stderr console handlers previously attached by this module."""
    return [
        handler
        for handler in logging.getLogger().handlers
        if isinstance(handler, logging.StreamHandler)
        and getattr(handler, _CONSOLE_MARKER, False)
    ]


def configure_file_logging(
    log_dir: Path | None = None,
    level: int = logging.INFO,
) -> logging.Handler | None:
    """Attach persistent rotating file and stderr console handlers to the root logger.

    Messages matching ``level`` (default INFO) from every ``scansort.*`` logger
    are written to ``scansort.log`` in ``log_dir`` (rotating at 1 MB, 3 backups);
    WARNING-and-above (or DEBUG if verbose) messages flow to stderr. Calling
    again for the same directory updates or reuses the existing handlers.
    Best-effort: returns None if the log file cannot be opened; the console
    handler is attached all the same.

    Args:
        log_dir: Target directory for the log file (defaults to app data dir).
        level: Minimum logging level for root logger and file handler (e.g. logging.INFO or logging.DEBUG).

    Returns:
        The active RotatingFileHandler, or None on I/O failure.
    """
    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    if level > logging.DEBUG:
        logging.getLogger("watchfiles").setLevel(logging.WARNING)

    console_handlers = _root_console_handlers()
    console_level = logging.DEBUG if level == logging.DEBUG else logging.WARNING
    if not console_handlers:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(console_level)
        console_handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        setattr(console_handler, _CONSOLE_MARKER, True)
        root_logger.addHandler(console_handler)
    else:
        console_handlers[0].setLevel(console_level)

    directory = log_dir or get_default_app_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None

    existing_file_handlers = _root_file_handlers(directory)
    if not existing_file_handlers:
        try:
            file_handler = _LogFileHandler(
                directory / LOG_FILENAME,
                maxBytes=_LOG_MAX_BYTES,
                backupCount=_LOG_BACKUP_COUNT,
                encoding="utf-8",
                errors="backslashreplace",
            )
        except OSError:
            return None
        file_handler.setLevel(level)
        file_handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        logging.getLogger().addHandler(file_handler)
        existing_file_handlers = [file_handler]
    else:
        existing_file_handlers[0].setLevel(level)

    return existing_file_handlers[0]
