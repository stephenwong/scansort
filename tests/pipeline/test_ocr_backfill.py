"""Unit tests for the OCR backfill pipeline orchestrator."""

import errno
import io
import json
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import img2pdf
import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter

from scansort.core.config import AppConfig
from scansort.document.ocr import OcrError, OcrUnavailableError
from scansort.pipeline import ocr_backfill
from scansort.pipeline.ocr_backfill import run_ocr_backfill


@pytest.fixture(autouse=True)
def toasts() -> Iterator[MagicMock]:
    """Record toasts instead of showing them."""
    with patch(
        "scansort.platform.notifications.show_toast", return_value=True
    ) as show_toast:
        yield show_toast


def _make_cfg(tmp_path: Path, **overrides) -> AppConfig:
    docs = tmp_path / "Documents"
    docs.mkdir(exist_ok=True)
    return AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=docs,
        **overrides,
    )


def _write_pdf(path: Path, content: bytes = b"%PDF-1.4 scan") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _read_history(app_dir: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in (app_dir / "history.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _write_ocr_output(
    path: Path, language: str = "eng", output_path: Path | None = None
) -> tuple[Path, float]:
    """Fake OCR that writes a text-layered PDF to the requested output path."""
    target = output_path or path
    target.write_bytes(b"%PDF-1.4 scan plus text layer")
    return target, 90.0


def _write_ocr_output_80(
    path: Path, language: str = "eng", output_path: Path | None = None
) -> tuple[Path, float]:
    target = output_path or path
    target.write_bytes(b"%PDF-1.4 scan plus text layer")
    return target, 80.0


def test_dry_run_lists_candidates_without_mutating(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "Utilities" / "bill.pdf")
    app_dir = tmp_path / "app"
    printed: list[str] = []

    with (
        patch("scansort.pipeline.ocr_backfill.needs_ocr", return_value=True),
        patch("scansort.pipeline.ocr_backfill.ocr_pdf_inplace") as fake_ocr,
    ):
        result = run_ocr_backfill(cfg, app_dir, dry_run=True, progress=printed.append)

    assert result.candidates == [pdf.resolve()]
    assert result.processed == []
    fake_ocr.assert_not_called()
    assert pdf.read_bytes() == b"%PDF-1.4 scan"
    assert not (app_dir / "history.jsonl").exists()
    assert any("[DRY RUN]" in line for line in printed)


def test_backfill_rewrites_pdf_and_audits_hashes(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "Utilities" / "bill.pdf")
    app_dir = tmp_path / "app"

    def fake_ocr(path, language="eng", output_path=None):
        target = output_path or path
        target.write_bytes(b"%PDF-1.4 scan plus text layer")
        return target, 88.0

    with (
        patch("scansort.pipeline.ocr_backfill.needs_ocr", return_value=True),
        patch("scansort.pipeline.ocr_backfill.ocr_pdf_inplace", side_effect=fake_ocr),
    ):
        result = run_ocr_backfill(cfg, app_dir, language="eng")

    assert result.processed == [pdf.resolve()]
    assert result.failed == []
    assert pdf.read_bytes() == b"%PDF-1.4 scan plus text layer"
    record = _read_history(app_dir)[-1]
    assert record["status"] == "OCR_BACKFILLED"
    assert record["ocr_engine"] == "tesseract"
    assert record["ocr_confidence"] == 88.0
    assert record["ocr_language"] == "eng"
    assert record["original_sha256"] != record["sha256"]
    assert record["destination_path"] == str(pdf.resolve())


def test_backfill_skips_already_searchable_pdf(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    _write_pdf(cfg.documents_root / "digital.pdf")
    app_dir = tmp_path / "app"

    with (
        patch("scansort.pipeline.ocr_backfill.needs_ocr", return_value=False),
        patch("scansort.pipeline.ocr_backfill.ocr_pdf_inplace") as fake_ocr,
    ):
        result = run_ocr_backfill(cfg, app_dir)

    assert result.skipped == 1
    assert result.processed == []
    fake_ocr.assert_not_called()
    assert not (app_dir / "history.jsonl").exists()


def test_backfill_routes_corrupt_pdf_to_review(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "Utilities" / "corrupt.pdf")
    app_dir = tmp_path / "app"

    with (
        patch(
            "scansort.pipeline.ocr_backfill.needs_ocr",
            side_effect=OcrError("unreadable"),
        ),
        patch("scansort.pipeline.ocr_backfill.notify_filing_failed") as notify,
    ):
        result = run_ocr_backfill(cfg, app_dir)

    assert result.failed == [pdf.resolve()]
    assert not pdf.exists()
    review_dir = cfg.documents_root / "_Review_Needed"
    assert (review_dir / "corrupt.pdf").exists()
    record = _read_history(app_dir)[-1]
    assert record["status"] == "FAILED"
    assert "OCR backfill failed" in record["summary"]
    notify.assert_called_once()


def test_backfill_respects_limit(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    _write_pdf(cfg.documents_root / "a.pdf")
    _write_pdf(cfg.documents_root / "b.pdf")
    app_dir = tmp_path / "app"

    with (
        patch("scansort.pipeline.ocr_backfill.needs_ocr", return_value=True),
        patch(
            "scansort.pipeline.ocr_backfill.ocr_pdf_inplace",
            side_effect=_write_ocr_output,
        ),
    ):
        result = run_ocr_backfill(cfg, app_dir, limit=1)

    assert len(result.processed) == 1


def test_backfill_accepts_explicit_single_file_target(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "Utilities" / "bill.pdf")
    app_dir = tmp_path / "app"

    with (
        patch("scansort.pipeline.ocr_backfill.needs_ocr", return_value=True),
        patch(
            "scansort.pipeline.ocr_backfill.ocr_pdf_inplace",
            side_effect=_write_ocr_output,
        ),
    ):
        result = run_ocr_backfill(cfg, app_dir, targets=[pdf])

    assert result.processed == [pdf.resolve()]


def test_backfill_skips_review_folder_candidates(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    _write_pdf(cfg.documents_root / "_Review_Needed" / "pending.pdf")
    app_dir = tmp_path / "app"

    with patch("scansort.pipeline.ocr_backfill.needs_ocr") as fake_needs:
        result = run_ocr_backfill(cfg, app_dir)

    fake_needs.assert_not_called()
    assert result.candidates == []


def test_backfill_holds_lock_only_across_replace_and_audit(tmp_path: Path):
    """Tesseract must run outside operations.lock; only replace/audit hold it."""
    from contextlib import contextmanager

    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "bill.pdf")
    app_dir = tmp_path / "app"
    state = {"held": False, "free_during_ocr": None, "held_during_audit": None}

    @contextmanager
    def fake_lock(_path):
        state["held"] = True
        try:
            yield
        finally:
            state["held"] = False

    def fake_ocr(path, language="eng", output_path=None):
        state["free_during_ocr"] = not state["held"]
        return _write_ocr_output(path, language, output_path)

    def fake_log_scan(_entry):
        state["held_during_audit"] = state["held"]

    with (
        patch("scansort.pipeline.ocr_backfill.needs_ocr", return_value=True),
        patch("scansort.pipeline.ocr_backfill.ocr_pdf_inplace", side_effect=fake_ocr),
        patch("scansort.pipeline.ocr_backfill.interprocess_file_lock", fake_lock),
        patch("scansort.pipeline.ocr_backfill.AuditLogger") as audit_cls,
    ):
        audit_cls.return_value.log_scan.side_effect = fake_log_scan
        result = run_ocr_backfill(cfg, app_dir)

    assert state["free_during_ocr"] is True
    assert state["held_during_audit"] is True
    assert result.processed == [pdf.resolve()]
    assert pdf.read_bytes() == b"%PDF-1.4 scan plus text layer"


def test_backfill_routes_failure_when_ocr_raises(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "bill.pdf")
    app_dir = tmp_path / "app"

    with (
        patch("scansort.pipeline.ocr_backfill.needs_ocr", return_value=True),
        patch(
            "scansort.pipeline.ocr_backfill.ocr_pdf_inplace",
            side_effect=OcrError("engine error"),
        ),
        patch("scansort.pipeline.ocr_backfill.notify_filing_failed") as notify,
    ):
        result = run_ocr_backfill(cfg, app_dir)

    assert result.failed == [pdf.resolve()]
    assert not pdf.exists()
    assert (cfg.documents_root / "_Review_Needed" / "bill.pdf").exists()
    notify.assert_called_once()


def test_backfill_dry_run_does_not_route_failures(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "corrupt.pdf")
    app_dir = tmp_path / "app"

    with patch(
        "scansort.pipeline.ocr_backfill.needs_ocr",
        side_effect=OcrError("unreadable"),
    ):
        result = run_ocr_backfill(cfg, app_dir, dry_run=True)

    assert result.failed == [pdf.resolve()]
    assert pdf.exists(), "dry run must never move files"
    assert not (cfg.documents_root / "_Review_Needed" / "corrupt.pdf").exists()


def test_backfill_swallows_route_failure_oserror(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    _write_pdf(cfg.documents_root / "corrupt.pdf")
    app_dir = tmp_path / "app"

    with (
        patch(
            "scansort.pipeline.ocr_backfill.needs_ocr",
            side_effect=OcrError("unreadable"),
        ),
        patch("scansort.core.fs.os.replace", side_effect=OSError(18, "other drive")),
        patch("scansort.core.fs._copy_complete", side_effect=OSError("disk full")),
    ):
        result = run_ocr_backfill(cfg, app_dir)

    assert result.failed  # recorded, but the walk did not crash


def test_backfill_failure_route_cleans_partial_destination(tmp_path: Path):
    """A mid-copy failure during routing must not leave a corrupt destination."""
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "corrupt.pdf")
    app_dir = tmp_path / "app"

    def fake_move(src, dst):
        Path(dst).write_bytes(b"%PDF-1.4 partial copy")
        raise OSError("interrupted")

    with (
        patch(
            "scansort.pipeline.ocr_backfill.needs_ocr",
            side_effect=OcrError("unreadable"),
        ),
        patch("scansort.core.fs.os.replace", side_effect=OSError(18, "other drive")),
        patch("scansort.core.fs._copy_complete", side_effect=fake_move),
    ):
        result = run_ocr_backfill(cfg, app_dir)

    review_dir = cfg.documents_root / "_Review_Needed"
    assert list(review_dir.glob("*.pdf")) == []
    assert result.failed == [pdf.resolve()]


def test_backfill_walk_skips_symlink_escaping_documents_root(tmp_path: Path):
    """An in-root file symlink pointing outside must never be rewritten."""
    cfg = _make_cfg(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.pdf"
    secret.write_bytes(b"%PDF-1.4 secret")
    review_dir = cfg.documents_root / "_Review_Needed"
    review_dir.mkdir()
    try:
        (review_dir / "pending.pdf").symlink_to(secret)
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment")
    app_dir = tmp_path / "app"

    with (
        patch("scansort.pipeline.ocr_backfill.needs_ocr") as fake_needs,
        patch("scansort.pipeline.ocr_backfill.ocr_pdf_inplace") as fake_ocr,
    ):
        result = run_ocr_backfill(cfg, app_dir)

    fake_needs.assert_not_called()
    fake_ocr.assert_not_called()
    assert secret.read_bytes() == b"%PDF-1.4 secret"
    assert result.processed == []
    assert result.candidates == []


def test_backfill_external_target_records_empty_relative_folder(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    external = _write_pdf(tmp_path / "elsewhere" / "bill.pdf")
    app_dir = tmp_path / "app"

    with (
        patch("scansort.pipeline.ocr_backfill.needs_ocr", return_value=True),
        patch(
            "scansort.pipeline.ocr_backfill.ocr_pdf_inplace",
            side_effect=_write_ocr_output_80,
        ),
    ):
        result = run_ocr_backfill(cfg, app_dir, targets=[external])

    assert result.processed == [external.resolve()]
    record = _read_history(app_dir)[-1]
    assert record["destination_folder"] == ""


def test_backfill_root_level_target_records_empty_relative_folder(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "bill.pdf")
    app_dir = tmp_path / "app"

    with (
        patch("scansort.pipeline.ocr_backfill.needs_ocr", return_value=True),
        patch(
            "scansort.pipeline.ocr_backfill.ocr_pdf_inplace",
            side_effect=_write_ocr_output_80,
        ),
    ):
        result = run_ocr_backfill(cfg, app_dir, targets=[pdf])

    assert result.processed == [pdf.resolve()]
    record = _read_history(app_dir)[-1]
    assert record["destination_folder"] == ""


def test_backfill_continues_after_ocr_oserror(tmp_path: Path):
    """A per-file OSError must neither abort the walk nor move the PDF (invariant U)."""
    cfg = _make_cfg(tmp_path)
    bad = _write_pdf(cfg.documents_root / "a.pdf")
    good = _write_pdf(cfg.documents_root / "b.pdf")
    app_dir = tmp_path / "app"

    def fake_ocr(path, language="eng", output_path=None):
        if path.name == "a.pdf":
            raise OSError("disk full")
        target = output_path or path
        target.write_bytes(b"%PDF-1.4 scan plus text")
        return target, 77.0

    with (
        patch("scansort.pipeline.ocr_backfill.needs_ocr", return_value=True),
        patch("scansort.pipeline.ocr_backfill.ocr_pdf_inplace", side_effect=fake_ocr),
        patch("scansort.pipeline.ocr_backfill.notify_filing_failed"),
    ):
        result = run_ocr_backfill(cfg, app_dir)

    assert result.failed == [bad.resolve()]
    assert result.processed == [good.resolve()]
    assert bad.exists()
    assert not (cfg.documents_root / "_Review_Needed").exists()


def test_backfill_continues_after_needs_ocr_oserror(tmp_path: Path):
    """A transient stat failure on one candidate must not abort the walk."""
    cfg = _make_cfg(tmp_path)
    bad = _write_pdf(cfg.documents_root / "a.pdf")
    good = _write_pdf(cfg.documents_root / "b.pdf")
    app_dir = tmp_path / "app"

    def fake_needs(path, *args, **kwargs):
        if path == bad.resolve():
            raise OSError("transient lock")
        return True

    with (
        patch("scansort.pipeline.ocr_backfill.needs_ocr", side_effect=fake_needs),
        patch(
            "scansort.pipeline.ocr_backfill.ocr_pdf_inplace",
            side_effect=_write_ocr_output,
        ),
        patch("scansort.pipeline.ocr_backfill.notify_filing_failed"),
    ):
        result = run_ocr_backfill(cfg, app_dir)

    assert result.failed == [bad.resolve()]
    assert result.processed == [good.resolve()]


def test_backfill_does_not_audit_when_no_text_embedded(tmp_path: Path):
    """A PDF where tesseract finds no words is left unchanged, not audited."""
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "blank.pdf")
    app_dir = tmp_path / "app"
    printed: list[str] = []

    with (
        patch("scansort.pipeline.ocr_backfill.needs_ocr", return_value=True),
        patch(
            "scansort.pipeline.ocr_backfill.ocr_pdf_inplace",
            return_value=(pdf.resolve(), None),
        ),
    ):
        result = run_ocr_backfill(cfg, app_dir, progress=printed.append)

    assert result.processed == []
    assert result.failed == []
    assert not (app_dir / "history.jsonl").exists()
    assert pdf.read_bytes() == b"%PDF-1.4 scan"
    assert any("No searchable text" in line for line in printed)


def test_backfill_reads_each_pdf_once_and_leaves_out_the_review_folder(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "Finances" / "scan.pdf")
    review_dir = cfg.documents_root / "_Review_Needed"
    review_dir.mkdir(parents=True)
    _write_pdf(review_dir / "ignored_review.pdf")
    app_dir = tmp_path / "app"

    def _fake_ocr(src, *, language=None, output_path=None):
        if output_path is not None:
            output_path.write_bytes(b"%PDF-1.4 ocr")
        return (pdf.resolve(), 95.0)

    with (
        patch(
            "scansort.pipeline.ocr_backfill.needs_ocr", return_value=True
        ) as mock_needs,
        patch(
            "scansort.pipeline.ocr_backfill.ocr_pdf_inplace",
            side_effect=_fake_ocr,
        ),
    ):
        result = run_ocr_backfill(cfg, app_dir)

    assert result.processed == [pdf.resolve()]
    # Only the non-review PDF should be inspected (pruned _Review_Needed never scanned).
    mock_needs.assert_called_once_with(pdf.resolve())


@contextmanager
def _faked_ocr(*, needs_ocr: object = None, ocr: object = None) -> Iterator[MagicMock]:
    """Patch both OCR steps; by default every PDF needs OCR and gets a text layer."""
    with (
        patch(
            "scansort.pipeline.ocr_backfill.needs_ocr",
            side_effect=needs_ocr or (lambda _pdf: True),
        ),
        patch(
            "scansort.pipeline.ocr_backfill.ocr_pdf_inplace",
            side_effect=ocr or _write_ocr_output,
        ) as fake_ocr,
    ):
        yield fake_ocr


@contextmanager
def _faked_tesseract(*words: str) -> Iterator[None]:
    """Run the real OCR step with an engine that finds *words* on every page."""
    engine = MagicMock()
    engine.Output.DICT = "dict"
    engine.image_to_data.return_value = {
        "text": list(words),
        "conf": ["90"] * len(words),
        **{side: [10] * len(words) for side in ("left", "top", "width", "height")},
    }
    with (
        patch(
            "scansort.document.ocr.resolve_tesseract_cmd",
            return_value=Path("/usr/bin/tesseract"),
        ),
        patch("scansort.document.ocr.pytesseract", engine),
    ):
        yield


def _scanned_pdf() -> bytes:
    jpeg = io.BytesIO()
    Image.effect_noise((300, 400), 50).convert("RGB").save(jpeg, "JPEG")
    return img2pdf.convert(jpeg.getvalue())


def _encrypt(pdf: Path, user_password: str) -> None:
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf.read_bytes())))
    writer.encrypt(user_password=user_password, owner_password="owner")
    writer.write(pdf)


@pytest.mark.parametrize("new", [b"%PDF-1.4 scan with a new note", b"%PDF-1.4 scam"])
def test_backfill_keeps_changes_saved_while_ocr_runs(tmp_path: Path, new: bytes):
    """Even if size and time stay the same: USB sticks count time in 2-second steps."""
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "lease.pdf")
    before = pdf.stat()
    printed: list[str] = []

    def ocr(path, language="eng", output_path=None):
        pdf.write_bytes(new)
        os.utime(pdf, ns=(before.st_atime_ns, before.st_mtime_ns))
        return _write_ocr_output(path, language, output_path)

    with _faked_ocr(ocr=ocr):
        result = run_ocr_backfill(cfg, tmp_path / "app", progress=printed.append)

    assert pdf.read_bytes() == new
    assert result.processed == []
    assert printed == ["Changed during OCR (left unchanged): lease.pdf"]
    assert not (tmp_path / "app" / "history.jsonl").exists()
    assert list(cfg.documents_root.iterdir()) == [pdf]


