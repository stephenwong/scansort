"""Offline taxonomy-health analyzer and guarded mutation engine for the folder taxonomy.

The "Taxonomy Doctor" inspects the discovered folder taxonomy alongside the
filing audit history and the review queue, then reports actionable findings:
near-duplicate folders, ghost folders (no recent filings), over-broad catch-all
folders, and recurring review themes that warrant a new subfolder.

Analysis is strictly read-only. Every filesystem mutation flows through
:func:`apply_doctor_action`, which re-validates containment under the documents
root and holds the shared ``operations.lock`` so a proposal can never create,
merge, or delete a directory outside the managed taxonomy.

Similarity is computed locally with the standard library only (token TF-IDF
cosine for document summaries, ``difflib`` ratio for folder names); no document
content or API credentials ever leave the machine for analysis.
"""

import difflib
import functools
import json
import logging
import math
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from scansort.classification.hints import add_folder_hint, move_folder_hints
from scansort.classification.models import sanitize_description
from scansort.classification.taxonomy import (
    find_existing_folder,
    folder_is_discoverable,
    scan_documents_folders,
)
from scansort.core.config import AppConfig, get_default_app_dir
from scansort.core.constants import (
    DEFAULT_MAX_FOLDER_DEPTH,
    DOCTOR_CLUSTER_MIN_SIZE,
    DOCTOR_CLUSTER_SIMILARITY,
    DOCTOR_GHOST_MONTHS,
    DOCTOR_NEARDUP_NAME_THRESHOLD,
    DOCTOR_NEARDUP_PROFILE_MIN_DOCS,
    DOCTOR_NEARDUP_PROFILE_THRESHOLD,
    DOCTOR_OVERBROAD_MIN_DOCS,
    DOCTOR_OVERBROAD_TYPES,
    DRY_RUN_REFUSAL,
    HINTS_FILENAME,
    HISTORY_CSV_NAME,
    HISTORY_JSONL_NAME,
    OPERATIONS_LOCK_FILENAME,
    REVIEW_NEEDED_DIR,
    STATUS_COLLISION_RENAMED,
    STATUS_DOCTOR_MERGED,
    STATUS_REVIEWED,
    STATUS_SUCCESS,
    STATUS_UNDONE,
)
from scansort.core.fs import (
    folder_key,
    interprocess_file_lock,
    is_review_folder,
    move_into,
    normalize_relative_folder,
    relative_folder_is_safe,
)
from scansort.logging.audit import AuditLogger

logger = logging.getLogger(__name__)

__all__ = [
    "ACTION_CREATE_FOLDER",
    "ACTION_DELETE_EMPTY",
    "ACTION_MERGE_INTO",
    "ACTION_NONE",
    "DoctorFinding",
    "DoctorReport",
    "KIND_GHOST_FOLDER",
    "KIND_NEAR_DUPLICATE",
    "KIND_OVERBROAD_FOLDER",
    "KIND_REVIEW_CLUSTER",
    "SEVERITY_HIGH",
    "SEVERITY_LOW",
    "SEVERITY_MEDIUM",
    "apply_doctor_action",
    "describe_doctor_action",
    "load_history_for_doctor",
    "render_doctor_report",
    "run_doctor",
]

KIND_NEAR_DUPLICATE: str = "NEAR_DUPLICATE"
KIND_GHOST_FOLDER: str = "GHOST_FOLDER"
KIND_OVERBROAD_FOLDER: str = "OVERBROAD_FOLDER"
KIND_REVIEW_CLUSTER: str = "REVIEW_CLUSTER"

ACTION_NONE: str = "NONE"
ACTION_MERGE_INTO: str = "MERGE_INTO"
ACTION_CREATE_FOLDER: str = "CREATE_FOLDER"
ACTION_DELETE_EMPTY: str = "DELETE_EMPTY"

SEVERITY_HIGH: str = "HIGH"
SEVERITY_MEDIUM: str = "MEDIUM"
SEVERITY_LOW: str = "LOW"

_ACTIVE_FILING_STATUSES: frozenset[str] = frozenset(
    {STATUS_SUCCESS, STATUS_COLLISION_RENAMED, STATUS_REVIEWED}
)

# A merge brings documents into a folder too, but the summary of its row is a
# note about the merge and says nothing about the document.
_RECEIVED_STATUSES: frozenset[str] = _ACTIVE_FILING_STATUSES | {STATUS_DOCTOR_MERGED}

_NEVER_FILED_AGE_DAYS: int = 30 * DOCTOR_GHOST_MONTHS

_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "copy",
        "document",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "other",
        "page",
        "scan",
        "scanned",
        "the",
        "this",
        "to",
        "unknown",
        "with",
    }
)

