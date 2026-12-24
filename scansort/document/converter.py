"""Document conversion and normalization to standard PDF."""

import io
import logging
import shutil
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO

import img2pdf
from PIL import Image, ImageOps, ImageSequence, PngImagePlugin
from PIL.ExifTags import Base as ExifTag
from pypdf import PdfWriter, apply_configuration

from scansort.core.constants import DEFAULT_DPI, SUPPORTED_EXTENSIONS
from scansort.core.fs import atomic_write

logger = logging.getLogger(__name__)


def is_supported_format(path: Path) -> bool:
    """Check if the given file has a supported document or image extension."""
    return path.suffix.lower() in SUPPORTED_EXTENSIONS


_JPEG_EXTENSIONS: frozenset[str] = frozenset({".jpg", ".jpeg"})
_HIGH_BIT_GRAY_MODES: tuple[str, ...] = ("I", "I;16", "I;16B", "I;16L", "I;16N")

# img2pdf raises these for inputs it cannot wrap losslessly; Pillow fallback handles them.
_IMG2PDF_FALLBACK_ERRORS: tuple[type[BaseException], ...] = (
    img2pdf.ImageOpenError,
    img2pdf.PdfTooLargeError,
    img2pdf.ExifOrientationError,
    img2pdf.AlphaChannelError,
    img2pdf.JpegColorspaceError,
    img2pdf.UnsupportedColorspaceError,
    img2pdf.NegativeDimensionError,
    OSError,
    ValueError,
)


def _normalize_frame_to_rgb(frame: Image.Image) -> Image.Image:
    """Safely convert an image frame to RGB, compositing transparency onto white.

    1-bit and 8-bit gray frames are returned unchanged, so that they stay lossless.
    """
    if frame.mode in _HIGH_BIT_GRAY_MODES:
        # 16-bit/int grayscale must be scaled 16->8 bits; Pillow's convert("RGB")
        # saturates every sample >= 256 to 255, blanking real scans. Byte-swapped
        # and native-endian variants (I;16B/L/N) reject point() directly, so all
        # high-bit modes are funneled through the canonical "I" mode first.
        canonical = frame.convert("I")
        _, high = canonical.getextrema()
        # Plain 32-bit "I" is not range-bounded: some writers store 0-255
        # samples there, which the 16-bit divisor would collapse to black.
        if frame.mode == "I" and high <= 255:
            return canonical.convert("L").convert("RGB")
        full_scale = 4095 if high <= 4095 else 65535  # 12-bit or 16-bit samples
        scaled = canonical.point(lambda v: v * (255 / full_scale))
        return scaled.convert("L").convert("RGB")
    if frame.has_transparency_data:
        rgba = frame.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        alpha_composite = Image.alpha_composite(background, rgba)
        return alpha_composite.convert("RGB")
    if frame.mode in ("1", "L"):
        return frame
    return frame.convert("RGB")


def _extract_dpi(
    img: Image.Image, default: float = DEFAULT_DPI, axis: int = 0
) -> float:
    """Extract the DPI along *axis* (0: x, 1: y) from image info or return default."""
    dpi_info = img.info.get("dpi")
    if isinstance(dpi_info, (tuple, list)) and len(dpi_info) > 0:
        try:
            val = float(dpi_info[axis])
            if val > 1:  # Pillow reports a TIFF without resolution tags as (1, 1)
                return val
        except ValueError, TypeError, IndexError:
            pass
    elif isinstance(dpi_info, (int, float)) and dpi_info > 0:
        return float(dpi_info)
    return default


