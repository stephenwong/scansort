"""Unit tests for scansort.image_converter module."""

import struct
import weakref
from array import array
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import img2pdf
import pikepdf
import pytest
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps
from pypdf import PdfReader, apply_configuration

from scansort.document.converter import (
    _extract_dpi,
    convert_to_pdf,
    is_supported_format,
)


def _create_sample_image(
    path: Path, img_format: str = "JPEG", size=(100, 100), color="white"
):
    img = Image.new("RGB", size, color=color)
    img.save(path, format=img_format)


def test_is_supported_format():
    assert is_supported_format(Path("scan.pdf")) is True
    assert is_supported_format(Path("scan.PDF")) is True
    assert is_supported_format(Path("scan.jpg")) is True
    assert is_supported_format(Path("scan.jpeg")) is True
    assert is_supported_format(Path("scan.png")) is True
    assert is_supported_format(Path("scan.tiff")) is True
    assert is_supported_format(Path("scan.txt")) is False
    assert is_supported_format(Path("scan.tmp")) is False


def test_pdf_passthrough(tmp_path: Path):
    pdf_file = tmp_path / "original.pdf"
    pdf_file.write_bytes(b"%PDF-1.5 test content")

    result = convert_to_pdf(pdf_file)
    assert result == pdf_file
    assert result.read_bytes().startswith(b"%PDF")


def test_convert_jpeg_to_pdf(tmp_path: Path):
    jpg_file = tmp_path / "scan.jpg"
    _create_sample_image(jpg_file, img_format="JPEG")

    pdf_result = convert_to_pdf(jpg_file)
    assert pdf_result.exists()
    assert pdf_result.suffix.lower() == ".pdf"
    assert pdf_result.read_bytes().startswith(b"%PDF")


def test_convert_png_to_pdf(tmp_path: Path):
    png_file = tmp_path / "scan.png"
    _create_sample_image(png_file, img_format="PNG")

    pdf_result = convert_to_pdf(png_file)
    assert pdf_result.exists()
    assert pdf_result.suffix.lower() == ".pdf"
    assert pdf_result.read_bytes().startswith(b"%PDF")


def test_unsupported_format_raises(tmp_path: Path):
    text_file = tmp_path / "readme.txt"
    text_file.write_text("Hello world", encoding="utf-8")

    with pytest.raises(ValueError, match="Unsupported file format"):
        convert_to_pdf(text_file)


def test_convert_jpeg_fallback_to_pillow(tmp_path: Path):
    jpg_file = tmp_path / "scan_fallback.jpg"
    _create_sample_image(jpg_file, img_format="JPEG")

    with patch("img2pdf.convert", side_effect=OSError("img2pdf failed")):
        pdf_result = convert_to_pdf(jpg_file)
        assert pdf_result.exists()
        assert pdf_result.suffix.lower() == ".pdf"
        assert pdf_result.read_bytes().startswith(b"%PDF")


def test_multipage_tiff_preserves_all_pages(tmp_path: Path):
    tiff_file = tmp_path / "scan.tiff"
    f1 = Image.new("RGB", (50, 50), "red")
    f2 = Image.new("RGB", (50, 50), "green")
    f1.save(tiff_file, save_all=True, append_images=[f2])

    out_pdf = convert_to_pdf(tiff_file)
    reader = PdfReader(out_pdf)
    assert len(reader.pages) == 2


def test_convert_pdf_to_custom_output_path(tmp_path: Path):
    input_pdf = tmp_path / "source.pdf"
    input_pdf.write_bytes(b"%PDF-1.5 test")
    dest_pdf = tmp_path / "destination.pdf"

    result = convert_to_pdf(input_pdf, output_path=dest_pdf)
    assert result == dest_pdf
    assert dest_pdf.exists()
    assert dest_pdf.read_bytes() == b"%PDF-1.5 test"


def test_convert_to_pdf_missing_file_raises_file_not_found(tmp_path: Path):
    missing = tmp_path / "nonexistent.jpg"
    with pytest.raises(FileNotFoundError, match="Input file not found"):
        convert_to_pdf(missing)


