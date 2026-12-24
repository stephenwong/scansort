"""Unit tests for scansort.pipeline.review module."""

import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PyPdfError

from scansort.core.config import AppConfig
from scansort.core.constants import (
    HISTORY_CSV_NAME,
    HISTORY_JSONL_NAME,
)
from scansort.pipeline.review import (
    ReviewItem,
    dismiss_review_item,
    file_reviewed_item,
    get_review_queue,
)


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
    """Invalid UTF-8 in history.jsonl must degrade to no correlation, not crash."""
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    (review_dir / "doc.pdf").write_bytes(b"%PDF-1.4")
    history = tmp_path / "history.jsonl"
    history.write_bytes(b'{"status": "SUCCESS"}\n\xff\n')

    items = get_review_queue(
        docs_root=docs,
        fallback_folder="_Review_Needed",
        history_path=history,
    )
    assert len(items) == 1
    assert items[0].filename == "doc.pdf"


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
    assert history_jsonl.exists()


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
        patch("scansort.pipeline.review.shutil.move", side_effect=failing_move),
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
        patch("scansort.pipeline.review.shutil.move", side_effect=failing_move),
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
        path_map, name_map = _load_history_index(history)

    assert len(path_map) == 5
    assert len(name_map) == 5
