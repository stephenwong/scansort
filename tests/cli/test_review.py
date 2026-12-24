"""Unit tests for scansort.cli.review subcommand handler."""

import argparse
import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pypdf import PdfWriter

from scansort.cli.parser import build_parser
from scansort.cli.review import handle_review
from scansort.core.config import AppConfig
from scansort.pipeline.hasher import compute_file_sha256


def _create_dummy_pdf(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with open(path, "wb") as f:
        writer.write(f)
    return path


def test_parser_has_review_subcommand():
    parser = build_parser()
    args = parser.parse_args(["review", "--gui", "--limit", "5"])
    assert args.command == "review"
    assert args.gui is True
    assert args.limit == 5


def test_handle_review_empty_queue(tmp_path: Path, capsys):
    docs = tmp_path / "Documents"
    docs.mkdir()
    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    with patch("scansort.cli.review._load_config_or_exit", return_value=cfg):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        code = handle_review(args)

    assert code == 0
    captured = capsys.readouterr()
    assert "No documents currently require review" in captured.out


def test_handle_review_invalid_config_returns_1_not_crash(capsys):
    """A config failure surfaced as None must exit 1, not propagate a traceback."""
    with patch("scansort.cli.review._load_config_or_exit", return_value=None):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        code = handle_review(args)

    assert code == 1


def test_handle_review_cli_file_item(tmp_path: Path, monkeypatch, capsys):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    _create_dummy_pdf(review_dir / "260815_Dental_Receipt.pdf")

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    # Inputs:
    # 1: File to AI suggestion (or enter folder)
    # Target folder: Health/Dental
    # Date: (accept default)
    # Description: (accept default)
    # Hint: (accept default)
    inputs = iter(["2", "Health/Dental", "", "", ""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))

    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch(
            "scansort.cli.review.get_default_app_dir", return_value=tmp_path / "app_dir"
        ),
    ):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        code = handle_review(args)

    assert code == 0
    captured = capsys.readouterr()
    assert "Successfully filed" in captured.out or "Filed to" in captured.out
    dest_file = docs / "Health" / "Dental" / "260815_Dental_Receipt.pdf"
    assert dest_file.exists()


def test_handle_review_cli_dismiss_item(tmp_path: Path, monkeypatch, capsys):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "junk_scan.pdf")

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    # Choice 5: dismiss, confirm: y
    inputs = iter(["5", "y"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))

    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch(
            "scansort.cli.review.get_default_app_dir", return_value=tmp_path / "app_dir"
        ),
    ):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        code = handle_review(args)

    assert code == 0
    assert not pdf.exists()


def test_handle_review_gui_delegation(tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    _create_dummy_pdf(review_dir / "item.pdf")

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    mock_dialog = MagicMock()
    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch(
            "scansort.ui.review.open_review_dialog", return_value=mock_dialog
        ) as mock_open,
    ):
        args = argparse.Namespace(gui=True, cli=False, limit=None)
        code = handle_review(args)

    assert code == 0
    mock_open.assert_called_once()
    mock_dialog.mainloop.assert_called_once()


def test_handle_review_cli_skip_and_quit(tmp_path: Path, monkeypatch, capsys):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    _create_dummy_pdf(review_dir / "item1.pdf")
    _create_dummy_pdf(review_dir / "item2.pdf")

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    # item1: choice 3 (open), choice 4 (skip); item2: choice q (quit)
    inputs = iter(["3", "4", "q"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))

    opened = []
    monkeypatch.setattr(
        "scansort.cli.review.open_in_file_manager", lambda p: opened.append(p)
    )

    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch(
            "scansort.cli.review.get_default_app_dir", return_value=tmp_path / "app_dir"
        ),
    ):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        code = handle_review(args)

    assert code == 0
    assert len(opened) == 1
    captured = capsys.readouterr()
    assert "Skipped" in captured.out
    assert "Review session ended" in captured.out


