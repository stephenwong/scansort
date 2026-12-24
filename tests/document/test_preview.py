"""Unit tests for PDF classification preview capping and local blank-page detection."""

import base64
import io
import random
import re
import zlib
from array import array
from pathlib import Path

import img2pdf
import pikepdf
import pytest
from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageStat
from pypdf import PageObject, PdfReader, PdfWriter, apply_configuration

from scansort.document.converter import convert_to_pdf
from scansort.document.preview import is_pdf_blank, prepare_pdf_for_classification


def _make_multipage_pdf(path: Path, num_pages: int, *, with_text: bool = True) -> Path:
    """Create a multi-page PDF using ReportLab-free content streams via PIL/img2pdf."""
    page_images: list[bytes] = []
    for idx in range(num_pages):
        img = Image.new("RGB", (500, 650), "white")
        if with_text:
            draw = ImageDraw.Draw(img)
            draw.rectangle([40, 40, 260, 120], fill="black")
            draw.text((50, 150), f"Page {idx + 1}", fill="black")
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        page_images.append(buf.getvalue())

    path.write_bytes(img2pdf.convert(page_images))
    return path


def test_prepare_pdf_returns_small_pdf_unchanged(tmp_path: Path):
    pdf_path = _make_multipage_pdf(tmp_path / "three_pages.pdf", 3)
    original_bytes = pdf_path.read_bytes()

    preview_bytes = prepare_pdf_for_classification(pdf_path, max_pages=4)
    assert preview_bytes == original_bytes


def test_prepare_pdf_caps_pages_without_mutating_source(tmp_path: Path):
    pdf_path = _make_multipage_pdf(tmp_path / "seven_pages.pdf", 7)
    original_bytes = pdf_path.read_bytes()

    preview_bytes = prepare_pdf_for_classification(pdf_path, max_pages=4)

    assert len(PdfReader(io.BytesIO(preview_bytes)).pages) == 4
    # Source file on disk remains untouched with all 7 pages
    assert pdf_path.read_bytes() == original_bytes
    assert len(PdfReader(io.BytesIO(pdf_path.read_bytes())).pages) == 7


def test_prepare_pdf_shrinks_pages_and_downscales_to_fit_max_bytes(tmp_path: Path):
    # Large noisy image that compresses into ~80-150 KB per page
    rng_img = Image.effect_noise((1200, 1600), 80.0).convert("RGB")
    buf = io.BytesIO()
    rng_img.save(buf, format="JPEG", quality=95)
    img_bytes = buf.getvalue()

    pdf_path = tmp_path / "heavy.pdf"
    pdf_path.write_bytes(img2pdf.convert([img_bytes, img_bytes, img_bytes]))

    # Cap aggressively to force page reduction and image downscaling
    max_bytes = 60 * 1024
    preview_bytes = prepare_pdf_for_classification(
        pdf_path, max_pages=4, max_bytes=max_bytes
    )

    assert len(preview_bytes) <= max_bytes
    assert len(PdfReader(io.BytesIO(preview_bytes)).pages) == 1


def test_prepare_pdf_rejects_corrupt_or_encrypted_pdf(tmp_path: Path):
    bad_pdf = tmp_path / "corrupt.pdf"
    bad_pdf.write_bytes(b"not a pdf")
    with pytest.raises(ValueError, match="unreadable"):
        prepare_pdf_for_classification(bad_pdf)

    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.encrypt("secret")
    enc_pdf = tmp_path / "locked.pdf"
    with enc_pdf.open("wb") as f:
        writer.write(f)

    with pytest.raises(ValueError, match="password protected"):
        prepare_pdf_for_classification(enc_pdf)


def test_is_pdf_blank_detects_pure_white_scanner_pages(tmp_path: Path):
    # Pure white scanner-sized image PDF (e.g. 800x1000)
    blank_pdf = _make_multipage_pdf(tmp_path / "blank_scan.pdf", 2, with_text=False)
    assert is_pdf_blank(blank_pdf) is True


def test_is_pdf_blank_tolerates_subtle_scanner_edge_shadow(tmp_path: Path):
    img = Image.new("RGB", (600, 800), "white")
    draw = ImageDraw.Draw(img)
    # 3px dark border artifact along the edge (inside the 2% crop margin)
    draw.rectangle([0, 0, 599, 2], fill="black")
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    pdf_path = tmp_path / "edge_shadow.pdf"
    pdf_path.write_bytes(img2pdf.convert(buf.getvalue()))

    assert is_pdf_blank(pdf_path) is True


def test_is_pdf_blank_detects_empty_a4_pdf(tmp_path: Path):
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    pdf_path = tmp_path / "empty_a4.pdf"
    with pdf_path.open("wb") as f:
        writer.write(f)

    assert is_pdf_blank(pdf_path) is True