def _convert_jpeg_lossless(input_path: Path, target_pdf: Path) -> None:
    """Lossless wrapping of JPEG streams via img2pdf (preserves exact DPI and zero re-compression)."""
    data = input_path.read_bytes()
    kwargs: dict[str, Any] = {}
    with Image.open(input_path) as probe:
        has_dpi = bool(probe.info.get("dpi"))
        if probe.format == "MPO":
            # Hide the multi-picture index of phone photos: img2pdf would make a page
            # of every picture in it, and fail when an editor removed one of them.
            data = data.replace(b"MPF\0", b"mpf\0", 1)
        try:
            orientation = probe.getexif().get(ExifTag.Orientation, 1)
        except Exception:  # noqa: BLE001 - damaged EXIF raises varied errors
            orientation = None
    if orientation not in range(1, 9):
        kwargs["rotation"] = img2pdf.Rotation.none
    # img2pdf wraps DPI-less JPEGs at its own 96 dpi default, inconsistent with
    # the Pillow path's DEFAULT_DPI; supply a fixed layout for that case only.
    if not has_dpi:
        kwargs["layout_fun"] = img2pdf.get_fixed_dpi_layout_fun(
            (DEFAULT_DPI, DEFAULT_DPI)
        )
    atomic_write(
        target_pdf, lambda out: img2pdf.convert(data, outputstream=out, **kwargs)
    )
    logger.info(
        "Wrapped JPEG %s into PDF %s losslessly via img2pdf.",
        input_path.name,
        target_pdf.name,
    )


def _page_frames(img: Image.Image) -> Iterator[Image.Image]:
    """Yield the frames of *img* that are pages, without helper pictures."""
    frames = ImageSequence.Iterator(img)
    first_width = img.width
    yield next(frames)
    if img.format == "MPO":  # the other pictures of a phone photo are no pages
        return
    for frame in frames:
        subfile_type = getattr(frame, "tag_v2", {}).get(ExifTag.NewSubfileType, 0)
        if subfile_type & 1 and frame.width < first_width:
            continue  # reduced copy of another page
        yield frame


def _read_page(frame: Image.Image) -> tuple[Image.Image, tuple[float, float]]:
    """Return a normalized, upright copy of *frame* and its (x, y) DPI."""
    # exif_transpose returns a copy without the TIFF tags, so read them first.
    x = _extract_dpi(frame)
    y = _extract_dpi(frame, x, axis=1)
    if frame.getexif().get(ExifTag.Orientation, 1) in (5, 6, 7, 8):
        x, y = y, x  # stored sideways
    photometric = getattr(frame, "tag_v2", {}).get(ExifTag.PhotometricInterpretation)
    white_is_zero = frame.mode == "I;16" and photometric == 0
    page = ImageOps.exif_transpose(frame)
    if white_is_zero:  # Pillow itself inverts only samples of up to 8 bits
        page = page.point(lambda v: v * -1 + 65535)
    return _normalize_frame_to_rgb(page), (x, y)


def _one_page_pdf(
    page: Image.Image, dpi: tuple[float, float], *, lossless: bool
) -> bytes:
    """Return *page* as a one-page PDF, as JPEG unless it must stay *lossless*."""
    if lossless:
        picture = io.BytesIO()
        if page.mode == "1":  # pypdf misreads 1-bit pictures that come from a PNG
            # img2pdf takes a single strip over as it is; to join several strips it
            # changes a global of Pillow, which other threads would notice.
            page.save(
                picture,
                format="TIFF",
                compression="group4",
                icc_profile=None,
                tiffinfo={ExifTag.RowsPerStrip: page.height},
            )
        else:
            # img2pdf copies all data read so far for each data chunk, and Pillow writes
            # one per 64 KB: minutes for a colour page at 600 dpi. So join the chunks.
            chunks = PngImagePlugin.getchunks(page, icc_profile=None)
            picture.write(b"\x89PNG\r\n\x1a\n")
            for name in (b"IHDR", b"IDAT", b"IEND"):
                parts = (data for chunk, data, _ in chunks if chunk == name)
                PngImagePlugin.putchunk(picture, name, *parts)
        try:
            layout = img2pdf.get_fixed_dpi_layout_fun(dpi)
            return img2pdf.convert(picture.getvalue(), layout_fun=layout)
        except _IMG2PDF_FALLBACK_ERRORS as e:
            logger.warning(
                "Could not embed a page losslessly (%s). Falling back to Pillow.", e
            )
    pdf = io.BytesIO()
    page.save(pdf, format="PDF", dpi=dpi)
    return pdf.getvalue()