def test_handle_review_cli_dismiss_cancelled_and_eof(
    tmp_path: Path, monkeypatch, capsys
):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "item.pdf")

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    # Dismiss cancel ('5' then 'n'), then EOF on next choice
    inputs = iter(["5", "n", EOFError()])

    def _mock_input(prompt=""):
        val = next(inputs)
        if isinstance(val, Exception):
            raise val
        return val

    monkeypatch.setattr("builtins.input", _mock_input)

    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch(
            "scansort.cli.review.get_default_app_dir", return_value=tmp_path / "app_dir"
        ),
    ):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        code = handle_review(args)

    assert code == 0
    assert pdf.exists()


def test_has_gui_display(monkeypatch):
    from scansort.cli.review import _has_gui_display

    monkeypatch.setattr("sys.platform", "win32")
    assert _has_gui_display() is True

    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert _has_gui_display() is False

    monkeypatch.setenv("DISPLAY", ":0")
    assert _has_gui_display() is True


def test_handle_review_cli_accept_ai_suggestion(tmp_path: Path, monkeypatch, capsys):
    from scansort.pipeline.review import ReviewItem

    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "260815_Tax_Bill.pdf")

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    item = ReviewItem(
        file_path=pdf,
        filename=pdf.name,
        file_size_bytes=1024,
        modified_time=0.0,
        suggested_folder="Finance/Tax",
        confidence=0.88,
        summary="Annual tax assessment",
        folder_reasoning="Document is a tax bill matching Finance/Tax",
        document_date="260815",
        description="Tax_Bill",
        document_type="Invoice",
    )

    # Choice '1' (accept suggestion 'Finance/Tax'), date default, desc default, hint 'y'
    inputs = iter(["1", "", "", "y"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))

    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch("scansort.cli.review.get_review_queue", return_value=[item]),
        patch(
            "scansort.cli.review.get_default_app_dir", return_value=tmp_path / "app_dir"
        ),
    ):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        code = handle_review(args)

    assert code == 0
    captured = capsys.readouterr()
    assert "AI Suggestion: Finance/Tax" in captured.out
    assert "Annual tax assessment" in captured.out
    assert "Confidence: 88%" in captured.out
    assert (docs / "Finance" / "Tax" / "260815_Tax_Bill.pdf").exists()


def test_handle_review_cli_empty_folder_and_filing_error(
    tmp_path: Path, monkeypatch, capsys
):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    _create_dummy_pdf(review_dir / "item.pdf")

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    # Inputs:
    # Choice '1' (no suggestion -> prompts target folder):
    # Target folder: "" (empty -> error)
    # Choice '4' (skip)
    inputs = iter(["1", "", "4"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))

    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch(
            "scansort.cli.review.get_default_app_dir", return_value=tmp_path / "app_dir"
        ),
    ):
        args = argparse.Namespace(gui=False, cli=True, limit=1)
        code = handle_review(args)

    assert code == 0
    captured = capsys.readouterr()
    assert "Error: Target folder cannot be empty" in captured.out
    assert "Skipped item.pdf" in captured.out


def test_handle_review_cli_filing_error_retry(tmp_path: Path, monkeypatch, capsys):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    _create_dummy_pdf(review_dir / "item.pdf")

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    # Choice '2' (enter folder), target 'Bad/Folder', date default, desc default, hint default
    # Then retry: choice '4' (skip)
    inputs = iter(["2", "Bad/Folder", "", "", "", "4"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))

    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch(
            "scansort.cli.review.file_reviewed_item",
            side_effect=[ValueError("Unsafe destination"), None],
        ),
        patch(
            "scansort.cli.review.get_default_app_dir", return_value=tmp_path / "app_dir"
        ),
    ):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        code = handle_review(args)

    assert code == 0
    captured = capsys.readouterr()
    assert "Error filing document: Unsafe destination" in captured.out
    assert "Skipped item.pdf" in captured.out


