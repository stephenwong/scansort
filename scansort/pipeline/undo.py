"""Filing move reversal engine for ScanSort.

Scans the audit history for the most recent reversible filing (SUCCESS,
COLLISION_RENAMED, or REVIEWED), restores the file to the folder it came from with
a collision-safe '_undone_' prefix (a reviewed file to the review folder under its
old name; to the drop folder if the old folder is out of reach), and logs an UNDONE
status to both JSONL and CSV audit logs.
"""

import json
import logging
import os
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from scansort.classification.memory import MemoryStore, memory_db_path_for
from scansort.core.config import get_default_app_dir, load_config, resolve_folder
from scansort.core.constants import (
    HISTORY_CSV_NAME,
    HISTORY_JSONL_NAME,
    OPERATIONS_LOCK_FILENAME,
    REVERSIBLE_STATUSES,
    STATUS_DISMISSED,
    STATUS_OCR_BACKFILLED,
    STATUS_REVIEWED,
    STATUS_UNDONE,
    UNDONE_PREFIX,
)
from scansort.core.fs import (
    interprocess_file_lock,
    iter_lines_reversed,
    move_into,
    resolve_collision,
)
from scansort.logging import AuditLogger
from scansort.pipeline.hasher import compute_file_sha256

logger = logging.getLogger(__name__)


__all__ = [
    "UndoResult",
    "dry_run_message",
    "preview_undo",
    "run_undo",
    "undo_last_move",
]


def _find_last_reversible_record(jsonl_path: Path) -> dict[str, object] | None:
    """Find the most recent record with a reversible status not yet undone.

    A missing history gives None; any other ``OSError`` is raised.
    """
    # Paths that a newer action has filled with another document.
    taken_destinations: set[str] = set()
    # An undo, a dismissal, or a review filing whose copy is gone took one document
    # away, so it cancels one older row of that path: the undo of a review filing can
    # bring an earlier document back to it.
    cancelled: Counter[str] = Counter()

    for line in iter_lines_reversed(jsonl_path):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        status = record.get("status")
        dismissed = status == STATUS_DISMISSED
        dest_p = record.get("original_path" if dismissed else "destination_path")
        if not dest_p or status == STATUS_OCR_BACKFILLED:
            continue  # a backfill rewrites the same document
        norm_dest = os.path.normcase(os.path.normpath(str(dest_p)))
        if dismissed or status == STATUS_UNDONE:
            cancelled[norm_dest] += 1
        elif cancelled[norm_dest]:
            cancelled[norm_dest] -= 1
        elif status not in REVERSIBLE_STATUSES:
            taken_destinations.add(norm_dest)
        elif norm_dest in taken_destinations:
            continue
        elif not record.get("original_path"):
            logger.debug("Skipping record without original_path during undo search.")
        elif not Path(str(dest_p)).is_file():
            logger.debug("Skipping missing file %s during undo search.", dest_p)
            if status == STATUS_REVIEWED:  # its document has left the review folder
                source = str(record["original_path"])
                cancelled[os.path.normcase(os.path.normpath(source))] += 1
        else:
            return record

    return None


def _with_undone_prefix(name: str) -> str:
    """Return *name* with the prefix that the drop folder watcher ignores."""
    return name if name.startswith(UNDONE_PREFIX) else f"{UNDONE_PREFIX}{name}"


def _restored_name(record: dict[str, object]) -> str:
    """Determine the file name in the folder the document came from."""
    original_path = Path(str(record["original_path"]))
    dest_path = Path(str(record["destination_path"]))
    target_name = original_path.name
    if dest_path.suffix.lower() == ".pdf" and original_path.suffix.lower() != ".pdf":
        target_name = original_path.with_suffix(".pdf").name

    # The review folder is not watched, and only under its old name does the
    # review queue find the date, summary and suggestion of the document.
    if record.get("status") == STATUS_REVIEWED:
        return target_name
    return _with_undone_prefix(target_name)


