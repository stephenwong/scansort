"""Interactive review and self-learning queue management for unfiled scans."""

import contextlib
import json
import logging
import os
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from scansort.classification.hints import add_folder_hint, get_default_hints_path
from scansort.classification.memory import (
    MemoryStore,
    _is_boilerplate_summary,
    memory_db_path_for,
)
from scansort.classification.models import (
    _valid_yymmdd,
    sanitize_date,
    sanitize_description,
)
from scansort.classification.taxonomy import (
    FolderMapper,
    find_existing_folder,
    folder_is_discoverable,
)
from scansort.core.config import AppConfig, get_default_app_dir
from scansort.core.constants import (
    DRY_RUN_REFUSAL,
    FOLDER_MAP_FILENAME,
    HISTORY_CSV_NAME,
    HISTORY_JSONL_NAME,
    REVIEW_NEEDED_DIR,
    STATUS_DISMISSED,
    STATUS_FAILED,
    SUPPORTED_EXTENSIONS,
)
from scansort.core.fs import (
    folder_key,
    interprocess_file_lock,
    is_review_folder,
    normalize_relative_folder,
    relative_folder_is_safe,
    remove_file,
    remove_link,
)
from scansort.document.converter import convert_to_pdf
from scansort.document.metadata import (
    is_signed_pdf,
    process_pdf_metadata_and_rotation,
)
from scansort.logging.audit import AuditLogger
from scansort.pipeline.dispatcher import (
    OPERATIONS_LOCK_FILENAME,
    move_into,
    resolve_destination_dir,
    resolve_duplicates_dir,
)
from scansort.pipeline.hasher import check_duplicate, compute_file_sha256

logger = logging.getLogger(__name__)

_SUGGESTED_FOLDER_REGEX = re.compile(r"suggested ['\"]([^'\"]+)['\"]", re.IGNORECASE)
_FILENAME_DATE_REGEX = re.compile(r"^(\d{8}|\d{6})_(.+)$")
_COLLISION_COUNTER_REGEX = re.compile(r"^(.+)_[1-9]\d?$")
_TYPED_DATE_REGEX = re.compile(r"\d{6}|\d{8}|\d{4}[-/]\d{2}[-/]\d{2}")


@dataclass
class ReviewItem:
    """Document queued in review needed folder with classification context."""

    file_path: Path
    filename: str
    file_size_bytes: int
    modified_time: float
    sha256: str = ""
    summary: str = ""
    document_type: str = "Other"
    confidence: float = 0.0
    suggested_folder: str = ""
    folder_reasoning: str = ""
    routing_rationale: str = ""
    document_date: str = ""
    description: str = ""
    status: str = "UNKNOWN"
    listed_stat: tuple[int, int] | None = None
    # Set when filing has removed the copy and print restrictions of the PDF.
    unlocked: bool = False


def _check_still_listed(item: "ReviewItem") -> None:
    st = item.file_path.stat()
    if item.listed_stat and item.listed_stat != (st.st_size, st.st_mtime_ns):
        raise FileNotFoundError(
            f"{item.filename} is no longer the document that was listed; reopen Review"
        )


def _extract_suggested_from_rationale(rationale: str) -> str:
    """Extract suggested folder path from a routing rationale string if present."""
    if not rationale:
        return ""
    m = _SUGGESTED_FOLDER_REGEX.search(rationale)
    if m:
        candidate = m.group(1).strip()
        if relative_folder_is_safe(candidate):
            return normalize_relative_folder(candidate)
    return ""


def _extract_date_and_desc(filename: str) -> tuple[str, str]:
    """Extract (YYMMDD, Description) from filename, or defaults if not formatted."""
    stem = Path(filename).stem
    m = _FILENAME_DATE_REGEX.match(stem)
    date_part = _valid_yymmdd(m.group(1)) if m else None
    if m and date_part:
        return date_part, sanitize_description(m.group(2))
    return sanitize_date(None), sanitize_description(stem)


def _parse_typed_date(document_date: str) -> str:
    """Return YYMMDD for a date typed by the reviewer; empty means today.

    Raises:
        ValueError: If the text is not a real date in a year-first form. Day-first
            dates cannot be told apart from year-first ones, so nothing is guessed.
    """
    text = unicodedata.normalize("NFKC", str(document_date or "")).strip()
    if not text:
        return sanitize_date(None)
    parsed = (
        _valid_yymmdd(re.sub(r"[-/]", "", text))
        if _TYPED_DATE_REGEX.fullmatch(text)
        else None
    )
    if parsed is None:
        raise ValueError(
            f"'{text}' is not a valid date. Enter it as YYMMDD, e.g. 260901."
        )
    return parsed


