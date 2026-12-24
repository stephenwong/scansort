"""Unit tests for scansort.document.ocr text-layer engine."""

import io
import logging
import os
import shutil
import subprocess
import sys
import types
import zlib
from collections.abc import Callable, Mapping
from pathlib import Path
from unittest.mock import MagicMock, patch

import img2pdf
import pytest
from PIL import Image, ImageChops, ImageDraw
from pypdf import PageObject, PdfReader, PdfWriter, apply_configuration
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    DecodedStreamObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    PdfObject,
    TextStringObject,
)
from pytesseract.pytesseract import save as save_for_tesseract

from scansort.document.converter import convert_to_pdf
from scansort.document.ocr import (
    OcrError,
    OcrPasswordError,
    OcrUnavailableError,
    _escape_pdf_text,
    _extract_page_image,
    _parse_ocr_data,
    has_ocr_support,
    installed_ocr_languages,
    needs_ocr,
    ocr_pdf_inplace,
    resolve_tesseract_cmd,
)


def _make_image_only_pdf(tmp_path: Path, name: str = "scan.pdf") -> Path:
    """Create a PDF whose page content is a single raster image (no text)."""
    img_path = tmp_path / "source.png"
    Image.new("RGB", (200, 100), "white").save(img_path, format="PNG")
    return convert_to_pdf(img_path, output_path=tmp_path / name)


def _make_text_pdf(tmp_path: Path, name: str = "digital.pdf") -> Path:
    """Create a PDF with a real extractable text layer."""
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    font = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    resources = DictionaryObject()
    resources[NameObject("/Font")] = DictionaryObject({NameObject("/F1"): font})
    page[NameObject("/Resources")] = resources
    stream = DecodedStreamObject()
    stream.set_data(
        b"BT /F1 12 Tf 20 100 Td "
        b"(Hello searchable digital world - this is a longer native text layer) Tj ET"
    )
    page[NameObject("/Contents")] = writer._add_object(stream)
    out = tmp_path / name
    with open(out, "wb") as f:
        writer.write(f)
    return out


def _make_mixed_pdf(tmp_path: Path, name: str = "mixed.pdf") -> Path:
    """Create a PDF whose first page has text and second page is an image."""
    text_pdf = _make_text_pdf(tmp_path, "text_page.pdf")
    image_pdf = _make_image_only_pdf(tmp_path, "image_page.pdf")
    writer = PdfWriter()
    writer.append(PdfReader(str(text_pdf)))
    writer.append(PdfReader(str(image_pdf)))
    out = tmp_path / name
    with open(out, "wb") as f:
        writer.write(f)
    return out


def _word_table(*words: tuple[str, int, int]) -> dict:
    """Return Tesseract's table for ``(text, left, top)`` words, 20 pixels high."""
    count = len(words)
    return {
        "text": [text for text, _, _ in words],
        "conf": ["90"] * count,
        "left": [left for _, left, _ in words],
        "top": [top for _, _, top in words],
        "width": [80] * count,
        "height": [20] * count,
    }


def _fake_engine(read: Callable[[Image.Image], dict]) -> MagicMock:
    """Return a stand-in for pytesseract that answers with ``read(picture)``."""
    engine = MagicMock()
    engine.Output.DICT = "dict"
    engine.image_to_data.side_effect = lambda picture, **_options: read(picture)
    return engine


def _run_ocr(pdf: Path, engine: MagicMock, **kwargs) -> float | None:
    """Run the OCR step on *pdf* with a fake engine and return its confidence."""
    with (
        patch(
            "scansort.document.ocr.resolve_tesseract_cmd",
            return_value=Path("/usr/bin/tesseract"),
        ),
        patch("scansort.document.ocr.pytesseract", engine),
    ):
        return ocr_pdf_inplace(pdf, **kwargs)[1]


def _by_brightness(words: Mapping[int, str]) -> Callable[[Image.Image], dict]:
    """Read the word that *words* names for the grey level of the picture."""
    return lambda picture: _word_table((words[picture.getpixel((0, 0))], 10, 10))


def _add_picture(
    writer: PdfWriter, picture: Image.Image, **entries: object
) -> IndirectObject:
    """Store *picture* in the PDF; *entries* are added to its dictionary."""
    stream = DecodedStreamObject()
    stream.set_data(picture.tobytes())
    stream.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(picture.width),
            NameObject("/Height"): NumberObject(picture.height),
            NameObject("/ColorSpace"): NameObject(
                {"L": "/DeviceGray", "RGB": "/DeviceRGB"}[picture.mode]
            ),
            NameObject("/BitsPerComponent"): NumberObject(8),
        }
    )
    stream = stream.flate_encode()
    stream.update({NameObject(f"/{name}"): value for name, value in entries.items()})
    return writer._add_object(stream)


def _palette(base: str, first_colour: bytes) -> ArrayObject:
    """Return the colour space of a picture that only uses the first of its colours."""
    return ArrayObject(
        [
            NameObject("/Indexed"),
            NameObject(base),
            NumberObject(0),
            ByteStringObject(first_colour),
        ]
    )


def _add_page(
    writer: PdfWriter,
    resources: Mapping[str, IndirectObject] | IndirectObject,
    content: bytes,
) -> PageObject:
    """Add a 600 x 800 pt page that can draw the named pictures."""
    page = writer.add_blank_page(width=600, height=800)
    if not isinstance(resources, IndirectObject):
        pictures = DictionaryObject(
            {NameObject(f"/{name}"): ref for name, ref in resources.items()}
        )
        resources = DictionaryObject({NameObject("/XObject"): pictures})
    page[NameObject("/Resources")] = resources
    stream = DecodedStreamObject()
    stream.set_data(content)
    page[NameObject("/Contents")] = writer._add_object(stream)
    return page


def _save(writer: PdfWriter, path: Path) -> Path:
    with open(path, "wb") as f:
        writer.write(f)
    return path


def _full_page_scan(path: Path, content: bytes = b"q 600 0 0 800 0 0 cm /Im0 Do Q"):
    """Create a one-page PDF whose content draws a white 600 x 800 pixel scan."""
    writer = PdfWriter()
    scan = _add_picture(writer, Image.new("L", (600, 800), 255))
    _add_page(writer, {"Im0": scan}, content)
    return _save(writer, path)


def _word_positions(page: PageObject) -> dict[str, tuple[float, float]]:
    """Return where each piece of text starts, by its first word, in PDF coordinates."""
    positions: dict[str, tuple[float, float]] = {}

    def visit(text: str, cm: list, tm: list, _font: object, _size: float) -> None:
        if text.strip():
            x, y = tm[4], tm[5]
            positions[text.split()[0]] = (
                cm[0] * x + cm[2] * y + cm[4],
                cm[1] * x + cm[3] * y + cm[5],
            )

    page.extract_text(visitor_text=visit)
    return positions


def test_escape_pdf_text():
    assert _escape_pdf_text("a(b)c\\d") == "a\\(b\\)c\\\\d"
    # Characters outside cp1252 degrade to '?' rather than corrupting the stream.
    assert _escape_pdf_text("naïve €5☃") == "naïve €5?"


def test_parse_ocr_data_filters_blank_and_negative_confidence():
    data = {
        "text": ["", "Invoice", "42"],
        "conf": ["-1", "90", "80"],
        "left": [0, 10, 20],
        "top": [0, 5, 6],
        "width": [0, 30, 10],
        "height": [0, 12, 10],
    }
    words, confidence = _parse_ocr_data(data)
    assert words == [(10, 5, 30, 12, "Invoice"), (20, 6, 10, 10, "42")]
    assert confidence == pytest.approx(85.0)


def test_parse_ocr_data_all_blank_returns_none_confidence():
    data = {
        "text": [""],
        "conf": ["-1"],
        "left": [0],
        "top": [0],
        "width": [0],
        "height": [0],
    }
    words, confidence = _parse_ocr_data(data)
    assert words == []
    assert confidence is None


def test_needs_ocr_true_for_image_only_pdf(tmp_path: Path):
    assert needs_ocr(_make_image_only_pdf(tmp_path)) is True


def test_needs_ocr_false_for_digital_text_pdf(tmp_path: Path):
    assert needs_ocr(_make_text_pdf(tmp_path)) is False


