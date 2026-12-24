"""End-to-End integration tests for ScanSort pipeline."""

import io
import json
import queue
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from google.genai.errors import APIError
from PIL import Image

from scansort.classification.models import DocumentClassification
from scansort.core.config import AppConfig
from scansort.core.constants import DEFAULT_GEMINI_MODEL
from scansort.pipeline.coordinator import ScanSortPipeline


def _make_classifier() -> MagicMock:
    """MagicMock classifier carrying the real attribute contract the pipeline reads."""
    classifier = MagicMock()
    classifier.model = DEFAULT_GEMINI_MODEL
    classifier._client = None
    return classifier


@pytest.fixture(autouse=True)
def _silence_real_toasts():
    """Never construct the real WinRT toast backend during pipeline tests."""
    with patch("scansort.platform.notifications.show_toast", return_value=True):
        yield


@pytest.fixture(autouse=True)
def _fast_file_stability():
    """Bypass 1.0s scanner quiescence window during coordinator tests."""
    with patch(
        "scansort.pipeline.coordinator.wait_for_file_stability", return_value=True
    ):
        yield


def _create_sample_scan(path: Path):
    img = Image.new("RGB", (200, 200), color="white")
    img.save(path, format="JPEG")


def test_pipeline_e2e_successful_flow(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    (docs_root / "Utilities" / "Electricity").mkdir(parents=True)

    log_dir = tmp_path / "appdata"
    cfg = AppConfig(
        watch_folder=inbox,
        documents_root=docs_root,
        dry_run=False,
    )

    # Mock classifier
    mock_classifier = _make_classifier()
    mock_classifier.classify_document.return_value = DocumentClassification(
        document_date="260901",
        description="Origin_Energy_Bill",
        target_folder="Utilities/Electricity",
        confidence=0.95,
        orientation_correction=90,
        document_type="Invoice",
        summary="Quarterly electricity bill",
    )

    pipeline = ScanSortPipeline(config=cfg, app_dir=log_dir, classifier=mock_classifier)

    # Drop scanned file
    scan_file = inbox / "scan001.jpg"
    _create_sample_scan(scan_file)

    dest_file = pipeline.process_file(scan_file)

    assert dest_file is not None
    assert dest_file.exists()
    assert dest_file.name == "260901_Origin_Energy_Bill.pdf"
    assert dest_file.parent == docs_root / "Utilities" / "Electricity"
    assert not scan_file.exists()

    # Verify audit log
    history_file = log_dir / "history.jsonl"
    assert history_file.exists()
    records = [
        json.loads(line)
        for line in history_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(records) == 1
    assert records[0]["status"] == "SUCCESS"
    assert records[0]["new_filename"] == "260901_Origin_Energy_Bill.pdf"


def test_pipeline_e2e_duplicate_detection(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    (docs_root / "Utilities").mkdir(parents=True)

    log_dir = tmp_path / "appdata"
    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root)

    mock_classifier = _make_classifier()
    mock_classifier.classify_document.return_value = DocumentClassification(
        document_date="260901",
        description="Electricity_Bill",
        target_folder="Utilities",
        confidence=0.95,
    )

    pipeline = ScanSortPipeline(config=cfg, app_dir=log_dir, classifier=mock_classifier)

    # Process first time
    scan1 = inbox / "scan001.jpg"
    _create_sample_scan(scan1)
    pipeline.process_file(scan1)

    # Process same content second time (simulating duplicate scan)
    scan2 = inbox / "scan002.jpg"
    _create_sample_scan(scan2)
    duplicate_dest = pipeline.process_file(scan2)

    assert duplicate_dest is not None
    assert "_Review_Needed/Duplicates" in str(duplicate_dest).replace("\\", "/")
    assert duplicate_dest.exists()

    # Verify second record logged as DUPLICATE
    history_file = log_dir / "history.jsonl"
    records = [
        json.loads(line)
        for line in history_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(records) == 2
    assert records[1]["status"] == "DUPLICATE"


def test_pipeline_e2e_dry_run_mode(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    (docs_root / "Taxes").mkdir(parents=True)

    log_dir = tmp_path / "appdata"
    cfg = AppConfig(
        watch_folder=inbox,
        documents_root=docs_root,
        dry_run=True,
    )

    mock_classifier = _make_classifier()
    mock_classifier.classify_document.return_value = DocumentClassification(
        document_date="260901",
        description="ATO_Notice",
        target_folder="Taxes",
        confidence=0.98,
    )

    pipeline = ScanSortPipeline(config=cfg, app_dir=log_dir, classifier=mock_classifier)

    scan_file = inbox / "scan_tax.jpg"
    _create_sample_scan(scan_file)
    original_bytes = scan_file.read_bytes()

    simulated_dest = pipeline.process_file(scan_file)
    assert simulated_dest is not None

    # In dry-run mode, source file should remain untouched!
    assert scan_file.exists()
    assert scan_file.read_bytes() == original_bytes
    # And target file should NOT exist on disk
    assert not (docs_root / "Taxes" / "260901_ATO_Notice.pdf").exists()


def test_pipeline_missing_file_returns_none(tmp_path: Path):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    pipeline = ScanSortPipeline(config=cfg, app_dir=tmp_path / "appdata")
    assert pipeline.process_file(tmp_path / "missing.pdf") is None


def test_pipeline_unstable_file_returns_none(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    unstable_file = inbox / "unstable.pdf"
    unstable_file.touch()

    cfg = AppConfig(watch_folder=inbox, documents_root=tmp_path / "Docs")
    pipeline = ScanSortPipeline(config=cfg, app_dir=tmp_path / "appdata")

    with patch(
        "scansort.pipeline.coordinator.wait_for_file_stability", return_value=False
    ):
        assert pipeline.process_file(unstable_file) is None


def test_pipeline_conversion_error_returns_none(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    corrupt_file = inbox / "corrupt.jpg"
    corrupt_file.write_bytes(b"bad data")

    cfg = AppConfig(watch_folder=inbox, documents_root=tmp_path / "Docs")
    pipeline = ScanSortPipeline(config=cfg, app_dir=tmp_path / "appdata")

    with patch(
        "scansort.pipeline.coordinator.convert_to_pdf",
        side_effect=ValueError("Corrupted image"),
    ):
        assert pipeline.process_file(corrupt_file) is None


def test_staging_failure_routes_scan_to_review(tmp_path: Path):
    """F01: a staging failure must route to _Review_Needed with a FAILED record."""
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    corrupt_file = inbox / "corrupt.jpg"
    corrupt_file.write_bytes(b"bad data")
    docs_root = tmp_path / "Docs"

    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root)
    pipeline = ScanSortPipeline(config=cfg, app_dir=tmp_path / "appdata")

    with patch(
        "scansort.pipeline.coordinator.convert_to_pdf",
        side_effect=ValueError("Corrupted image"),
    ):
        assert pipeline.process_file(corrupt_file) is None

    review_dir = docs_root / cfg.fallback_folder
    moved = list(review_dir.glob("corrupt*.jpg"))
    assert moved, "staging-failed scan was never routed to the review folder"
    assert not corrupt_file.exists()
    records = [
        json.loads(line)
        for line in (pipeline.app_dir / "history.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert records[-1]["status"] == "FAILED"


def test_pipeline_uses_entry_config_snapshot_during_hot_reload(tmp_path: Path):
    """F02: a config swap mid-scan must not redirect/desync an in-flight filing."""
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_a = tmp_path / "DocsA"
    (docs_a / "Health").mkdir(parents=True)
    docs_b = tmp_path / "DocsB"
    (docs_b / "Health").mkdir(parents=True)

    cfg_a = AppConfig(watch_folder=inbox, documents_root=docs_a)
    cfg_b = AppConfig(watch_folder=inbox, documents_root=docs_b)

    mock_classifier = _make_classifier()

    def _classify_then_reload(*_args, **_kwargs) -> DocumentClassification:
        pipeline.update_config(cfg_b)
        return DocumentClassification(
            document_date="260901",
            description="Snapshot_Doc",
            target_folder="Health",
            confidence=0.95,
        )

    mock_classifier.classify_document.side_effect = _classify_then_reload
    pipeline = ScanSortPipeline(
        config=cfg_a, app_dir=tmp_path / "appdata", classifier=mock_classifier
    )

    scan_file = inbox / "doc.jpg"
    _create_sample_scan(scan_file)

    dest = pipeline.process_file(scan_file)
    assert dest is not None
    assert dest.parent == docs_a / "Health"
    records = [
        json.loads(line)
        for line in (pipeline.app_dir / "history.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert records[-1]["status"] == "SUCCESS"


def test_duplicate_route_uses_entry_config_snapshot_during_hot_reload(tmp_path: Path):
    """F02: the duplicate branch must also honor the entry config snapshot."""
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_a = tmp_path / "DocsA"
    docs_a.mkdir()
    docs_b = tmp_path / "DocsB"
    docs_b.mkdir()
    cfg_a = AppConfig(watch_folder=inbox, documents_root=docs_a)
    cfg_b = AppConfig(watch_folder=inbox, documents_root=docs_b)

    pipeline = ScanSortPipeline(
        config=cfg_a, app_dir=tmp_path / "appdata", classifier=_make_classifier()
    )
    scan_file = inbox / "dup.pdf"
    scan_file.write_bytes(b"%PDF-1.4 duplicate")

    def fake_check_duplicate(*_args, **_kwargs):
        pipeline.update_config(cfg_b)
        return {"new_filename": "260101_Previous.pdf"}

    with patch(
        "scansort.pipeline.coordinator.check_duplicate",
        side_effect=fake_check_duplicate,
    ):
        dest = pipeline.process_file(scan_file)

    assert dest is not None
    assert dest.is_relative_to(docs_a)
    assert not dest.is_relative_to(docs_b)


def test_success_audit_written_inside_operations_lock(tmp_path: Path, monkeypatch):
    """F76: the SUCCESS audit record must be committed while the lock is held."""
    from contextlib import contextmanager

    import scansort.pipeline.coordinator as coordinator_module
    from scansort.core.fs import interprocess_file_lock

    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    (docs_root / "Utilities").mkdir(parents=True)

    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root)
    mock_classifier = _make_classifier()
    mock_classifier.classify_document.return_value = DocumentClassification(
        document_date="260901",
        description="Lock_Audit_Doc",
        target_folder="Utilities",
        confidence=0.95,
    )
    pipeline = ScanSortPipeline(
        config=cfg, app_dir=tmp_path / "appdata", classifier=mock_classifier
    )

    inside = {"value": False}

    @contextmanager
    def _tracking_lock(path):
        inside["value"] = True
        try:
            with interprocess_file_lock(path):
                yield
        finally:
            inside["value"] = False

    monkeypatch.setattr(coordinator_module, "interprocess_file_lock", _tracking_lock)

    success_inside: list[bool] = []
    real_log = pipeline.audit_logger.log_scan

    def _tracking_log(entry):
        if entry.get("status") == "SUCCESS":
            success_inside.append(inside["value"])
        return real_log(entry)

    monkeypatch.setattr(pipeline.audit_logger, "log_scan", _tracking_log)

    scan_file = inbox / "doc.jpg"
    _create_sample_scan(scan_file)
    pipeline.process_file(scan_file)

    assert success_inside == [True]


def test_pipeline_run_worker_delegates(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs = tmp_path / "Docs"
    docs.mkdir()

    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    pipeline = ScanSortPipeline(config=cfg, app_dir=tmp_path / "appdata")

    file_queue = queue.Queue()
    stop_event = threading.Event()

    with patch("scansort.pipeline.coordinator.run_pipeline_worker") as mock_worker:
        pipeline.run_worker(file_queue, stop_event)
        mock_worker.assert_called_once_with(
            pipeline.process_file, file_queue, stop_event
        )


def test_coordinator_handles_api_error_and_routes_to_review(tmp_path: Path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    docs = tmp_path / "docs"
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    mock_classifier = _make_classifier()
    mock_classifier.classify_document.side_effect = APIError(
        429, {"error": {"message": "Quota exceeded"}}
    )
    pipeline = ScanSortPipeline(
        config=cfg, app_dir=tmp_path / "app", classifier=mock_classifier
    )
    scan_file = inbox / "scan.jpg"
    _create_sample_scan(scan_file)

    dest = pipeline.process_file(scan_file)
    assert dest is None
    assert (docs / "_Review_Needed" / "scan.jpg").exists()


def test_intermediate_pdf_in_temp_dir(tmp_path: Path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    docs = tmp_path / "docs"
    docs.mkdir()
    app_dir = tmp_path / "app"

    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    pipeline = ScanSortPipeline(config=cfg, app_dir=app_dir)

    img_file = inbox / "scan.jpg"
    _create_sample_scan(img_file)

    mock_classification = DocumentClassification(
        document_date="260901",
        description="Test",
        target_folder="_Review_Needed",
        confidence=0.9,
    )
    pipeline.classifier.classify_document = MagicMock(return_value=mock_classification)

    filed = pipeline.process_file(img_file)
    assert filed is not None
    # Verify no .pdf was left in the inbox directory
    assert list(inbox.glob("*.pdf")) == []


def test_native_pdf_staged_in_temp_and_cleaned_up_on_error(tmp_path: Path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    docs = tmp_path / "docs"
    docs.mkdir()
    app_dir = tmp_path / "app"

    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    pipeline = ScanSortPipeline(config=cfg, app_dir=app_dir)

    pdf_file = inbox / "native_scan.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 sample content")

    # Simulate classifier failing
    pipeline.classifier.classify_document = MagicMock(
        side_effect=RuntimeError("OCR failure")
    )

    result = pipeline.process_file(pdf_file)
    assert result is None
    # Failed scans are routed to the review folder with a FAILED audit record.
    assert not pdf_file.exists()
    review_dir = docs / "_Review_Needed"
    assert (review_dir / "native_scan.pdf").exists()
    history_lines = pipeline.audit_logger.jsonl_path.read_text().splitlines()
    assert any("FAILED" in line for line in history_lines)
    # And tmp_dir must be cleaned up (no leaked temporary PDFs)
    assert list(pipeline.tmp_dir.glob("*.pdf")) == []


def test_dry_run_duplicate_does_not_mutate_disk_or_history(tmp_path: Path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    docs = tmp_path / "docs"
    docs.mkdir()
    app_dir = tmp_path / "app"

    cfg = AppConfig(watch_folder=inbox, documents_root=docs, dry_run=True)
    pipeline = ScanSortPipeline(config=cfg, app_dir=app_dir)

    # Pre-record a scan in history
    h = "hash12345678"
    pipeline.audit_logger.log_scan(
        {
            "sha256": h,
            "status": "SUCCESS",
            "new_filename": "prior.pdf",
        }
    )
    initial_history_lines = len(
        pipeline.audit_logger.jsonl_path.read_text().splitlines()
    )

    scan_file = inbox / "dup.pdf"
    scan_file.write_bytes(b"%PDF-1.4 duplicate")

    with patch("scansort.pipeline.coordinator.compute_file_sha256", return_value=h):
        dup_result = pipeline.process_file(scan_file)

    assert dup_result is not None
    # In dry run, file must NOT be moved
    assert scan_file.exists()
    # Duplicates directory must NOT be created on disk
    dup_dir = docs / "_Review_Needed" / "Duplicates"
    assert not dup_dir.exists()
    # History must NOT have a DUPLICATE record logged
    current_history_lines = len(
        pipeline.audit_logger.jsonl_path.read_text().splitlines()
    )
    assert current_history_lines == initial_history_lines


def test_duplicate_routing_blocks_path_traversal(tmp_path: Path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    docs = tmp_path / "docs"
    docs.mkdir()
    app_dir = tmp_path / "app"

    cfg = AppConfig(
        watch_folder=inbox,
        documents_root=docs,
        dry_run=False,
    )
    object.__setattr__(cfg, "fallback_folder", "../../Escaped_Fallback")
    pipeline = ScanSortPipeline(config=cfg, app_dir=app_dir)

    h = "hash999"
    pipeline.audit_logger.log_scan(
        {"sha256": h, "status": "SUCCESS", "new_filename": "first.pdf"}
    )

    scan_file = inbox / "dup.pdf"
    scan_file.write_bytes(b"%PDF-1.4 duplicate")

    with patch("scansort.pipeline.coordinator.compute_file_sha256", return_value=h):
        result = pipeline.process_file(scan_file)

    assert result is not None
    assert result.resolve().is_relative_to(docs.resolve())
    assert "_Review_Needed" in str(result)


def test_source_unlink_error_does_not_abort_audit_logging(tmp_path: Path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    docs = tmp_path / "docs"
    docs.mkdir()
    app_dir = tmp_path / "app"

    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    pipeline = ScanSortPipeline(config=cfg, app_dir=app_dir)

    scan_file = inbox / "scan.jpg"
    _create_sample_scan(scan_file)

    pipeline.classifier.classify_document = MagicMock(
        return_value=DocumentClassification(
            document_date="260901",
            description="Doc",
            target_folder="_Review_Needed",
            confidence=0.9,
        )
    )

    # Mock Path.unlink to raise OSError when unlinking the source scan_file
    orig_unlink = Path.unlink

    def mock_unlink(self, *args, **kwargs):
        if self.name == scan_file.name:
            raise OSError("File locked by scanner driver")
        return orig_unlink(self, *args, **kwargs)

    with patch.object(Path, "unlink", mock_unlink):
        dest = pipeline.process_file(scan_file)

    assert dest is not None
    assert dest.exists()
    # Audit log must still be recorded despite unlink error
    history_lines = pipeline.audit_logger.jsonl_path.read_text().splitlines()
    assert any("SUCCESS" in line for line in history_lines)


def test_process_file_waits_for_bursty_writer_to_finish(tmp_path: Path):
    """A writer pausing between bursts must not be dispatched mid-write."""
    from scansort.pipeline.stabilizer import (
        wait_for_file_stability as real_wait_for_file_stability,
    )

    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    (docs_root / "Utilities").mkdir(parents=True)
    log_dir = tmp_path / "appdata"

    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root)
    pipeline = ScanSortPipeline(config=cfg, app_dir=log_dir)
    pipeline.classifier.classify_document = MagicMock(
        return_value=DocumentClassification(
            document_date="260901",
            description="Bursty_Bill",
            target_folder="Utilities",
            confidence=0.95,
        )
    )

    scan_file = inbox / "bursty.jpg"
    buf = io.BytesIO()
    Image.new("RGB", (100, 100), color="white").save(buf, format="JPEG")
    data = buf.getvalue()
    chunk1_written = threading.Event()
    writer_done = threading.Event()

    def bursty_writer() -> None:
        with open(scan_file, "wb") as f:
            f.write(data[: len(data) // 2])
            f.flush()
            chunk1_written.set()
            time.sleep(0.08)
            f.write(data[len(data) // 2 :])
        writer_done.set()

    writer = threading.Thread(target=bursty_writer, daemon=True)
    writer.start()
    assert chunk1_written.wait(timeout=2.0)

    # Use scaled quiescence window (6 checks * 0.02s = 0.12s window > 0.08s burst pause)
    def fast_burst_stability(path, **kwargs):
        return real_wait_for_file_stability(
            path, timeout=5.0, poll_interval=0.02, stable_count=6
        )

    with patch(
        "scansort.pipeline.coordinator.wait_for_file_stability",
        side_effect=fast_burst_stability,
    ):
        dest = pipeline.process_file(scan_file)

    assert writer_done.is_set(), "process_file dispatched before the writer finished"
    assert dest is not None
    assert dest.exists()
    assert not scan_file.exists()


def test_process_file_defers_when_source_changes_during_processing(tmp_path: Path):
    """A source that keeps growing after staging must not be filed."""
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    (docs_root / "Utilities").mkdir(parents=True)
    log_dir = tmp_path / "appdata"

    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root)
    pipeline = ScanSortPipeline(config=cfg, app_dir=log_dir)

    scan_file = inbox / "late_writer.jpg"
    _create_sample_scan(scan_file)
    original_bytes = scan_file.read_bytes()

    def late_writing_classify(staging_pdf: Path, *args):
        with open(scan_file, "ab") as f:
            f.write(b"tail-bytes")
        return (
            DocumentClassification(
                document_date="260901",
                description="Late_Writer",
                target_folder="Utilities",
                confidence=0.95,
            ),
            None,
        )

    pipeline._classify_scan = late_writing_classify  # type: ignore[method-assign]

    dest = pipeline.process_file(scan_file)

    assert dest is None
    assert scan_file.read_bytes() == original_bytes + b"tail-bytes"
    assert not (docs_root / "Utilities" / "260901_Late_Writer.pdf").exists()
    assert not (log_dir / "history.jsonl").exists()


def test_process_file_routes_decompression_bomb_to_review(tmp_path: Path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    docs = tmp_path / "docs"
    docs.mkdir()
    app_dir = tmp_path / "app"

    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    pipeline = ScanSortPipeline(config=cfg, app_dir=app_dir)

    scan_file = inbox / "giant.jpg"
    _create_sample_scan(scan_file)

    with patch("PIL.Image.MAX_IMAGE_PIXELS", 10):
        result = pipeline.process_file(scan_file)

    assert result is None
    assert not scan_file.exists()
    assert (docs / "_Review_Needed" / "giant.jpg").exists()
    history_lines = pipeline.audit_logger.jsonl_path.read_text().splitlines()
    assert any("FAILED" in line for line in history_lines)


def test_process_file_routes_corrupt_pdf_to_review(tmp_path: Path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    docs = tmp_path / "docs"
    docs.mkdir()
    app_dir = tmp_path / "app"

    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    pipeline = ScanSortPipeline(config=cfg, app_dir=app_dir)
    pipeline.classifier.classify_document = MagicMock(
        return_value=DocumentClassification(
            document_date="260901",
            description="Corrupt",
            target_folder="Utilities",
            confidence=0.95,
        )
    )

    scan_file = inbox / "broken.pdf"
    scan_file.write_bytes(b"%PDF-1.4 broken")

    result = pipeline.process_file(scan_file)

    assert result is None
    assert not scan_file.exists()
    assert (docs / "_Review_Needed" / "broken.pdf").exists()
    history_lines = pipeline.audit_logger.jsonl_path.read_text().splitlines()
    assert any("FAILED" in line for line in history_lines)


def test_process_file_handles_hash_error_and_routes_to_review(tmp_path: Path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    docs = tmp_path / "docs"
    docs.mkdir()
    app_dir = tmp_path / "app"

    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    pipeline = ScanSortPipeline(config=cfg, app_dir=app_dir)

    scan_file = inbox / "scan.pdf"
    scan_file.write_bytes(b"%PDF-1.4 data")

    with patch(
        "scansort.pipeline.coordinator.compute_file_sha256",
        side_effect=OSError("I/O error"),
    ):
        result = pipeline.process_file(scan_file)

    assert result is None
    assert not scan_file.exists()
    assert (docs / "_Review_Needed" / "scan.pdf").exists()
    history_lines = pipeline.audit_logger.jsonl_path.read_text().splitlines()
    assert any("FAILED" in line for line in history_lines)


def test_pipeline_filed_toast_fired_with_destination(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    (docs_root / "Utilities" / "Electricity").mkdir(parents=True)

    mock_classifier = _make_classifier()
    mock_classifier.classify_document.return_value = DocumentClassification(
        document_date="260901",
        description="Origin_Energy_Bill",
        target_folder="Utilities/Electricity",
        confidence=0.95,
        orientation_correction=0,
        document_type="Invoice",
        summary="Quarterly electricity bill",
    )
    pipeline = ScanSortPipeline(
        config=AppConfig(watch_folder=inbox, documents_root=docs_root),
        app_dir=tmp_path / "appdata",
        classifier=mock_classifier,
    )
    scan_file = inbox / "scan001.jpg"
    _create_sample_scan(scan_file)

    with patch("scansort.pipeline.coordinator.notify_file_filed") as mock_notify:
        dest = pipeline.process_file(scan_file)
    assert dest is not None
    mock_notify.assert_called_once_with(
        "260901_Origin_Energy_Bill.pdf",
        "Utilities/Electricity",
        folder_path=dest.parent,
        detail=None,
    )


def test_pipeline_failure_toast_when_routed_to_review(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    mock_classifier = _make_classifier()
    mock_classifier.classify_document.side_effect = RuntimeError("rate limited 429")
    pipeline = ScanSortPipeline(
        config=AppConfig(watch_folder=inbox, documents_root=docs_root),
        app_dir=tmp_path / "appdata",
        classifier=mock_classifier,
    )
    scan_file = inbox / "scan001.jpg"
    _create_sample_scan(scan_file)

    with patch("scansort.pipeline.coordinator.notify_filing_failed") as mock_notify:
        result = pipeline.process_file(scan_file)
    assert result is None
    assert not scan_file.exists()
    assert (docs_root / "_Review_Needed" / "scan001.jpg").exists()
    mock_notify.assert_called_once_with(
        "scan001.jpg",
        "_Review_Needed",
        "rate limited 429",
        folder_path=docs_root / "_Review_Needed",
        log_path=pipeline.app_dir / "scansort.log",
    )


def test_pipeline_stranded_toast_when_review_routing_fails(tmp_path: Path, monkeypatch):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    mock_classifier = _make_classifier()
    mock_classifier.classify_document.side_effect = RuntimeError("boom")
    pipeline = ScanSortPipeline(
        config=AppConfig(watch_folder=inbox, documents_root=docs_root),
        app_dir=tmp_path / "appdata",
        classifier=mock_classifier,
    )
    scan_file = inbox / "scan001.jpg"
    _create_sample_scan(scan_file)

    monkeypatch.setattr(
        "scansort.pipeline.coordinator.shutil.move",
        MagicMock(side_effect=OSError("file locked")),
    )
    with patch("scansort.pipeline.coordinator.notify_scan_stranded") as mock_notify:
        result = pipeline.process_file(scan_file)
    assert result is None
    assert scan_file.exists()
    mock_notify.assert_called_once_with(
        "scan001.jpg",
        "_Review_Needed",
        folder_path=inbox,
        log_path=pipeline.app_dir / "scansort.log",
    )


def test_build_audit_entry_with_rich_metadata(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs_root = tmp_path / "Documents"
    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root)
    pipeline = ScanSortPipeline(config=cfg, app_dir=tmp_path / "app")
    pipeline.classifier.model = "gemini-3.5-flash-lite"

    classification = DocumentClassification(
        document_date="260906",
        description="Electric_Bill",
        target_folder="Utilities",
        confidence=0.95,
        document_type="Utility Bill",
        folder_reasoning="Matches Utilities folder hint for power bills",
        routing_rationale="Exact match with discovered taxonomy folder Utilities",
        prompt_tokens=150,
        candidates_tokens=50,
        estimated_cost_usd=0.000045,
    )

    entry = pipeline._build_audit_entry(
        file_hash="abcdef1234567890",
        file_path=inbox / "bill.pdf",
        destination_path=docs_root / "Utilities" / "260906_Electric_Bill.pdf",
        destination_folder="Utilities",
        summary="Power bill for August",
        status="SUCCESS",
        classification=classification,
    )

    assert entry["gemini_model"] == "gemini-3.5-flash-lite"
    assert entry["confidence"] == 0.95
    assert entry["document_type"] == "Utility Bill"
    assert entry["folder_reasoning"] == "Matches Utilities folder hint for power bills"
    assert (
        entry["routing_rationale"]
        == "Exact match with discovered taxonomy folder Utilities"
    )
    assert entry["tokens"] == {"prompt": 150, "candidates": 50, "total": 200}
    assert entry["estimated_cost_usd"] == 0.000045


def test_process_file_vanished_after_stability(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root)
    pipeline = ScanSortPipeline(config=cfg, app_dir=tmp_path / "app")

    scan_file = inbox / "vanish.pdf"
    scan_file.write_bytes(b"%PDF-1.4")

    # Mock stat() on file_path to raise OSError simulating vanishing
    orig_stat = Path.stat

    def mock_stat(self, *args, **kwargs):
        if self.name == "vanish.pdf":
            raise OSError("No such file")
        return orig_stat(self, *args, **kwargs)

    with (
        patch(
            "scansort.pipeline.coordinator.wait_for_file_stability", return_value=True
        ),
        patch.object(Path, "stat", mock_stat),
    ):
        res = pipeline.process_file(scan_file)
        assert res is None


def test_route_failed_to_review_missing_file(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root)
    pipeline = ScanSortPipeline(config=cfg, app_dir=tmp_path / "app")

    missing = inbox / "never_existed.pdf"
    # Calling _route_failed_to_review on a non-existent file should safely no-op
    pipeline._route_failed_to_review(missing, reason="test")
    assert not (docs_root / "_Review_Needed" / "never_existed.pdf").exists()


def test_route_failed_to_review_holds_operations_lock(tmp_path: Path):
    """Resolve-then-move into the shared review tree must hold the cross-process lock."""
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    docs_root.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root)
    pipeline = ScanSortPipeline(config=cfg, app_dir=tmp_path / "app")
    scan = inbox / "scan001.jpg"
    scan.write_bytes(b"image")

    with (
        patch("scansort.pipeline.coordinator.interprocess_file_lock") as fake_lock,
        patch("scansort.pipeline.coordinator.notify_filing_failed"),
    ):
        fake_lock.return_value.__enter__ = MagicMock(return_value=None)
        fake_lock.return_value.__exit__ = MagicMock(return_value=False)
        pipeline._route_failed_to_review(scan, reason="boom")

    fake_lock.assert_called_once_with(pipeline.operations_lock)
    assert (docs_root / "_Review_Needed" / "scan001.jpg").exists()
    assert not scan.exists()


def test_route_failed_to_review_cleans_partial_copy_on_failure(tmp_path: Path):
    """A failed transfer must not strand a partial file in the review folder."""
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    docs_root.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root)
    pipeline = ScanSortPipeline(config=cfg, app_dir=tmp_path / "app")
    scan = inbox / "scan001.jpg"
    scan.write_bytes(b"image")

    def _partial_copy(src, dst, *args, **kwargs):
        Path(dst).write_bytes(b"partial")
        raise OSError("disk full")

    with (
        patch("scansort.pipeline.coordinator.shutil.copy2", side_effect=_partial_copy),
        patch("scansort.pipeline.coordinator.notify_filing_failed"),
        patch("scansort.pipeline.coordinator.notify_scan_stranded"),
    ):
        pipeline._route_failed_to_review(scan, reason="boom", preserve_source=True)

    review_dir = docs_root / "_Review_Needed"
    assert list(review_dir.glob("scan001*")) == []
    assert scan.exists()


def test_pipeline_records_resolved_destination_folder_when_redirected(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    docs_root.mkdir()
    app_dir = tmp_path / "app"
    app_dir.mkdir()

    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root)
    mock_classifier = _make_classifier()
    # Model returns path traversal folder attempt
    mock_classifier.classify_document.return_value = DocumentClassification(
        document_date="260906",
        description="Escape_Attempt",
        target_folder="../../OutsideDocs",
        confidence=0.9,
        orientation_correction=0,
        document_type="Other",
        summary="Traversal test",
    )

    pipeline = ScanSortPipeline(config=cfg, app_dir=app_dir, classifier=mock_classifier)
    scan_file = inbox / "sample.jpg"
    _create_sample_scan(scan_file)

    dest = pipeline.process_file(scan_file)
    assert dest is not None
    assert dest.parent == docs_root / "_Review_Needed"

    # Verify audit log records _Review_Needed rather than the raw traversal string
    history_file = app_dir / "history.jsonl"
    assert history_file.exists()
    record = json.loads(
        history_file.read_text(encoding="utf-8").strip().splitlines()[-1]
    )
    assert record["destination_folder"] == "_Review_Needed"
    assert "../../OutsideDocs" not in record["destination_folder"]


def test_pipeline_update_config(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs_root1 = tmp_path / "Docs1"
    docs_root2 = tmp_path / "Docs2"
    inbox.mkdir()
    docs_root1.mkdir()
    docs_root2.mkdir()

    cfg1 = AppConfig(
        watch_folder=inbox,
        documents_root=docs_root1,
        gemini_model="gemini-3.1-flash-lite",
        fallback_folder="_Review_Needed",
    )
    pipeline = ScanSortPipeline(config=cfg1, app_dir=tmp_path / "appdata")

    assert pipeline.folder_mapper.docs_root == docs_root1
    assert pipeline.classifier.model == "gemini-3.1-flash-lite"

    cfg2 = AppConfig(
        watch_folder=inbox,
        documents_root=docs_root2,
        gemini_model="gemini-3.5-flash-lite",
        fallback_folder="Custom_Review",
        mirror_log_to_documents=True,
    )
    pipeline.update_config(cfg2)

    assert pipeline.config == cfg2
    assert pipeline.folder_mapper.docs_root == docs_root2
    assert pipeline.folder_mapper.fallback_folder == "Custom_Review"
    assert pipeline.classifier.model == "gemini-3.5-flash-lite"
    assert pipeline.audit_logger.mirror_csv_path == cfg2.mirror_csv_path
    assert pipeline.audit_logger.mirror_csv_path is not None


def test_pipeline_preserve_source_successful_filing(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    (docs_root / "Taxes").mkdir(parents=True)

    log_dir = tmp_path / "appdata"
    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root)

    mock_classifier = _make_classifier()
    mock_classifier.classify_document.return_value = DocumentClassification(
        document_date="260415",
        description="Tax_Return",
        target_folder="Taxes",
        confidence=0.98,
        orientation_correction=0,
        document_type="Tax_Form",
        summary="Annual tax return",
    )

    pipeline = ScanSortPipeline(config=cfg, app_dir=log_dir, classifier=mock_classifier)
    scan_file = inbox / "w2.jpg"
    _create_sample_scan(scan_file)

    dest_file = pipeline.process_file(scan_file, preserve_source=True)

    assert dest_file is not None
    assert dest_file.exists()
    assert dest_file.name == "260415_Tax_Return.pdf"
    # Source file MUST be preserved!
    assert scan_file.exists()


def test_pipeline_preserve_source_duplicate(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    (docs_root / "Finance").mkdir(parents=True)

    log_dir = tmp_path / "appdata"
    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root)

    mock_classifier = _make_classifier()
    mock_classifier.classify_document.return_value = DocumentClassification(
        document_date="260101",
        description="Receipt",
        target_folder="Finance",
        confidence=0.95,
        orientation_correction=0,
        document_type="Receipt",
        summary="Receipt summary",
    )

    pipeline = ScanSortPipeline(config=cfg, app_dir=log_dir, classifier=mock_classifier)
    scan_file = inbox / "receipt.jpg"
    _create_sample_scan(scan_file)

    # First filing (move)
    first_dest = pipeline.process_file(scan_file, preserve_source=False)
    assert first_dest is not None
    assert not scan_file.exists()

    # Re-create same file
    _create_sample_scan(scan_file)

    # Second filing with preserve_source=True (duplicate)
    dup_dest = pipeline.process_file(scan_file, preserve_source=True)
    assert dup_dest is not None
    assert "Duplicates" in str(dup_dest)
    assert dup_dest.exists()
    # Source file MUST be preserved!
    assert scan_file.exists()


def test_pipeline_preserve_source_failure(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"

    log_dir = tmp_path / "appdata"
    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root)

    mock_classifier = _make_classifier()
    mock_classifier.classify_document.side_effect = APIError(
        500, "Simulated upstream 500 error"
    )

    pipeline = ScanSortPipeline(config=cfg, app_dir=log_dir, classifier=mock_classifier)
    scan_file = inbox / "broken.jpg"
    _create_sample_scan(scan_file)

    dest = pipeline.process_file(scan_file, preserve_source=True)
    assert dest is None
    # Source file MUST be preserved!
    assert scan_file.exists()
    # Failed copy should be in _Review_Needed
    review_dir = docs_root / "_Review_Needed"
    assert (review_dir / "broken.jpg").exists()


def test_duplicate_race_detected_inside_dispatch_lock(tmp_path: Path):
    """A duplicate recorded during classification must be caught at dispatch time."""
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    (docs_root / "Utilities").mkdir(parents=True)
    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root)

    mock_classifier = _make_classifier()
    mock_classifier.classify_document.return_value = DocumentClassification(
        document_date="260901",
        description="Race_Doc",
        target_folder="Utilities",
        confidence=0.95,
    )
    pipeline = ScanSortPipeline(
        config=cfg, app_dir=tmp_path / "appdata", classifier=mock_classifier
    )

    scan = inbox / "scan001.jpg"
    _create_sample_scan(scan)

    winner_record = {"new_filename": "260901_Winner.pdf", "status": "SUCCESS"}
    # First call (pre-classification) sees nothing; the re-check under the
    # dispatch lock observes a record another process just wrote.
    with patch(
        "scansort.pipeline.coordinator.check_duplicate",
        side_effect=[None, winner_record],
    ):
        dest = pipeline.process_file(scan)

    assert dest is not None
    assert "Duplicates" in str(dest)
    assert dest.exists()
    records = [
        json.loads(line)
        for line in (tmp_path / "appdata" / "history.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert records[-1]["status"] == "DUPLICATE"


def test_transfer_file_cleanup_failure_does_not_mask_error(tmp_path: Path):
    """F72: a failing partial-destination cleanup must not hide the move error."""
    docs_root = tmp_path / "Docs"
    docs_root.mkdir()
    cfg = AppConfig(documents_root=docs_root)
    pipeline = ScanSortPipeline(config=cfg, app_dir=tmp_path / "appdata")

    src = tmp_path / "src.pdf"
    src.write_bytes(b"%PDF-1.4")
    dest = tmp_path / "dest.pdf"

    def fake_move(*_args, **_kwargs):
        raise OSError("disk full")

    def fake_unlink(_self, missing_ok=False):  # noqa: ARG001
        raise PermissionError("locked by antivirus")

    with (
        patch("scansort.pipeline.coordinator.shutil.move", side_effect=fake_move),
        patch.object(Path, "unlink", fake_unlink),
        pytest.raises(OSError, match="disk full"),
    ):
        pipeline._transfer_file(src, dest, preserve_source=False)


def _read_history(app_dir: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in (app_dir / "history.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _ocr_test_pipeline(tmp_path: Path, **overrides):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    (docs_root / "Utilities").mkdir(parents=True)
    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root, **overrides)
    mock_classifier = _make_classifier()
    mock_classifier.classify_document.return_value = DocumentClassification(
        document_date="260901",
        description="Ocr_Scan",
        target_folder="Utilities",
        confidence=0.95,
    )
    pipeline = ScanSortPipeline(
        config=cfg, app_dir=tmp_path / "appdata", classifier=mock_classifier
    )
    scan = inbox / "scan001.jpg"
    _create_sample_scan(scan)
    return pipeline, scan


def test_process_file_ocr_enabled_embeds_layer_and_audits(tmp_path: Path):
    pipeline, scan = _ocr_test_pipeline(tmp_path, ocr_enabled=True)
    calls: dict = {}

    def fake_ocr(path, language="eng"):
        calls["path"] = path
        calls["language"] = language
        return path, 91.5

    with (
        patch("scansort.pipeline.coordinator.has_ocr_support", return_value=True),
        patch("scansort.pipeline.coordinator.ocr_pdf_inplace", side_effect=fake_ocr),
    ):
        dest = pipeline.process_file(scan)

    assert dest is not None and dest.exists()
    assert calls["path"].parent == pipeline.tmp_dir
    assert calls["language"] == "eng"
    record = _read_history(tmp_path / "appdata")[-1]
    assert record["status"] == "SUCCESS"
    assert record["ocr_engine"] == "tesseract"
    assert record["ocr_confidence"] == 91.5


def test_process_file_ocr_disabled_skips_ocr(tmp_path: Path):
    pipeline, scan = _ocr_test_pipeline(tmp_path, ocr_enabled=False)
    with (
        patch("scansort.pipeline.coordinator.has_ocr_support", return_value=True),
        patch("scansort.pipeline.coordinator.ocr_pdf_inplace") as fake_ocr,
    ):
        dest = pipeline.process_file(scan)

    assert dest is not None
    fake_ocr.assert_not_called()
    record = _read_history(tmp_path / "appdata")[-1]
    assert "ocr_engine" not in record


def test_process_file_ocr_enabled_but_unavailable_still_files(tmp_path: Path):
    pipeline, scan = _ocr_test_pipeline(tmp_path, ocr_enabled=True)
    with (
        patch("scansort.pipeline.coordinator.has_ocr_support", return_value=False),
        patch("scansort.pipeline.coordinator.ocr_pdf_inplace") as fake_ocr,
    ):
        dest = pipeline.process_file(scan)

    assert dest is not None and dest.exists()
    fake_ocr.assert_not_called()
    record = _read_history(tmp_path / "appdata")[-1]
    assert record["status"] == "SUCCESS"
    assert "ocr_engine" not in record


def test_process_file_ocr_failure_routes_to_review(tmp_path: Path):
    from scansort.document.ocr import OcrError

    pipeline, scan = _ocr_test_pipeline(tmp_path, ocr_enabled=True)
    with (
        patch("scansort.pipeline.coordinator.has_ocr_support", return_value=True),
        patch(
            "scansort.pipeline.coordinator.ocr_pdf_inplace",
            side_effect=OcrError("boom"),
        ),
    ):
        dest = pipeline.process_file(scan)

    assert dest is None
    assert not scan.exists()
    record = _read_history(tmp_path / "appdata")[-1]
    assert record["status"] == "FAILED"
    assert record["summary"] == "Failed processing; routed to review folder."


def test_process_file_blank_scan_skips_gemini_at_zero_cost(tmp_path: Path):
    import img2pdf

    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    (docs_root / "Utilities").mkdir(parents=True)
    app_dir = tmp_path / "appdata"

    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root, dry_run=False)
    mock_classifier = _make_classifier()
    pipeline = ScanSortPipeline(config=cfg, app_dir=app_dir, classifier=mock_classifier)

    # Full scanner-sized white image (600x800) wrapped as PDF
    buf = io.BytesIO()
    Image.new("RGB", (600, 800), color="white").save(buf, format="JPEG")
    blank_pdf = inbox / "blank_sheet.pdf"
    blank_pdf.write_bytes(img2pdf.convert(buf.getvalue()))

    dest = pipeline.process_file(blank_pdf)

    mock_classifier.classify_document.assert_not_called()
    assert dest is not None and dest.exists()
    assert dest.parent == docs_root / "_Review_Needed" / "Blank_Scans"
    history = json.loads(
        (app_dir / "history.jsonl").read_text(encoding="utf-8").splitlines()[-1]
    )
    assert history["status"] == "SUCCESS"
    assert history["document_type"] == "Blank"
    assert history["estimated_cost_usd"] == 0.0
    assert history["destination_folder"] == "_Review_Needed/Blank_Scans"


def test_process_file_multipage_pdf_archives_all_pages(tmp_path: Path):
    import img2pdf
    from PIL import ImageDraw
    from pypdf import PdfReader

    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    (docs_root / "Utilities").mkdir(parents=True)
    app_dir = tmp_path / "appdata"

    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root, dry_run=False)
    mock_classifier = _make_classifier()
    mock_classifier.classify_document.return_value = DocumentClassification(
        document_date="260901",
        description="Multi_Page_Contract",
        target_folder="Utilities",
        confidence=0.95,
        orientation_correction=0,
        document_type="Other",
        summary="Six page utility contract",
    )
    pipeline = ScanSortPipeline(config=cfg, app_dir=app_dir, classifier=mock_classifier)

    imgs = []
    for _ in range(6):
        img = Image.new("RGB", (500, 650), color="white")
        ImageDraw.Draw(img).rectangle([50, 50, 250, 120], fill="black")
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        imgs.append(buf.getvalue())
    scan = inbox / "six_pages.pdf"
    scan.write_bytes(img2pdf.convert(imgs))

    dest = pipeline.process_file(scan)
    assert dest is not None and dest.exists()
    assert len(PdfReader(io.BytesIO(dest.read_bytes())).pages) == 6


def test_process_file_reuses_single_parsed_pdf_across_stages(tmp_path: Path):
    """Read-only process_file stages share a single PdfReader instead of re-parsing."""
    from pypdf import PdfReader as RealPdfReader

    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    (docs_root / "Utilities").mkdir(parents=True)
    app_dir = tmp_path / "appdata"

    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root, dry_run=False)
    mock_classifier = _make_classifier()
    mock_classifier.classify_document.return_value = DocumentClassification(
        document_date="260901",
        description="Electric_Bill",
        target_folder="Utilities",
        confidence=0.95,
        orientation_correction=0,
        document_type="Invoice",
        summary="Monthly electricity invoice",
    )
    pipeline = ScanSortPipeline(config=cfg, app_dir=app_dir, classifier=mock_classifier)

    # Create a real non-blank PDF with text so memory retrieval + blank check inspect it.
    from pypdf import PdfWriter

    from scansort.document.ocr import _append_text_layer

    writer = PdfWriter()
    page = writer.add_blank_page(width=612.0, height=792.0)
    _append_text_layer(
        writer,
        page,
        [(50, 50, 200, 20, "Monthly electricity invoice account balance due")],
        (612, 792),
    )
    scan = inbox / "bill.pdf"
    with open(scan, "wb") as f:
        writer.write(f)

    parse_count = 0

    def _counting_reader(*args, **kwargs):
        nonlocal parse_count
        parse_count += 1
        return RealPdfReader(*args, **kwargs)

    with (
        patch("scansort.document.preview.PdfReader", side_effect=_counting_reader),
        patch("scansort.classification.memory.PdfReader", side_effect=_counting_reader),
    ):
        dest = pipeline.process_file(scan)

    assert dest is not None and dest.exists()
    assert parse_count <= 1