def _path_key(path: str | Path) -> str:
    """Return the key under which history paths are compared, without disk access."""
    return os.path.normcase(os.path.abspath(path))


def _name_key(folder: object, filename: str) -> str:
    """Return the key of a file name within its folder below the documents root."""
    return os.path.normcase(f"{folder}/{filename}")


def _load_history_index(
    history_path: Path,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, str]]:
    """Build lookup maps from ``history.jsonl``.

    Returns the rows by destination path, the rows by folder and new filename, and
    the target folder of every merged folder. Malformed lines are skipped; an
    unreadable file degrades to empty maps.
    """
    path_map: dict[str, dict[str, Any]] = {}
    name_map: dict[str, dict[str, Any]] = {}
    merged_folders: dict[str, str] = {}
    if not history_path.exists():
        return path_map, name_map, merged_folders
    try:
        with open(history_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line_str = line.strip()
                if not line_str:
                    continue
                try:
                    rec = json.loads(line_str)
                    if isinstance(rec, dict):
                        dest_p = rec.get("destination_path")
                        if dest_p:
                            with contextlib.suppress(OSError, ValueError):
                                path_map[_path_key(str(dest_p))] = rec
                        if rec.get("restored_path"):
                            with contextlib.suppress(OSError, ValueError):
                                key = _path_key(str(rec["restored_path"]))
                                old_sha = path_map.get(key, {}).get("sha256")
                                # The row from before the filing says more, but
                                # another document may have had the path since.
                                if old_sha != rec.get("sha256"):
                                    # Only the notice still tells of a failed scan:
                                    # its own row has no digest, and for an image
                                    # another path.
                                    failed = _is_boilerplate_summary(rec.get("summary"))
                                    path_map[key] = (
                                        rec | {"status": STATUS_FAILED}
                                        if failed
                                        else rec
                                    )
                        new_fn = rec.get("new_filename")
                        if new_fn:
                            name_map[
                                _name_key(rec.get("destination_folder"), new_fn)
                            ] = rec
                        if rec.get("merged_from"):
                            merged_folders[folder_key(rec["merged_from"])] = str(
                                rec.get("destination_folder") or ""
                            )
                except json.JSONDecodeError:
                    continue
    except (OSError, UnicodeError) as e:
        logger.warning("Could not read history for review correlation: %s", e)
    return path_map, name_map, merged_folders


def _follow_merges(folder: str, merged_folders: dict[str, str], docs_root: Path) -> str:
    """Return the folder that a merged and removed *folder* went into, else *folder*."""
    seen: set[str] = set()
    while (
        (key := folder_key(folder)) in merged_folders
        and key not in seen
        and not (docs_root / folder).is_dir()
    ):
        seen.add(key)
        folder = merged_folders[key]
    return folder


def get_review_queue(
    docs_root: Path,
    fallback_folder: str = REVIEW_NEEDED_DIR,
    history_path: Path | None = None,
) -> list[ReviewItem]:
    """Discover all unreviewed scans and correlate them with audit history context.

    Args:
        docs_root: Root Documents directory path.
        fallback_folder: Relative folder name for review items.
        history_path: Optional path to history.jsonl.

    Returns:
        List of ReviewItem objects sorted by modification time descending.
    """
    # First, because Windows can refuse to resolve a path on an offline drive.
    if not docs_root.is_dir():
        return []
    review_dir = resolve_destination_dir(docs_root, fallback_folder)
    if not review_dir.is_dir():
        return []

    dup_dir = resolve_duplicates_dir(docs_root, fallback_folder)
    docs_root_resolved = docs_root.resolve()
    try:
        candidate_files = [
            p
            for p in review_dir.rglob("*")
            if p.is_file()
            and p.suffix.lower() in SUPPORTED_EXTENSIONS
            and not (p_resolved := p.resolve()).is_relative_to(dup_dir)
            # Invariant G: never act on content reached outside the managed root
            # (e.g. a symlinked file pointing elsewhere).
            and p_resolved.is_relative_to(docs_root_resolved)
        ]
    except OSError as e:
        logger.error("Failed to scan review folder %s: %s", review_dir, e)
        return []

    if not candidate_files:
        return []

    # Build history lookup index only when unreviewed files actually exist.
    h_path = history_path or (get_default_app_dir() / HISTORY_JSONL_NAME)
    path_map, name_map, merged_folders = _load_history_index(h_path)

    items: list[ReviewItem] = []

    for file_path in candidate_files:
        try:
            stat = file_path.stat()
            size = stat.st_size
            mtime = stat.st_mtime
        except OSError:
            continue

        resolved = file_path.resolve()
        own = path_map.get(_path_key(resolved)) or path_map.get(_path_key(file_path))
        # After the documents folder was moved only the place below it still matches.
        relative_folder = resolved.parent.relative_to(docs_root_resolved).as_posix()
        rec = own or name_map.get(_name_key(relative_folder, resolved.name)) or {}

        summary = str(rec.get("summary", "") or "").strip()
        doc_type = str(rec.get("document_type", "Other") or "Other")
        try:
            confidence = float(rec.get("confidence", 0.0) or 0.0)
        except TypeError, ValueError:
            confidence = 0.0
        confidence = min(max(confidence, 0.0), 1.0)

        # Not stripped: a folder name on disk can start or end with a blank.
        suggested = str(rec.get("suggested_folder", "") or "")
        rationale = str(rec.get("routing_rationale", "") or "").strip()
        if not suggested.strip():
            suggested = _extract_suggested_from_rationale(rationale)
        suggested = _follow_merges(suggested, merged_folders, docs_root)
        if is_review_folder(suggested, fallback_folder):
            suggested = ""

        reasoning = str(rec.get("folder_reasoning", "") or "").strip()
        # Only the row of this very path describes the content of this file.
        sha256 = str((own or {}).get("sha256", "") or "")
        status = str(rec.get("status", "UNKNOWN") or "UNKNOWN")

        # Offer the title without the counter that a name collision added.
        title_name = file_path.name
        counter = _COLLISION_COUNTER_REGEX.match(file_path.stem)
        if counter:
            plain = file_path.with_name(counter.group(1) + file_path.suffix)
            if plain.exists() or _path_key(plain) in path_map:
                title_name = plain.name
        date_val, desc_val = _extract_date_and_desc(title_name)

        items.append(
            ReviewItem(
                file_path=file_path,
                filename=file_path.name,
                file_size_bytes=size,
                modified_time=mtime,
                sha256=sha256,
                summary=summary,
                document_type=doc_type,
                confidence=confidence,
                suggested_folder=suggested,
                folder_reasoning=reasoning,
                routing_rationale=rationale,
                document_date=date_val,
                description=desc_val,
                status=status,
                listed_stat=(stat.st_size, stat.st_mtime_ns),
            )
        )

    # Sort newest first
    items.sort(key=lambda i: i.modified_time, reverse=True)
    return items


def _build_review_audit_entry(
    item: ReviewItem,
    *,
    status: str,
    sha256: str,
    new_filename: str,
    destination_folder: str,
    destination_path: str,
) -> dict[str, Any]:
    """Build the audit entry for a review-folder filing or dismissal."""
    entry: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "sha256": sha256,
        "original_filename": item.filename,
        "original_path": str(item.file_path),
        "new_filename": new_filename,
        "destination_folder": destination_folder,
        "destination_path": destination_path,
        "summary": item.summary,
        "document_type": item.document_type,
        "status": status,
    }
    # Persist the model's mistaken suggestion when present: calibration
    # penalizes the suggestion (never the human-corrected destination).
    # Legacy rows without a suggestion keep the historical shape.
    if item.suggested_folder and item.suggested_folder.strip():
        entry["suggested_folder"] = item.suggested_folder
    return entry