def test_needs_ocr_true_for_mixed_text_and_image_pdf(tmp_path: Path):
    """A per-page predicate must not average an image page away against text."""
    assert needs_ocr(_make_mixed_pdf(tmp_path)) is True


def test_needs_ocr_raises_on_corrupt_pdf(tmp_path: Path):
    corrupt = tmp_path / "corrupt.pdf"
    corrupt.write_bytes(b"NOT A PDF AT ALL")
    with pytest.raises(OcrError, match="unreadable"):
        needs_ocr(corrupt)


def test_needs_ocr_raises_on_encrypted_pdf(tmp_path: Path):
    enc = tmp_path / "encrypted.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.encrypt("secret")
    with open(enc, "wb") as f:
        writer.write(f)
    with pytest.raises(OcrError, match="password"):
        needs_ocr(enc)


@pytest.mark.parametrize(
    "handler_error",
    [NotImplementedError("unsupported filter"), KeyError("/Encrypt")],
)
def test_needs_ocr_wraps_unsupported_encryption_handler(
    tmp_path: Path, handler_error: Exception
):
    """pypdf's encryption handler raises outside PyPdfError/OSError/ValueError."""
    pdf = tmp_path / "unsupported.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    with (
        patch("scansort.document.ocr.PdfReader", side_effect=handler_error),
        pytest.raises(OcrError, match="unreadable"),
    ):
        needs_ocr(pdf)


def test_resolve_tesseract_cmd_prefers_bundled(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "ScanSort.exe"))
    bundled = tmp_path / "tesseract" / "tesseract.exe"
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"exe")

    assert resolve_tesseract_cmd() == bundled


def test_resolve_tesseract_cmd_falls_back_to_path(monkeypatch):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    with patch("scansort.document.ocr.shutil.which", return_value="/usr/bin/tesseract"):
        assert resolve_tesseract_cmd() == Path("/usr/bin/tesseract")
    with patch("scansort.document.ocr.shutil.which", return_value=None):
        assert resolve_tesseract_cmd() is None


def test_resolve_tesseract_cmd_ignores_the_current_folder(tmp_path: Path, monkeypatch):
    """Windows looks for a bare program name in the current folder first."""
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    windows_sys = types.SimpleNamespace(**{**vars(sys), "platform": "win32"})
    monkeypatch.setattr(shutil, "sys", windows_sys)
    monkeypatch.setattr(
        shutil,
        "_winapi",
        types.SimpleNamespace(NeedCurrentDirectoryForExePath=lambda _name: True),
        raising=False,
    )
    monkeypatch.setenv("PATHEXT", ".EXE")
    for folder in ("Downloads", "Tesseract-OCR"):
        program = tmp_path / folder / "tesseract.EXE"
        program.parent.mkdir()
        program.write_bytes(b"exe")
        program.chmod(0o755)
    monkeypatch.chdir(tmp_path / "Downloads")
    monkeypatch.setenv("PATH", os.pathsep.join([".", str(tmp_path / "Tesseract-OCR")]))

    assert resolve_tesseract_cmd() == tmp_path / "Tesseract-OCR" / "tesseract.EXE"


def test_has_ocr_support_reflects_resolver(monkeypatch):
    with patch("scansort.document.ocr.resolve_tesseract_cmd", return_value=None):
        assert has_ocr_support() is False
    with patch(
        "scansort.document.ocr.resolve_tesseract_cmd",
        return_value=Path("/usr/bin/tesseract"),
    ):
        assert has_ocr_support() is True


def test_ocr_pdf_inplace_raises_when_unavailable(tmp_path: Path, monkeypatch):
    pdf = _make_image_only_pdf(tmp_path)
    with (
        patch("scansort.document.ocr.resolve_tesseract_cmd", return_value=None),
        pytest.raises(OcrUnavailableError, match="tesseract"),
    ):
        ocr_pdf_inplace(pdf)


def test_ocr_pdf_inplace_skips_digital_pdf_byte_stable(tmp_path: Path):
    pdf = _make_text_pdf(tmp_path)
    original = pdf.read_bytes()
    with patch(
        "scansort.document.ocr.resolve_tesseract_cmd",
        return_value=Path("/usr/bin/tesseract"),
    ):
        target, confidence = ocr_pdf_inplace(pdf)
    assert target == pdf
    assert confidence is None
    assert pdf.read_bytes() == original, "searchable PDF must not be rewritten"


def test_ocr_pdf_inplace_materializes_output_path_for_searchable_pdf(tmp_path: Path):
    """A no-write early return must still honour an explicit output_path."""
    pdf = _make_text_pdf(tmp_path)
    out = tmp_path / "copy.pdf"
    with patch(
        "scansort.document.ocr.resolve_tesseract_cmd",
        return_value=Path("/usr/bin/tesseract"),
    ):
        target, confidence = ocr_pdf_inplace(pdf, output_path=out)

    assert target == out
    assert confidence is None
    assert out.exists()
    assert out.read_bytes() == pdf.read_bytes()


def test_ocr_pdf_inplace_materializes_output_path_when_no_text_found(tmp_path: Path):
    pdf = _make_image_only_pdf(tmp_path)
    out = tmp_path / "copy.pdf"
    fake_tesseract = MagicMock()
    fake_tesseract.Output.DICT = "dict"
    fake_tesseract.image_to_data.return_value = {
        "text": [""],
        "conf": ["-1"],
        "left": [0],
        "top": [0],
        "width": [0],
        "height": [0],
    }
    with (
        patch(
            "scansort.document.ocr.resolve_tesseract_cmd",
            return_value=Path("/usr/bin/tesseract"),
        ),
        patch("scansort.document.ocr.pytesseract", fake_tesseract),
    ):
        target, confidence = ocr_pdf_inplace(pdf, output_path=out)

    assert target == out
    assert confidence is None
    assert out.exists()
    assert out.read_bytes() == pdf.read_bytes()


def test_ocr_pdf_inplace_adds_searchable_text(tmp_path: Path):
    pdf = _make_image_only_pdf(tmp_path)
    fake_tesseract = MagicMock()
    fake_tesseract.Output.DICT = "dict"
    fake_tesseract.image_to_data.return_value = {
        "text": ["Invoice", "Total"],
        "conf": ["92", "88"],
        "left": [20, 60],
        "top": [10, 40],
        "width": [50, 40],
        "height": [12, 12],
    }

    with (
        patch(
            "scansort.document.ocr.resolve_tesseract_cmd",
            return_value=Path("/usr/bin/tesseract"),
        ),
        patch("scansort.document.ocr.pytesseract", fake_tesseract),
    ):
        target, confidence = ocr_pdf_inplace(pdf)

    assert target == pdf
    assert confidence == pytest.approx(90.0)
    text = PdfReader(io.BytesIO(pdf.read_bytes())).pages[0].extract_text()
    assert "Invoice" in text
    assert "Total" in text


def test_ocr_pdf_inplace_preserves_docinfo_and_xmp(tmp_path: Path):
    from pypdf.xmp import XmpInformation

    img_path = tmp_path / "source.png"
    Image.new("RGB", (200, 100), "white").save(img_path, format="PNG")
    pdf = convert_to_pdf(img_path, output_path=tmp_path / "scan.pdf")

    writer = PdfWriter()
    writer.append(PdfReader(str(pdf)))
    writer.add_metadata({"/Title": "Original Title", "/CustomKey": "KeepMe"})
    writer.xmp_metadata = XmpInformation.create()
    with open(pdf, "wb") as f:
        writer.write(f)

    fake_tesseract = MagicMock()
    fake_tesseract.Output.DICT = "dict"
    fake_tesseract.image_to_data.return_value = {
        "text": ["Invoice"],
        "conf": ["90"],
        "left": [20],
        "top": [10],
        "width": [50],
        "height": [12],
    }
    with (
        patch(
            "scansort.document.ocr.resolve_tesseract_cmd",
            return_value=Path("/usr/bin/tesseract"),
        ),
        patch("scansort.document.ocr.pytesseract", fake_tesseract),
    ):
        ocr_pdf_inplace(pdf)

    reader = PdfReader(io.BytesIO(pdf.read_bytes()))
    assert reader.metadata.get("/Title") == "Original Title"
    assert reader.metadata.get("/CustomKey") == "KeepMe"
    assert reader.xmp_metadata is not None


