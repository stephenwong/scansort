"""Tests for the picture decoder that blank check, preview and OCR share."""

import io
import zlib
from pathlib import Path
from unittest.mock import patch

import img2pdf
import pikepdf
import pytest
from PIL import Image, ImageChops, ImageDraw
from pypdf import PdfReader, apply_configuration
from pypdf.errors import LimitReachedError

from scansort.document import pictures
from scansort.document.pictures import PDF_DECODE_LIMITS, decode_picture
from scansort.document.preview import is_pdf_blank


def _scan(mode: str, size: tuple[int, int] = (603, 801)) -> Image.Image:
    """Return a printed page; its odd width leaves 1-bit rows with a split byte."""
    scan = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(scan)
    for y in range(80, size[1] - 80, 40):
        draw.rectangle((60, y, size[0] - 60, y + 12), fill=(20, 20, 60))
    return scan.convert(mode)


def _png_pdf(scan: Image.Image, **entries: object) -> bytes:
    """Store *scan* with PNG row filters and set *entries* of the picture."""
    png = io.BytesIO()
    # PNG has no CMYK, so such a scan replaces the pixels of a gray one.
    (scan.convert("L") if scan.mode == "CMYK" else scan).save(png, "PNG")
    with pikepdf.open(io.BytesIO(img2pdf.convert(png.getvalue()))) as pdf:
        picture = next(iter(pdf.pages[0].Resources.XObject.values()))
        if scan.mode == "CMYK":
            row = 4 * scan.width
            data = scan.tobytes()
            rows = (b"\0" + data[i : i + row] for i in range(0, len(data), row))
            picture.write(
                zlib.compress(b"".join(rows)),
                filter=pikepdf.Name.FlateDecode,
                decode_parms=pikepdf.Dictionary(
                    Predictor=15, Colors=4, BitsPerComponent=8, Columns=scan.width
                ),
            )
            picture.ColorSpace = pikepdf.Name.DeviceCMYK
        for name, value in entries.items():
            picture[f"/{name}"] = value
        out = io.BytesIO()
        pdf.save(out)
    return out.getvalue()


def _decode(pdf: bytes) -> Image.Image | None:
    page = PdfReader(io.BytesIO(pdf)).pages[0]
    return decode_picture(page, page.images.keys()[0])


@pytest.mark.parametrize("mode", ["1", "L", "RGB", "CMYK"])
def test_png_filtered_pictures_keep_their_exact_pixels(mode: str):
    scan = _scan(mode)
    decoded = _decode(_png_pdf(scan))
    assert decoded is not None
    difference = ImageChops.difference(decoded.convert("RGB"), scan.convert("RGB"))
    assert difference.getbbox() is None


def test_lossless_colour_page_is_not_encoded_a_second_time():
    """pypdf writes each picture as a new PNG: many seconds for a page at 600 dpi."""
    pdf = _png_pdf(_scan("RGB"))
    with patch("PIL.PngImagePlugin._save", side_effect=AssertionError("encoded")):
        decoded = _decode(pdf)
    assert decoded is not None
    assert decoded.size == (603, 801)


def test_picture_that_pikepdf_cannot_read_is_left_to_pypdf():
    pdf = _png_pdf(_scan("RGB"))
    error = pikepdf.UnsupportedImageTypeError("unknown colour space")
    with patch.object(pictures, "_decode_with_pikepdf", side_effect=error):
        decoded = _decode(pdf)
    assert decoded is not None
    assert decoded.convert("L").getextrema()[0] < 60


def test_picture_with_a_transparency_mask_keeps_the_mask():
    scan = _scan("RGB").convert("RGBA")
    scan.putalpha(Image.linear_gradient("L").resize(scan.size))
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(603, 801))
        with pikepdf.open(io.BytesIO(_png_pdf(scan.convert("RGB")))) as source:
            picture = pdf.copy_foreign(
                next(iter(source.pages[0].Resources.XObject.values()))
            )
        picture.SMask = pdf.make_indirect(
            pikepdf.Stream(
                pdf,
                scan.getchannel("A").tobytes(),
                Type=pikepdf.Name.XObject,
                Subtype=pikepdf.Name.Image,
                Width=603,
                Height=801,
                ColorSpace=pikepdf.Name.DeviceGray,
                BitsPerComponent=8,
            )
        )
        page.obj.Resources = pikepdf.Dictionary(
            XObject=pikepdf.Dictionary({"/Im0": picture})
        )
        page.obj.Contents = pdf.make_stream(b"q 603 0 0 801 0 0 cm /Im0 Do Q")
        out = io.BytesIO()
        pdf.save(out)
    decoded = _decode(out.getvalue())
    assert decoded is not None
    assert decoded.getchannel("A").getextrema() == (0, 255)


def test_picture_that_claims_an_absurd_size_is_refused():
    pdf = _png_pdf(_scan("L"), Width=200_000, Height=200_000)
    with pytest.raises(ValueError, match="too large"):
        _decode(pdf)


def test_picture_that_unpacks_to_far_more_than_it_declares_is_refused():
    packer = zlib.compressobj(1)
    block = bytes(1 << 20)
    data = b"".join(packer.compress(block) for _ in range(287)) + packer.flush()
    with pikepdf.open(io.BytesIO(_png_pdf(_scan("L")))) as pdf:
        picture = next(iter(pdf.pages[0].Resources.XObject.values()))
        parms = picture.DecodeParms
        picture.write(data, filter=pikepdf.Name.FlateDecode, decode_parms=parms)
        out = io.BytesIO()
        pdf.save(out)
    with (
        apply_configuration(**PDF_DECODE_LIMITS),
        pytest.raises(LimitReachedError),
    ):
        _decode(out.getvalue())


def test_picture_with_absurdly_long_rows_is_refused():
    """The row buffer of qpdf follows /Columns, however small the picture is."""
    with pikepdf.open(io.BytesIO(_png_pdf(_scan("L")))) as pdf:
        picture = next(iter(pdf.pages[0].Resources.XObject.values()))
        picture.DecodeParms.Columns = 200_000_000
        out = io.BytesIO()
        pdf.save(out)
    with pytest.raises(LimitReachedError):
        _decode(out.getvalue())


def test_faint_print_in_a_one_bit_png_scan_is_not_blank(tmp_path: Path):
    """pypdf garbles the rows of such a scan, so its result cannot be trusted."""
    blank, printed = tmp_path / "blank.pdf", tmp_path / "printed.pdf"
    blank.write_bytes(_png_pdf(Image.new("1", (603, 801), 1)))
    printed.write_bytes(_png_pdf(_scan("1")))
    assert is_pdf_blank(blank) is True
    assert is_pdf_blank(printed) is False
