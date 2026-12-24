"""OCR text-layer engine: make raster PDFs searchable using tesseract + pypdf.

The engine extracts the embedded page image, runs Tesseract over it, and puts an
invisible text layer (render mode 3) in front of the page content. The original
image, DocInfo metadata, and XMP packet are preserved because pages are cloned
through ``PdfWriter.append`` before the layer is added.
"""

import io
import logging
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

import pytesseract
from PIL import Image
from pypdf import PasswordType, PdfReader, PdfWriter, apply_configuration
from pypdf.errors import DeprecationError as PyPdfDeprecationError
from pypdf.errors import PyPdfError
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
)

from scansort.core.fs import atomic_write
from scansort.document.metadata import ensure_all_pages_readable
from scansort.document.pictures import (
    PDF_DECODE_LIMITS,
    Matrix,
    combine,
    declared_area,
    decode_picture,
    drawn_objects,
    picture_matrix,
    picture_stream,
    shown_turn,
)

logger = logging.getLogger(__name__)

OCR_ENGINE_NAME = "tesseract"
DEFAULT_OCR_LANGUAGE = "eng"
MIN_OCR_CHARS_PER_PAGE = 25
OCR_PAGE_TIMEOUT_S = 180
_ENGINE_QUERY_TIMEOUT_S = 60
_FONT_RESOURCE_NAME = "/ScanSortOcr"
_MAX_WORD_HEIGHT_RATIO = 0.85

type _Word = tuple[int, int, int, int, str]


class _PageText(NamedTuple):
    """Words read from one page, and where the picture they come from lies."""

    page_index: int
    words: list[_Word]
    image_size: tuple[int, int]
    matrix: Matrix | None
    turn: int


class OcrError(RuntimeError):
    """Raised when a document cannot be OCR'd or its text layer cannot be built."""


class OcrUnavailableError(OcrError):
    """Raised when no usable tesseract binary is available."""


class OcrPasswordError(OcrError):
    """Raised when a PDF cannot be opened without its password or certificate."""


_TESSERACT_ERRORS: tuple[type[BaseException], ...] = (pytesseract.TesseractError,)


def _bundled_tesseract_path() -> Path | None:
    """Return the tesseract binary shipped alongside a frozen ScanSort build.

    PyInstaller 6 one-folder builds place bundled binaries under ``_internal``
    (``sys._MEIPASS``), so check there before the executable's own directory.
    """
    if not getattr(sys, "frozen", False):
        return None
    search_dirs: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        search_dirs.append(Path(meipass))
    search_dirs.append(Path(sys.executable).parent)
    for base_dir in search_dirs:
        for name in ("tesseract.exe", "tesseract"):
            candidate = base_dir / "tesseract" / name
            if candidate.is_file():
                return candidate
    return None


def resolve_tesseract_cmd() -> Path | None:
    """Locate the tesseract binary, preferring the bundled copy in frozen builds."""
    bundled = _bundled_tesseract_path()
    if bundled is not None:
        return bundled
    # Only absolute PATH folders: on Windows shutil.which("tesseract") would search
    # the current folder first, which can be an untrusted download.
    for folder in os.get_exec_path():
        if os.path.isabs(folder):
            found = shutil.which(os.path.join(folder, "tesseract"))
            if found:
                return Path(found)
    return None


def has_ocr_support() -> bool:
    """Return True when a usable tesseract binary is available."""
    return resolve_tesseract_cmd() is not None