def test_convert_to_pdf_same_file_syntactic_difference(tmp_path: Path, monkeypatch):
    input_pdf = tmp_path / "doc.pdf"
    input_pdf.write_bytes(b"%PDF-1.5 content")

    # Relative path vs absolute path to the same file
    monkeypatch.chdir(tmp_path)
    rel_path = Path(input_pdf.name)
    res = convert_to_pdf(rel_path, output_path=input_pdf.resolve())
    assert res.resolve() == input_pdf.resolve()


def test_convert_to_pdf_rgba_composited_on_white_background(tmp_path: Path):
    png_path = tmp_path / "transparent.png"
    # Transparent image (fully transparent red)
    img = Image.new("RGBA", (10, 10), (255, 0, 0, 0))
    img.save(png_path, format="PNG")

    pdf_path = tmp_path / "transparent.pdf"
    convert_to_pdf(png_path, output_path=pdf_path)

    reader = PdfReader(pdf_path)
    page = reader.pages[0]
    # Extract image from page and verify background pixel is white (255, 255, 255) not black (0, 0, 0)
    for img_obj in page.images:
        extracted = img_obj.image.convert("RGB")
        pixel = extracted.getpixel((0, 0))
        assert pixel == (255, 255, 255)


def test_convert_to_pdf_malformed_dpi(tmp_path: Path):
    img_path = tmp_path / "odd_dpi.png"

    # Test empty tuple DPI
    img = Image.new("RGB", (10, 10), "white")
    img.info["dpi"] = ()
    img.save(img_path, format="PNG")

    out_pdf = convert_to_pdf(img_path)
    assert out_pdf.exists()

    # Test None DPI
    img.info["dpi"] = None
    img.save(img_path, format="PNG")
    out_pdf2 = convert_to_pdf(img_path)
    assert out_pdf2.exists()


def test_convert_to_pdf_failed_conversion_cleans_up_target(tmp_path: Path):
    img_path = tmp_path / "valid.jpg"
    _create_sample_image(img_path, img_format="JPEG")
    target_pdf = tmp_path / "failed.pdf"

    with (
        patch("img2pdf.convert", side_effect=ValueError("Encoding error")),
        patch.object(Image.Image, "save", side_effect=RuntimeError("Pillow failed")),
        pytest.raises(RuntimeError),
    ):
        convert_to_pdf(img_path, output_path=target_pdf)

    # Failed conversion must not leak a 0-byte PDF
    assert not target_pdf.exists()


def test_extract_dpi_edge_cases():
    img = Image.new("RGB", (10, 10))
    # Scalar DPI
    img.info["dpi"] = 150
    assert _extract_dpi(img) == 150.0

    # Invalid string in tuple
    img.info["dpi"] = ("invalid",)
    assert _extract_dpi(img) == 300.0


def test_convert_to_pdf_failure_preserves_pre_existing_target(tmp_path: Path):
    img_path = tmp_path / "valid.jpg"
    _create_sample_image(img_path, img_format="JPEG")
    target_pdf = tmp_path / "precious.pdf"
    target_pdf.write_bytes(b"existing valid pdf")

    with (
        patch("img2pdf.convert", side_effect=ValueError("Encoding error")),
        patch.object(Image.Image, "save", side_effect=RuntimeError("Pillow failed")),
        pytest.raises(RuntimeError),
    ):
        convert_to_pdf(img_path, output_path=target_pdf)

    # atomic_write only ever replaces the target on success, so a target that
    # exists after a failure must be the caller's pre-existing file.
    assert target_pdf.read_bytes() == b"existing valid pdf"


def test_convert_to_pdf_failure_leaves_no_partial_target(tmp_path: Path):
    img_path = tmp_path / "valid.jpg"
    _create_sample_image(img_path, img_format="JPEG")
    target_pdf = tmp_path / "fresh.pdf"

    with (
        patch("img2pdf.convert", side_effect=ValueError("Encoding error")),
        patch.object(Image.Image, "save", side_effect=RuntimeError("Pillow failed")),
        pytest.raises(RuntimeError),
    ):
        convert_to_pdf(img_path, output_path=target_pdf)

    assert not target_pdf.exists()