def _convert_image_via_pillow(input_path: Path, target_pdf: Path) -> int:
    """Convert an image to PDF via Pillow supporting multi-frame images."""
    # A JPEG gets here only if img2pdf cannot wrap it; it is lossy already.
    lossless = input_path.suffix.lower() not in _JPEG_EXTENSIONS
    writer = PdfWriter()

    def _append_page(frame: Image.Image) -> tuple[float, float]:
        page, dpi = _read_page(frame)
        pdf = _one_page_pdf(page, dpi, lossless=lossless)
        # The default limit of 75 MB is too low for a noisy colour page at 600 dpi.
        with apply_configuration(maximum_declared_stream_length=len(pdf)):
            writer.append(io.BytesIO(pdf))
        return dpi

    # Given a path, Pillow maps some uncompressed files into memory and then scrambles
    # gray TIFFs that are stored sideways; it does not do that with an open file.
    with open(input_path, "rb") as source, Image.open(source) as img:
        # Only compressed pages stay in memory: Pillow needs 35 MB for an uncompressed
        # A4 colour page at 300 dpi and 139 MB at 600 dpi. The first page is converted
        # before the target is touched, the others while it is written.
        frames = _page_frames(img)
        first_dpi = _append_page(next(frames))

        def _write_pdf(out: BinaryIO) -> None:
            for frame in frames:
                _append_page(frame)
            now = time.strftime("D:%Y%m%d%H%M%SZ", time.gmtime())
            writer.add_metadata({"/CreationDate": now, "/ModDate": now})
            writer.write(out)

        atomic_write(target_pdf, _write_pdf)

    page_count = len(writer.pages)
    logger.info(
        "Converted image %s to PDF %s via Pillow (%d pages, %.0f x %.0f DPI).",
        input_path.name,
        target_pdf.name,
        page_count,
        *first_dpi,
    )
    return page_count


def convert_to_pdf(input_path: Path, output_path: Path | None = None) -> Path:
    """Normalize an incoming document (PDF, JPG, PNG, TIFF) into a standard PDF file.

    Args:
        input_path: Path to the source file.
        output_path: Optional explicit destination path. If omitted, uses input name with .pdf suffix.

    Returns:
        Path to the output PDF file.

    Raises:
        FileNotFoundError: If input_path does not exist.
        ValueError: If the file format is not supported.
    """
    if not input_path.is_file():
        raise FileNotFoundError(f"Input file not found: {input_path}")

    if not is_supported_format(input_path):
        ext = input_path.suffix.lower()
        raise ValueError(
            f"Unsupported file format '{ext}' for file {input_path.name}. "
            f"Supported extensions: {', '.join(sorted(SUPPORTED_EXTENSIONS))}"
        )

    ext = input_path.suffix.lower()

    # If it is already a PDF, passthrough or copy (atomically: a partial copy
    # must never truncate an existing target).
    if ext == ".pdf":
        if output_path is None or output_path.resolve() == input_path.resolve():
            return input_path
        target_pdf = output_path
        target_pdf.parent.mkdir(parents=True, exist_ok=True)
        with open(input_path, "rb") as src:
            atomic_write(target_pdf, lambda out: shutil.copyfileobj(src, out))
        return target_pdf

    target_pdf = output_path or input_path.with_suffix(".pdf")
    if output_path is not None and target_pdf.resolve() == input_path.resolve():
        raise ValueError(f"output_path must differ from the input file: {input_path}")
    target_pdf.parent.mkdir(parents=True, exist_ok=True)

    if ext in _JPEG_EXTENSIONS:
        try:
            _convert_jpeg_lossless(input_path, target_pdf)
            return target_pdf
        except PermissionError:
            raise
        except _IMG2PDF_FALLBACK_ERRORS as e:
            logger.warning(
                "img2pdf failed on %s (%s). Falling back to Pillow.",
                input_path.name,
                e,
            )

    _convert_image_via_pillow(input_path, target_pdf)
    return target_pdf
