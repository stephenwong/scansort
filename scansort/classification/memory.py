"""Local retrieval-augmented memory for the self-improving classifier.

Every ``SUCCESS`` / ``COLLISION_RENAMED`` / ``REVIEWED`` filing is embedded
with a deterministic stdlib hashed lexical vector (word tokens plus character
n-grams, ``blake2b`` bucketing, L2-normalized) and stored in
``app_dir/vectors/memory.sqlite3``. New scans retrieve the top neighbours as
few-shot prompt examples; ``undo`` removes the mis-filed vector.

Everything here is local-only (no network traffic, no API keys, no document
bytes leaving the machine) and best-effort: store failures degrade to empty
results and must never break filing.
"""

import hashlib
import io
import itertools
import json
import logging
import math
import re
import sqlite3
import struct
import unicodedata
import uuid
from collections.abc import Iterable
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pypdf import PdfReader, apply_configuration
from pypdf.errors import DeprecationError as PyPdfDeprecationError
from pypdf.errors import PyPdfError

from scansort.core.constants import (
    CALIBRATION_STEP,
    DEFAULT_OCR_LANGUAGE,
    MAX_CONFIDENCE_THRESHOLD,
    MAX_MEMORY_EXAMPLES,
    MEMORY_BACKFILL_LIMIT,
    MEMORY_DB_FILENAME,
    MEMORY_DIRNAME,
    MEMORY_EXAMPLE_SUMMARY_CHARS,
    MEMORY_INDEX_LOCK_FILENAME,
    MEMORY_MIN_QUERY_CHARS,
    MEMORY_MIN_SIMILARITY,
    MEMORY_QUERY_MAX_CHARS,
    MEMORY_SEARCH_CANDIDATE_LIMIT,
    MEMORY_VECTOR_DIM,
    MEMORY_WRITE_TIMEOUT_S,
    MIN_CONFIDENCE_THRESHOLD,
    REVIEW_NEEDED_DIR,
    STATUS_COLLISION_RENAMED,
    STATUS_REVIEWED,
    STATUS_SUCCESS,
    STATUS_UNDONE,
)
from scansort.core.fs import (
    folder_key,
    interprocess_file_lock,
    is_review_folder,
    iter_lines_reversed,
    normalize_relative_folder,
    relative_folder_is_safe,
)
from scansort.document.ocr import OcrError, has_ocr_support, ocr_pdf_inplace
from scansort.document.pictures import PDF_DECODE_LIMITS

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[^\W_]+")
#: Chinese and Japanese put no blanks between words.
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

_INDEXABLE_STATUSES = frozenset(
    {STATUS_SUCCESS, STATUS_COLLISION_RENAMED, STATUS_REVIEWED}
)

_EXAMPLES_DDL = """
CREATE TABLE IF NOT EXISTS examples (
    sha256 TEXT PRIMARY KEY,
    folder TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    document_type TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    timestamp TEXT NOT NULL DEFAULT '',
    vector BLOB NOT NULL,
    dim INTEGER NOT NULL
)
"""