def test_convert_to_pdf_failure_never_deletes_input_file(tmp_path: Path):
    img_path = tmp_path / "original.jpg"
    _create_sample_image(img_path, img_format="JPEG")
    original = img_path.read_bytes()

    # A failed conversion with a distinct output path must not delete the input.
    with (
        patch("img2pdf.convert", side_effect=ValueError("Encoding error")),
        patch.object(Image.Image, "save", side_effect=RuntimeError("Pillow failed")),
        pytest.raises(RuntimeError),
    ):
        convert_to_pdf(img_path, output_path=tmp_path / "out.pdf")

    assert img_path.read_bytes() == original


def test_convert_to_pdf_same_path_guard_preserves_input(tmp_path: Path):
    img_path = tmp_path / "original.jpg"
    _create_sample_image(img_path, img_format="JPEG")
    original = img_path.read_bytes()

    with pytest.raises(ValueError, match="output_path"):
        convert_to_pdf(img_path, output_path=img_path)

    assert img_path.read_bytes() == original, "Input must never be overwritten"


def test_16bit_grayscale_preserved_not_saturated(tmp_path: Path):
    """16-bit grayscale scans must scale to 8-bit, not saturate to blank."""
    from scansort.document.converter import convert_to_pdf

    src = tmp_path / "deep16.png"
    img = Image.new("I;16", (64, 64))
    pixels = img.load()
    for y in range(64):
        for x in range(64):
            pixels[x, y] = 6000  # typical ink level (~9% reflectance)
    img.save(src, format="PNG")

    pdf_out = convert_to_pdf(src, output_path=tmp_path / "deep16.pdf")

    with Image.open(src) as check:
        assert check.mode == "I;16"
    reader = PdfReader(pdf_out)
    page_img = reader.pages[0].images[0]
    extracted = Image.open(BytesIO(page_img.data)).convert("L")
    min_px, max_px = extracted.getextrema()
    # Saturated output would be near-white (>=250); scaled output stays dark.
    assert max_px < 80, f"16-bit content saturated to {max_px}"


def test_mirror_orientation_jpeg_converts(tmp_path: Path):
    """EXIF mirror-orientation JPEGs must fall back to Pillow and flip."""
    from scansort.document.converter import convert_to_pdf

    src = tmp_path / "mirrored.jpg"
    img = Image.new("RGB", (120, 60), "white")
    for y in range(60):
        for x in range(60):
            img.putpixel((x, y), (255, 0, 0))  # left half red
    for y in range(60):
        for x in range(60, 120):
            img.putpixel((x, y), (0, 0, 255))  # right half blue
    exif = Image.Exif()
    exif[0x0112] = 2  # Mirror horizontal
    img.save(src, format="JPEG", exif=exif)

    pdf_out = convert_to_pdf(src, output_path=tmp_path / "mirrored.pdf")
    assert pdf_out.exists()

    page_img = PdfReader(pdf_out).pages[0].images[0]
    extracted = Image.open(BytesIO(page_img.data)).convert("RGB")
    # Orientation=2 mirrors horizontally: blue should now be on the LEFT.
    left_px = extracted.getpixel((5, 30))
    assert left_px[2] > 200 and left_px[0] < 60, (
        f"expected mirrored left-blue, got {left_px}"
    )
    right_px = extracted.getpixel((115, 30))
    assert right_px[0] > 200 and right_px[2] < 60, f"expected right-red, got {right_px}"


@pytest.mark.parametrize("mode", ["I", "I;16", "I;16B", "I;16L", "I;16N"])
def test_normalize_high_bit_gray_modes_no_crash_no_saturation(mode):
    """All high-bit gray modes must normalize without ValueError or white saturation."""
    from scansort.document.converter import _normalize_frame_to_rgb

    frame = Image.new(mode, (16, 16), 6000)
    rgb = _normalize_frame_to_rgb(frame)

    assert rgb.mode == "RGB"
    # A 6000/65535 sample must map dark, not saturate to white.
    extrema = rgb.getextrema()
    assert all(channel_max < 128 for _, channel_max in extrema)


def test_convert_16bit_tiff_end_to_end(tmp_path: Path):
    """A 16-bit TIFF scan must convert to PDF without ValueError."""
    img_path = tmp_path / "scan16.tiff"
    Image.new("I;16", (16, 16), 6000).save(img_path, format="TIFF")

    out = convert_to_pdf(img_path)

    assert out.exists() and out.stat().st_size > 0
    assert out.read_bytes()[:5] == b"%PDF-"