_SEVERITY_ORDER: dict[str, int] = {
    SEVERITY_HIGH: 0,
    SEVERITY_MEDIUM: 1,
    SEVERITY_LOW: 2,
}


@dataclass
class DoctorFinding:
    """A single taxonomy-health observation, optionally carrying a safe action."""

    kind: str
    severity: str
    message: str
    action: str = ACTION_NONE
    primary_folder: str = ""
    target_folder: str = ""
    folders: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def finding_id(self) -> str:
        """Stable identifier used for UI selection and dismissal bookkeeping."""
        members = self.folders or [self.primary_folder]
        return f"{self.kind}:" + "|".join(members)


@dataclass
class DoctorReport:
    """Aggregate result of a Taxonomy Doctor analysis pass."""

    folders: list[str]
    findings: list[DoctorFinding]
    history_record_count: int = 0
    review_item_count: int = 0

    @property
    def actionable(self) -> list[DoctorFinding]:
        """Findings that can be applied automatically (non-advisory)."""
        return [f for f in self.findings if f.action != ACTION_NONE]

    def counts_by_severity(self) -> dict[str, int]:
        """Return finding counts keyed by severity."""
        counts = {SEVERITY_HIGH: 0, SEVERITY_MEDIUM: 0, SEVERITY_LOW: 0}
        for finding in self.findings:
            counts[finding.severity] = counts.get(finding.severity, 0) + 1
        return counts

    def as_dict(self) -> dict[str, Any]:
        """Serialize the report for ``--json`` output."""
        return {
            "folders": list(self.folders),
            "history_record_count": self.history_record_count,
            "review_item_count": self.review_item_count,
            "counts_by_severity": self.counts_by_severity(),
            "findings": [
                {
                    "id": f.finding_id,
                    "kind": f.kind,
                    "severity": f.severity,
                    "message": f.message,
                    "action": f.action,
                    "primary_folder": f.primary_folder,
                    "target_folder": f.target_folder,
                    "folders": list(f.folders),
                    "keywords": list(f.keywords),
                    "detail": dict(f.detail),
                }
                for f in self.findings
            ],
        }


def load_history_for_doctor(history_path: Path | None = None) -> list[dict[str, Any]]:
    """Read ``history.jsonl`` records for analysis, skipping malformed lines.

    A missing file gives an empty list.

    Raises:
        OSError: If the file cannot be read; an empty history would make every
            folder look unused.
    """
    path = history_path or (get_default_app_dir() / HISTORY_JSONL_NAME)
    records: list[dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict):
                    records.append(record)
    except FileNotFoundError:
        return []
    return records


def _words(text: str) -> list[str]:
    """Lowercase words of any script: letters, combining marks, and digits."""
    normalized = unicodedata.normalize("NFKC", text).lower()
    return "".join(
        char if unicodedata.category(char)[0] in "LMN" else " " for char in normalized
    ).split()


def _tokenize(text: str) -> list[str]:
    """Lowercase alphanumeric tokens with generic stopwords removed."""
    return [
        token for token in _words(text) if len(token) > 1 and token not in _STOPWORDS
    ]


class _TfidfIndex:
    """Minimal token TF-IDF index with cosine similarity (standard library only)."""

    def __init__(self, documents: list[str]) -> None:
        tokenized = [_tokenize(doc) for doc in documents]
        document_count = len(tokenized)
        document_freq: Counter[str] = Counter()
        for tokens in tokenized:
            document_freq.update(set(tokens))
        self._idf = {
            token: math.log((1 + document_count) / (1 + freq)) + 1.0
            for token, freq in document_freq.items()
        }
        self._vectors = [self._build_vector(tokens) for tokens in tokenized]

    def _build_vector(self, tokens: list[str]) -> dict[str, float]:
        if not tokens:
            return {}
        counts = Counter(tokens)
        vector = {
            token: (1.0 + math.log(count)) * self._idf.get(token, 1.0)
            for token, count in counts.items()
        }
        norm = math.sqrt(sum(weight * weight for weight in vector.values()))
        if norm == 0.0:
            return {}
        return {token: weight / norm for token, weight in vector.items()}

    def similarity(self, left: int, right: int) -> float:
        """Cosine similarity between two indexed documents (0.0 for empty text)."""
        return self.cosine(self._vectors[left], self._vectors[right])

    @staticmethod
    def cosine(left: dict[str, float], right: dict[str, float]) -> float:
        """Cosine similarity for pre-normalized sparse vectors."""
        if not left or not right:
            return 0.0
        if len(left) > len(right):
            left, right = right, left
        return sum(weight * right.get(token, 0.0) for token, weight in left.items())


