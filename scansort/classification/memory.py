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
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pypdf import PdfReader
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
    STATUS_COLLISION_RENAMED,
    STATUS_REVIEWED,
    STATUS_SUCCESS,
    STATUS_UNDONE,
)
from scansort.core.fs import (
    interprocess_file_lock,
    iter_lines_reversed,
    normalize_relative_folder,
    relative_folder_is_safe,
)
from scansort.document.ocr import OcrError, has_ocr_support, ocr_pdf_inplace

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[a-z0-9]+")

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
    """Return word tokens plus character 3-grams for longer words."""
    words = _TOKEN_RE.findall(text.lower())
    grams = [
        word[i : i + 3]
        for word in words
        if len(word) >= 5
        for i in range(len(word) - 2)
    ]
    return words + grams


def vectorize_text(text: str, dim: int = MEMORY_VECTOR_DIM) -> bytes:
    """Embed *text* as a deterministic L2-normalized float32 blob.

    Uses the hashing trick (``blake2b`` bucket + sign) so no vocabulary or
    model download is required. The empty string maps to the zero vector.
    """
    counts: dict[int, float] = {}
    for token in _tokens(text or ""):
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        bucket = int.from_bytes(digest, "little") % dim
        sign = 1.0 if digest[0] & 1 else -1.0
        counts[bucket] = counts.get(bucket, 0.0) + sign
    values = [0.0] * dim
    for bucket, weight in counts.items():
        values[bucket] = weight
    norm = math.sqrt(sum(value * value for value in values))
    if norm > 0.0:
        values = [value / norm for value in values]
    return struct.pack(f"<{dim}f", *values)


def cosine_similarity(vec_a: bytes, vec_b: bytes) -> float:
    """Return the cosine similarity of two blobs from :func:`vectorize_text`."""
    if not vec_a or len(vec_a) != len(vec_b) or len(vec_a) % 4:
        return 0.0
    # Lengths are equal non-zero multiples of 4 here, so unpack cannot fail.
    fmt = f"<{len(vec_a) // 4}f"
    values_a = struct.unpack(fmt, bytes(vec_a))
    values_b = struct.unpack(fmt, bytes(vec_b))
    norm_sq_a = math.sumprod(values_a, values_a)
    norm_sq_b = math.sumprod(values_b, values_b)
    if norm_sq_a == 0.0 or norm_sq_b == 0.0:
        return 0.0
    dot = math.sumprod(values_a, values_b)
    return max(-1.0, min(1.0, dot / math.sqrt(norm_sq_a * norm_sq_b)))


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


def _build_row(record: dict[str, Any]) -> tuple | None:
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
    summary = str(record.get("summary") or "")
    if _is_boilerplate_summary(summary):
        # Failure/fallback boilerplate must never seed retrieval examples.
        return None
    doc_type = str(record.get("document_type") or "")
    timestamp = str(record.get("timestamp") or "")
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
    if norm_sq <= 0.0:
        return None
    if abs(norm_sq - 1.0) <= 1e-5:
        return vals
    inv_norm = 1.0 / math.sqrt(norm_sq)
    return tuple(v * inv_norm for v in vals)