def test_is_pdf_blank_false_for_tiny_test_fixtures_and_non_blank_scans(
    tmp_path: Path, minimal_pdf: Path
):
    # 72x72 minimal test PDF is too small to be a scanned page
    assert is_pdf_blank(minimal_pdf) is False

    # 200x200 synthetic test JPEG wrapped as PDF is below scanner page dimensions
    small_buf = io.BytesIO()
    Image.new("RGB", (200, 200), "white").save(small_buf, format="JPEG")
    small_pdf = tmp_path / "small.pdf"
    small_pdf.write_bytes(img2pdf.convert(small_buf.getvalue()))
    assert is_pdf_blank(small_pdf) is False

    # Scanner-sized PDF with actual ink/content on page 2 (page 1 blank)
    blank_buf = io.BytesIO()
    Image.new("RGB", (600, 800), "white").save(blank_buf, format="JPEG")
    ink_img = Image.new("RGB", (600, 800), "white")
    ImageDraw.Draw(ink_img).rectangle([100, 100, 350, 180], fill="black")
    ink_buf = io.BytesIO()
    ink_img.save(ink_buf, format="JPEG")
    mixed_pdf = tmp_path / "mixed.pdf"
    mixed_pdf.write_bytes(img2pdf.convert([blank_buf.getvalue(), ink_buf.getvalue()]))
    assert is_pdf_blank(mixed_pdf) is False


def test_is_pdf_blank_false_for_vector_content_pdf_and_corrupt(tmp_path: Path):
    from pypdf.generic import DecodedStreamObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    stream = DecodedStreamObject()
    stream.set_data(b"0 0 0 rg 50 50 200 200 re f")
    page[NameObject("/Contents")] = writer._add_object(stream)
    vector_pdf = tmp_path / "vector.pdf"
    with vector_pdf.open("wb") as f:
        writer.write(f)

    assert is_pdf_blank(vector_pdf) is False

    corrupt_pdf = tmp_path / "corrupt.pdf"
    corrupt_pdf.write_bytes(b"corrupt")
    assert is_pdf_blank(corrupt_pdf) is False


def test_is_pdf_blank_false_for_empty_and_text_pages(tmp_path: Path):
    from pypdf.generic import DecodedStreamObject, NameObject

    # 0-page PDF
    empty_writer = PdfWriter()
    empty_pdf = tmp_path / "zero_pages.pdf"
    with empty_pdf.open("wb") as f:
        empty_writer.write(f)
    assert is_pdf_blank(empty_pdf) is True

    # PDF with embedded text (>= 15 chars)
    text_writer = PdfWriter()
    page = text_writer.add_blank_page(width=595, height=842)
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 72 720 Td (Invoice Number 12345678) Tj ET")
    page[NameObject("/Contents")] = text_writer._add_object(stream)
    text_pdf = tmp_path / "text.pdf"
    with text_pdf.open("wb") as f:
        text_writer.write(f)
    assert is_pdf_blank(text_pdf) is False


def test_prepare_pdf_raises_when_vector_only_pdf_exceeds_max_bytes(tmp_path: Path):
    from pypdf.generic import DecodedStreamObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    stream = DecodedStreamObject()
    stream.set_data(b"0 0 0 rg 50 50 200 200 re f " * 200)
    page[NameObject("/Contents")] = writer._add_object(stream)
    vec_pdf = tmp_path / "big_vec.pdf"
    with vec_pdf.open("wb") as f:
        writer.write(f)

    with pytest.raises(ValueError, match="classification preview limit"):
        prepare_pdf_for_classification(vec_pdf, max_bytes=100)


def test_prepare_pdf_returns_raw_bytes_for_quirked_small_pdf(tmp_path: Path):
    quirked = tmp_path / "quirked.pdf"
    quirked.write_bytes(b"%PDF-1.4 truncated-eof")
    assert prepare_pdf_for_classification(quirked) == b"%PDF-1.4 truncated-eof"


def test_preview_handles_pypdf_deprecation_error(tmp_path: Path, monkeypatch):
    from pypdf.errors import DeprecationError

    pdf_path = _make_multipage_pdf(tmp_path / "legacy.pdf", 6)

    def _raise_deprecated(*_args, **_kwargs):
        raise DeprecationError("Deprecated filter abbreviation /A85")

    monkeypatch.setattr("scansort.document.preview.PdfReader", _raise_deprecated)
    assert is_pdf_blank(pdf_path) is False
    assert (
        prepare_pdf_for_classification(pdf_path, max_pages=4) == pdf_path.read_bytes()
    )
    with pytest.raises(ValueError, match="unreadable"):
        prepare_pdf_for_classification(pdf_path, max_pages=4, max_bytes=10)


def test_image_is_blank_downscales_before_grayscale_and_skips_second_stat(monkeypatch):
    from PIL import Image

    from scansort.document.preview import _image_is_blank

    convert_sizes: list[tuple[int, int]] = []
    orig_convert = Image.Image.convert

    def _spy_convert(self, mode=None, *args, **kwargs):
        if mode == "L":
            convert_sizes.append(self.size)
        return orig_convert(self, mode, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "convert", _spy_convert)
    monkeypatch.setattr(
        "PIL.ImageStat.Stat",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError("ImageStat.Stat should not recompute histogram")
        ),
    )

    blank_img = Image.new("RGB", (2000, 2400), (255, 255, 255))
    try:
        assert _image_is_blank(blank_img) is True
    finally:
        blank_img.close()

    assert convert_sizes
    assert max(convert_sizes[0]) <= 512

    inked_img = Image.new("RGB", (2000, 2400), (255, 255, 255))
    try:
        for x in range(400, 1200):
            for y in range(400, 600, 20):
                inked_img.putpixel((x, y), (0, 0, 0))
        assert _image_is_blank(inked_img) is False
    finally:
        inked_img.close()


