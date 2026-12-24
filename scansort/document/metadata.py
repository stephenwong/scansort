"""PDF metadata enrichment and auto-orientation rotation engine using pikepdf."""

import io
import logging
from pathlib import Path

import pikepdf

from scansort.core.constants import DEFAULT_AUTHOR, DEFAULT_CREATOR
from scansort.core.fs import atomic_write

logger = logging.getLogger(__name__)


def _normalize_keywords(keywords: list[str] | str | None) -> list[str]:
    """Return cleaned, sorted keyword strings from a list/tuple/set or bare string."""
    if not keywords:
        return []
    if isinstance(keywords, (list, tuple, set)):
        return sorted(str(k).strip() for k in keywords if str(k).strip())
    text = str(keywords).strip()
    return [text] if text else []


def _apply_xmp_metadata(
    pdf: pikepdf.Pdf,
    title: str | None,
    subject: str | None,
    cleaned_keywords: list[str],
) -> None:
    """Merge metadata into an existing XMP packet, or generate a minimal one."""

    def _populate() -> None:
        with pdf.open_metadata(
            set_pikepdf_as_editor=False, update_docinfo=False
        ) as meta:
            if title and title.strip():
                meta["dc:title"] = title.strip()
            if subject and subject.strip():
                meta["dc:description"] = subject.strip()
            if cleaned_keywords:
                meta["pdf:Keywords"] = ", ".join(cleaned_keywords)

    try:
        _populate()
    except pikepdf.PdfError, ValueError, TypeError, KeyError, RuntimeError:
        # Malformed pre-existing XMP must degrade to a fresh packet (invariant E).
        if "/Metadata" in pdf.Root:
            del pdf.Root["/Metadata"]
        _populate()


def process_pdf_metadata_and_rotation(
    pdf_path: Path,
    output_path: Path | None = None,
    orientation_angle: int = 0,
    title: str | None = None,
    subject: str | None = None,
    keywords: list[str] | str | None = None,
    author: str | None = DEFAULT_AUTHOR,
) -> Path:
    """Apply auto-rotation and embed structured metadata into a PDF for Windows Search indexer.

    Args:
        pdf_path: Path to the source PDF.
        output_path: Optional destination path. If omitted or equal to source, updates in place.
        orientation_angle: Rotation angle in degrees (0, 90, 180, 270).
        title: Document title (e.g. description).
        subject: 1-sentence document summary.
        keywords: Category tags and search terms.
        author: Document author / filing system name.

    Returns:
        Path to the modified PDF file.
    """
    if not pdf_path.is_file():
        raise FileNotFoundError(f"PDF file not found at {pdf_path}")

    target_path = output_path or pdf_path
    pdf_bytes = pdf_path.read_bytes()

    try:
        pdf = pikepdf.open(io.BytesIO(pdf_bytes), password="")
    except pikepdf.PasswordError as e:
        raise ValueError(
            f"PDF {pdf_path.name} is password protected and cannot be processed."
        ) from e
    except Exception as e:
        raise ValueError(f"Corrupted or unreadable PDF {pdf_path.name}: {e}") from e

    with pdf:
        # Normalize orientation angle to orthogonal multiples
        raw_norm = orientation_angle % 360
        norm_angle = raw_norm if raw_norm in {0, 90, 180, 270} else 0

        if norm_angle != 0:
            for page in pdf.pages:
                page.rotate(norm_angle, relative=True)

        cleaned_keywords = _normalize_keywords(keywords)
        if title and title.strip():
            pdf.docinfo["/Title"] = title.strip()
        if subject and subject.strip():
            pdf.docinfo["/Subject"] = subject.strip()
        if cleaned_keywords:
            pdf.docinfo["/Keywords"] = ", ".join(cleaned_keywords)
        if author and author.strip():
            pdf.docinfo["/Author"] = author.strip()
        pdf.docinfo["/Creator"] = DEFAULT_CREATOR

        # Preserve any pre-existing XMP packet; otherwise emit one (invariant E).
        _apply_xmp_metadata(pdf, title, subject, cleaned_keywords)

        # Unified atomic write via temporary file replacement for all targets (S3-08)
        atomic_write(target_path, lambda out: pdf.save(out))

    logger.info(
        "Embedded metadata and rotation (%d°) into %s.", norm_angle, target_path.name
    )
    return target_path
