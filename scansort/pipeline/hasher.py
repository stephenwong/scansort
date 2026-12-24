"""Cryptographic hashing and duplicate scan detection engine."""

import glob
import hashlib
import json
import logging
import os
import threading
from pathlib import Path

from scansort.core.constants import (
    DUPLICATES_DIR,
    STATUS_COLLISION_RENAMED,
    STATUS_DISMISSED,
    STATUS_DUPLICATE,
    STATUS_OCR_BACKFILLED,
    STATUS_REVIEWED,
    STATUS_SUCCESS,
    STATUS_UNDONE,
)

logger = logging.getLogger(__name__)

# Incremental tail cache keyed by resolved history_file path:
# value is (st_dev, st_ino, offset_bytes, records_by_sha256)
_DUPLICATE_CACHE: dict[str, tuple[int, int, int, dict[str, list[dict]]]] = {}
_DUPLICATE_CACHE_LOCK = threading.Lock()


def _clear_duplicate_cache() -> None:
    """Clear the in-process duplicate history tail cache."""
    with _DUPLICATE_CACHE_LOCK:
        _DUPLICATE_CACHE.clear()


def _index_line(clean_line: str, records_by_hash: dict[str, list[dict]]) -> None:
    """File one history row under the scan's digest and the filed PDF's digest."""
    if not clean_line:
        return
    try:
        record = json.loads(clean_line)
    except json.JSONDecodeError:
        return
    if not isinstance(record, dict):
        return
    for sha in {record.get("sha256"), record.get("filed_sha256")}:
        if isinstance(sha, str) and sha:
            records_by_hash.setdefault(sha, []).append(record)


def _matching_records(history_file: Path, file_hash: str) -> list[dict]:
    """Return the rows that name *file_hash*, oldest first.

    Only complete lines are cached. A last line without a line break may still be
    in the middle of being written, so it is read again on every call.
    """
    try:
        st = history_file.stat()
    except FileNotFoundError:
        return []

    cache_key = os.path.normcase(os.path.abspath(str(history_file)))
    with _DUPLICATE_CACHE_LOCK:
        offset, records_by_hash = 0, {}
        cached = _DUPLICATE_CACHE.get(cache_key)
        if cached is not None:
            dev, ino, cached_offset, cached_records = cached
            if dev == st.st_dev and ino == st.st_ino and st.st_size >= cached_offset:
                offset, records_by_hash = cached_offset, cached_records

        with open(history_file, "rb") as f:
            f.seek(offset)
            tail = f.read()
        complete, last_line = (
            tail[: tail.rfind(b"\n") + 1],
            tail[tail.rfind(b"\n") + 1 :],
        )
        for line in complete.split(b"\n"):
            _index_line(line.decode("utf-8", errors="replace").strip(), records_by_hash)
        _DUPLICATE_CACHE[cache_key] = (
            st.st_dev,
            st.st_ino,
            offset + len(complete),
            records_by_hash,
        )
        unfinished: dict[str, list[dict]] = {}
        _index_line(last_line.decode("utf-8", errors="replace").strip(), unfinished)
        return [*records_by_hash.get(file_hash, ()), *unfinished.get(file_hash, ())]


def compute_file_sha256(path: Path, chunk_size: int = 65536) -> str:
    """Compute the SHA-256 hex digest of a file in streaming chunks.

    Args:
        path: Path to the target file.
        chunk_size: Byte size of chunks to read into memory.

    Returns:
        64-character hexadecimal SHA-256 string.
    """
    if chunk_size <= 0:
        raise ValueError("chunk_size must be greater than 0.")

    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(chunk_size):
            hasher.update(chunk)
    return hasher.hexdigest()


def check_duplicate(
    file_hash: str,
    history_file: Path,
    ignore_path: Path | None = None,
    docs_root: Path | None = None,
) -> dict | None:
    """Return the history row that shows this content is already filed, else None.

    Args:
        file_hash: 64-character SHA-256 hex digest.
        history_file: Path to history.jsonl.
        ignore_path: The file being filed. Its own routing row is not an earlier
            filing, also after the file was moved by hand.
        docs_root: Documents folder. When given, a filing counts only while the
            filed copy can still be found somewhere below it, and older filings
            are tried too.
    """
    own = Path(ignore_path) if ignore_path is not None else None
    filings: list[dict] = []
    for row in _matching_records(history_file, file_hash):
        status = row.get("status")
        recorded = (
            Path(row["destination_path"]) if row.get("destination_path") else None
        )
        if status == STATUS_DUPLICATE:
            continue  # describes a parked extra copy, not a filing
        backfilled = status == STATUS_OCR_BACKFILLED
        if backfilled and not row.get("destination_folder"):
            continue  # a file outside Documents was rewritten, not filed
        # A digest of a PDF that ScanSort wrote counts only while that very PDF,
        # not another one, has the recorded path.
        written_by_us = backfilled or row.get("sha256") != file_hash
        if written_by_us and not _has_content(recorded, file_hash):
            continue
        if (
            own is not None
            and recorded is not None
            and (
                _is_same_path(recorded, own)
                or (recorded.name == own.name and not recorded.is_file())
            )
        ):
            continue  # the file's own row, also after it was moved by hand
        if status == STATUS_DISMISSED and filings:
            deleted = row.get("original_path")
            kept = filings[-1].get("destination_path")
            if deleted and kept and not _is_same_path(Path(deleted), Path(kept)):
                continue  # an extra copy was deleted, not the filed document
        if status == STATUS_UNDONE:
            # The document can be back in the review folder, where an older row put it,
            # but not under its old name if another document has that now.
            left = {row.get("destination_path")}
            if row.get("restored_path"):
                left |= {row.get("original_path")} - {row["restored_path"]}
            filings = [f for f in filings if f.get("destination_path") not in left]
        elif status == STATUS_DISMISSED:
            filings.clear()
        else:
            filings.append(row)
    # Review folder paths that a newer filing has emptied: another document can have
    # the path or the name by now.
    emptied: set[str | None] = set()
    for row in reversed(filings):
        if docs_root is None or not row.get("destination_path"):
            return row
        if row["destination_path"] in emptied:
            continue
        if row.get("status") == STATUS_REVIEWED:
            emptied.add(row.get("original_path"))
        recorded = Path(row["destination_path"])
        if recorded.is_file() or any(
            p.parent.name != DUPLICATES_DIR
            for p in docs_root.rglob(glob.escape(recorded.name))
        ):
            return row
        # The filed PDF may have been filed again; that row names it by its digest.
        filed_hash = row.get("filed_sha256")
        if filed_hash and filed_hash != file_hash:
            later = check_duplicate(filed_hash, history_file, ignore_path, docs_root)
            if later is not None:
                return later
    return None  # no filed copy is left


def find_recorded_filing(
    file_hash: str, history_file: Path, original_path: Path
) -> Path | None:
    """Return where the scan *original_path* was filed, if that is its newest row."""
    rows = [
        row
        for row in _matching_records(history_file, file_hash)
        if row.get("sha256") == file_hash
    ]
    if not rows or rows[-1].get("status") not in (
        STATUS_SUCCESS,
        STATUS_COLLISION_RENAMED,
    ):
        return None
    source, filed = rows[-1].get("original_path"), rows[-1].get("destination_path")
    if not source or not filed or not _is_same_path(Path(source), original_path):
        return None
    return Path(filed)


def _has_content(path: Path | None, file_hash: str) -> bool:
    try:
        return path is not None and compute_file_sha256(path) == file_hash
    except OSError:
        return False


def _is_same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False
