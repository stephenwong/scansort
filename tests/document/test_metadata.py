"""Unit tests for scansort.pdf_metadata module."""

import io
import re
from pathlib import Path
from unittest.mock import patch

import img2pdf
import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NullObject,
    TextStringObject,
)

from scansort.document.metadata import process_pdf_metadata_and_rotation


def _create_minimal_pdf(path: Path) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    with open(path, "wb") as f:
        writer.write(f)


def test_embed_metadata(tmp_path: Path):
    pdf_in = tmp_path / "test.pdf"
    _create_minimal_pdf(pdf_in)

    result_pdf = process_pdf_metadata_and_rotation(
        pdf_path=pdf_in,
        title="Origin Energy Bill",
        subject="Electricity invoice for 42 Wallaby Way",
        keywords=["Utilities", "Electricity", "Invoice", "Origin"],
        author="ScanSort AI",
    )

    reader = PdfReader(result_pdf)
    meta = reader.metadata
    assert meta is not None
    assert meta.get("/Title") == "Origin Energy Bill"
    assert meta.get("/Subject") == "Electricity invoice for 42 Wallaby Way"
    assert "Origin" in meta.get("/Keywords", "")
    assert meta.get("/Author") == "ScanSort AI"


def test_rotate_pages(tmp_path: Path):
    pdf_in = tmp_path / "upside_down.pdf"
    _create_minimal_pdf(pdf_in)

    reader = PdfReader(pdf_in)
    assert reader.pages[0].rotation == 0

    # Rotate by 180 degrees
    result_pdf = process_pdf_metadata_and_rotation(
        pdf_path=pdf_in,
        orientation_angle=180,
    )

    reader_after = PdfReader(result_pdf)
    assert reader_after.pages[0].rotation == 180


def test_rotate_pages_90_degrees(tmp_path: Path):
    pdf_in = tmp_path / "sideways.pdf"
    _create_minimal_pdf(pdf_in)

    result_pdf = process_pdf_metadata_and_rotation(
        pdf_path=pdf_in,
        orientation_angle=90,
    )

    reader_after = PdfReader(result_pdf)
    assert reader_after.pages[0].rotation == 90


def test_output_to_different_file(tmp_path: Path):
    pdf_in = tmp_path / "in.pdf"
    pdf_out = tmp_path / "out.pdf"
    _create_minimal_pdf(pdf_in)

    res = process_pdf_metadata_and_rotation(
        pdf_path=pdf_in,
        output_path=pdf_out,
        title="Sample Title",
    )

    assert res == pdf_out
    assert pdf_out.exists()
    reader = PdfReader(pdf_out)
    assert reader.metadata.get("/Title") == "Sample Title"


def test_rotate_non_orthogonal_angle_clamped(tmp_path: Path):
    pdf_in = tmp_path / "angle45.pdf"
    _create_minimal_pdf(pdf_in)

    res = process_pdf_metadata_and_rotation(pdf_in, orientation_angle=45)
    reader = PdfReader(res)
    assert reader.pages[0].rotation == 0


def test_missing_pdf_raises_error(tmp_path: Path):
    missing = tmp_path / "ghost.pdf"
    with pytest.raises(FileNotFoundError):
        process_pdf_metadata_and_rotation(missing)


def test_inplace_temp_file_cleanup_on_error(tmp_path: Path):
    pdf_in = tmp_path / "broken_write.pdf"
    _create_minimal_pdf(pdf_in)

    with (
        patch("pikepdf.Pdf.save", side_effect=OSError("Disk full")),
        pytest.raises(OSError),
    ):
        process_pdf_metadata_and_rotation(pdf_in)

    # Verify no .tmp files leaked in the directory
    tmp_files = list(tmp_path.glob("*.tmp"))
    assert tmp_files == []