def test_slice_pdf_pages_uses_pikepdf_not_pypdf(tmp_path: Path):
    """_slice_pdf_pages runs via pikepdf without constructing pypdf.PdfWriter."""
    from unittest.mock import patch

    from scansort.document.preview import _slice_pdf_pages

    src = tmp_path / "eight.pdf"
    writer = PdfWriter()
    for _ in range(8):
        writer.add_blank_page(width=72, height=72)
    with open(src, "wb") as f:
        writer.write(f)

    with (
        patch(
            "pypdf.PdfWriter",
            side_effect=AssertionError(
                "pypdf.PdfWriter should not be used for slicing"
            ),
        ),
        patch(
            "scansort.document.preview.PdfWriter",
            side_effect=AssertionError("PdfWriter should not be used for slicing"),
            create=True,
        ),
    ):
        sliced_bytes = _slice_pdf_pages(src, 4)

    out_reader = PdfReader(io.BytesIO(sliced_bytes))
    assert len(out_reader.pages) == 4


def _jpeg(picture: Image.Image, quality: int = 75) -> bytes:
    buf = io.BytesIO()
    picture.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _image_xobject(
    pdf: pikepdf.Pdf, data: bytes, size: tuple[int, int], **entries: object
) -> pikepdf.Object:
    """Store encoded picture *data* as it is; the default entries describe a colour JPEG."""
    defaults = {
        "Type": pikepdf.Name.XObject,
        "Subtype": pikepdf.Name.Image,
        "Width": size[0],
        "Height": size[1],
        "ColorSpace": pikepdf.Name.DeviceRGB,
        "BitsPerComponent": 8,
        "Filter": pikepdf.Name.DCTDecode,
    }
    merged = {k: v for k, v in (defaults | entries).items() if v is not None}
    return pdf.make_indirect(pikepdf.Stream(pdf, data, **merged))


def _save_pages(
    pdf: pikepdf.Pdf, path: Path, xobjects: dict[str, object], *contents: bytes
) -> Path:
    """Write one A4 page per content stream; all pages share one ``/Resources``."""
    resources = pdf.make_indirect(
        pikepdf.Dictionary(XObject=pikepdf.Dictionary(xobjects))
    )
    for content in contents:
        page = pdf.add_blank_page(page_size=(595, 842))
        page.obj.Resources = resources
        page.obj.Contents = pdf.make_stream(content)
    pdf.save(path)
    return path


def _draw(name: str) -> bytes:
    return b"q 595 0 0 842 0 0 cm /%s Do Q" % name.encode()


def _single_image_pdf(
    path: Path, data: bytes, size: tuple[int, int], **entries: object
) -> Path:
    """Write a page that shows only the picture *data*."""
    pdf = pikepdf.Pdf.new()
    image = _image_xobject(pdf, data, size, **entries)
    return _save_pages(pdf, path, {"/Im0": image}, _draw("Im0"))


def _text_page(size: tuple[int, int], top: int = 60) -> Image.Image:
    """Return a white gray page with lines of print from pixel row *top* on."""
    page = Image.new("L", size, 255)
    draw = ImageDraw.Draw(page)
    for y in range(top, size[1] - 60, 60):
        draw.text((60, y), "Invoice total due", 20, ImageFont.load_default(30))
    return page