def _normalize_name(folder: str) -> str:
    """Collapse a folder path to a space-separated lowercase token string."""
    return " ".join(_words(folder))


class _FolderName:
    """A folder path prepared once for the comparison with many others."""

    def __init__(self, folder: str) -> None:
        self._levels = [_normalize_name(level) for level in folder.split("/")]
        self._numbers = re.findall(r"\d+", " ".join(self._levels))
        self._matchers = [
            difflib.SequenceMatcher(None, "", level) for level in self._levels
        ]

    def similarity(self, other: "_FolderName", minimum: float = 0.0) -> float:
        """Lowest ``difflib`` ratio over the path levels of two folders.

        0.0 when the number of levels or any number in the names differs, when a
        level has no name to compare, or when a level stays below *minimum*.
        """
        if len(self._levels) != len(other._levels) or self._numbers != other._numbers:
            return 0.0
        lowest = 1.0
        for level, other_level, matcher in zip(
            self._levels, other._levels, self._matchers, strict=True
        ):
            if not level or not other_level:
                return 0.0
            if level == other_level:
                continue
            matcher.set_seq1(other_level)
            # Both are cheap upper bounds of the expensive ratio().
            if matcher.real_quick_ratio() < minimum or matcher.quick_ratio() < minimum:
                return 0.0
            lowest = min(lowest, matcher.ratio())
        return lowest


def _name_similarity(left: str, right: str) -> float:
    """Fuzzy similarity between two folder paths, compared level by level."""
    return _FolderName(right).similarity(_FolderName(left))


def _record_folder(record: dict[str, Any]) -> str:
    """Return the folder of an audit entry as :func:`_with_disk_spelling` left it.

    Do not normalize it again: a name on disk can start with an invisible blank.
    """
    return str(record.get("destination_folder") or "")


def _parse_timestamp(record: dict[str, Any]) -> datetime | None:
    """Parse an audit record timestamp into an aware UTC datetime, or None."""
    raw = str(record.get("timestamp") or "").strip()
    parsed: datetime | None = None
    if raw:
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            parsed = None
    if parsed is None:
        local = str(record.get("local_time") or "").strip()
        if local:
            try:
                # local_time is a Sydney wall-clock string; only its age matters
                # here, and it is normalized to an aware UTC datetime below.
                parsed = datetime.strptime(  # noqa: DTZ007
                    local, "%Y-%m-%d %H:%M:%S"
                )
            except ValueError:
                return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _with_disk_spelling(
    records: list[dict[str, Any]], folders: list[str]
) -> list[dict[str, Any]]:
    """Give the folder names in *records* the spelling found on disk.

    An exact match wins, because two folders on Linux can differ only in letter
    case. A folder that is not listed itself follows its longest listed parent;
    a name without any match is normalized.
    """
    listed = set(folders)
    by_key: dict[str, str] = {}
    for folder in folders:
        by_key.setdefault(folder_key(folder), folder)

    @functools.cache
    def on_disk(folder: str) -> str:
        parts = folder.replace("\\", "/").strip("/").split("/")
        for depth in range(len(parts), 0, -1):
            prefix = "/".join(parts[:depth])
            match = prefix if prefix in listed else by_key.get(folder_key(prefix))
            if match is not None:
                below = normalize_relative_folder("/".join(parts[depth:]))
                return f"{match}/{below}" if below else match
        return normalize_relative_folder(folder)

    return [
        record
        | {"destination_folder": on_disk(str(record.get("destination_folder") or ""))}
        for record in records
    ]


def _active_filing_records(
    records: list[dict[str, Any]],
    statuses: frozenset[str] = _ACTIVE_FILING_STATUSES,
) -> list[dict[str, Any]]:
    """Filing records that count as a document actually landing in a folder.

    Each ``UNDONE`` row cancels the next older filing to the same path, so that a
    document filed there again after the undo still counts.
    """
    undone: Counter[str] = Counter()
    active: list[dict[str, Any]] = []
    for record in reversed(records):
        status = str(record.get("status") or "").upper()
        path = str(record.get("destination_path") or "")
        if status == STATUS_UNDONE:
            if path:
                undone[path] += 1
        elif status in statuses and _record_folder(record):
            if undone[path]:
                undone[path] -= 1
            else:
                active.append(record)
    active.reverse()
    return active


def _folder_profiles(
    records: list[dict[str, Any]],
) -> dict[str, list[str]]:
    """Map each destination folder to the summaries of documents filed directly in it."""
    profiles: dict[str, list[str]] = defaultdict(list)
    for record in _active_filing_records(records):
        summary = str(record.get("summary") or "").strip()
        document_type = str(record.get("document_type") or "").strip()
        text = " ".join(part for part in (summary, document_type) if part)
        if text:
            profiles[_record_folder(record)].append(text)
    return profiles


