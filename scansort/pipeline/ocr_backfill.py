"""In-place OCR backfill for already-filed PDFs (searchable-archive retrofit)."""

import contextlib
import logging
import os
import shutil
import sys
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from scansort.core.config import AppConfig, resolve_folder
from scansort.core.constants import (
    LOG_FILENAME,
    OPERATIONS_LOCK_FILENAME,
    STATUS_FAILED,
    STATUS_OCR_BACKFILLED,
)
from scansort.core.fs import interprocess_file_lock
from scansort.document.metadata import is_signed_pdf
from scansort.document.ocr import (
    OCR_ENGINE_NAME,
    OcrError,
    OcrPasswordError,
    OcrUnavailableError,
    needs_ocr,
    ocr_pdf_inplace,
)
from scansort.logging import AuditLogger
from scansort.pipeline.dispatcher import (
    move_into,
    resolve_collision,
    resolve_destination_dir,
)
from scansort.pipeline.hasher import compute_file_sha256
from scansort.platform.notifications import (
    notify_filing_failed,
    notify_ocr_failed,
    notify_ocr_skipped,
    ocr_skipped_message,
)

logger = logging.getLogger(__name__)
_SYSTEM_FOLDERS = frozenset({"$recycle.bin", "system volume information"})


@dataclass
class OcrBackfillResult:
    """Outcome of an OCR backfill run.

    ``skipped`` counts PDFs that are searchable already, ``signed`` those left alone
    because of a digital signature, and ``unlocked`` the processed ones that lost
    their copy and print restrictions. ``in_review`` lists named targets that wait in
    the review folder.
    """

    candidates: list[Path] = field(default_factory=list)
    processed: list[Path] = field(default_factory=list)
    failed: list[Path] = field(default_factory=list)
    in_review: list[Path] = field(default_factory=list)
    skipped: int = 0
    signed: int = 0
    unlocked: int = 0


def _is_hidden_or_system(name: str) -> bool:
    """Return True for ``._`` companions, trash and version folders, and the like."""
    return name.startswith((".", "~")) or name.lower() in _SYSTEM_FOLDERS


def _collect_pdfs(
    targets: Sequence[Path],
    documents_root: Path,
    excluded_dirs: Sequence[Path] = (),
) -> list[Path]:
    """Return de-duplicated PDF paths from explicit targets or the documents root."""
    seen: set[Path] = set()
    result: list[Path] = []
    excluded_resolved = {d.resolve() for d in excluded_dirs}

    def _add(candidate: Path) -> None:
        resolved = candidate.resolve()
        if (
            resolved not in seen
            and resolved.is_file()
            and resolved.suffix.lower() == ".pdf"
            and not any(resolved.is_relative_to(ex) for ex in excluded_resolved)
        ):
            seen.add(resolved)
            result.append(resolved)

    roots = [target for target in targets if target] or [documents_root]
    for root in roots:
        if root.is_dir():
            resolved_root = root.resolve()
            stack: list[Path] = [root]
            while stack:
                current = stack.pop()
                try:
                    with os.scandir(current) as it:
                        entries = sorted(it, key=lambda e: e.name)
                except OSError:
                    continue
                subdirs: list[Path] = []
                for entry in entries:
                    if entry.is_symlink() or _is_hidden_or_system(entry.name):
                        continue
                    entry_path = Path(entry.path)
                    if entry.is_dir(follow_symlinks=False):
                        try:
                            resolved_dir = entry_path.resolve()
                        except OSError:
                            continue
                        if (
                            resolved_dir in excluded_resolved
                            or not resolved_dir.is_relative_to(resolved_root)
                        ):
                            continue
                        subdirs.append(entry_path)
                    elif entry.name.lower().endswith(".pdf") and entry.is_file(
                        follow_symlinks=False
                    ):
                        try:
                            resolved_file = entry_path.resolve()
                        except OSError:
                            continue
                        if resolved_file.is_relative_to(resolved_root):
                            _add(resolved_file)
                # Push in reverse sorted order so LIFO yields sorted traversal.
                stack.extend(reversed(subdirs))
        else:
            _add(root)
    return sorted(result)


def _relative_folder(pdf: Path, documents_root: Path) -> str:
    try:
        relative = pdf.parent.relative_to(resolve_folder(documents_root))
    except ValueError:
        return ""
    return "" if relative == Path(".") else str(relative).replace("\\", "/")