def test_convert_dpi_less_jpeg_matches_png_page_size(tmp_path: Path):
    """A DPI-less JPEG must get the same physical page size as a DPI-less PNG."""
    jpeg_path = tmp_path / "plain.jpg"
    png_path = tmp_path / "plain.png"
    Image.new("RGB", (300, 300)).save(jpeg_path, format="JPEG")  # no dpi info
    Image.new("RGB", (300, 300)).save(png_path, format="PNG")

    jpeg_out = convert_to_pdf(jpeg_path)
    png_out = convert_to_pdf(png_path)

    from pypdf import PdfReader

    jpeg_box = PdfReader(str(jpeg_out)).pages[0].mediabox
    png_box = PdfReader(str(png_out)).pages[0].mediabox
    assert abs(float(jpeg_box.width) - float(png_box.width)) < 2.0
    assert abs(float(jpeg_box.height) - float(png_box.height)) < 2.0


def test_convert_pdf_passthrough_atomic_on_failure(tmp_path: Path):
    """A failing passthrough copy must not truncate an existing target."""
    src_pdf = tmp_path / "source.pdf"
    src_pdf.write_bytes(b"%PDF-1.4 original bytes")
    target = tmp_path / "existing.pdf"
    target.write_bytes(b"%PDF-1.4 previous content")

    with (
        patch("shutil.copyfileobj", side_effect=OSError("disk full")),
        pytest.raises(OSError),
    ):
        convert_to_pdf(src_pdf, output_path=target)

    assert target.read_bytes() == b"%PDF-1.4 previous content"


def test_mode_i_low_range_not_blackened():
    """F63: plain mode 'I' data in the 0-255 range must not be scaled to black."""
    from scansort.document.converter import _normalize_frame_to_rgb

    frame = Image.new("I", (8, 8), 200)
    rgb = _normalize_frame_to_rgb(frame)
    extrema = rgb.getextrema()
    assert all(ch_min == 200 and ch_max == 200 for ch_min, ch_max in extrema)


def test_multiframe_tiff_normalizes_lazily(tmp_path: Path, monkeypatch):
    """F65: frames must be normalized during save, not all materialized up front."""
    from scansort.document import converter
    from scansort.document.converter import convert_to_pdf

    frames = [
        Image.new("RGB", (20, 20), color=(i * 40, i * 40, i * 40)) for i in range(3)
    ]
    src = tmp_path / "multi.tiff"
    frames[0].save(src, format="TIFF", save_all=True, append_images=frames[1:])

    real_atomic_write = converter.atomic_write
    real_normalize = converter._normalize_frame_to_rgb
    normalize_calls = {"count": 0}
    pre_save_calls = {"value": None}

    def counting_normalize(frame):
        normalize_calls["count"] += 1
        return real_normalize(frame)

    def recording_atomic_write(path, writer):
        pre_save_calls["value"] = normalize_calls["count"]
        return real_atomic_write(path, writer)

    monkeypatch.setattr(converter, "_normalize_frame_to_rgb", counting_normalize)
    monkeypatch.setattr(converter, "atomic_write", recording_atomic_write)

    out = convert_to_pdf(src)

    assert PdfReader(str(out)).get_num_pages() == 3
    assert normalize_calls["count"] == 3
    assert pre_save_calls["value"] == 1


def _page_image(page: pikepdf.Page) -> pikepdf.Object:
    """Return the only image object of *page*."""
    ((_, image),) = page.obj.Resources.XObject.items()
    return image


def _filed_pictures(pdf_path: Path) -> list[Image.Image]:
    """Return the picture on every page, decoded by pikepdf."""
    with pikepdf.open(pdf_path) as pdf:
        return [
            pikepdf.PdfImage(_page_image(page)).as_pil_image() for page in pdf.pages
        ]


def _page_sizes(pdf_path: Path) -> list[tuple[int, int]]:
    """Return the (width, height) of every page in whole points."""
    boxes = [page.mediabox for page in PdfReader(pdf_path).pages]
    return [(round(box.width), round(box.height)) for box in boxes]


def _printed_page(size: tuple[int, int], paper: int = 255) -> Image.Image:
    """Return a gray page with a few lines of print."""
    page = Image.new("L", size, paper)
    draw = ImageDraw.Draw(page)
    for y in range(40, size[1] - 40, 40):
        draw.text((40, y), "Invoice total due", 20, ImageFont.load_default(24))
    return page


