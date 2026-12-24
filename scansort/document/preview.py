"""PDF classification preview capping and conservative local blank-page detection."""

import io
import logging
import math
import zlib
from pathlib import Path

import img2pdf
import pikepdf
from PIL import Image
from pypdf import PageObject, PasswordType, PdfReader, apply_configuration
from pypdf.errors import DeprecationError as PyPdfDeprecationError
from pypdf.errors import PyPdfError
from pypdf.generic import ArrayObject, StreamObject

from scansort.core.constants import (
    BLANK_MAX_DARK_PIXEL_RATIO,
    BLANK_MAX_STDDEV,
    BLANK_MAX_TEXT_CHARS,
    BLANK_MIN_PAGE_DIMENSION,
    MAX_CLASSIFICATION_PAGES,
    MAX_CLASSIFICATION_PDF_BYTES,
)
from scansort.document.converter import _normalize_frame_to_rgb
from scansort.document.pictures import (
    PDF_DECODE_LIMITS,
    decode_picture,
    drawn_objects,
    picture_matrix,
    picture_stream,
    shown_turn,
)

logger = logging.getLogger(__name__)
_PYPDF_ERRORS = (PyPdfError, PyPdfDeprecationError)
# Content stream operators that fill, stroke, shade or show text.
_PAINTING_OPERATORS = frozenset(
    {b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*", b"S", b"s", b"sh"}
    | {b"Tj", b"TJ", b"'", b'"'}
)


def _open_unlocked_reader(raw_bytes: bytes, name: str) -> PdfReader:
    """Parse *raw_bytes* as an unlocked PdfReader or raise ValueError."""
    try:
        reader = PdfReader(io.BytesIO(raw_bytes))
    except (*_PYPDF_ERRORS, OSError, ValueError, NotImplementedError, KeyError) as e:
        raise ValueError(f"PDF {name} is unreadable: {e}") from e
    if reader.is_encrypted and reader.decrypt("") == PasswordType.NOT_DECRYPTED:
        raise ValueError(f"PDF {name} is password protected and cannot be classified.")
    return reader


def open_unlocked_pdf(pdf_path: Path) -> PdfReader | None:
    """Read and parse *pdf_path* once for shared read-only pipeline inspection."""
    try:
        return _open_unlocked_reader(pdf_path.read_bytes(), pdf_path.name)
    except OSError, ValueError:
        return None


def _slice_pdf_pages(
    source: Path | bytes | bytearray, page_count: int, first: int = 0
) -> bytes:
    """Write *page_count* pages of *source*, from index *first*, to an in-memory PDF."""
    stream = source if isinstance(source, Path) else io.BytesIO(source)
    with pikepdf.open(stream, password="") as src:
        dst = pikepdf.Pdf.new()
        dst.pages.extend(src.pages[first : first + page_count])
        out = io.BytesIO()
        dst.save(out)
        return out.getvalue()


def _drawn_image_ids(page: PageObject) -> list[str | list[str]]:
    """Return the ids of the images that *page* draws.

    The ``/Resources`` of a page can also list the pictures of other pages.
    """
    ids = page.images.keys()
    if not ids:
        return []
    drawn = drawn_objects(page)
    shown = []
    for image_id in ids:
        # A picture inside a form has a list of names; the page draws the first one.
        name = image_id if isinstance(image_id, str) else image_id[0]
        if name in drawn or name.startswith("~"):  # "~0~" is an inline picture
            shown.append(image_id)
    return shown


def _image_area(page: PageObject, image_id: str | list[str]) -> int:
    """Return the pixel count of an image as declared in the PDF, without decoding it."""
    image = picture_stream(page, image_id)
    if image is None:  # inline: no dictionary to read, and decoded already
        width, height = page.images[image_id].image.size
        return width * height
    return int(image["/Width"]) * int(image["/Height"])


@apply_configuration(**PDF_DECODE_LIMITS)
def _downscale_page_image(page: PageObject, max_bytes: int) -> bytes | None:
    """Best-effort JPEG downscale of *page*'s largest raster image to fit *max_bytes*."""
    try:
        # A listed picture says more about the document than none at all.
        image_ids = _drawn_image_ids(page) or page.images.keys()
        if not image_ids:
            return None
        largest = max(image_ids, key=lambda image_id: _image_area(page, image_id))
        turn = shown_turn(page, picture_matrix(page, largest))
        best_img = decode_picture(page, largest)
    except Exception as e:  # noqa: BLE001 - pypdf image decoding raises varied errors
        logger.warning("Could not decode the page image for the preview: %s", e)
        return None
    if best_img is None:
        return None

    try:
        # Show the picture as the page does: transparent parts white, and turned.
        working = _normalize_frame_to_rgb(best_img)
        if working.mode != "RGB":  # Pillow does not smooth a 1-bit picture
            working = working.convert("RGB")
        if turn:  # Pillow turns counterclockwise
            working = working.rotate(-turn, expand=True)
    finally:
        best_img.close()
    try:
        for scale in (1.0, 0.75, 0.5, 0.35, 0.25):
            resized = (
                working
                if scale == 1.0
                else working.resize(
                    (
                        max(1, int(working.width * scale)),
                        max(1, int(working.height * scale)),
                    ),
                    Image.Resampling.LANCZOS,
                )
            )
            try:
                for quality in (75, 55, 35):
                    jpg_buf = io.BytesIO()
                    resized.save(jpg_buf, format="JPEG", quality=quality, optimize=True)
                    pdf_bytes = img2pdf.convert(jpg_buf.getvalue())
                    if len(pdf_bytes) <= max_bytes:
                        return pdf_bytes
            finally:
                if resized is not working:
                    resized.close()
    finally:
        working.close()
    return None


def prepare_pdf_for_classification(
    pdf_path: Path,
    max_pages: int = MAX_CLASSIFICATION_PAGES,
    max_bytes: int = MAX_CLASSIFICATION_PDF_BYTES,
) -> bytes:
    """Return bounded PDF bytes suitable for multimodal Gemini classification.

    Never mutates *pdf_path* on disk so multi-page archival remains complete.
    """
    raw_bytes = pdf_path.read_bytes()
    # PDF readers accept a header anywhere in the first 1024 bytes.
    header_start = raw_bytes.find(b"%PDF-", 0, 1024)
    if header_start < 0:
        raise ValueError(f"PDF {pdf_path.name} is unreadable: missing PDF header.")
    raw_bytes = raw_bytes[header_start:]

    try:
        reader = _open_unlocked_reader(raw_bytes, pdf_path.name)
    except ValueError as e:
        if "password protected" in str(e) or len(raw_bytes) > max_bytes:
            raise
        logger.debug(
            "Skipping PDF page-cap parse for '%s' (%s); sending raw bytes.",
            pdf_path.name,
            e,
        )
        return raw_bytes

    page_limit = max(1, max_pages)
    if len(reader.pages) <= page_limit and len(raw_bytes) <= max_bytes:
        return raw_bytes

    # Start at the first page with content: a preview of blank pages only would make
    # Gemini call the whole document blank. Callers rule out a document that is blank
    # as a whole, so the last page needs no check, which would decode its picture again.
    last = max(len(reader.pages) - 1, 0)
    first = next((i for i in range(last) if not _page_is_blank(reader.pages[i])), last)
    target_pages = min(len(reader.pages) - first, page_limit)
    while target_pages >= 1:
        sliced = _slice_pdf_pages(raw_bytes, target_pages, first)
        if len(sliced) <= max_bytes:
            if target_pages < len(reader.pages):
                logger.info(
                    "Capped classification preview for '%s' from %d to %d pages, starting at page %d (%d bytes).",
                    pdf_path.name,
                    len(reader.pages),
                    target_pages,
                    first + 1,
                    len(sliced),
                )
            return sliced
        target_pages -= 1

    downscaled = None
    if reader.pages:
        downscaled = _downscale_page_image(reader.pages[first], max_bytes)
    if downscaled is not None:
        logger.info(
            "Downscaled classification preview for '%s' to %d bytes.",
            pdf_path.name,
            len(downscaled),
        )
        return downscaled

    raise ValueError(
        f"PDF {pdf_path.name} exceeds {max_bytes} byte classification preview limit."
    )


def _image_is_blank(pil_image: Image.Image) -> bool:
    """Return True when a scanner-sized image contains negligible dark ink or variance."""
    width, height = pil_image.size
    if min(width, height) < BLANK_MIN_PAGE_DIMENSION:
        return False

    smooth: Image.Image | None = None
    resized: Image.Image | None = None
    cropped: Image.Image | None = None
    gray: Image.Image | None = None
    try:
        # Shrink before margin crop and grayscale conversion so multi-megapixel scans
        # never allocate full-resolution intermediate pixel buffers.
        if max(width, height) > 512:
            scale = 512 / max(width, height)
            new_w = max(1, int(width * scale))
            new_h = max(1, int(height * scale))
            source = pil_image
            if pil_image.mode in ("1", "P"):
                # Pillow shrinks these modes by dropping pixels, so that thin print
                # may vanish and single specks may stand out.
                source = smooth = pil_image.convert("L")
            resized = source.resize((new_w, new_h), Image.Resampling.BILINEAR)
            working = resized
        else:
            working = pil_image

        w, h = working.size
        if w > 50 and h > 50:
            margin_x = max(1, int(w * 0.02))
            margin_y = max(1, int(h * 0.02))
            cropped = working.crop((margin_x, margin_y, w - margin_x, h - margin_y))
            working = cropped

        gray = working.convert("L")
        total_pixels = gray.width * gray.height
        if total_pixels <= 0:
            return False

        hist = gray.histogram()
        dark_pixels = sum(hist[:235])
        dark_ratio = dark_pixels / total_pixels
        mean = sum(idx * count for idx, count in enumerate(hist)) / total_pixels
        variance = (
            sum(((idx - mean) ** 2) * count for idx, count in enumerate(hist))
            / total_pixels
        )
        stddev = math.sqrt(variance)
        return dark_ratio < BLANK_MAX_DARK_PIXEL_RATIO and stddev < BLANK_MAX_STDDEV
    finally:
        if gray is not None:
            gray.close()
        if cropped is not None:
            cropped.close()
        if resized is not None:
            resized.close()
        if smooth is not None:
            smooth.close()


def _check_page_content(page: PageObject) -> None:
    """Raise an error if Flate data of the page content is damaged.

    pypdf leaves out what it cannot unpack, and reports no error.
    """
    streams = page["/Contents"]
    for stream in streams if isinstance(streams, ArrayObject) else [streams]:
        stream = stream.get_object()
        filters = stream.get("/Filter")
        if isinstance(filters, ArrayObject):  # only the first gets the stored data
            filters = filters[0] if filters else None
        if stream._data and filters == "/FlateDecode":
            zlib.decompress(stream._data)


def _page_has_vector_content(page: PageObject) -> bool:
    """Return True if *page* has non-trivial or unreadable drawing stream bytes."""
    try:
        contents = page.get_contents()
        if contents is None:
            # Named but unreadable, or lost while the page still lists pictures.
            return "/Contents" in page or bool(page.images.keys())
        _check_page_content(page)
        return bool(contents.get_data().strip())
    except Exception:  # noqa: BLE001 - an unreadable stream counts as content
        return True


def _page_paints_beyond_images(page: PageObject) -> bool:
    """Return True if *page* draws shapes, strokes, text or forms besides its images.

    Content that cannot be read may do so and counts as well.
    """
    try:
        contents = page.get_contents()
        for operands, operator in contents.operations if contents is not None else []:
            if operator in _PAINTING_OPERATORS:
                return True
            if operator == b"Do":
                xobject = page["/Resources"]["/XObject"][operands[0]]
                if xobject["/Subtype"] != "/Image":
                    return True
        _check_page_content(page)
    except Exception:  # noqa: BLE001 - an unreadable stream counts as content
        return True
    return False


def _page_has_visible_annotation(page: PageObject) -> bool:
    """Return True if *page* carries a note, drawing, stamp or form field."""
    try:
        return any(
            annotation.get_object().get("/Subtype") not in ("/Link", "/Popup")
            for annotation in page.annotations or []
        )
    except Exception:  # noqa: BLE001 - an unreadable annotation counts as content
        return True


def _may_decode_to_white(image: StreamObject) -> bool:
    """Return True if pypdf can make a white picture of *image* without an error."""
    filters = image.get("/Filter") or ""
    if "/JPXDecode" in filters:
        # 16-bit gray turns white. The depth stated in the PDF does not count here.
        with Image.open(io.BytesIO(image._data)) as picture:
            return picture.mode.startswith("I")
    if image.get("/BitsPerComponent", 8) > 8:  # pypdf decodes only the first half
        return True
    if "/CCITTFaxDecode" not in filters:
        return False
    # Fax rows that cannot be decoded stay white: pypdf ignores the byte alignment of
    # rows, and libtiff reports damaged data only on stderr.
    parms = image.get("/DecodeParms", ArrayObject()).get_object()
    for entry in parms if isinstance(parms, list) else [parms]:
        entry = entry.get_object()
        # Compare with True, because pypdf's BooleanObject(False) is truthy.
        if isinstance(entry, dict) and entry.get("/EncodedByteAlign") == True:  # noqa: E712
            return True
    # A blank page needs only one or two bits per row in Group 4.
    return len(image._data) > image["/Height"] / 4 + 1024


@apply_configuration(**PDF_DECODE_LIMITS)
def _page_is_blank(page: PageObject) -> bool:
    """Return True only when *page* is verified blank."""
    try:
        text = (page.extract_text() or "").strip()
    except Exception:  # noqa: BLE001 - pypdf text extraction raises varied errors
        return False
    if len(text) >= BLANK_MAX_TEXT_CHARS or _page_has_visible_annotation(page):
        return False

    has_images = False
    try:
        for image_id in _drawn_image_ids(page):
            has_images = True
            stream = picture_stream(page, image_id)
            if stream is None:  # inline: its encoding cannot be checked
                return False
            pil_img = decode_picture(page, image_id)
            if pil_img is None:
                return False
            try:
                if not _image_is_blank(pil_img):
                    return False
            finally:
                pil_img.close()
            if _may_decode_to_white(stream):
                return False
    except Exception:  # noqa: BLE001 - pypdf image decoding raises varied errors
        return False
    if has_images:
        return not _page_paints_beyond_images(page)

    if _page_has_vector_content(page):
        return False
    box = page.mediabox
    return min(float(box.width), float(box.height)) >= BLANK_MIN_PAGE_DIMENSION


def is_pdf_blank(pdf_path: Path, *, reader: PdfReader | None = None) -> bool:
    """Conservatively return True only when every page in *pdf_path* is verified blank.

    Fails open (returns False) on unreadable/encrypted PDFs, vector graphics,
    annotations, undecodable embedded images, or synthetic sub-page fixtures so
    normal classification/error handling takes over.
    """
    if reader is None:
        try:
            reader = _open_unlocked_reader(pdf_path.read_bytes(), pdf_path.name)
        except OSError, ValueError:
            return False

    return all(_page_is_blank(page) for page in reader.pages)