def test_preserves_existing_docinfo_metadata(tmp_path: Path):
    pdf_in = tmp_path / "with_meta.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.add_metadata(
        {"/CreationDate": "D:20260101000000", "/CustomKey": "CustomVal"}
    )
    with open(pdf_in, "wb") as f:
        writer.write(f)

    result_pdf = process_pdf_metadata_and_rotation(
        pdf_path=pdf_in,
        title="Updated Title",
    )
    reader = PdfReader(result_pdf)
    meta = reader.metadata
    assert meta is not None
    assert meta.get("/Title") == "Updated Title"
    assert meta.get("/CustomKey") == "CustomVal"
    assert meta.get("/CreationDate") == "D:20260101000000"


def test_keywords_tuple_or_set_formatting(tmp_path: Path):
    pdf_in = tmp_path / "kw.pdf"
    _create_minimal_pdf(pdf_in)

    # Tuple of keywords
    result_pdf = process_pdf_metadata_and_rotation(
        pdf_path=pdf_in,
        keywords=("Invoice", "Tax"),
    )
    reader = PdfReader(result_pdf)
    kw_str = reader.metadata.get("/Keywords", "")
    assert kw_str == "Invoice, Tax"
    assert "(" not in kw_str

    # Set of keywords
    result_pdf2 = process_pdf_metadata_and_rotation(
        pdf_path=pdf_in,
        keywords={"Invoice", "Tax"},
    )
    reader2 = PdfReader(result_pdf2)
    kw_str2 = reader2.metadata.get("/Keywords", "")
    assert kw_str2 == "Invoice, Tax"
    assert "{" not in kw_str2


def test_password_protected_pdf_raises_value_error(tmp_path: Path):
    pdf_in = tmp_path / "encrypted.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.encrypt("supersecret")
    with open(pdf_in, "wb") as f:
        writer.write(f)

    with pytest.raises(ValueError, match="password protected"):
        process_pdf_metadata_and_rotation(pdf_in)


def test_atomic_write_to_different_file_cleans_up_on_error(tmp_path: Path):
    pdf_in = tmp_path / "source.pdf"
    _create_minimal_pdf(pdf_in)
    pdf_out = tmp_path / "dest.pdf"

    with (
        patch("pikepdf.Pdf.save", side_effect=OSError("Disk write failure")),
        pytest.raises(OSError),
    ):
        process_pdf_metadata_and_rotation(pdf_in, output_path=pdf_out)

    assert not pdf_out.exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_corrupted_pdf_raises_value_error(tmp_path: Path):
    bad_pdf = tmp_path / "corrupt.pdf"
    bad_pdf.write_bytes(b"NOT A VALID PDF HEADER AT ALL")

    with pytest.raises(ValueError, match="Corrupted or unreadable PDF"):
        process_pdf_metadata_and_rotation(bad_pdf)


def test_empty_password_encrypted_pdf_decrypted(tmp_path: Path):
    pdf_in = tmp_path / "empty_pass.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.encrypt("")  # Empty password
    with open(pdf_in, "wb") as f:
        writer.write(f)

    # Should decrypt cleanly without raising ValueError
    res = process_pdf_metadata_and_rotation(pdf_in, title="DecryptedDoc")
    reader = PdfReader(res)
    assert reader.metadata.get("/Title") == "DecryptedDoc"


def test_keywords_as_plain_string(tmp_path: Path):
    pdf_in = tmp_path / "str_kw.pdf"
    _create_minimal_pdf(pdf_in)

    res = process_pdf_metadata_and_rotation(pdf_in, keywords="Utilities, Water")
    reader = PdfReader(res)
    assert reader.metadata.get("/Keywords") == "Utilities, Water"