def _size_and_time(pdf: Path) -> tuple[int, int]:
    """Return what shows cheaply that another program has saved the PDF."""
    st = pdf.stat()
    return st.st_size, st.st_mtime_ns


def run_ocr_backfill(
    config: AppConfig,
    app_dir: Path,
    targets: Sequence[Path] | None = None,
    *,
    dry_run: bool = False,
    limit: int | None = None,
    language: str | None = None,
    audit_logger: AuditLogger | None = None,
    progress: Callable[[str], None] | None = None,
) -> OcrBackfillResult:
    """Retrofit OCR text layers into filed PDFs, preserving metadata.

    Args:
        config: Active application configuration.
        app_dir: Application data directory (holds ``operations.lock`` and audits).
        targets: Explicit PDF files/directories; defaults to ``config.documents_root``.
        dry_run: When True, list candidates without mutating anything.
        limit: Maximum number of PDFs to change or to move to review. Those that stay
            as they are, such as PDFs without recognisable text, do not count.
        language: Tesseract language code; defaults to ``config.ocr_language``.
        audit_logger: Optional logger override (tests); otherwise app-dir audits.
        progress: Optional callback receiving a human-readable line per candidate.

    Returns:
        Aggregated :class:`OcrBackfillResult`.

    Raises:
        OcrUnavailableError: If the OCR engine cannot be used; no PDF is to blame.
    """

    def _emit(message: str) -> None:
        if progress is not None:
            try:
                progress(message)
            except (OSError, ValueError) as e:
                logger.debug("Could not print progress: %s", e)

    def _handle_failure(
        pdf: Path, error: OcrError | OSError, before: tuple[int, int] | None
    ) -> bool:
        """Report a failed PDF and return True when it goes to the review folder."""
        dest = _route_backfill_failure(
            pdf,
            app_dir,
            review_dir,
            config,
            audit,
            error=error,
            before=before,
            dry_run=dry_run,
        )
        result.failed.append(pdf)
        if dest is not None:
            folder = _relative_folder(dest, config.documents_root)
            verb = "would move" if dry_run else "moved"
            outcome = f"{verb} to {folder}/{dest.name}"
        else:
            outcome = "not moved"
            if not dry_run:
                notify_ocr_failed(
                    pdf.name,
                    str(error),
                    folder_path=pdf.parent,
                    log_path=app_dir / LOG_FILENAME,
                )
        _emit(f"FAILED: {pdf.name} ({error}); {outcome}")
        return dest is not None

    audit = audit_logger or AuditLogger(
        jsonl_path=app_dir / "history.jsonl",
        csv_path=app_dir / "history.csv",
        mirror_csv_path=config.mirror_csv_path,
    )
    lock_path = app_dir / OPERATIONS_LOCK_FILENAME
    ocr_language = language or config.ocr_language
    result = OcrBackfillResult()

    review_dir = resolve_destination_dir(config.documents_root, config.fallback_folder)
    for target in targets or []:
        if target.resolve().is_relative_to(review_dir):
            result.in_review.append(target)
            folder = str(config.fallback_folder).replace("\\", "/")
            _emit(ocr_skipped_message(target.name, folder)[1])
            if not dry_run:
                notify_ocr_skipped(target.name, folder, folder_path=review_dir)
    candidates = _collect_pdfs(
        list(targets or []),
        config.documents_root,
        excluded_dirs=(review_dir,),
    )

    changed = 0
    for pdf in candidates:
        if limit is not None and changed >= limit:
            break
        before: tuple[int, int] | None = None
        try:
            before = _size_and_time(pdf)
            requires = needs_ocr(pdf)
            signed = requires and is_signed_pdf(pdf.read_bytes())
        except (OcrError, OSError) as e:
            if _handle_failure(pdf, e, before):
                changed += 1
            continue
        if not requires:
            result.skipped += 1
            continue
        if signed:
            result.signed += 1
            _emit(f"Digitally signed (left unchanged): {pdf.name}")
            continue

        result.candidates.append(pdf)

        if dry_run:
            changed += 1
            _emit(f"[DRY RUN] Would make searchable: {pdf}")
            continue

        tmp_out: Path | None = None
        try:
            hash_before = compute_file_sha256(pdf)
            # Short, so that it fits wherever the name of the PDF itself fits.
            tmp_out = pdf.with_name(f".{uuid.uuid4().hex[:8]}.tmp")
            _, confidence = ocr_pdf_inplace(
                pdf, language=ocr_language, output_path=tmp_out
            )
            if confidence is None:
                _emit(f"No searchable text found (left unchanged): {pdf.name}")
                continue
            if sys.platform != "win32":  # there it could make the file read-only
                with contextlib.suppress(OSError):
                    shutil.copymode(pdf, tmp_out)
            restricted = b"/Encrypt" in pdf.read_bytes()
            new_hash = compute_file_sha256(tmp_out)
            with interprocess_file_lock(lock_path):
                # Directly before the replace, which would overwrite a newer version.
                original_hash = compute_file_sha256(pdf)
                if original_hash != hash_before or _size_and_time(pdf) != before:
                    _emit(f"Changed during OCR (left unchanged): {pdf.name}")
                    continue
                os.replace(tmp_out, pdf)
                audit.log_scan(
                    {
                        "sha256": new_hash,
                        "original_sha256": original_hash,
                        "original_filename": pdf.name,
                        "original_path": str(pdf),
                        "new_filename": pdf.name,
                        "destination_folder": _relative_folder(
                            pdf, config.documents_root
                        ),
                        "destination_path": str(pdf),
                        "summary": "OCR text layer embedded in filed PDF.",
                        "status": STATUS_OCR_BACKFILLED,
                        "ocr_engine": OCR_ENGINE_NAME,
                        "ocr_confidence": confidence,
                        "ocr_language": ocr_language,
                    }
                )
            changed += 1
            result.processed.append(pdf)
            _emit(f"Made searchable: {pdf.name}")
            if restricted:
                result.unlocked += 1
                logger.warning("Copy and print restrictions removed: %s", pdf)
                _emit(f"Copy and print restrictions removed: {pdf.name}")
        except OcrUnavailableError:
            raise  # every other PDF would fail as well
        except (OcrError, OSError) as e:
            if _handle_failure(pdf, e, before):
                changed += 1
        finally:
            if tmp_out is not None:
                try:
                    tmp_out.unlink(missing_ok=True)
                except OSError as e:
                    logger.warning("Could not delete temporary file %s: %s", tmp_out, e)

    return result


