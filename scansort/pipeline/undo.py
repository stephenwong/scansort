"""Filing move reversal engine for ScanSort.

Scans the audit history for the most recent reversible filing (SUCCESS or
COLLISION_RENAMED), restores the file to the drop folder with a collision-safe
'_undone_' prefix, and logs an UNDONE status to both JSONL and CSV audit logs.
"""

import json
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from scansort.classification.memory import MemoryStore, memory_db_path_for
from scansort.core.config import get_default_app_dir, load_config
from scansort.core.constants import (
    HISTORY_CSV_NAME,
    HISTORY_JSONL_NAME,
    OPERATIONS_LOCK_FILENAME,
    REVERSIBLE_STATUSES,
    STATUS_UNDONE,
    UNDONE_PREFIX,
)
from scansort.core.fs import (
    interprocess_file_lock,
    iter_lines_reversed,
    resolve_collision,
)
from scansort.logging import AuditLogger

logger = logging.getLogger(__name__)


__all__ = [
    "UndoResult",
    "run_undo",
    "undo_last_move",
]


def _find_last_reversible_record(jsonl_path: Path) -> dict[str, object] | None:
    """Find the most recent SUCCESS or COLLISION_RENAMED record not yet undone."""
    if not jsonl_path.exists():
        return None

    undone_destinations: set[str] = set()

    try:
        for line in iter_lines_reversed(jsonl_path):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
                if not isinstance(record, dict):
                    continue
                status = record.get("status")
                dest_p = record.get("destination_path")
                if not dest_p:
                    continue
                norm_dest = os.path.normcase(os.path.normpath(str(dest_p)))
                if status == STATUS_UNDONE:
                    undone_destinations.add(norm_dest)
                elif status in REVERSIBLE_STATUSES:
                    if norm_dest in undone_destinations:
                        continue
                    if not record.get("original_path"):
                        logger.debug(
                            "Skipping record without original_path during undo search."
                        )
                        continue
                    if not Path(str(dest_p)).is_file():
                        logger.debug(
                            "Skipping missing file %s during undo search.", dest_p
                        )
                        continue
                    return record
            except json.JSONDecodeError:
                continue
    except (OSError, UnicodeError) as e:
        logger.warning("Error reading history file at %s: %s", jsonl_path, e)
        return None

    return None


def _resolve_restored_path(original_path: Path, dest_path: Path) -> Path:
    """Determine the destination path in the drop folder with extension and collision handling."""
    target_name = original_path.name
    if dest_path.suffix.lower() == ".pdf" and original_path.suffix.lower() != ".pdf":
        target_name = original_path.with_suffix(".pdf").name

    if not target_name.startswith(UNDONE_PREFIX):
        target_name = f"{UNDONE_PREFIX}{target_name}"

    return resolve_collision(original_path.parent, target_name)


def undo_last_move(
    jsonl_path: Path,
    csv_path: Path | None = None,
    mirror_csv_path: Path | None = None,
    lock_path: Path | None = None,
    *,
    memory_enabled: bool = True,
) -> Path | None:
    """Reverse the last successful document move recorded in the audit log.

    Args:
        jsonl_path: Path to history.jsonl.
        csv_path: Optional path to the paired CSV audit log. Defaults to the
            sibling of jsonl_path.
        mirror_csv_path: Optional mirrored CSV audit log to update alongside.
        lock_path: Optional cross-process lock file guarding the restore.
        memory_enabled: When True, also drop the mis-filed vector from the
            local RAG memory so it cannot steer future classifications.

    Returns:
        Path of restored file in drop folder, or None if no reversible action found.

    Raises:
        OSError: If the physical restore fails (e.g. the destination is locked).
    """
    lock_file = lock_path or (jsonl_path.parent / OPERATIONS_LOCK_FILENAME)
    with interprocess_file_lock(lock_file):
        target_record = _find_last_reversible_record(jsonl_path)
        if target_record is None:
            return None

        dest_path = Path(str(target_record["destination_path"]))
        original_path = Path(str(target_record["original_path"]))
        restore_path = _resolve_restored_path(original_path, dest_path)

        try:
            restore_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dest_path), str(restore_path))
        except OSError as e:
            logger.error("Failed to restore file %s: %s", dest_path, e)
            # Remove any partially restored copy (e.g. cross-device copy failure).
            restore_path.unlink(missing_ok=True)
            raise

        undo_record = dict(target_record)
        undo_record.pop("timestamp", None)
        undo_record.pop("local_time", None)
        undo_record["status"] = STATUS_UNDONE
        undo_record["note"] = (
            f"Reversed move of {dest_path.name} back to {restore_path}"
        )

        AuditLogger(
            jsonl_path=jsonl_path,
            csv_path=csv_path or jsonl_path.parent / HISTORY_CSV_NAME,
            mirror_csv_path=mirror_csv_path,
        ).log_scan(undo_record)

        if memory_enabled:
            # Negative signal: the filed location was wrong, so its vector
            # must not be retrieved as a past-similar example. Best-effort.
            try:
                undone_sha = str(target_record.get("sha256") or "")
                if undone_sha and undone_sha != "UNKNOWN":
                    MemoryStore(memory_db_path_for(jsonl_path.parent)).remove(
                        undone_sha
                    )
            except Exception as e:  # noqa: BLE001 - memory never breaks undo
                logger.warning("RAG memory remove failed: %s", e)

    logger.info("Undid filing: %s moved back to %s", dest_path.name, restore_path)
    return restore_path


@dataclass(frozen=True)
class UndoResult:
    """Outcome of a run_undo attempt, distinguishing no-op from failure."""

    success: bool
    message: str
    restored: Path | None = None
    no_action: bool = False


def run_undo(cfg=None, undo_fn=None, app_dir=None) -> UndoResult:
    """Execute an undo operation on the most recent filing action.

    Args:
        cfg: Optional loaded AppConfig. If None, loaded from disk.
        undo_fn: Optional callable replacing undo_last_move for testing/dependency injection.
        app_dir: Optional application directory path (defaults to get_default_app_dir()).

    Returns:
        UndoResult describing success, failure, or a nothing-to-undo no-op.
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

    try:
        mirror_csv = active_cfg.mirror_csv_path if active_cfg else None
        memory_enabled = (
            getattr(active_cfg, "rag_memory_enabled", True)
            if active_cfg is not None
            else True
        )
        restored = executor(
            jsonl_path, mirror_csv_path=mirror_csv, memory_enabled=memory_enabled
        )
        if restored:
            return UndoResult(
                True,
                f"Successfully reversed move. File restored to: {restored}",
                restored,
            )
        return UndoResult(
            False,
            "No reversible document filing action found in history.",
            no_action=True,
        )
    except (OSError, UnicodeError) as e:
        return UndoResult(False, f"Error reversing last move: {e}")