def test_xmp_metadata_embedded_and_preserved(tmp_path: Path):
    """Invariant E: every output PDF carries DocInfo and a parseable XMP packet."""
    from pypdf.xmp import XmpInformation

    from scansort.document.metadata import process_pdf_metadata_and_rotation

    src = tmp_path / "source.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.xmp_metadata = XmpInformation.create()
    with open(src, "wb") as f:
        writer.write(f)

    out = process_pdf_metadata_and_rotation(
        pdf_path=src, title="Annual Statement", subject="Summary line"
    )

    assert out == src
    content = src.read_bytes()
    assert b"<x:xmpmeta" in content
    reader = PdfReader(io.BytesIO(content))
    assert reader.xmp_metadata is not None
    assert reader.metadata["/Title"] == "Annual Statement"

    # A PDF without prior XMP must also gain a packet.
    plain = tmp_path / "plain.pdf"
    plain_writer = PdfWriter()
    plain_writer.add_blank_page(width=72, height=72)
    with open(plain, "wb") as f:
        plain_writer.write(f)
    process_pdf_metadata_and_rotation(pdf_path=plain, title="Plain Title")
    plain_reader = PdfReader(io.BytesIO(plain.read_bytes()))
    assert plain_reader.xmp_metadata is not None


def test_xmp_fields_updated_when_packet_pre_exists(tmp_path: Path):
    """Invariant E: new title/subject/keywords must reach XMP even with an existing packet."""
    from pypdf.xmp import XmpInformation

    from scansort.document.metadata import process_pdf_metadata_and_rotation

    src = tmp_path / "prexmp.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    old_xmp = XmpInformation.create()
    old_xmp.dc_title = {"x-default": "OLD TITLE"}
    writer.xmp_metadata = old_xmp
    with open(src, "wb") as f:
        writer.write(f)

    process_pdf_metadata_and_rotation(
        pdf_path=src,
        title="NEW TITLE",
        subject="New Subject",
        keywords="Utilities, Water",
    )

    reader = PdfReader(io.BytesIO(src.read_bytes()))
    assert reader.xmp_metadata is not None
    assert reader.xmp_metadata.dc_title == {"x-default": "NEW TITLE"}
    assert reader.xmp_metadata.dc_description == {"x-default": "New Subject"}
    assert reader.xmp_metadata.pdf_keywords is not None
    assert "Utilities" in reader.xmp_metadata.pdf_keywords


def test_malformed_pre_existing_xmp_does_not_abort_processing(tmp_path: Path):
    """A PDF with an unparseable /Metadata stream must still be processed."""
    from scansort.document.metadata import process_pdf_metadata_and_rotation

    src = tmp_path / "badxmp.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer._root_object[NameObject("/Metadata")] = writer._add_object(
        DecodedStreamObject()
    )
    writer._objects[-1].set_data(b"<not-valid-xmp><<<>")
    with open(src, "wb") as f:
        writer.write(f)

    out = process_pdf_metadata_and_rotation(pdf_path=src, title="Recovered Title")
    assert out == src
    reader = PdfReader(io.BytesIO(src.read_bytes()))
    assert reader.metadata["/Title"] == "Recovered Title"
    assert reader.xmp_metadata is not None


def test_existing_rotation_normalized_mod_360(tmp_path: Path):
    from scansort.document.metadata import process_pdf_metadata_and_rotation

    src = tmp_path / "rotated.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=72, height=72)
    page.rotate(270)
    with open(src, "wb") as f:
        writer.write(f)

    process_pdf_metadata_and_rotation(pdf_path=src, orientation_angle=90)

    reader = PdfReader(io.BytesIO(src.read_bytes()))
    assert reader.pages[0].rotation in {0, 90, 180, 270}
    assert reader.pages[0].get("/Rotate") == 0


def test_corrupt_encrypted_pdf_not_mislabeled_as_password(tmp_path: Path):
    from scansort.document.metadata import process_pdf_metadata_and_rotation

    src = tmp_path / "tricky.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.encrypt("")
    with open(src, "wb") as f:
        writer.write(f)

    # Empty-password encrypted PDFs are processable (pinned elsewhere); this
    # exercises the decrypt-result-code path without a page probe.
    out = process_pdf_metadata_and_rotation(pdf_path=src, title="T")
    assert out == src


