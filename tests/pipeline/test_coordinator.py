"""End-to-End integration tests for ScanSort pipeline."""

import contextlib
import errno
import io
import json
import os
import queue
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx2
import pytest
from google.genai.errors import APIError
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NullObject,
)

from scansort.classification.client import GeminiClassifier
from scansort.classification.models import DocumentClassification
from scansort.core.config import AppConfig
from scansort.core.constants import DEFAULT_GEMINI_MODEL
from scansort.core.fs import interprocess_file_lock, move_into
from scansort.document.metadata import process_pdf_metadata_and_rotation
from scansort.document.ocr import OcrError
from scansort.pipeline.coordinator import ScanSortPipeline
from scansort.pipeline.hasher import compute_file_sha256
from scansort.pipeline.watcher import DropFolderWatcher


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
    with (
        patch(
            "scansort.pipeline.coordinator.wait_for_file_stability", return_value=True
        ),
        patch("scansort.pipeline.coordinator.FAILED_SOURCE_QUIET_S", 0.0),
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


def test_run_worker_files_the_queued_scans_until_it_is_stopped(tmp_path: Path):
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    file_queue = queue.Queue()
    file_queue.put(scan)
    stop_event = threading.Event()
    stop_event.set()  # the worker still takes what is already queued

    pipeline.run_worker(file_queue, stop_event)

    assert not scan.exists()
    (row,) = _read_history(tmp_path / "appdata")
    assert row["status"] == "SUCCESS"


def test_run_worker_reports_each_processed_scan(tmp_path: Path):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    pipeline = ScanSortPipeline(config=cfg, app_dir=tmp_path / "appdata")
    file_queue = queue.Queue()
    scans = [tmp_path / "a.pdf", tmp_path / "b.pdf"]
    for scan in scans:
        file_queue.put(scan)
    events: list[object] = []
    stop_event = threading.Event()

    def _on_processed() -> None:
        events.append("processed")
        if file_queue.empty():
            stop_event.set()

    with patch.object(pipeline, "process_file", side_effect=events.append):
        pipeline.run_worker(file_queue, stop_event, on_processed=_on_processed)

    assert events == [scans[0], "processed", scans[1], "processed"]


def test_close_finishes_the_running_document_and_refuses_the_next(tmp_path: Path):
    started, release = threading.Event(), threading.Event()

    def _classify(*_args, **_kwargs) -> DocumentClassification:
        started.set()
        assert release.wait(10)
        return DocumentClassification(
            document_date="260901",
            description="Water_Bill",
            target_folder="Bills",
            confidence=0.95,
        )

    classifier = _make_classifier()
    classifier.classify_document.side_effect = _classify
    docs = tmp_path / "Documents"
    (docs / "Bills").mkdir(parents=True)
    pipeline = ScanSortPipeline(
        config=AppConfig(watch_folder=tmp_path / "Inbox", documents_root=docs),
        app_dir=tmp_path / "appdata",
        classifier=classifier,
    )
    sources = [tmp_path / "first.jpg", tmp_path / "second.jpg"]
    _create_sample_scan(sources[0])
    Image.new("RGB", (200, 200), color="gray").save(sources[1], format="JPEG")
    results: list[Path | None] = []

    def _batch() -> None:
        for source in sources:
            results.append(pipeline.process_file(source))
        results.append(Path("closing message"))

    batch = threading.Thread(target=_batch)
    with patch("scansort.pipeline.coordinator.is_pdf_blank", return_value=False):
        batch.start()
        assert started.wait(10)
        pipeline.close(timeout=0.0)
        assert batch.is_alive()
        release.set()
        pipeline.close(timeout=10.0)

    filed, refused, last = results
    assert filed is not None and filed.is_file()
    assert refused is None
    assert last == Path("closing message")
    assert not sources[0].exists()
    assert sources[1].is_file()
    assert list(pipeline.tmp_dir.iterdir()) == []


@pytest.mark.parametrize(
    ("monitored", "written_meanwhile", "reported"),
    [
        (True, False, True),
        (True, True, False),  # the monitor queues the new version
        (False, False, True),
        (False, True, True),
    ],
)
def test_scan_that_never_stabilizes_is_reported_unless_it_is_tried_again(
    tmp_path: Path, monitored: bool, written_meanwhile: bool, reported: bool
):
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    file_queue: queue.Queue = queue.Queue()
    file_queue.put(scan)
    if monitored:
        watcher, file_queue = _monitor(pipeline)

    def _times_out(path: Path, **_kwargs) -> bool:
        if written_meanwhile:
            with path.open("ab") as f:
                f.write(b"next page")
        return False

    with (
        patch("scansort.pipeline.coordinator.wait_for_file_stability", _times_out),
        patch("scansort.pipeline.coordinator.notify_scan_stranded") as mock_notify,
    ):
        _run_worker_once(pipeline, file_queue)

    assert scan.is_file()
    if monitored:
        watcher._sweep_preexisting_files(scan.parent)
        assert list(file_queue.queue) == ([] if reported else [scan])
    if reported:
        mock_notify.assert_called_once_with(
            scan.name,
            "_Review_Needed",
            folder_path=scan.parent,
            log_path=pipeline.app_dir / "scansort.log",
        )
    else:
        mock_notify.assert_not_called()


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


@pytest.mark.parametrize("preserve_source", [False, True])
def test_failed_scan_is_logged_with_its_place_in_the_review_folder(
    tmp_path: Path, caplog, preserve_source
):
    """The command line prints warnings, so its user learns where the scan is."""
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

    pipeline.process_file(scan_file, preserve_source=preserve_source)
    review_copy = docs_root / "_Review_Needed" / "scan001.jpg"
    assert review_copy.exists()
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any(str(review_copy) in message for message in warnings)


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
        "scansort.core.fs.os.replace", MagicMock(side_effect=OSError("file locked"))
    )
    monkeypatch.setattr(
        "scansort.core.fs._copy_complete", MagicMock(side_effect=OSError("file locked"))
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
        patch("scansort.core.fs.os.replace", side_effect=OSError(18, "other drive")),
        patch("scansort.core.fs._copy_complete", side_effect=_partial_copy),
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


def test_move_cleanup_failure_does_not_mask_the_move_error(tmp_path: Path):
    """F72: a failing partial-destination cleanup must not hide the move error."""
    src = tmp_path / "src.pdf"
    src.write_bytes(b"%PDF-1.4")

    def fake_copy(*_args, **_kwargs):
        raise OSError("disk full")

    def fake_unlink(_self, missing_ok=False):  # noqa: ARG001
        raise PermissionError("locked by antivirus")

    with (
        patch("scansort.core.fs.os.replace", side_effect=OSError(18, "other drive")),
        patch("scansort.core.fs._copy_complete", side_effect=fake_copy),
        patch.object(Path, "unlink", fake_unlink),
        pytest.raises(OSError, match="disk full"),
    ):
        move_into(src, tmp_path / "Docs", "dest.pdf")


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


def _monitor(pipeline: ScanSortPipeline) -> tuple[DropFolderWatcher, queue.Queue]:
    """Connect the pipeline with a watcher that has queued the drop folder."""
    file_queue: queue.Queue = queue.Queue()
    watcher = DropFolderWatcher(pipeline.config.watch_folder, file_queue)
    pipeline.requeue = watcher.requeue
    watcher._sweep_preexisting_files(watcher.watch_folder)
    return watcher, file_queue


def _run_worker_once(pipeline: ScanSortPipeline, file_queue: queue.Queue) -> None:
    stop_event = threading.Event()
    stop_event.set()
    pipeline.run_worker(file_queue, stop_event)


def test_process_file_ocr_enabled_embeds_layer_and_audits(tmp_path: Path):
    pipeline, scan = _ocr_test_pipeline(tmp_path, ocr_enabled=True)
    calls: dict = {}

    def fake_ocr(path, language="eng"):
        calls["path"] = path
        calls["language"] = language
        return path, 91.5

    with (
        patch("scansort.pipeline.coordinator.has_ocr_support", return_value=True),
        patch(
            "scansort.pipeline.coordinator.installed_ocr_languages",
            return_value=["eng"],
        ),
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
            "scansort.pipeline.coordinator.installed_ocr_languages",
            return_value=["eng"],
        ),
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


def test_process_file_classifies_a_scan_that_cannot_be_decoded_locally(tmp_path: Path):
    """A page in a coding that pypdf cannot decode is no blank scan and no failure."""
    import pikepdf

    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs_root = tmp_path / "Documents"
    (docs_root / "Utilities").mkdir(parents=True)
    cfg = AppConfig(watch_folder=inbox, documents_root=docs_root, dry_run=False)
    mock_classifier = _make_classifier()
    mock_classifier.classify_document.return_value = DocumentClassification(
        document_date="260901",
        description="Electric_Bill",
        target_folder="Utilities",
        confidence=0.95,
    )
    pipeline = ScanSortPipeline(
        config=cfg, app_dir=tmp_path / "appdata", classifier=mock_classifier
    )

    # Decoding JBIG2 needs an external program that normal installations do not have.
    pdf = pikepdf.Pdf.new()
    image = pikepdf.Stream(
        pdf,
        bytes(range(256)),
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=1654,
        Height=2339,
        ColorSpace=pikepdf.Name.DeviceGray,
        BitsPerComponent=1,
        Filter=pikepdf.Name.JBIG2Decode,
    )
    page = pdf.add_blank_page(page_size=(595, 842))
    page.obj.Resources = pikepdf.Dictionary(
        XObject=pikepdf.Dictionary({"/Im0": pdf.make_indirect(image)})
    )
    page.obj.Contents = pdf.make_stream(b"q 595 0 0 842 0 0 cm /Im0 Do Q")
    scan = inbox / "office_copier.pdf"
    pdf.save(scan)

    dest = pipeline.process_file(scan)

    mock_classifier.classify_document.assert_called_once()
    assert dest == docs_root / "Utilities" / "260901_Electric_Bill.pdf"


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


def _printed_pdf(page_count: int = 1) -> PdfWriter:
    """Return a PDF whose pages show a black square, so that none counts as blank."""
    writer = PdfWriter()
    for _ in range(page_count):
        page = writer.add_blank_page(width=600, height=800)
        stream = DecodedStreamObject()
        stream.set_data(b"100 100 300 300 re f")
        page[NameObject("/Contents")] = writer._add_object(stream)
    return writer


def test_process_file_missing_language_data_still_files(tmp_path: Path, caplog):
    pipeline, scan = _ocr_test_pipeline(tmp_path, ocr_enabled=True, ocr_language="deu")
    with (
        patch("scansort.pipeline.coordinator.has_ocr_support", return_value=True),
        patch("scansort.pipeline.coordinator.installed_ocr_languages", return_value=[]),
        patch("scansort.pipeline.coordinator.ocr_pdf_inplace") as fake_ocr,
    ):
        dest = pipeline.process_file(scan)

    assert dest is not None and dest.exists()
    fake_ocr.assert_not_called()
    assert "language data 'deu' was not found" in caplog.text


def test_process_file_unusable_engine_routes_to_review(tmp_path: Path):
    from scansort.document.ocr import OcrUnavailableError

    pipeline, scan = _ocr_test_pipeline(tmp_path, ocr_enabled=True)
    with (
        patch("scansort.pipeline.coordinator.has_ocr_support", return_value=True),
        patch(
            "scansort.pipeline.coordinator.installed_ocr_languages",
            side_effect=OcrUnavailableError("tesseract cannot be used"),
        ),
    ):
        assert pipeline.process_file(scan) is None

    record = _read_history(tmp_path / "appdata")[-1]
    assert record["status"] == "FAILED"


def test_process_file_keeps_signed_pdf_unchanged(tmp_path: Path):
    pipeline, sample = _ocr_test_pipeline(tmp_path, ocr_enabled=True)
    writer = _printed_pdf()
    writer._add_object(DictionaryObject({NameObject("/ByteRange"): ArrayObject()}))
    scan = sample.with_name("contract.pdf")
    writer.write(scan)
    signed = scan.read_bytes()

    with (
        patch("scansort.pipeline.coordinator.has_ocr_support", return_value=True),
        patch("scansort.pipeline.coordinator.ocr_pdf_inplace") as fake_ocr,
    ):
        dest = pipeline.process_file(scan)

    fake_ocr.assert_not_called()
    assert dest is not None and dest.parent.name == "Utilities"
    assert dest.read_bytes() == signed


def test_process_file_routes_pdf_with_missing_page_to_review(tmp_path: Path):
    """Filing it would write a PDF without that page and delete the original."""
    pipeline, sample = _ocr_test_pipeline(tmp_path)
    writer = _printed_pdf(page_count=3)
    writer._objects[writer.pages[1].indirect_reference.idnum - 1] = NullObject()
    scan = sample.with_name("damaged.pdf")
    writer.write(scan)
    original = scan.read_bytes()

    assert pipeline.process_file(scan) is None

    parked = tmp_path / "Documents" / "_Review_Needed" / "damaged.pdf"
    assert parked.read_bytes() == original


@pytest.mark.parametrize("restricted", [True, False])
def test_process_file_tells_when_it_removes_copy_and_print_restrictions(
    tmp_path: Path, caplog, restricted: bool
):
    pipeline, sample = _ocr_test_pipeline(tmp_path)
    writer = _printed_pdf()
    if restricted:
        writer.encrypt(user_password="", owner_password="owner")
    scan = sample.with_name("statement.pdf")
    writer.write(scan)

    with patch("scansort.pipeline.coordinator.notify_file_filed") as notify:
        dest = pipeline.process_file(scan)

    assert dest is not None
    assert not PdfReader(dest).is_encrypted
    detail = notify.call_args.kwargs["detail"]
    assert detail == ("copy and print restrictions removed" if restricted else None)
    assert ("print restrictions removed" in caplog.text) is restricted


def test_duplicate_scan_shows_one_toast(tmp_path: Path):
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    content = scan.read_bytes()
    filed = pipeline.process_file(scan)
    assert filed is not None
    scan.write_bytes(content)

    with patch("scansort.pipeline.coordinator.notify_file_filed") as notify:
        duplicate = pipeline.process_file(scan)

    assert duplicate is not None
    notify.assert_called_once_with(
        duplicate.name,
        "_Review_Needed/Duplicates",
        folder_path=duplicate.parent,
        detail=f"Duplicate scan of {filed.name}",
    )


def test_restricted_pdf_that_turns_out_to_be_a_duplicate_stays_restricted(
    tmp_path: Path, caplog
):
    """Another process can file the same document during classification."""
    pipeline, sample = _ocr_test_pipeline(tmp_path)
    writer = _printed_pdf()
    writer.encrypt(user_password="", owner_password="owner")
    scan = sample.with_name("statement.pdf")
    writer.write(scan)

    with patch(
        "scansort.pipeline.coordinator.check_duplicate",
        side_effect=[None, {"new_filename": "filed.pdf", "status": "SUCCESS"}],
    ):
        dest = pipeline.process_file(scan)

    assert dest is not None and dest.parent.name == "Duplicates"
    assert PdfReader(dest).is_encrypted
    assert "restrictions removed" not in caplog.text


@pytest.mark.parametrize("filed_copy", ["deleted", "moved", "kept"])
def test_scan_counts_as_duplicate_only_while_its_filed_copy_exists(
    tmp_path: Path, filed_copy: str
):
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Documents"
    )
    cfg.ensure_directories()
    for folder in ("Bank", "Archive"):
        (cfg.documents_root / folder).mkdir()
    classifier = _make_classifier()
    classifier.classify_document.return_value = DocumentClassification(
        document_date="260901",
        description="Statement",
        target_folder="Bank",
        confidence=0.95,
    )
    pipeline = ScanSortPipeline(
        config=cfg, app_dir=tmp_path / "app", classifier=classifier
    )
    scan = cfg.watch_folder / "statement.jpg"
    _create_sample_scan(scan)
    content = scan.read_bytes()
    filed = pipeline.process_file(scan)
    if filed_copy == "deleted":
        filed.unlink()
    elif filed_copy == "moved":
        filed.rename(cfg.documents_root / "Archive" / filed.name)

    scan.write_bytes(content)
    again = pipeline.process_file(scan)

    if filed_copy == "deleted":
        assert again == filed
    else:
        assert again.parent == cfg.documents_root / "_Review_Needed" / "Duplicates"