def test_ocr_pdf_inplace_no_words_leaves_file_unchanged(tmp_path: Path):
    pdf = _make_image_only_pdf(tmp_path)
    original = pdf.read_bytes()
    fake_tesseract = MagicMock()
    fake_tesseract.Output.DICT = "dict"
    fake_tesseract.image_to_data.return_value = {
        "text": [""],
        "conf": ["-1"],
        "left": [0],
        "top": [0],
        "width": [0],
        "height": [0],
    }
    with (
        patch(
            "scansort.document.ocr.resolve_tesseract_cmd",
            return_value=Path("/usr/bin/tesseract"),
        ),
        patch("scansort.document.ocr.pytesseract", fake_tesseract),
    ):
        _, confidence = ocr_pdf_inplace(pdf)

    assert confidence is None
    assert pdf.read_bytes() == original


def test_ocr_pdf_inplace_wraps_tesseract_errors(tmp_path: Path):
    pdf = _make_image_only_pdf(tmp_path)
    fake_tesseract = MagicMock()
    fake_tesseract.Output.DICT = "dict"
    fake_tesseract.image_to_data.side_effect = RuntimeError("engine blew up")

    with (
        patch(
            "scansort.document.ocr.resolve_tesseract_cmd",
            return_value=Path("/usr/bin/tesseract"),
        ),
        patch("scansort.document.ocr.pytesseract", fake_tesseract),
        pytest.raises(OcrError, match="engine blew up"),
    ):
        ocr_pdf_inplace(pdf)


def test_ocr_pdf_inplace_wraps_writer_append_errors(tmp_path: Path):
    """A PdfWriter cloning failure must surface as OcrError, not escape."""
    from pypdf.errors import PyPdfError

    pdf = _make_image_only_pdf(tmp_path)
    fake_writer = MagicMock()
    fake_writer.return_value.append.side_effect = PyPdfError("clone failed")
    fake_tesseract = MagicMock()
    fake_tesseract.Output.DICT = "dict"
    fake_tesseract.image_to_data.return_value = {
        "text": ["Invoice"],
        "conf": ["90"],
        "left": [10],
        "top": [10],
        "width": [20],
        "height": [12],
    }

    with (
        patch(
            "scansort.document.ocr.resolve_tesseract_cmd",
            return_value=Path("/usr/bin/tesseract"),
        ),
        patch("scansort.document.ocr.pytesseract", fake_tesseract),
        patch("scansort.document.ocr.PdfWriter", fake_writer),
        pytest.raises(OcrError, match="Could not reparse"),
    ):
        ocr_pdf_inplace(pdf)


def test_ocr_pdf_inplace_wraps_writer_serialization_errors(tmp_path: Path):
    """A PdfWriter serialization failure must surface as OcrError, not escape."""
    from pypdf.errors import PyPdfError

    pdf = _make_image_only_pdf(tmp_path)
    fake_tesseract = MagicMock()
    fake_tesseract.Output.DICT = "dict"
    fake_tesseract.image_to_data.return_value = {
        "text": ["Invoice"],
        "conf": ["90"],
        "left": [20],
        "top": [10],
        "width": [50],
        "height": [12],
    }

    with (
        patch(
            "scansort.document.ocr.resolve_tesseract_cmd",
            return_value=Path("/usr/bin/tesseract"),
        ),
        patch("scansort.document.ocr.pytesseract", fake_tesseract),
        patch(
            "scansort.document.ocr.atomic_write",
            side_effect=PyPdfError("serialize failed"),
        ),
        pytest.raises(OcrError, match="Could not write OCR output"),
    ):
        ocr_pdf_inplace(pdf)


def test_bundled_tesseract_path_returns_none_when_absent(tmp_path: Path, monkeypatch):
    import sys

    from scansort.document.ocr import _bundled_tesseract_path

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "ScanSort.exe"))
    assert _bundled_tesseract_path() is None


def test_bundled_tesseract_path_uses_pyinstaller_internal_dir(
    tmp_path: Path, monkeypatch
):
    """PyInstaller 6 bundles files under _internal (sys._MEIPASS)."""
    import sys

    from scansort.document.ocr import _bundled_tesseract_path

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "ScanSort.exe"))
    meipass = tmp_path / "_internal"
    bundled = meipass / "tesseract" / "tesseract.exe"
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"exe")
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)

    assert _bundled_tesseract_path() == bundled


def test_needs_ocr_missing_file_raises(tmp_path: Path):
    with pytest.raises(OcrError, match="not found"):
        needs_ocr(tmp_path / "ghost.pdf")


def test_page_text_length_swallows_extraction_errors():
    from pypdf.errors import PyPdfError

    from scansort.document.ocr import _page_text_length

    class _ExplodingPage:
        def extract_text(self):
            raise PyPdfError("boom")

    assert _page_text_length(_ExplodingPage()) == 0


def test_reader_needs_ocr_empty_document_is_false():
    from scansort.document.ocr import _reader_needs_ocr

    class _EmptyReader:
        pages: list = []

    assert _reader_needs_ocr(_EmptyReader(), 25) is False


def test_parse_ocr_data_skips_invalid_confidence_rows():
    data = {
        "text": ["Bad", "Negative", "Good"],
        "conf": ["not-a-number", "-1", "70"],
        "left": [0, 0, 0],
        "top": [0, 0, 0],
        "width": [1, 1, 1],
        "height": [1, 1, 1],
    }
    words, confidence = _parse_ocr_data(data)
    assert [word[4] for word in words] == ["Good"]
    assert confidence == pytest.approx(70.0)


def test_extract_page_image_handles_broken_images(caplog):
    class _BrokenPage:
        def get_contents(self):
            raise RuntimeError("cannot parse")

    class _UndecodablePictures(dict):
        def __getitem__(self, key):
            raise OSError("cannot decode")

    writer = PdfWriter()
    scan = _add_picture(writer, Image.new("L", (60, 80), 255))
    page = _add_page(writer, {"Im0": scan}, b"/Im0 Do")

    assert _extract_page_image(_BrokenPage()) is None
    assert _extract_page_image(page) is not None
    for pictures in (
        _UndecodablePictures({"/Im0": None}),
        {"/Im0": types.SimpleNamespace(image=None)},
    ):
        caplog.clear()
        with patch.object(PageObject, "images", pictures):
            assert _extract_page_image(page) is None
        assert "/Im0 cannot be read for OCR" in caplog.text


def test_append_text_layer_covers_content_shapes():
    from pypdf.generic import ArrayObject, DecodedStreamObject, NameObject

    from scansort.document.ocr import _append_text_layer

    writer = PdfWriter()
    page = writer.add_blank_page(width=100, height=100)
    stream = writer._add_object(DecodedStreamObject())
    page[NameObject("/Contents")] = ArrayObject([stream, stream])

    words = [(1, 1, 5, 5, "Hello")]
    # ArrayObject contents append branch.
    _append_text_layer(writer, page, words, (100, 100))
    assert isinstance(page[NameObject("/Contents")], ArrayObject)
    assert len(page[NameObject("/Contents")]) == 3

    # Missing /Resources and then existing-font branches.
    bare = writer.add_blank_page(width=100, height=100)
    del bare[NameObject("/Resources")]
    _append_text_layer(writer, bare, words, (100, 100))
    _append_text_layer(writer, bare, words, (100, 100))
    assert bare[NameObject("/Resources")].get(NameObject("/Font")) is not None


def test_append_text_layer_dereferences_indirect_contents_array():
    """An indirect /Contents array must be dereferenced before appending."""
    from pypdf.generic import ArrayObject, DecodedStreamObject, NameObject, StreamObject

    from scansort.document.ocr import _append_text_layer

    writer = PdfWriter()
    page = writer.add_blank_page(width=100, height=100)
    first = writer._add_object(DecodedStreamObject())
    second = writer._add_object(DecodedStreamObject())
    page[NameObject("/Contents")] = writer._add_object(ArrayObject([first, second]))

    _append_text_layer(writer, page, [(1, 1, 5, 5, "Hello")], (100, 100))

    contents = page[NameObject("/Contents")].get_object()
    assert isinstance(contents, ArrayObject)
    assert len(contents) == 3
    # Every element is a stream — never a nested array (ISO 32000-1 §7.7.3.3).
    for element in contents:
        assert isinstance(element.get_object(), StreamObject)