def _noise(size: tuple[int, int], colour: str) -> Image.Image:
    """Return a noisy page with a bar in *colour* at its top."""
    page = Image.effect_noise(size, 80).convert("RGB")
    ImageDraw.Draw(page).rectangle([0, 0, size[0], size[1] // 4], fill=colour)
    return page


def _preview_picture(preview: bytes) -> Image.Image:
    """Return the picture on the first page of a preview."""
    return PdfReader(io.BytesIO(preview)).pages[0].images[0].image.convert("RGB")


def _top_colour(preview: bytes) -> str:
    """Return the colour that dominates the top of the first preview page."""
    picture = _preview_picture(preview)
    top = picture.crop((0, 0, picture.width, picture.height // 8)).resize((1, 1))
    red, green, blue = top.getpixel((0, 0))
    return {red: "red", green: "green", blue: "blue"}[max(red, green, blue)]


@pytest.mark.parametrize(
    ("rotation", "drawn"),
    [(90, 0), (180, 0), (270, 0), (-90, 0), (0, 90), (90, 270), (180, 180)],
)
def test_downscaled_preview_is_turned_like_the_page(
    tmp_path: Path, rotation: int, drawn: int
):
    upright = Image.effect_noise((900, 1200), 80).convert("RGB")
    ImageDraw.Draw(upright).rectangle([0, 0, 900, 300], fill="black")
    # Viewers turn the page clockwise by /Rotate, and the page can draw its picture
    # turned as well, so store it turned the other way.
    stored = upright.rotate(rotation + drawn, expand=True)
    path = _single_image_pdf(tmp_path / "turned.pdf", _jpeg(stored, 95), stored.size)
    content = {
        0: b"595 0 0 842 0 0 cm /Im0 Do",
        90: b"0 -842 595 0 0 842 cm /Im0 Do",
        180: b"-595 0 0 -842 595 842 cm /Im0 Do",
        270: b"0 842 -595 0 595 0 cm /Im0 Do",
    }[drawn]
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].obj.Contents = pdf.make_stream(content)
        pdf.pages[0].obj.Rotate = rotation
        pdf.save(path)

    preview = prepare_pdf_for_classification(path, max_bytes=60 * 1024)

    gray = _preview_picture(preview).convert("L")
    assert gray.height > gray.width
    bar = gray.crop((0, 0, gray.width, gray.height // 5))
    rest = gray.crop((0, gray.height // 3, gray.width, gray.height))
    assert ImageStat.Stat(bar).mean[0] < 20 < 90 < ImageStat.Stat(rest).mean[0]


@pytest.mark.parametrize("rotation", [45, pikepdf.Name.Bad], ids=["45", "name"])
def test_downscaled_preview_ignores_an_invalid_rotation(
    tmp_path: Path, rotation: object
):
    size = (900, 1200)
    path = _single_image_pdf(tmp_path / "odd.pdf", _jpeg(_noise(size, "red"), 95), size)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].obj.Rotate = rotation
        pdf.save(path)

    preview = prepare_pdf_for_classification(path, max_bytes=60 * 1024)

    assert _top_colour(preview) == "red"
    assert _preview_picture(preview).width < _preview_picture(preview).height


def test_colour_pages_above_the_default_decoding_limit_are_read(tmp_path: Path):
    # pypdf refuses pictures above 18.75 megapixels unless the limit is raised.
    photo = Image.new("RGB", (5712, 4284), "white")
    ImageDraw.Draw(photo).rectangle([500, 500, 4000, 2000], fill="black")
    photo_pdf = _single_image_pdf(tmp_path / "photo.pdf", _jpeg(photo, 95), photo.size)
    max_bytes = 100 * 1024
    assert photo_pdf.stat().st_size > max_bytes
    preview = prepare_pdf_for_classification(photo_pdf, max_bytes=max_bytes)
    assert len(preview) <= max_bytes
    assert len(PdfReader(io.BytesIO(preview)).pages) == 1
    assert _preview_picture(preview).convert("L").getextrema() == (0, 255)

    white = Image.new("RGB", (4961, 7016), "white")  # A4 at 600 dpi
    blank_pdf = _single_image_pdf(tmp_path / "blank.pdf", _jpeg(white), white.size)
    assert is_pdf_blank(blank_pdf) is True


def test_pages_above_the_default_stream_limits_are_read(tmp_path: Path):
    # A lossless noisy page at 600 dpi has more than the 75 MB that pypdf reads, and at
    # A3 more than the 300 MB of stored and decoded data together. Scaled down here:
    size = (900, 1200)
    noisy = _single_image_pdf(tmp_path / "noisy.pdf", _jpeg(_noise(size, "red")), size)
    white = _single_image_pdf(
        tmp_path / "white.pdf", b"\xff" * (size[0] * size[1] * 3), size, Filter=None
    )
    with apply_configuration(
        maximum_declared_stream_length=10_000,
        stream_decoding_work_maximum_length=20_000,
    ):
        assert is_pdf_blank(white) is True
        preview = prepare_pdf_for_classification(noisy, max_bytes=60 * 1024)
    assert _top_colour(preview) == "red"


def _linked_pdf(path: Path, page_count: int, links: dict[int, list[int]]) -> Path:
    """Write pages with one picture each and ``/Dest`` links from page to pages."""
    pdf = pikepdf.Pdf.new()
    pages = []
    for _ in range(page_count):
        image = _image_xobject(pdf, _jpeg(_noise((90, 120), "red"), 95), (90, 120))
        page = pdf.add_blank_page(page_size=(595, 842))
        page.obj.Resources = pikepdf.Dictionary(
            XObject=pikepdf.Dictionary({"/Im0": image})
        )
        page.obj.Contents = pdf.make_stream(_draw("Im0"))
        pages.append(page.obj)
    for source, targets in links.items():
        pages[source].Annots = pikepdf.Array(
            pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Annot,
                    Subtype=pikepdf.Name.Link,
                    Rect=[50, 50, 200, 70],
                    Dest=[pages[target], pikepdf.Name.Fit],
                )
            )
            for target in targets
        )
    pdf.save(path)
    return path


def test_preview_leaves_linked_pages_behind(tmp_path: Path):
    contents = _linked_pdf(tmp_path / "contents.pdf", 24, {0: list(range(1, 24))})
    preview = prepare_pdf_for_classification(contents)
    assert len(PdfReader(io.BytesIO(preview)).pages) == 4
    assert len(preview) < contents.stat().st_size / 4

    chain = _linked_pdf(tmp_path / "chain.pdf", 150, {i: [i + 1] for i in range(149)})
    preview = prepare_pdf_for_classification(chain)
    assert len(PdfReader(io.BytesIO(preview)).pages) == 4


@pytest.mark.parametrize(
    ("drawn", "blank"),
    [
        (b"", True),
        (b"1 0 0 1 0 0 cm 0 0 50 50 re W n", True),
        (b"100 700 200 20 re f", False),
        (b"100 700 m 300 720 l S", False),
        (b"BT /F1 12 Tf 100 700 Td (Paid) Tj ET", False),
        (b"/Fm0 Do", False),
    ],
    ids=["scan", "clip-path", "filled-shape", "stroke", "short-text", "form"],
)
def test_is_pdf_blank_sees_content_drawn_over_a_white_picture(
    tmp_path: Path, drawn: bytes, blank: bool
):
    size = (1240, 1754)
    pdf = pikepdf.Pdf.new()
    form = pdf.make_stream(b"0 0 50 50 re f")
    form.Subtype = pikepdf.Name.Form
    form.BBox = [0, 0, 50, 50]
    white = _image_xobject(pdf, _jpeg(Image.new("RGB", size, "white")), size)
    path = _save_pages(
        pdf,
        tmp_path / "scan.pdf",
        {"/Im0": white, "/Fm0": form},
        _draw("Im0") + b"\n" + drawn,
    )

    assert is_pdf_blank(path) is blank


@pytest.mark.parametrize("img_format", ["JPEG", "TIFF"])
def test_is_pdf_blank_tells_a_short_line_of_print_from_dust(
    tmp_path: Path, img_format: str
):
    def scan(name: str, page: Image.Image) -> Path:
        source = tmp_path / f"{name}.{'jpg' if img_format == 'JPEG' else 'tif'}"
        if img_format == "TIFF":  # black and white, as fax and office scanners store it
            page = page.convert("1", dither=Image.Dither.NONE)
        page.save(source, format=img_format, dpi=(300, 300))
        return convert_to_pdf(source)

    a4 = (2480, 3508)
    letter = Image.new("L", a4, 251)
    font = ImageFont.load_default(50)  # 12 pt at 300 dpi
    ImageDraw.Draw(letter).text((300, 300), "Your PIN is 4711", 20, font)
    assert is_pdf_blank(scan("letter", letter)) is False

    dusty = Image.new("L", a4, 251)
    rng = random.Random(1)
    for _ in range(60):
        x, y = rng.randrange(100, 2380), rng.randrange(100, 3408)
        ImageDraw.Draw(dusty).rectangle([x, y, x + 2, y + 2], fill=60)
    assert is_pdf_blank(scan("dusty", dusty)) is True


@pytest.mark.parametrize(
    ("ink_pixels", "level", "blank"),
    [(0, 251, True), (200, 230, False), (50, 0, False)],
    ids=["paper", "much-pale-ink", "little-dark-ink"],
)
def test_image_is_blank_applies_both_limits(ink_pixels: int, level: int, blank: bool):
    from scansort.document.preview import _image_is_blank

    page = Image.new("L", (500, 500), 251)
    page.paste(level, (100, 100, 150, 100 + ink_pixels // 50))
    assert _image_is_blank(page) is blank


@pytest.mark.parametrize(
    ("subtype", "blank"),
    [("FreeText", False), ("Ink", False), ("Widget", False), ("Link", True)],
)
@pytest.mark.parametrize("scanned", [False, True], ids=["empty-page", "white-scan"])
def test_is_pdf_blank_sees_annotations(
    tmp_path: Path, subtype: str, blank: bool, scanned: bool
):
    path = tmp_path / "note.pdf"
    if scanned:
        _make_multipage_pdf(path, 1, with_text=False)
    else:
        _save_pages(pikepdf.Pdf.new(), path, {}, b"")
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        note = pikepdf.Dictionary(
            Type=pikepdf.Name.Annot,
            Subtype=pikepdf.Name("/" + subtype),
            Rect=[50, 50, 200, 100],
            Contents="Lent to Sam: 2,500 dollars",
        )
        pdf.pages[0].obj.Annots = pikepdf.Array([pdf.make_indirect(note)])
        if subtype == "Widget":
            pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pdf.pages[0].obj.Annots)
        pdf.save(path)

    assert is_pdf_blank(path) is blank


def test_is_pdf_blank_false_for_a_damaged_annotation(tmp_path: Path):
    path = _make_multipage_pdf(tmp_path / "damaged.pdf", 1, with_text=False)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].obj.Annots = pikepdf.Array([42])
        pdf.save(path)

    assert is_pdf_blank(path) is False


def test_undecodable_jbig2_page_is_no_blank_scan(tmp_path: Path, caplog):
    path = _single_image_pdf(
        tmp_path / "jbig2.pdf",
        bytes(range(256)) * 8,
        (1654, 2339),
        Filter=pikepdf.Name.JBIG2Decode,
        BitsPerComponent=1,
        ColorSpace=pikepdf.Name.DeviceGray,
    )
    assert is_pdf_blank(path) is False

    # A preview that would need the picture fails as an ordinary error, with a reason.
    with pytest.raises(ValueError, match="classification preview limit"):
        prepare_pdf_for_classification(path, max_bytes=100)
    assert "Could not decode the page image" in caplog.text


def test_is_pdf_blank_false_when_pillow_refuses_a_page_image(
    tmp_path: Path, monkeypatch
):
    pdf_path = _make_multipage_pdf(tmp_path / "blank.pdf", 1, with_text=False)
    assert is_pdf_blank(pdf_path) is True

    def _refuse(*_args, **_kwargs):
        raise Image.DecompressionBombError("image size exceeds limit")

    monkeypatch.setattr("pypdf.generic._image_xobject._xobj_to_image", _refuse)
    assert is_pdf_blank(pdf_path) is False


def test_is_pdf_blank_false_when_text_extraction_fails(tmp_path: Path, monkeypatch):
    pdf_path = _make_multipage_pdf(tmp_path / "blank.pdf", 1, with_text=False)

    def _fail(*_args, **_kwargs):
        raise AttributeError("'NullObject' object has no attribute 'items'")

    monkeypatch.setattr(PageObject, "extract_text", _fail)
    assert is_pdf_blank(pdf_path) is False


@pytest.fixture
def decoded_widths(monkeypatch) -> list[int]:
    """Record the width of every picture that pypdf decodes."""
    from pypdf.generic import _image_xobject

    widths: list[int] = []
    real = _image_xobject._xobj_to_image

    def _recording(xobj, *args, **kwargs):
        widths.append(xobj["/Width"])
        return real(xobj, *args, **kwargs)

    monkeypatch.setattr(_image_xobject, "_xobj_to_image", _recording)
    return widths


def _shared_resources_pdf(path: Path) -> Path:
    """Write a red, a green and a larger blue page; each page lists all three pictures."""
    pdf = pikepdf.Pdf.new()
    images = {}
    for name, colour, size in (
        ("Im0", "red", (600, 800)),
        ("Im1", "green", (610, 810)),
        ("Im2", "blue", (900, 1200)),
    ):
        images["/" + name] = _image_xobject(pdf, _jpeg(_noise(size, colour), 95), size)
    return _save_pages(pdf, path, images, _draw("Im0"), _draw("Im1"), _draw("Im2"))


def test_shared_image_lists_are_not_decoded_as_a_whole(
    tmp_path: Path, decoded_widths: list[int]
):
    path = _shared_resources_pdf(tmp_path / "shared.pdf")

    assert is_pdf_blank(path) is False
    assert decoded_widths == [600]

    decoded_widths.clear()
    prepare_pdf_for_classification(path, max_bytes=60 * 1024)
    assert set(decoded_widths) == {600}


def test_downscaled_preview_shows_a_picture_of_the_first_page(tmp_path: Path):
    shared = _shared_resources_pdf(tmp_path / "shared.pdf")
    preview = prepare_pdf_for_classification(shared, max_bytes=60 * 1024)
    assert _top_colour(preview) == "red"

    # The scan sits inside a form next to a small logo; the largest picture is unused.
    pdf = pikepdf.Pdf.new()
    pictures = {}
    for colour, size in (
        ("red", (100, 60)),
        ("green", (600, 800)),
        ("blue", (900, 1200)),
    ):
        pictures[colour] = _image_xobject(pdf, _jpeg(_noise(size, colour), 95), size)
    form = pdf.make_stream(_draw("Scan"))
    form.Subtype = pikepdf.Name.Form
    form.BBox = [0, 0, 595, 842]
    form.Resources = pikepdf.Dictionary(
        XObject=pikepdf.Dictionary({"/Scan": pictures["green"]})
    )
    path = _save_pages(
        pdf,
        tmp_path / "form.pdf",
        {"/Badge": pictures["red"], "/Fm0": form, "/Unused": pictures["blue"]},
        b"q 100 0 0 60 0 0 cm /Badge Do Q /Fm0 Do",
    )
    preview = prepare_pdf_for_classification(path, max_bytes=60 * 1024)
    assert _top_colour(preview) == "green"


def test_preview_skips_a_blank_page_that_lists_the_pictures_of_others(tmp_path: Path):
    size = (900, 1200)
    pdf = pikepdf.Pdf.new()
    white = _image_xobject(pdf, _jpeg(Image.new("RGB", size, "white")), size)
    inked = _image_xobject(pdf, _jpeg(_noise(size, "red"), 95), size)
    path = _save_pages(
        pdf,
        tmp_path / "duplex.pdf",
        {"/Im0": white, "/Im1": inked},
        _draw("Im0"),
        _draw("Im1"),
    )
    assert is_pdf_blank(path) is False

    preview = prepare_pdf_for_classification(path, max_bytes=60 * 1024)

    assert _top_colour(preview) == "red"


def test_downscaled_preview_of_a_drawing_shows_a_picture_that_it_lists(tmp_path: Path):
    """A picture of the document tells more than the error of a preview without one."""
    size = (900, 1200)
    pdf = pikepdf.Pdf.new()
    inked = _image_xobject(pdf, _jpeg(_noise(size, "red"), 95), size)
    drawing = b"50 50 200 200 re f"
    path = _save_pages(pdf, tmp_path / "drawing.pdf", {"/Im0": inked}, drawing)

    preview = prepare_pdf_for_classification(path, max_bytes=60 * 1024)

    assert _top_colour(preview) == "red"


def test_preview_skips_empty_pages_that_list_the_pictures_of_others(tmp_path: Path):
    size = (600, 800)
    pdf = pikepdf.Pdf.new()
    inked = _image_xobject(pdf, _jpeg(_noise(size, "red")), size)
    pages = [b""] * 4 + [_draw("Im0")]
    path = _save_pages(pdf, tmp_path / "shared.pdf", {"/Im0": inked}, *pages)

    preview = prepare_pdf_for_classification(path)

    assert len(PdfReader(io.BytesIO(preview)).pages) == 1
    assert _top_colour(preview) == "red"


@pytest.mark.parametrize(
    ("data", "blank"),
    [
        (b"\0" + zlib.compress(b"50 50 200 200 re f")[1:], False),
        (zlib.compress(b""), True),
    ],
    ids=["damaged", "empty"],
)
@pytest.mark.parametrize("picture", ["none", "listed", "white"])
def test_is_pdf_blank_tells_damaged_page_content_from_empty_one(
    tmp_path: Path, data: bytes, blank: bool, picture: str
):
    """pypdf returns no data for either and reports no error."""
    size = (600, 800)
    pdf = pikepdf.Pdf.new()
    scan = (
        Image.new("RGB", size, "white") if picture == "white" else _noise(size, "red")
    )
    pictures = (
        {} if picture == "none" else {"/Im0": _image_xobject(pdf, _jpeg(scan), size)}
    )
    path = _save_pages(pdf, tmp_path / "page.pdf", pictures, b"")
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        content = pdf.make_indirect(
            pikepdf.Stream(pdf, data, Filter=pikepdf.Name.FlateDecode)
        )
        if picture == "white":
            content = pikepdf.Array([pdf.make_stream(_draw("Im0")), content])
        pdf.pages[0].obj.Contents = content
        pdf.save(path)

    assert is_pdf_blank(path) is blank


def test_white_page_with_content_in_two_encodings_is_blank(tmp_path: Path):
    """Only the first filter gets the stored data; ReportLab writes such pages."""
    path = _save_pages(pikepdf.Pdf.new(), tmp_path / "page.pdf", {}, b"")
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].obj.Contents = pikepdf.Stream(
            pdf,
            base64.a85encode(zlib.compress(b" ")) + b"~>",
            Filter=[pikepdf.Name.ASCII85Decode, pikepdf.Name.FlateDecode],
        )
        pdf.save(path, compress_streams=False)
    assert b"/ASCII85Decode" in path.read_bytes()

    assert is_pdf_blank(path) is True


@pytest.mark.parametrize(
    "broken",
    [b"/Contents 99 0 R", b"/Contentz 5 0 R"],
    ids=["object missing", "entry missing"],
)
def test_scan_whose_page_content_is_lost_is_not_blank(tmp_path: Path, broken: bytes):
    size = (600, 800)
    pdf = pikepdf.Pdf.new()
    inked = _image_xobject(pdf, _jpeg(_noise(size, "red")), size)
    path = _save_pages(pdf, tmp_path / "scan.pdf", {"/Im0": inked}, _draw("Im0"))
    data = path.read_bytes()
    assert b"/Contents " in data
    path.write_bytes(re.sub(rb"/Contents \d+ 0 R", broken, data, count=1))

    assert is_pdf_blank(path) is False


def test_page_without_a_content_entry_is_blank(tmp_path: Path):
    path = _save_pages(pikepdf.Pdf.new(), tmp_path / "page.pdf", {}, b"")
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        del pdf.pages[0].obj["/Contents"]
        pdf.save(path)

    assert is_pdf_blank(path) is True


def _fax_pdf(path: Path, page: Image.Image, compression: str, **parms: object) -> Path:
    """Wrap *page* as one strip of fax data that libtiff encodes."""
    buf = io.BytesIO()
    inverted = ImageOps.invert(page.convert("L")).convert("1")
    inverted.save(buf, "TIFF", compression=compression, tiffinfo={278: page.height})
    with Image.open(io.BytesIO(buf.getvalue())) as tiff:
        (offset,), (length,) = tiff.tag_v2[273], tiff.tag_v2[279]
    data = bytearray(buf.getvalue()[offset : offset + length])
    if parms.pop("damaged", False):
        data[10] ^= 0xFF  # in the white rows above the print
    return _single_image_pdf(
        path,
        bytes(data),
        page.size,
        ColorSpace=pikepdf.Name.DeviceGray,
        BitsPerComponent=1,
        Filter=pikepdf.Name.CCITTFaxDecode,
        DecodeParms=pikepdf.Dictionary(Columns=page.width, Rows=page.height, **parms),
    )


def test_is_pdf_blank_distrusts_fax_data_that_decodes_to_white(tmp_path: Path):
    text = _text_page((1728, 2200), top=200)
    aligned = _fax_pdf(
        tmp_path / "aligned.pdf", text, "tiff_ccitt", K=0, EncodedByteAlign=True
    )
    assert is_pdf_blank(aligned) is False

    # A black box as Group 4 data in which each of the 1,000 rows starts on a byte.
    rows = (
        ["1"] * 200
        + ["001" + "11011" + "00010101" + "0000001111" + "0000011000" + "1"]
        + ["111"] * 20
        + ["00011"]
        + ["1"] * 778
    )
    size = (1728, len(rows))
    aligned_group4 = _single_image_pdf(
        tmp_path / "aligned_group4.pdf",
        b"".join(
            int(row.ljust(40, "0"), 2).to_bytes(5)[: -(-len(row) // 8)] for row in rows
        ),
        size,
        ColorSpace=pikepdf.Name.DeviceGray,
        BitsPerComponent=1,
        Filter=pikepdf.Name.CCITTFaxDecode,
        DecodeParms=pikepdf.Dictionary(
            K=-1, Columns=size[0], Rows=size[1], EncodedByteAlign=True
        ),
    )
    assert is_pdf_blank(aligned_group4) is False

    damaged = _fax_pdf(tmp_path / "damaged.pdf", text, "group4", K=-1, damaged=True)
    assert is_pdf_blank(damaged) is False

    empty = Image.new("L", (1728, 2200), 255)
    clean = _fax_pdf(
        tmp_path / "clean.pdf", empty, "group4", K=-1, EncodedByteAlign=False
    )
    assert is_pdf_blank(clean) is True


def test_is_pdf_blank_distrusts_inline_pictures(tmp_path: Path):
    """Fax data can turn white in them too, and their encoding is not checked."""
    text = _text_page((1728, 2200), top=200)
    source = _fax_pdf(tmp_path / "source.pdf", text, "tiff_ccitt", K=0)
    with pikepdf.open(source) as pdf:
        data = pdf.pages[0].Resources.XObject["/Im0"].read_raw_bytes()
    content = (
        b"q 595 0 0 842 0 0 cm BI /W 1728 /H 2200 /CS /G /BPC 1 /F /CCF "
        b"/DP <</K 0 /Columns 1728 /Rows 2200 /EncodedByteAlign true>> ID "
        + data
        + b"\nEI Q"
    )
    path = _save_pages(pikepdf.Pdf.new(), tmp_path / "inline.pdf", {}, content)

    assert is_pdf_blank(path) is False


def test_is_pdf_blank_distrusts_pictures_with_16_bits_per_sample(tmp_path: Path):
    page = _text_page((1240, 1754), top=1000)
    samples = array("H", (v * 257 for v in page.tobytes())).tobytes()
    deep = Image.frombytes("I;16", page.size, samples)

    png = io.BytesIO()
    deep.save(png, format="PNG")
    png_pdf = tmp_path / "png.pdf"
    png_pdf.write_bytes(img2pdf.convert(png.getvalue()))
    assert is_pdf_blank(png_pdf) is False

    # For JPEG 2000 the entry is optional, and only the data tells the true depth.
    white = Image.new("L", page.size, 255)
    for picture, bits, blank in (
        (deep, 16, False),
        (deep, 8, False),
        (deep, None, False),
        (white, None, True),
    ):
        jp2 = io.BytesIO()
        picture.save(jp2, format="JPEG2000")
        jp2_pdf = _single_image_pdf(
            tmp_path / "jp2.pdf",
            jp2.getvalue(),
            page.size,
            ColorSpace=pikepdf.Name.DeviceGray,
            BitsPerComponent=bits,
            Filter=pikepdf.Name.JPXDecode,
        )
        assert is_pdf_blank(jp2_pdf) is blank


def test_preview_starts_at_the_first_page_with_content(tmp_path: Path):
    white = _jpeg(Image.new("RGB", (600, 800), "white"))
    text = _jpeg(_text_page((600, 800)).convert("RGB"))
    late_text = tmp_path / "late_text.pdf"
    late_text.write_bytes(img2pdf.convert([white] * 4 + [text] * 2))
    preview = prepare_pdf_for_classification(late_text)
    assert len(PdfReader(io.BytesIO(preview)).pages) == 2
    assert _preview_picture(preview).convert("L").getextrema()[0] < 60

    # Blank side of a duplex scan first: only one of the two pages fits.
    heavy = _jpeg(_noise((900, 1200), "red"), 95)
    duplex = tmp_path / "duplex.pdf"
    duplex.write_bytes(img2pdf.convert([white, heavy]))
    for max_bytes in (duplex.stat().st_size - 1000, 60 * 1024):
        preview = prepare_pdf_for_classification(duplex, max_bytes=max_bytes)
        assert len(preview) <= max_bytes
        assert len(PdfReader(io.BytesIO(preview)).pages) == 1
        assert _top_colour(preview) == "red"


def test_preview_can_show_an_inline_picture(tmp_path: Path):
    size = (450, 600)
    samples = _noise(size, "red").tobytes()
    inline = (
        b"q 595 0 0 842 0 0 cm BI /W %d /H %d /CS /RGB /BPC 8 /F /AHx ID " % size
        + samples.hex().encode()
        + b"> EI Q"
    )
    pdf = pikepdf.Pdf.new()
    white = _jpeg(Image.new("RGB", (420, 420), "white"))
    path = _save_pages(
        pdf,
        tmp_path / "inline.pdf",
        {"/White": _image_xobject(pdf, white, (420, 420))},
        _draw("White"),
        _draw("White") + b" " + inline,
        _draw("White"),
    )

    preview = prepare_pdf_for_classification(path, max_bytes=60 * 1024)

    assert _top_colour(preview) == "red"


def test_downscaled_preview_smooths_black_and_white_pages(tmp_path: Path):
    source = tmp_path / "halftone.tif"
    Image.effect_noise((1200, 1600), 80).convert("1", dither=Image.Dither.NONE).save(
        source, compression="group4"
    )

    preview = prepare_pdf_for_classification(
        convert_to_pdf(source), max_bytes=60 * 1024
    )

    # Dropped pixels instead of averaged ones would leave black and white noise.
    assert ImageStat.Stat(_preview_picture(preview).convert("L")).stddev[0] < 60


def test_downscaled_preview_puts_transparent_pictures_on_white(tmp_path: Path):
    # A page exported from a web page: noise that hardly shows, the text in the mask.
    size = (900, 1200)
    pdf = pikepdf.Pdf.new()
    mask = _image_xobject(
        pdf,
        ImageOps.invert(_text_page(size)).tobytes(),
        size,
        ColorSpace=pikepdf.Name.DeviceGray,
        Filter=None,
    )
    dark = Image.effect_noise(size, 80).point(lambda v: v // 32).convert("RGB")
    image = _image_xobject(pdf, dark.tobytes(), size, Filter=None, SMask=mask)
    path = _save_pages(pdf, tmp_path / "web.pdf", {"/Im0": image}, _draw("Im0"))

    preview = prepare_pdf_for_classification(path, max_bytes=100 * 1024)

    assert len(preview) <= 100 * 1024
    darkest, brightest = _preview_picture(preview).convert("L").getextrema()
    assert darkest < 50
    assert brightest > 200


@pytest.mark.parametrize(
    "prefix",
    [b"\xef\xbb\xbf", b"\0" * 16, b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\n"],
    ids=["byte-order-mark", "nul-bytes", "http-header"],
)
def test_prepare_pdf_drops_bytes_in_front_of_the_header(
    tmp_path: Path, minimal_pdf_bytes: bytes, prefix: bytes
):
    path = tmp_path / "prefixed.pdf"
    path.write_bytes(prefix + minimal_pdf_bytes)

    assert prepare_pdf_for_classification(path) == minimal_pdf_bytes