def _engine_output(option: str) -> str:
    """Return what the selected engine prints for *option*, without a console window."""
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        result = subprocess.run(
            [pytesseract.pytesseract.tesseract_cmd, option],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=_ENGINE_QUERY_TIMEOUT_S,
            creationflags=creationflags,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise OcrUnavailableError(f"tesseract cannot be used: {e}") from e
    if result.returncode not in (0, 1):  # old versions answer with exit code 1
        raise OcrUnavailableError(
            f"tesseract cannot be used: '{option}' ended with code {result.returncode}"
        )
    return result.stdout.decode("utf-8", "replace")


def _check_engine_version() -> None:
    """Fill pytesseract's version cache on Windows, once per process.

    The check that pytesseract makes itself opens a console window there.
    """
    engine = pytesseract.pytesseract
    check = engine.get_tesseract_version
    if sys.platform != "win32" or getattr(check, "_result", None) is not check:
        return
    output = _engine_output("--version")
    match = re.search(r"\d+(?:\.\d+)+", output)
    version = engine.Version(match[0]) if match else None
    if version is None or version < engine.TESSERACT_MIN_VERSION:
        raise OcrUnavailableError(
            f"tesseract cannot be used: unexpected version output {output[:200]!r}"
        )
    check._result = version


def _select_engine(language: str) -> None:
    """Point pytesseract at the engine and its language data."""
    tesseract_cmd = resolve_tesseract_cmd()
    if tesseract_cmd is None:
        raise OcrUnavailableError(
            "OCR requires the tesseract binary, which was not found."
        )
    pytesseract.pytesseract.tesseract_cmd = str(tesseract_cmd)
    data_folder = os.environ.get("TESSDATA_PREFIX")
    if (
        data_folder
        and tesseract_cmd == _bundled_tesseract_path()
        and not any(
            Path(data_folder, f"{code}.traineddata").is_file()
            for code in language.split("+")
        )
    ):
        # Left behind by another installation; the bundled engine has its own data.
        os.environ.pop("TESSDATA_PREFIX", None)


def installed_ocr_languages(language: str) -> list[str]:
    """Return the codes in *language* (``eng+deu``) whose data the engine has.

    Raises:
        OcrUnavailableError: If tesseract is missing or cannot be started.
    """
    _select_engine(language)
    listed = {line.strip() for line in _engine_output("--list-langs").splitlines()}
    return [code for code in language.split("+") if code in listed]


def _open_reader(pdf_path: Path) -> PdfReader:
    """Parse *pdf_path* from an in-memory buffer, rejecting corrupt/encrypted files."""
    try:
        reader = PdfReader(io.BytesIO(pdf_path.read_bytes()))
    except NotImplementedError as e:  # protected with a certificate
        raise OcrPasswordError(f"PDF {pdf_path.name} is unreadable: {e}") from e
    except (PyPdfError, PyPdfDeprecationError, OSError, ValueError, KeyError) as e:
        raise OcrError(f"PDF {pdf_path.name} is unreadable: {e}") from e
    if reader.is_encrypted and reader.decrypt("") == PasswordType.NOT_DECRYPTED:
        raise OcrPasswordError(
            f"PDF {pdf_path.name} is password protected and cannot be OCR'd."
        )
    return reader


def _page_text_length(page: object) -> int:
    try:
        return len((page.extract_text() or "").strip())  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - pypdf raises varied errors on odd pages
        return 0


def _has_own_text_layer(page: object) -> bool:
    """Return True when an earlier run has put a text layer on the page."""
    try:
        contents = page.get_contents()  # type: ignore[attr-defined]
        return (
            contents is not None
            and _FONT_RESOURCE_NAME.encode("ascii") in contents.get_data()
        )
    except Exception:  # noqa: BLE001 - pypdf raises varied errors on odd pages
        return False


def _page_needs_ocr(page: object, min_chars_per_page: int) -> bool:
    return _page_text_length(page) < min_chars_per_page and not _has_own_text_layer(
        page
    )


def _reader_needs_ocr(reader: PdfReader, min_chars_per_page: int) -> bool:
    return any(_page_needs_ocr(page, min_chars_per_page) for page in reader.pages)


@apply_configuration(**PDF_DECODE_LIMITS)
def needs_ocr(pdf_path: Path, min_chars_per_page: int = MIN_OCR_CHARS_PER_PAGE) -> bool:
    """Return True when *pdf_path* lacks a sufficient embedded text layer.

    Raises:
        OcrPasswordError: If the PDF is password protected.
        OcrError: If the PDF is corrupt.
    """
    if not pdf_path.is_file():
        raise OcrError(f"PDF file not found: {pdf_path}")
    try:
        return _reader_needs_ocr(_open_reader(pdf_path), min_chars_per_page)
    except OcrError, OSError:
        raise
    except Exception as e:  # pypdf reads the page tree only now
        raise OcrError(f"PDF {pdf_path.name} is unreadable: {e}") from e


def _parse_ocr_data(data: dict) -> tuple[list[_Word], float | None]:
    """Extract ``(left, top, width, height, text)`` word boxes and mean confidence."""
    words: list[_Word] = []
    confidences: list[float] = []
    texts = data.get("text", [])
    for index, raw_text in enumerate(texts):
        text = str(raw_text or "").strip()
        if not text:
            continue
        try:
            confidence = int(float(data["conf"][index]))
        except KeyError, IndexError, ValueError, TypeError:
            confidence = -1
        if confidence < 0:
            continue
        words.append(
            (
                int(data["left"][index]),
                int(data["top"][index]),
                int(data["width"][index]),
                int(data["height"][index]),
                text,
            )
        )
        confidences.append(float(confidence))
    mean = sum(confidences) / len(confidences) if confidences else None
    return words, mean


def _escape_pdf_text(text: str) -> str:
    """Escape a word for a PDF literal string, degrading non-cp1252 to '?'."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return escaped.encode("cp1252", "replace").decode("cp1252")


def _read_picture(page: object, key: str | list[str]) -> tuple[Image.Image | None, int]:
    """Return a picture of the page and its declared area; None if it is unreadable."""
    area = 0
    try:
        area = declared_area(picture_stream(page, key))
        picture = decode_picture(page, key)
        if picture is None:
            raise ValueError("it holds no picture data")
    except Exception as e:  # noqa: BLE001 - image decoding raises varied errors
        logger.warning("Picture %s cannot be read for OCR: %s", key, e)
        return None, area
    return picture, max(area, picture.width * picture.height)


def _inline_area(page: object) -> int:
    """Return the declared pixels of the pictures stored inside the page content."""
    area = 0
    for operands, operator in page.get_contents().operations:  # type: ignore[attr-defined]
        if operator == b"INLINE IMAGE":
            entries = operands["settings"]
            width = entries.get("/W", entries.get("/Width", 0))
            height = entries.get("/H", entries.get("/Height", 0))
            area += int(width) * int(height)
    return area


def _extract_page_image(
    page: object,
) -> tuple[Image.Image, tuple[int, int], Matrix | None] | None:
    """Return ``(picture, size, matrix)`` for the scan that fills the page.

    Only pictures that the page draws count, because pages can share one
    ``/Resources`` dictionary. The result is None when no single picture stands for
    the whole page: there is none, the main one is unreadable, or the page is put
    together from strips or layers. ``matrix`` comes from :func:`picture_matrix`.
    """
    total_area = 0
    try:
        drawn = drawn_objects(page)
        try:
            listed_keys = page.images.keys()  # type: ignore[attr-defined]
        except Exception as e:  # noqa: BLE001 - image decoding raises varied errors
            # A single unreadable inline picture, such as any mask, stops the
            # listing: count the inline pictures, but leave them out.
            logger.warning("Inline pictures cannot be read for OCR: %s", e)
            total_area = _inline_area(page)
            page._content_stream_images = {}  # type: ignore[attr-defined]
            listed_keys = page.images.keys()  # type: ignore[attr-defined]
        keys = [
            key
            for key in listed_keys
            if key[0] == "~" or (key if isinstance(key, str) else key[0]) in drawn
        ]
    except Exception as e:  # noqa: BLE001 - pypdf parsing raises varied errors
        logger.warning("Page content cannot be read for OCR: %s", e)
        return None

    best: Image.Image | None = None
    best_key: str | list[str] = ""
    best_area = 0
    for key in keys:
        picture, area = _read_picture(page, key)
        total_area += area
        if picture is None:
            continue
        if best is None or picture.width * picture.height > best.width * best.height:
            if best is not None:
                best.close()
            best, best_key, best_area = picture, key, area
        else:
            picture.close()
    if best is None:
        return None
    if (total_area - best_area) * 2 > best.width * best.height:
        logger.warning(
            "The page is made of several pictures or masks and cannot be OCR'd."
        )
        best.close()
        return None
    return best, best.size, picture_matrix(page, best_key)


def _install_font_resource(writer: PdfWriter, page: object) -> None:
    """Ensure the page's resources expose the invisible-text Type1 font."""
    resources = page.get(NameObject("/Resources"))  # type: ignore[attr-defined]
    if resources is None:
        resources = DictionaryObject()
        page[NameObject("/Resources")] = resources  # type: ignore[index]
    else:
        resources = resources.get_object()
    fonts = resources.get(NameObject("/Font"))
    if fonts is None:
        fonts = DictionaryObject()
        resources[NameObject("/Font")] = fonts
    else:
        fonts = fonts.get_object()
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
            NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
        }
    )
    fonts[NameObject(_FONT_RESOURCE_NAME)] = writer._add_object(font)