_METADATA_DDL = """
CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""

#: DDL bundle describing the vector-store schema (diagnostics and tests).
MEMORY_SCHEMA_HINT = _EXAMPLES_DDL.strip()

_BACKFILL_META_KEY = "backfilled_history_size"
#: Raise this with every change of the vectors: stored rows are embedded again.
_VECTOR_VERSION = 2

_HINT_STOPWORDS = frozenset(
    {
        "with",
        "from",
        "that",
        "this",
        "these",
        "those",
        "have",
        "your",
        "their",
        "them",
        "they",
        "will",
        "would",
        "about",
        "into",
        "over",
        "under",
        "such",
        "then",
        "than",
        "also",
        "when",
        "what",
        "which",
        "there",
        "been",
    }
)

#: Boilerplate terms from failure/duplicate summaries that must never become hints.
_GENERIC_HINT_TERMS = frozenset(
    {
        "failed",
        "processing",
        "routed",
        "route",
        "review",
        "folder",
        "folders",
        "duplicate",
        "duplicates",
        "automated",
        "classification",
        "encountered",
        "error",
        "errors",
        "previous",
        "needed",
    }
)

_GENERIC_SUMMARY_PREFIXES = (
    "failed processing",
    "duplicate scan of",
    "automated classification",
    "ocr backfill failed",
    "blank scan detected",
)

_GENERIC_SUMMARY_LITERALS = frozenset({"scanned_document", "scanned document"})


def _is_boilerplate_summary(summary: str | None) -> bool:
    """Return True for failure/fallback summaries that carry no signal."""
    text = " ".join(str(summary or "").split()).lower()
    if not text:
        return False
    return text in _GENERIC_SUMMARY_LITERALS or text.startswith(
        _GENERIC_SUMMARY_PREFIXES
    )


@dataclass(frozen=True)
class MemoryExample:
    """A past filing retrieved as a few-shot classification example."""

    folder: str
    summary: str
    similarity: float
    sha256: str = ""


def _tokens(text: str) -> list[str]:
    """Return word tokens plus character 3-grams for longer words.

    Chinese and Japanese text also yields character pairs, because a whole clause
    is one "word" there. Accents are composed first: a PDF can store them as
    characters of their own, which would end a word.
    """
    words = _TOKEN_RE.findall(unicodedata.normalize("NFC", text).lower())
    grams = [
        word[i : i + 3]
        for word in words
        if len(word) >= 5
        for i in range(len(word) - 2)
    ]
    pairs = [
        word[i : i + 2]
        for word in words
        if _CJK_RE.search(word)
        for i in range(len(word) - 1)
    ]
    return words + grams + pairs


def vectorize_text(text: str, dim: int = MEMORY_VECTOR_DIM) -> bytes:
    """Embed *text* as a deterministic L2-normalized float32 blob.

    Uses the hashing trick (``blake2b`` bucket + sign) so no vocabulary or
    model download is required. The empty string maps to the zero vector.
    """
    counts: dict[int, float] = {}
    for token in dict.fromkeys(_tokens(text or "")):
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        bucket = int.from_bytes(digest, "little") % dim
        sign = 1.0 if digest[7] & 1 else -1.0
        counts[bucket] = counts.get(bucket, 0.0) + sign
    values = [0.0] * dim
    for bucket, weight in counts.items():
        values[bucket] = weight
    norm = math.sqrt(sum(value * value for value in values))
    if norm > 0.0:
        values = [value / norm for value in values]
    return struct.pack(f"<{dim}f", *values)


def memory_db_path_for(base_dir: Path | str) -> Path:
    """Return the vector-store path colocated with history under *base_dir*."""
    return Path(base_dir) / MEMORY_DIRNAME / MEMORY_DB_FILENAME


def memory_lock_path_for(base_dir: Path | str) -> Path:
    """Return the dedicated index-lock path colocated with history."""
    return Path(base_dir) / MEMORY_INDEX_LOCK_FILENAME


def _record_text(record: dict[str, Any]) -> str:
    """Return the indexed text schema: summary + type + folders."""
    parts = [
        str(record.get("summary") or ""),
        str(record.get("document_type") or ""),
        str(record.get("destination_folder") or ""),
        str(record.get("suggested_folder") or ""),
    ]
    return " ".join(part for part in parts if part.strip())


def _build_row(
    record: dict[str, Any], review_folder: str = REVIEW_NEEDED_DIR
) -> tuple | None:
    """Return the ``examples`` row for *record*, or None when ineligible."""
    if not isinstance(record, dict):
        return None
    status = str(record.get("status") or "")
    if status not in _INDEXABLE_STATUSES:
        return None
    sha = str(record.get("sha256") or "").strip()
    folder = normalize_relative_folder(str(record.get("destination_folder") or ""))
    if not sha or sha == "UNKNOWN" or not folder:
        return None
    if not relative_folder_is_safe(folder):
        return None
    if is_review_folder(folder, review_folder):
        # A parked scan is not a filing; its real folder is learned from the review.
        return None
    summary = str(record.get("summary") or "")
    if _is_boilerplate_summary(summary):
        # Failure/fallback boilerplate must never seed retrieval examples.
        return None
    doc_type = str(record.get("document_type") or "")
    timestamp = str(record.get("timestamp") or "")
    try:
        "".join((sha, folder, summary, doc_type, timestamp)).encode("utf-8")
    except UnicodeEncodeError:
        # A name that is not valid Unicode cannot be stored; it must not make the
        # write of all other rows fail.
        return None
    return (
        sha,
        folder,
        summary,
        doc_type,
        status,
        timestamp,
        vectorize_text(_record_text(record)),
        MEMORY_VECTOR_DIM,
    )


_CANDIDATE_CACHE: dict[
    str, tuple[tuple, tuple[tuple[str, str, str, tuple[float, ...]], ...]]
] = {}
_SCHEMA_READY: set[tuple[str, int, int]] = set()


def clear_memory_search_cache() -> None:
    """Drop in-memory vector and schema caches (used on resets/tests)."""
    _CANDIDATE_CACHE.clear()
    _SCHEMA_READY.clear()


def _db_stat_signature(db_path: Path) -> tuple | None:
    """Return a stat signature covering both the main DB and its WAL file."""
    try:
        db_st = db_path.stat()
    except OSError:
        return None
    wal_path = Path(str(db_path) + "-wal")
    try:
        wal_st = wal_path.stat()
        wal_sig: tuple[int, int, int] | None = (
            wal_st.st_ino,
            wal_st.st_mtime_ns,
            wal_st.st_size,
        )
    except OSError:
        wal_sig = None
    return ((db_st.st_ino, db_st.st_mtime_ns, db_st.st_size), wal_sig)


def _unpack_normalized(blob: bytes) -> tuple[float, ...] | None:
    """Unpack a little-endian float32 vector blob and L2-normalize it."""
    if not blob or len(blob) % 4:
        return None
    vals = struct.unpack(f"<{len(blob) // 4}f", blob)
    norm_sq = math.sumprod(vals, vals)
    if not 0.0 < norm_sq < math.inf:  # also rejects the NaN of a damaged vector
        return None
    if abs(norm_sq - 1.0) <= 1e-5:
        return vals
    inv_norm = 1.0 / math.sqrt(norm_sq)
    return tuple(v * inv_norm for v in vals)


class MemoryStore:
    """SQLite-backed vector store for filing-history examples.

    Read paths (:meth:`search`, :meth:`count`, :meth:`remove` on a missing
    database) never create files. Write paths create the database on demand.
    All methods fail open and never raise, except that methods with a
    ``raise_errors`` argument pass storage errors on when a user asked for the
    action. Scans parked in *review_folder* are not learned.
    """

    def __init__(
        self, db_path: Path | str, review_folder: str = REVIEW_NEEDED_DIR
    ) -> None:
        self.db_path = Path(db_path)
        self.review_folder = review_folder

    def _invalidate_cache(self) -> None:
        key = str(self.db_path)
        _CANDIDATE_CACHE.pop(key, None)
        for entry in list(_SCHEMA_READY):
            if entry[0] == key:
                _SCHEMA_READY.discard(entry)

    def _init_schema(
        self, conn: sqlite3.Connection, busy_timeout_ms: int = 5000
    ) -> None:
        # quick_check does not see damage inside a text. By default one unreadable
        # text makes every query fail that reads its row.
        conn.text_factory = lambda raw: raw.decode("utf-8", "replace")
        conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)};")
        conn.execute("PRAGMA synchronous=NORMAL;")
        try:
            st = self.db_path.stat()
            schema_key = (str(self.db_path), st.st_dev, st.st_ino)
        except OSError:
            schema_key = None
        # The version shows whether the file is still the known one: another process
        # may have cleared it, and a new file can get the old inode number.
        (version,) = conn.execute("PRAGMA user_version").fetchone()
        if schema_key in _SCHEMA_READY and version >= _VECTOR_VERSION:
            return
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(_EXAMPLES_DDL)
        conn.execute(_METADATA_DDL)
        if version < _VECTOR_VERSION:
            # Vectors written by older versions do not match the current ones. They
            # are computed before the write lock is taken: an undo or a filing in
            # another process waits only for MEMORY_WRITE_TIMEOUT_S.
            rows = conn.execute(
                "SELECT sha256, folder, summary, document_type FROM examples"
            ).fetchall()
            vectors = []
            for sha, folder, summary, doc_type in rows:
                text = _record_text(
                    {
                        "summary": summary,
                        "document_type": doc_type,
                        "destination_folder": folder,
                    }
                )
                vectors.append((vectorize_text(text), sha))
            conn.execute("BEGIN IMMEDIATE")
            # Another process may have done this and changed rows in the meantime.
            (version,) = conn.execute("PRAGMA user_version").fetchone()
            if version < _VECTOR_VERSION:
                conn.executemany(
                    "UPDATE examples SET vector = ? WHERE sha256 = ?", vectors
                )
                conn.execute(f"PRAGMA user_version = {_VECTOR_VERSION}")
            conn.commit()
        if schema_key is None:
            try:
                st = self.db_path.stat()
                schema_key = (str(self.db_path), st.st_dev, st.st_ino)
            except OSError:
                schema_key = None
        if schema_key is not None:
            if len(_SCHEMA_READY) >= 32:
                _SCHEMA_READY.clear()
            _SCHEMA_READY.add(schema_key)

    def _remove_db_files(self) -> bool:
        self._invalidate_cache()
        targets = [Path(str(self.db_path) + suffix) for suffix in ("", "-wal", "-shm")]
        existed = any(target.exists() for target in targets)
        for target in targets:
            target.unlink(missing_ok=True)
        return existed

    def _connect(self, timeout: float = 5.0) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        busy_timeout_ms = max(0, int(timeout * 1000))
        conn = sqlite3.connect(str(self.db_path), timeout=timeout)
        try:
            self._init_schema(conn, busy_timeout_ms)
        except sqlite3.OperationalError:
            # Transient lock/IO error (e.g. "database is locked"): never treat
            # it as corruption or destroy a live store. Fail open at the caller.
            conn.close()
            raise
        except sqlite3.DatabaseError:
            # Corrupt/unreadable file: start over rather than failing forever.
            conn.close()
            self._remove_db_files()
            conn = sqlite3.connect(str(self.db_path), timeout=timeout)
            self._init_schema(conn, busy_timeout_ms)
        return conn

    def index_record(self, record: dict[str, Any]) -> bool:
        """Upsert a filing-history record; False when ineligible or on error."""
        row = _build_row(record, self.review_folder)
        if row is None:
            return False
        try:
            with (
                closing(self._connect(MEMORY_WRITE_TIMEOUT_S)) as conn,
                conn,
            ):
                conn.execute(
                    "INSERT OR REPLACE INTO examples "
                    "(sha256, folder, summary, document_type, status,"
                    " timestamp, vector, dim) VALUES (?,?,?,?,?,?,?,?)",
                    row,
                )
            self._invalidate_cache()
            return True
        except (sqlite3.Error, OSError, ValueError) as e:
            logger.warning("RAG memory index failed: %s", e)
            return False

    def remove(
        self, sha256: str, *, forget: bool = False, raise_errors: bool = False
    ) -> bool:
        """Delete the vector for *sha256*; False when absent or on error.

        *forget* is for a user who wants the example gone: a later scan then does not
        read it from the history again.
        """
        sha = str(sha256 or "").strip()
        if not sha or not self.db_path.exists():
            return False
        try:
            with (
                closing(self._connect(MEMORY_WRITE_TIMEOUT_S)) as conn,
                conn,
            ):
                cursor = conn.execute("DELETE FROM examples WHERE sha256 = ?", (sha,))
                removed = cursor.rowcount > 0
                if forget:
                    self._mark_history_read(conn)
            if removed:
                self._invalidate_cache()
            return removed
        except (sqlite3.Error, OSError, ValueError) as e:
            logger.warning("RAG memory remove failed: %s", e)
            if raise_errors:
                raise
            return False

    def count(self) -> int:
        """Return the number of indexed examples (0 when unavailable).

        Also checks the file. A damaged store is deleted, so that the scan that
        asks for the count learns the history again.
        """
        if not self.db_path.exists():
            return 0
        try:
            with closing(self._connect()) as conn:
                (check,) = conn.execute("PRAGMA quick_check(1)").fetchone()
                if check != "ok":
                    raise sqlite3.DatabaseError(check)
                (total,) = conn.execute("SELECT COUNT(*) FROM examples").fetchone()
                return int(total)
        except (sqlite3.Error, OSError, ValueError) as e:
            logger.warning("RAG memory count failed: %s", e)
            if type(e) is sqlite3.DatabaseError:
                # Damaged, not merely locked (OperationalError is a subclass).
                self.clear()
            return 0

    def search(
        self,
        query_text: str,
        *,
        k: int = MAX_MEMORY_EXAMPLES,
        min_similarity: float = MEMORY_MIN_SIMILARITY,
        taxonomy: list[str] | None = None,
    ) -> list[MemoryExample]:
        """Return up to *k* neighbours of *query_text* above *min_similarity*.

        When *taxonomy* is supplied, examples whose folder is stale (renamed
        or deleted) or unsafe are dropped before prompt construction so they
        can never steer the model toward hallucinated folders.
        """
        query = str(query_text or "").strip()
        if not query or k <= 0 or not self.db_path.exists():
            return []
        allowed: set[str] | None = None
        if taxonomy is not None:
            allowed = {folder_key(item) for item in taxonomy}
        query_blob = vectorize_text(query)
        q_vec = _unpack_normalized(query_blob)
        if q_vec is None:
            return []

        cache_key = str(self.db_path)
        sig = _db_stat_signature(self.db_path)
        cached_entry = _CANDIDATE_CACHE.get(cache_key) if sig is not None else None
        if cached_entry is not None and cached_entry[0] == sig:
            candidates = cached_entry[1]
        else:
            try:
                with closing(self._connect()) as conn:
                    rows = conn.execute(
                        "SELECT sha256, folder, summary, vector FROM examples"
                        " ORDER BY rowid DESC LIMIT ?",
                        (MEMORY_SEARCH_CANDIDATE_LIMIT,),
                    ).fetchall()
            except (sqlite3.Error, OSError, ValueError) as e:
                logger.warning("RAG memory search failed: %s", e)
                return []
            packed: list[tuple[str, str, str, tuple[float, ...]]] = []
            for sha, folder, summary, blob in rows:
                vec = _unpack_normalized(blob) if isinstance(blob, bytes) else None
                if vec is None:
                    continue
                packed.append(
                    (str(sha or ""), str(folder or ""), str(summary or ""), vec)
                )
            candidates = tuple(packed)
            # Keep the rows only if nobody wrote since they were read; an undo in
            # that moment would otherwise stay invisible until the next write.
            if sig is not None and _db_stat_signature(self.db_path) == sig:
                if len(_CANDIDATE_CACHE) >= 8:
                    _CANDIDATE_CACHE.clear()
                _CANDIDATE_CACHE[cache_key] = (sig, candidates)

        q_len = len(q_vec)
        sumprod = math.sumprod
        scored: list[MemoryExample] = []
        for sha, folder_str, summary, vec in candidates:
            if allowed is not None and (
                not relative_folder_is_safe(folder_str)
                or folder_key(folder_str) not in allowed
            ):
                continue
            if len(vec) != q_len:
                continue
            similarity = max(-1.0, min(1.0, sumprod(q_vec, vec)))
            if similarity < min_similarity:
                continue
            scored.append(
                MemoryExample(
                    folder=folder_str,
                    summary=summary,
                    similarity=similarity,
                    sha256=sha,
                )
            )
        scored.sort(key=lambda example: example.similarity, reverse=True)
        return scored[:k]

    def move_folder(self, old: str, new: str) -> int:
        """Give the examples of the folder *old* to *new*; return their number.

        One transaction for all rows and a short wait for a busy database: the caller
        holds the operations lock, and every commit waits for the disk. Fail-open on
        any storage error.
        """
        old_key, target = folder_key(old), normalize_relative_folder(new)
        if not old_key or not target or not self.db_path.exists():
            return 0
        try:
            with closing(self._connect(MEMORY_WRITE_TIMEOUT_S)) as conn, conn:
                rows = conn.execute(
                    "SELECT sha256, folder, summary, document_type FROM examples"
                ).fetchall()
                moved = []
                for sha, folder, summary, doc_type in rows:
                    if folder_key(str(folder or "")) != old_key:
                        continue
                    text = _record_text(
                        {
                            "summary": summary,
                            "document_type": doc_type,
                            "destination_folder": target,
                        }
                    )
                    moved.append((target, vectorize_text(text), sha))
                conn.executemany(
                    "UPDATE examples SET folder = ?, vector = ? WHERE sha256 = ?",
                    moved,
                )
            self._invalidate_cache()
            return len(moved)
        except (sqlite3.Error, OSError, ValueError) as e:
            logger.warning("RAG memory move failed: %s", e)
            return 0

    def list_examples(
        self, limit: int = 50, *, raise_errors: bool = False
    ) -> list[dict[str, Any]]:
        """Return the most recent indexed examples, newest first.

        Read-only: returns ``[]`` when the database is missing and never
        creates files. Storage errors are logged and return ``[]``, or are
        raised with *raise_errors*.
        """
        if not self.db_path.exists():
            return []
        try:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    "SELECT sha256, folder, summary, document_type, status,"
                    " timestamp FROM examples ORDER BY rowid DESC LIMIT ?",
                    (max(0, int(limit)),),
                ).fetchall()
        except (sqlite3.Error, OSError, ValueError) as e:
            logger.warning("RAG memory list failed: %s", e)
            if raise_errors:
                raise
            return []
        return [
            {
                "sha256": str(sha or ""),
                "folder": str(folder or ""),
                "summary": str(summary or ""),
                "document_type": str(doc_type or ""),
                "status": str(status or ""),
                "timestamp": str(timestamp or ""),
            }
            for sha, folder, summary, doc_type, status, timestamp in rows
        ]

    def forget_folder(self, folder: str, *, raise_errors: bool = False) -> int:
        """Delete indexed examples for *folder*, in every spelling of its name.

        Returns the number of rows removed, or 0 when the store is missing
        or nothing matched. Storage errors are logged and return 0, or are
        raised with *raise_errors*.
        """
        wanted = folder_key(str(folder or ""))
        if not wanted or not self.db_path.exists():
            return 0
        # Stored folders keep their name on disk, and SQLite's built-in LOWER() is
        # ASCII-only, so the names are compared here and not in SQL.
        try:
            with closing(self._connect(MEMORY_WRITE_TIMEOUT_S)) as conn, conn:
                rows = conn.execute("SELECT DISTINCT folder FROM examples").fetchall()
                targets = [
                    str(row[0] or "")
                    for row in rows
                    if folder_key(str(row[0] or "")) == wanted
                ]
                if not targets:
                    return 0
                placeholders = ",".join("?" for _ in targets)
                cursor = conn.execute(
                    f"DELETE FROM examples WHERE folder IN ({placeholders})",
                    targets,
                )
                removed = int(cursor.rowcount or 0)
                self._mark_history_read(conn)
            if removed:
                self._invalidate_cache()
            return removed
        except (sqlite3.Error, OSError, ValueError) as e:
            logger.warning("RAG memory forget failed: %s", e)
            if raise_errors:
                raise
            return 0

    def clear(self, *, raise_errors: bool = False) -> bool:
        """Delete the vector store files; True when anything was removed.

        Storage errors are logged and return False, or are raised with
        *raise_errors*.
        """
        try:
            return self._remove_db_files()
        except OSError as e:
            logger.warning("RAG memory clear failed: %s", e)
            if raise_errors:
                raise
            return False

    @staticmethod
    def _mark_history_read(conn: sqlite3.Connection) -> None:
        """Keep a store that the user has emptied from learning the history again."""
        conn.execute(
            "INSERT OR IGNORE INTO metadata (key, value) VALUES (?, '0')",
            (_BACKFILL_META_KEY,),
        )

    def needs_backfill(self) -> bool:
        """Return True while the history was never read into this store.

        A storage error counts as False: a store that is only locked must not be
        filled again.
        """
        if not self.db_path.exists():
            return True
        try:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT 1 FROM metadata WHERE key = ?", (_BACKFILL_META_KEY,)
                ).fetchone()
                return row is None
        except (sqlite3.Error, OSError, ValueError) as e:
            logger.warning("RAG memory state check failed: %s", e)
            return False

    def _get_meta(self, key: str) -> str | None:
        try:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT value FROM metadata WHERE key = ?", (key,)
                ).fetchone()
                return str(row[0]) if row else None
        except sqlite3.Error, OSError, ValueError:
            return None

    def _fold_history(self, lines: Iterable[str], latest: dict[str, tuple]) -> None:
        """Apply history *lines*, oldest first, to the rows in *latest*.

        Latest-status-wins: a later UNDONE row must suppress the earlier
        SUCCESS/COLLISION_RENAMED/REVIEWED row for the same sha so an undone
        mis-filing is never resurrected by a subsequent backfill.
        """
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            sha = str(record.get("sha256") or "").strip()
            if str(record.get("status") or "") == STATUS_UNDONE:
                latest.pop(sha, None)
                continue
            row = _build_row(record, self.review_folder)
            if row is not None:
                latest[sha] = row

    def backfill_from_history(
        self,
        jsonl_path: Path | str,
        *,
        limit: int = MEMORY_BACKFILL_LIMIT,
        replace: bool = False,
        raise_errors: bool = False,
    ) -> int:
        """Index eligible history rows once; returns the rows upserted.

        Idempotent via ``INSERT OR REPLACE`` plus a history-size watermark, so
        concurrent first-run callers cannot double-index. Only the most recent
        *limit* filing and undo lines are processed to bound worker blocking;
        other lines (OCR backfills, duplicates, failures) do not count.

        With *replace* the watermark is ignored and the old examples are deleted in
        the transaction that writes the new ones, so any failure keeps them. A
        history without a single filing or undo line keeps them too. Storage errors
        are logged and return 0, or are raised with *raise_errors*; a missing
        history is no error.
        """
        path = Path(jsonl_path)
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return 0
        except OSError as e:
            logger.warning("RAG memory backfill read failed: %s", e)
            if raise_errors:
                raise
            return 0
        if not replace and self._get_meta(_BACKFILL_META_KEY) == str(size):
            return 0
        if limit <= 0:
            return 0
        wanted = (*_INDEXABLE_STATUSES, STATUS_UNDONE)
        try:
            # Bounded EOF tail: avoids reading megabytes of earlier history.
            relevant = (
                line
                for line in iter_lines_reversed(path)
                if any(status in line for status in wanted)
            )
            lines = list(itertools.islice(relevant, limit))[::-1]
        except (OSError, UnicodeError) as e:
            logger.warning("RAG memory backfill read failed: %s", e)
            if raise_errors:
                raise
            return 0
        if replace and not lines:
            return 0
        latest: dict[str, tuple] = {}
        self._fold_history(lines, latest)
        try:
            with closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                current_size = path.stat().st_size
                if current_size > size:
                    # A filing, undo or review finished while the vectors were
                    # computed. All of them append to the history before they touch
                    # the store, so its new lines win; a later one waits for this
                    # transaction and then corrects the store itself.
                    with open(path, "rb") as f:
                        f.seek(size)
                        tail = f.read().decode("utf-8", "replace")
                    self._fold_history(tail.split("\n"), latest)
                    size = current_size
                if replace:
                    conn.execute("DELETE FROM examples")
                rows = list(latest.values())
                conn.executemany(
                    "INSERT OR REPLACE INTO examples "
                    "(sha256, folder, summary, document_type, status,"
                    " timestamp, vector, dim) VALUES (?,?,?,?,?,?,?,?)",
                    rows,
                )
                conn.execute(
                    "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
                    (_BACKFILL_META_KEY, str(size)),
                )
            self._invalidate_cache()
            return len(rows)
        except (sqlite3.Error, OSError, ValueError) as e:
            logger.warning("RAG memory backfill write failed: %s", e)
            if raise_errors:
                raise
            return 0


@apply_configuration(**PDF_DECODE_LIMITS)
def _extract_pdf_text(
    pdf_path: Path, max_chars: int, *, reader: PdfReader | None = None
) -> str:
    """Return whitespace-collapsed text from *pdf_path* ("" when unavailable)."""
    if max_chars <= 0:
        return ""
    try:
        if reader is None:
            data = Path(pdf_path).read_bytes()
            reader = PdfReader(io.BytesIO(data))
        parts: list[str] = []
        collected = 0
        for page in reader.pages:
            try:
                page_text = " ".join((page.extract_text() or "").split())
            except (
                PyPdfError,
                PyPdfDeprecationError,
                OSError,
                ValueError,
                TypeError,
                KeyError,
            ):
                page_text = ""
            if page_text:
                parts.append(page_text)
                collected += len(page_text) + 1
                if collected >= max_chars:
                    break
    except (
        PyPdfError,
        PyPdfDeprecationError,
        OSError,
        ValueError,
        NotImplementedError,
        KeyError,
    ):
        return ""
    return " ".join(parts)[:max_chars]


def _ocr_skim_text(pdf_path: Path, language: str, max_chars: int) -> str:
    """OCR the first pages into a throwaway sibling copy and return their text."""
    tmp_copy = pdf_path.parent / f".queryskim_{uuid.uuid4().hex}.pdf"
    try:
        ocr_pdf_inplace(pdf_path, language=language, output_path=tmp_copy, max_pages=2)
        return _extract_pdf_text(tmp_copy, max_chars)
    except OcrError, OSError, ValueError:
        return ""
    finally:
        with suppress(OSError):
            tmp_copy.unlink(missing_ok=True)


def build_retrieval_query(
    pdf_path: Path | str,
    original_filename: str | Path | None = "",
    *,
    ocr_language: str = DEFAULT_OCR_LANGUAGE,
    allow_ocr_skim: bool = True,
    max_chars: int = MEMORY_QUERY_MAX_CHARS,
    reader: PdfReader | None = None,
) -> str:
    """Build the retrieval query for a staged PDF.

    Prefers embedded text; when the PDF is image-only, runs a local OCR skim
    over a throwaway copy (never mutating the staging file); otherwise falls
    back to the original filename. The staging filename itself (a UUID name)
    is never included.
    """
    name_part = ""
    if original_filename:
        name_part = Path(original_filename).stem.strip()
    target = Path(pdf_path)
    text = _extract_pdf_text(target, max_chars, reader=reader)
    if len(text) < MEMORY_MIN_QUERY_CHARS and allow_ocr_skim and has_ocr_support():
        skimmed = _ocr_skim_text(target, ocr_language, max_chars)
        if len(skimmed) > len(text):
            text = skimmed
    query = " ".join(part for part in (name_part, text) if part).strip()
    return " ".join(query.split())[:max_chars]


def format_examples_for_prompt(examples: list[MemoryExample] | None) -> str:
    """Render retrieved neighbours as a bounded few-shot prompt block."""
    items = list(examples or [])[:MAX_MEMORY_EXAMPLES]
    lines = []
    for example in items:
        folder = " ".join(str(getattr(example, "folder", "") or "").split())
        if not folder:
            continue
        summary = " ".join(str(getattr(example, "summary", "") or "").split())
        summary = summary[:MEMORY_EXAMPLE_SUMMARY_CHARS]
        try:
            similarity = float(getattr(example, "similarity", 0.0))
        except TypeError, ValueError:
            similarity = 0.0
        lines.append(f"- Past similar: '{summary}' -> {folder} ({similarity:.2f})")
    if not lines:
        return ""
    return (
        "PAST SIMILAR FILINGS (your own history — strong signal, but choose"
        " only from AVAILABLE DESTINATION FOLDERS above):\n" + "\n".join(lines)
    )


def compute_folder_thresholds(
    jsonl_path: Path | str,
    *,
    base: float = MIN_CONFIDENCE_THRESHOLD,
    step: float = CALIBRATION_STEP,
    cap: float = MAX_CONFIDENCE_THRESHOLD,
    review_folder: str = REVIEW_NEEDED_DIR,
) -> dict[str, float]:
    """Derive per-folder confidence thresholds from correction history.

    ``UNDONE`` penalizes the folder it was wrongly filed into, unless it takes
    back a review filing, whose folder the user chose and not the model;
    ``REVIEWED`` penalizes the mistaken ``suggested_folder`` (never the
    human-corrected destination). Legacy rows without a suggestion are
    ignored, never counted as corrections. All spellings of one folder count
    together, under the first one seen; *review_folder* has no bar.
    """
    counts: dict[str, int] = {}
    # Path and digest: the path alone can name another document later.
    review_filings: set[tuple[str, str]] = set()

    names: dict[str, str] = {}
    try:
        with open(jsonl_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    continue
                if STATUS_UNDONE not in stripped and STATUS_REVIEWED not in stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                status = str(record.get("status") or "")
                filed_path = str(record.get("destination_path") or "")
                filing = (filed_path, str(record.get("sha256") or ""))
                folder = ""
                if status == STATUS_UNDONE:
                    if filing in review_filings:
                        review_filings.remove(filing)
                        continue
                    folder = str(record.get("destination_folder") or "")
                elif status == STATUS_REVIEWED:
                    if filed_path:
                        review_filings.add(filing)
                    suggested = str(record.get("suggested_folder") or "")
                    destination = str(record.get("destination_folder") or "")
                    if not suggested or not destination:
                        continue
                    if folder_key(suggested) == folder_key(destination):
                        continue
                    folder = suggested
                else:
                    continue
                key = folder_key(folder)
                if not key or is_review_folder(folder, review_folder):
                    continue
                names.setdefault(key, normalize_relative_folder(folder))
                counts[key] = counts.get(key, 0) + 1
    except OSError, UnicodeError:
        return {}
    return {names[key]: min(cap, base + step * total) for key, total in counts.items()}


#: In-process cache of derived thresholds: path -> ((size, mtime_ns, review folder), bars).
_THRESHOLDS_CACHE: dict[str, tuple[tuple[int, int, str], dict[str, float]]] = {}


def clear_folder_thresholds_cache() -> None:
    """Drop the derived-threshold cache (used by tests and config reloads)."""
    _THRESHOLDS_CACHE.clear()


def compute_folder_thresholds_cached(
    jsonl_path: Path | str, review_folder: str = REVIEW_NEEDED_DIR
) -> dict[str, float]:
    """Return :func:`compute_folder_thresholds` memoized on file identity.

    ``history.jsonl`` is append-only, so ``(size, mtime_ns)`` uniquely
    identifies its contents; unchanged history never re-parses on the hot path.
    """
    path = Path(jsonl_path)
    try:
        stat = path.stat()
    except OSError:
        return {}
    identity = (stat.st_size, stat.st_mtime_ns, review_folder)
    key = str(path)
    cached = _THRESHOLDS_CACHE.get(key)
    if cached is not None and cached[0] == identity:
        return dict(cached[1])
    result = compute_folder_thresholds(path, review_folder=review_folder)
    _THRESHOLDS_CACHE[key] = (identity, dict(result))
    return result


def propose_hint_keywords(summary: str | None, *, max_keywords: int = 3) -> list[str]:
    """Propose (never persist) distinctive hint keywords for a summary.

    Failure-boilerplate summaries (``FAILED``/``DUPLICATE``/fallback) yield
    no proposal so junk can never steer future prompts.
    """
    text = " ".join(str(summary or "").split()).lower()
    if not text or _is_boilerplate_summary(text):
        return []
    keywords: list[str] = []
    for token in _TOKEN_RE.findall(text):
        if (
            len(token) < 4
            or token in _HINT_STOPWORDS
            or token in _GENERIC_HINT_TERMS
            or token in keywords
        ):
            continue
        keywords.append(token)
        if len(keywords) >= max_keywords:
            break
    return keywords


_PLACEHOLDER_TITLE_RE = re.compile(
    r"(scanned document|failed scan classification)( \d+)?"
)


def default_hint(
    description: str, summary: str | None, *, status: str = "", edited: bool = False
) -> str:
    """Return the keyword hint to offer in review; empty when there is none."""
    title = " ".join(str(description or "").replace("_", " ").split()).lower()
    if re.match(r"blank\b", title):
        return ""
    unedited_failure = status == "FAILED" and not edited
    if not title or unedited_failure or _PLACEHOLDER_TITLE_RE.fullmatch(title):
        return " ".join(propose_hint_keywords(summary))
    return title


def rebuild_memory(
    db_path: Path | str,
    jsonl_path: Path | str,
    lock_path: Path | str,
    *,
    limit: int = MEMORY_BACKFILL_LIMIT,
    review_folder: str = REVIEW_NEEDED_DIR,
    raise_errors: bool = False,
) -> int:
    """Replace all examples by those in the history; return rows indexed.

    Holds the dedicated ``index.lock`` (never ``operations.lock``). The old
    examples stay when the history is missing or the rebuild fails; failures are
    logged and return 0, or are raised with *raise_errors*.
    """
    try:
        with interprocess_file_lock(Path(lock_path)):
            store = MemoryStore(db_path, review_folder)
            try:
                return store.backfill_from_history(
                    jsonl_path, limit=limit, replace=True, raise_errors=True
                )
            except sqlite3.DatabaseError as e:
                if type(e) is not sqlite3.DatabaseError:
                    raise
                # The file itself is damaged: only then start from nothing.
                store.clear(raise_errors=True)
                return store.backfill_from_history(
                    jsonl_path, limit=limit, replace=True, raise_errors=True
                )
    except Exception as e:  # noqa: BLE001 - rebuild never breaks callers
        logger.warning("RAG memory rebuild failed: %s", e)
        if raise_errors:
            raise
        return 0


def memory_summary(
    db_path: Path | str,
    jsonl_path: Path | str,
    review_folder: str = REVIEW_NEEDED_DIR,
) -> dict[str, Any]:
    """Return a best-effort filing-memory overview for stats/tray/CLI surfaces.

    Read paths never create the database: a missing store yields a zeroed
    summary. Never raises.
    """
    db = Path(db_path)
    zeroed: dict[str, Any] = {
        "examples": 0,
        "calibrated_folders": {},
        "last_learned": None,
        "db_path": str(db),
    }
    try:
        store = MemoryStore(db)
        examples = store.count()
        last_learned: str | None = None
        if db.exists():
            try:
                with closing(store._connect()) as conn:
                    row = conn.execute("SELECT MAX(timestamp) FROM examples").fetchone()
                    candidate = str((row or [None])[0] or "").strip()
                    last_learned = candidate or None
            except (sqlite3.Error, OSError, ValueError) as e:
                logger.warning("RAG memory summary timestamp failed: %s", e)
                last_learned = None
        try:
            calibrated = compute_folder_thresholds_cached(jsonl_path, review_folder)
        except Exception as e:  # noqa: BLE001 - thresholds are best-effort
            logger.warning("RAG memory summary thresholds failed: %s", e)
            calibrated = {}
        return {
            "examples": int(examples),
            "calibrated_folders": dict(calibrated),
            "last_learned": last_learned,
            "db_path": str(db),
        }
    except Exception as e:  # noqa: BLE001 - summary never breaks callers
        logger.warning("RAG memory summary failed: %s", e)
        return zeroed
