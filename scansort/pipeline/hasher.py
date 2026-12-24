"""Cryptographic hashing and duplicate scan detection engine."""

import hashlib
import json
import logging
import os
import threading
from pathlib import Path

from scansort.core.constants import STATUS_UNDONE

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
    if not clean_line:
        return
    try:
        record = json.loads(clean_line)
    except json.JSONDecodeError:
        return
    if not isinstance(record, dict):
        return
    sha = record.get("sha256")
    if isinstance(sha, str) and sha:
        records_by_hash.setdefault(sha, []).append(record)


def _load_records_by_hash(history_file: Path) -> dict[str, list[dict]] | None:
    try:
        st = history_file.stat()
    except FileNotFoundError:
        return None

    cache_key = os.path.normcase(os.path.abspath(str(history_file)))
    with _DUPLICATE_CACHE_LOCK:
        cached = _DUPLICATE_CACHE.get(cache_key)

        if cached is not None:
            dev, ino, offset, records_by_hash = cached
            if dev == st.st_dev and ino == st.st_ino and st.st_size >= offset:
                if st.st_size == offset:
                    return records_by_hash
                with open(history_file, "rb") as f:
                    f.seek(offset)
                    tail = f.read()
                last_nl = tail.rfind(b"\n")
                if last_nl == -1:
                    return records_by_hash
                complete_tail = tail[: last_nl + 1]
                new_offset = offset + len(complete_tail)
                for line in complete_tail.decode(
                    "utf-8", errors="replace"
                ).splitlines():
                    _index_line(line.strip(), records_by_hash)
                _DUPLICATE_CACHE[cache_key] = (
                    st.st_dev,
                    st.st_ino,
                    new_offset,
                    records_by_hash,
                )
                return records_by_hash

        records_by_hash = {}
        with open(history_file, encoding="utf-8") as f:
            for line in f:
                _index_line(line.strip(), records_by_hash)
        # Re-stat size so appended-from-start offset reflects exact byte length read.
        _DUPLICATE_CACHE[cache_key] = (
            st.st_dev,
            st.st_ino,
            st.st_size,
            records_by_hash,
        )
        return records_by_hash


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
    file_hash: str, history_file: Path, ignore_path: Path | None = None
) -> dict | None:
    """Check whether a given SHA-256 file hash was previously recorded in history.jsonl.

    Args:
        file_hash: 64-character SHA-256 hex digest.
        history_file: Path to history.jsonl.
        ignore_path: Optional path whose own prior routing record should be
            ignored (used when filing a review item so it is not treated as a
            duplicate of itself).

    Returns:
        The matched record dictionary if duplicate found, otherwise None.
    """
    records_by_hash = _load_records_by_hash(history_file)
    if records_by_hash is None:
        return None

    ignore_resolved = None
    if ignore_path is not None:
        try:
            ignore_resolved = str(Path(ignore_path).resolve())
        except OSError:
            ignore_resolved = None

    with _DUPLICATE_CACHE_LOCK:
        matches = list(records_by_hash.get(file_hash, ()))

    latest_record = None
    for record in matches:
        if ignore_resolved is not None:
            destination = record.get("destination_path")
            try:
                if destination and str(Path(destination).resolve()) == ignore_resolved:
                    # The item's own routing record, not a prior filing.
                    continue
            except OSError:
                pass
        latest_record = record

    if latest_record and latest_record.get("status") != STATUS_UNDONE:
        return latest_record

    return None