def _entry_count(folder_dir: Path) -> int:
    """Number of entries in a folder, 0 when it cannot be read."""
    try:
        return sum(1 for _ in folder_dir.iterdir())
    except OSError:
        return 0


def _pick_merge_target(
    left: str,
    right: str,
    filing_counts: Counter[str],
    docs_root: Path | None = None,
) -> tuple[str, str]:
    """Choose (loser, winner) for a near-duplicate pair deterministically.

    The folder with more direct filings wins; ties prefer the folder that holds
    more on disk (when *docs_root* is given), then the shallower path, then the
    lexicographically smaller path so results are stable across runs.
    """

    def rank(folder: str) -> tuple[int, int, int, str]:
        held = _entry_count(docs_root / folder) if docs_root is not None else 0
        return (-filing_counts.get(folder, 0), -held, folder.count("/"), folder)

    if rank(left) <= rank(right):
        return right, left
    return left, right


def _detect_near_duplicates(
    folders: list[str],
    records: list[dict[str, Any]],
    filing_counts: Counter[str],
    docs_root: Path | None = None,
) -> list[DoctorFinding]:
    """Flag folders with near-identical names (mergeable) or nearly identical content (advisory)."""
    profiles = _folder_profiles(records)
    profile_docs = [" ".join(profiles.get(folder, [])) for folder in folders]
    index = _TfidfIndex(profile_docs)
    names = [_FolderName(folder) for folder in folders]

    findings: list[DoctorFinding] = []
    for i in range(len(folders)):
        for j in range(i + 1, len(folders)):
            left, right = folders[i], folders[j]
            name_similarity = names[j].similarity(
                names[i], DOCTOR_NEARDUP_NAME_THRESHOLD
            )
            profile_similarity = 0.0
            if (
                len(profiles.get(left, [])) >= DOCTOR_NEARDUP_PROFILE_MIN_DOCS
                and len(profiles.get(right, [])) >= DOCTOR_NEARDUP_PROFILE_MIN_DOCS
            ):
                profile_similarity = index.similarity(i, j)

            detail = {
                "name_similarity": round(name_similarity, 3),
                "profile_similarity": round(profile_similarity, 3),
            }
            if name_similarity >= DOCTOR_NEARDUP_NAME_THRESHOLD:
                loser, winner = _pick_merge_target(
                    left, right, filing_counts, docs_root
                )
                findings.append(
                    DoctorFinding(
                        kind=KIND_NEAR_DUPLICATE,
                        severity=(
                            SEVERITY_HIGH
                            if name_similarity >= 0.95
                            else SEVERITY_MEDIUM
                        ),
                        message=(
                            f"Near-duplicate folders '{left}' and '{right}' "
                            f"(name similarity {name_similarity:.0%})"
                        ),
                        action=ACTION_MERGE_INTO,
                        primary_folder=loser,
                        target_folder=winner,
                        folders=sorted([left, right]),
                        detail=detail,
                    )
                )
            elif profile_similarity >= DOCTOR_NEARDUP_PROFILE_THRESHOLD:
                # The search above stops below the threshold without a value.
                detail["name_similarity"] = round(_name_similarity(left, right), 3)
                findings.append(
                    DoctorFinding(
                        kind=KIND_NEAR_DUPLICATE,
                        severity=SEVERITY_LOW,
                        message=(
                            f"Folders '{left}' and '{right}' receive similar documents "
                            f"(content similarity {profile_similarity:.0%}); review manually"
                        ),
                        action=ACTION_NONE,
                        folders=sorted([left, right]),
                        detail=detail,
                    )
                )
    return findings


