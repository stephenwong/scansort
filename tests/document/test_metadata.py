"""Unit tests for scansort.pdf_metadata module."""

import io
from pathlib import Path
from unittest.mock import patch

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject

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