def test_existing_outline_and_catalog_preserved(tmp_path: Path):
    """F64: reprocessing must not strip bookmarks/outlines from a PDF."""
    src = tmp_path / "bookmarked.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.add_blank_page(width=72, height=72)
    writer.add_outline_item(title="Chapter 1", page_number=0)
    writer.add_outline_item(title="Chapter 2", page_number=1)
    with open(src, "wb") as f:
        writer.write(f)

    process_pdf_metadata_and_rotation(pdf_path=src, title="Preserved")

    reader = PdfReader(io.BytesIO(src.read_bytes()))
    assert reader.outline, "outline tree was stripped during reprocessing"
    assert reader.metadata.get("/Title") == "Preserved"


def test_existing_named_destinations_preserved(tmp_path: Path):
    """F64: named destinations must survive reprocessing."""
    src = tmp_path / "named_dests.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.add_named_destination("Dest1", 0)
    with open(src, "wb") as f:
        writer.write(f)

    process_pdf_metadata_and_rotation(pdf_path=src, title="Preserved")

    reader = PdfReader(io.BytesIO(src.read_bytes()))
    root = reader.trailer["/Root"]
    assert "/Names" in root or "/Dests" in root


def test_process_pdf_metadata_uses_pikepdf_not_pypdf(tmp_path: Path):
    """Metadata & rotation runs through pikepdf without constructing pypdf.PdfWriter."""
    from scansort.document.metadata import process_pdf_metadata_and_rotation

    src = tmp_path / "doc.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=72, height=72)
    page.rotate(90)
    with open(src, "wb") as f:
        writer.write(f)

    with (
        patch(
            "pypdf.PdfWriter",
            side_effect=AssertionError("pypdf.PdfWriter should not be used"),
        ),
        patch(
            "scansort.document.metadata.PdfWriter",
            side_effect=AssertionError("PdfWriter should not be used"),
            create=True,
        ),
    ):
        out = process_pdf_metadata_and_rotation(
            pdf_path=src,
            orientation_angle=90,
            title="Utility Bill",
            subject="Electricity",
            keywords=["energy", "home"],
        )

    assert out == src
    reader = PdfReader(io.BytesIO(src.read_bytes()))
    assert reader.pages[0].rotation == 180
    assert reader.metadata.get("/Title") == "Utility Bill"


def test_attachments_and_other_catalog_entries_are_kept(tmp_path: Path):
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.add_attachment("invoice.xml", b"<invoice/>")
    writer.root_object[NameObject("/Lang")] = TextStringObject("en-AU")
    writer.root_object[NameObject("/OCProperties")] = DictionaryObject(
        {NameObject("/OCGs"): ArrayObject()}
    )
    pdf = tmp_path / "invoice.pdf"
    writer.write(pdf)

    process_pdf_metadata_and_rotation(pdf, title="Invoice", orientation_angle=90)

    reader = PdfReader(pdf)
    assert reader.metadata.title == "Invoice"
    assert reader.attachments == {"invoice.xml": [b"<invoice/>"]}
    assert reader.root_object["/Lang"] == "en-AU"
    assert "/OCGs" in reader.root_object["/OCProperties"]


@pytest.mark.parametrize("to_other_file", [False, True])
def test_signed_pdf_is_kept_byte_for_byte(tmp_path: Path, to_other_file: bool):
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Sig"),
                NameObject("/ByteRange"): ArrayObject(),
            }
        )
    )
    source = tmp_path / "contract.pdf"
    writer.write(source)
    signed = source.read_bytes()
    target = tmp_path / "filed.pdf" if to_other_file else source

    result = process_pdf_metadata_and_rotation(
        source, output_path=target, title="Contract", orientation_angle=180
    )

    assert result == target
    assert target.read_bytes() == signed


def _pdf_with_xmp(path: Path, packet: str, encoding: str = "utf-8") -> Path:
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    stream = DecodedStreamObject()
    stream.set_data(packet.encode(encoding))
    writer.root_object[NameObject("/Metadata")] = writer._add_object(stream)
    writer.write(path)
    return path