@pytest.mark.parametrize("share", [0.0, 0.6])
def test_backfill_leaves_a_pdf_that_is_being_saved_in_its_folder(
    tmp_path: Path, share: float
):
    """Half a new version is unreadable, but that is no reason to move it to review."""
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "lease.pdf", _scanned_pdf())
    new = _scanned_pdf()
    unfinished = new[: int(len(new) * share)]
    printed: list[str] = []
    real_ocr = ocr_backfill.ocr_pdf_inplace

    def ocr(path, **options):
        outcome = real_ocr(path, **options)
        pdf.write_bytes(unfinished)
        return outcome

    with (
        _faked_tesseract("Invoice"),
        patch("scansort.pipeline.ocr_backfill.ocr_pdf_inplace", side_effect=ocr),
    ):
        result = run_ocr_backfill(cfg, tmp_path / "app", progress=printed.append)

    assert printed == ["Changed during OCR (left unchanged): lease.pdf"]
    assert pdf.read_bytes() == unfinished
    assert result.failed == []
    assert not (tmp_path / "app" / "history.jsonl").exists()


@pytest.mark.parametrize("hashed", ["output", "recheck"])
def test_backfill_keeps_changes_saved_just_before_the_replace(
    tmp_path: Path, hashed: str
):
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "lease.pdf", _scanned_pdf())
    new = _scanned_pdf()
    seen: list[Path] = []
    real_hash = ocr_backfill.compute_file_sha256

    def hash_and_save(path):
        digest = real_hash(path)
        seen.append(path)
        if (hashed == "output" and path != pdf) or (
            hashed == "recheck" and seen.count(pdf) == 2
        ):
            _write_pdf(tmp_path / "saved", new).replace(pdf)
        return digest

    with (
        _faked_tesseract("Invoice"),
        patch(
            "scansort.pipeline.ocr_backfill.compute_file_sha256",
            side_effect=hash_and_save,
        ),
    ):
        result = run_ocr_backfill(cfg, tmp_path / "app")

    assert pdf.read_bytes() == new
    assert result.processed == []


