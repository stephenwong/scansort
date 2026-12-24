"""Unit tests for scansort.pipeline.review module."""

import hashlib
import json
import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PyPdfError

from scansort.classification.memory import default_hint
from scansort.classification.taxonomy import FolderMapper
from scansort.core.config import AppConfig
from scansort.core.constants import (
    FOLDER_MAP_FILENAME,
    HISTORY_CSV_NAME,
    HISTORY_JSONL_NAME,
)
from scansort.document.converter import convert_to_pdf
from scansort.pipeline.hasher import compute_file_sha256
from scansort.pipeline.review import (
    ReviewItem,
    dismiss_review_item,
    file_reviewed_item,
    get_review_queue,
)
from scansort.pipeline.undo import undo_last_move


def _create_dummy_pdf(path: Path, title: str = "Test") -> Path:
    """Create a minimal 1-page valid PDF on disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.add_metadata({"/Title": title})
    with open(path, "wb") as f:
        writer.write(f)
    return path


def test_review_item_dataclass(tmp_path: Path):
    p = tmp_path / "doc.pdf"
    p.write_bytes(b"%PDF-1.4\n")
    item = ReviewItem(
        file_path=p,
        filename="doc.pdf",
        file_size_bytes=p.stat().st_size,
        modified_time=p.stat().st_mtime,
        summary="A summary",
        confidence=0.65,
        suggested_folder="Health/Dental",
    )
    assert item.filename == "doc.pdf"
    assert item.suggested_folder == "Health/Dental"
    assert item.confidence == 0.65


def test_get_review_queue_empty(tmp_path: Path):
    docs = tmp_path / "Documents"
    docs.mkdir()
    items = get_review_queue(docs_root=docs, fallback_folder="_Review_Needed")
    assert items == []


def test_get_review_queue_survives_corrupt_history_bytes(tmp_path: Path):
    """Damaged lines must not hide what the other lines say about a document."""
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    (review_dir / "doc.pdf").write_bytes(b"%PDF-1.4")
    history = tmp_path / "history.jsonl"
    row = {
        "status": "SUCCESS",
        "document_type": "Invoice",
        "new_filename": "doc.pdf",
        "destination_folder": "_Review_Needed",
        "destination_path": str(review_dir / "doc.pdf"),
    }
    history.write_bytes(b"\xff\n" + json.dumps(row).encode() + b"\n\xfe\n")

    items = get_review_queue(
        docs_root=docs,
        fallback_folder="_Review_Needed",
        history_path=history,
    )
    assert [(i.filename, i.document_type) for i in items] == [("doc.pdf", "Invoice")]


def test_get_review_queue_with_history_correlation(tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf_path = _create_dummy_pdf(review_dir / "260815_Dental_Checkup.pdf")

    # Create history.jsonl
    history_file = tmp_path / HISTORY_JSONL_NAME
    record = {
        "timestamp": "2026-08-15T10:00:00Z",
        "sha256": "abc123hash",
        "original_filename": "scan_001.pdf",
        "new_filename": "260815_Dental_Checkup.pdf",
        "destination_folder": "_Review_Needed",
        "destination_path": str(pdf_path),
        "summary": "Checkup receipt from Drummoyne Dental",
        "document_type": "Receipt",
        "confidence": 0.62,
        "suggested_folder": "Health/Dental",
        "folder_reasoning": "Receipt matches dental service but no folder exists",
        "routing_rationale": "Confidence 0.62 below 0.70 threshold (suggested 'Health/Dental') -> routed to _Review_Needed.",
        "status": "SUCCESS",
    }
    history_file.write_text(json.dumps(record) + "\n", encoding="utf-8")

    items = get_review_queue(
        docs_root=docs,
        fallback_folder="_Review_Needed",
        history_path=history_file,
    )

    assert len(items) == 1
    item = items[0]
    assert item.filename == "260815_Dental_Checkup.pdf"
    assert item.summary == "Checkup receipt from Drummoyne Dental"
    assert item.confidence == 0.62
    assert item.suggested_folder == "Health/Dental"
    assert item.document_type == "Receipt"
    assert (
        item.folder_reasoning == "Receipt matches dental service but no folder exists"
    )
    assert item.document_date == "260815"
    assert item.description == "Dental_Checkup"


def test_get_review_queue_falls_back_to_regex_from_routing_rationale(tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf_path = _create_dummy_pdf(review_dir / "260820_Electricity_Bill.pdf")

    history_file = tmp_path / HISTORY_JSONL_NAME
    # Legacy record lacking explicit suggested_folder field
    record = {
        "destination_path": str(pdf_path),
        "summary": "Electricity bill",
        "routing_rationale": "Confidence 0.55 below 0.70 threshold (suggested 'Utilities/Electricity') -> routed to _Review_Needed.",
        "status": "SUCCESS",
    }
    history_file.write_text(json.dumps(record) + "\n", encoding="utf-8")

    items = get_review_queue(
        docs_root=docs,
        fallback_folder="_Review_Needed",
        history_path=history_file,
    )
    assert len(items) == 1
    assert items[0].suggested_folder == "Utilities/Electricity"


def test_get_review_queue_excludes_duplicates_and_includes_subfolders(tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    dup_dir = review_dir / "Duplicates"
    sub_dir = review_dir / "CustomSub"
    dup_dir.mkdir(parents=True)
    sub_dir.mkdir(parents=True)

    _create_dummy_pdf(dup_dir / "scan_dup.pdf")
    _create_dummy_pdf(sub_dir / "sub_scan.pdf")
    _create_dummy_pdf(review_dir / "untracked_scan.pdf")

    items = get_review_queue(docs_root=docs, fallback_folder="_Review_Needed")
    assert len(items) == 2
    filenames = {i.filename for i in items}
    assert "scan_dup.pdf" not in filenames
    assert "sub_scan.pdf" in filenames
    assert "untracked_scan.pdf" in filenames


def test_file_reviewed_item_success(tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    source_pdf = _create_dummy_pdf(review_dir / "temp_scan.pdf")

    app_dir = tmp_path / "app_data"
    app_dir.mkdir(parents=True)
    hints_file = app_dir / "folder_hints.json"
    history_jsonl = app_dir / HISTORY_JSONL_NAME
    history_csv = app_dir / HISTORY_CSV_NAME
    lock_file = app_dir / "operations.lock"

    cfg = AppConfig(
        documents_root=docs,
        fallback_folder="_Review_Needed",
    )

    item = ReviewItem(
        file_path=source_pdf,
        filename=source_pdf.name,
        file_size_bytes=source_pdf.stat().st_size,
        modified_time=source_pdf.stat().st_mtime,
        sha256="abc123sha",
        summary="Dental consult invoice",
        document_type="Invoice",
    )

    dest = file_reviewed_item(
        item=item,
        target_folder="Health/Dental",
        document_date="260815",
        description="Drummoyne_Dental_Clinic",
        keyword_hint="drummoyne dental",
        config=cfg,
        hints_path=hints_file,
        history_jsonl=history_jsonl,
        history_csv=history_csv,
        lock_path=lock_file,
    )

    assert dest.exists()
    assert dest.parent == docs / "Health" / "Dental"
    assert dest.name == "260815_Drummoyne_Dental_Clinic.pdf"
    assert not source_pdf.exists()  # Moved out of review folder

    # Check PDF metadata was updated
    reader = PdfReader(str(dest))
    assert reader.metadata.get("/Title") == "Drummoyne_Dental_Clinic"
    assert reader.metadata.get("/Subject") == "Dental consult invoice"

    # Check hint was persisted
    hints_content = json.loads(hints_file.read_text(encoding="utf-8-sig"))
    assert "Health/Dental" in hints_content
    assert "drummoyne dental" in hints_content["Health/Dental"]

    # Check audit log was written with REVIEWED status
    lines = history_jsonl.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["status"] == "REVIEWED"
    assert entry["destination_folder"] == "Health/Dental"
    assert entry["new_filename"] == "260815_Drummoyne_Dental_Clinic.pdf"


@pytest.mark.parametrize(
    ("on_disk", "typed"),
    [
        ("\u00a0Tax", "\u00a0Tax"),
        ("\u00a0Tax", "Tax"),
        ("Fu\u0308hrerschein", "F\u00fchrerschein"),
        ("Health/Dental", "health/dental"),
    ],
)
def test_file_reviewed_item_uses_the_existing_folder(
    tmp_path: Path, on_disk: str, typed: str
):
    """Another spelling of an existing folder must not create a look-alike."""
    docs = tmp_path / "Documents"
    (docs / on_disk).mkdir(parents=True)
    source = _create_dummy_pdf(docs / "_Review_Needed" / "scan.pdf")
    app_dir = tmp_path / "app_data"
    folders = {path for path in docs.rglob("*") if path.is_dir()}

    dest = file_reviewed_item(
        item=ReviewItem(
            file_path=source,
            filename=source.name,
            file_size_bytes=source.stat().st_size,
            modified_time=source.stat().st_mtime,
            sha256="a" * 64,
        ),
        target_folder=typed,
        document_date="260815",
        description="Letter",
        config=AppConfig(watch_folder=tmp_path / "Inbox", documents_root=docs),
        hints_path=app_dir / "folder_hints.json",
        history_jsonl=app_dir / HISTORY_JSONL_NAME,
        history_csv=app_dir / HISTORY_CSV_NAME,
        lock_path=app_dir / "operations.lock",
    )

    assert dest.parent == docs / on_disk
    assert {path for path in docs.rglob("*") if path.is_dir()} == folders


def test_file_reviewed_item_collision_resolution(tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    dest_dir = docs / "Utilities"
    dest_dir.mkdir(parents=True)
    # Pre-existing file
    _create_dummy_pdf(dest_dir / "260901_Power_Bill.pdf")

    source_pdf = _create_dummy_pdf(review_dir / "incoming.pdf")
    app_dir = tmp_path / "app_data"
    cfg = AppConfig(documents_root=docs)

    item = ReviewItem(
        file_path=source_pdf,
        filename=source_pdf.name,
        file_size_bytes=source_pdf.stat().st_size,
        modified_time=source_pdf.stat().st_mtime,
    )

    dest = file_reviewed_item(
        item=item,
        target_folder="Utilities",
        document_date="260901",
        description="Power_Bill",
        keyword_hint=None,
        config=cfg,
        hints_path=app_dir / "folder_hints.json",
        history_jsonl=app_dir / HISTORY_JSONL_NAME,
        history_csv=app_dir / HISTORY_CSV_NAME,
        lock_path=app_dir / "operations.lock",
    )

    # Must resolve collision to _1.pdf
    assert dest.name == "260901_Power_Bill_1.pdf"
    assert dest.exists()


def test_file_reviewed_item_rejects_path_traversal(tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    source_pdf = _create_dummy_pdf(review_dir / "scan.pdf")
    cfg = AppConfig(documents_root=docs)
    app_dir = tmp_path / "app_data"

    item = ReviewItem(
        file_path=source_pdf,
        filename=source_pdf.name,
        file_size_bytes=source_pdf.stat().st_size,
        modified_time=source_pdf.stat().st_mtime,
    )

    with pytest.raises(ValueError, match="Unsafe destination folder"):
        file_reviewed_item(
            item=item,
            target_folder="../Escaped",
            document_date="260901",
            description="Doc",
            config=cfg,
            hints_path=app_dir / "folder_hints.json",
            history_jsonl=app_dir / HISTORY_JSONL_NAME,
            history_csv=app_dir / HISTORY_CSV_NAME,
            lock_path=app_dir / "operations.lock",
        )


def test_dismiss_review_item(tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    source_pdf = _create_dummy_pdf(review_dir / "blank_scan.pdf")
    app_dir = tmp_path / "app_data"
    history_jsonl = app_dir / HISTORY_JSONL_NAME
    history_csv = app_dir / HISTORY_CSV_NAME
    lock_file = app_dir / "operations.lock"

    item = ReviewItem(
        file_path=source_pdf,
        filename=source_pdf.name,
        file_size_bytes=source_pdf.stat().st_size,
        modified_time=source_pdf.stat().st_mtime,
        sha256="blankhash",
        summary="Empty page",
    )

    dismiss_review_item(
        item=item,
        history_jsonl=history_jsonl,
        history_csv=history_csv,
        lock_path=lock_file,
    )

    assert not source_pdf.exists()
    lines = history_jsonl.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["status"] == "DISMISSED"


def test_file_reviewed_item_missing_source_raises(tmp_path: Path):
    docs = tmp_path / "Documents"
    cfg = AppConfig(documents_root=docs)
    app_dir = tmp_path / "app_data"

    item = ReviewItem(
        file_path=docs / "_Review_Needed" / "missing.pdf",
        filename="missing.pdf",
        file_size_bytes=0,
        modified_time=0.0,
    )

    with pytest.raises(FileNotFoundError):
        file_reviewed_item(
            item=item,
            target_folder="Health",
            document_date="260901",
            description="Doc",
            config=cfg,
            hints_path=app_dir / "folder_hints.json",
            history_jsonl=app_dir / HISTORY_JSONL_NAME,
            history_csv=app_dir / HISTORY_CSV_NAME,
            lock_path=app_dir / "operations.lock",
        )


def test_dismiss_review_item_already_missing(tmp_path: Path):
    """Nothing was deleted, so nothing may be recorded as dismissed."""
    app_dir = tmp_path / "app_data"
    history_jsonl = app_dir / HISTORY_JSONL_NAME
    history_csv = app_dir / HISTORY_CSV_NAME
    lock_file = app_dir / "operations.lock"

    item = ReviewItem(
        file_path=app_dir / "nonexistent.pdf",
        filename="nonexistent.pdf",
        file_size_bytes=0,
        modified_time=0.0,
    )
    # Should not raise
    dismiss_review_item(
        item=item,
        history_jsonl=history_jsonl,
        history_csv=history_csv,
        lock_path=lock_file,
    )
    assert not history_jsonl.exists()


def test_get_review_queue_handles_malformed_history(tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "scan1.pdf")

    history_file = tmp_path / HISTORY_JSONL_NAME
    history_file.write_text(
        "\n{invalid json\n"
        + json.dumps({"destination_path": str(pdf), "confidence": "bad_float"})
        + "\n",
        encoding="utf-8",
    )

    items = get_review_queue(
        docs_root=docs, fallback_folder="_Review_Needed", history_path=history_file
    )
    assert len(items) == 1
    assert items[0].confidence == 0.0


def test_extract_suggested_from_rationale_edge_cases():
    from scansort.pipeline.review import (
        _extract_date_and_desc,
        _extract_suggested_from_rationale,
    )

    assert _extract_suggested_from_rationale("") == ""
    assert _extract_suggested_from_rationale("No suggested folder here") == ""
    assert _extract_suggested_from_rationale("suggested '../escape'") == ""
    assert (
        _extract_suggested_from_rationale("suggested 'Utilities/Electricity'")
        == "Utilities/Electricity"
    )

    d, desc = _extract_date_and_desc("scan_001.pdf")
    assert desc == "Scan_001"


def test_get_review_queue_handles_errors(tmp_path: Path, monkeypatch):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    _create_dummy_pdf(review_dir / "scan.pdf")

    # Simulate rglob OSError
    def _mock_rglob(self, pattern):
        raise OSError("Access denied")

    monkeypatch.setattr(Path, "rglob", _mock_rglob)
    items = get_review_queue(docs_root=docs, fallback_folder="_Review_Needed")
    assert items == []


def test_file_reviewed_item_metadata_failure_swallowed(tmp_path: Path, monkeypatch):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    source_pdf = _create_dummy_pdf(review_dir / "doc.pdf")
    app_dir = tmp_path / "app_data"
    cfg = AppConfig(documents_root=docs)

    item = ReviewItem(
        file_path=source_pdf,
        filename=source_pdf.name,
        file_size_bytes=source_pdf.stat().st_size,
        modified_time=source_pdf.stat().st_mtime,
    )

    def _fail_metadata(**kwargs):
        raise ValueError("Corrupt PDF structure")

    monkeypatch.setattr(
        "scansort.pipeline.review.process_pdf_metadata_and_rotation", _fail_metadata
    )

    dest = file_reviewed_item(
        item=item,
        target_folder="Health",
        document_date="260901",
        description="Doc",
        config=cfg,
        hints_path=app_dir / "folder_hints.json",
        history_jsonl=app_dir / HISTORY_JSONL_NAME,
        history_csv=app_dir / HISTORY_CSV_NAME,
        lock_path=app_dir / "operations.lock",
    )
    assert dest.exists()


def test_file_reviewed_item_destination_escapes_docs_root(tmp_path: Path, monkeypatch):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    source_pdf = _create_dummy_pdf(review_dir / "doc.pdf")
    app_dir = tmp_path / "app_data"
    cfg = AppConfig(documents_root=docs)

    item = ReviewItem(
        file_path=source_pdf,
        filename=source_pdf.name,
        file_size_bytes=source_pdf.stat().st_size,
        modified_time=source_pdf.stat().st_mtime,
    )

    # Mock resolve_destination_dir to return path outside docs
    monkeypatch.setattr(
        "scansort.pipeline.review.resolve_destination_dir",
        lambda docs_root, folder: tmp_path / "outside",
    )

    with pytest.raises(ValueError, match="escapes documents root"):
        file_reviewed_item(
            item=item,
            target_folder="Health",
            document_date="260901",
            description="Doc",
            config=cfg,
            hints_path=app_dir / "folder_hints.json",
            history_jsonl=app_dir / HISTORY_JSONL_NAME,
            history_csv=app_dir / HISTORY_CSV_NAME,
            lock_path=app_dir / "operations.lock",
        )


def test_file_reviewed_item_unknown_sha_replaced_with_real_digest(tmp_path: Path):
    """FAILED records carry sha256='UNKNOWN'; REVIEWED must record a real digest."""
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    source_pdf = _create_dummy_pdf(review_dir / "failed_scan.pdf")

    app_dir = tmp_path / "app_data"
    app_dir.mkdir(parents=True)
    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    item = ReviewItem(
        file_path=source_pdf,
        filename=source_pdf.name,
        file_size_bytes=source_pdf.stat().st_size,
        modified_time=source_pdf.stat().st_mtime,
        sha256="UNKNOWN",
        summary="Failed classification",
        document_type="Unknown",
    )

    dest = file_reviewed_item(
        item=item,
        target_folder="Health",
        document_date="260901",
        description="Recovered_Doc",
        config=cfg,
        history_jsonl=app_dir / HISTORY_JSONL_NAME,
        history_csv=app_dir / HISTORY_CSV_NAME,
        lock_path=app_dir / "operations.lock",
    )

    entry = json.loads(
        (app_dir / HISTORY_JSONL_NAME).read_text(encoding="utf-8").strip()
    )
    assert len(entry["sha256"]) == 64
    assert all(c in "0123456789abcdef" for c in entry["sha256"])
    assert dest.exists()


def test_file_reviewed_item_hint_failure_does_not_fail_filing(tmp_path: Path):
    """A hint-save OSError after a successful move must not report filing failure."""
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    source_pdf = _create_dummy_pdf(review_dir / "hint_fail.pdf")

    app_dir = tmp_path / "app_data"
    app_dir.mkdir(parents=True)
    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    item = ReviewItem(
        file_path=source_pdf,
        filename=source_pdf.name,
        file_size_bytes=source_pdf.stat().st_size,
        modified_time=source_pdf.stat().st_mtime,
        sha256="a" * 64,
        summary="Summary",
        document_type="Invoice",
    )

    with patch(
        "scansort.pipeline.review.add_folder_hint", side_effect=OSError("disk full")
    ):
        dest = file_reviewed_item(
            item=item,
            target_folder="Health",
            document_date="260901",
            description="Hint_Fail_Doc",
            keyword_hint="dental",
            config=cfg,
            history_jsonl=app_dir / HISTORY_JSONL_NAME,
            history_csv=app_dir / HISTORY_CSV_NAME,
            lock_path=app_dir / "operations.lock",
        )

    assert dest.exists()
    assert not source_pdf.exists()
    entry = json.loads(
        (app_dir / HISTORY_JSONL_NAME).read_text(encoding="utf-8").strip()
    )
    assert entry["status"] == "REVIEWED"


def test_file_reviewed_item_move_failure_cleans_partial_destination(tmp_path: Path):
    """A failed shutil.move must not leave a partial file at the destination."""
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    source_pdf = _create_dummy_pdf(review_dir / "move_fail.pdf")

    app_dir = tmp_path / "app_data"
    app_dir.mkdir(parents=True)
    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    item = ReviewItem(
        file_path=source_pdf,
        filename=source_pdf.name,
        file_size_bytes=source_pdf.stat().st_size,
        modified_time=source_pdf.stat().st_mtime,
        sha256="b" * 64,
        summary="Summary",
        document_type="Invoice",
    )

    def failing_move(src, dst, *args, **kwargs):
        Path(dst).write_bytes(b"partial copy")
        raise OSError("interrupted copy")

    with (
        patch("scansort.core.fs.os.replace", side_effect=OSError(18, "other drive")),
        patch("scansort.core.fs._copy_complete", side_effect=failing_move),
        pytest.raises(OSError),
    ):
        file_reviewed_item(
            item=item,
            target_folder="Health",
            document_date="260901",
            description="Move_Fail_Doc",
            config=cfg,
            history_jsonl=app_dir / HISTORY_JSONL_NAME,
            history_csv=app_dir / HISTORY_CSV_NAME,
            lock_path=app_dir / "operations.lock",
        )

    assert not (docs / "Health" / "260901_Move_Fail_Doc.pdf").exists()
    assert source_pdf.exists()


def test_file_reviewed_item_converts_non_pdf_to_pdf(tmp_path: Path):
    """Invariant B: reviewed image originals must be filed as .pdf with XMP."""
    from PIL import Image

    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    source_img = review_dir / "scan001.jpg"
    Image.new("RGB", (60, 60), color=(120, 120, 120)).save(source_img, format="JPEG")

    app_dir = tmp_path / "app_data"
    app_dir.mkdir(parents=True)
    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    item = ReviewItem(
        file_path=source_img,
        filename=source_img.name,
        file_size_bytes=source_img.stat().st_size,
        modified_time=source_img.stat().st_mtime,
        sha256="c" * 64,
        summary="Holiday receipt",
        document_type="Receipt",
    )

    dest = file_reviewed_item(
        item=item,
        target_folder="Travel",
        document_date="260901",
        description="Holiday_Receipt",
        config=cfg,
        history_jsonl=app_dir / HISTORY_JSONL_NAME,
        history_csv=app_dir / HISTORY_CSV_NAME,
        lock_path=app_dir / "operations.lock",
    )

    assert dest.suffix == ".pdf"
    assert dest.name == "260901_Holiday_Receipt.pdf"
    assert dest.exists()
    assert not source_img.exists()
    reader = PdfReader(str(dest))
    assert reader.metadata.get("/Title") == "Holiday_Receipt"


def test_file_reviewed_item_conversion_failure_falls_back_to_original(tmp_path: Path):
    """A failed image-to-PDF conversion still files with the original extension."""
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    source_img = review_dir / "scan001.jpg"
    source_img.write_bytes(b"not-a-real-jpeg")

    app_dir = tmp_path / "app_data"
    app_dir.mkdir(parents=True)
    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")
    item = ReviewItem(
        file_path=source_img,
        filename=source_img.name,
        file_size_bytes=source_img.stat().st_size,
        modified_time=source_img.stat().st_mtime,
        sha256="c" * 64,
        summary="Holiday receipt",
        document_type="Receipt",
    )

    with patch(
        "scansort.pipeline.review.convert_to_pdf",
        side_effect=ValueError("cannot convert"),
    ):
        dest = file_reviewed_item(
            item=item,
            target_folder="Travel",
            document_date="260901",
            description="Holiday_Receipt",
            config=cfg,
            history_jsonl=app_dir / HISTORY_JSONL_NAME,
            history_csv=app_dir / HISTORY_CSV_NAME,
            lock_path=app_dir / "operations.lock",
        )

    assert dest.suffix == ".jpg"
    assert dest.name == "260901_Holiday_Receipt.jpg"
    assert dest.exists()
    assert not source_img.exists()


def test_dismiss_review_item_mirrors_to_documents_csv(tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    source_pdf = _create_dummy_pdf(review_dir / "dismiss_me.pdf")
    app_dir = tmp_path / "app_data"
    app_dir.mkdir(parents=True)
    mirror = tmp_path / "Documents" / "_ScanSort_History.csv"

    item = ReviewItem(
        file_path=source_pdf,
        filename=source_pdf.name,
        file_size_bytes=source_pdf.stat().st_size,
        modified_time=source_pdf.stat().st_mtime,
        sha256="d" * 64,
    )
    with patch("scansort.pipeline.review.get_default_app_dir", return_value=app_dir):
        dismiss_review_item(
            item,
            history_jsonl=app_dir / HISTORY_JSONL_NAME,
            history_csv=app_dir / HISTORY_CSV_NAME,
            lock_path=app_dir / "operations.lock",
            mirror_csv_path=mirror,
        )
    assert "DISMISSED" in mirror.read_text(encoding="utf-8")


def test_file_reviewed_item_records_pre_rewrite_digest(tmp_path: Path):
    """F10: the recorded digest must be of the original bytes, not the rewrite."""
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    source_pdf = _create_dummy_pdf(review_dir / "failed.pdf")
    original_digest = hashlib.sha256(source_pdf.read_bytes()).hexdigest()

    app_dir = tmp_path / "app_data"
    app_dir.mkdir(parents=True)
    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")
    item = ReviewItem(
        file_path=source_pdf,
        filename=source_pdf.name,
        file_size_bytes=source_pdf.stat().st_size,
        modified_time=source_pdf.stat().st_mtime,
        sha256="UNKNOWN",
        summary="Failed classification",
        document_type="Unknown",
    )

    dest = file_reviewed_item(
        item=item,
        target_folder="Health",
        document_date="260901",
        description="Recovered_Doc",
        config=cfg,
        history_jsonl=app_dir / HISTORY_JSONL_NAME,
        history_csv=app_dir / HISTORY_CSV_NAME,
        lock_path=app_dir / "operations.lock",
    )
    assert dest.exists()
    # The in-place metadata rewrite changes the bytes; the digest must predate it.
    assert hashlib.sha256(dest.read_bytes()).hexdigest() != original_digest
    entry = json.loads(
        (app_dir / HISTORY_JSONL_NAME).read_text(encoding="utf-8").strip()
    )
    assert entry["sha256"] == original_digest


def test_file_reviewed_item_routes_duplicate_to_duplicates_folder(tmp_path: Path):
    """F12: a duplicate declined by the user routes to Duplicates/ with DUPLICATE."""
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    app_dir = tmp_path / "app_data"
    app_dir.mkdir(parents=True)
    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")
    common_kwargs = {
        "config": cfg,
        "history_jsonl": app_dir / HISTORY_JSONL_NAME,
        "history_csv": app_dir / HISTORY_CSV_NAME,
        "lock_path": app_dir / "operations.lock",
    }

    first = _create_dummy_pdf(review_dir / "first.pdf")
    original_bytes = first.read_bytes()
    file_reviewed_item(
        item=ReviewItem(
            file_path=first,
            filename=first.name,
            file_size_bytes=first.stat().st_size,
            modified_time=first.stat().st_mtime,
            summary="Invoice",
            document_type="Invoice",
        ),
        target_folder="Health",
        document_date="260901",
        description="First_Invoice",
        **common_kwargs,
    )

    duplicate = review_dir / "duplicate.pdf"
    duplicate.write_bytes(original_bytes)

    dest = file_reviewed_item(
        item=ReviewItem(
            file_path=duplicate,
            filename=duplicate.name,
            file_size_bytes=duplicate.stat().st_size,
            modified_time=duplicate.stat().st_mtime,
            summary="Invoice",
            document_type="Invoice",
        ),
        target_folder="Health",
        document_date="260901",
        description="Duplicate_Invoice",
        on_duplicate=lambda _record: False,
        **common_kwargs,
    )

    assert dest.parent == docs / "_Review_Needed" / "Duplicates"
    entries = [
        json.loads(line)
        for line in (app_dir / HISTORY_JSONL_NAME)
        .read_text(encoding="utf-8")
        .strip()
        .splitlines()
    ]
    assert entries[-1]["status"] == "DUPLICATE"


def test_file_reviewed_item_files_duplicate_when_user_confirms(tmp_path: Path):
    """F12: confirming the duplicate prompt files the document normally."""
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    app_dir = tmp_path / "app_data"
    app_dir.mkdir(parents=True)
    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")
    common_kwargs = {
        "config": cfg,
        "history_jsonl": app_dir / HISTORY_JSONL_NAME,
        "history_csv": app_dir / HISTORY_CSV_NAME,
        "lock_path": app_dir / "operations.lock",
    }

    first = _create_dummy_pdf(review_dir / "first.pdf")
    original_bytes = first.read_bytes()
    file_reviewed_item(
        item=ReviewItem(
            file_path=first,
            filename=first.name,
            file_size_bytes=first.stat().st_size,
            modified_time=first.stat().st_mtime,
            summary="Invoice",
            document_type="Invoice",
        ),
        target_folder="Health",
        document_date="260901",
        description="First_Invoice",
        **common_kwargs,
    )
    duplicate = review_dir / "duplicate.pdf"
    duplicate.write_bytes(original_bytes)

    dest = file_reviewed_item(
        item=ReviewItem(
            file_path=duplicate,
            filename=duplicate.name,
            file_size_bytes=duplicate.stat().st_size,
            modified_time=duplicate.stat().st_mtime,
            summary="Invoice",
            document_type="Invoice",
        ),
        target_folder="Health",
        document_date="260901",
        description="Duplicate_Invoice",
        on_duplicate=lambda _record: True,
        **common_kwargs,
    )

    assert dest.parent == docs / "Health"
    entries = [
        json.loads(line)
        for line in (app_dir / HISTORY_JSONL_NAME)
        .read_text(encoding="utf-8")
        .strip()
        .splitlines()
    ]
    assert entries[-1]["status"] == "REVIEWED"


def test_file_reviewed_item_swallows_pypdf_error(tmp_path: Path, monkeypatch):
    """F16: a pypdf serialization failure must not abort review filing."""
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    source_pdf = _create_dummy_pdf(review_dir / "doc.pdf")
    app_dir = tmp_path / "app_data"
    cfg = AppConfig(documents_root=docs)

    item = ReviewItem(
        file_path=source_pdf,
        filename=source_pdf.name,
        file_size_bytes=source_pdf.stat().st_size,
        modified_time=source_pdf.stat().st_mtime,
    )

    monkeypatch.setattr(
        "scansort.pipeline.review.process_pdf_metadata_and_rotation",
        lambda **kwargs: (_ for _ in ()).throw(PyPdfError("bad object stream")),
    )

    dest = file_reviewed_item(
        item=item,
        target_folder="Health",
        document_date="260901",
        description="Doc",
        config=cfg,
        hints_path=app_dir / "folder_hints.json",
        history_jsonl=app_dir / HISTORY_JSONL_NAME,
        history_csv=app_dir / HISTORY_CSV_NAME,
        lock_path=app_dir / "operations.lock",
    )
    assert dest.exists()


def test_get_review_queue_skips_symlinked_content_outside_root(tmp_path: Path):
    """F13: a symlinked file pointing outside the managed root must be skipped."""
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    outside = tmp_path / "escaped.pdf"
    _create_dummy_pdf(outside)
    link = review_dir / "linked_scan.pdf"
    try:
        os.symlink(outside, link)
    except OSError:
        pytest.skip("symlink creation not permitted on this platform")

    items = get_review_queue(docs_root=docs, fallback_folder="_Review_Needed")
    assert all(i.filename != "linked_scan.pdf" for i in items)


def test_dismiss_review_item_rejects_path_outside_docs_root(tmp_path: Path):
    """F13: dismissal must refuse to unlink a path outside the managed root."""
    docs = tmp_path / "Documents"
    docs.mkdir()
    outside = tmp_path / "outside.pdf"
    _create_dummy_pdf(outside)
    app_dir = tmp_path / "app_data"

    item = ReviewItem(
        file_path=outside,
        filename=outside.name,
        file_size_bytes=outside.stat().st_size,
        modified_time=outside.stat().st_mtime,
    )

    with pytest.raises(ValueError, match="outside"):
        dismiss_review_item(
            item,
            docs_root=docs,
            history_jsonl=app_dir / HISTORY_JSONL_NAME,
            history_csv=app_dir / HISTORY_CSV_NAME,
            lock_path=app_dir / "operations.lock",
        )
    assert outside.exists()


def test_get_review_queue_clamps_confidence(tmp_path: Path):
    """F17: a corrupt confidence value is clamped into the 0.0-1.0 range."""
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf_path = _create_dummy_pdf(review_dir / "scan.pdf")
    history = tmp_path / HISTORY_JSONL_NAME
    history.write_text(
        json.dumps({"destination_path": str(pdf_path), "confidence": 14.5}) + "\n",
        encoding="utf-8",
    )

    items = get_review_queue(
        docs_root=docs, fallback_folder="_Review_Needed", history_path=history
    )
    assert len(items) == 1
    assert items[0].confidence == 1.0


def test_file_reviewed_item_move_cleanup_failure_does_not_mask_error(tmp_path: Path):
    """F72: a failing cleanup unlink must not replace the original move error."""
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    source_pdf = _create_dummy_pdf(review_dir / "move_fail.pdf")
    app_dir = tmp_path / "app_data"
    app_dir.mkdir(parents=True)
    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    item = ReviewItem(
        file_path=source_pdf,
        filename=source_pdf.name,
        file_size_bytes=source_pdf.stat().st_size,
        modified_time=source_pdf.stat().st_mtime,
        sha256="e" * 64,
        summary="Summary",
        document_type="Invoice",
    )

    def failing_move(src, dst, *args, **kwargs):
        Path(dst).write_bytes(b"partial copy")
        raise OSError("interrupted copy")

    def failing_unlink(self, missing_ok=False):
        raise PermissionError("locked by antivirus")

    with (
        patch("scansort.core.fs.os.replace", side_effect=OSError(18, "other drive")),
        patch("scansort.core.fs._copy_complete", side_effect=failing_move),
        patch.object(Path, "unlink", failing_unlink),
        pytest.raises(OSError, match="interrupted copy"),
    ):
        file_reviewed_item(
            item=item,
            target_folder="Health",
            document_date="260901",
            description="Move_Fail_Doc",
            config=cfg,
            history_jsonl=app_dir / HISTORY_JSONL_NAME,
            history_csv=app_dir / HISTORY_CSV_NAME,
            lock_path=app_dir / "operations.lock",
        )


def test_get_review_queue_skips_history_when_review_dir_empty(tmp_path: Path):
    docs = tmp_path / "Documents"
    (docs / "_Review_Needed").mkdir(parents=True)
    history = tmp_path / HISTORY_JSONL_NAME
    history.write_text('{"destination_path": "unused.pdf"}\n', encoding="utf-8")

    with patch(
        "scansort.pipeline.review._load_history_index",
        side_effect=AssertionError(
            "history should not be read when review dir is empty"
        ),
    ):
        assert (
            get_review_queue(
                docs_root=docs, fallback_folder="_Review_Needed", history_path=history
            )
            == []
        )


def test_load_history_index_does_not_call_path_resolve(tmp_path: Path):
    from scansort.pipeline.review import _load_history_index

    history = tmp_path / HISTORY_JSONL_NAME
    history.write_text(
        "\n".join(
            json.dumps(
                {
                    "destination_path": str(
                        tmp_path / f"Documents/_Review_Needed/f{i}.pdf"
                    ),
                    "new_filename": f"f{i}.pdf",
                }
            )
            for i in range(5)
        )
        + "\n",
        encoding="utf-8",
    )

    with patch.object(
        Path,
        "resolve",
        side_effect=AssertionError("_load_history_index must not call Path.resolve"),
    ):
        path_map, name_map, _merged = _load_history_index(history)

    assert len(path_map) == 5
    assert len(name_map) == 5


def test_file_reviewed_item_files_the_pdf_after_any_metadata_error(
    tmp_path: Path, monkeypatch
):
    """The PDF libraries raise errors of any kind on damaged files."""
    docs = tmp_path / "Documents"
    source_pdf = _create_dummy_pdf(docs / "_Review_Needed" / "doc.pdf")
    content = source_pdf.read_bytes()
    app_dir = tmp_path / "app_data"

    def _fail_metadata(**kwargs):
        raise AttributeError("'NullObject' object has no attribute 'get'")

    monkeypatch.setattr(
        "scansort.pipeline.review.process_pdf_metadata_and_rotation", _fail_metadata
    )

    dest = file_reviewed_item(
        item=ReviewItem(
            file_path=source_pdf,
            filename=source_pdf.name,
            file_size_bytes=len(content),
            modified_time=source_pdf.stat().st_mtime,
        ),
        target_folder="Health",
        document_date="260901",
        description="Doc",
        config=AppConfig(documents_root=docs),
        hints_path=app_dir / "folder_hints.json",
        history_jsonl=app_dir / HISTORY_JSONL_NAME,
        history_csv=app_dir / HISTORY_CSV_NAME,
        lock_path=app_dir / "operations.lock",
    )

    assert dest.parent.name == "Health"
    assert dest.read_bytes() == content
    assert not source_pdf.exists()


class _ReviewEnv:
    """A documents root with a review folder, and an app folder with a history."""

    def __init__(self, tmp_path: Path, **config) -> None:
        self.docs = tmp_path / "Documents"
        self.review_dir = self.docs / "_Review_Needed"
        self.review_dir.mkdir(parents=True)
        self.app_dir = tmp_path / "app_data"
        self.app_dir.mkdir()
        self.history = self.app_dir / HISTORY_JSONL_NAME
        self.hints = self.app_dir / "folder_hints.json"
        self.config = AppConfig(documents_root=self.docs, **config)
        self.audit_paths = {
            "history_jsonl": self.history,
            "history_csv": self.app_dir / HISTORY_CSV_NAME,
            "lock_path": self.app_dir / "operations.lock",
        }

    def log(self, path: Path, **row) -> None:
        """Append a history row for the file at *path*."""
        folder = path.parent.relative_to(self.docs).as_posix()
        entry = {
            "status": "SUCCESS",
            "new_filename": path.name,
            "destination_folder": folder,
            "destination_path": str(path),
            **row,
        }
        with open(self.history, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")

    def rows(self) -> list[dict]:
        if not self.history.exists():
            return []
        lines = self.history.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines]

    def queue(self) -> list[ReviewItem]:
        return get_review_queue(
            self.docs, self.config.fallback_folder, history_path=self.history
        )

    def file(self, item: ReviewItem, target_folder: str = "Health", **kwargs) -> Path:
        kwargs = {"document_date": "260901", "description": "Letter", **kwargs}
        return file_reviewed_item(
            item=item,
            target_folder=target_folder,
            config=self.config,
            hints_path=self.hints,
            **self.audit_paths,
            **kwargs,
        )

    def dismiss(self, item: ReviewItem) -> bool:
        return dismiss_review_item(item, docs_root=self.docs, **self.audit_paths)

    def undo(self) -> Path | None:
        return undo_last_move(self.history, lock_path=self.audit_paths["lock_path"])


@pytest.fixture
def env(tmp_path: Path, monkeypatch) -> _ReviewEnv:
    env = _ReviewEnv(tmp_path)
    monkeypatch.setattr(
        "scansort.pipeline.review.get_default_app_dir", lambda: env.app_dir
    )
    return env


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("action", ["file", "dismiss"])
def test_document_that_replaced_the_listed_one_is_left_alone(env, action: str):
    listed = _create_dummy_pdf(env.review_dir / "260901_Letter.pdf", title="Junk")
    (item,) = env.queue()
    listed.unlink()
    _create_dummy_pdf(listed, title="Contract that nobody has seen yet")
    newer = listed.read_bytes()

    with pytest.raises(FileNotFoundError, match="no longer the document"):
        getattr(env, action)(item)

    assert listed.read_bytes() == newer
    assert env.rows() == []


@pytest.mark.parametrize(
    "notice",
    [
        "Failed processing; routed to review folder.",
        "OCR backfill failed; routed to review folder (Tesseract timed out).",
        "Blank scan detected locally before classification.",
    ],
)
def test_filing_keeps_the_subject_when_the_summary_is_a_status_notice(env, notice: str):
    pdf = env.review_dir / "lease.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.add_metadata({"/Subject": "Lease"})
    writer.write(pdf)
    env.log(pdf, status="FAILED", sha256="UNKNOWN", summary=notice)
    learned: list[bool] = []

    (item,) = env.queue()
    dest = env.file(item, on_indexed=learned.append)

    assert PdfReader(dest).metadata.subject == "Lease"
    assert learned == [False]


@pytest.mark.parametrize(
    "typed", ["01/09/2026", "01/09/26", "2026-9-1", "1 Sep 2026", "260931"]
)
def test_unclear_review_date_is_refused(env, typed: str):
    pdf = _create_dummy_pdf(env.review_dir / "scan.pdf")
    (item,) = env.queue()

    with pytest.raises(ValueError, match="is not a valid date. Enter it as YYMMDD"):
        env.file(item, document_date=typed)

    assert pdf.exists()
    assert env.rows() == []


@pytest.mark.parametrize(
    "typed",
    ["2026-09-01", "2026/09/01", "20260901", "\uff12\uff16\uff10\uff19\uff10\uff11"],
)
def test_year_first_review_dates_are_accepted(env, typed: str):
    _create_dummy_pdf(env.review_dir / "scan.pdf")
    (item,) = env.queue()
    assert env.file(item, document_date=typed).name == "260901_Letter.pdf"


def test_retry_after_failed_move_records_the_digest_of_the_original_scan(env):
    pdf = _create_dummy_pdf(env.review_dir / "scan.pdf")
    env.log(pdf, status="FAILED", sha256="UNKNOWN")
    original = _digest(pdf)
    (item,) = env.queue()

    with (
        patch(
            "scansort.pipeline.review.move_into", side_effect=PermissionError("in use")
        ),
        pytest.raises(PermissionError),
    ):
        env.file(item)
    assert _digest(pdf) != original  # the metadata is already written
    env.file(item)

    assert env.rows()[-1]["status"] == "REVIEWED"
    assert env.rows()[-1]["sha256"] == original


def test_file_with_the_name_of_an_older_duplicate_is_judged_by_its_own_content(env):
    filed = _create_dummy_pdf(env.docs / "Health" / "260801_Invoice.pdf", title="Old")
    env.log(filed, sha256=_digest(filed), summary="Dentist invoice")
    parked = env.review_dir / "Duplicates" / "scan0001.pdf"
    env.log(
        parked, status="DUPLICATE", sha256=_digest(filed), summary="Dentist invoice"
    )
    new = _create_dummy_pdf(env.review_dir / "scan0001.pdf", title="Car insurance")
    digest = _digest(new)
    questions: list[dict] = []

    (item,) = env.queue()
    assert (item.sha256, item.summary) == ("", "")
    env.file(item, on_duplicate=lambda row: bool(questions.append(row)))

    assert questions == []
    assert env.rows()[-1]["status"] == "REVIEWED"
    assert env.rows()[-1]["sha256"] == digest


def test_review_context_survives_a_moved_documents_folder(env, tmp_path: Path):
    """Only the place below the documents root still matches the history row."""
    pdf = _create_dummy_pdf(env.review_dir / "260901_Letter.pdf")
    env.log(pdf, sha256="a" * 64, summary="Vet invoice", suggested_folder="Pets")
    env.log(env.docs / "Archive" / pdf.name, summary="Another letter")
    moved = env.docs.rename(tmp_path / "Moved")

    (item,) = get_review_queue(moved, history_path=env.history)

    assert (item.summary, item.suggested_folder) == ("Vet invoice", "Pets")
    assert item.sha256 == ""  # the row does not prove that it is the same file


def test_merged_document_in_review_does_not_show_the_merge_note(env):
    original = env.docs / "Dentists" / "260901_Invoice.pdf"
    merged = env.docs / "Dental" / "260901_Invoice.pdf"
    env.log(original, sha256="a" * 64, summary="Crown", document_type="Invoice")
    env.log(
        merged,
        status="DOCTOR_MERGED",
        sha256="UNKNOWN",
        summary="Taxonomy Doctor merged from 'Dentists'",
    )
    pdf = env.review_dir / merged.name
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.add_metadata({"/Subject": "Crown"})
    writer.write(pdf)

    (item,) = env.queue()
    dest = env.file(item)

    assert item.summary == ""
    assert PdfReader(dest).metadata.subject == "Crown"
    assert env.rows()[-1]["summary"] == ""


def test_filing_uses_the_folder_name_on_disk_and_keeps_its_hints(env):
    (env.docs / "Finances" / "ATO").mkdir(parents=True)
    env.hints.write_text('{"Finances/ATO": ["payg"]}', encoding="utf-8")
    _create_dummy_pdf(env.review_dir / "scan.pdf")
    (item,) = env.queue()

    dest = env.file(item, "finances/ato", keyword_hint="notice of assessment")

    assert dest.parent == env.docs / "Finances" / "ATO"
    assert sorted(p.name for p in env.docs.iterdir()) == ["Finances", "_Review_Needed"]
    assert env.rows()[-1]["destination_folder"] == "Finances/ATO"
    assert json.loads(env.hints.read_text(encoding="utf-8-sig")) == {
        "Finances/ATO": ["payg", "notice of assessment"]
    }


@pytest.mark.parametrize(
    "row",
    [
        {"suggested_folder": "_Review_Needed"},
        {"suggested_folder": "_Review_Needed/Blank_Scans"},
        {"suggested_folder": "to review"},
        {
            "routing_rationale": "Confidence 0.40 below 0.70 threshold "
            "(suggested '_Review_Needed') -> routed to _Review_Needed."
        },
    ],
)
def test_review_folder_is_never_suggested(tmp_path: Path, row: dict):
    env = _ReviewEnv(tmp_path, fallback_folder="To Review")
    pdf = _create_dummy_pdf(env.docs / "To Review" / "260901_Newsletter.pdf")
    env.log(pdf, summary="Community newsletter", **row)

    (item,) = env.queue()

    assert item.summary == "Community newsletter"
    assert item.suggested_folder == ""


@pytest.mark.parametrize("target", ["_review_needed", "_Review_Needed/Blank_Scans"])
def test_filing_into_the_review_folder_is_refused(env, target: str):
    pdf = _create_dummy_pdf(env.review_dir / "scan.pdf")
    (item,) = env.queue()

    with pytest.raises(ValueError, match="belongs to the review folder"):
        env.file(item, target)

    assert pdf.exists()
    assert env.rows() == []


@pytest.mark.parametrize("target", ["Photos", "."])
def test_filing_into_an_unusable_folder_is_refused(env, tmp_path: Path, target: str):
    """The dispatcher would put the document back into the review folder instead."""
    (tmp_path / "Elsewhere").mkdir()
    try:
        (env.docs / "Photos").symlink_to(tmp_path / "Elsewhere")
    except OSError:
        pytest.skip("symlink creation not permitted on this platform")
    pdf = _create_dummy_pdf(env.review_dir / "scan.pdf")
    before = pdf.read_bytes()
    (item,) = env.queue()

    with pytest.raises(ValueError, match="not a folder inside the documents root"):
        env.file(item, target, keyword_hint="holiday")

    assert pdf.read_bytes() == before
    assert [p.name for p in env.app_dir.iterdir()] == []


def test_new_folder_from_review_is_known_to_the_running_classifier(env):
    (env.docs / "Medical").mkdir()
    mapper = FolderMapper(
        env.docs,
        cache_path=env.app_dir / FOLDER_MAP_FILENAME,
        max_depth=env.config.max_folder_depth,
    )
    assert mapper.get_taxonomy() == ["Medical"]
    # A minute later, long before the list is read again by itself.
    a_minute_ago = mapper.cache_path.stat().st_mtime - 60
    os.utime(mapper.cache_path, (a_minute_ago, a_minute_ago))
    mapper.get_taxonomy()
    _create_dummy_pdf(env.review_dir / "scan.pdf")
    (item,) = env.queue()

    env.file(item, "Pets/Vet")

    assert mapper.get_taxonomy() == ["Medical", "Pets", "Pets/Vet"]


def test_review_title_leaves_out_the_collision_counter_only(env):
    names = ["260901_Tax_Bill", "260901_Tax_Bill_1", "260901_Form_26"]
    names += ["260901_Power_Bill_2", "20260901_Invoice", "12345678_Invoice"]
    for name in names:
        _create_dummy_pdf(env.review_dir / f"{name}.pdf")
    env.log(env.review_dir / "260901_Power_Bill.pdf")  # filed in the meantime

    offered = {
        Path(i.filename).stem: (i.document_date, i.description) for i in env.queue()
    }

    today = offered["12345678_Invoice"][0]
    assert offered == {
        "260901_Tax_Bill": ("260901", "Tax_Bill"),
        "260901_Tax_Bill_1": ("260901", "Tax_Bill"),
        "260901_Form_26": ("260901", "Form_26"),
        "260901_Power_Bill_2": ("260901", "Power_Bill"),
        "20260901_Invoice": ("260901", "Invoice"),
        "12345678_Invoice": (today, "12345678_Invoice"),
    }


def test_dismissing_a_document_that_was_moved_away_records_nothing(env):
    pdf = _create_dummy_pdf(env.review_dir / "260901_Letter.pdf")
    env.log(pdf, sha256=_digest(pdf), summary="Letter")
    (item,) = env.queue()
    moved = pdf.rename(env.docs / pdf.name)

    assert env.dismiss(item) is False

    assert moved.exists()
    assert [row["status"] for row in env.rows()] == ["SUCCESS"]
    moved.rename(pdf)
    questions: list[dict] = []
    (item,) = env.queue()
    env.file(item, on_duplicate=lambda row: bool(questions.append(row)))
    assert questions == []


def test_review_queue_leaves_out_duplicates_below_a_linked_documents_folder(
    env, tmp_path: Path
):
    _create_dummy_pdf(env.review_dir / "Duplicates" / "again.pdf")
    _create_dummy_pdf(env.review_dir / "scan.pdf")
    link = tmp_path / "Linked"
    try:
        link.symlink_to(env.docs)
    except OSError:
        pytest.skip("symlink creation not permitted on this platform")

    assert [i.filename for i in get_review_queue(link)] == ["scan.pdf"]


@pytest.mark.parametrize("fallback", [".", "./."])
def test_review_queue_for_the_documents_root_lists_only_unfiled_scans(
    env, fallback: str
):
    _create_dummy_pdf(env.docs / "Finances" / "260901_Bank_Statement.pdf")
    _create_dummy_pdf(env.review_dir / "scan.pdf")

    items = get_review_queue(env.docs, fallback, history_path=env.history)

    assert [i.filename for i in items] == ["scan.pdf"]


def test_hint_that_is_not_valid_utf8_does_not_fail_the_filing(env):
    _create_dummy_pdf(env.review_dir / "scan.pdf")
    (item,) = env.queue()

    dest = env.file(item, keyword_hint="re\udce7u")

    assert dest.exists()
    assert [row["status"] for row in env.rows()] == ["REVIEWED"]
    assert not env.hints.exists()


@pytest.mark.parametrize("vanished", [False, True])
def test_folder_is_not_created_when_nothing_is_filed_in_it(env, vanished: bool):
    filed = _create_dummy_pdf(env.docs / "Health" / "260801_Invoice.pdf")
    env.log(filed, sha256=_digest(filed))
    pdf = env.review_dir / "again.pdf"
    pdf.write_bytes(filed.read_bytes())
    (item,) = env.queue()

    if vanished:
        item.sha256 = "a" * 64
        pdf.unlink()
        with pytest.raises(FileNotFoundError):
            env.file(item, "Brand New/Folder")
    else:
        dest = env.file(item, "Brand New/Folder", on_duplicate=lambda _row: False)
        assert dest.parent == env.review_dir / "Duplicates"

    assert not (env.docs / "Brand New").exists()


def test_filed_image_counts_as_filed_when_the_original_cannot_be_deleted(
    env, sample_jpeg_bytes: bytes
):
    image = env.review_dir / "scan.jpg"
    image.write_bytes(sample_jpeg_bytes)
    (item,) = env.queue()
    unlink = Path.unlink

    def locked_unlink(self, missing_ok=False):
        if self == image:
            raise PermissionError("open in a viewer")
        unlink(self, missing_ok=missing_ok)

    with patch.object(Path, "unlink", locked_unlink):
        dest = env.file(item)

    assert dest == env.docs / "Health" / "260901_Letter.pdf"
    assert dest.exists()
    assert [row["status"] for row in env.rows()] == ["REVIEWED"]


def test_write_protected_original_image_is_deleted_after_filing(
    env, sample_jpeg_bytes: bytes
):
    image = env.review_dir / "scan.jpg"
    image.write_bytes(sample_jpeg_bytes)
    image.chmod(stat.S_IREAD)
    (item,) = env.queue()
    unlink = Path.unlink

    def windows_unlink(self, missing_ok=False):
        if self.exists() and not self.stat().st_mode & stat.S_IWRITE:
            raise PermissionError("Access is denied")
        unlink(self, missing_ok=missing_ok)

    with patch.object(Path, "unlink", windows_unlink):
        env.file(item)

    assert env.queue() == []


def test_review_queue_is_empty_while_the_network_drive_is_offline(tmp_path: Path):
    """Windows raises for some network errors when a path is resolved."""
    offline = OSError(1231, "The network location cannot be reached")
    with patch.object(Path, "resolve", side_effect=offline):
        assert get_review_queue(tmp_path / "Offline") == []


@pytest.mark.parametrize("folder", ["Tax", "\u00a0Tax"])
def test_suggested_folder_with_an_invisible_blank_is_used_exactly(env, folder: str):
    """Two folders can differ only in a blank that nobody sees."""
    for name in ("Tax", "\u00a0Tax"):
        (env.docs / name).mkdir()
    env.log(
        _create_dummy_pdf(env.review_dir / "260901_Letter.pdf"), suggested_folder=folder
    )
    (item,) = env.queue()
    assert item.suggested_folder == folder

    dest = env.file(item, item.suggested_folder)
    assert dest.parent.name == folder
    assert env.rows()[-1]["destination_folder"] == folder


def test_filing_is_refused_in_dry_run_mode(env):
    pdf = _create_dummy_pdf(env.review_dir / "260901_Letter.pdf")
    before = pdf.read_bytes()
    env.config = env.config.model_copy(update={"dry_run": True})
    (item,) = env.queue()

    with pytest.raises(ValueError, match="Dry-Run Mode is on. No files were changed"):
        env.file(item, "Health")

    assert pdf.read_bytes() == before
    assert not (env.docs / "Health").exists()
    assert env.rows() == []


def test_finished_filing_is_recorded_although_the_filed_pdf_cannot_be_read(env):
    """A virus scanner opens a new file at the very moment it appears."""
    _create_dummy_pdf(env.review_dir / "260901_Letter.pdf")
    (item,) = env.queue()
    real_digest = compute_file_sha256

    def refuse_filed(path, *args):
        if path.parent == env.docs / "Health":
            raise PermissionError("in use by another program")
        return real_digest(path, *args)

    with patch("scansort.pipeline.review.compute_file_sha256", refuse_filed):
        dest = env.file(item)

    (row,) = env.rows()
    assert row["destination_path"] == str(dest)
    assert row["filed_sha256"] == _digest(dest)


def test_no_working_copy_stays_when_an_image_cannot_be_filed(
    env, sample_jpeg_bytes: bytes
):
    image = env.review_dir / "payslip.jpg"
    image.write_bytes(sample_jpeg_bytes)
    (env.docs / "Work").write_text("a file, not a folder")
    (item,) = env.queue()

    with pytest.raises(OSError):
        env.file(item, "Work/Payslips")

    assert list((env.app_dir / "tmp").iterdir()) == []
    assert image.read_bytes() == sample_jpeg_bytes


def test_image_with_a_very_long_name_is_filed_as_pdf(env, sample_jpeg_bytes: bytes):
    image = env.review_dir / ("x" * 120 + ".jpg")
    image.write_bytes(sample_jpeg_bytes)
    (item,) = env.queue()
    staged: list[str] = []

    def convert(source, output_path):
        staged.append(output_path.name)
        return convert_to_pdf(source, output_path=output_path)

    with patch("scansort.pipeline.review.convert_to_pdf", convert):
        assert env.file(item).suffix == ".pdf"
    assert len(staged[0]) <= 60


def test_filing_never_overwrites_a_file_that_appears_meanwhile(env):
    """Another computer files into the same shared folder and has no common lock."""
    _create_dummy_pdf(env.review_dir / "260901_Letter.pdf")
    (item,) = env.queue()
    other = env.docs / "Health" / "260901_Letter.pdf"

    def other_computer_files(**_kwargs):
        other.parent.mkdir()
        other.write_bytes(b"document of the other computer")

    with patch(
        "scansort.pipeline.review.process_pdf_metadata_and_rotation",
        side_effect=other_computer_files,
    ):
        dest = env.file(item)

    assert dest.name == "260901_Letter_1.pdf"
    assert other.read_bytes() == b"document of the other computer"


@pytest.mark.parametrize("second_document", ["dismissed", "failed", "undone"])
def test_undone_document_keeps_its_own_context_when_its_old_path_was_reused(
    env, tmp_path: Path, second_document: str
):
    path = env.review_dir / "260901_Letter.pdf"
    digests = {}
    for title, folder in (("Dentist invoice", "Health"), ("Car insurance", "Cars")):
        digests[title] = _digest(_create_dummy_pdf(path, title))
        env.log(
            path,
            original_path=str(tmp_path / "Inbox" / f"{title}.pdf"),
            sha256=digests[title],
            summary=title,
            suggested_folder=folder,
        )
        if title == "Dentist invoice":
            env.file(env.queue()[0], "Work")
    if second_document == "failed":
        env.log(path, status="FAILED", sha256="UNKNOWN", summary="Failed processing")
    if second_document != "undone":
        env.dismiss(env.queue()[0])
    else:
        assert env.undo().parent == tmp_path / "Inbox"

    assert env.undo() == path

    (item,) = env.queue()
    assert (item.summary, item.suggested_folder, item.sha256) == (
        "Dentist invoice",
        "Health",
        digests["Dentist invoice"],
    )


def test_undone_document_does_not_change_the_context_of_one_that_has_its_old_path(env):
    path = env.review_dir / "scan.pdf"
    _create_dummy_pdf(path, "one")
    env.log(path, status="FAILED", sha256="UNKNOWN", summary="First error")
    env.file(env.queue()[0], "Work")
    _create_dummy_pdf(path, "two")
    env.log(path, status="FAILED", sha256="UNKNOWN", summary="Second error")

    assert env.undo() == env.review_dir / "scan_1.pdf"

    assert {item.filename: item.summary for item in env.queue()} == {
        "scan.pdf": "Second error",
        "scan_1.pdf": "First error",
    }


def test_undone_document_keeps_the_confidence_and_the_reasons(env):
    """The filing row does not repeat them; the older row of the path has them."""
    path = _create_dummy_pdf(env.review_dir / "260901_Letter.pdf")
    env.log(path, sha256=_digest(path), confidence=0.4, folder_reasoning="No logo")
    env.file(env.queue()[0], "Work")

    assert env.undo() == path

    (item,) = env.queue()
    assert (item.confidence, item.folder_reasoning) == (0.4, "No logo")


@pytest.mark.parametrize("case", ["pdf", "image", "name reused", "name taken"])
def test_undone_failed_scan_is_still_a_failed_one(env, sample_jpeg_bytes, case):
    """Its title is the name of the scan file and must not become a keyword hint."""
    failed = {"status": "FAILED", "sha256": "UNKNOWN", "summary": "Failed processing"}
    is_image = case in ("image", "name reused")
    path = env.review_dir / ("scan0042.jpg" if is_image else "scan0042.pdf")
    if case == "name reused":  # an earlier scan with the same name went the same way
        path.write_bytes(sample_jpeg_bytes + b"earlier")
        env.log(path, **failed)
        env.file(env.queue()[0], "Work")
        env.undo()
        env.file(env.queue()[0], "Work")
    if is_image:
        path.write_bytes(sample_jpeg_bytes)
    else:
        _create_dummy_pdf(path)
    digest = _digest(path)
    env.log(path, **failed)
    env.file(env.queue()[0], "Work")
    if case == "name taken":
        env.log(_create_dummy_pdf(path, "another"), **failed)

    restored = env.undo()

    (item,) = [i for i in env.queue() if i.file_path == restored]
    # The filing has rewritten the PDF, so only the history still knows the digest.
    assert (item.status, item.sha256) == ("FAILED", digest)
    assert default_hint(item.description, item.summary, status=item.status) == ""


@pytest.mark.parametrize("known_content", [False, True])
def test_filing_a_link_files_a_copy_and_removes_only_the_link(env, known_content: bool):
    """A PDF that the metadata step cannot rewrite is still the link at the move."""
    original = env.docs / "Contracts" / "lease.pdf"
    original.parent.mkdir()
    original.write_bytes(b"%PDF-1.4 damaged")
    if known_content:
        filed = env.docs / "Contracts" / "260801_Lease.pdf"
        filed.write_bytes(original.read_bytes())
        env.log(filed, sha256=_digest(filed))
    link = env.review_dir / "260901_Lease.pdf"
    try:
        link.symlink_to(Path("..") / "Contracts" / "lease.pdf")
    except OSError:
        pytest.skip("symlink creation not permitted on this platform")
    (item,) = env.queue()

    dest = env.file(item, "Archive/Leases", on_duplicate=lambda _row: False)

    folder = "_Review_Needed/Duplicates" if known_content else "Archive/Leases"
    assert dest.parent == env.docs / folder
    assert not dest.is_symlink()
    assert dest.read_bytes() == original.read_bytes()
    assert not link.is_symlink()


def test_write_protected_scan_can_be_dismissed(env):
    pdf = _create_dummy_pdf(env.review_dir / "junk.pdf")
    pdf.chmod(stat.S_IREAD)
    (item,) = env.queue()
    unlink = Path.unlink

    def windows_unlink(self, missing_ok=False):
        if self.exists() and not self.stat().st_mode & stat.S_IWRITE:
            raise PermissionError("Access is denied")
        unlink(self, missing_ok=missing_ok)

    with patch.object(Path, "unlink", windows_unlink):
        env.dismiss(item)

    assert not pdf.exists()
    assert [row["status"] for row in env.rows()] == ["DISMISSED"]


def test_filing_into_a_folder_that_is_never_listed_does_not_scan_documents(env):
    deep = "A/B/C/D/E"
    assert env.config.max_folder_depth < 5
    (env.docs / deep).mkdir(parents=True)
    _create_dummy_pdf(env.review_dir / "scan.pdf")
    (item,) = env.queue()

    with patch("scansort.pipeline.review.FolderMapper") as mapper:
        env.file(item, deep)

    mapper.assert_not_called()


@pytest.mark.parametrize("protection", ["none", "restricted", "restricted and signed"])
def test_filing_tells_when_it_removes_copy_and_print_restrictions(
    env, caplog, protection: str
):
    source = env.review_dir / "260901_Statement.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    if protection != "none":
        writer.encrypt(user_password="", owner_password="owner")
    writer.write(source)
    if protection == "restricted and signed":
        with source.open("ab") as f:
            f.write(b"\n% /ByteRange [0 1 2 3]\n")
    (item,) = env.queue()

    # The first attempt already rewrites the PDF.
    with (
        patch("scansort.pipeline.review.move_into", side_effect=OSError("disk full")),
        pytest.raises(OSError),
    ):
        env.file(item)
    filed = env.file(item)

    removed = protection == "restricted"
    assert PdfReader(filed).is_encrypted is (protection == "restricted and signed")
    assert item.unlocked is removed
    assert caplog.text.count("Copy and print restrictions removed") == removed
