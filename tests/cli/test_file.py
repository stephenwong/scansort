"""Unit tests for 'scansort file' direct CLI filing subcommand."""

import argparse
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scansort.classification.models import DocumentClassification
from scansort.cli.file_cmd import handle_file
from scansort.core.config import AppConfig
from scansort.pipeline.coordinator import ScanSortPipeline


def test_handle_file_single_success(tmp_path: Path, capsys):
    test_pdf = tmp_path / "invoice.pdf"
    test_pdf.write_bytes(b"%PDF-1.4 test")

    dest_pdf = tmp_path / "Documents" / "Finance" / "260912_Invoice.pdf"
    dest_pdf.parent.mkdir(parents=True)
    dest_pdf.write_bytes(b"%PDF-1.4 test")

    mock_cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )

    mock_pipeline = MagicMock()
    mock_pipeline.process_file.return_value = dest_pdf

    with (
        patch("scansort.cli.file_cmd._load_config_or_exit", return_value=mock_cfg),
        patch("scansort.cli.file_cmd.get_api_key", return_value="AIzaSyDummyKey123"),
        patch("scansort.cli.file_cmd.ScanSortPipeline", return_value=mock_pipeline),
    ):
        parsed = argparse.Namespace(
            files=[test_pdf],
            copy=False,
            dry_run=False,
        )
        exit_code = handle_file(parsed)

    assert exit_code == 0
    mock_pipeline.process_file.assert_called_once_with(
        test_pdf.resolve(), preserve_source=False
    )
    captured = capsys.readouterr()
    assert "Filed: invoice.pdf ->" in captured.out
    assert "260912_Invoice.pdf" in captured.out


def test_handle_file_copy_flag(tmp_path: Path, capsys):
    test_pdf = tmp_path / "receipt.jpg"
    test_pdf.write_bytes(b"\xff\xd8\xff test")

    dest_pdf = tmp_path / "Documents" / "Receipts" / "260912_Receipt.pdf"
    dest_pdf.parent.mkdir(parents=True)
    dest_pdf.write_bytes(b"%PDF-1.4 test")

    mock_cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )

    mock_pipeline = MagicMock()
    mock_pipeline.process_file.return_value = dest_pdf

    with (
        patch("scansort.cli.file_cmd._load_config_or_exit", return_value=mock_cfg),
        patch("scansort.cli.file_cmd.get_api_key", return_value="AIzaSyDummyKey123"),
        patch("scansort.cli.file_cmd.ScanSortPipeline", return_value=mock_pipeline),
    ):
        parsed = argparse.Namespace(
            files=[test_pdf],
            copy=True,
            dry_run=False,
        )
        exit_code = handle_file(parsed)

    assert exit_code == 0
    mock_pipeline.process_file.assert_called_once_with(
        test_pdf.resolve(), preserve_source=True
    )


def test_handle_file_multiple_files(tmp_path: Path):
    f1 = tmp_path / "doc1.pdf"
    f2 = tmp_path / "doc2.pdf"
    f1.write_bytes(b"%PDF-1.4 1")
    f2.write_bytes(b"%PDF-1.4 2")

    mock_cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )

    mock_pipeline = MagicMock()
    mock_pipeline.process_file.side_effect = [
        tmp_path / "out1.pdf",
        tmp_path / "out2.pdf",
    ]

    with (
        patch("scansort.cli.file_cmd._load_config_or_exit", return_value=mock_cfg),
        patch("scansort.cli.file_cmd.get_api_key", return_value="AIzaSyDummyKey123"),
        patch("scansort.cli.file_cmd.ScanSortPipeline", return_value=mock_pipeline),
    ):
        parsed = argparse.Namespace(
            files=[f1, f2],
            copy=False,
            dry_run=False,
        )
        exit_code = handle_file(parsed)

    assert exit_code == 0
    assert mock_pipeline.process_file.call_count == 2


def test_handle_file_missing_api_key(tmp_path: Path, capsys):
    test_pdf = tmp_path / "doc.pdf"
    test_pdf.write_bytes(b"%PDF-1.4")

    mock_cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )

    with (
        patch("scansort.cli.file_cmd._load_config_or_exit", return_value=mock_cfg),
        patch("scansort.cli.file_cmd.get_api_key", return_value=None),
    ):
        parsed = argparse.Namespace(
            files=[test_pdf],
            copy=False,
            dry_run=False,
        )
        exit_code = handle_file(parsed)

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "Gemini API key not configured" in captured.err