def _build_overlay_stream(
    words: list[_Word],
    image_size: tuple[int, int],
    page: object,
    matrix: Matrix | None = None,
    turn: int = 0,
) -> bytes:
    """Build an invisible text content stream aligned to the page image.

    Args:
        words: Word boxes in the picture that Tesseract read.
        image_size: Size of the picture as it is stored in the PDF.
        page: Page that shows the picture.
        matrix: Placement of the picture; without it, it fills the ``/MediaBox``.
        turn: Clockwise degrees (0, 90, 180, 270) by which the stored picture was
            turned before Tesseract read it.
    """
    if matrix is None:
        box = page.mediabox  # type: ignore[attr-defined]
        matrix = (
            float(box.width),
            0.0,
            0.0,
            float(box.height),
            float(box.left),
            float(box.bottom),
        )
    # From the pixels of the turned picture (y runs down) to the unit square that
    # the stored picture fills in PDF coordinates (y runs up).
    unit_x, unit_y = (1 / max(1, side) for side in image_size)
    to_unit_square: Matrix = {
        0: (unit_x, 0.0, 0.0, -unit_y, 0.0, 1.0),
        90: (0.0, unit_y, unit_x, 0.0, 0.0, 0.0),
        180: (-unit_x, 0.0, 0.0, unit_y, 1.0, 0.0),
        270: (0.0, -unit_y, -unit_x, 0.0, 1.0, 1.0),
    }[turn]
    a, b, c, d, e, f = combine(to_unit_square, matrix)
    scale_x, scale_y = math.hypot(a, b) or 1.0, math.hypot(c, d) or 1.0
    direction = " ".join(
        f"{value + 0.0:.5g}"  # + 0.0 turns -0.0 into 0.0
        for value in (a / scale_x, b / scale_x, -c / scale_y, -d / scale_y)
    )
    # Without a space, pypdf joins words that do not run from left to right.
    separator = "" if a > abs(b) else " "

    operators = ["q", "BT", "3 Tr"]
    last_font: str | None = None
    for left, top, _width, height, text in words:
        font_size = max(1.0, height * scale_y * _MAX_WORD_HEIGHT_RATIO)
        font_spec = f"{_FONT_RESOURCE_NAME} {font_size:.2f} Tf"
        if font_spec != last_font:
            operators.append(font_spec)
            last_font = font_spec
        x = a * left + c * (top + height) + e
        y = b * left + d * (top + height) + f
        operators.append(f"{direction} {x:.2f} {y:.2f} Tm")
        operators.append(f"({_escape_pdf_text(text)}{separator}) Tj")
    operators.append("ET")
    operators.append("Q")
    return "\n".join(operators).encode("cp1252", "replace")