def test_handle_review_cli_interrupts(tmp_path: Path, monkeypatch):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    _create_dummy_pdf(review_dir / "item.pdf")

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    def _raise_interrupt(prompt=""):
        raise KeyboardInterrupt()

    monkeypatch.setattr("builtins.input", _raise_interrupt)

    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch(
            "scansort.cli.review.get_default_app_dir", return_value=tmp_path / "app_dir"
        ),
    ):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        code = handle_review(args)

    assert code == 0


def test_handle_review_auto_gui_when_available(tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    _create_dummy_pdf(review_dir / "item.pdf")

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")
    mock_dialog = MagicMock()

    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch("scansort.cli.review._has_gui_display", return_value=True),
        patch(
            "scansort.ui.review.open_review_dialog", return_value=mock_dialog
        ) as mock_open,
    ):
        # gui and cli both False, display available -> opens GUI
        args = argparse.Namespace(gui=False, cli=False, limit=None)
        code = handle_review(args)

    assert code == 0
    mock_open.assert_called_once()


def test_handle_review_cli_invalid_choice_and_recovery(
    tmp_path: Path, monkeypatch, capsys
):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    _create_dummy_pdf(review_dir / "item.pdf")

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    # Invalid choice '9', followed by '4' (skip)
    inputs = iter(["9", "4"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))

    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch(
            "scansort.cli.review.get_default_app_dir", return_value=tmp_path / "app_dir"
        ),
    ):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        code = handle_review(args)

    assert code == 0
    captured = capsys.readouterr()
    assert "Invalid choice '9'" in captured.out
    assert "Skipped item.pdf" in captured.out


def test_handle_review_cli_secondary_prompt_interrupt(
    tmp_path: Path, monkeypatch, capsys
):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    _create_dummy_pdf(review_dir / "item.pdf")

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    def _mock_input(prompt=""):
        if "Choice" in prompt:
            return "2"
        if "Target folder" in prompt:
            return "Finance/Invoices"
        if "Document date" in prompt:
            raise KeyboardInterrupt()
        return ""

    monkeypatch.setattr("builtins.input", _mock_input)

    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch(
            "scansort.cli.review.get_default_app_dir", return_value=tmp_path / "app_dir"
        ),
    ):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        code = handle_review(args)

    assert code == 0
    captured = capsys.readouterr()
    assert "Review session cancelled." in captured.out


def test_handle_review_cli_limit_truncation(tmp_path: Path, monkeypatch, capsys):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    for i in range(5):
        _create_dummy_pdf(review_dir / f"scan_{i}.pdf")

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    # Skip all presented items
    inputs = iter(["4", "4"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))

    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch(
            "scansort.cli.review.get_default_app_dir", return_value=tmp_path / "app_dir"
        ),
    ):
        # Limit to 2
        args = argparse.Namespace(gui=False, cli=True, limit=2)
        code = handle_review(args)

    assert code == 0
    captured = capsys.readouterr()
    assert "2 documents to review" in captured.out


def test_handle_review_falls_back_to_cli_on_tcl_error(
    tmp_path: Path, monkeypatch, capsys
):
    """F25: an unreachable display must degrade to the CLI review session."""
    import tkinter

    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "scan.pdf")
    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    from scansort.pipeline.review import ReviewItem

    item = ReviewItem(
        file_path=pdf,
        filename=pdf.name,
        file_size_bytes=pdf.stat().st_size,
        modified_time=pdf.stat().st_mtime,
    )

    called: dict[str, object] = {}

    def _fake_dialog(*_args, **_kwargs):
        raise tkinter.TclError("couldn't connect to display ':99'")

    def _fake_cli_review(items, config, limit):
        called["items"] = items
        return 0

    monkeypatch.setattr("scansort.cli.review._load_config_or_exit", lambda: cfg)
    monkeypatch.setattr("scansort.cli.review.get_review_queue", lambda *a, **k: [item])
    monkeypatch.setattr("scansort.cli.review._has_gui_display", lambda: True)
    monkeypatch.setattr("scansort.ui.review.open_review_dialog", _fake_dialog)
    monkeypatch.setattr("scansort.cli.review._run_cli_review", _fake_cli_review)

    args = argparse.Namespace(gui=False, cli=False, limit=None)
    assert handle_review(args) == 0
    assert called["items"] == [item]
    assert "falling back" in capsys.readouterr().err.lower()