@pytest.mark.parametrize(
    ("name", "mode", "options"),
    [
        ("fax.tif", "1", {"compression": "group4"}),
        ("fax.png", "1", {}),
        ("gray.tiff", "L", {"compression": "tiff_lzw"}),
        ("colour.png", "RGB", {}),
    ],
)
def test_png_and_tiff_pages_keep_every_pixel(
    tmp_path: Path, name: str, mode: str, options: dict
):
    page = _printed_page((603, 801))  # widths that do not fill the last byte of a row
    if mode == "RGB":
        page = ImageOps.colorize(page, "navy", "ivory")
        page = ImageChops.add(page, Image.effect_noise(page.size, 20).convert("RGB"))
    page = page.convert(mode)
    source = tmp_path / name
    page.save(source, dpi=(200, 200), **options)

    pdf = convert_to_pdf(source)

    (filed,) = _filed_pictures(pdf)
    assert (filed.mode, filed.size) == (page.mode, page.size)
    assert filed.convert("RGB").tobytes() == page.convert("RGB").tobytes()
    assert _page_sizes(pdf) == [(217, 288)]


def test_large_pages_are_embedded_without_limits_or_detours(tmp_path: Path):
    noise = Image.effect_noise((900, 1200), 80)
    colour, fax = tmp_path / "colour.png", tmp_path / "fax.tif"
    noise.convert("RGB").save(colour)
    noise.convert("1").save(fax)

    # A noisy colour page at 600 dpi is above the 75 MB that pypdf accepts by default.
    with (
        patch("img2pdf.convert", wraps=img2pdf.convert) as embed,
        apply_configuration(maximum_declared_stream_length=1000),
    ):
        (filed,) = _filed_pictures(convert_to_pdf(colour))
    assert filed.tobytes() == noise.convert("RGB").tobytes()
    assert embed.call_args.args[0].count(b"IDAT") == 1  # img2pdf is slow with many

    # Joining strips would make img2pdf change a global of Pillow during the save.
    with patch("img2pdf.transcode_monochrome", side_effect=AssertionError):
        (filed,) = _filed_pictures(convert_to_pdf(fax))
    assert filed.tobytes() == noise.convert("1").tobytes()


def test_lossless_embedding_failure_falls_back_to_pillow(tmp_path: Path, caplog):
    source = tmp_path / "scan.png"
    _printed_page((600, 800)).save(source, dpi=(150, 150))

    with patch("img2pdf.convert", side_effect=img2pdf.PdfTooLargeError("too large")):
        pdf = convert_to_pdf(source)

    assert _page_sizes(pdf) == [(288, 384)]
    (filed,) = _filed_pictures(pdf)
    assert filed.convert("L").getextrema()[0] < 60
    assert "too large" in caplog.text


@pytest.mark.parametrize("mode", ["L", "RGB"])
def test_png_with_a_dark_transparent_colour_is_filed_on_white(
    tmp_path: Path, mode: str
):
    # Optimizers store black print on a transparent page with gray level 1 as the key.
    page = _printed_page((600, 800)).point(lambda v: int(v > 128)).convert(mode)
    source = tmp_path / "optimized.png"
    page.save(source, transparency=1 if mode == "L" else (1, 1, 1))

    (filed,) = _filed_pictures(convert_to_pdf(source))

    gray = filed.convert("L")
    assert gray.getpixel((5, 5)) == 255
    assert gray.getextrema()[0] < 20


def test_16bit_png_with_a_colour_key_gets_no_soft_mask(tmp_path: Path):
    samples = array("H", (v * 257 for v in _printed_page((400, 600)).tobytes()))
    source = tmp_path / "deep.png"
    Image.frombytes("I;16", (400, 600), samples.tobytes()).save(
        source, transparency=65535
    )

    with pikepdf.open(convert_to_pdf(source)) as pdf:
        assert "/SMask" not in _page_image(pdf.pages[0])


