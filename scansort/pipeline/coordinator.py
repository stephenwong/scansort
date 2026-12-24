"""End-to-end processing pipeline for incoming scanned documents."""

import logging
import queue
import shutil
import threading
import uuid
from pathlib import Path
from typing import Any

from scansort.classification.client import GeminiClassifier
from scansort.classification.hints import load_folder_hints
from scansort.classification.memory import (
    MemoryStore,
    build_retrieval_query,
    compute_folder_thresholds_cached,
    memory_db_path_for,
    memory_lock_path_for,
)
from scansort.classification.models import DocumentClassification, sanitize_date
from scansort.classification.taxonomy import FolderMapper
from scansort.core.config import AppConfig, get_default_app_dir
from scansort.core.constants import (
    BLANK_SCANS_DIR,
    FOLDER_MAP_FILENAME,
    HINTS_FILENAME,
    HISTORY_CSV_NAME,
    HISTORY_JSONL_NAME,
    LOG_FILENAME,
    MAX_MEMORY_EXAMPLES,
    MEMORY_BACKFILL_LIMIT,
    MEMORY_MIN_SIMILARITY,
    REVIEW_NEEDED_DIR,
    SCAN_STABILITY_POLL_INTERVAL_S,
    SCAN_STABILITY_TIMEOUT_S,
    SCAN_STABLE_COUNT,
    STATUS_DUPLICATE,
    STATUS_FAILED,
    STATUS_SUCCESS,
)
from scansort.core.fs import interprocess_file_lock
from scansort.document.converter import convert_to_pdf
from scansort.document.metadata import process_pdf_metadata_and_rotation
from scansort.document.ocr import (
    OCR_ENGINE_NAME,
    OcrError,
    has_ocr_support,
    ocr_pdf_inplace,
)
from scansort.document.preview import is_pdf_blank, open_unlocked_pdf
from scansort.logging import AuditLogger
from scansort.pipeline.dispatcher import (
    OPERATIONS_LOCK_FILENAME,
    dispatch_file,
    resolve_collision,
    resolve_destination_dir,
    resolve_duplicates_dir,
)
from scansort.pipeline.hasher import check_duplicate, compute_file_sha256
from scansort.pipeline.stabilizer import wait_for_file_stability
from scansort.pipeline.worker import run_pipeline_worker
from scansort.platform.notifications import (
    notify_file_filed,
    notify_filing_failed,
    notify_memory_learned,
    notify_scan_stranded,
)

logger = logging.getLogger(__name__)