def test_handle_file_nonexistent_path(tmp_path: Path, capsys):
    mock_cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )

    with (
        patch("scansort.cli.file_cmd._load_config_or_exit", return_value=mock_cfg),
        patch("scansort.cli.file_cmd.get_api_key", return_value="AIzaSyDummyKey123"),
    ):
        parsed = argparse.Namespace(
            files=[tmp_path / "ghost.pdf"],
            copy=False,
            dry_run=False,
        )
        exit_code = handle_file(parsed)

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "File not found: ghost.pdf" in captured.err


def test_handle_file_unsupported_extension(tmp_path: Path, capsys):
    unsupported = tmp_path / "notes.txt"
    unsupported.write_text("Hello")

    mock_cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )

    with (
        patch("scansort.cli.file_cmd._load_config_or_exit", return_value=mock_cfg),
        patch("scansort.cli.file_cmd.get_api_key", return_value="AIzaSyDummyKey123"),
    ):
        parsed = argparse.Namespace(
            files=[unsupported],
            copy=False,
            dry_run=False,
        )
        exit_code = handle_file(parsed)

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "Unsupported file type: .txt" in captured.err


def test_handle_file_config_error(tmp_path: Path):
    with patch("scansort.cli.file_cmd._load_config_or_exit", return_value=None):
        parsed = argparse.Namespace(
            files=[tmp_path / "test.pdf"],
            copy=False,
            dry_run=False,
        )
        assert handle_file(parsed) == 1


def test_handle_file_pipeline_failure(tmp_path: Path, capsys):
    test_pdf = tmp_path / "doc.pdf"
    test_pdf.write_bytes(b"%PDF-1.4")

    mock_cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )

    mock_pipeline = MagicMock()
    mock_pipeline.process_file.return_value = None

    with (
        patch("scansort.cli.file_cmd._load_config_or_exit", return_value=mock_cfg),
        patch("scansort.cli.file_cmd.get_api_key", return_value="AIzaSyDummyKey123"),
        patch("scansort.cli.file_cmd.ScanSortPipeline", return_value=mock_pipeline),
    ):
        parsed = argparse.Namespace(
            files=[test_pdf],
            copy=False,
            dry_run=False,
        )
        exit_code = handle_file(parsed)

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "Failed to file: doc.pdf" in captured.err


def test_handle_file_empty_files_list(tmp_path: Path, capsys):
    mock_cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )

    with (
        patch("scansort.cli.file_cmd._load_config_or_exit", return_value=mock_cfg),
        patch("scansort.cli.file_cmd.get_api_key", return_value="AIzaSyDummyKey123"),
    ):
        parsed = argparse.Namespace(
            files=[],
            copy=False,
            dry_run=False,
        )
        assert handle_file(parsed) == 1
    captured = capsys.readouterr()
    assert "No files specified" in captured.err


def test_handle_file_dry_run_output(tmp_path: Path, capsys):
    """Dry-run must label output as simulated, never as a real filing."""
    test_pdf = tmp_path / "doc.pdf"
    test_pdf.write_bytes(b"%PDF-1.4")

    mock_cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )

    mock_pipeline = MagicMock()
    mock_pipeline.process_file.return_value = tmp_path / "Documents" / "doc.pdf"

    with (
        patch("scansort.cli.file_cmd._load_config_or_exit", return_value=mock_cfg),
        patch("scansort.cli.file_cmd.get_api_key", return_value="AIzaSyDummyKey123"),
        patch("scansort.cli.file_cmd.ScanSortPipeline", return_value=mock_pipeline),
    ):
        parsed = argparse.Namespace(
            files=[test_pdf],
            copy=False,
            dry_run=True,
        )
        assert handle_file(parsed) == 0

    captured = capsys.readouterr()
    assert "[DRY RUN]" in captured.out
    assert "Filed:" not in captured.out
    assert "Preserved original" not in captured.out


def test_handle_file_dry_run_override(tmp_path: Path):
    test_pdf = tmp_path / "doc.pdf"
    test_pdf.write_bytes(b"%PDF-1.4")

    mock_cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
        dry_run=False,
    )

    mock_pipeline = MagicMock()
    mock_pipeline.process_file.return_value = tmp_path / "Documents" / "doc.pdf"

    with (
        patch("scansort.cli.file_cmd._load_config_or_exit", return_value=mock_cfg),
        patch("scansort.cli.file_cmd.get_api_key", return_value="AIzaSyDummyKey123"),
        patch(
            "scansort.cli.file_cmd.ScanSortPipeline", return_value=mock_pipeline
        ) as mock_init,
    ):
        parsed = argparse.Namespace(
            files=[test_pdf],
            copy=False,
            dry_run=True,
        )
        assert handle_file(parsed) == 0
        created_cfg = mock_init.call_args.kwargs["config"]
        assert created_cfg.dry_run is True