def test_backfill_does_not_move_a_pdf_that_was_completed_meanwhile(
    tmp_path: Path, toasts
):
    """A filing from another drive shows an empty file until its copy is complete."""
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "Bills" / "bill.pdf", b"")
    complete = _scanned_pdf()
    printed: list[str] = []

    @contextmanager
    def lock_that_the_filing_held(_path):
        pdf.write_bytes(complete)
        yield

    with patch(
        "scansort.pipeline.ocr_backfill.interprocess_file_lock",
        lock_that_the_filing_held,
    ):
        result = run_ocr_backfill(cfg, tmp_path / "app", progress=printed.append)

    assert pdf.read_bytes() == complete
    assert result.failed == [pdf.resolve()]
    assert printed[0].endswith("; not moved")
    assert not (tmp_path / "app" / "history.jsonl").exists()
    toasts.assert_called_once()


@pytest.mark.parametrize("error", [OSError("network name"), OcrError("unreadable")])
def test_backfill_continues_when_the_documents_folder_drops_out_for_a_moment(
    tmp_path: Path, error: Exception
):
    """Path.resolve() raises on Windows while a network share is unreachable."""
    cfg = _make_cfg(tmp_path)
    first, second = (
        _write_pdf(cfg.documents_root / name) for name in ("a.pdf", "b.pdf")
    )
    current: list[Path] = []
    real_resolve = Path.resolve

    def needs_ocr(pdf: Path) -> bool:
        current[:] = [pdf]
        if pdf == first:
            raise error
        return True

    def resolve(path: Path, strict: bool = False) -> Path:
        if current == [first] and path == cfg.documents_root:
            raise OSError("The specified network name is no longer available")
        return real_resolve(path, strict)

    with _faked_ocr(needs_ocr=needs_ocr), patch.object(Path, "resolve", resolve):
        result = run_ocr_backfill(cfg, tmp_path / "app")

    assert (result.failed, result.processed) == ([first], [second])