def _append_text_layer(
    writer: PdfWriter,
    page: object,
    words: list[_Word],
    image_size: tuple[int, int],
    matrix: Matrix | None = None,
    turn: int = 0,
) -> None:
    """Add a compressed stream carrying the invisible text layer to *page*."""
    _install_font_resource(writer, page)
    stream = DecodedStreamObject()
    stream.set_data(_build_overlay_stream(words, image_size, page, matrix, turn))
    stream_ref = writer._add_object(stream.flate_encode())
    contents = page.get(NameObject("/Contents"))  # type: ignore[attr-defined]
    resolved = contents.get_object() if contents is not None else None
    # The layer goes first, where the page's own content has not changed the
    # coordinate system yet, and into a new array, because pages can share one.
    if isinstance(resolved, ArrayObject):
        page[NameObject("/Contents")] = ArrayObject([stream_ref, *resolved])  # type: ignore[index]
    elif contents is None:
        page[NameObject("/Contents")] = stream_ref  # type: ignore[index]
    else:
        # Keep the original indirect reference: storing the dereferenced stream
        # inline makes pypdf emit an illegal direct stream in the /Contents
        # array, which cannot be re-parsed (no indirect_reference) and crashes
        # a later PdfWriter.append during metadata processing.
        page[NameObject("/Contents")] = ArrayObject([stream_ref, contents])  # type: ignore[index]