def test_handle_review_cli_proposes_summary_keywords_for_generic_name(
    tmp_path: Path, monkeypatch, capsys
):
    """A generic 'Scanned Document' default falls back to summary keywords."""
    import json

    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "_.pdf")

    app_dir = tmp_path / "app_dir"
    app_dir.mkdir(parents=True)
    (app_dir / "history.jsonl").write_text(
        json.dumps(
            {
                "destination_path": str(pdf.resolve()),
                "new_filename": "_.pdf",
                "summary": "Origin Energy electricity bill August",
                "status": "SUCCESS",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    prompts: list[str] = []
    inputs = iter(["2", "Utilities/Electricity", "", "", ""])

    def _mock_input(prompt=""):
        prompts.append(prompt)
        return next(inputs)

    monkeypatch.setattr("builtins.input", _mock_input)

    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch("scansort.cli.review.get_default_app_dir", return_value=app_dir),
        patch("scansort.pipeline.review.get_default_app_dir", return_value=app_dir),
    ):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        code = handle_review(args)

    assert code == 0
    hint_prompts = [p for p in prompts if "keyword hint" in p]
    assert len(hint_prompts) == 1
    assert "origin energy electricity" in hint_prompts[0]
    hints = json.loads((app_dir / "folder_hints.json").read_text(encoding="utf-8-sig"))
    assert hints["Utilities/Electricity"] == ["origin energy electricity"]


def test_handle_review_cli_skips_hint_for_boilerplate_summary(
    tmp_path: Path, monkeypatch
):
    """A boilerplate summary must not persist a junk hint on bare Enter."""
    import json

    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "_.pdf")

    app_dir = tmp_path / "app_dir"
    app_dir.mkdir(parents=True)
    (app_dir / "history.jsonl").write_text(
        json.dumps(
            {
                "destination_path": str(pdf.resolve()),
                "new_filename": "_.pdf",
                "summary": "Failed processing; routed to review folder.",
                "status": "FAILED",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    inputs = iter(["2", "Utilities/Electricity", "", "", ""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))

    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch("scansort.cli.review.get_default_app_dir", return_value=app_dir),
        patch("scansort.pipeline.review.get_default_app_dir", return_value=app_dir),
    ):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        code = handle_review(args)

    assert code == 0
    assert not (app_dir / "folder_hints.json").exists()


def test_handle_review_cli_reports_duplicate_diversion(
    tmp_path: Path, monkeypatch, capsys
):
    """A declined duplicate must not be reported as filed to the chosen folder."""
    import json

    from scansort.pipeline.hasher import compute_file_sha256

    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "260815_Dental.pdf")
    digest = compute_file_sha256(pdf)

    docs.mkdir(exist_ok=True)
    prior = docs / "Health" / "Dental" / "260801_Dental_Prior.pdf"
    prior.parent.mkdir(parents=True)
    prior.write_bytes(b"prior filing")

    app_dir = tmp_path / "app_dir"
    app_dir.mkdir(parents=True)
    (app_dir / "history.jsonl").write_text(
        json.dumps(
            {
                "sha256": digest,
                "destination_path": str(prior.resolve()),
                "new_filename": "260801_Dental_Prior.pdf",
                "summary": "Earlier identical filing",
                "status": "SUCCESS",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    inputs = iter(["2", "Health/Dental", "", "", "", "n"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))

    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch("scansort.cli.review.get_default_app_dir", return_value=app_dir),
        patch("scansort.pipeline.review.get_default_app_dir", return_value=app_dir),
    ):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        code = handle_review(args)

    assert code == 0
    out = capsys.readouterr().out
    assert "Duplicate moved to the Duplicates folder" in out
    assert "Successfully filed" not in out


def test_review_cli_reports_memory_learned(tmp_path: Path, monkeypatch, capsys):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    _create_dummy_pdf(review_dir / "260815_Dental_Receipt.pdf")
    cfg = AppConfig(
        documents_root=docs, fallback_folder="_Review_Needed", rag_memory_enabled=True
    )
    inputs = iter(["2", "Health/Dental", "", "", ""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch(
            "scansort.cli.review.get_default_app_dir", return_value=tmp_path / "app_dir"
        ),
    ):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        assert handle_review(args) == 0
    assert "Remembered for future documents." in capsys.readouterr().out


def test_review_cli_reports_skipped_hint(tmp_path: Path, monkeypatch, capsys):
    import json

    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "_.pdf")
    app_dir = tmp_path / "app_dir"
    app_dir.mkdir(parents=True)
    (app_dir / "history.jsonl").write_text(
        json.dumps(
            {
                "destination_path": str(pdf.resolve()),
                "new_filename": "_.pdf",
                "summary": "Failed processing; routed to review folder.",
                "status": "FAILED",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")
    inputs = iter(["2", "Utilities/Electricity", "", "", ""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch("scansort.cli.review.get_default_app_dir", return_value=app_dir),
        patch("scansort.pipeline.review.get_default_app_dir", return_value=app_dir),
    ):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        assert handle_review(args) == 0
    assert "No keyword hint saved (generic summary)." in capsys.readouterr().out


def test_review_cli_custom_hint_not_reported_as_skipped(
    tmp_path: Path, monkeypatch, capsys
):
    """A typed custom hint is persisted, so the CLI must not claim none saved."""
    import json

    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "_.pdf")
    app_dir = tmp_path / "app_dir"
    app_dir.mkdir(parents=True)
    (app_dir / "history.jsonl").write_text(
        json.dumps(
            {
                "destination_path": str(pdf.resolve()),
                "new_filename": "_.pdf",
                "summary": "Failed processing; routed to review folder.",
                "status": "FAILED",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")
    inputs = iter(["2", "Utilities/Electricity", "", "", "electricity bill"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch("scansort.cli.review.get_default_app_dir", return_value=app_dir),
        patch("scansort.pipeline.review.get_default_app_dir", return_value=app_dir),
    ):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        assert handle_review(args) == 0
    out = capsys.readouterr().out
    assert "No keyword hint saved" not in out
    hints = json.loads((app_dir / "folder_hints.json").read_text(encoding="utf-8-sig"))
    assert hints["Utilities/Electricity"]


def test_review_cli_omits_memory_claim_when_not_indexed(
    tmp_path: Path, monkeypatch, capsys
):
    """A FAILED-origin boilerplate summary is not indexable: no false claim."""
    import json

    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "_.pdf")
    app_dir = tmp_path / "app_dir"
    app_dir.mkdir(parents=True)
    (app_dir / "history.jsonl").write_text(
        json.dumps(
            {
                "destination_path": str(pdf.resolve()),
                "new_filename": "_.pdf",
                "summary": "Failed processing; routed to review folder.",
                "status": "FAILED",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    cfg = AppConfig(
        documents_root=docs, fallback_folder="_Review_Needed", rag_memory_enabled=True
    )
    inputs = iter(["2", "Utilities/Electricity", "", "", ""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(inputs))
    with (
        patch("scansort.cli.review._load_config_or_exit", return_value=cfg),
        patch("scansort.cli.review.get_default_app_dir", return_value=app_dir),
        patch("scansort.pipeline.review.get_default_app_dir", return_value=app_dir),
    ):
        args = argparse.Namespace(gui=False, cli=True, limit=None)
        assert handle_review(args) == 0
    assert "Remembered for future documents." not in capsys.readouterr().out


class _Session:
    """One terminal review run with canned answers; exceptions are raised."""

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.docs = tmp_path / "Documents"
        self.review_dir = self.docs / "_Review_Needed"
        self.review_dir.mkdir(parents=True)
        self.app_dir = tmp_path / "app_dir"
        self.app_dir.mkdir()
        self.history = self.app_dir / "history.jsonl"
        self._monkeypatch = monkeypatch

    def add(self, name: str) -> Path:
        path = self.review_dir / name
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.add_metadata({"/Title": name})  # no two documents are identical
        writer.write(path)
        return path

    def log(self, path: Path, **row) -> None:
        entry = {
            "status": "SUCCESS",
            "new_filename": path.name,
            "destination_path": str(path),
            **row,
        }
        with open(self.history, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")

    def hints(self) -> dict:
        path = self.app_dir / "folder_hints.json"
        return json.loads(path.read_text("utf-8-sig")) if path.exists() else {}

    def run(self, *answers, dry_run: bool = False) -> int:
        remaining = iter(answers)

        def _answer(_prompt=""):
            value = next(remaining)
            if isinstance(value, BaseException):
                raise value
            return value

        self._monkeypatch.setattr("builtins.input", _answer)
        config = AppConfig(documents_root=self.docs)
        with (
            patch("scansort.cli.review._load_config_or_exit", return_value=config),
            patch("scansort.cli.review.get_default_app_dir", return_value=self.app_dir),
            patch(
                "scansort.pipeline.review.get_default_app_dir",
                return_value=self.app_dir,
            ),
        ):
            return handle_review(
                argparse.Namespace(gui=False, cli=True, limit=None, dry_run=dry_run)
            )


@pytest.fixture
def session(tmp_path: Path, monkeypatch) -> _Session:
    return _Session(tmp_path, monkeypatch)


@pytest.mark.parametrize(
    ("answer", "saved"),
    [
        ("", ["tax bill"]),
        ("y", ["tax bill"]),
        ("Yes", ["tax bill"]),
        ("n", []),
        ("no", []),
        ("ato notice", ["ato notice"]),
    ],
)
def test_review_cli_hint_question_understands_yes_and_no(
    session, answer: str, saved: list[str]
):
    session.add("260815_Tax_Bill.pdf")

    session.run("2", "Finance", "", "", answer)

    assert session.hints().get("Finance", []) == saved


@pytest.mark.parametrize("answer", ["n", "y"])
def test_review_cli_stays_on_a_document_that_was_not_deleted(session, answer: str):
    older = session.add("260814_Listed_Second.pdf")
    newer = session.add("260815_Listed_First.pdf")
    os.utime(older, (1_000_000_000, 1_000_000_000))

    with patch(
        "scansort.cli.review.dismiss_review_item", side_effect=PermissionError("in use")
    ):
        session.run("5", answer, "2", "Finance", "", "", "n", "q")

    assert (session.docs / "Finance" / newer.name).exists()
    assert older.exists()


def test_review_cli_deletes_after_the_answer_yes(session):
    pdf = session.add("260815_Junk.pdf")
    session.run("5", "yes")
    assert not pdf.exists()


@pytest.mark.parametrize(
    "answers",
    [("5",), ("1",), ("2",), ("2", "Health", ""), ("2", "Health", "", "")],
    ids=["delete", "suggestion", "folder", "description", "hint"],
)
def test_review_cli_cancel_at_a_later_question_changes_nothing(session, answers):
    pdfs = [session.add(f"26081{i}_Dental_Invoice_{i}.pdf") for i in range(2)]

    assert session.run(*answers, EOFError()) == 0

    assert all(pdf.is_file() for pdf in pdfs)
    assert [folder.name for folder in session.docs.iterdir()] == ["_Review_Needed"]
    assert not session.history.exists()
    assert session.hints() == {}


@pytest.mark.parametrize("cancel", [KeyboardInterrupt(), EOFError()])
def test_review_cli_cancel_at_the_duplicate_question_changes_nothing(
    session, capsys, cancel
):
    filed = _create_dummy_pdf(session.docs / "Health" / "260801_Dental.pdf")
    pdf = session.review_dir / "scan.pdf"
    pdf.write_bytes(filed.read_bytes())
    session.log(filed, sha256=compute_file_sha256(filed))
    history = session.history.read_bytes()

    assert session.run("2", "Health", "", "", "", cancel) == 0

    assert "Review session cancelled." in capsys.readouterr().out
    assert pdf.read_bytes() == filed.read_bytes()
    assert not (session.review_dir / "Duplicates").exists()
    assert session.history.read_bytes() == history


def test_review_cli_does_not_save_a_placeholder_or_replaced_title_as_hint(session):
    session.log(session.add("260815_Scan1.pdf"), status="FAILED")
    session.run("2", "Health", "", "", "")
    assert session.hints() == {}

    session.log(session.add("260815_Dental_Invoice.pdf"), status="FAILED")
    session.run("2", "Utilities", "", "Sydney Water Bill", "")
    assert session.hints() == {"Utilities": ["sydney water bill"]}


def test_review_cli_rounds_the_confidence(session, capsys):
    pdf = session.add("260815_Letter.pdf")
    session.log(pdf, confidence=0.57, document_type="Letter")
    session.run("q")
    assert "Confidence: 57%" in capsys.readouterr().out


def test_review_cli_reports_an_unreachable_documents_folder(session, capsys):
    session.docs.rename(session.docs.with_name("Offline"))

    assert session.run() == 1

    captured = capsys.readouterr()
    assert f"cannot be reached: {session.docs}" in captured.err
    assert "No documents currently require review" not in captured.out


def test_review_cli_changes_nothing_in_a_dry_run(session, capsys):
    pdf = session.add("260815_Letter.pdf")
    before = pdf.read_bytes()

    session.log(pdf, suggested_folder="Health")
    history = session.history.read_bytes()

    # No question is asked for an action that would be refused at the end.
    session.run("5", "1", "2", "q", dry_run=True)

    refusal = "Dry-Run Mode is on. No files were changed."
    assert capsys.readouterr().out.count(refusal) == 3
    assert pdf.read_bytes() == before
    assert not (session.docs / "Health").exists()
    assert session.history.read_bytes() == history


def test_review_cli_reports_an_unusable_review_folder(session, capsys, tmp_path: Path):
    outside = tmp_path / "Other"
    outside.mkdir()
    session.review_dir.rmdir()
    try:
        session.review_dir.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment")

    assert session.run() == 1
    assert "escapes documents root" in capsys.readouterr().err


def test_review_cli_uses_a_typed_folder_with_an_invisible_blank(session):
    for name in ("Tax", "\u00a0Tax"):
        (session.docs / name).mkdir()
    session.add("260815_Letter.pdf")
    session.run("2", "\u00a0Tax", "", "", "n")
    assert (session.docs / "\u00a0Tax" / "260815_Letter.pdf").exists()


def test_review_cli_without_keyboard_input_names_the_window(
    session, monkeypatch, capsys
):
    """The packaged app is a windowed program: ``input()`` would raise."""
    pdf = session.add("260815_Tax_Bill.pdf")
    monkeypatch.setattr("sys.stdin", None)
    assert session.run() == 1
    captured = capsys.readouterr()
    assert "review --gui" in captured.err
    assert captured.out == ""
    assert pdf.exists()


def test_review_cli_does_not_claim_to_have_deleted_a_file_that_is_gone(session, capsys):
    pdf = session.add("260815_Letter.pdf")
    moved = session.docs / pdf.name

    with patch(
        "scansort.cli.review.open_in_file_manager",
        side_effect=lambda path: path.rename(moved),
    ):
        assert session.run("3", "5", "y") == 0

    out = capsys.readouterr().out
    assert "Dismissed" not in out
    assert "260815_Letter.pdf is already gone; nothing was deleted." in out
    assert moved.exists()


@pytest.mark.parametrize("typed", [" health ", "HEALTH"])
def test_review_cli_names_the_folder_that_was_used(session, capsys, typed: str):
    (session.docs / "Health").mkdir()
    session.add("260815_Letter.pdf")

    session.run("2", typed, "", "", "n")

    out = capsys.readouterr().out
    assert "Successfully filed to 260815_Letter.pdf in 'Health'." in out