_RDF = 'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"'
_DC = 'xmlns:dc="http://purl.org/dc/elements/1.1/"'
_OLD_TITLE = (
    '<dc:title><rdf:Alt><rdf:li xml:lang="x-default">Old</rdf:li></rdf:Alt></dc:title>'
)


def test_xmp_with_one_block_per_schema_stays_well_formed(tmp_path: Path):
    """Ghostscript declares the dc prefix only on the block that uses it."""
    pdf = _pdf_with_xmp(
        tmp_path / "report.pdf",
        f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF {_RDF}>'
        '<rdf:Description rdf:about="" xmlns:pdf="http://ns.adobe.com/pdf/1.3/">'
        "<pdf:Producer>Example</pdf:Producer></rdf:Description>"
        f'<rdf:Description rdf:about="" {_DC}>{_OLD_TITLE}<dc:creator><rdf:Seq>'
        "<rdf:li>Original Author</rdf:li></rdf:Seq></dc:creator></rdf:Description>"
        "</rdf:RDF></x:xmpmeta>",
    )

    process_pdf_metadata_and_rotation(pdf, title="New\fTitle", subject="Summary")

    reader = PdfReader(pdf)
    assert list(reader.xmp_metadata.dc_title) == ["x-default"]
    assert reader.xmp_metadata.dc_title["x-default"].startswith("New")
    assert reader.xmp_metadata.dc_creator == ["Original Author"]
    assert reader.root_object["/Metadata"].get_data().count(b"<dc:title>") == 1


@pytest.mark.parametrize(
    ("declaration", "wrapper", "encoding"),
    [
        ("", "xmpMM:Pantry", "utf-8"),
        ('<?xml version="1.0" encoding="Shift_JIS"?>', "", "shift_jis"),
        ('<?xml version="1.0" encoding="x-unknown"?>', "", "utf-8"),
    ],
    ids=["nested_title", "shift_jis", "unknown_encoding"],
)
def test_unusual_xmp_is_replaced_instead_of_failing(
    tmp_path: Path, declaration: str, wrapper: str, encoding: str
):
    title = f"<{wrapper}>{_OLD_TITLE}</{wrapper}>" if wrapper else _OLD_TITLE
    pdf = _pdf_with_xmp(
        tmp_path / "unusual.pdf",
        f'{declaration}<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF {_RDF}>'
        f'<rdf:Description rdf:about="" {_DC} '
        'xmlns:xmpMM="http://ns.adobe.com/xap/1.0/mm/">'
        f"{title}</rdf:Description></rdf:RDF></x:xmpmeta>",
        encoding,
    )

    process_pdf_metadata_and_rotation(pdf, title="New Title")

    reader = PdfReader(pdf)
    assert reader.xmp_metadata.dc_title == {"x-default": "New Title"}
    stream = reader.root_object["/Metadata"]
    assert (stream["/Type"], stream["/Subtype"]) == ("/Metadata", "/XML")


@pytest.mark.parametrize("damage", ["not a stream", "cannot be unpacked"])
def test_xmp_that_cannot_be_read_is_replaced(tmp_path: Path, damage: str):
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    if damage == "not a stream":
        packet = DictionaryObject({NameObject("/Type"): NameObject("/Metadata")})
    else:
        packet = DecodedStreamObject()
        packet.set_data(b"these bytes are not compressed")
        packet[NameObject("/Filter")] = NameObject("/FlateDecode")
    writer.root_object[NameObject("/Metadata")] = writer._add_object(packet)
    pdf = tmp_path / "damaged_xmp.pdf"
    writer.write(pdf)

    process_pdf_metadata_and_rotation(
        pdf, title="New Title", subject="Summary", keywords=["Bills"]
    )

    reader = PdfReader(pdf)
    assert len(reader.pages) == 1
    assert reader.metadata.title == "New Title"
    assert reader.xmp_metadata.dc_title == {"x-default": "New Title"}
    assert reader.xmp_metadata.dc_description == {"x-default": "Summary"}
    assert reader.xmp_metadata.pdf_keywords == "Bills"


