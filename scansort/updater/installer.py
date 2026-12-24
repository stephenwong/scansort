"""Rollback-safe installation swapping and directory management.

Handles atomic replacement of the installation directory with retry on
transient Windows sharing violations and collision-free backup restoration.
"""

import errno
import glob
import logging
import shutil
import sys
import time
from pathlib import Path

from scansort.core.constants import UPDATE_LOCK_FILENAME

logger = logging.getLogger(__name__)

EXECUTABLE_NAME = "ScanSort.exe"

SWAP_RETRY_TIMEOUT = 10.0
SWAP_RETRY_INTERVAL = 0.1

# Sibling-directory prefixes shared by every updater producer/consumer.
_BACKUP_GLOB_PATTERN = "old-*"
_SIBLING_GLOB_PATTERNS = ("stage-*", "helper-*", _BACKUP_GLOB_PATTERN)

# What a release puts into the install folder; everything else is the user's.
_OWN_ENTRIES = frozenset({EXECUTABLE_NAME.lower(), "_internal"})
_TESSDATA = Path("_internal") / "tesseract" / "tessdata"


class UpdateError(Exception):
    """Raised when an update check, download, or install step fails."""


def stage_dir_for(install_dir: Path, version: str) -> Path:
    """Return the sibling staging directory for ``version``."""
    return install_dir.parent / f"{install_dir.name}.stage-{version}"


def helper_dir_for(install_dir: Path, version: str) -> Path:
    """Return the isolated sibling helper directory for ``version``."""
    return install_dir.parent / f"{install_dir.name}.helper-{version}"


def backup_dir_for(install_dir: Path, timestamp: int) -> Path:
    """Return the sibling backup directory name for ``timestamp``."""
    return install_dir.parent / f"{install_dir.name}.old-{timestamp}"


def update_lock_path(install_dir: Path) -> Path:
    """Return the update lock shared by every account that uses ``install_dir``.

    The lock has a folder of its own because standard users may create folders,
    but not files, in the root of a drive.
    """
    return install_dir.parent / f"{install_dir.name}.lock" / UPDATE_LOCK_FILENAME


def require_exe(directory: Path, message: str) -> None:
    """Raise ``UpdateError(message)`` unless *directory* contains the executable."""
    if not (directory / EXECUTABLE_NAME).is_file():
        raise UpdateError(message)


def cleanup_stale_updates(install_dir: Path, keep: Path | None = None) -> None:
    """Remove leftover stage, helper and backup siblings from earlier attempts.

    A backup that still holds files of the user is kept. Deletion failures
    (e.g. a file still held open by another process) are tolerated and deferred
    to the next update run.
    """
    install_dir = Path(install_dir)
    current_exe_dir = Path(sys.executable).parent.resolve()
    keep_resolved = keep.resolve() if keep is not None else None

    for suffix in _SIBLING_GLOB_PATTERNS:
        pattern = f"{glob.escape(install_dir.name)}.{suffix}"
        for entry in install_dir.parent.glob(pattern):
            resolved = entry.resolve()
            if keep_resolved is not None and resolved == keep_resolved:
                continue
            if resolved == current_exe_dir:
                continue
            try:
                if (
                    suffix == _BACKUP_GLOB_PATTERN
                    and entry.is_dir()
                    and _user_entries(entry, install_dir)
                ):
                    logger.warning("Keeping %s: it still holds other files.", entry)
                    continue
                if entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    entry.unlink(missing_ok=True)
            except OSError as e:
                logger.warning(
                    "Could not remove stale update artifact %s: %s", entry, e
                )


def _user_entries(backup_dir: Path, install_dir: Path) -> list[tuple[Path, Path]]:
    """Pair each entry that ScanSort did not bring with its place in the install.

    An OCR language file counts as the user's when ``install_dir`` lacks it.
    """
    pairs = [
        (entry, install_dir / entry.name)
        for entry in backup_dir.iterdir()
        if entry.name.lower() not in _OWN_ENTRIES
    ]
    for language in (backup_dir / _TESSDATA).glob("*.traineddata"):
        target = install_dir / _TESSDATA / language.name
        if not target.exists():
            pairs.append((language, target))
    return pairs


def _return_user_entries(
    backup_dir: Path, install_dir: Path, timeout: float | None, interval: float | None
) -> bool:
    """Move the user's own files back into the new install; False if one stayed."""
    complete = True
    for source, target in _user_entries(backup_dir, install_dir):
        if target.exists():
            complete = False
            logger.warning("Keeping %s: the new install already has one.", source)
            continue
        try:
            _rename_dir_with_retry(source, target, timeout=timeout, interval=interval)
        except OSError as e:
            complete = False
            logger.warning("Could not move %s back after the update: %s", source, e)
    return complete