def test_append_text_layer_preserves_single_indirect_stream_reference(tmp_path):
    """A lone indirect /Contents stream must remain indirect through a re-parse.

    Regression: dereferencing the existing stream dropped its indirect
    reference, so pypdf serialized it inline inside the /Contents array.
    Re-reading then yielded a bare DecodedStreamObject lacking
    ``indirect_reference``, crashing ``PdfWriter.append`` with AttributeError
    during the metadata phase (process_pdf_metadata_and_rotation).
    """
    from pypdf.generic import (
        ArrayObject,
        DecodedStreamObject,
        IndirectObject,
        NameObject,
        StreamObject,
    )

    from scansort.document.metadata import process_pdf_metadata_and_rotation
    from scansort.document.ocr import _append_text_layer

    writer = PdfWriter()
    page = writer.add_blank_page(width=100, height=100)
    original = DecodedStreamObject()
    original.set_data(b"q Q")
    page[NameObject("/Contents")] = writer._add_object(original)

    _append_text_layer(writer, page, [(1, 1, 5, 5, "Hello")], (100, 100))

    contents = page[NameObject("/Contents")].get_object()
    assert isinstance(contents, ArrayObject)
    assert len(contents) == 2
    for element in contents:
        assert isinstance(element, IndirectObject)
        assert isinstance(element.get_object(), StreamObject)

    out = tmp_path / "annotated.pdf"
    with open(out, "wb") as handle:
        writer.write(handle)

    reparsed = PdfReader(str(out)).pages[0][NameObject("/Contents")].get_object()
    for element in reparsed:
        assert isinstance(element, IndirectObject)

    # The metadata phase re-parses and appends; previously raised AttributeError.
    process_pdf_metadata_and_rotation(out, title="Regression")


def test_copy_document_metadata_error_paths_are_non_fatal():
    from scansort.document.ocr import _copy_document_metadata

    class _XmpRaises:
        metadata = None

        @property
        def xmp_metadata(self):
            raise OSError("xmp unreadable")

    writer = PdfWriter()
    _copy_document_metadata(_XmpRaises(), writer)  # must not raise

    class _XmpWriterRaises:
        def add_metadata(self, metadata):
            raise TypeError("bad docinfo")

        @property
        def xmp_metadata(self):
            return None

        @xmp_metadata.setter
        def xmp_metadata(self, value):
            raise TypeError("bad xmp")

    class _ReaderWithMetadata:
        metadata = {"/Title": "T"}
        xmp_metadata = object()

    _copy_document_metadata(_ReaderWithMetadata(), _XmpWriterRaises())


def test_ocr_pdf_inplace_empty_document_returns_unchanged(tmp_path: Path, monkeypatch):
    pdf = tmp_path / "empty.pdf"
    pdf.write_bytes(b"%PDF-1.4 empty")

    class _NoPagesReader:
        pages: list = []

    with (
        patch(
            "scansort.document.ocr.resolve_tesseract_cmd",
            return_value=Path("/usr/bin/tesseract"),
        ),
        patch("scansort.document.ocr._open_reader", return_value=_NoPagesReader()),
    ):
        target, confidence = ocr_pdf_inplace(pdf)

    assert target == pdf
    assert confidence is None


def test_ocr_pdf_inplace_blank_page_left_byte_stable(tmp_path: Path):
    """A text-less page with no image is skipped, not routed to review."""
    blank = tmp_path / "blank.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    with open(blank, "wb") as f:
        writer.write(f)
    original = blank.read_bytes()

    with patch(
        "scansort.document.ocr.resolve_tesseract_cmd",
        return_value=Path("/usr/bin/tesseract"),
    ):
        target, confidence = ocr_pdf_inplace(blank)

    assert target == blank
    assert confidence is None
    assert blank.read_bytes() == original


def test_ocr_pdf_inplace_processes_image_page_in_mixed_pdf(tmp_path: Path):
    """The image page of a mixed native+scanned PDF still gets a text layer."""
    pdf = _make_mixed_pdf(tmp_path)
    fake_tesseract = MagicMock()
    fake_tesseract.Output.DICT = "dict"
    fake_tesseract.image_to_data.return_value = {
        "text": ["Invoice"],
        "conf": ["90"],
        "left": [20],
        "top": [10],
        "width": [50],
        "height": [12],
    }

    with (
        patch(
            "scansort.document.ocr.resolve_tesseract_cmd",
            return_value=Path("/usr/bin/tesseract"),
        ),
        patch("scansort.document.ocr.pytesseract", fake_tesseract),
    ):
        target, confidence = ocr_pdf_inplace(pdf)

    assert target == pdf
    assert confidence == pytest.approx(90.0)
    reader = PdfReader(io.BytesIO(pdf.read_bytes()))
    assert "Hello searchable digital world" in reader.pages[0].extract_text()
    assert "Invoice" in reader.pages[1].extract_text()


def test_ocr_pdf_inplace_skips_writer_clone_when_no_words_found(tmp_path: Path):
    """When Tesseract finds no words on an image page, PdfWriter must not clone pages."""
    pdf = _make_image_only_pdf(tmp_path, "empty_ocr.pdf")
    fake_tesseract = MagicMock()
    fake_tesseract.Output.DICT = "dict"
    fake_tesseract.image_to_data.return_value = {
        "text": ["", "   "],
        "conf": ["-1", "-1"],
        "left": [0, 0],
        "top": [0, 0],
        "width": [0, 0],
        "height": [0, 0],
    }

    with (
        patch(
            "scansort.document.ocr.resolve_tesseract_cmd",
            return_value=Path("/usr/bin/tesseract"),
        ),
        patch("scansort.document.ocr.pytesseract", fake_tesseract),
        patch(
            "scansort.document.ocr.PdfWriter",
            side_effect=AssertionError(
                "PdfWriter should not clone when no words found"
            ),
        ),
    ):
        target, confidence = ocr_pdf_inplace(pdf)

    assert target == pdf
    assert confidence is None


def test_ocr_overlay_deduplicates_tf_and_compresses_stream():
    """Same-size OCR words emit a single Tf operator and compress the overlay stream."""
    from scansort.document.ocr import _append_text_layer, _build_overlay_stream

    writer = PdfWriter()
    page = writer.add_blank_page(width=612.0, height=792.0)
    words = [
        (10, 10, 50, 20, "Hello"),
        (70, 10, 50, 20, "World"),
        (130, 10, 50, 20, "Scan"),
    ]
    raw = _build_overlay_stream(words, (612, 792), page)
    assert raw.count(b" Tf") == 1

    _append_text_layer(writer, page, words, (612, 792))
    buf = io.BytesIO()
    writer.write(buf)
    reader = PdfReader(io.BytesIO(buf.getvalue()))
    raw_contents = reader.pages[0]["/Contents"].get_object()
    assert raw_contents.get("/Filter") == "/FlateDecode"


def test_ocr_keeps_attachments_and_other_catalog_entries(tmp_path: Path):
    writer = PdfWriter(clone_from=_full_page_scan(tmp_path / "plain.pdf"))
    writer.add_attachment("invoice.xml", b"<invoice/>")
    writer.root_object[NameObject("/Lang")] = TextStringObject("en-AU")
    writer.root_object[NameObject("/OCProperties")] = DictionaryObject(
        {NameObject("/OCGs"): ArrayObject()}
    )
    pdf = _save(writer, tmp_path / "invoice.pdf")

    assert _run_ocr(pdf, _fake_engine(lambda _: _word_table(("Invoice", 10, 10))))

    reader = PdfReader(pdf)
    assert "Invoice" in reader.pages[0].extract_text()
    assert reader.attachments == {"invoice.xml": [b"<invoice/>"]}
    assert reader.root_object["/Lang"] == "en-AU"
    assert "/OCGs" in reader.root_object["/OCProperties"]


