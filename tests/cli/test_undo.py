"""Unit tests for scansort.cli.undo module."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from scansort.cli.root import main_cli
from scansort.core.config import AppConfig


def test_cli_undo(capsys):
    target = Path("/inbox/doc.pdf")
    with patch(
        "scansort.cli.undo.undo_last_move",
        return_value=target,
    ) as mock_undo:
        exit_code = main_cli(["undo"])
        assert exit_code == 0
        mock_undo.assert_called_once()
        captured = capsys.readouterr()
        assert f"Successfully reversed move. File restored to: {target}" in captured.out


def test_cli_undo_nothing_to_undo(capsys):
    with patch("scansort.cli.undo.undo_last_move", return_value=None):
        exit_code = main_cli(["undo"])
        assert exit_code == 0
        captured = capsys.readouterr()
        assert "No reversible" in captured.out


def test_cli_undo_os_error(capsys):
    with patch(
        "scansort.cli.undo.undo_last_move",
        side_effect=PermissionError("File locked by process"),
    ):
        exit_code = main_cli(["undo"])
        assert exit_code == 1
        assert "Error reversing last move" in capsys.readouterr().err


@pytest.mark.parametrize("by_setting", [False, True])
def test_undo_dry_run_names_the_document_and_moves_nothing(
    tmp_path: Path, capsys, by_setting: bool
):
    filed = tmp_path / "Documents" / "Bills" / "260901_Gas.pdf"
    filed.parent.mkdir(parents=True)
    filed.write_bytes(b"document")
    (tmp_path / "Inbox").mkdir()
    record = {
        "status": "SUCCESS",
        "original_path": str(tmp_path / "Inbox" / "gas.pdf"),
        "destination_path": str(filed),
    }
    history = tmp_path / "history.jsonl"
    history.write_text(json.dumps(record) + "\n", encoding="utf-8")
    before = history.read_bytes()

    with (
        patch(
            "scansort.cli.undo._load_config_or_exit",
            return_value=AppConfig(dry_run=by_setting),
        ),
        patch("scansort.cli.undo.get_default_app_dir", return_value=tmp_path),
    ):
        assert main_cli(["undo"] if by_setting else ["--dry-run", "undo"]) == 0
    restored = tmp_path / "Inbox" / "_undone_gas.pdf"
    assert capsys.readouterr().out == (
        f"Dry-run mode: would move {filed} back to {restored}. No files were changed.\n"
    )
    assert filed.exists()
    assert not restored.exists()
    assert history.read_bytes() == before


def test_undo_dry_run_without_history_and_with_an_unreadable_one(
    tmp_path: Path, capsys
):
    with (
        patch(
            "scansort.cli.undo._load_config_or_exit",
            return_value=AppConfig(dry_run=True),
        ),
        patch("scansort.cli.undo.get_default_app_dir", return_value=tmp_path),
    ):
        assert main_cli(["undo"]) == 0
        assert "no reversible filing found" in capsys.readouterr().out
        (tmp_path / "history.jsonl").mkdir()
        assert main_cli(["undo"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Error reading history file" in captured.err