def _convert_review_source_to_pdf(item: ReviewItem) -> tuple[Path, Path | None]:
    """Return ``(filing_source, converted_pdf)`` for a review item.

    Image originals are normalized to a temp-dir PDF (invariant B); on
    conversion failure the original path is returned unchanged.
    """
    source_path = item.file_path
    if source_path.suffix.lower() == ".pdf":
        return source_path, None
    try:
        tmp_dir = get_default_app_dir() / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        converted_pdf = convert_to_pdf(
            source_path,
            # The full name may already be as long as the file system allows.
            output_path=tmp_dir / f"{source_path.stem[:40]}_{os.getpid()}.pdf",
        )
        return converted_pdf, converted_pdf
    except Exception as conv_err:  # noqa: BLE001 - best-effort conversion
        logger.warning(
            "Could not convert %s to PDF for review filing: %s",
            item.file_path.name,
            conv_err,
        )
        return source_path, None


def _move_document(source: Path, folder: Path, name: str, *, staged: bool) -> Path:
    """Move *source* to *folder*; of a link, copy the document and remove the link."""
    is_link = source.is_symlink()
    dest = move_into(source, folder, name, keep_source=is_link, staged=staged)
    if is_link:
        remove_link(source)
    return dest


def _route_review_duplicate(
    *,
    item: ReviewItem,
    source_path: Path,
    desired_name: str,
    file_hash: str,
    config: AppConfig,
    jsonl_path: Path,
    csv_path: Path,
) -> Path:
    """Route a manual review-filing duplicate to the duplicates folder (invariant D)."""
    clean_fallback = config.fallback_folder.strip("/\\")
    dup_dir = resolve_duplicates_dir(config.documents_root, clean_fallback)
    dup_dest = _move_document(
        source_path, dup_dir, desired_name, staged=source_path != item.file_path
    )

    folder_str = str(dup_dir.relative_to(config.documents_root.resolve())).replace(
        "\\", "/"
    )
    audit_logger = AuditLogger(
        jsonl_path=jsonl_path,
        csv_path=csv_path,
        mirror_csv_path=config.mirror_csv_path,
    )
    audit_logger.log_scan(
        _build_review_audit_entry(
            item,
            status="DUPLICATE",
            sha256=file_hash,
            new_filename=dup_dest.name,
            destination_folder=folder_str,
            destination_path=str(dup_dest),
        )
    )
    logger.info("Duplicate review item routed: %s -> %s", item.filename, dup_dest)
    return dup_dest