def _detect_ghost_folders(
    folders: list[str],
    records: list[dict[str, Any]],
    now: datetime,
    docs_root: Path,
) -> list[DoctorFinding]:
    """Flag folders that received no document (direct or descendant) within the window.

    A folder without any filing on record counts from the day it was created, and
    only an empty folder is offered for removal.
    """
    latest_by_folder: dict[str, datetime] = {}
    folder_set = set(folders)
    for record in _active_filing_records(records, _RECEIVED_STATUSES):
        timestamp = _parse_timestamp(record)
        if timestamp is None:
            continue
        destination = _record_folder(record)
        if not destination:
            continue
        parts = destination.split("/")
        for depth in range(1, len(parts) + 1):
            prefix = "/".join(parts[:depth])
            if prefix in folder_set:
                current = latest_by_folder.get(prefix)
                if current is None or timestamp > current:
                    latest_by_folder[prefix] = timestamp

    cutoff = now - timedelta(days=_NEVER_FILED_AGE_DAYS)
    findings: list[DoctorFinding] = []
    for folder in folders:
        latest = latest_by_folder.get(folder)
        if latest is not None and latest >= cutoff:
            continue
        folder_dir = docs_root / folder
        try:
            info = folder_dir.stat()
            is_empty = not any(folder_dir.iterdir())
        except OSError:
            continue
        action = ACTION_DELETE_EMPTY if is_empty else ACTION_NONE
        if latest is None:
            # Prefer the creation time: removing a subfolder renews st_mtime.
            created = getattr(info, "st_birthtime", info.st_mtime)
            if created >= cutoff.timestamp():
                continue
            findings.append(
                DoctorFinding(
                    kind=KIND_GHOST_FOLDER,
                    severity=SEVERITY_LOW,
                    message=(
                        f"Ghost folder '{folder}': no filings on record, "
                        f"folder is {DOCTOR_GHOST_MONTHS}+ months old"
                    ),
                    action=action,
                    primary_folder=folder,
                    folders=[folder],
                )
            )
        else:
            age_days = (now - latest).days
            findings.append(
                DoctorFinding(
                    kind=KIND_GHOST_FOLDER,
                    severity=SEVERITY_MEDIUM,
                    message=(
                        f"Ghost folder '{folder}': no filings in "
                        f"{age_days // 30} months"
                    ),
                    action=action,
                    primary_folder=folder,
                    folders=[folder],
                    detail={"last_filing": latest.isoformat()},
                )
            )
    return findings


def _detect_overbroad_folders(
    folders: list[str],
    records: list[dict[str, Any]],
) -> list[DoctorFinding]:
    """Flag folders receiving many heterogeneous document types (catch-alls)."""
    folder_types: dict[str, Counter[str]] = defaultdict(Counter)
    valid = set(folders)
    for record in _active_filing_records(records):
        folder = _record_folder(record)
        if folder not in valid:
            continue
        document_type = str(record.get("document_type") or "").strip()
        if document_type:
            folder_types[folder][document_type] += 1

    findings: list[DoctorFinding] = []
    for folder in folders:
        counts = folder_types.get(folder)
        if counts is None:
            continue
        total = sum(counts.values())
        if total < DOCTOR_OVERBROAD_MIN_DOCS or len(counts) < DOCTOR_OVERBROAD_TYPES:
            continue
        dominant_share = counts.most_common(1)[0][1] / total
        if dominant_share > 0.5:
            continue
        findings.append(
            DoctorFinding(
                kind=KIND_OVERBROAD_FOLDER,
                severity=SEVERITY_LOW,
                message=(
                    f"Over-broad folder '{folder}': {len(counts)} document types "
                    f"across {total} filings"
                ),
                action=ACTION_NONE,
                primary_folder=folder,
                folders=[folder],
                detail={
                    "document_types": dict(counts.most_common()),
                    "total_filings": total,
                },
            )
        )
    return findings


def _cluster_similar_texts(texts: list[str], threshold: float) -> list[list[int]]:
    """Greedy single-link clustering over TF-IDF cosine similarity."""
    index = _TfidfIndex(texts)
    clusters: list[list[int]] = []
    for i in range(len(texts)):
        if index.similarity(i, i) == 0.0:
            continue
        for cluster in clusters:
            if index.similarity(i, cluster[0]) >= threshold:
                cluster.append(i)
                break
        else:
            clusters.append([i])
    return clusters


def _derive_cluster_folder_name(items: list[Any]) -> tuple[str, list[str]]:
    """Derive a Title_Case folder name and keyword hints from clustered review items."""
    token_counts: Counter[str] = Counter()
    for item in items:
        token_counts.update(
            _tokenize(
                f"{getattr(item, 'summary', '')} {getattr(item, 'document_type', '')}"
            )
        )
    ranked = [token for token, _ in token_counts.most_common(5)]
    if not ranked:
        return "", []
    name = sanitize_description(" ".join(ranked[:2]))
    return name, ranked


def _proposal_key(folder: str) -> str:
    """Return ``folder_key`` without the kind of word separator in the names."""
    return re.sub(r"[\s_-]+", " ", folder_key(folder))