class ScanSortPipeline:
    """End-to-end processing pipeline for incoming scanned documents."""

    def __init__(
        self,
        config: AppConfig,
        app_dir: Path | None = None,
        classifier: GeminiClassifier | None = None,
    ) -> None:
        self.config = config
        self.app_dir = app_dir or get_default_app_dir()
        self.app_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir = self.app_dir / "tmp"
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.operations_lock = self.app_dir / OPERATIONS_LOCK_FILENAME
        self.memory_db_path = memory_db_path_for(self.app_dir)
        self.memory_lock_path = memory_lock_path_for(self.app_dir)

        self.classifier = classifier or GeminiClassifier(model=config.gemini_model)
        self.hints_path = self.app_dir / HINTS_FILENAME
        self.folder_mapper = FolderMapper(
            docs_root=config.documents_root,
            cache_path=self.app_dir / FOLDER_MAP_FILENAME,
            hints_path=self.hints_path,
            max_depth=config.max_folder_depth,
            fallback_folder=config.fallback_folder,
        )

        self.audit_logger = AuditLogger(
            jsonl_path=self.app_dir / HISTORY_JSONL_NAME,
            csv_path=self.app_dir / HISTORY_CSV_NAME,
            mirror_csv_path=config.mirror_csv_path,
        )

    def update_config(self, new_config: AppConfig) -> None:
        """Update active configuration and propagate changes to sub-components."""
        self.config = new_config
        self.folder_mapper.docs_root = new_config.documents_root
        self.folder_mapper.max_depth = new_config.max_folder_depth
        self.folder_mapper.fallback_folder = new_config.fallback_folder
        self.folder_mapper.refresh()

        if self.classifier.model != new_config.gemini_model:
            self.classifier.model = new_config.gemini_model
            self.classifier._client = None

        self.audit_logger.mirror_csv_path = new_config.mirror_csv_path

    def _relative_posix_folder(
        self, path: Path, config: AppConfig | None = None
    ) -> str:
        """Return *path* relative to the documents root as a POSIX-style string."""
        cfg = config or self.config
        return str(path.relative_to(cfg.documents_root.resolve())).replace("\\", "/")

    def _transfer_file(self, source: Path, dest: Path, preserve_source: bool) -> None:
        """Move (or copy) *source* to *dest*, discarding a partial destination on failure."""
        try:
            if preserve_source:
                shutil.copy2(str(source), str(dest))
            else:
                shutil.move(str(source), str(dest))
        except OSError:
            try:
                dest.unlink(missing_ok=True)
            except OSError as cleanup_err:
                logger.warning(
                    "Could not remove partial destination %s: %s", dest, cleanup_err
                )
            raise

    def _build_audit_entry(
        self,
        file_hash: str,
        file_path: Path,
        destination_path: Path,
        destination_folder: str,
        summary: str,
        status: str,
        classification: DocumentClassification | None = None,
        ocr_engine: str | None = None,
        ocr_confidence: float | None = None,
    ) -> dict[str, Any]:
        """Build a standardized audit log entry dictionary."""
        entry: dict[str, Any] = {
            "sha256": file_hash,
            "original_filename": file_path.name,
            "original_path": str(file_path),
            "new_filename": destination_path.name,
            "destination_folder": destination_folder,
            "destination_path": str(destination_path),
            "summary": summary,
            "status": status,
        }
        if ocr_engine is not None:
            entry["ocr_engine"] = ocr_engine
        if ocr_confidence is not None:
            entry["ocr_confidence"] = float(ocr_confidence)
        if classification is not None:
            entry["gemini_model"] = self.classifier.model
            entry["confidence"] = float(classification.confidence)
            entry["document_type"] = classification.document_type
            if classification.folder_reasoning.strip():
                entry["folder_reasoning"] = classification.folder_reasoning.strip()
            if classification.suggested_folder.strip():
                entry["suggested_folder"] = classification.suggested_folder.strip()
            if classification.routing_rationale.strip():
                entry["routing_rationale"] = classification.routing_rationale.strip()
            if (
                classification.prompt_tokens
                or classification.candidates_tokens
                or classification.thoughts_tokens
            ):
                tokens_payload: dict[str, int] = {
                    "prompt": classification.prompt_tokens,
                    "candidates": classification.candidates_tokens,
                    "total": classification.total_tokens,
                }
                if classification.cached_tokens > 0:
                    tokens_payload["cached"] = classification.cached_tokens
                if classification.thoughts_tokens > 0:
                    tokens_payload["thoughts"] = classification.thoughts_tokens
                entry["tokens"] = tokens_payload
            # estimated_cost_usd may be a preformatted cost string; only numeric
            # values are recorded in the machine-readable audit entry.
            if isinstance(classification.estimated_cost_usd, (int, float)):
                entry["estimated_cost_usd"] = float(classification.estimated_cost_usd)
        return entry

    def _route_duplicate(
        self,
        file_path: Path,
        file_hash: str,
        existing_record: dict[str, Any],
        preserve_source: bool = False,
        config: AppConfig | None = None,
    ) -> Path:
        """Route a detected duplicate scan to the duplicates review folder."""
        cfg = config or self.config
        logger.info(
            "Duplicate scan detected for %s (hash: %s).",
            file_path.name,
            file_hash[:8],
        )
        clean_fallback = cfg.fallback_folder.strip("/\\")
        dup_dest_dir = resolve_duplicates_dir(cfg.documents_root, clean_fallback)

        desired_dup_name = file_path.name

        if cfg.dry_run:
            dup_dest = resolve_collision(dup_dest_dir, desired_dup_name)
            logger.info(
                "[DRY RUN] Would route duplicate %s -> %s",
                file_path.name,
                dup_dest,
            )
            return dup_dest

        with interprocess_file_lock(self.operations_lock):
            dup_dest = resolve_collision(dup_dest_dir, desired_dup_name)
            dup_dest_dir.mkdir(parents=True, exist_ok=True)
            self._transfer_file(file_path, dup_dest, preserve_source)

        folder_str = self._relative_posix_folder(dup_dest_dir, cfg)
        summary_str = (
            f"Duplicate scan of {existing_record.get('new_filename', 'previous file')}"
        )
        self.audit_logger.log_scan(
            self._build_audit_entry(
                file_hash=file_hash,
                file_path=file_path,
                destination_path=dup_dest,
                destination_folder=folder_str,
                summary=summary_str,
                status=STATUS_DUPLICATE,
            )
        )
        return dup_dest

    def _stage_to_temp(self, file_path: Path) -> Path | None:
        """Stage incoming scan into isolated application temporary directory."""
        is_original_image = file_path.suffix.lower() != ".pdf"
        tmp_pdf_name = f"{file_path.stem}_{uuid.uuid4().hex[:8]}.pdf"
        staging_pdf = self.tmp_dir / tmp_pdf_name

        try:
            if is_original_image:
                return convert_to_pdf(file_path, output_path=staging_pdf)
            shutil.copy2(str(file_path), str(staging_pdf))
            return staging_pdf
        except (ValueError, OSError) as e:
            logger.error("Failed to stage %s to temporary PDF: %s", file_path.name, e)
            staging_pdf.unlink(missing_ok=True)
            return None

    def _classify_scan(
        self,
        staging_pdf: Path,
        original_name: str = "",
        config: AppConfig | None = None,
    ) -> tuple[DocumentClassification, str | None]:
        """Query Gemini to classify the staged PDF against taxonomy and hints.

        Returns ``(classification, memory_note)``. The note is returned rather
        than stored on the instance so concurrent ``process_file`` calls on one
        shared pipeline (watcher worker, tray, drop zone) cannot leak a note
        into another file's toast.
        """
        cfg = config or self.config
        staging_reader = open_unlocked_pdf(staging_pdf)
        if is_pdf_blank(staging_pdf, reader=staging_reader):
            blank_target = f"{REVIEW_NEEDED_DIR}/{BLANK_SCANS_DIR}"
            logger.info(
                "Blank scan detected locally for '%s' -> routing to %s ($0 API cost).",
                original_name or staging_pdf.name,
                blank_target,
            )
            return (
                DocumentClassification(
                    document_date=sanitize_date(None),
                    description="Blank_Scan",
                    target_folder=blank_target,
                    suggested_folder=blank_target,
                    confidence=1.0,
                    orientation_correction=0,
                    document_type="Blank",
                    summary="Blank scan detected locally before classification.",
                    folder_reasoning="All pages verified blank locally.",
                    routing_rationale=f"Blank scan detected locally -> routed to {blank_target}.",
                    estimated_cost_usd=0.0,
                ),
                None,
            )

        taxonomy = self.folder_mapper.get_taxonomy()
        hints = load_folder_hints(self.hints_path)
        examples, folder_thresholds, memory_note = self._retrieve_memory_context(
            staging_pdf, original_name, taxonomy, cfg, reader=staging_reader
        )
        classification = self.classifier.classify_document(
            staging_pdf,
            taxonomy=taxonomy,
            hints=hints,
            examples=examples,
            folder_thresholds=folder_thresholds,
        )
        return classification, memory_note

    def _retrieve_memory_context(
        self,
        staging_pdf: Path,
        original_name: str,
        taxonomy: list[str],
        cfg: AppConfig,
        *,
        reader: object | None = None,
    ) -> tuple[list | None, dict[str, float] | None, str | None]:
        """Return ``(examples, folder_thresholds, memory_note)`` for the prompt.

        Returns ``(None, None, None)`` when memory is disabled, the store is
        empty, or anything fails: retrieval is best-effort and must never break
        a filing. The one-time history backfill runs under the dedicated index
        lock (never the dispatch lock) with a row cap; per-file indexing
        happens inside the dispatch critical section instead.
        """
        if not cfg.rag_memory_enabled:
            return None, None, None
        try:
            # Thresholds derive from correction history (not the vector store),
            # so compute them even when the store is empty; otherwise a valid
            # calibrated bar is silently dropped.
            thresholds = compute_folder_thresholds_cached(self.audit_logger.jsonl_path)
            if taxonomy:
                allowed = {item.lower() for item in taxonomy}
                thresholds = {
                    folder: value
                    for folder, value in thresholds.items()
                    if folder.lower() in allowed
                }
            store = MemoryStore(self.memory_db_path)
            backfilled = 0
            if not cfg.dry_run:
                # The one-time backfill writes persistent state: a read-only
                # dry run must never create the vector database.
                with interprocess_file_lock(self.memory_lock_path):
                    pre_count = store.count()
                    if pre_count == 0:
                        backfilled = store.backfill_from_history(
                            self.audit_logger.jsonl_path, limit=MEMORY_BACKFILL_LIMIT
                        )
                has_examples = (pre_count + backfilled) > 0
            else:
                has_examples = store.count() > 0
            if backfilled > 0:
                # Fire the toast after releasing the index lock: show_toast can
                # block (WinRT backend) and must not extend the lock hold.
                notify_memory_learned(backfilled)
            if not has_examples:
                return None, (thresholds or None), None
            query = build_retrieval_query(
                staging_pdf,
                original_name,
                ocr_language=cfg.ocr_language,
                # The coordinator already embedded a text layer when OCR is on;
                # do not run a second full Tesseract pass for the query.
                allow_ocr_skim=not cfg.ocr_enabled,
                reader=reader,
            )
            if not query.strip():
                return None, (thresholds or None), None
            examples = store.search(
                query,
                k=MAX_MEMORY_EXAMPLES,
                min_similarity=MEMORY_MIN_SIMILARITY,
                taxonomy=taxonomy,
            )
            note = f"matched {len(examples)} past filing(s)" if examples else None
            return (examples or None), (thresholds or None), note
        except Exception as e:  # noqa: BLE001 - RAG memory is best-effort
            logger.warning(
                "RAG memory retrieval failed for %s: %s", staging_pdf.name, e
            )
            return None, None, None

    def _apply_metadata_and_dispatch(
        self,
        staging_pdf: Path,
        file_path: Path,
        classification: DocumentClassification,
        file_hash: str,
        preserve_source: bool = False,
        config: AppConfig | None = None,
        ocr_engine: str | None = None,
        ocr_confidence: float | None = None,
        memory_note: str | None = None,
    ) -> Path:
        """Apply rotation, embed metadata, dispatch to destination, and write audit record.

        ``memory_note`` is this call's own retrieval summary (never shared
        instance state) used only as the filing toast detail.
        """
        cfg = config or self.config
        keywords = [classification.document_type, classification.target_folder]
        process_pdf_metadata_and_rotation(
            pdf_path=staging_pdf,
            orientation_angle=classification.orientation_correction,
            title=classification.description,
            subject=classification.summary,
            keywords=keywords,
        )

        # Re-check for a duplicate inside the cross-process lock immediately
        # before dispatch: while this process was classifying (a Gemini call),
        # another process may have filed identical content, so dedup must be
        # atomic with the move. The SUCCESS audit record is committed inside the
        # same critical section (F76) so the next process's dedup check observes
        # it before the lock is released.
        with interprocess_file_lock(self.operations_lock):
            race_record = check_duplicate(file_hash, self.audit_logger.jsonl_path)
            if race_record is not None:
                final_dest = None
            else:
                final_dest = dispatch_file(
                    staging_pdf,
                    cfg.documents_root,
                    classification,
                    lock_path=None,
                )
                folder_str = self._relative_posix_folder(final_dest.parent, cfg)
                entry = self._build_audit_entry(
                    file_hash=file_hash,
                    file_path=file_path,
                    destination_path=final_dest,
                    destination_folder=folder_str,
                    summary=classification.summary,
                    status=STATUS_SUCCESS,
                    classification=classification,
                    ocr_engine=ocr_engine,
                    ocr_confidence=ocr_confidence,
                )
                self.audit_logger.log_scan(entry)
                if cfg.rag_memory_enabled:
                    try:
                        MemoryStore(self.memory_db_path).index_record(entry)
                    except Exception as e:  # noqa: BLE001 - memory never breaks filing
                        logger.warning("RAG memory index failed: %s", e)

        if race_record is not None:
            return self._route_duplicate(
                file_path,
                file_hash,
                race_record,
                preserve_source=preserve_source,
                config=cfg,
            )

        # Remove original file from drop folder if not preserving source
        if (
            not preserve_source
            and file_path.exists()
            and file_path.resolve() != final_dest.resolve()
        ):
            try:
                file_path.unlink()
            except OSError as e:
                logger.warning(
                    "Could not remove source file %s after dispatch: %s",
                    file_path,
                    e,
                )

        logger.info("Successfully filed scan: %s -> %s", file_path.name, final_dest)
        notify_file_filed(
            final_dest.name,
            folder_str,
            folder_path=final_dest.parent,
            detail=memory_note,
        )
        return final_dest

    def process_file(
        self, file_path: Path, preserve_source: bool = False
    ) -> Path | None:
        """Process an incoming scan file through the full classification pipeline.

        Args:
            file_path: Absolute path to the incoming file.
            preserve_source: If True, do not remove the original source file.

        Returns:
            Destination Path if filed successfully, or None if skipped/failed.
        """
        # 1. Wait for file write stabilization (Rule 3.C). The quiet window is
        # ~1s: advisory lock probes cannot detect plain write()-based writers
        # (scanner drivers, SMB), so size quiescence is the effective guard.
        # Snapshot the config once: a hot-reload from the tray thread must not
        # redirect or desync an in-flight filing (F02).
        config = self.config
        snapshot = self._stabilize_and_snapshot(file_path)
        if snapshot is None:
            return None
        source_size, source_mtime_ns = snapshot

        staging_pdf: Path | None = None
        try:
            # 2. SHA-256 Duplicate Check (Rule 3.D)
            file_hash = compute_file_sha256(file_path)
            existing_record = check_duplicate(file_hash, self.audit_logger.jsonl_path)
            if existing_record:
                return self._route_duplicate(
                    file_path,
                    file_hash,
                    existing_record,
                    preserve_source=preserve_source,
                    config=config,
                )

            # 3. Stage incoming scan into isolated app temporary directory upfront (Rule 3.H)
            staging_pdf = self._stage_to_temp(file_path)
            if staging_pdf is None:
                self._route_failed_to_review(
                    file_path,
                    reason="Failed to stage file to temporary PDF",
                    preserve_source=preserve_source,
                    config=config,
                )
                return None

            # 4. Embed an invisible OCR text layer before multimodal analysis so
            # the filed PDF is Ctrl+F-able (invariant E/F). OCR mutates only the
            # isolated staging copy; failures route to review like any staging error.
            ocr_engine: str | None = None
            ocr_confidence: float | None = None
            if config.ocr_enabled:
                if has_ocr_support():
                    try:
                        _, ocr_confidence = ocr_pdf_inplace(
                            staging_pdf, language=config.ocr_language
                        )
                    except OcrError as e:
                        logger.error("OCR failed for %s: %s", file_path.name, e)
                        self._route_failed_to_review(
                            file_path,
                            reason=f"OCR failed: {e}",
                            preserve_source=preserve_source,
                            config=config,
                        )
                        return None
                    if ocr_confidence is not None:
                        ocr_engine = OCR_ENGINE_NAME
                else:
                    logger.warning(
                        "OCR is enabled but tesseract was not found; filing %s "
                        "without a text layer.",
                        file_path.name,
                    )

            # 5. Multimodal analysis and classification via Gemini
            classification, memory_note = self._classify_scan(
                staging_pdf, file_path.name, config
            )

            # 6. Dry-Run Verification before any file mutation or metadata writing
            if config.dry_run:
                target_dir = resolve_destination_dir(
                    config.documents_root, classification.target_folder
                )
                desired_name = classification.target_filename
                simulated_dest = resolve_collision(target_dir, desired_name)
                logger.info(
                    "[DRY RUN] Would file %s -> %s", file_path.name, simulated_dest
                )
                return simulated_dest

            # Re-verify the source is unchanged since stabilization before
            # dispatching; a writer that resumed mid-processing must not have
            # its partial snapshot filed.
            if self._source_changed_since_snapshot(
                file_path, source_size, source_mtime_ns
            ):
                logger.warning(
                    "File %s changed while processing. Deferring until stable.",
                    file_path.name,
                )
                return None

            # 7-9. Apply rotation, embed metadata, atomic dispatch, and record audit log
            return self._apply_metadata_and_dispatch(
                staging_pdf=staging_pdf,
                file_path=file_path,
                classification=classification,
                file_hash=file_hash,
                preserve_source=preserve_source,
                config=config,
                ocr_engine=ocr_engine,
                ocr_confidence=ocr_confidence,
                memory_note=memory_note,
            )

        except Exception as e:  # noqa: BLE001 - Catch unexpected processing errors to prevent pipeline crashing
            logger.error("Failed to process scan %s: %s", file_path.name, e)
            self._route_failed_to_review(
                file_path,
                reason=str(e),
                preserve_source=preserve_source,
                config=config,
            )
            return None

        finally:
            # Clean up intermediate staged PDF if it still exists in tmp
            if staging_pdf is not None:
                staging_pdf.unlink(missing_ok=True)

    def _stabilize_and_snapshot(self, file_path: Path) -> tuple[int, int] | None:
        """Wait for write stabilization and snapshot ``(size, mtime_ns)``.

        Returns None when the file never stabilizes or vanishes before the
        snapshot, mirroring the previous inline skip paths.
        """
        if not wait_for_file_stability(
            file_path,
            timeout=SCAN_STABILITY_TIMEOUT_S,
            poll_interval=SCAN_STABILITY_POLL_INTERVAL_S,
            stable_count=SCAN_STABLE_COUNT,
        ):
            logger.warning("File %s did not stabilize. Skipping.", file_path.name)
            return None

        try:
            source_stat = file_path.stat()
        except OSError:
            logger.warning(
                "File %s vanished before processing. Skipping.", file_path.name
            )
            return None
        return source_stat.st_size, source_stat.st_mtime_ns

    @staticmethod
    def _source_changed_since_snapshot(
        file_path: Path, source_size: int, source_mtime_ns: int
    ) -> bool:
        """Return True when the file changed since its stabilized snapshot."""
        try:
            current_stat = file_path.stat()
        except OSError:
            return True
        return (current_stat.st_size, current_stat.st_mtime_ns) != (
            source_size,
            source_mtime_ns,
        )

    def _route_failed_to_review(
        self,
        file_path: Path,
        reason: str | None = None,
        preserve_source: bool = False,
        config: AppConfig | None = None,
    ) -> None:
        """Best-effort relocation of an unprocessable inbox file to the review folder.

        Only the original inbox file is ever moved (dispatch failures leave it in
        place); the move and audit write are themselves guarded so routing failure
        degrades to the previous logged-stranded behavior. Users are notified via
        toast in both outcomes.
        """
        cfg = config or self.config
        try:
            if cfg.dry_run or not file_path.exists():
                return
            review_dir = resolve_destination_dir(
                cfg.documents_root, cfg.fallback_folder
            )
            with interprocess_file_lock(self.operations_lock):
                review_dir.mkdir(parents=True, exist_ok=True)
                review_dest = resolve_collision(review_dir, file_path.name)
                self._transfer_file(file_path, review_dest, preserve_source)
            folder_str = self._relative_posix_folder(review_dir, cfg)
            self.audit_logger.log_scan(
                self._build_audit_entry(
                    file_hash="UNKNOWN",
                    file_path=file_path,
                    destination_path=review_dest,
                    destination_folder=folder_str,
                    summary="Failed processing; routed to review folder.",
                    status=STATUS_FAILED,
                )
            )
            notify_filing_failed(
                file_path.name,
                folder_str,
                reason,
                folder_path=review_dir,
                log_path=self.app_dir / LOG_FILENAME,
            )
        except (OSError, ValueError) as e:
            logger.error(
                "Could not route failed scan %s to review folder: %s", file_path, e
            )
            display_folder = str(cfg.fallback_folder).replace("\\", "/")
            notify_scan_stranded(
                file_path.name,
                display_folder,
                folder_path=cfg.watch_folder,
                log_path=self.app_dir / LOG_FILENAME,
            )

    def run_worker(self, file_queue: queue.Queue, stop_event: threading.Event) -> None:
        """Sequential background worker processing items from the queue with rate-limiting.

        On shutdown the worker drains everything still queued before exiting so
        no dropped scan is silently skipped.
        """
        run_pipeline_worker(self.process_file, file_queue, stop_event)