def _restore(record: dict[str, object], watch_folder: Path | None) -> Path:
    """Move the document back, or to the drop folder if its old folder is out of reach."""
    dest_path = Path(str(record["destination_path"]))
    folder = Path(str(record["original_path"])).parent
    name = _restored_name(record)
    try:
        return move_into(dest_path, folder, name)
    except OSError as e:
        if watch_folder is None or watch_folder == folder:
            raise
        logger.warning("Could not restore %s to %s: %s", dest_path, folder, e)
        return move_into(dest_path, watch_folder, _with_undone_prefix(name))


def _retire_leftover_original(
    record: dict[str, object], watch_folder: Path | None
) -> str:
    """Rename the original scan if it could not be deleted after its filing.

    Only in the drop folder, where the next start would file it again: originals in
    other folders were kept on purpose with ``scansort file --copy``.

    Returns:
        A sentence for the user if the scan is still there, else an empty string.
    """
    original_path = Path(str(record["original_path"]))
    if (
        watch_folder is None
        or original_path.name.startswith(UNDONE_PREFIX)  # the watcher ignores it
        or not original_path.is_file()
    ):
        return ""
    try:
        drop_folder = resolve_folder(watch_folder)
        if original_path.parent.resolve() == drop_folder and compute_file_sha256(
            original_path
        ) == record.get("sha256"):
            move_into(
                original_path,
                original_path.parent,
                _with_undone_prefix(original_path.name),
            )
        return ""
    except OSError as e:
        logger.warning("Could not rename %s after undo: %s", original_path, e)
        return (
            f"The original scan {original_path.name} is still in the drop folder and "
            "will be filed again."
        )


def preview_undo(jsonl_path: Path) -> tuple[Path, Path] | None:
    """Return the document that the next undo would move, and where to.

    Raises:
        OSError: If the history cannot be read.
    """
    record = _find_last_reversible_record(jsonl_path)
    if record is None:
        return None
    return Path(str(record["destination_path"])), resolve_collision(
        Path(str(record["original_path"])).parent, _restored_name(record)
    )


def dry_run_message(jsonl_path: Path) -> str:
    """Say what the next undo would do, for Dry-Run Mode.

    Raises:
        OSError: If the history cannot be read.
    """
    planned = preview_undo(jsonl_path)
    if planned is None:
        return "Dry-run mode: no reversible filing found in history."
    filed, restored = planned
    # Only the attempt shows whether the folder can be created again.
    otherwise = (
        ""
        if restored.parent.is_dir()
        else ", or to the drop folder if that folder cannot be reached"
    )
    return (
        f"Dry-run mode: would move {filed} back to {restored}{otherwise}. "
        "No files were changed."
    )