def _detect_review_clusters(
    review_items: list[Any],
    existing_folders: set[str],
    fallback_folder: str = REVIEW_NEEDED_DIR,
    max_depth: int = DEFAULT_MAX_FOLDER_DEPTH,
) -> list[DoctorFinding]:
    """Propose new folders when a review theme recurs (never auto-created here).

    Items with an existing suggested folder need no new one, and a folder that
    the taxonomy scan would not list could never receive a scan.
    """
    from scansort.classification.memory import _is_boilerplate_summary

    suggested_groups: dict[str, tuple[str, list[Any]]] = {}
    unsuggested: list[Any] = []
    existing_keys = {_proposal_key(folder) for folder in existing_folders}
    # A made-up name never starts with the underscore of "_Review_Needed".
    review_folders = (REVIEW_NEEDED_DIR, fallback_folder)
    existing_keys |= {_proposal_key(folder).strip() for folder in review_folders}
    for item in review_items:
        # A blank page and ScanSort's own notices have no theme.
        is_blank = getattr(item, "document_type", "") == "Blank"
        if is_blank or _is_boilerplate_summary(getattr(item, "summary", "")):
            continue
        raw_suggestion = str(getattr(item, "suggested_folder", "") or "").strip()
        suggestion = normalize_relative_folder(raw_suggestion)
        if (
            not suggestion
            or not relative_folder_is_safe(raw_suggestion)
            or is_review_folder(suggestion, fallback_folder)
        ):
            unsuggested.append(item)
            continue
        key = _proposal_key(suggestion)
        if key not in existing_keys and folder_is_discoverable(suggestion, max_depth):
            suggested_groups.setdefault(key, (suggestion, []))[1].append(item)

    findings: list[DoctorFinding] = []
    for suggestion, items in suggested_groups.values():
        if len(items) < DOCTOR_CLUSTER_MIN_SIZE:
            continue
        keywords = _derive_cluster_folder_name(items)[1]
        findings.append(
            DoctorFinding(
                kind=KIND_REVIEW_CLUSTER,
                severity=SEVERITY_MEDIUM,
                message=(
                    f"Recurring review theme: {len(items)} items suggest "
                    f"creating '{suggestion}'"
                ),
                action=ACTION_CREATE_FOLDER,
                target_folder=suggestion,
                folders=[suggestion],
                keywords=keywords,
                detail={"review_count": len(items)},
            )
        )

    if len(unsuggested) >= DOCTOR_CLUSTER_MIN_SIZE:
        texts = [
            f"{getattr(item, 'summary', '')} {getattr(item, 'document_type', '')}"
            for item in unsuggested
        ]
        for cluster in _cluster_similar_texts(texts, DOCTOR_CLUSTER_SIMILARITY):
            if len(cluster) < DOCTOR_CLUSTER_MIN_SIZE:
                continue
            items = [unsuggested[i] for i in cluster]
            name, keywords = _derive_cluster_folder_name(items)
            if not name or not relative_folder_is_safe(name):
                continue
            if _proposal_key(name) in existing_keys or not folder_is_discoverable(
                name, max_depth
            ):
                continue
            findings.append(
                DoctorFinding(
                    kind=KIND_REVIEW_CLUSTER,
                    severity=SEVERITY_MEDIUM,
                    message=(
                        f"Recurring review theme: {len(items)} similar items suggest "
                        f"creating '{name}'"
                    ),
                    action=ACTION_CREATE_FOLDER,
                    target_folder=name,
                    folders=[name],
                    keywords=keywords,
                    detail={"review_count": len(items)},
                )
            )
    return findings


def run_doctor(
    cfg: AppConfig,
    *,
    history_path: Path | None = None,
    review_items: list[Any] | None = None,
    now: datetime | None = None,
) -> DoctorReport:
    """Analyze the taxonomy, filing history, and review queue for folder-health issues.

    Args:
        cfg: Active application configuration supplying the documents root.
        history_path: Optional override for ``history.jsonl``.
        review_items: Optional pre-fetched review queue (else discovered on demand).
        now: Optional reference time for ghost-age calculations (tests).

    Returns:
        A read-only :class:`DoctorReport`; nothing is created, moved, or deleted.
    """
    folders = scan_documents_folders(
        docs_root=cfg.documents_root,
        max_depth=cfg.max_folder_depth,
        fallback_folder=cfg.fallback_folder,
    )
    records = _with_disk_spelling(load_history_for_doctor(history_path), folders)
    if review_items is None:
        from scansort.pipeline.review import get_review_queue

        review_items = get_review_queue(
            cfg.documents_root, cfg.fallback_folder, history_path
        )
    reference_now = now or datetime.now(UTC)
    valid_folders = set(folders)

    filing_counts: Counter[str] = Counter()
    for record in _active_filing_records(records, _RECEIVED_STATUSES):
        folder = _record_folder(record)
        if folder in valid_folders:
            filing_counts[folder] += 1

    findings: list[DoctorFinding] = []
    findings.extend(
        _detect_ghost_folders(folders, records, reference_now, cfg.documents_root)
    )
    findings.extend(
        _detect_near_duplicates(folders, records, filing_counts, cfg.documents_root)
    )
    findings.extend(_detect_overbroad_folders(folders, records))
    findings.extend(
        _detect_review_clusters(
            review_items, valid_folders, cfg.fallback_folder, cfg.max_folder_depth
        )
    )

    findings.sort(
        key=lambda f: (_SEVERITY_ORDER.get(f.severity, 99), f.kind, f.finding_id)
    )
    return DoctorReport(
        folders=folders,
        findings=findings,
        history_record_count=len(records),
        review_item_count=len(review_items),
    )