def _is_transient_rename_error(error: OSError) -> bool:
    """Return True for sharing violations that AV/handle teardown clears."""
    winerror = getattr(error, "winerror", None)
    if winerror is not None:
        return winerror in (5, 32)
    return error.errno in (errno.EACCES, errno.EPERM, errno.EBUSY, errno.ENOTEMPTY)


def _rename_dir_with_retry(
    source: Path,
    target: Path,
    timeout: float | None = None,
    interval: float | None = None,
) -> None:
    """Rename a directory, retrying on transient Windows sharing violations.

    On Windows, when a process exits, antivirus scanners (e.g. Windows Defender)
    or kernel-level handle teardown may hold transient locks on executables or
    DLLs in the installation directory for tens to hundreds of milliseconds.
    Retrying with a short backoff allows these transient locks to clear.
    """
    timeout_val = timeout if timeout is not None else SWAP_RETRY_TIMEOUT
    interval_val = interval if interval is not None else SWAP_RETRY_INTERVAL
    deadline = time.monotonic() + timeout_val
    last_error: OSError | None = None
    while True:
        try:
            source.rename(target)
            return
        except OSError as e:
            if not _is_transient_rename_error(e):
                raise
            last_error = e
            if time.monotonic() >= deadline:
                break
            time.sleep(interval_val)
    raise last_error  # type: ignore[misc]


def replace_install_dir(
    install_dir: Path,
    staged_dir: Path,
    *,
    timeout: float | None = None,
    interval: float | None = None,
) -> None:
    """Swap the staged tree into the install directory with rollback.

    Ordering: rename the staged tree to ``<staged name>-ready``, rename the
    current install to a backup, rename the ready tree into place, move the
    user's own files back, then delete the backup. The first rename waits for
    locks on the new files while the current install is still in place, so only
    the moment between two renames is left without an install. If the ready tree
    cannot be moved in, the backup is renamed back before the error propagates,
    so the auto-start target is never left pointing at a missing directory.

    Raises:
        UpdateError: If either directory lacks ``ScanSort.exe`` or one of the
            renames fails; the message says whether the install was restored.
    """
    install_dir = Path(install_dir)
    staged_dir = Path(staged_dir)
    require_exe(staged_dir, "Staged update does not contain ScanSort.exe.")
    require_exe(install_dir, "Install directory does not contain ScanSort.exe.")

    ready_dir = staged_dir.with_name(f"{staged_dir.name}-ready")
    try:
        _rename_dir_with_retry(
            staged_dir, ready_dir, timeout=timeout, interval=interval
        )
    except OSError as e:
        raise UpdateError(f"Could not prepare the staged update: {e}") from e

    base_name = f"{install_dir.name}.old-{int(time.time())}"
    backup_dir = install_dir.parent / base_name
    counter = 0
    while backup_dir.exists():
        counter += 1
        backup_dir = install_dir.parent / f"{base_name}-{counter}"

    try:
        _rename_dir_with_retry(
            install_dir, backup_dir, timeout=timeout, interval=interval
        )
    except OSError as e:
        raise UpdateError(f"Could not move the current installation aside: {e}") from e

    try:
        _rename_dir_with_retry(
            ready_dir, install_dir, timeout=timeout, interval=interval
        )
    except OSError as e:
        try:
            _rename_dir_with_retry(
                backup_dir, install_dir, timeout=timeout, interval=interval
            )
        except OSError as rollback_error:
            raise UpdateError(
                "Update swap failed and rollback failed; the previous install "
                f"is preserved at {backup_dir}: {rollback_error}"
            ) from rollback_error
        raise UpdateError(
            f"Update swap failed; the previous installation was restored: {e}"
        ) from e

    if not _return_user_entries(backup_dir, install_dir, timeout, interval):
        return
    try:
        shutil.rmtree(backup_dir)
    except OSError as e:
        logger.warning(
            "Could not remove backup %s; it will be cleaned on a later run: %s",
            backup_dir,
            e,
        )


__all__ = [
    "EXECUTABLE_NAME",
    "SWAP_RETRY_INTERVAL",
    "SWAP_RETRY_TIMEOUT",
    "UpdateError",
    "backup_dir_for",
    "cleanup_stale_updates",
    "helper_dir_for",
    "replace_install_dir",
    "require_exe",
    "stage_dir_for",
    "update_lock_path",
]