def _remove_leftover(path: Path) -> None:
    """Delete a consumed file; a failure must not turn a finished filing into an error."""
    try:
        if path.exists():
            remove_file(path)
    except OSError as e:
        logger.warning("Could not remove %s after review filing: %s", path, e)


def _announce_folder(folder: str, config: AppConfig, app_dir: Path) -> None:
    """Refresh the cached folder list when *folder* is missing from it.

    The running classifier notices the rewritten file; without it the new folder
    would stay unknown until the cache expires.
    """
    mapper = FolderMapper(
        config.documents_root,
        cache_path=app_dir / FOLDER_MAP_FILENAME,
        max_depth=config.max_folder_depth,
        fallback_folder=config.fallback_folder,
    )
    if folder not in mapper.get_taxonomy():
        mapper.refresh()


def file_reviewed_item(
    item: ReviewItem,
    target_folder: str,
    document_date: str,
    description: str,
    config: AppConfig,
    keyword_hint: str | None = None,
    hints_path: Path | None = None,
    history_jsonl: Path | None = None,
    history_csv: Path | None = None,
    lock_path: Path | None = None,
    on_duplicate: Callable[[dict[str, Any]], bool] | None = None,
    on_indexed: Callable[[bool], None] | None = None,
) -> Path:
    """Manually file an item from the review queue into a target taxonomy folder.

    Args:
        item: ReviewItem to dispatch.
        target_folder: Destination relative folder (e.g. 'Health/Dental').
        document_date: Validated YYMMDD document date string.
        description: Sanitized description in Title_Case_With_Underscores.
        config: Application configuration.
        keyword_hint: Optional keyword string to save for self-learning hints.
        hints_path: Optional custom path to folder_hints.json.
        history_jsonl: Optional custom path to history.jsonl.
        history_csv: Optional custom path to history.csv.
        lock_path: Optional custom path to operations.lock.
        on_duplicate: Optional callback invoked with the matching history record
            when identical content has already been filed. Return True to file
            anyway, False to route to ``_Review_Needed/Duplicates/``.
        on_indexed: Optional callback invoked with whether the filing was
            actually indexed into filing memory (False when memory is disabled,
            the record was ineligible, the write failed, or the taxonomy scan
            never lists the folder), so presentation layers never claim a
            learned filing that did not happen.

    Returns:
        Final destination Path of the filed document.

    Raises:
        ValueError: If Dry-Run Mode is on, if target_folder is not an ordinary
            folder below the documents root, or if document_date is not a valid date.
        FileNotFoundError: If the document is gone or another file has its name.
    """
    if config.dry_run:
        raise ValueError(DRY_RUN_REFUSAL)
    clean_target = str(target_folder).strip()
    if not relative_folder_is_safe(clean_target):
        raise ValueError(f"Unsafe destination folder: '{clean_target}'")

    normalized_folder = find_existing_folder(
        str(target_folder),
        config.documents_root,
        config.max_folder_depth,
        config.fallback_folder,
    )
    if is_review_folder(normalized_folder, config.fallback_folder):
        raise ValueError(
            f"'{clean_target}' belongs to the review folder; choose another folder"
        )
    dest_dir = resolve_destination_dir(config.documents_root, normalized_folder)
    if not dest_dir.resolve().is_relative_to(config.documents_root.resolve()):
        raise ValueError(
            f"Destination '{dest_dir}' escapes documents root '{config.documents_root}'"
        )

    # An unusable target resolves to the review folder instead of an error.
    if dest_dir != (config.documents_root / normalized_folder).resolve():
        raise ValueError(f"'{clean_target}' is not a folder inside the documents root")

    clean_date = _parse_typed_date(document_date)
    clean_desc = sanitize_description(description)

    op_lock = lock_path or (get_default_app_dir() / OPERATIONS_LOCK_FILENAME)

    # Invariant B: reviewed image originals are normalized to PDF (with XMP)
    # before filing; conversion failures fall back to the original extension.
    source_path, converted_pdf = _convert_review_source_to_pdf(item)
    try:
        suffix = source_path.suffix.lower() or ".pdf"
        desired_name = f"{clean_date}_{clean_desc}{suffix}"

        app_dir = get_default_app_dir()
        jsonl_path = history_jsonl or (app_dir / HISTORY_JSONL_NAME)
        csv_path = history_csv or (app_dir / HISTORY_CSV_NAME)

        # Compute SHA-256 from the original scan identity BEFORE any in-place
        # rewrite; FAILED records carry the "UNKNOWN" sentinel, not a digest.
        file_hash = (
            item.sha256
            if item.sha256 and item.sha256 != "UNKNOWN"
            else compute_file_sha256(item.file_path)
        )
        # A retry after a failed move finds the file already rewritten.
        item.sha256 = file_hash

        # Consult the user before taking the cross-process lock so the interactive
        # prompt never blocks another process's critical section.
        file_anyway = False
        if on_duplicate is not None:
            pre_existing = check_duplicate(
                file_hash,
                jsonl_path,
                ignore_path=item.file_path,
                docs_root=config.documents_root,
            )
            if pre_existing is not None:
                file_anyway = bool(on_duplicate(pre_existing))

        indexed = False
        with interprocess_file_lock(op_lock):
            if not source_path.exists():
                raise FileNotFoundError(
                    f"Source file {item.file_path} no longer exists"
                )
            _check_still_listed(item)

            # Re-verify duplicates atomically with the move (invariant D).
            race_record = check_duplicate(
                file_hash,
                jsonl_path,
                ignore_path=item.file_path,
                docs_root=config.documents_root,
            )
            is_duplicate = race_record is not None and not file_anyway
            if is_duplicate:
                dest_path = _route_review_duplicate(
                    item=item,
                    source_path=source_path,
                    desired_name=desired_name,
                    file_hash=file_hash,
                    config=config,
                    jsonl_path=jsonl_path,
                    csv_path=csv_path,
                )
            else:
                # Update PDF metadata in-place before moving if PDF
                if source_path.suffix.lower() == ".pdf":
                    try:
                        data = source_path.read_bytes()
                        process_pdf_metadata_and_rotation(
                            pdf_path=source_path,
                            output_path=source_path,
                            title=clean_desc,
                            # A status notice is not a summary: keep the
                            # document's own subject.
                            subject=(
                                None
                                if _is_boilerplate_summary(item.summary)
                                else item.summary
                            ),
                            keywords=[item.document_type, normalized_folder],
                        )
                        # Before the move: a retry finds the PDF already unlocked.
                        if b"/Encrypt" in data and not is_signed_pdf(data):
                            item.unlocked = True
                            logger.warning(
                                "Copy and print restrictions removed: %s",
                                item.filename,
                            )
                    except Exception as e:  # noqa: BLE001 - metadata is best-effort
                        logger.warning(
                            "Could not update metadata during review filing: %s", e
                        )

                if item.listed_stat and item.file_path.exists():
                    st = item.file_path.stat()
                    item.listed_stat = (st.st_size, st.st_mtime_ns)
                # Before the move: a filed PDF that cannot be read must not turn a
                # finished filing into an error.
                filed_hash = compute_file_sha256(source_path)
                # Move file atomically to destination
                dest_path = _move_document(
                    source_path,
                    dest_dir,
                    desired_name,
                    staged=converted_pdf is not None,
                )

                audit_logger = AuditLogger(
                    jsonl_path=jsonl_path,
                    csv_path=csv_path,
                    mirror_csv_path=config.mirror_csv_path,
                )
                reviewed_entry = _build_review_audit_entry(
                    item,
                    status="REVIEWED",
                    sha256=file_hash,
                    new_filename=dest_path.name,
                    destination_folder=normalized_folder,
                    destination_path=str(dest_path),
                )
                reviewed_entry["filed_sha256"] = filed_hash
                audit_logger.log_scan(reviewed_entry)

                # Self-improving memory: index the human-corrected filing under
                # the operations lock so the next similar scan retrieves it.
                # Best-effort: an index failure must not fail the filing.
                if config.rag_memory_enabled:
                    try:
                        indexed = bool(
                            MemoryStore(
                                memory_db_path_for(jsonl_path.parent),
                                config.fallback_folder,
                            ).index_record(reviewed_entry)
                        )
                    except Exception as e:  # noqa: BLE001 - memory never breaks filing
                        logger.warning("RAG memory index failed: %s", e)

                # Save keyword hint if requested (best-effort: a hint failure must
                # not misreport an already-completed filing as failed).
                if keyword_hint and str(keyword_hint).strip():
                    h_path = hints_path or get_default_hints_path()
                    try:
                        add_folder_hint(
                            normalized_folder, keyword_hint.strip(), hints_path=h_path
                        )
                        logger.info(
                            "Added keyword hint '%s' for folder '%s'",
                            keyword_hint.strip(),
                            normalized_folder,
                        )
                    except (OSError, ValueError) as e:
                        logger.warning(
                            "Could not save keyword hint for %s: %s",
                            normalized_folder,
                            e,
                        )

        # Report the real indexing outcome outside the operations lock so callers
        # (CLI/GUI) only claim a learned filing when one actually happened. An
        # example for a folder that the scan never lists has no effect.
        discoverable = folder_is_discoverable(
            normalized_folder, config.max_folder_depth
        )
        if on_indexed is not None:
            on_indexed(indexed and discoverable)

        if converted_pdf is not None:
            # The image was converted and its PDF filed; the consumed original
            # must not linger in _Review_Needed and reappear in the queue.
            _remove_leftover(item.file_path)
    finally:
        if converted_pdf is not None:
            _remove_leftover(converted_pdf)

    if discoverable and not is_duplicate:
        _announce_folder(normalized_folder, config, jsonl_path.parent)
    logger.info("Reviewed and filed scan: %s -> %s", item.filename, dest_path)
    return dest_path