def describe_doctor_action(finding: DoctorFinding) -> str:
    """Say what approving *finding* does; empty for advice without an action."""
    if finding.action == ACTION_MERGE_INTO:
        return f"merge '{finding.primary_folder}' into '{finding.target_folder}'"
    if finding.action == ACTION_CREATE_FOLDER:
        return f"create folder '{finding.target_folder}'"
    if finding.action == ACTION_DELETE_EMPTY:
        return f"remove '{finding.primary_folder}' if empty"
    return ""


def render_doctor_report(report: DoctorReport) -> list[str]:
    """Render a report as human-readable lines for CLI output."""
    if not report.findings:
        return ["Taxonomy Doctor: no folder-health issues detected."]

    counts = report.counts_by_severity()
    lines = [
        "Taxonomy Doctor findings: "
        f"{counts[SEVERITY_HIGH]} high, {counts[SEVERITY_MEDIUM]} medium, "
        f"{counts[SEVERITY_LOW]} low"
    ]
    for finding in report.findings:
        lines.append(f"  [{finding.severity}] {finding.message}")
        action = describe_doctor_action(finding)
        if action:
            lines.append(f"      -> {action}")
    return lines


def _validate_taxonomy_folder(folder: str, docs_root: Path, label: str) -> Path:
    """Resolve a doctor target under the documents root or raise ``ValueError``.

    Unlike the filing dispatcher, a doctor action must never silently redirect
    to ``_Review_Needed``; an unsafe or out-of-root target is a hard error.
    """
    if not relative_folder_is_safe(folder):
        raise ValueError(f"{label} '{folder}' is not a safe relative folder")
    if not normalize_relative_folder(folder):
        raise ValueError(f"{label} '{folder}' is not a safe relative folder")
    resolved_root = docs_root.resolve()
    # The name as it is on disk: it may start or end with an invisible blank.
    candidate = (docs_root / folder).resolve()
    if candidate == resolved_root or not candidate.is_relative_to(resolved_root):
        raise ValueError(f"{label} '{folder}' escapes the documents root")
    return candidate


def _audit_merge_move(
    *,
    source: Path,
    destination: Path | None,
    winner: str,
    loser: str,
    history_path: Path | None,
    cfg: AppConfig,
) -> None:
    """Write a DOCTOR_MERGED audit record for one moved document.

    ``destination`` is None for the record of a merged folder that was empty.
    ``merged_from`` lets waiting review suggestions follow the merge.
    """
    jsonl_path = history_path or (get_default_app_dir() / HISTORY_JSONL_NAME)
    csv_path = jsonl_path.with_name(HISTORY_CSV_NAME)
    audit = AuditLogger(
        jsonl_path=jsonl_path,
        csv_path=csv_path,
        mirror_csv_path=cfg.mirror_csv_path,
    )
    audit.log_scan(
        {
            "sha256": "UNKNOWN",
            "original_filename": source.name,
            "original_path": str(source),
            "new_filename": destination.name if destination else "",
            "destination_folder": winner,
            "destination_path": str(destination) if destination else "",
            "merged_from": loser,
            "summary": f"Taxonomy Doctor merged from '{loser}'",
            "status": STATUS_DOCTOR_MERGED,
        }
    )


def _carry_over_learning(
    loser: str, winner: str, cfg: AppConfig, hints_path: Path
) -> None:
    """Move the keyword hints and learned examples of a merged folder (best effort)."""
    from scansort.classification.memory import MemoryStore, memory_db_path_for

    try:
        move_folder_hints(loser, winner, hints_path)
    except (OSError, ValueError) as e:
        logger.warning("Could not move the keyword hints of '%s': %s", loser, e)
    if cfg.rag_memory_enabled:
        store = MemoryStore(memory_db_path_for(get_default_app_dir()))
        store.move_folder(loser, winner)