def test_handle_file_directory_reports_directory(tmp_path: Path, capsys):
    from scansort.cli.file_cmd import handle_file

    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    target = tmp_path / "a_directory"
    target.mkdir()
    with (
        patch("scansort.cli.file_cmd._load_config_or_exit", return_value=cfg),
        patch("scansort.cli.file_cmd.get_api_key", return_value="AIzaKey123"),
    ):
        code = handle_file(
            argparse.Namespace(files=[target], copy=False, dry_run=False)
        )
    err = capsys.readouterr().err
    assert code == 1
    assert "directory" in err


@pytest.mark.parametrize(
    ("api_key", "name", "expected"),
    [
        (None, "scan.pdf", "Gemini API key not configured"),
        ("AIzaSyDummyKey123", "ghost.pdf", "File not found: ghost.pdf"),
    ],
)
def test_handle_file_error_reaches_the_user_without_a_console(
    tmp_path: Path, monkeypatch, api_key: str | None, name: str, expected: str
):
    """The Explorer menu starts the app without output streams."""
    (tmp_path / "scan.pdf").write_bytes(b"%PDF-1.4")
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Documents"
    )
    monkeypatch.setattr("sys.stdout", None)
    monkeypatch.setattr("sys.stderr", None)
    with (
        patch("scansort.cli.file_cmd._load_config_or_exit", return_value=cfg),
        patch("scansort.cli.file_cmd.get_api_key", return_value=api_key),
        patch("scansort.cli.file_cmd.ScanSortPipeline"),
        patch("scansort.cli.config.show_toast") as show_toast,
    ):
        exit_code = handle_file(
            argparse.Namespace(files=[tmp_path / name], copy=False, dry_run=False)
        )

    assert exit_code == 1
    show_toast.assert_called_once()
    assert expected in show_toast.call_args.args[1]


def _file(cfg: AppConfig, pipeline, files: list[Path], *, dry_run: bool = False) -> int:
    with (
        patch("scansort.cli.file_cmd._load_config_or_exit", return_value=cfg),
        patch("scansort.cli.file_cmd.get_api_key", return_value="AIzaKey123"),
        patch("scansort.cli.file_cmd.ScanSortPipeline", return_value=pipeline),
    ):
        return handle_file(argparse.Namespace(files=files, copy=False, dry_run=dry_run))


def _three_files(tmp_path: Path) -> list[Path]:
    files = [tmp_path / name for name in ("a.pdf", "b.pdf", "c.pdf")]
    for file in files:
        file.write_bytes(b"%PDF-1.4")
    return files


@pytest.mark.parametrize("failing_step", ["process_file", "resolve"])
def test_handle_file_continues_after_a_file_that_raises(
    tmp_path: Path, monkeypatch, capsys, failing_step
):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    files = _three_files(tmp_path)
    secret = "AIzaSySuperSecretKey1234567890abcdef"
    error = OSError(f"network name is no longer available ({secret})")

    def process_file(path, preserve_source):
        if failing_step == "process_file" and path.name == "b.pdf":
            raise error
        return tmp_path / "Docs" / path.name

    pipeline = MagicMock()
    pipeline.process_file.side_effect = process_file
    real_resolve = Path.resolve

    def resolve(self, strict=False):
        if failing_step == "resolve" and self.name == "b.pdf":
            raise error
        return real_resolve(self, strict)

    monkeypatch.setattr(Path, "resolve", resolve)

    assert _file(cfg, pipeline, files) == 1
    out, err = capsys.readouterr()
    assert "Filed: a.pdf ->" in out
    assert "Filed: c.pdf ->" in out
    assert "Failed to file: b.pdf: network name is no longer available" in err
    assert secret not in err


def test_handle_file_failed_filing_reaches_the_user_without_a_console(
    tmp_path: Path, monkeypatch
):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    pipeline = MagicMock()
    pipeline.process_file.side_effect = OSError("Disk fault")
    toast = MagicMock()
    monkeypatch.setattr("scansort.cli.config.show_toast", toast)
    monkeypatch.setattr("sys.stdout", None)
    monkeypatch.setattr("sys.stderr", None)
    assert _file(cfg, pipeline, _three_files(tmp_path)[:1]) == 1
    toast.assert_called_once_with(
        "ScanSort", "Error: Failed to file: a.pdf: Disk fault"
    )