class MemoryStore:
    """SQLite-backed vector store for filing-history examples.

    Read paths (:meth:`search`, :meth:`count`, :meth:`remove` on a missing
    database) never create files. Write paths create the database on demand.
    All methods fail open and never raise.
    """

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    def _invalidate_cache(self) -> None:
        key = str(self.db_path)
        _CANDIDATE_CACHE.pop(key, None)
        for entry in list(_SCHEMA_READY):
            if entry[0] == key:
                _SCHEMA_READY.discard(entry)

    def _init_schema(
        self, conn: sqlite3.Connection, busy_timeout_ms: int = 5000
    ) -> None:
        conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)};")
        conn.execute("PRAGMA synchronous=NORMAL;")
        try:
            st = self.db_path.stat()
            schema_key = (str(self.db_path), st.st_dev, st.st_ino)
        except OSError:
            schema_key = None
        if schema_key is not None and schema_key in _SCHEMA_READY:
            return
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(_EXAMPLES_DDL)
        conn.execute(_METADATA_DDL)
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
        row = _build_row(record)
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

    def remove(self, sha256: str) -> bool:
        """Delete the vector for *sha256*; False when absent or on error."""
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
            if removed:
                self._invalidate_cache()
            return removed
        except (sqlite3.Error, OSError, ValueError) as e:
            logger.warning("RAG memory remove failed: %s", e)
            return False

    def count(self) -> int:
        """Return the number of indexed examples (0 when unavailable)."""
        if not self.db_path.exists():
            return 0
        try:
            with closing(self._connect()) as conn:
                (total,) = conn.execute("SELECT COUNT(*) FROM examples").fetchone()
                return int(total)
        except (sqlite3.Error, OSError, ValueError) as e:
            logger.warning("RAG memory count failed: %s", e)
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
            allowed = {normalize_relative_folder(item).lower() for item in taxonomy}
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
                vec = _unpack_normalized(bytes(blob or b""))
                if vec is None:
                    continue
                packed.append(
                    (str(sha or ""), str(folder or ""), str(summary or ""), vec)
                )
            candidates = tuple(packed)
            new_sig = _db_stat_signature(self.db_path)
            if new_sig is not None:
                if len(_CANDIDATE_CACHE) >= 8:
                    _CANDIDATE_CACHE.clear()
                _CANDIDATE_CACHE[cache_key] = (new_sig, candidates)

        q_len = len(q_vec)
        sumprod = math.sumprod
        scored: list[MemoryExample] = []
        for sha, folder_str, summary, vec in candidates:
            if allowed is not None and (
                not relative_folder_is_safe(folder_str)
                or normalize_relative_folder(folder_str).lower() not in allowed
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

    def list_examples(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return the most recent indexed examples, newest first.

        Read-only: returns ``[]`` when the database is missing and never
        creates files. Fail-open on any storage error.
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

    def forget_folder(self, folder: str) -> int:
        """Delete indexed examples for *folder* (case-insensitive).

        Returns the number of rows removed, or 0 when the store is missing
        or nothing matched. Fail-open on any storage error.
        """
        normalized = normalize_relative_folder(str(folder or ""))
        if not normalized or not self.db_path.exists():
            return 0
        # SQLite's built-in LOWER() is ASCII-only while stored folders preserve
        # case, so match with Python's Unicode-aware casefold() on fetched values
        # (a Python-lowercased parameter compared to LOWER(folder) would never
        # match non-ASCII uppercase names such as "Öl/Rechnungen").
        wanted = normalized.casefold()
        try:
            with closing(self._connect(MEMORY_WRITE_TIMEOUT_S)) as conn, conn:
                rows = conn.execute("SELECT DISTINCT folder FROM examples").fetchall()
                targets = [
                    str(row[0] or "")
                    for row in rows
                    if normalize_relative_folder(str(row[0] or "")).casefold() == wanted
                ]
                if not targets:
                    return 0
                placeholders = ",".join("?" for _ in targets)
                cursor = conn.execute(
                    f"DELETE FROM examples WHERE folder IN ({placeholders})",
                    targets,
                )
                removed = int(cursor.rowcount or 0)
            if removed:
                self._invalidate_cache()
            return removed
        except (sqlite3.Error, OSError, ValueError) as e:
            logger.warning("RAG memory forget failed: %s", e)
            return 0

    def clear(self) -> bool:
        """Delete the vector store files; True when anything was removed.

        Fail-open: storage errors are logged and return False, never raise.
        """
        try:
            return self._remove_db_files()
        except OSError as e:
            logger.warning("RAG memory clear failed: %s", e)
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

    def backfill_from_history(
        self, jsonl_path: Path | str, *, limit: int = MEMORY_BACKFILL_LIMIT
    ) -> int:
        """Index eligible history rows once; returns the rows upserted.

        Idempotent via ``INSERT OR REPLACE`` plus a history-size watermark, so
        concurrent first-run callers cannot double-index. Only the most recent
        *limit* lines are processed to bound worker blocking.
        """
        try:
            size = Path(jsonl_path).stat().st_size
        except OSError:
            return 0
        if self._get_meta(_BACKFILL_META_KEY) == str(size):
            return 0
        if limit <= 0:
            return 0
        try:
            # Bounded EOF tail: avoids reading megabytes of earlier history.
            recent_lines = list(
                itertools.islice(iter_lines_reversed(Path(jsonl_path)), limit)
            )
            lines = list(reversed(recent_lines))
        except (OSError, UnicodeError) as e:
            logger.warning("RAG memory backfill read failed: %s", e)
            return 0
        # Latest-status-wins: a later UNDONE row must suppress the earlier
        # SUCCESS/COLLISION_RENAMED/REVIEWED row for the same sha so an undone
        # mis-filing is never resurrected by a subsequent backfill.
        latest: dict[str, tuple] = {}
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
            row = _build_row(record)
            if row is not None:
                latest[sha] = row
        rows = list(latest.values())
        try:
            with closing(self._connect()) as conn, conn:
                if rows:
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
            return 0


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
    """OCR *pdf_path* into a throwaway sibling copy and return its text."""
    tmp_copy = pdf_path.parent / f".queryskim_{uuid.uuid4().hex}.pdf"
    try:
        ocr_pdf_inplace(pdf_path, language=language, output_path=tmp_copy)
        return _extract_pdf_text(tmp_copy, max_chars)
    except OcrError, OSError, ValueError:
        return ""
    finally:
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
) -> dict[str, float]:
    """Derive per-folder confidence thresholds from correction history.

    ``UNDONE`` penalizes the folder it was wrongly filed into;
    ``REVIEWED`` penalizes the mistaken ``suggested_folder`` (never the
    human-corrected destination). Legacy rows without a suggestion are
    ignored, never counted as corrections.
    """
    counts: dict[str, int] = {}
    try:
        with open(jsonl_path, encoding="utf-8") as f:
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
                folder = ""
                if status == STATUS_UNDONE:
                    folder = str(record.get("destination_folder") or "")
                elif status == STATUS_REVIEWED:
                    suggested = str(record.get("suggested_folder") or "")
                    destination = str(record.get("destination_folder") or "")
                    if not suggested or not destination:
                        continue
                    if normalize_relative_folder(suggested).lower() == (
                        normalize_relative_folder(destination).lower()
                    ):
                        continue
                    folder = suggested
                else:
                    continue
                key = normalize_relative_folder(folder)
                if not key:
                    continue
                counts[key] = counts.get(key, 0) + 1
    except OSError, UnicodeError:
        return {}
    return {name: min(cap, base + step * total) for name, total in counts.items()}


#: In-process cache of derived thresholds keyed by path -> (size, mtime_ns).
_THRESHOLDS_CACHE: dict[str, tuple[tuple[int, int], dict[str, float]]] = {}


def clear_folder_thresholds_cache() -> None:
    """Drop the derived-threshold cache (used by tests and config reloads)."""
    _THRESHOLDS_CACHE.clear()


def compute_folder_thresholds_cached(jsonl_path: Path | str) -> dict[str, float]:
    """Return :func:`compute_folder_thresholds` memoized on file identity.

    ``history.jsonl`` is append-only, so ``(size, mtime_ns)`` uniquely
    identifies its contents; unchanged history never re-parses on the hot path.
    """
    path = Path(jsonl_path)
    try:
        stat = path.stat()
    except OSError:
        return {}
    identity = (stat.st_size, stat.st_mtime_ns)
    key = str(path)
    cached = _THRESHOLDS_CACHE.get(key)
    if cached is not None and cached[0] == identity:
        return dict(cached[1])
    result = compute_folder_thresholds(path)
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


def rebuild_memory(
    db_path: Path | str,
    jsonl_path: Path | str,
    lock_path: Path | str,
    *,
    limit: int = MEMORY_BACKFILL_LIMIT,
) -> int:
    """Clear the store and re-index history; return rows indexed.

    Holds the dedicated ``index.lock`` (never ``operations.lock``).
    Best-effort: any failure is logged and returns 0, never raises.
    """
    try:
        with interprocess_file_lock(Path(lock_path)):
            store = MemoryStore(db_path)
            try:
                store.clear()
            except Exception as e:  # noqa: BLE001 - clear is best-effort
                logger.warning("RAG memory rebuild clear failed: %s", e)
            return store.backfill_from_history(jsonl_path, limit=limit)
    except Exception as e:  # noqa: BLE001 - rebuild never breaks callers
        logger.warning("RAG memory rebuild failed: %s", e)
        return 0


def memory_summary(db_path: Path | str, jsonl_path: Path | str) -> dict[str, Any]:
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
            calibrated = compute_folder_thresholds_cached(jsonl_path)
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
