"""PDF metadata enrichment and auto-orientation rotation engine using pikepdf."""

import io
import logging
from pathlib import Path

import pikepdf
from pypdf import PageObject, PdfReader, apply_configuration
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    IndirectObject,
    NumberObject,
    StreamObject,
)

from scansort.core.constants import DEFAULT_AUTHOR, DEFAULT_CREATOR
from scansort.core.fs import atomic_write
from scansort.document.pictures import PDF_DECODE_LIMITS

logger = logging.getLogger(__name__)


def is_signed_pdf(data: bytes) -> bool:
    """Return True for a digitally signed PDF, which any rewrite would invalidate.

    ``/ByteRange`` lists the signed bytes and is always stored uncompressed.
    """
    return b"/ByteRange" in data


def ensure_all_pages_readable(reader: PdfReader, filename: str) -> None:
    """Raise ValueError when the page tree declares more pages than pypdf finds.

    pypdf skips damaged page entries without an error, and qpdf corrects the number
    of pages while it opens the file, so both would lose such a page silently.
    """
    found = len(reader.pages)
    page_tree = reader.root_object["/Pages"]
    declared = page_tree.get("/Count", NumberObject(0)).get_object()
    if found == 0 or found < declared:
        raise ValueError(
            f"PDF {filename} is damaged: {found} of {declared} pages are readable."
        )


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


def _count_streams(
    page: PageObject | pikepdf.Object, array: type, dictionary: type, stream: type
) -> int:
    """Return how many content streams, pictures and forms *page* refers to."""

    def resolve(value: object) -> object:  # only pypdf hands out references
        return value.get_object() if isinstance(value, IndirectObject) else value

    contents = resolve(page.get("/Contents"))
    parts = list(contents) if isinstance(contents, array) else [contents]
    xobjects = resolve(resolve(page.get("/Resources", {})).get("/XObject"))
    if isinstance(xobjects, dictionary):
        parts += [value for _, value in xobjects.items()]
    return sum(isinstance(resolve(part), stream) for part in parts)


@apply_configuration(**PDF_DECODE_LIMITS)
def _check_nothing_lost(pdf_bytes: bytes, pdf: pikepdf.Pdf, filename: str) -> None:
    """Raise ValueError when writing *pdf* would lose a page or what a page shows.

    qpdf drops an object with a syntax error that pypdf tolerates.
    """
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        if reader.is_encrypted:
            reader.decrypt("")
        ensure_all_pages_readable(reader, filename)
        found, kept = len(reader.pages), len(pdf.pages)
        if kept < found:
            raise ValueError(
                f"PDF {filename} is damaged: {kept} of {found} pages are readable."
            )
        for number, page in enumerate(reader.pages, start=1):
            try:
                shown = _count_streams(
                    page, ArrayObject, DictionaryObject, StreamObject
                )
            except Exception:  # noqa: BLE001 - what pypdf cannot read is no measure
                continue
            if shown > _count_streams(
                pdf.pages[number - 1].obj,
                pikepdf.Array,
                pikepdf.Dictionary,
                pikepdf.Stream,
            ):
                raise ValueError(
                    f"PDF {filename} is damaged: page {number} would lose content."
                )
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"Corrupted or unreadable PDF {filename}: {e}") from e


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

    A digitally signed PDF is kept byte for byte: it gets no metadata or rotation.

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

    Raises:
        FileNotFoundError: If *pdf_path* does not exist.
        ValueError: If the PDF is damaged or password protected.
    """
    if not pdf_path.is_file():
        raise FileNotFoundError(f"PDF file not found at {pdf_path}")

    target_path = output_path or pdf_path
    pdf_bytes = pdf_path.read_bytes()
    if is_signed_pdf(pdf_bytes):
        logger.info("%s is digitally signed; it is kept unchanged.", pdf_path.name)
        if target_path != pdf_path:
            atomic_write(target_path, pdf_bytes)
        return target_path

    try:
        pdf = pikepdf.open(io.BytesIO(pdf_bytes), password="")
    except pikepdf.PasswordError as e:
        raise ValueError(
            f"PDF {pdf_path.name} is password protected and cannot be processed."
        ) from e
    except Exception as e:
        raise ValueError(f"Corrupted or unreadable PDF {pdf_path.name}: {e}") from e

    with pdf:
        _check_nothing_lost(pdf_bytes, pdf, pdf_path.name)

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