def test_blank_scan_notice_does_not_replace_the_subject(tmp_path: Path):
    import img2pdf
    from pypdf import PdfReader, PdfWriter

    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Documents"
    )
    cfg.ensure_directories()
    pipeline = ScanSortPipeline(
        config=cfg, app_dir=tmp_path / "app", classifier=_make_classifier()
    )
    scan = cfg.watch_folder / "lease.pdf"
    page = io.BytesIO()
    Image.new("RGB", (1000, 1000), color="white").save(page, format="JPEG")
    writer = PdfWriter(clone_from=io.BytesIO(img2pdf.convert(page.getvalue())))
    writer.add_metadata({"/Subject": "Lease"})
    writer.write(scan)

    dest = pipeline.process_file(scan)

    assert dest.parent.name == "Blank_Scans"
    assert PdfReader(dest).metadata.subject == "Lease"


# --- real classifier with a simulated Gemini ---


def _gemini_reply(**fields) -> SimpleNamespace:
    answer = {
        "document_date": "260901",
        "description": "Power Bill",
        "target_folder": "Utilities",
        "confidence": 0.95,
        "orientation_correction": 0,
        "document_type": "Invoice",
        "summary": "Power bill for August",
    } | fields
    return SimpleNamespace(
        text=json.dumps(answer),
        prompt_feedback=None,
        candidates=None,
        usage_metadata=SimpleNamespace(
            prompt_token_count=1850, candidates_token_count=120
        ),
    )