def test_ocr_of_page_with_broken_annotation_keeps_the_document(tmp_path: Path):
    """pypdf cannot append a page whose annotation list holds a null."""
    writer = PdfWriter(clone_from=_full_page_scan(tmp_path / "plain.pdf"))
    writer.pages[0][NameObject("/Annots")] = ArrayObject([NullObject()])
    writer.add_attachment("invoice.xml", b"<invoice/>")
    writer.add_metadata({"/Title": "Annotated"})
    writer.xmp_metadata = _XMP_PACKET.encode()
    pdf = _save(writer, tmp_path / "annotated.pdf")

    assert _run_ocr(pdf, _fake_engine(lambda _: _word_table(("Invoice", 10, 10))))

    reader = PdfReader(pdf)
    assert "Invoice" in reader.pages[0].extract_text()
    assert reader.attachments == {"invoice.xml": [b"<invoice/>"]}
    assert reader.metadata.title == "Annotated"
    assert reader.xmp_metadata.dc_title == {"x-default": "Scanner title"}


_XMP_PACKET = """<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF
 xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description rdf:about=""
 xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title><rdf:Alt>
<rdf:li xml:lang="x-default">Scanner title</rdf:li></rdf:Alt></dc:title>
</rdf:Description></rdf:RDF></x:xmpmeta><?xpacket end="w"?>"""


def _scan_with_xmp(path: Path, packet: bytes) -> Path:
    writer = PdfWriter(clone_from=_full_page_scan(path))
    writer.xmp_metadata = packet
    return _save(writer, path)


def test_ocr_keeps_xmp_with_the_keys_that_mark_it_as_metadata(tmp_path: Path):
    pdf = _scan_with_xmp(tmp_path / "scan.pdf", _XMP_PACKET.encode())

    assert _run_ocr(pdf, _fake_engine(lambda _: _word_table(("Invoice", 10, 10))))

    reader = PdfReader(pdf)
    assert reader.xmp_metadata.dc_title == {"x-default": "Scanner title"}
    stream = reader.root_object["/Metadata"]
    assert (stream["/Type"], stream["/Subtype"]) == ("/Metadata", "/XML")


def test_ocr_survives_xmp_in_an_encoding_that_cannot_be_parsed(tmp_path: Path):
    packet = '<?xml version="1.0" encoding="Shift_JIS"?>' + _XMP_PACKET
    pdf = _scan_with_xmp(tmp_path / "scan.pdf", packet.encode())

    assert _run_ocr(pdf, _fake_engine(lambda _: _word_table(("Invoice", 10, 10))))

    assert "Invoice" in PdfReader(pdf).pages[0].extract_text()


def test_needs_ocr_reports_an_interrupted_download_as_unreadable(tmp_path: Path):
    """The page tree of this file is missing, which pypdf notices only later."""
    jpeg = io.BytesIO()
    Image.effect_noise((600, 800), 50).convert("RGB").save(jpeg, "JPEG")
    complete = img2pdf.convert(jpeg.getvalue())
    pdf = tmp_path / "download.pdf"
    pdf.write_bytes(complete[: len(complete) * 6 // 10])

    with pytest.raises(OcrError, match=r"download\.pdf is unreadable"):
        needs_ocr(pdf)


def test_ocr_rejects_pdf_with_a_damaged_page_entry(tmp_path: Path):
    """pypdf would leave the damaged page out without an error."""
    writer = PdfWriter()
    for level in (50, 100, 150):
        scan = _add_picture(writer, Image.new("L", (60, 80), level))
        _add_page(writer, {"Im0": scan}, b"600 0 0 800 0 0 cm /Im0 Do")
    writer.pages[1][NameObject("/Type")] = NameObject("/Qage")
    pdf = _save(writer, tmp_path / "damaged.pdf")
    original = pdf.read_bytes()
    engine = _fake_engine(lambda _: _word_table(("Invoice", 10, 10)))

    with pytest.raises(OcrError, match="2 of 3 pages"):
        _run_ocr(pdf, engine)

    assert pdf.read_bytes() == original


def test_password_protected_pdf_has_its_own_error(tmp_path: Path):
    writer = PdfWriter(clone_from=_make_image_only_pdf(tmp_path))
    writer.encrypt("secret")
    pdf = _save(writer, tmp_path / "locked.pdf")

    with pytest.raises(OcrPasswordError, match="password protected"):
        needs_ocr(pdf)


@pytest.mark.parametrize(
    "error", [SystemExit(1), subprocess.CalledProcessError(127, "tesseract")]
)
def test_unusable_engine_is_not_blamed_on_the_document(
    tmp_path: Path, error: BaseException
):
    """pytesseract raises these when it cannot read the version of the engine."""

    def fail(_picture: Image.Image) -> dict:
        raise error

    with pytest.raises(OcrUnavailableError, match="tesseract cannot be used"):
        _run_ocr(_make_image_only_pdf(tmp_path), _fake_engine(fail))


def test_page_that_tesseract_never_finishes_is_given_up(tmp_path: Path):
    def fail(_picture: Image.Image) -> dict:
        raise RuntimeError("Tesseract process timeout")

    engine = _fake_engine(fail)
    with pytest.raises(OcrError, match="process timeout"):
        _run_ocr(_make_image_only_pdf(tmp_path), engine)

    assert engine.image_to_data.call_args.kwargs["timeout"] > 0


def _simulate_windows(monkeypatch, output: bytes, returncode: int = 0) -> MagicMock:
    """Let every engine query answer *output*, with a fresh pytesseract version cache."""
    import pytesseract

    check = pytesseract.pytesseract.get_tesseract_version
    monkeypatch.setattr(check, "_result", check)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(
        "scansort.document.ocr.resolve_tesseract_cmd", lambda: Path("C:/tesseract.exe")
    )
    run = MagicMock(
        return_value=subprocess.CompletedProcess([], returncode, stdout=output)
    )
    monkeypatch.setattr(subprocess, "run", run)
    return run


def test_version_check_on_windows_opens_no_console_window(tmp_path: Path, monkeypatch):
    """pytesseract's own check starts the engine without hiding its window."""
    import pytesseract

    pdf = _full_page_scan(tmp_path / "scan.pdf")
    run = _simulate_windows(monkeypatch, b"tesseract v5.4.0.20240606\n leptonica-1.84")
    versions = []

    def fake_image_to_data(*_args: object, **_options: object) -> dict:
        # What the real function does first.
        versions.append(str(pytesseract.get_tesseract_version(cached=True)))
        return _word_table(("Invoice", 10, 10))

    monkeypatch.setattr(pytesseract, "image_to_data", fake_image_to_data)
    with patch("subprocess.check_output") as own_check:
        for _ in range(2):
            ocr_pdf_inplace(pdf, output_path=tmp_path / "out.pdf")

    assert versions == ["5.4.0.20240606"] * 2
    own_check.assert_not_called()
    run.assert_called_once()
    assert run.call_args.args[0][1] == "--version"
    assert run.call_args.kwargs["creationflags"] == 0x08000000


@pytest.mark.parametrize(
    ("output", "returncode"),
    [(b"", 3221225781), (b"cannot start", 0), (b"tesseract 3.04.01", 0)],
)
def test_version_check_on_windows_rejects_unusable_engine(
    tmp_path: Path, monkeypatch, output: bytes, returncode: int
):
    pdf = _full_page_scan(tmp_path / "scan.pdf")
    _simulate_windows(monkeypatch, output, returncode)

    with pytest.raises(OcrUnavailableError, match="tesseract cannot be used"):
        ocr_pdf_inplace(pdf)


def test_version_check_on_windows_waits_until_a_page_needs_ocr(
    tmp_path: Path, monkeypatch
):
    """Without a page to read, an unusable engine is no reason to fail."""
    writer = PdfWriter()
    writer.add_blank_page(width=600, height=800)
    pdf = _save(writer, tmp_path / "blank.pdf")
    run = _simulate_windows(monkeypatch, b"cannot start")

    assert ocr_pdf_inplace(pdf) == (pdf, None)

    run.assert_not_called()


@pytest.mark.parametrize(
    ("language", "expected"),
    [("eng", ["eng"]), ("eng+deu", ["eng"]), ("deu", []), ("lat_2", ["lat_2"])],
)
def test_installed_ocr_languages_returns_the_listed_codes(
    monkeypatch, language: str, expected: list[str]
):
    listing = b"List of available languages in C:/tessdata/ (3):\r\neng\r\nosd\r\nlat_2"
    with (
        patch(
            "scansort.document.ocr.resolve_tesseract_cmd",
            return_value=Path("/usr/bin/tesseract"),
        ),
        patch("scansort.document.ocr.pytesseract"),
        patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout=listing),
        ),
    ):
        assert installed_ocr_languages(language) == expected


