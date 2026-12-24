"""File naming, collision handling, and atomic filing engine."""

import logging
from contextlib import nullcontext
from pathlib import Path

from scansort.classification.models import DocumentClassification
from scansort.core.config import AppConfig
from scansort.core.constants import (
    DUPLICATES_DIR,
    OPERATIONS_LOCK_FILENAME,
    REVIEW_NEEDED_DIR,
)
from scansort.core.fs import (
    interprocess_file_lock,
    move_into,
    relative_folder_is_safe,
    resolve_collision,
)

logger = logging.getLogger(__name__)

__all__ = [
    "OPERATIONS_LOCK_FILENAME",
    "dispatch_file",
    "filing_outcome",
    "resolve_collision",
    "resolve_destination_dir",
    "resolve_duplicates_dir",
]


def _checked_review_dir(docs_root: Path) -> Path:
    """Return the resolved review folder.

    Raises:
        ValueError: If a link leads it out of the documents root.
    """
    review_dir = (docs_root / REVIEW_NEEDED_DIR).resolve()
    resolved_docs = docs_root.resolve()
    if not review_dir.is_relative_to(resolved_docs) or review_dir == resolved_docs:
        raise ValueError(
            f"Review folder '{review_dir}' escapes documents root '{docs_root}'"
        )
    return review_dir


def _resolve_safe_subfolder(
    docs_root: Path,
    relative_folder: str,
    context_name: str = "target",
) -> Path:
    """Resolve and validate a relative subfolder against docs_root with safety fallback."""
    clean_folder = relative_folder.strip("/\\")
    resolved_docs = docs_root.resolve()

    if not clean_folder or clean_folder == ".":
        return _checked_review_dir(docs_root)

    if not relative_folder_is_safe(clean_folder):
        logger.warning(
            "Path traversal attempt or root folder %s: %s. Routing to %s.",
            context_name,
            relative_folder,
            REVIEW_NEEDED_DIR,
        )
        return _checked_review_dir(docs_root)

    candidate_dir = (docs_root / clean_folder).resolve()
    if (
        not candidate_dir.is_relative_to(resolved_docs)
        or candidate_dir == resolved_docs
    ):
        logger.warning(
            "Path traversal attempt or root folder %s: %s. Routing to %s.",
            context_name,
            relative_folder,
            REVIEW_NEEDED_DIR,
        )
        return _checked_review_dir(docs_root)

    return candidate_dir


def resolve_destination_dir(docs_root: Path, relative_target: str) -> Path:
    """Resolve and validate the destination directory against the taxonomy and docs root.

    Ambiguous, traversal, or root matches are strictly redirected to the
    ``_Review_Needed`` directory to guarantee nothing is filed outside the root.

    Args:
        docs_root: Root of Documents folder.
        relative_target: Relative destination folder path.

    Returns:
        Absolute, resolved destination directory guaranteed to sit under docs_root.
    """
    return _resolve_safe_subfolder(docs_root, relative_target, context_name="target")


def resolve_duplicates_dir(docs_root: Path, fallback_folder: str) -> Path:
    """Resolve the destination directory for duplicate scans.

    Duplicates are routed to ``<fallback_folder>/Duplicates``, or to
    ``_Review_Needed/Duplicates`` when the fallback folder is empty, is the
    documents root, or is unsafe (path traversal / absolute).

    Args:
        docs_root: Root of Documents folder.
        fallback_folder: User-configured fallback directory.

    Returns:
        Absolute resolved path to the duplicates directory under docs_root.
    """
    safe_base = _resolve_safe_subfolder(
        docs_root, fallback_folder, context_name="fallback folder"
    )
    dup_dir = (safe_base / DUPLICATES_DIR).resolve()
    if not dup_dir.is_relative_to(docs_root.resolve()):
        raise ValueError(
            f"Duplicates dir '{dup_dir}' escapes documents root '{docs_root}'"
        )
    return dup_dir


def filing_outcome(config: AppConfig, dest: Path) -> str:
    """Name what happened to a document that the pipeline returned a path for.

    Returns:
        ``dry run``, ``duplicate``, ``review`` or ``filed``.
    """
    if config.dry_run is True:
        return "dry run"
    try:
        review_dir = resolve_destination_dir(
            config.documents_root, config.fallback_folder
        )
        duplicates_dir = (review_dir / DUPLICATES_DIR).resolve()
        parent = dest.parent.resolve()
    except OSError, ValueError:
        # An unusable review folder never receives documents, and a share that has
        # failed since does not undo the filing.
        return "filed"
    if parent == duplicates_dir:
        return "duplicate"
    if parent.is_relative_to(review_dir):
        return "review"
    return "filed"


def dispatch_file(
    source_path: Path,
    docs_root: Path,
    classification: DocumentClassification,
    lock_path: Path | None = None,
) -> Path:
    """Execute the atomic move of the source file to its classified destination.

    Resolves destination folder safely, resolves collisions via incremental counters,
    creates required parent directories, and executes an atomic move.

    Args:
        source_path: Path to the processed (or stabilized) file in drop folder.
        docs_root: Root of Documents directory.
        classification: Extracted classification from Gemini.
        lock_path: Optional cross-process lock file guarding resolve+move. When
            omitted (``None``), the caller **must already hold** the shared
            ``operations.lock`` around this call; otherwise two processes can
            resolve the same collision-free name and one can delete the other's
            just-filed document on Windows. The coordinator passes ``None`` only
            because it holds that lock (see ``ScanSortPipeline._apply_metadata_and_dispatch``).

    Returns:
        Final destination Path of the filed document.

    Raises:
        OSError: If destination cannot be created or file move fails.
    """
    if lock_path is None:
        logger.debug(
            "dispatch_file called without lock_path; caller must hold operations.lock."
        )

    dest_dir = resolve_destination_dir(docs_root, classification.target_folder)
    dest_dir.mkdir(parents=True, exist_ok=True)

    target_filename = classification.target_filename

    with interprocess_file_lock(lock_path) if lock_path else nullcontext():
        dest_path = move_into(source_path, dest_dir, target_filename, staged=True)
    logger.info("Filed document: %s -> %s", source_path.name, dest_path)
    return dest_path