def _gemini_pipeline(tmp_path: Path, generate_content, **overrides):
    """Return ``(pipeline, inbox, documents)`` with *generate_content* as Gemini."""
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Documents"
    inbox.mkdir()
    (docs / "Utilities").mkdir(parents=True)
    classifier = GeminiClassifier(api_key="dummy")
    classifier._client = SimpleNamespace(
        models=SimpleNamespace(generate_content=generate_content)
    )
    cfg = AppConfig(watch_folder=inbox, documents_root=docs, **overrides)
    pipeline = ScanSortPipeline(cfg, tmp_path / "appdata", classifier=classifier)
    return pipeline, inbox, docs


def _drop_scan(inbox: Path, name: str = "scan.jpg", colour: str = "white") -> Path:
    scan = inbox / name
    Image.new("RGB", (200, 200), color=colour).save(scan, format="JPEG")
    return scan


def test_failed_gemini_request_is_recorded_as_failed_and_can_be_repeated(
    tmp_path: Path, monkeypatch
):
    online = False
    answer = {"role": "model", "parts": [{"text": _gemini_reply().text}]}

    def handle_request(_transport, _request):
        if online:
            return httpx2.Response(200, json={"candidates": [{"content": answer}]})
        return httpx2.Response(503, json={"error": {"code": 503, "message": "busy"}})

    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", handle_request)
    monkeypatch.setattr("tenacity.nap.time.sleep", lambda _seconds: None)
    pipeline, inbox, docs = _gemini_pipeline(tmp_path, None, rag_memory_enabled=False)
    pipeline.classifier._client = None  # let the classifier build its real client

    with patch("scansort.pipeline.coordinator.notify_filing_failed") as toast:
        assert pipeline.process_file(_drop_scan(inbox)) is None
    toast.assert_called_once()
    record = _read_history(tmp_path / "appdata")[-1]
    assert (record["status"], record["sha256"]) == ("FAILED", "UNKNOWN")
    assert (docs / "_Review_Needed" / "scan.jpg").exists()

    online = True
    dest = pipeline.process_file(_drop_scan(inbox))
    assert dest == docs / "Utilities" / "260901_Power_Bill.pdf"