@pytest.mark.parametrize("dry_run", [False, True])
def test_handle_file_with_a_link_keeps_the_original(
    tmp_path: Path, minimal_pdf_bytes: bytes, dry_run
):
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Docs",
        dry_run=dry_run,
    )
    original = tmp_path / "Work" / "contract.pdf"
    original.parent.mkdir()
    original.write_bytes(minimal_pdf_bytes)
    link = tmp_path / "contract.pdf"
    try:
        link.symlink_to(original)
    except OSError:
        pytest.skip("symbolic links are not permitted here")
    classifier = MagicMock()
    classifier.classify_document.return_value = DocumentClassification(
        document_date="260901",
        description="Contract",
        target_folder="Work",
        confidence=0.95,
    )
    (tmp_path / "Docs" / "Work").mkdir(parents=True)
    pipeline = ScanSortPipeline(
        config=cfg, app_dir=tmp_path / "appdata", classifier=classifier
    )

    assert _file(cfg, pipeline, [link], dry_run=dry_run) == 0
    assert original.read_bytes() == minimal_pdf_bytes
    assert link.is_symlink() is dry_run
    filed = [p for p in (tmp_path / "Docs").rglob("*.pdf") if p.is_file()]
    assert len(filed) == (0 if dry_run else 1)


def test_handle_file_names_documents_that_were_not_filed(tmp_path: Path, capsys):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    review = cfg.documents_root / "_Review_Needed"
    pipeline = MagicMock()
    pipeline.process_file.side_effect = [
        cfg.documents_root / "Bills" / "a.pdf",
        review / "b.pdf",
        review / "Duplicates" / "c.pdf",
    ]
    assert _file(cfg, pipeline, _three_files(tmp_path)) == 0
    out = capsys.readouterr().out
    assert "Filed: a.pdf ->" in out
    assert "Needs review: b.pdf ->" in out
    assert "Duplicate: c.pdf ->" in out


def test_handle_file_continues_when_the_share_fails_after_a_filing(
    tmp_path: Path, monkeypatch, capsys
):
    """The document has been filed: this must be said, and the next one follows."""
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    pipeline = MagicMock()
    pipeline.process_file.side_effect = lambda path, preserve_source: (
        cfg.documents_root / path.stem / path.name
    )
    real_resolve = Path.resolve

    def resolve(self, strict=False):
        if self == cfg.documents_root / "b":
            raise OSError(64, "The specified network name is no longer available")
        return real_resolve(self, strict)

    monkeypatch.setattr(Path, "resolve", resolve)

    assert _file(cfg, pipeline, _three_files(tmp_path)) == 0
    out = capsys.readouterr().out
    assert "Filed: b.pdf ->" in out
    assert "Filed: c.pdf ->" in out


@pytest.mark.parametrize(
    ("filed", "exit_code", "message"),
    [
        (True, 0, "Simulated destination for a.pdf"),
        (False, 1, "Failed to file: a.pdf"),
    ],
)
def test_handle_file_dry_run_reaches_the_user_without_a_console(
    tmp_path: Path, monkeypatch, filed: bool, exit_code: int, message: str
):
    """In Dry-Run Mode the pipeline itself shows no notification."""
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs", dry_run=True
    )
    pipeline = MagicMock()
    pipeline.process_file.return_value = cfg.documents_root / "x.pdf" if filed else None
    monkeypatch.setattr("sys.stdout", None)
    monkeypatch.setattr("sys.stderr", None)
    with patch("scansort.cli.config.show_toast") as show_toast:
        assert _file(cfg, pipeline, _three_files(tmp_path)[:1]) == exit_code
    show_toast.assert_called_once()
    assert message in show_toast.call_args.args[1]


def test_handle_file_leaves_a_file_that_has_replaced_the_link(tmp_path: Path):
    """The classification takes a while, and the link is removed only after it."""
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    original, link = tmp_path / "original.pdf", tmp_path / "link.pdf"
    original.write_bytes(b"%PDF-1.4")
    try:
        link.symlink_to(original)
    except OSError:
        pytest.skip("symbolic links are not permitted here")

    def process_file(_path, preserve_source):
        link.unlink()
        link.write_bytes(b"a new document")
        return cfg.documents_root / "x.pdf"

    pipeline = MagicMock()
    pipeline.process_file.side_effect = process_file

    assert _file(cfg, pipeline, [link]) == 0
    assert link.read_bytes() == b"a new document"