@pytest.mark.parametrize("orientation", [5, 6, 7, 8])
def test_uncompressed_gray_tiff_stored_sideways_is_filed_upright(
    tmp_path: Path, orientation: int
):
    upright = _printed_page((400, 600))
    turns = {5: "TRANSPOSE", 6: "ROTATE_90", 7: "TRANSVERSE", 8: "ROTATE_270"}
    stored = upright.transpose(Image.Transpose[turns[orientation]])
    source = tmp_path / "sideways.tif"
    stored.save(source, tiffinfo={274: orientation})

    (filed,) = _filed_pictures(convert_to_pdf(source))

    assert filed.size == upright.size
    assert filed.convert("L").tobytes() == upright.tobytes()


@pytest.mark.parametrize(
    ("paper", "ink", "tiffinfo"),
    [(4080, 0, {}), (0, 60000, {262: 0})],
    ids=["12-bit-samples", "white-is-zero"],
)
def test_deep_gray_tiff_is_filed_with_white_paper(
    tmp_path: Path, paper: int, ink: int, tiffinfo: dict
):
    print_mask = Image.new("1", (400, 600), 0)
    print_mask.paste(1, (100, 100, 300, 200))
    samples = array(
        "H", (ink if v else paper for v in print_mask.convert("L").tobytes())
    )
    page = Image.frombytes("I;16", (400, 600), samples.tobytes())
    source = tmp_path / "deep.tif"
    page.save(source, tiffinfo=tiffinfo, save_all=True, append_images=[page.copy()])

    filed = _filed_pictures(convert_to_pdf(source))

    assert len(filed) == 2
    for picture in filed:
        gray = picture.convert("L")
        assert gray.getpixel((5, 5)) > 240
        assert gray.getpixel((200, 150)) < 30


def test_tiff_without_resolution_tags_gets_the_default_dpi(tmp_path: Path):
    source = tmp_path / "plain.tiff"
    Image.new("L", (2480, 3508), 255).save(source)

    assert _page_sizes(convert_to_pdf(source)) == [(595, 842)]


def test_every_page_keeps_its_own_width_and_height(tmp_path: Path):
    fax = tmp_path / "fax.tiff"
    Image.new("1", (1728, 1078), 1).save(fax, dpi=(204, 98))
    assert _page_sizes(convert_to_pdf(fax)) == [(610, 792)]

    exif = Image.Exif()
    exif[0x0112] = 6  # stored sideways, so the two values belong to the other axes
    sideways = tmp_path / "sideways.png"
    Image.new("L", (1078, 1728), 255).save(sideways, dpi=(98, 204), exif=exif)
    assert _page_sizes(convert_to_pdf(sideways)) == [(610, 792)]

    mixed = tmp_path / "mixed.tiff"
    fine, coarse = Image.new("1", (2480, 3508), 1), Image.new("1", (1240, 1754), 1)
    coarse.encoderinfo = {"dpi": (150, 150)}
    fine.save(mixed, save_all=True, append_images=[coarse], dpi=(300, 300))
    assert _page_sizes(convert_to_pdf(mixed)) == [(595, 842), (595, 842)]


def test_converted_image_carries_its_creation_date(tmp_path: Path):
    source = tmp_path / "scan.tiff"
    pages = [Image.new("1", (100, 100), 1) for _ in range(2)]
    pages[0].save(source, save_all=True, append_images=pages[1:])

    metadata = PdfReader(convert_to_pdf(source)).metadata

    assert metadata is not None
    for date in (metadata.creation_date, metadata.modification_date):
        assert date is not None
        assert abs(datetime.now(UTC) - date) < timedelta(minutes=5)


def test_multipage_tiff_holds_at_most_two_uncompressed_pages(
    tmp_path: Path, monkeypatch
):
    from scansort.document import converter

    source = tmp_path / "long.tiff"
    pages = [_printed_page((300, 400)) for _ in range(6)]
    pages[0].save(source, save_all=True, append_images=pages[1:])

    converted: list[weakref.ref] = []
    alive: list[int] = []
    real_normalize = converter._normalize_frame_to_rgb

    def _tracking_normalize(frame):
        result = real_normalize(frame)
        converted.append(weakref.ref(result))
        alive.append(sum(ref() is not None for ref in converted))
        return result

    monkeypatch.setattr(converter, "_normalize_frame_to_rgb", _tracking_normalize)

    assert len(PdfReader(convert_to_pdf(source)).pages) == 6
    assert len(alive) == 6
    assert max(alive) <= 2