@pytest.mark.parametrize("failure", ["filing", "answer", "late_duplicate"])
def test_usage_of_a_gemini_call_is_recorded_when_nothing_is_filed(
    tmp_path: Path, failure: str
):
    reply = _gemini_reply()
    trouble = contextlib.nullcontext()
    if failure == "answer":
        reply.text = ""
    pipeline, inbox, _docs = _gemini_pipeline(
        tmp_path, lambda **_kwargs: reply, rag_memory_enabled=False
    )
    if failure == "filing":
        trouble = patch(
            "scansort.pipeline.coordinator.dispatch_file",
            side_effect=PermissionError("folder is write-protected"),
        )
    elif failure == "late_duplicate":
        # Another process files the same scan while Gemini works.
        trouble = patch(
            "scansort.pipeline.coordinator.check_duplicate",
            side_effect=[None, {"destination_path": "x.pdf", "new_filename": "x.pdf"}],
        )
    with trouble:
        pipeline.process_file(_drop_scan(inbox))

    (record,) = _read_history(tmp_path / "appdata")
    assert record["status"] == (
        "DUPLICATE" if failure == "late_duplicate" else "FAILED"
    )
    assert record["tokens"] == {"prompt": 1850, "candidates": 120, "total": 1970}
    assert record["estimated_cost_usd"] > 0
    assert record["gemini_model"] == pipeline.classifier.model
    # In a DUPLICATE row this key tells the statistics that it comes from review.
    assert "document_type" not in record


def test_scan_is_recorded_under_the_model_that_was_asked(tmp_path: Path):
    from scansort.logging.cost import calculate_gemini_cost

    def generate_content(model, **_kwargs):
        # The user picks another model in Settings while the request is running.
        pipeline.update_config(
            pipeline.config.model_copy(update={"gemini_model": "gemini-3.5-flash-lite"})
        )
        asked.append(model)
        return _gemini_reply()

    asked: list[str] = []
    pipeline, inbox, _docs = _gemini_pipeline(
        tmp_path, generate_content, rag_memory_enabled=False
    )
    pipeline.classifier.model = "gemini-3.1-flash-lite"
    pipeline.process_file(_drop_scan(inbox))

    (record,) = _read_history(tmp_path / "appdata")
    assert asked == ["gemini-3.1-flash-lite"]
    assert record["gemini_model"] == "gemini-3.1-flash-lite"
    assert record["estimated_cost_usd"] == pytest.approx(
        calculate_gemini_cost("gemini-3.1-flash-lite", 1850, 120)
    )
    assert pipeline.classifier.model == "gemini-3.5-flash-lite"


@pytest.mark.parametrize("bad", ["\ud83d", "\x00", "\x1b"])
def test_unsafe_characters_in_the_reply_do_not_fail_the_scan(tmp_path: Path, bad: str):
    from pypdf import PdfReader

    pipeline, inbox, _docs = _gemini_pipeline(
        tmp_path,
        lambda **_kwargs: _gemini_reply(
            summary=f"Receipt from Cafe {bad} Rio",
            document_type=f"Receipt{bad}",
            folder_reasoning=f"Cafe {bad} visit",
        ),
        rag_memory_enabled=False,
    )
    dest = pipeline.process_file(_drop_scan(inbox))

    (record,) = _read_history(tmp_path / "appdata")
    assert record["status"] == "SUCCESS"
    assert "Cafe" in record["folder_reasoning"]
    assert bad not in record["folder_reasoning"]
    xmp = PdfReader(str(dest)).xmp_metadata
    assert "Cafe" in xmp.dc_description["x-default"]