def _route_backfill_failure(
    pdf: Path,
    app_dir: Path,
    review_dir: Path,
    config: AppConfig,
    audit: AuditLogger,
    error: OcrError | OSError,
    before: tuple[int, int] | None,
    dry_run: bool = False,
) -> Path | None:
    """Move an un-OCRable filed PDF to the review folder with a FAILED audit.

    The PDF stays where it is when ScanSort never filed it, when it only lacks its
    password, when the disk or another program is the cause, or when it no longer has
    the size and time stamp *before*, because then another version has failed.

    Returns:
        The new path, in a dry run the planned one, or None if the PDF stays.
    """
    logger.error("OCR backfill failed for %s: %s", pdf, error)
    if (
        isinstance(error, (OcrPasswordError, OSError))
        or isinstance(error.__cause__, OSError)
        or not pdf.is_relative_to(resolve_folder(config.documents_root))
    ):
        return None
    if dry_run:
        return resolve_collision(review_dir, pdf.name)
    reason = str(error)
    lock_path = app_dir / OPERATIONS_LOCK_FILENAME
    dest: Path | None = None
    try:
        with interprocess_file_lock(lock_path):
            if _size_and_time(pdf) != before:
                logger.warning("%s has changed since; it stays where it is.", pdf)
                return None
            dest = move_into(pdf, review_dir, pdf.name)
            audit.log_scan(
                {
                    "sha256": "UNKNOWN",
                    "original_filename": pdf.name,
                    "original_path": str(pdf),
                    "new_filename": dest.name,
                    "destination_folder": _relative_folder(dest, config.documents_root),
                    "destination_path": str(dest),
                    "summary": (
                        f"OCR backfill failed; routed to review folder ({reason})."
                    ),
                    "status": STATUS_FAILED,
                }
            )
        logger.info("Moved %s to %s.", pdf, dest)
        notify_filing_failed(
            pdf.name,
            str(config.fallback_folder).replace("\\", "/"),
            reason,
            folder_path=review_dir,
            log_path=app_dir / LOG_FILENAME,
        )
    except (OSError, ValueError) as e:
        logger.error(
            "Could not route %s to review folder after OCR failure: %s", pdf, e
        )
    return dest