_CATALOG_KEYS_HANDLED_ELSEWHERE = frozenset(
    {
        "/Type",
        "/Pages",
        "/Names",
        "/Outlines",
        "/AcroForm",
        "/Metadata",
        "/StructTreeRoot",
        "/MarkInfo",
        "/Threads",
        "/Perms",
    }
)


def copy_catalog_entries(reader: PdfReader, writer: PdfWriter) -> None:
    """Carry over the catalog entries that ``PdfWriter.append`` leaves behind."""
    source, target = reader.root_object, writer.root_object
    for key in source:
        if key not in target and key not in _CATALOG_KEYS_HANDLED_ELSEWHERE:
            target[NameObject(key)] = source.raw_get(key).clone(writer)
    names = source.get("/Names")
    names = names.get_object() if names is not None else None
    if not isinstance(names, DictionaryObject):
        return
    if "/Names" not in target:
        target[NameObject("/Names")] = DictionaryObject()
    target_names = target["/Names"].get_object()
    for key in names:
        if key != "/Dests" and key not in target_names:
            target_names[NameObject(key)] = names.raw_get(key).clone(writer)


def _copy_document(reader: PdfReader) -> PdfWriter:
    """Import the whole document, or clone it when pypdf cannot append its pages."""
    writer = PdfWriter()
    try:
        writer.append(reader)
        copy_catalog_entries(reader, writer)
    except (AttributeError, TypeError, KeyError) as e:
        # A broken annotation or link stops append, but not a full clone.
        logger.warning("Cloning the PDF for OCR, its pages cannot be appended: %s", e)
        writer = PdfWriter(clone_from=reader)
        writer.xmp_metadata = None
    _copy_document_metadata(reader, writer)
    return writer


def _copy_document_metadata(reader: PdfReader, writer: PdfWriter) -> None:
    """Re-attach DocInfo and XMP to a writer; ``append`` does not carry them over."""
    metadata = reader.metadata
    if metadata:
        try:
            writer.add_metadata({str(k): str(v) for k, v in metadata.items() if v})
        except (TypeError, ValueError) as e:
            logger.warning("Could not copy PDF DocInfo during OCR: %s", e)
    try:
        existing_xmp = reader.xmp_metadata
    except Exception:  # noqa: BLE001 - XMP that cannot be parsed is left behind
        existing_xmp = None
    if existing_xmp is not None:
        try:
            writer.xmp_metadata = existing_xmp
            # pypdf leaves out the two keys that the PDF standard requires.
            stream = writer.root_object["/Metadata"]
            stream[NameObject("/Type")] = NameObject("/Metadata")
            stream[NameObject("/Subtype")] = NameObject("/XML")
        except (TypeError, ValueError, AttributeError) as e:
            logger.warning("Could not copy PDF XMP during OCR: %s", e)


def _materialize_output(target: Path, pdf_path: Path) -> None:
    """Copy the source verbatim to an explicit ``output_path`` on no-rewrite paths."""
    if target != pdf_path:
        atomic_write(target, pdf_path.read_bytes())