def test_unplaced_scans_go_to_the_configured_review_folder(tmp_path: Path):
    import img2pdf

    from scansort.pipeline.review import get_review_queue

    def generate_content(**_kwargs):
        if offline:
            raise RuntimeError("503 service unavailable")
        return _gemini_reply(confidence=0.3)

    offline = False
    pipeline, inbox, docs = _gemini_pipeline(
        tmp_path, generate_content, fallback_folder="To Review"
    )
    unsure = pipeline.process_file(_drop_scan(inbox, "unsure.jpg"))

    page = io.BytesIO()
    Image.new("RGB", (600, 800), color="white").save(page, format="JPEG")
    (inbox / "blank.pdf").write_bytes(img2pdf.convert(page.getvalue()))
    blank = pipeline.process_file(inbox / "blank.pdf")

    offline = True
    assert pipeline.process_file(_drop_scan(inbox, "offline.jpg", "black")) is None

    assert unsure.parent == docs / "To Review"
    assert blank.parent == docs / "To Review" / "Blank_Scans"
    assert (docs / "To Review" / "offline.jpg").exists()
    assert not (docs / "_Review_Needed").exists()
    assert len(get_review_queue(docs, "To Review")) == 3
    folders = [r["destination_folder"] for r in _read_history(tmp_path / "appdata")]
    assert folders == ["To Review", "To Review/Blank_Scans", "To Review"]


# --- moving a scan out of the drop folder ---


def _write_history(app_dir: Path, *rows: dict) -> None:
    with open(app_dir / "history.jsonl", "a", encoding="utf-8") as f:
        f.writelines(json.dumps(row) + "\n" for row in rows)


def _during_classification(pipeline: ScanSortPipeline, action) -> None:
    """Run *action* while the pipeline waits for the answer of Gemini."""
    answer = pipeline.classifier.classify_document.return_value

    def classify(*_args, **_kwargs):
        action()
        return answer

    pipeline.classifier.classify_document.side_effect = classify


def test_source_is_kept_while_its_writer_still_has_it_open(tmp_path: Path, caplog):
    """The writer may add another page to it."""
    pipeline, scan = _ocr_test_pipeline(tmp_path)

    with open(scan, "ab"):
        filed = pipeline.process_file(scan)

    assert filed is not None and filed.exists()
    assert scan.exists()
    assert "another program still has it open" in caplog.text


def test_scan_is_queued_again_after_an_outage_of_the_drop_folder(tmp_path: Path):
    """The outage begins while Gemini is asked; the scan itself does not change."""
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    watcher, file_queue = _monitor(pipeline)
    away = tmp_path / "away"
    _during_classification(pipeline, lambda: scan.parent.rename(away))

    _run_worker_once(pipeline, file_queue)
    away.rename(scan.parent)
    watcher._sweep_preexisting_files(scan.parent)

    assert list(file_queue.queue) == [scan]


def test_failed_scan_in_the_review_folder_is_not_queued_again(tmp_path: Path):
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    pipeline.classifier.classify_document.side_effect = RuntimeError("boom")
    watcher, file_queue = _monitor(pipeline)

    _run_worker_once(pipeline, file_queue)
    watcher._sweep_preexisting_files(scan.parent)

    assert (pipeline.config.documents_root / "_Review_Needed" / scan.name).exists()
    assert file_queue.empty()
    assert not watcher._still_open


@pytest.mark.parametrize("readable", [True, False])
def test_monitor_reports_a_scan_that_it_may_not_read(
    tmp_path: Path, caplog, readable: bool
):
    """The scan is filed once the permission is corrected, but only the user can do it."""
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    watcher, file_queue = _monitor(pipeline)
    real_open = open

    def _refusing_open(file, *args, **kwargs):
        if file == scan and not readable:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_open(file, *args, **kwargs)

    with (
        real_open(scan, "ab") if readable else contextlib.nullcontext(),
        patch(
            "scansort.pipeline.coordinator.wait_for_file_stability", return_value=False
        ),
        patch("scansort.pipeline.coordinator.notify_scan_stranded") as told,
        patch("scansort.pipeline.stabilizer.open", _refusing_open, create=True),
    ):
        _run_worker_once(pipeline, file_queue)
        watcher._sweep_preexisting_files(scan.parent)
        assert file_queue.empty()

    assert told.called is not readable
    assert ("no permission to read scan001.jpg" in caplog.text) is not readable
    watcher._sweep_preexisting_files(scan.parent)
    assert list(file_queue.queue) == [scan]