def dismiss_review_item(
    item: ReviewItem,
    history_jsonl: Path | None = None,
    history_csv: Path | None = None,
    lock_path: Path | None = None,
    mirror_csv_path: Path | None = None,
    docs_root: Path | None = None,
) -> bool:
    """Safely delete an unwanted or corrupt item from review needed.

    Args:
        item: ReviewItem to dismiss.
        history_jsonl: Optional custom path to history.jsonl.
        history_csv: Optional custom path to history.csv.
        lock_path: Optional custom path to operations.lock.
        mirror_csv_path: Optional path to the Documents mirror CSV.
        docs_root: Optional managed Documents root; when supplied, the item must
            resolve inside it or ``ValueError`` is raised (invariant G).

    Returns:
        Whether the file was deleted; False if it was already gone.
    """
    if docs_root is not None and not item.file_path.resolve().is_relative_to(
        docs_root.resolve()
    ):
        raise ValueError(
            f"Review item '{item.file_path}' is outside documents root '{docs_root}'"
        )

    op_lock = lock_path or (get_default_app_dir() / OPERATIONS_LOCK_FILENAME)
    with interprocess_file_lock(op_lock):
        try:
            item.file_path.stat()
        except FileNotFoundError:
            logger.info("%s is already gone; nothing was deleted", item.file_path)
            return False
        _check_still_listed(item)
        remove_file(item.file_path)

        app_dir = get_default_app_dir()
        audit_logger = AuditLogger(
            jsonl_path=history_jsonl or (app_dir / HISTORY_JSONL_NAME),
            csv_path=history_csv or (app_dir / HISTORY_CSV_NAME),
            mirror_csv_path=mirror_csv_path,
        )
        audit_logger.log_scan(
            _build_review_audit_entry(
                item,
                status=STATUS_DISMISSED,
                sha256=item.sha256 or "UNKNOWN",
                new_filename="",
                destination_folder="",
                destination_path="",
            )
        )
    logger.info("Dismissed and deleted unneeded scan: %s", item.filename)
    return True