def test_installed_ocr_languages_reports_engine_that_cannot_start():
    with (
        patch(
            "scansort.document.ocr.resolve_tesseract_cmd",
            return_value=Path("/usr/bin/tesseract"),
        ),
        patch("scansort.document.ocr.pytesseract"),
        patch("subprocess.run", side_effect=PermissionError("blocked")),
        pytest.raises(OcrUnavailableError, match="blocked"),
    ):
        installed_ocr_languages("eng")


@pytest.mark.parametrize("has_language", [False, True])
def test_bundled_engine_ignores_language_folder_that_lacks_the_language(
    tmp_path: Path, monkeypatch, has_language: bool
):
    bundled = tmp_path / "app" / "tesseract" / "tesseract.exe"
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"exe")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "app" / "ScanSort.exe"))
    other_folder = tmp_path / "old_tessdata"
    other_folder.mkdir()
    if has_language:
        (other_folder / "eng.traineddata").write_bytes(b"model")
    monkeypatch.setenv("TESSDATA_PREFIX", str(other_folder))
    seen = []

    def read(_picture: Image.Image) -> dict:
        seen.append(os.environ.get("TESSDATA_PREFIX"))
        return _word_table(("Invoice", 10, 10))

    with patch("scansort.document.ocr.pytesseract", _fake_engine(read)):
        ocr_pdf_inplace(_full_page_scan(tmp_path / "scan.pdf"))

    assert seen == [str(other_folder) if has_language else None]


def test_ocr_stores_accents_and_typographic_signs_as_printed(tmp_path: Path):
    printed = ["café", "customer’s", "€5", "©ACME", "don't", "“Total”", "2019—2020"]
    table = _word_table(*((word, 10, 40 * i) for i, word in enumerate(printed)))
    pdf = _full_page_scan(tmp_path / "scan.pdf")

    _run_ocr(pdf, _fake_engine(lambda _: table))

    assert PdfReader(pdf).pages[0].extract_text().split() == printed


@pytest.mark.parametrize(
    ("content", "scale", "origin"),
    [
        (b"q 600 0 0 800 0 0 cm /Im0 Do Q", 1, (0, 0)),
        (b"1 0 0 -1 0 800 cm q 600 0 0 -800 0 800 cm /Im0 Do Q", 1, (0, 0)),
        (b".5 0 0 .5 0 0 cm 1200 0 0 1600 0 0 cm /Im0 Do", 1, (0, 0)),
        (b"q 300 0 0 400 150 200 cm /Im0 Do Q", 0.5, (150, 200)),
    ],
    ids=["full_page", "flipped", "scaled_without_q", "half_size"],
)
def test_ocr_places_words_on_the_printed_ones(
    tmp_path: Path, content: bytes, scale: float, origin: tuple[int, int]
):
    pdf = _full_page_scan(tmp_path / "scan.pdf", content)
    table = _word_table(("Pharmacy", 60, 100), ("TOTAL", 430, 740))

    _run_ocr(pdf, _fake_engine(lambda _: table))

    positions = _word_positions(PdfReader(pdf).pages[0])
    for word, left, bottom in (("Pharmacy", 60, 680), ("TOTAL", 430, 40)):
        expected = (origin[0] + scale * left, origin[1] + scale * bottom)
        assert positions[word] == pytest.approx(expected, abs=0.1)


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_ocr_reads_turned_pages_the_way_viewers_show_them(
    tmp_path: Path, rotation: int
):
    shown = Image.new("RGB", (400, 300), "white")
    ImageDraw.Draw(shown).rectangle((0, 0, 399, 9), fill="black")  # top edge
    stored = shown.rotate(rotation, expand=True)  # /Rotate turns it back
    jpeg = io.BytesIO()
    stored.save(jpeg, "JPEG")
    writer = PdfWriter()
    writer.append(io.BytesIO(img2pdf.convert(jpeg.getvalue())))
    writer.pages[0].rotate(rotation)
    pdf = _save(writer, tmp_path / "turned.pdf")
    seen = []

    def read(picture: Image.Image) -> dict:
        seen.append((picture.size, picture.format, picture.getpixel((200, 3))[0] < 99))
        return _word_table(("Head", 100, 30), ("line", 200, 30))

    _run_ocr(pdf, _fake_engine(read))

    assert seen == [((400, 300), "JPEG", True)]
    page = PdfReader(pdf).pages[0]
    assert page.extract_text().split() == ["Head", "line"]
    width, height = float(page.mediabox.width), float(page.mediabox.height)
    point = width / stored.width
    x, y = 100 * point, 50 * point  # start of the first word, from the top left
    assert _word_positions(page)["Head"] == pytest.approx(
        {
            0: (x, height - y),
            90: (y, x),
            180: (width - x, y),
            270: (width - y, height - x),
        }[rotation],
        abs=0.1,
    )


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize(
    ("content", "drawn"),
    [
        (b"0 -800 600 0 0 800 cm /Im0 Do", 90),
        (b"-600 0 0 -800 600 800 cm /Im0 Do", 180),
        (b"0 800 -600 0 600 0 cm /Im0 Do", 270),
    ],
)
def test_ocr_reads_pictures_that_the_page_draws_turned(
    tmp_path: Path, rotation: int, content: bytes, drawn: int
):
    """Print drivers draw a landscape page turned and add /Rotate to turn it back."""
    shown = Image.new("L", (400, 300), 255)
    ImageDraw.Draw(shown).rectangle((0, 0, 399, 9), fill=0)  # top edge
    writer = PdfWriter()
    scan = _add_picture(writer, shown.rotate(rotation + drawn, expand=True))
    _add_page(writer, {"Im0": scan}, content).rotate(rotation)
    pdf = _save(writer, tmp_path / "turned.pdf")
    seen = []

    def read(picture: Image.Image) -> dict:
        seen.append((picture.size, picture.getpixel((200, 3))))
        return _word_table(("Head", 100, 30), ("line", 200, 30))

    _run_ocr(pdf, _fake_engine(read))

    assert seen == [((400, 300), 0)]
    page = PdfReader(pdf).pages[0]
    assert page.extract_text().split() == ["Head", "line"]
    x, y = 100 / 400, 50 / 300  # start of the first word in the shown page
    assert _word_positions(page)["Head"] == pytest.approx(
        {
            0: (600 * x, 800 * (1 - y)),
            90: (600 * y, 800 * x),
            180: (600 * (1 - x), 800 * y),
            270: (600 * (1 - y), 800 * (1 - x)),
        }[rotation],
        abs=0.1,
    )


def _add_form(
    writer: PdfWriter, picture: IndirectObject, content: bytes, matrix: list[int] | None
) -> IndirectObject:
    """Store a form that draws *picture* as ``/Im0``."""
    form = DecodedStreamObject()
    form.set_data(content)
    names = DictionaryObject({NameObject("/Im0"): picture})
    form.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Form"),
            NameObject("/BBox"): ArrayObject(map(NumberObject, (0, 0, 800, 800))),
            NameObject("/Resources"): DictionaryObject({NameObject("/XObject"): names}),
        }
    )
    if matrix is not None:
        form[NameObject("/Matrix")] = ArrayObject(map(NumberObject, matrix))
    return writer._add_object(form)