@pytest.mark.parametrize("confidence", [90.0, None])
def test_backfill_survives_progress_that_cannot_be_printed(
    tmp_path: Path, confidence: float | None
):
    cfg = _make_cfg(tmp_path)
    pdfs = [_write_pdf(cfg.documents_root / name) for name in ("a.pdf", "b.pdf")]

    def ocr(path, language="eng", output_path=None):
        return _write_ocr_output(path, language, output_path)[0], confidence

    def progress(_line: str) -> None:
        raise BrokenPipeError("the reader has quit")

    with _faked_ocr(ocr=ocr) as fake_ocr:
        result = run_ocr_backfill(cfg, tmp_path / "app", progress=progress)

    assert fake_ocr.call_count == 2
    assert result.failed == []
    assert all(pdf.exists() for pdf in pdfs)


def test_backfill_continues_after_a_damaged_pdf(tmp_path: Path):
    """The page tree of an interrupted download is missing, not its header."""
    cfg = _make_cfg(tmp_path)
    scan = _scanned_pdf()
    damaged = _write_pdf(cfg.documents_root / "a.pdf", scan[: len(scan) * 6 // 10])
    good = [_write_pdf(cfg.documents_root / n, scan) for n in ("b.pdf", "c.pdf")]

    with _faked_tesseract("Statement for March 2026"):
        result = run_ocr_backfill(cfg, tmp_path / "app")

    assert result.failed == [damaged.resolve()]
    assert result.processed == [pdf.resolve() for pdf in good]


def test_backfill_stops_when_the_engine_cannot_be_used(tmp_path: Path):
    """Otherwise a broken engine would move every scanned PDF to review."""
    cfg = _make_cfg(tmp_path)
    pdfs = [_write_pdf(cfg.documents_root / name) for name in ("a.pdf", "b.pdf")]

    with (
        _faked_ocr(ocr=OcrUnavailableError("tesseract cannot be used")) as fake_ocr,
        pytest.raises(OcrUnavailableError),
    ):
        run_ocr_backfill(cfg, tmp_path / "app")

    fake_ocr.assert_called_once()
    assert sorted(cfg.documents_root.iterdir()) == pdfs


def test_backfill_leaves_signed_pdfs_alone(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    content = b"%PDF-1.4 /ByteRange [0 10 20 30]"
    signed = _write_pdf(cfg.documents_root / "contract.pdf", content)
    printed: list[str] = []

    with _faked_ocr() as fake_ocr:
        result = run_ocr_backfill(cfg, tmp_path / "app", progress=printed.append)

    fake_ocr.assert_not_called()
    assert signed.read_bytes() == content
    assert (result.signed, result.skipped, result.failed) == (1, 0, [])
    assert printed == ["Digitally signed (left unchanged): contract.pdf"]


def test_backfill_leaves_password_protected_pdf_in_its_folder(tmp_path: Path, toasts):
    cfg = _make_cfg(tmp_path)
    locked = _write_pdf(cfg.documents_root / "Payslips" / "a.pdf", _scanned_pdf())
    _encrypt(locked, user_password="secret")
    other = _write_pdf(cfg.documents_root / "Payslips" / "b.pdf", _scanned_pdf())

    with _faked_tesseract("Invoice"):
        result = run_ocr_backfill(cfg, tmp_path / "app", limit=1)

    assert locked.exists()
    assert result.failed == [locked.resolve()]
    assert result.processed == [other.resolve()]  # the locked PDF did not count
    assert [row["status"] for row in _read_history(tmp_path / "app")] == [
        "OCR_BACKFILLED"
    ]
    toasts.assert_called_once()
    assert toasts.call_args.kwargs == {
        "folder_path": locked.parent,
        "log_path": tmp_path / "app" / "scansort.log",
    }
    message = toasts.call_args.args[1]
    assert "a.pdf" in message
    assert "not moved" in message
    assert "password" in message


@pytest.mark.parametrize("failing_step", ["read", "ocr", "replace"])
def test_backfill_leaves_pdf_in_its_folder_after_a_disk_error(
    tmp_path: Path, failing_step: str
):
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "Home" / "lease.pdf")
    denied = PermissionError("used by another program")
    replace = os.replace

    def unreadable(_pdf: Path) -> bool:
        raise OcrError("lease.pdf is unreadable") from denied

    def replace_all_but_the_pdf(source: Path, target: Path) -> None:
        if Path(target) == pdf:
            raise denied
        replace(source, target)

    needs_ocr = unreadable if failing_step == "read" else None
    ocr = OSError(errno.ENOSPC, "Disk full") if failing_step == "ocr" else None
    with (
        _faked_ocr(needs_ocr=needs_ocr, ocr=ocr),
        patch("os.replace", side_effect=replace_all_but_the_pdf),
    ):
        result = run_ocr_backfill(cfg, tmp_path / "app")

    assert result.failed == [pdf.resolve()]
    assert [p for p in cfg.documents_root.rglob("*") if p.is_file()] == [pdf]
    assert not (tmp_path / "app" / "history.jsonl").exists()


def test_backfill_never_moves_a_pdf_from_outside_the_documents_folder(
    tmp_path: Path, toasts
):
    cfg = _make_cfg(tmp_path)
    external = _write_pdf(tmp_path / "usb" / "download.pdf")
    printed: list[str] = []

    with _faked_ocr(needs_ocr=OcrError("unreadable")):
        result = run_ocr_backfill(
            cfg, tmp_path / "app", targets=[external], progress=printed.append
        )

    assert external.exists()
    assert result.failed == [external.resolve()]
    assert list(cfg.documents_root.iterdir()) == []
    assert printed == ["FAILED: download.pdf (unreadable); not moved"]
    toasts.assert_called_once()


def test_backfill_explains_why_a_pdf_in_review_is_skipped(tmp_path: Path, toasts):
    cfg = _make_cfg(tmp_path)
    pending = _write_pdf(cfg.documents_root / "_Review_Needed" / "scan.pdf")
    printed: list[str] = []

    with _faked_ocr() as fake_ocr:
        result = run_ocr_backfill(
            cfg, tmp_path / "app", targets=[pending], progress=printed.append
        )

    fake_ocr.assert_not_called()
    assert result.in_review == [pending]
    assert printed == [
        "Skipped: scan.pdf is waiting in _Review_Needed. "
        "File it first with 'scansort review'."
    ]
    assert toasts.call_args.args[1] == printed[0]
    assert toasts.call_args.kwargs == {"folder_path": pending.parent, "log_path": None}


@pytest.mark.parametrize("fallback_folder", ["_Review_Needed", "Admin/To Review"])
def test_backfill_names_the_review_folder_of_a_failed_pdf(
    tmp_path: Path, caplog, fallback_folder: str
):
    cfg = _make_cfg(tmp_path, fallback_folder=fallback_folder)
    pdf = _write_pdf(cfg.documents_root / "Utilities" / "statement.pdf")
    printed: list[str] = []

    with (
        _faked_ocr(needs_ocr=OcrError("unreadable")),
        caplog.at_level(logging.INFO, logger="scansort.pipeline.ocr_backfill"),
    ):
        for dry_run in (True, False):
            run_ocr_backfill(
                cfg, tmp_path / "app", dry_run=dry_run, progress=printed.append
            )
            assert pdf.exists() is dry_run

    place = f"{fallback_folder}/statement.pdf"
    assert printed == [
        f"FAILED: statement.pdf (unreadable); would move to {place}",
        f"FAILED: statement.pdf (unreadable); moved to {place}",
    ]
    assert str((cfg.documents_root / place).resolve()) in caplog.text
    row = _read_history(tmp_path / "app")[-1]
    assert row["destination_folder"] == fallback_folder


def test_backfill_uses_short_and_unique_temporary_names(tmp_path: Path):
    """A name derived from the PDF can exceed the limit of the file system."""
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "electricity_bill.pdf")

    with _faked_ocr() as fake_ocr:
        for _ in range(2):
            result = run_ocr_backfill(cfg, tmp_path / "app")
            assert result.processed == [pdf.resolve()]

    names = {call.kwargs["output_path"].name for call in fake_ocr.call_args_list}
    assert len(names) == 2
    assert max(map(len, names)) <= 15


def test_backfill_continues_when_a_temporary_file_cannot_be_deleted(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    for name in ("a.pdf", "b.pdf"):
        _write_pdf(cfg.documents_root / name)

    with (
        _faked_ocr(),
        patch.object(Path, "unlink", side_effect=PermissionError("in use")),
    ):
        result = run_ocr_backfill(cfg, tmp_path / "app")

    assert [pdf.name for pdf in result.processed] == ["a.pdf", "b.pdf"]


def test_backfill_walk_skips_hidden_and_trash_entries(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    bill = _write_pdf(cfg.documents_root / "bill.pdf")
    companion = _write_pdf(cfg.documents_root / "._bill.pdf")
    _write_pdf(cfg.documents_root / ".Trash-1000" / "files" / "old.pdf")
    _write_pdf(cfg.documents_root / "$RECYCLE.BIN" / "x.pdf")

    with _faked_ocr():
        walked = run_ocr_backfill(cfg, tmp_path / "app", dry_run=True)
        named = run_ocr_backfill(
            cfg, tmp_path / "app", targets=[companion], dry_run=True
        )

    assert walked.candidates == [bill.resolve()]
    assert named.candidates == [companion.resolve()]


def test_backfill_limit_ignores_pdfs_without_recognisable_text(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    for name in ("a.pdf", "b.pdf", "c.pdf"):
        _write_pdf(cfg.documents_root / name)

    def ocr(path, language="eng", output_path=None):
        target, confidence = _write_ocr_output(path, language, output_path)
        return target, None if path.name == "a.pdf" else confidence

    with _faked_ocr(ocr=ocr):
        result = run_ocr_backfill(cfg, tmp_path / "app", limit=1)

    assert [pdf.name for pdf in result.processed] == ["b.pdf"]


def test_backfill_adds_only_one_text_layer_to_a_page_with_few_words(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "back.pdf", _scanned_pdf())

    with _faked_tesseract("Page", "2"):
        first = run_ocr_backfill(cfg, tmp_path / "app")
        content = pdf.read_bytes()
        second = run_ocr_backfill(cfg, tmp_path / "app")

    assert first.processed == [pdf.resolve()]
    assert (second.processed, second.skipped) == ([], 1)
    assert pdf.read_bytes() == content


@pytest.mark.parametrize("restricted", [True, False])
def test_backfill_tells_when_it_removes_copy_and_print_restrictions(
    tmp_path: Path, caplog, restricted: bool
):
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "statement.pdf", _scanned_pdf())
    if restricted:
        _encrypt(pdf, user_password="")
    printed: list[str] = []

    with _faked_tesseract("Invoice"):
        result = run_ocr_backfill(cfg, tmp_path / "app", progress=printed.append)

    assert result.processed == [pdf.resolve()]
    assert result.unlocked == int(restricted)
    line = "Copy and print restrictions removed: statement.pdf"
    assert (line in printed) is restricted
    assert ("restrictions removed" in caplog.text) is restricted


def test_backfill_records_a_failed_pdf_while_it_holds_the_lock(
    tmp_path: Path, monkeypatch
):
    from scansort.logging.audit import AuditLogger

    cfg = _make_cfg(tmp_path)
    _write_pdf(cfg.documents_root / "bill.pdf")
    held: list[bool] = []
    recorded: list[tuple[str, bool]] = []

    @contextmanager
    def tracking_lock(_path):
        held.append(True)
        try:
            yield
        finally:
            held.pop()

    def log_scan(_self, entry):
        recorded.append((entry["status"], bool(held)))
        return True

    monkeypatch.setattr(
        "scansort.pipeline.ocr_backfill.interprocess_file_lock", tracking_lock
    )
    monkeypatch.setattr(AuditLogger, "log_scan", log_scan)
    with _faked_ocr(ocr=OcrError("engine error")):
        run_ocr_backfill(cfg, tmp_path / "app")

    assert recorded == [("FAILED", True)]


@pytest.mark.skipif(os.name == "nt", reason="Windows has no permission bits")
@pytest.mark.parametrize("mode", [0o600, 0o640, 0o644])
def test_backfill_keeps_the_permissions_of_the_document(tmp_path: Path, mode: int):
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "bill.pdf")
    pdf.chmod(mode)

    with _faked_ocr():
        run_ocr_backfill(cfg, tmp_path / "app")

    assert pdf.read_bytes() == b"%PDF-1.4 scan plus text layer"
    assert pdf.stat().st_mode & 0o777 == mode


@pytest.mark.skipif(os.name == "nt", reason="Windows has no permission bits")
def test_backfill_keeps_its_temporary_copy_private(tmp_path: Path):
    """The copy can wait for the lock for minutes, or stay when the run is killed."""
    cfg = _make_cfg(tmp_path)
    pdf = _write_pdf(cfg.documents_root / "payslip.pdf", _scanned_pdf())
    pdf.chmod(0o600)
    modes: list[int] = []

    @contextmanager
    def busy_lock(_path):
        modes.extend(
            copy.stat().st_mode & 0o777 for copy in cfg.documents_root.glob(".*.tmp")
        )
        yield

    with (
        _faked_tesseract("Payslip"),
        patch("scansort.pipeline.ocr_backfill.interprocess_file_lock", busy_lock),
    ):
        run_ocr_backfill(cfg, tmp_path / "app")

    assert modes == [0o600]