def _exif_orientation(value: int) -> bytes:
    """Return a minimal EXIF block that holds only the orientation."""
    return b"II*\0" + struct.pack("<IHHHIHHI", 8, 1, 0x0112, 3, 1, value, 0, 0)


@pytest.mark.parametrize(
    "exif",
    [_exif_orientation(0), _exif_orientation(9), b"\0" * 64],
    ids=["orientation-0", "orientation-9", "zeroed-exif"],
)
def test_jpeg_with_invalid_exif_is_embedded_unchanged(tmp_path: Path, exif: bytes):
    buf = BytesIO()
    _printed_page((600, 800)).save(buf, format="JPEG", quality=95, dpi=(150, 150))
    jpeg = buf.getvalue()
    body = b"Exif\0\0" + exif
    segment = b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body
    source = tmp_path / "phone.jpg"
    source.write_bytes(jpeg[:2] + segment + jpeg[2:])

    with pikepdf.open(convert_to_pdf(source)) as pdf:
        assert _page_image(pdf.pages[0]).read_raw_bytes() == source.read_bytes()


def _phone_photo() -> tuple[bytes, int]:
    """Return a JPEG with a gray gain map behind the photo, and the photo's size."""
    buf = BytesIO()
    photo = _printed_page((1600, 1200)).convert("RGB")
    gain_map = Image.new("L", (800, 600), 40)
    photo.save(buf, "MPO", save_all=True, append_images=[gain_map], quality=90)
    with Image.open(BytesIO(buf.getvalue())) as img:
        return buf.getvalue(), img.mpinfo[0xB002][0]["Size"]


def test_phone_photo_with_a_gain_map_is_one_page(tmp_path: Path, caplog):
    data, photo_size = _phone_photo()
    index = data.index(struct.pack("<I", photo_size))
    outdated = data[:index] + struct.pack("<I", photo_size // 2) + data[index + 4 :]
    variants = {
        "complete": data,
        "helper_removed": data[:photo_size],
        "outdated_index": outdated[:photo_size],
    }
    for name, content in variants.items():
        source = tmp_path / f"{name}.jpg"
        source.write_bytes(content)
        (filed,) = _filed_pictures(convert_to_pdf(source))
        with Image.open(BytesIO(data)) as photo:
            assert filed.convert("RGB").tobytes() == photo.convert("RGB").tobytes()
    assert "Falling back to Pillow" not in caplog.text

    # A mirrored photo takes the Pillow path, which must skip the gain map, too.
    exif = Image.Exif()
    exif[0x0112] = 2
    mirrored = tmp_path / "mirrored.jpg"
    with Image.open(BytesIO(data)) as photo:
        frames = [photo.convert("RGB"), Image.new("L", (800, 600), 40)]
    frames[0].save(
        mirrored, "MPO", save_all=True, append_images=frames[1:], exif=exif.tobytes()
    )
    assert [p.size for p in _filed_pictures(convert_to_pdf(mirrored))] == [(1600, 1200)]


def test_reduced_copies_in_a_tiff_are_no_pages(tmp_path: Path):
    source = tmp_path / "scan.tiff"
    page, thumbnail = _printed_page((600, 800)), Image.new("L", (150, 200), 200)
    thumbnail.encoderinfo = {"tiffinfo": {254: 1}}
    second = _printed_page((600, 800))  # a real page with the wrong tag
    second.encoderinfo = {"tiffinfo": {254: 1}}
    page.save(source, save_all=True, append_images=[thumbnail, second])

    sizes = [picture.size for picture in _filed_pictures(convert_to_pdf(source))]

    assert sizes == [(600, 800), (600, 800)]


def test_refused_access_is_not_taken_for_an_unsupported_picture(tmp_path: Path):
    """A picture that another program has locked must not lose quality."""
    photo = tmp_path / "scan.jpg"
    _create_sample_image(photo, img_format="JPEG")
    target = tmp_path / "scan.pdf"

    with (
        patch(
            "scansort.document.converter._convert_jpeg_lossless",
            side_effect=PermissionError("in use by another program"),
        ),
        pytest.raises(PermissionError, match="in use by another program"),
    ):
        convert_to_pdf(photo, output_path=target)
    assert not target.exists()