@pytest.mark.parametrize("rotation", [0, 90])
@pytest.mark.parametrize("holder", ["form", "form matrix", "inline"])
def test_ocr_reads_turned_pictures_in_forms_and_in_the_page_content(
    tmp_path: Path, holder: str, rotation: int
):
    shown = Image.new("L", (400, 300), 255)
    ImageDraw.Draw(shown).rectangle((0, 0, 399, 9), fill=0)  # top edge
    stored = shown.rotate(rotation + 90, expand=True)
    writer = PdfWriter()
    turned = b"0 -800 600 0 0 800 cm "
    if holder == "inline":
        data = stored.tobytes().hex().encode()
        size = b"/W %d /H %d" % stored.size
        content = b"BI " + size + b" /CS /G /BPC 8 /F /AHx ID " + data + b"> EI"
        page = _add_page(writer, {}, turned + content)
    else:
        scan = _add_picture(writer, stored)
        if holder == "form":
            form = _add_form(writer, scan, b"/Im0 Do", None)
            page = _add_page(writer, {"Fm0": form}, turned + b"/Fm0 Do")
        else:  # the way a merge tool keeps the /Rotate of a page
            form = _add_form(
                writer, scan, b"800 0 0 600 0 0 cm /Im0 Do", [0, -1, 1, 0, 0, 800]
            )
            page = _add_page(writer, {"Fm0": form}, b"/Fm0 Do")
    page.rotate(rotation)
    pdf = _save(writer, tmp_path / "turned.pdf")
    seen = []

    def read(picture: Image.Image) -> dict:
        seen.append((picture.size, picture.getpixel((200, 3))))
        return _word_table(("Head", 100, 30), ("line", 200, 30))

    _run_ocr(pdf, _fake_engine(read))

    assert seen == [((400, 300), 0)]
    x, y = 100 / 400, 50 / 300  # start of the first word in the shown page
    assert _word_positions(PdfReader(pdf).pages[0])["Head"] == pytest.approx(
        {0: (600 * x, 800 * (1 - y)), 90: (600 * y, 800 * x)}[rotation], abs=0.1
    )


def test_ocr_reads_a_picture_in_a_form_with_damaged_content(tmp_path: Path):
    writer = PdfWriter()
    scan = _add_picture(writer, Image.new("L", (600, 800), 255))
    form = _add_form(writer, scan, b"600 0 0 800 0 0 cm /Im0 Do >> )", None)
    _add_page(writer, {"Fm0": form}, b"/Fm0 Do")
    pdf = _save(writer, tmp_path / "damaged.pdf")

    engine = _fake_engine(lambda _picture: _word_table(("Head", 100, 30)))
    assert _run_ocr(pdf, engine) is not None


@pytest.mark.parametrize("rotation", [0, 90])
@pytest.mark.parametrize(
    ("color_space", "bits", "colors", "white"),
    [
        (NameObject("/DeviceGray"), 1, 1, 255),
        (NameObject("/DeviceGray"), 8, 1, 255),
        (NameObject("/DeviceGray"), 16, 1, 255),
        (NameObject("/DeviceRGB"), 8, 3, 255),
        (NameObject("/DeviceCMYK"), 8, 4, 0),
        (_palette("/DeviceRGB", b"\xff" * 3), 8, 1, 0),
        (_palette("/DeviceCMYK", b"\0" * 4), 8, 1, 0),
    ],
    ids=["1", "L", "I;16", "RGB", "CMYK", "P", "P-CMYK"],
)
def test_ocr_hands_over_pictures_in_a_format_that_can_hold_them(
    tmp_path: Path,
    color_space: PdfObject,
    bits: int,
    colors: int,
    white: int,
    rotation: int,
):
    """pytesseract saves a picture without a format as PNG, which has no CMYK."""
    row_bytes = (60 * colors * bits + 7) // 8
    rows = Image.new("L", (1 + row_bytes, 80), white)
    rows.paste(0, (0, 0, 1, 80))  # each row starts with the number of its PNG filter
    parms = {"Predictor": 15, "Colors": colors, "BitsPerComponent": bits, "Columns": 60}
    writer = PdfWriter()
    scan = _add_picture(
        writer,
        rows,
        Width=NumberObject(60),
        ColorSpace=color_space,
        BitsPerComponent=NumberObject(bits),
        DecodeParms=DictionaryObject(
            {NameObject(f"/{key}"): NumberObject(value) for key, value in parms.items()}
        ),
    )
    _add_page(writer, {"Im0": scan}, b"600 0 0 800 0 0 cm /Im0 Do").rotate(rotation)
    pdf = _save(writer, tmp_path / "scan.pdf")
    saved = []

    def read(picture: Image.Image) -> dict:
        with save_for_tesseract(picture) as (_, file_name), Image.open(file_name) as f:
            saved.append(f.convert("RGB").getpixel((5, 5)))
        return _word_table(("Invoice", 10, 10))

    assert _run_ocr(pdf, _fake_engine(read)) == 90
    assert saved == [(255, 255, 255)]


def test_ocr_accepts_page_with_an_empty_rotation_entry(tmp_path: Path):
    writer = PdfWriter(clone_from=_full_page_scan(tmp_path / "plain.pdf"))
    writer.pages[0][NameObject("/Rotate")] = NullObject()
    pdf = _save(writer, tmp_path / "scan.pdf")

    assert _run_ocr(pdf, _fake_engine(lambda _: _word_table(("Invoice", 10, 10))))


def test_ocr_reads_phone_photo_upright(tmp_path: Path):
    """The converter turns such a photo with /Rotate instead of its pixels."""
    upright = Image.new("RGB", (300, 400), "white")
    ImageDraw.Draw(upright).rectangle((0, 0, 299, 9), fill="black")
    exif = Image.Exif()
    exif[0x0112] = 6  # to be turned clockwise by 90 degrees
    photo = tmp_path / "photo.jpg"
    upright.rotate(90, expand=True).save(photo, exif=exif.tobytes())
    pdf = convert_to_pdf(photo, output_path=tmp_path / "photo.pdf")
    tops = []

    def read(picture: Image.Image) -> dict:
        tops.append((picture.size, picture.getpixel((150, 3))[0] < 99))
        return _word_table(("Receipt", 10, 30))

    _run_ocr(pdf, _fake_engine(read))

    assert tops == [((300, 400), True)]


@pytest.mark.parametrize("inline", [False, True])
def test_ocr_reads_pages_above_the_default_picture_limit_of_pypdf(
    tmp_path: Path, inline: bool
):
    writer = PdfWriter()
    picture = Image.new("RGB", (5000, 4000), "white")
    if inline:
        data = zlib.compress(picture.tobytes())
        header = b"BI /W 5000 /H 4000 /CS /RGB /BPC 8 /F /Fl ID "
        _add_page(writer, {}, b"600 0 0 800 0 0 cm " + header + data + b"\nEI")
    else:
        scan = _add_picture(writer, picture)
        _add_page(writer, {"Im0": scan}, b"600 0 0 800 0 0 cm /Im0 Do")
    engine = _fake_engine(lambda _: _word_table(("Invoice", 10, 10)))

    assert _run_ocr(_save(writer, tmp_path / "large.pdf"), engine) is not None

    engine.image_to_data.assert_called_once()


def test_ocr_reads_scans_above_the_default_stream_limits_of_pypdf(tmp_path: Path):
    """A lossless page at 600 dpi has more than the 75 MB that pypdf reads by default."""
    writer = PdfWriter()
    scan = _add_picture(writer, Image.effect_noise((600, 800), 90).convert("RGB"))
    _add_page(writer, {"Im0": scan}, b"600 0 0 800 0 0 cm /Im0 Do")
    pdf = _save(writer, tmp_path / "large.pdf")
    engine = _fake_engine(lambda _: _word_table(("Invoice", 10, 10)))

    with apply_configuration(
        maximum_declared_stream_length=10_000,
        stream_decoding_work_maximum_length=20_000,
    ):
        assert _run_ocr(pdf, engine) is not None

    assert "Invoice" in PdfReader(pdf).pages[0].extract_text()