def undo_last_move(
    jsonl_path: Path,
    csv_path: Path | None = None,
    mirror_csv_path: Path | None = None,
    lock_path: Path | None = None,
    *,
    watch_folder: Path | None = None,
    on_restored: Callable[[dict[str, object], str], None] | None = None,
) -> Path | None:
    """Reverse the last successful document move recorded in the audit log.

    The example in the local RAG memory goes too, also while memory is switched off,
    so that a filing that was wrong never steers a later classification.

    Args:
        jsonl_path: Path to history.jsonl.
        csv_path: Optional path to the paired CSV audit log. Defaults to the
            sibling of jsonl_path.
        mirror_csv_path: Optional mirrored CSV audit log to update alongside.
        lock_path: Optional cross-process lock file guarding the restore.
        watch_folder: Optional drop folder. It takes the document if the original
            folder is out of reach, and an original scan that is still in it is
            renamed, so that the next start does not file it again.
        on_restored: Optional callback that receives the reversed history record and
            a notice for the user, empty unless the original scan stays as it is.

    Returns:
        Path of the restored file, or None if no reversible action found.

    Raises:
        OSError: If the history cannot be read or the physical restore fails (e.g.
            the destination is locked).
    """
    lock_file = lock_path or (jsonl_path.parent / OPERATIONS_LOCK_FILENAME)
    with interprocess_file_lock(lock_file):
        target_record = _find_last_reversible_record(jsonl_path)
        if target_record is None:
            return None

        dest_path = Path(str(target_record["destination_path"]))
        try:
            restore_path = _restore(target_record, watch_folder)
        except OSError as e:
            logger.error("Failed to restore file %s: %s", dest_path, e)
            raise
        notice = _retire_leftover_original(target_record, watch_folder)

        undo_record = dict(target_record)
        undo_record.pop("timestamp", None)
        undo_record.pop("local_time", None)
        undo_record["status"] = STATUS_UNDONE
        undo_record["restored_path"] = str(restore_path)
        undo_record["note"] = (
            f"Reversed move of {dest_path.name} back to {restore_path}"
        )

        AuditLogger(
            jsonl_path=jsonl_path,
            csv_path=csv_path or jsonl_path.parent / HISTORY_CSV_NAME,
            mirror_csv_path=mirror_csv_path,
        ).log_scan(undo_record)

        # Negative signal: the filed location was wrong, so its vector must not be
        # retrieved as a past-similar example. Best-effort; creates no database.
        try:
            undone_sha = str(target_record.get("sha256") or "")
            if undone_sha and undone_sha != "UNKNOWN":
                MemoryStore(memory_db_path_for(jsonl_path.parent)).remove(undone_sha)
        except Exception as e:  # noqa: BLE001 - memory never breaks undo
            logger.warning("RAG memory remove failed: %s", e)

    logger.info("Undid filing: %s moved back to %s", dest_path.name, restore_path)
    if on_restored is not None:
        on_restored(target_record, notice)
    return restore_path


@dataclass(frozen=True)
class UndoResult:
    """Outcome of a run_undo attempt, distinguishing no-op from failure."""

    success: bool
    message: str
    restored: Path | None = None
    no_action: bool = False


def _describe_move(record: dict[str, object]) -> str:
    """Name the document of a history record and the folder it was filed in."""
    dest_path = Path(str(record["destination_path"]))
    folder = record.get("destination_folder") or dest_path.parent
    return f"'{dest_path.name}' into '{folder}'"


def run_undo(cfg=None, undo_fn=None, app_dir=None) -> UndoResult:
    """Execute an undo operation on the most recent filing action.

    Args:
        cfg: Optional loaded AppConfig. If None, loaded from disk.
        undo_fn: Optional callable replacing undo_last_move for testing/dependency injection.
        app_dir: Optional application directory path (defaults to get_default_app_dir()).

    Returns:
        UndoResult describing success, failure, or a no-op: nothing to undo, or the
        preview in Dry-Run Mode.
    """
    active_cfg = cfg
    if active_cfg is None:
        try:
            active_cfg = load_config()
        except ValueError as e:
            return UndoResult(False, f"Configuration error: {e}")

    active_app_dir = app_dir or get_default_app_dir()
    jsonl_path = active_app_dir / HISTORY_JSONL_NAME
    executor = undo_fn or undo_last_move
    what = notice = ""

    def _describe(record: dict[str, object], leftover_notice: str) -> None:
        nonlocal what, notice
        what = f" of {_describe_move(record)}"
        notice = f". {leftover_notice}" if leftover_notice else ""

    try:
        if active_cfg.dry_run:
            return UndoResult(False, dry_run_message(jsonl_path), no_action=True)
        restored = executor(
            jsonl_path,
            mirror_csv_path=active_cfg.mirror_csv_path,
            watch_folder=active_cfg.watch_folder,
            on_restored=_describe,
        )
        if restored:
            return UndoResult(
                True,
                f"Successfully reversed move{what}. File restored to: {restored}"
                f"{notice}",
                restored,
            )
        return UndoResult(
            False,
            "No reversible document filing action found in history.",
            no_action=True,
        )
    except (OSError, UnicodeError) as e:
        return UndoResult(False, f"Error reversing last move: {e}")