def _damaged_pdf(path: Path, damage: str) -> Path:
    """Create a 3-page PDF with a damaged page entry or page tree."""
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=72, height=72)
    if damage == "syntax error":
        writer.write(path)
        data = path.read_bytes()
        end = data.index(b">>\nendobj", data.index(b"/Type /Page\n"))
        path.write_bytes(data[:end] + b">7" + data[end + 2 :])
        assert len(PdfReader(path).pages) == 3  # only qpdf drops the page
        return path
    if damage == "wrong type":
        writer.pages[1][NameObject("/Type")] = NameObject("/Qage")
    elif damage == "page missing":
        writer._objects[writer.pages[1].indirect_reference.idnum - 1] = NullObject()
    else:
        writer.root_object["/Pages"][NameObject("/Kids")] = ArrayObject()
    writer.write(path)
    return path


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        ("syntax error", "2 of 3 pages"),
        ("wrong type", "2 of 3 pages"),
        ("page missing", "2 of 3 pages"),
        ("no pages", "0 of 3 pages"),
    ],
)
def test_pdf_that_would_lose_pages_is_rejected_unchanged(
    tmp_path: Path, damage: str, message: str
):
    pdf = _damaged_pdf(tmp_path / "damaged.pdf", damage)
    original = pdf.read_bytes()

    with pytest.raises(ValueError, match=message):
        process_pdf_metadata_and_rotation(pdf, title="Statement")

    assert pdf.read_bytes() == original


def test_pdf_with_an_unusable_page_count_is_rejected_unchanged(tmp_path: Path):
    """Without the count nobody can tell whether a page would get lost."""
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.root_object["/Pages"][NameObject("/Count")] = TextStringObject("one")
    pdf = tmp_path / "statement.pdf"
    writer.write(pdf)
    original = pdf.read_bytes()

    with pytest.raises(ValueError, match="unreadable PDF statement.pdf"):
        process_pdf_metadata_and_rotation(pdf, title="Statement")

    assert pdf.read_bytes() == original


def test_broken_annotations_do_not_stop_processing(tmp_path: Path):
    writer = PdfWriter()
    for _ in range(2):
        writer.add_blank_page(width=72, height=72)
    annotations = NameObject("/Annots")
    writer.pages[0][annotations] = ArrayObject([NullObject()])
    writer.pages[1][annotations] = ArrayObject([IndirectObject(999, 0, writer)])
    pdf = tmp_path / "annotated.pdf"
    writer.write(pdf)

    process_pdf_metadata_and_rotation(pdf, title="Contract", orientation_angle=90)

    reader = PdfReader(pdf)
    assert reader.metadata.title == "Contract"
    assert [page.rotation for page in reader.pages] == [90, 90]


@pytest.mark.parametrize(
    "target", [rb"/Im0", rb"/Contents"], ids=["picture", "content"]
)
def test_pdf_that_would_lose_page_content_is_rejected_unchanged(
    tmp_path: Path, target: bytes
):
    """qpdf keeps the page, but drops an object of it that pypdf still reads."""
    scans = []
    for colour in ("red", "green", "blue"):
        buffer = io.BytesIO()
        Image.new("RGB", (300, 400), colour).save(buffer, "JPEG")
        scans.append(buffer.getvalue())
    data = img2pdf.convert(scans)
    number = re.findall(target + rb" (\d+) 0 R", data)[1]
    header = re.search(rb"\n" + number + rb" 0 obj", data)
    original = data[: header.end() - 1] + b"k" + data[header.end() :]
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(original)
    assert [len(page.images) for page in PdfReader(pdf).pages] == [1, 1, 1]

    with pytest.raises(ValueError, match="page 2 would lose content"):
        process_pdf_metadata_and_rotation(pdf, title="Statement")

    assert pdf.read_bytes() == original