def test_ocr_reads_only_pictures_that_the_page_draws(tmp_path: Path):
    """Pages can share one resource dictionary that names the scans of all pages."""
    words = {50: "red", 100: "green", 150: "blue"}
    writer = PdfWriter()
    pictures = DictionaryObject(
        {
            NameObject(f"/Im{level}"): _add_picture(
                writer, Image.new("L", (60, 80 + level), level)
            )
            for level in words
        }
    )
    shared = writer._add_object(DictionaryObject({NameObject("/XObject"): pictures}))
    for level in words:
        _add_page(writer, shared, b"600 0 0 800 0 0 cm /Im%d Do" % level)
    _add_page(writer, shared, b"0 0 600 800 re f")
    pdf = _save(writer, tmp_path / "shared.pdf")

    _run_ocr(pdf, _fake_engine(_by_brightness(words)))

    texts = [page.extract_text().strip() for page in PdfReader(pdf).pages]
    assert texts == ["red", "green", "blue", ""]


def test_ocr_skips_page_put_together_from_strips(tmp_path: Path, caplog):
    writer = PdfWriter()
    strips = {
        f"Im{i}": _add_picture(writer, Image.new("L", (600, 200), 255))
        for i in range(4)
    }
    content = b"".join(
        b"q 600 0 0 200 0 %d cm /Im%d Do Q " % (200 * i, i) for i in range(4)
    )
    _add_page(writer, strips, content)
    pdf = _save(writer, tmp_path / "strips.pdf")
    engine = _fake_engine(lambda _: _word_table(("Fragment", 10, 10)))

    assert _run_ocr(pdf, engine) is None

    assert needs_ocr(pdf)
    assert "several pictures or masks" in caplog.text


@pytest.mark.parametrize(
    ("mask_size", "is_read"), [((600, 800), False), ((60, 80), True)]
)
def test_ocr_skips_page_whose_text_lies_in_a_larger_mask(
    tmp_path: Path, mask_size: tuple[int, int], is_read: bool
):
    """A small transparent logo beside the scan must not have the same effect."""
    writer = PdfWriter()
    mask = _add_picture(writer, Image.new("L", mask_size, 255))
    layer = _add_picture(writer, Image.new("L", (30, 40), 90), SMask=mask)
    page_scan = _add_picture(writer, Image.new("L", (300, 400), 255))
    content = b"q 600 0 0 800 0 0 cm /Im0 Do Q 60 0 0 80 0 0 cm /Im1 Do"
    _add_page(writer, {"Im0": page_scan, "Im1": layer}, content)
    engine = _fake_engine(lambda _: _word_table(("Invoice", 10, 10)))

    confidence = _run_ocr(_save(writer, tmp_path / "layers.pdf"), engine)

    assert (confidence is not None) is is_read


@pytest.mark.parametrize(
    ("scan_filter", "logo_filter", "is_read"),
    [
        ("/FlateDecode", "/NoSuchFilter", True),
        ("/NoSuchFilter", "/FlateDecode", False),
    ],
    ids=["broken_logo", "broken_scan"],
)
def test_ocr_reads_the_scan_beside_a_picture_that_cannot_be_decoded(
    tmp_path: Path, caplog, scan_filter: str, logo_filter: str, is_read: bool
):
    writer = PdfWriter()
    pictures = {
        "Im0": _add_picture(
            writer, Image.new("L", (600, 800), 255), Filter=NameObject(scan_filter)
        ),
        "Im1": _add_picture(
            writer, Image.new("L", (60, 80), 255), Filter=NameObject(logo_filter)
        ),
    }
    content = b"q 600 0 0 800 0 0 cm /Im0 Do Q 60 0 0 80 0 0 cm /Im1 Do"
    _add_page(writer, pictures, content)
    pdf = _save(writer, tmp_path / "logo.pdf")
    original = pdf.read_bytes()
    engine = _fake_engine(lambda _: _word_table(("Invoice", 10, 10)))

    confidence = _run_ocr(pdf, engine)

    assert (confidence is not None) is is_read
    assert (pdf.read_bytes() != original) is is_read
    assert "cannot be read for OCR" in caplog.text


@pytest.mark.parametrize(
    ("inline_size", "is_read"), [((8, 2), True), ((600, 800), False)]
)
def test_ocr_reads_the_scan_beside_an_inline_picture_that_cannot_be_decoded(
    tmp_path: Path, caplog, inline_size: tuple[int, int], is_read: bool
):
    """pypdf cannot read masks inside the page content and lists no picture then."""
    width, height = inline_size
    writer = PdfWriter()
    scan = _add_picture(writer, Image.new("L", (60, 80), 255))
    mask = b"BI /W %d /H %d /IM true ID " % inline_size
    content = b"q 600 0 0 800 0 0 cm /Im0 Do Q " + mask + bytes(width * height // 8)
    _add_page(writer, {"Im0": scan}, content + b"\nEI")
    engine = _fake_engine(lambda _: _word_table(("Invoice", 10, 10)))

    confidence = _run_ocr(_save(writer, tmp_path / "stamp.pdf"), engine)

    assert (confidence is not None) is is_read
    assert "Inline pictures cannot be read for OCR" in caplog.text


@pytest.mark.parametrize("mode", ["1", "P"])
def test_extract_page_image_decodes_png_pictures_with_few_colours(mode: str):
    """pypdf garbles PNG rows whose pixels take less than a byte."""
    scan = Image.effect_noise((203, 97), 90).convert("1")
    if mode == "P":
        scan = scan.convert("L").quantize(16)
    png = io.BytesIO()
    scan.save(png, "PNG")
    page = PdfReader(io.BytesIO(img2pdf.convert(png.getvalue()))).pages[0]

    picture, size, _matrix = _extract_page_image(page)

    assert size == scan.size
    difference = ImageChops.difference(picture.convert("L"), scan.convert("L"))
    assert difference.getbbox() is None


def test_ocr_of_pages_that_share_one_content_array(tmp_path: Path):
    words = {50: "Alice", 100: "Robert"}
    writer = PdfWriter()
    pages = [
        _add_page(
            writer,
            {"Im0": _add_picture(writer, Image.new("L", (60, 80), level))},
            b"600 0 0 800 0 0 cm /Im0 Do",
        )
        for level in words
    ]
    shared = writer._add_object(ArrayObject([pages[0].raw_get("/Contents")]))
    for page in pages:
        page[NameObject("/Contents")] = shared
    pdf = _save(writer, tmp_path / "shared.pdf")

    _run_ocr(pdf, _fake_engine(_by_brightness(words)))

    texts = [page.extract_text().strip() for page in PdfReader(pdf).pages]
    assert texts == ["Alice", "Robert"]


def test_ocr_logs_only_pages_that_got_a_text_layer(tmp_path: Path, caplog):
    writer = PdfWriter()
    for level in (50, 255):
        scan = _add_picture(writer, Image.new("L", (60, 80), level))
        _add_page(writer, {"Im0": scan}, b"600 0 0 800 0 0 cm /Im0 Do")
    writer.add_blank_page(width=600, height=800)
    pdf = _save(writer, tmp_path / "duplex.pdf")

    with caplog.at_level(logging.INFO, logger="scansort.document.ocr"):
        _run_ocr(pdf, _fake_engine(_by_brightness({50: "Invoice", 255: ""})))

    assert "(pages OCR'd: 1)" in caplog.text


def test_ocr_reads_a_page_the_way_a_later_correction_turns_it(tmp_path: Path):
    """The classifier can find that a page without a rotation stands on its head."""
    upright = Image.new("RGB", (400, 300), "white")
    ImageDraw.Draw(upright).rectangle((0, 0, 399, 9), fill="black")  # top edge
    jpeg = io.BytesIO()
    upright.rotate(180).save(jpeg, "JPEG")
    pdf = tmp_path / "head_down.pdf"
    pdf.write_bytes(img2pdf.convert(jpeg.getvalue()))
    top_edge_is_on_top = []

    def read(picture: Image.Image) -> dict:
        top_edge_is_on_top.append(picture.getpixel((200, 3))[0] < 99)
        return _word_table(("Head", 100, 30))

    _run_ocr(pdf, _fake_engine(read), turn=180)

    assert top_edge_is_on_top == [True]
    page = PdfReader(pdf).pages[0]
    assert page.rotation == 0  # turning the page is left to the caller
    width, height = float(page.mediabox.width), float(page.mediabox.height)
    point = width / 400
    expected = (width - 100 * point, height - (height - 50 * point))
    assert _word_positions(page)["Head"] == pytest.approx(expected, abs=0.1)