def apply_doctor_action(
    finding: DoctorFinding,
    cfg: AppConfig,
    *,
    history_path: Path | None = None,
    hints_path: Path | None = None,
) -> str:
    """Execute the safe mutation for a finding under the shared operations lock.

    Returns a human-readable result message.

    Raises:
        ValueError: If Dry-Run Mode is on, if the finding is advisory, malformed,
            or targets a path outside the documents root, or if a merge/delete
            precondition fails.
        OSError: If the underlying filesystem operation fails.
    """
    if cfg.dry_run:
        raise ValueError(DRY_RUN_REFUSAL)
    if finding.action == ACTION_NONE:
        raise ValueError("This finding is advisory and has no automated action")

    docs_root = cfg.documents_root
    app_dir = get_default_app_dir()
    lock_path = app_dir / OPERATIONS_LOCK_FILENAME
    hints_path = hints_path or app_dir / HINTS_FILENAME

    if finding.action == ACTION_CREATE_FOLDER:
        # The raw name first: find_existing_folder would drop a leading slash.
        _validate_taxonomy_folder(finding.target_folder, docs_root, "Proposed folder")
        target = find_existing_folder(
            finding.target_folder, docs_root, cfg.max_folder_depth, cfg.fallback_folder
        )
        if is_review_folder(target, cfg.fallback_folder):
            raise ValueError(
                f"Proposed folder '{target}' is inside the review folder; refusing to create it"
            )
        target_dir = _validate_taxonomy_folder(target, docs_root, "Proposed folder")
        with interprocess_file_lock(lock_path):
            target_dir.mkdir(parents=True, exist_ok=True)
        if finding.keywords:
            try:
                add_folder_hint(target, finding.keywords, hints_path)
            except OSError as e:
                logger.warning("Could not save keyword hints for '%s': %s", target, e)
                return (
                    f"Created destination folder '{target}', but its keyword hints "
                    "could not be saved"
                )
        return f"Created destination folder '{target}'"

    if finding.action == ACTION_MERGE_INTO:
        loser = finding.primary_folder
        winner = finding.target_folder
        if not loser or not winner or loser == winner:
            raise ValueError("Merge requires two distinct source and target folders")
        loser_dir = _validate_taxonomy_folder(loser, docs_root, "Source folder")
        winner_dir = _validate_taxonomy_folder(winner, docs_root, "Target folder")
        moved_count = 0
        with interprocess_file_lock(lock_path):
            if not loser_dir.is_dir():
                raise ValueError(f"Source folder '{loser}' no longer exists")
            # Links first: a relative link is broken once the file next to it has moved.
            entries = sorted(
                loser_dir.iterdir(), key=lambda p: (not p.is_symlink(), p.name)
            )
            if any(not entry.is_file() for entry in entries):
                raise ValueError(
                    f"Folder '{loser}' contains non-file entries; merge them manually first"
                )
            winner_dir.mkdir(parents=True, exist_ok=True)
            for entry in entries:
                try:
                    destination = move_into(entry, winner_dir, entry.name)
                except OSError as e:
                    raise OSError(
                        f"Moved {moved_count} of {len(entries)} file(s) from "
                        f"'{loser}' into '{winner}', then stopped at "
                        f"'{entry.name}': {e}"
                    ) from e
                moved_count += 1
                # Audit under the lock, immediately per file, so a later move
                # failure cannot drop the record of a file already relocated.
                _audit_merge_move(
                    source=entry,
                    destination=destination,
                    winner=winner,
                    loser=loser,
                    history_path=history_path,
                    cfg=cfg,
                )
            try:
                loser_dir.rmdir()
            except OSError as e:
                raise OSError(
                    f"Moved all {moved_count} file(s) from '{loser}' into "
                    f"'{winner}', but could not remove '{loser}': {e}"
                ) from e
            if not entries:
                _audit_merge_move(
                    source=loser_dir,
                    destination=None,
                    winner=winner,
                    loser=loser,
                    history_path=history_path,
                    cfg=cfg,
                )
            _carry_over_learning(loser, winner, cfg, hints_path)
        return f"Merged {moved_count} file(s) from '{loser}' into '{winner}'"

    if finding.action == ACTION_DELETE_EMPTY:
        folder = finding.primary_folder
        folder_dir = _validate_taxonomy_folder(folder, docs_root, "Ghost folder")
        with interprocess_file_lock(lock_path):
            if not folder_dir.exists():
                return f"Folder '{folder}' no longer exists"
            if not folder_dir.is_dir() or any(folder_dir.iterdir()):
                raise ValueError(
                    f"Folder '{folder}' is not empty; refusing to remove it"
                )
            folder_dir.rmdir()
        return f"Removed empty folder '{folder}'"

    raise ValueError(f"Unsupported doctor action '{finding.action}'")
