"""Document ingestion, stabilization, dispatching, queue worker, and pipeline coordinator."""

import importlib

_LAZY_EXPORTS: dict[str, str] = {
    "ScanSortPipeline": "scansort.pipeline.coordinator",
    "run_pipeline_worker": "scansort.pipeline.worker",
    "dispatch_file": "scansort.pipeline.dispatcher",
    "resolve_collision": "scansort.pipeline.dispatcher",
    "resolve_destination_dir": "scansort.pipeline.dispatcher",
    "resolve_duplicates_dir": "scansort.pipeline.dispatcher",
    "OPERATIONS_LOCK_FILENAME": "scansort.pipeline.dispatcher",
    "compute_file_sha256": "scansort.pipeline.hasher",
    "check_duplicate": "scansort.pipeline.hasher",
    "is_file_locked": "scansort.pipeline.stabilizer",
    "wait_for_file_stability": "scansort.pipeline.stabilizer",
    "undo_last_move": "scansort.pipeline.undo",
    "DropFolderWatcher": "scansort.pipeline.watcher",
    "should_process_path": "scansort.pipeline.watcher",
    "ReviewItem": "scansort.pipeline.review",
    "get_review_queue": "scansort.pipeline.review",
    "file_reviewed_item": "scansort.pipeline.review",
    "dismiss_review_item": "scansort.pipeline.review",
    "OcrBackfillResult": "scansort.pipeline.ocr_backfill",
    "run_ocr_backfill": "scansort.pipeline.ocr_backfill",
}


def __getattr__(name: str) -> object:
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_path), name)
    globals()[name] = value
    return value


__all__ = list(_LAZY_EXPORTS)