def ocr_pdf_inplace(
    pdf_path: Path,
    language: str = DEFAULT_OCR_LANGUAGE,
    output_path: Path | None = None,
    max_pages: int | None = None,
    turn: int = 0,
) -> tuple[Path, float | None]:
    """Add an invisible OCR text layer to *pdf_path*.

    With *max_pages* only the first pages that need OCR, at most that many, get a
    text layer; the output still holds every page. *turn* is the clockwise
    correction in degrees that the caller adds to the page rotation afterwards.

    Pages that already carry native text or a layer of an earlier run are left
    untouched. Text-less pages with no usable image (e.g. genuinely blank pages) are
    skipped. When no page receives a text layer the file is returned byte-stable
    without a rewrite.

    Returns:
        ``(target_path, mean_confidence)`` where confidence is ``None`` when no
        new text was embedded.

    Raises:
        OcrUnavailableError: If tesseract cannot be located or used.
        OcrPasswordError: If the PDF is password protected.
        OcrError: If the PDF is corrupt or OCR fails.
    """
    try:
        return _ocr_pdf(pdf_path, language, output_path or pdf_path, max_pages, turn)
    except OcrError, OSError:
        raise
    except Exception as e:  # pypdf reads most of the file only when it is used
        raise OcrError(f"PDF {pdf_path.name} is unreadable: {e}") from e


def _run_tesseract(picture: Image.Image, language: str, filename: str) -> dict:
    """Return Tesseract's word table for *picture*."""
    _check_engine_version()
    try:
        return pytesseract.image_to_data(
            picture,
            lang=language,
            output_type=pytesseract.Output.DICT,
            timeout=OCR_PAGE_TIMEOUT_S,
        )
    except (SystemExit, subprocess.SubprocessError) as e:
        # pytesseract raises these when it cannot make out the engine's version.
        raise OcrUnavailableError(f"tesseract cannot be used: {e}") from e
    except (OSError, RuntimeError, ValueError, *_TESSERACT_ERRORS) as e:
        raise OcrError(f"OCR failed for {filename}: {e}") from e


@apply_configuration(**PDF_DECODE_LIMITS)
def _ocr_pdf(
    pdf_path: Path, language: str, target: Path, max_pages: int | None, turn: int
) -> tuple[Path, float | None]:
    _select_engine(language)

    reader = _open_reader(pdf_path)
    pages = list(reader.pages)
    pages_needing = [
        index
        for index, page in enumerate(pages)
        if _page_needs_ocr(page, MIN_OCR_CHARS_PER_PAGE)
    ][:max_pages]
    if not pages_needing:
        _materialize_output(target, pdf_path)
        return target, None
    try:
        ensure_all_pages_readable(reader, pdf_path.name)
    except ValueError as e:
        raise OcrError(str(e)) from e

    confidences: list[float] = []
    ocr_results: list[_PageText] = []
    for index in pages_needing:
        page = pages[index]
        extracted = _extract_page_image(page)
        if extracted is None:
            logger.info(
                "Page %d of %s has no usable image; skipping.",
                index + 1,
                pdf_path.name,
            )
            continue
        pil_image, image_size, matrix = extracted
        if pil_image.mode == "CMYK":  # pytesseract saves a PNG, which cannot hold it
            pil_image = pil_image.convert("RGB")
        page_turn = (shown_turn(page, matrix) + turn) % 360
        if page_turn:
            stored = pil_image
            pil_image = stored.rotate(-page_turn, expand=True)
            # pytesseract saves the picture in this format.
            pil_image.format = stored.format
            stored.close()
        try:
            data = _run_tesseract(pil_image, language, pdf_path.name)
        finally:
            pil_image.close()
        words, confidence = _parse_ocr_data(data)
        if not words:
            continue
        ocr_results.append(_PageText(index, words, image_size, matrix, page_turn))
        if confidence is not None:
            confidences.append(confidence)

    if not ocr_results:
        _materialize_output(target, pdf_path)
        return target, None

    try:
        writer = _copy_document(reader)
    except (PyPdfError, PyPdfDeprecationError, OSError, ValueError) as e:
        raise OcrError(f"Could not reparse {pdf_path.name} for OCR: {e}") from e

    for index, *layer in ocr_results:
        _append_text_layer(writer, writer.pages[index], *layer)

    try:
        atomic_write(target, lambda out: writer.write(out))
    except (PyPdfError, PyPdfDeprecationError, OSError, ValueError) as e:
        raise OcrError(f"Could not write OCR output for {pdf_path.name}: {e}") from e
    mean_confidence = sum(confidences) / len(confidences) if confidences else None
    logger.info(
        "Embedded OCR text layer into %s (pages OCR'd: %d).",
        target.name,
        len(ocr_results),
    )
    return target, mean_confidence