def test_half_written_scan_is_not_put_into_the_review_folder(
    tmp_path: Path, monkeypatch
):
    """The scanner pauses within a page and goes on a moment later."""
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    content = scan.read_bytes()
    scan.write_bytes(content[: len(content) // 2])
    monkeypatch.setattr("scansort.pipeline.coordinator.FAILED_SOURCE_QUIET_S", 10.0)
    waits: list[float] = []

    def write_the_rest(seconds: float) -> None:
        waits.append(seconds)
        with open(scan, "ab") as f:
            f.write(content[len(content) // 2 :])

    with (
        patch.object(pipeline, "_stage_to_temp", return_value=None),
        patch("scansort.pipeline.coordinator.time.sleep", write_the_rest),
    ):
        assert pipeline.process_file(scan) is None

    assert waits == [pytest.approx(10.0, abs=1.0)]
    assert scan.read_bytes() == content
    assert not (pipeline.config.documents_root / "_Review_Needed").exists()
    assert not (tmp_path / "appdata" / "history.jsonl").exists()

    filed = pipeline.process_file(scan)
    assert filed is not None and filed.parent.name == "Utilities"


def test_scan_that_took_the_place_of_the_filed_one_is_kept(tmp_path: Path):
    """The scanner writes the next document under the same file name."""
    pipeline, scan = _ocr_test_pipeline(tmp_path)

    def replace_scan(*args, **kwargs):
        scan.write_bytes(b"the next document")
        return process_pdf_metadata_and_rotation(*args, **kwargs)

    with patch(
        "scansort.pipeline.coordinator.process_pdf_metadata_and_rotation", replace_scan
    ):
        filed = pipeline.process_file(scan)

    assert filed is not None and filed.exists()
    assert scan.read_bytes() == b"the next document"


def test_scan_is_filed_although_its_working_copy_cannot_be_deleted(
    tmp_path: Path, monkeypatch, caplog
):
    """A virus scanner may have the working copy open; it is not the document."""
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    real_unlink, real_replace, real_rename = Path.unlink, os.replace, os.rename

    def unlink(path, *args, **kwargs):
        if path.parent == pipeline.tmp_dir and path.suffix == ".pdf":
            raise PermissionError(f"in use: {path.name}")
        return real_unlink(path, *args, **kwargs)

    def on_one_drive(rename):
        def call(source, target, **kwargs):
            if Path(source).parent != Path(target).parent:
                raise OSError(errno.EXDEV, "other drive")
            return rename(source, target, **kwargs)

        return call

    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(os, "replace", on_one_drive(real_replace))
    monkeypatch.setattr(os, "rename", on_one_drive(real_rename))
    filed = pipeline.process_file(scan)

    assert filed is not None and PdfReader(filed).metadata.title == "Ocr_Scan"
    assert not scan.exists()
    assert [row["status"] for row in _read_history(tmp_path / "appdata")] == ["SUCCESS"]
    assert "Could not delete working copy" in caplog.text


@pytest.mark.parametrize(
    "place", ["at its recorded path", "moved out of Documents", "replaced"]
)
def test_archived_pdf_with_only_a_backfill_row_can_be_filed(tmp_path: Path, place: str):
    """Adding a text layer to a PDF is not a filing of that PDF."""
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    archived = pipeline.config.documents_root / "old_bill.pdf"
    writer = _printed_pdf()
    writer.write(archived)
    row = {
        "sha256": compute_file_sha256(archived),
        "status": "OCR_BACKFILLED",
        "destination_folder": ".",
        "destination_path": str(archived),
        "new_filename": archived.name,
    }
    _write_history(tmp_path / "appdata", row)
    pdf = archived
    if place != "at its recorded path":
        pdf = archived.rename(scan.with_name("bill.pdf"))
    if place == "replaced":
        archived.write_bytes(b"another document")

    filed = pipeline.process_file(pdf)

    assert filed is not None and filed.parent.name == "Utilities"
    assert not pdf.exists()


def test_copy_of_an_archived_pdf_with_a_text_layer_is_a_duplicate(tmp_path: Path):
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    archived = pipeline.config.documents_root / "Utilities" / "old_bill.pdf"
    writer = _printed_pdf()
    writer.write(archived)
    row = {
        "sha256": compute_file_sha256(archived),
        "status": "OCR_BACKFILLED",
        "destination_folder": "Utilities",
        "destination_path": str(archived),
        "new_filename": archived.name,
    }
    _write_history(tmp_path / "appdata", row)
    copy = scan.with_name("copy.pdf")
    copy.write_bytes(archived.read_bytes())

    assert pipeline.process_file(copy).parent.name == "Duplicates"
    pipeline.classifier.classify_document.assert_not_called()


@pytest.mark.parametrize("dry_run", [False, True])
def test_write_protected_scan_is_filed(tmp_path: Path, monkeypatch, dry_run: bool):
    """Windows neither deletes nor replaces a write-protected file."""
    pipeline, sample = _ocr_test_pipeline(tmp_path, dry_run=dry_run)
    scan = sample.with_name("contract.pdf")
    _printed_pdf().write(scan)
    scan.chmod(stat.S_IREAD)
    real_unlink, real_replace = Path.unlink, Path.replace

    def refuse_write_protected(path: Path) -> None:
        if path.exists() and not path.stat().st_mode & stat.S_IWRITE:
            raise PermissionError(errno.EACCES, "Access is denied", str(path))

    def unlink(path, missing_ok=False):
        refuse_write_protected(path)
        real_unlink(path, missing_ok=missing_ok)

    def replace(path, target):
        refuse_write_protected(Path(target))
        return real_replace(path, target)

    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(Path, "replace", replace)

    filed = pipeline.process_file(scan)

    assert filed is not None and filed.parent.name == "Utilities"
    assert scan.exists() is dry_run
    assert filed.exists() is not dry_run
    assert list(pipeline.tmp_dir.iterdir()) == []


def test_copy_of_a_filed_pdf_is_a_duplicate(tmp_path: Path):
    """Filing writes metadata, so the filed PDF differs from the scan."""
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    filed = pipeline.process_file(scan)
    copy = scan.with_name("from the archive.pdf")
    copy.write_bytes(filed.read_bytes())
    pipeline.classifier.classify_document.reset_mock()

    assert pipeline.process_file(copy).parent.name == "Duplicates"
    pipeline.classifier.classify_document.assert_not_called()


@pytest.mark.parametrize("still_there", [True, False])
def test_scan_whose_filed_pdf_was_filed_again_is_a_duplicate(
    tmp_path: Path, still_there: bool
):
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    (pipeline.config.documents_root / "Bills").mkdir()
    pipeline.classifier.classify_document.side_effect = [
        DocumentClassification(
            document_date="260901", description=name, target_folder=folder, confidence=1
        )
        for name, folder in (
            ("Letter", "_Review_Needed"),
            ("Power_Bill", "Bills"),
            ("Third", "Bills"),
        )
    ]
    content = scan.read_bytes()
    bill = pipeline.process_file(pipeline.process_file(scan))
    assert bill.name == "260901_Power_Bill.pdf"
    if not still_there:
        bill.unlink()

    scan.write_bytes(content)
    again = pipeline.process_file(scan)

    assert again.parent.name == ("Duplicates" if still_there else "Bills")
    calls = pipeline.classifier.classify_document.call_count
    assert calls == (2 if still_there else 3)


def test_filed_pdf_itself_can_be_filed_again(tmp_path: Path):
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    filed = pipeline.process_file(scan)
    again = pipeline.process_file(filed)
    assert again is not None and again.parent.name == "Utilities"
    assert len(list(pipeline.config.documents_root.rglob("*.pdf"))) == 1


def test_filing_that_is_missing_in_the_history_is_reported(tmp_path: Path, monkeypatch):
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    monkeypatch.setattr("scansort.logging.audit.JSONL_RETRY_S", 0.0)
    (tmp_path / "appdata" / "history.jsonl").mkdir(parents=True)  # refuses to be opened
    pipeline.audit_logger.csv_path.unlink(missing_ok=True)

    with (
        patch("scansort.pipeline.coordinator.check_duplicate", return_value=None),
        patch("scansort.pipeline.coordinator.notify_file_filed") as notify,
    ):
        filed = pipeline.process_file(scan)

    assert filed is not None and filed.exists()
    assert notify.call_args.kwargs["detail"] == (
        "Not recorded in history: Undo cannot reverse this filing."
    )


def test_history_row_and_source_are_handled_while_the_lock_is_held(
    tmp_path: Path, monkeypatch
):
    """The next process must see both the row and the drop folder without the scan."""
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    content = scan.read_bytes()
    held: list[Path] = []
    recorded: list[tuple[str, bool]] = []
    left_at_release: list[list[Path]] = []

    @contextlib.contextmanager
    def tracking_lock(path):
        with interprocess_file_lock(path):
            held.append(path)
            try:
                yield
            finally:
                held.remove(path)
                if path == pipeline.operations_lock:
                    left_at_release.append(list(scan.parent.iterdir()))

    real_log = pipeline.audit_logger.log_scan

    def log_scan(entry):
        recorded.append((entry["status"], pipeline.operations_lock in held))
        return real_log(entry)

    monkeypatch.setattr(
        "scansort.pipeline.coordinator.interprocess_file_lock", tracking_lock
    )
    monkeypatch.setattr(pipeline.audit_logger, "log_scan", log_scan)

    pipeline.process_file(scan)
    scan.write_bytes(content)
    pipeline.process_file(scan)
    broken = scan.with_name("broken.pdf")
    broken.write_bytes(b"not a pdf")
    pipeline.process_file(broken)

    assert recorded == [("SUCCESS", True), ("DUPLICATE", True), ("FAILED", True)]
    assert left_at_release == [[], [], []]


def test_scan_gets_the_folders_of_the_root_it_is_moved_into(tmp_path: Path):
    """The settings can change while a scan is being processed."""
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    old_config = pipeline.config
    (tmp_path / "Archive" / "Taxes").mkdir(parents=True)
    new_config = old_config.model_copy(update={"documents_root": tmp_path / "Archive"})

    def change_settings(path):
        pipeline.update_config(new_config)
        return compute_file_sha256(path)

    with patch("scansort.pipeline.coordinator.compute_file_sha256", change_settings):
        filed = pipeline.process_file(scan)

    offered = pipeline.classifier.classify_document.call_args.kwargs["taxonomy"]
    assert "Utilities" in offered
    assert "Taxes" not in offered
    assert filed.parent == old_config.documents_root / "Utilities"


def test_stranded_scan_is_reported_with_its_own_folder(tmp_path: Path, monkeypatch):
    """A single file can be filed from any folder, not only the drop folder."""
    pipeline, sample = _ocr_test_pipeline(tmp_path)
    scan = tmp_path / "Desktop" / "letter.jpg"
    scan.parent.mkdir()
    sample.rename(scan)
    pipeline.classifier.classify_document.side_effect = RuntimeError("boom")
    monkeypatch.setattr(
        "scansort.pipeline.coordinator.move_into",
        MagicMock(side_effect=OSError("file locked")),
    )

    with patch("scansort.pipeline.coordinator.notify_scan_stranded") as notify:
        assert pipeline.process_file(scan) is None

    assert scan.exists()
    assert notify.call_args.kwargs["folder_path"] == scan.parent


def test_duplicate_in_dry_run_mode_shows_no_toast(tmp_path: Path):
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    content = scan.read_bytes()
    pipeline.process_file(scan)
    scan.write_bytes(content)
    pipeline.config = pipeline.config.model_copy(update={"dry_run": True})

    with patch("scansort.pipeline.coordinator.notify_file_filed") as notify:
        pipeline.process_file(scan)

    notify.assert_not_called()
    assert scan.exists()


def test_scan_with_a_very_long_name_is_staged_under_a_short_one(tmp_path: Path):
    pipeline, sample = _ocr_test_pipeline(tmp_path)
    scan = sample.rename(sample.with_name("x" * 120 + ".jpg"))

    staged = pipeline._stage_to_temp(scan)

    assert staged is not None and staged.exists()
    assert len(staged.name) <= 60


@pytest.mark.parametrize("fallback_folder", ["_Review_Needed", "To Review"])
def test_folder_that_was_renamed_meanwhile_is_not_created_again(
    tmp_path: Path, fallback_folder: str
):
    pipeline, scan = _ocr_test_pipeline(tmp_path, fallback_folder=fallback_folder)
    docs = pipeline.config.documents_root
    _during_classification(
        pipeline, lambda: (docs / "Utilities").rename(docs / "Household")
    )

    filed = pipeline.process_file(scan)

    assert filed is not None and filed.parent == docs / fallback_folder
    assert not (docs / "Utilities").exists()
    (row,) = _read_history(tmp_path / "appdata")
    assert row["destination_folder"] == fallback_folder
    assert "'Utilities' no longer exists" in row["routing_rationale"]


@pytest.mark.parametrize("name_is_taken", [False, True])
@pytest.mark.parametrize("step", ["classification", "metadata"])
def test_scan_that_another_run_files_meanwhile_is_not_a_duplicate(
    tmp_path: Path, monkeypatch, step: str, name_is_taken: bool
):
    """The watcher and ``scansort process`` can work on the same scan."""
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    if name_is_taken:
        folder = pipeline.config.documents_root / "Utilities"
        (folder / "260901_Ocr_Scan.pdf").write_bytes(b"another document")
    classifier = _make_classifier()
    classifier.classify_document.return_value = (
        pipeline.classifier.classify_document.return_value.model_copy()
    )
    other_run = ScanSortPipeline(pipeline.config, tmp_path / "appdata", classifier)
    if step == "classification":
        _during_classification(pipeline, lambda: other_run.process_file(scan))
    else:  # after the last look at the source, but before the lock is taken

        def _file_in_the_other_run(*args, **kwargs):
            monkeypatch.setattr(target, process_pdf_metadata_and_rotation)
            other_run.process_file(scan)
            return process_pdf_metadata_and_rotation(*args, **kwargs)

        target = "scansort.pipeline.coordinator.process_pdf_metadata_and_rotation"
        monkeypatch.setattr(target, _file_in_the_other_run)

    filed = pipeline.process_file(scan)

    (row,) = _read_history(tmp_path / "appdata")
    assert row["status"] == ("COLLISION_RENAMED" if name_is_taken else "SUCCESS")
    assert filed == Path(row["destination_path"])
    assert filed.exists()
    assert not (pipeline.config.documents_root / "_Review_Needed").exists()


def test_history_shows_when_the_planned_name_was_taken(tmp_path: Path):
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    pipeline.process_file(scan)
    Image.new("RGB", (200, 200), color="black").save(scan, format="JPEG")
    pipeline.process_file(scan)

    rows = _read_history(tmp_path / "appdata")
    assert [(row["status"], row["new_filename"]) for row in rows] == [
        ("SUCCESS", "260901_Ocr_Scan.pdf"),
        ("COLLISION_RENAMED", "260901_Ocr_Scan_1.pdf"),
    ]


@contextlib.contextmanager
def _faked_ocr(ocr):
    with (
        patch("scansort.pipeline.coordinator.has_ocr_support", return_value=True),
        patch(
            "scansort.pipeline.coordinator.installed_ocr_languages",
            return_value=["eng"],
        ),
        patch("scansort.pipeline.coordinator.ocr_pdf_inplace", side_effect=ocr),
    ):
        yield


def test_text_is_read_again_when_the_page_has_to_be_turned(tmp_path: Path):
    pipeline, scan = _ocr_test_pipeline(tmp_path, ocr_enabled=True)
    pipeline.classifier.classify_document.return_value.orientation_correction = 180
    turns: list[int] = []

    def ocr(path, language="eng", turn=0):
        turns.append(turn)
        writer = PdfWriter(clone_from=path)
        assert "/Subject" not in writer.metadata  # no text of an earlier attempt
        writer.add_metadata({"/Subject": f"read after a turn of {turn}"})
        writer.write(path)
        return path, 90.0 if turn else 12.0

    with _faked_ocr(ocr):
        filed = pipeline.process_file(scan)

    assert turns == [0, 180]
    reader = PdfReader(filed)
    assert reader.metadata.subject == "read after a turn of 180"
    assert reader.pages[0].rotation == 180
    (row,) = _read_history(tmp_path / "appdata")
    assert row["ocr_confidence"] == 90.0


def test_turned_page_is_read_again_when_no_text_was_found_at_first(tmp_path: Path):
    pipeline, scan = _ocr_test_pipeline(tmp_path, ocr_enabled=True)
    pipeline.classifier.classify_document.return_value.orientation_correction = 90
    turns: list[int] = []

    def ocr(path, language="eng", turn=0):
        turns.append(turn)
        return path, 90.0 if turn else None

    with _faked_ocr(ocr):
        assert pipeline.process_file(scan) is not None

    assert turns == [0, 90]
    (row,) = _read_history(tmp_path / "appdata")
    assert row["ocr_engine"] == "tesseract"
    assert row["ocr_confidence"] == 90.0


def test_scan_goes_to_review_when_the_turned_page_cannot_be_read(tmp_path: Path):
    pipeline, scan = _ocr_test_pipeline(tmp_path, ocr_enabled=True)
    pipeline.classifier.classify_document.return_value.orientation_correction = 90

    def ocr(path, language="eng", turn=0):
        if turn:
            raise OcrError("engine error")
        return path, 12.0

    with _faked_ocr(ocr):
        assert pipeline.process_file(scan) is None

    review = pipeline.config.documents_root / "_Review_Needed"
    assert [path.name for path in review.iterdir()] == ["scan001.jpg"]
    assert list(pipeline.tmp_dir.iterdir()) == []


@pytest.mark.parametrize("place", ["drop folder", "another folder", "no monitor"])
def test_scan_that_stays_open_is_queued_again_or_reported(
    tmp_path: Path, monkeypatch, place: str
):
    """The monitor files it later; nobody else would try it a second time."""
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    if place == "another folder":  # chosen in the tray menu or the Drop Zone
        scan = scan.rename(tmp_path / "letter.jpg")
    if place != "no monitor":
        watcher, file_queue = _monitor(pipeline)
    # The writer closes the scan directly after the one check that decides.
    locked = iter([True])
    monkeypatch.setattr(
        "scansort.pipeline.coordinator.is_file_locked", lambda _: next(locked, False)
    )
    monkeypatch.setattr(
        "scansort.pipeline.coordinator.wait_for_file_stability", lambda *_a, **_k: False
    )

    with patch("scansort.pipeline.coordinator.notify_scan_stranded") as told:
        if place == "drop folder":
            _run_worker_once(pipeline, file_queue)
        else:
            assert pipeline.process_file(scan) is None

    assert scan.exists()
    assert told.called is (place != "drop folder")
    if place == "drop folder":
        watcher._sweep_preexisting_files(scan.parent)
        assert list(file_queue.queue) == [scan]


@pytest.mark.parametrize("monitored", [True, False])
@pytest.mark.parametrize("step", ["filing", "failure", "duplicate"])
def test_scan_that_changes_while_it_is_processed_is_tried_again_or_reported(
    tmp_path: Path, monkeypatch, step: str, monitored: bool
):
    """Only the monitor tries it again; ``scansort file`` must tell the user."""
    pipeline, scan = _ocr_test_pipeline(tmp_path)
    if monitored:
        watcher, file_queue = _monitor(pipeline)
        file_queue.get_nowait()

    def _add_a_page() -> None:
        with open(scan, "ab") as f:
            f.write(b"next page")
        if step == "failure":
            raise RuntimeError("boom")

    if step == "duplicate":
        monkeypatch.setattr(
            "scansort.pipeline.coordinator.check_duplicate",
            lambda *_a, **_k: _add_a_page() or {"new_filename": "earlier.pdf"},
        )
    else:
        _during_classification(pipeline, _add_a_page)

    with patch("scansort.pipeline.coordinator.notify_scan_stranded") as told:
        assert pipeline.process_file(scan) is None

    assert scan.read_bytes().endswith(b"next page")
    assert not (tmp_path / "appdata" / "history.jsonl").exists()
    assert not (pipeline.config.documents_root / "_Review_Needed").exists()
    assert told.called is not monitored
    if monitored:
        watcher._sweep_preexisting_files(scan.parent)
        assert list(file_queue.queue) == [scan]
