"""Unit tests for scansort.cli.history module."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from scansort.__main__ import main_cli
from scansort.core.config import AppConfig, save_config
from scansort.core.constants import FILING_STATUSES, HISTORY_JSONL_NAME


def _write_history(app_dir: Path, records: list[dict]) -> Path:
    history_file = app_dir / HISTORY_JSONL_NAME
    content = "\n".join(json.dumps(r) for r in records) + "\n"
    history_file.write_text(content, encoding="utf-8")
    return history_file


def test_history_no_file(mock_app_dir: Path, capsys):
    exit_code = main_cli(["history"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "No filing history found" in captured.out


def test_history_empty_file(mock_app_dir: Path, capsys):
    history_file = mock_app_dir / HISTORY_JSONL_NAME
    history_file.write_text("", encoding="utf-8")

    exit_code = main_cli(["history"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "No filing history found" in captured.out


def test_history_default_display(
    mock_app_dir: Path, sample_history_records: list[dict], capsys
):
    _write_history(mock_app_dir, sample_history_records)

    exit_code = main_cli(["history"])
    assert exit_code == 0
    captured = capsys.readouterr()
    # Default displays newest first
    assert "corrupt.pdf" in captured.out
    assert "260907_Electricity_Bill.pdf" in captured.out
    assert "SUCCESS" in captured.out
    assert "FAILED" in captured.out
    assert "DUPLICATE" in captured.out


def test_history_limit(mock_app_dir: Path, sample_history_records: list[dict], capsys):
    _write_history(mock_app_dir, sample_history_records)

    exit_code = main_cli(["history", "-n", "2"])
    assert exit_code == 0
    captured = capsys.readouterr()
    # Should include the two most recent records (corrupt.pdf and tax_receipt.jpg)
    assert "corrupt.pdf" in captured.out
    assert "Donation_Receipt" in captured.out
    # Older records should not be listed
    assert "Electricity_Bill" not in captured.out


def test_history_status_filter(
    mock_app_dir: Path, sample_history_records: list[dict], capsys
):
    _write_history(mock_app_dir, sample_history_records)

    exit_code = main_cli(["history", "--status", "SUCCESS"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "Electricity_Bill" in captured.out
    assert "Donation_Receipt" in captured.out
    assert "corrupt.pdf" not in captured.out
    assert "scan_002.pdf" not in captured.out


def test_history_search(mock_app_dir: Path, sample_history_records: list[dict], capsys):
    _write_history(mock_app_dir, sample_history_records)

    exit_code = main_cli(["history", "-q", "donation"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "Donation_Receipt" in captured.out
    assert "Electricity_Bill" not in captured.out


def test_history_reverse(
    mock_app_dir: Path, sample_history_records: list[dict], capsys
):
    _write_history(mock_app_dir, sample_history_records)

    exit_code = main_cli(["history", "--reverse"])
    assert exit_code == 0
    captured = capsys.readouterr()
    # Oldest first: Electricity_Bill should appear before corrupt.pdf
    elec_pos = captured.out.find("Electricity_Bill")
    corrupt_pos = captured.out.find("corrupt.pdf")
    assert elec_pos != -1
    assert corrupt_pos != -1
    assert elec_pos < corrupt_pos


def test_history_json_output(
    mock_app_dir: Path, sample_history_records: list[dict], capsys
):
    _write_history(mock_app_dir, sample_history_records)

    exit_code = main_cli(["history", "--json", "--status", "SUCCESS"])
    assert exit_code == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert isinstance(data, list)
    assert len(data) == 2
    assert all(item["status"] == "SUCCESS" for item in data)


def test_history_corrupt_lines_handled(mock_app_dir: Path, capsys):
    history_file = mock_app_dir / HISTORY_JSONL_NAME
    history_file.write_text(
        '{"status": "SUCCESS", "original_filename": "good.pdf"}\n'
        "NOT_VALID_JSON\n"
        '{"status": "SUCCESS", "original_filename": "good2.pdf"}\n',
        encoding="utf-8",
    )

    exit_code = main_cli(["history"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "good.pdf" in captured.out
    assert "good2.pdf" in captured.out


def test_history_no_matches_for_filter(mock_app_dir: Path, capsys):
    history_file = mock_app_dir / HISTORY_JSONL_NAME
    history_file.write_text(
        '{"status": "SUCCESS", "original_filename": "bill.pdf"}\n', encoding="utf-8"
    )

    exit_code = main_cli(["history", "--status", "FAILED"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "No filing history records match" in captured.out


def test_history_read_os_error(mock_app_dir: Path, capsys):
    history_file = mock_app_dir / HISTORY_JSONL_NAME
    history_file.write_text('{"dummy": 1}\n', encoding="utf-8")

    orig_open = open

    def guarded_open(file, *args, **kwargs):
        if str(file) == str(history_file):
            raise PermissionError("Cannot read history")
        return orig_open(file, *args, **kwargs)

    with patch("builtins.open", guarded_open):
        exit_code = main_cli(["history"])
        assert exit_code == 1
        assert "Error reading history file" in capsys.readouterr().err


def test_history_truncation_formatting(mock_app_dir: Path, capsys):
    history_file = mock_app_dir / HISTORY_JSONL_NAME
    record = {
        "timestamp": "2026-09-07T12:34:56.789012Z",
        "original_filename": "an_extremely_long_original_scanned_filename_here.pdf",
        "new_filename": "an_equally_long_destination_classified_filename_20260907.pdf",
        "status": "FAILED",
        "summary": "Sample failure reason note",
    }
    history_file.write_text("\n\n" + json.dumps(record) + "\n", encoding="utf-8")

    exit_code = main_cli(["history"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "..." in captured.out
    assert "Note: Sample failure reason note" in captured.out


def test_history_explicit_null_values(mock_app_dir: Path, capsys):
    history_file = mock_app_dir / HISTORY_JSONL_NAME
    record = {
        "timestamp": None,
        "local_time": None,
        "original_filename": None,
        "new_filename": None,
        "destination_folder": None,
        "summary": None,
        "status": None,
    }
    history_file.write_text(json.dumps(record) + "\n", encoding="utf-8")

    # Searching for "none" should NOT match the record
    exit_code = main_cli(["history", "-q", "none"])
    assert exit_code == 0
    assert "No filing history records match" in capsys.readouterr().out

    # Regular display should not raise TypeError: object of type 'NoneType' has no len()
    exit_code = main_cli(["history"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "Unknown" in captured.out
    assert "UNKNOWN" in captured.out


def testload_history_records_skips_non_dict_lines(tmp_path):
    from scansort.cli.history import load_history_records

    hist = tmp_path / "history.jsonl"
    hist.write_text('null\n[1,2]\n{"status": "SUCCESS"}\n', encoding="utf-8")
    records = load_history_records(hist)
    assert records == [{"status": "SUCCESS"}]


def test_load_history_records_io_error_returns_none(tmp_path, monkeypatch):
    """F23: an unreadable history file must signal failure, not look empty."""
    from scansort.cli.history import load_history_records

    hist = tmp_path / "history.jsonl"
    hist.write_text('{"status": "SUCCESS"}\n', encoding="utf-8")

    def _denied_open(*_args, **_kwargs):
        raise PermissionError("locked by backup tool")

    monkeypatch.setattr("builtins.open", _denied_open)
    assert load_history_records(hist) is None


def test_history_shows_routing_rationale_for_review(mock_app_dir: Path, capsys):
    """Review-routed scans are logged SUCCESS with a _Review_Needed destination."""
    _write_history(
        mock_app_dir,
        [
            {
                "status": "SUCCESS",
                "original_filename": "scan.pdf",
                "destination_folder": "_Review_Needed",
                "routing_rationale": "Confidence 0.65 below 0.75 calibrated threshold",
            }
        ],
    )
    assert main_cli(["history"]) == 0
    out = capsys.readouterr().out
    assert "Why: Confidence 0.65 below 0.75 calibrated threshold" in out


def test_history_shows_rationale_for_review_subfolder(mock_app_dir: Path, capsys):
    _write_history(
        mock_app_dir,
        [
            {
                "status": "SUCCESS",
                "original_filename": "blank.pdf",
                "destination_folder": "_Review_Needed/Blank_Scans",
                "routing_rationale": "No readable content detected",
            }
        ],
    )
    assert main_cli(["history"]) == 0
    assert "Why: No readable content detected" in capsys.readouterr().out


def test_history_shows_rationale_for_a_renamed_review_folder(
    mock_app_dir: Path, tmp_path: Path, capsys
):
    from scansort.core.config import AppConfig, save_config

    save_config(
        AppConfig(
            watch_folder=tmp_path / "Inbox",
            documents_root=tmp_path / "Docs",
            fallback_folder="To Review",
        )
    )
    _write_history(
        mock_app_dir,
        [
            {
                "status": "SUCCESS",
                "original_filename": "scan.pdf",
                "destination_folder": "To Review",
                "routing_rationale": "Confidence 0.65 below 0.70 threshold",
            }
        ],
    )
    assert main_cli(["history"]) == 0
    assert "Why: Confidence 0.65 below 0.70" in capsys.readouterr().out


def test_history_works_with_an_invalid_config(
    mock_app_dir: Path, sample_history_records: list[dict], capsys
):
    (mock_app_dir / "config.json").write_text(
        json.dumps({"fallback_folder": "../x"}), encoding="utf-8"
    )
    _write_history(mock_app_dir, sample_history_records)
    assert main_cli(["history"]) == 0
    assert "scan_001.pdf" in capsys.readouterr().out


def test_history_omits_rationale_for_plain_taxonomy_success(mock_app_dir: Path, capsys):
    _write_history(
        mock_app_dir,
        [
            {
                "status": "SUCCESS",
                "original_filename": "bill.pdf",
                "destination_folder": "Utilities/Electricity",
                "routing_rationale": "Matched discovered taxonomy folder",
            }
        ],
    )
    assert main_cli(["history"]) == 0
    assert "Why:" not in capsys.readouterr().out


def test_history_json_includes_rationale(mock_app_dir: Path, capsys):
    _write_history(
        mock_app_dir,
        [
            {
                "status": "FAILED",
                "original_filename": "scan.pdf",
                "routing_rationale": "calibrated bar",
            }
        ],
    )
    assert main_cli(["history", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data[0]["routing_rationale"] == "calibrated bar"


@pytest.mark.parametrize("file_content", [None, "", "not json\n"])
def test_history_json_without_history(
    mock_app_dir: Path, capsys, file_content: str | None
):
    if file_content is not None:
        (mock_app_dir / HISTORY_JSONL_NAME).write_text(file_content, encoding="utf-8")

    assert main_cli(["history", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_history_shows_where_an_undone_file_was_put_back(mock_app_dir: Path, capsys):
    note = "Reversed move of 260907_Bill.pdf back to /inbox/_undone_scan.pdf"
    _write_history(
        mock_app_dir,
        [
            {"status": "FAILED", "summary": "Unreadable scan."},
            {"status": "UNDONE", "summary": "Electricity bill.", "note": note},
        ],
    )

    assert main_cli(["history"]) == 0
    out = capsys.readouterr().out
    assert f"Note: {note}" in out
    assert "Electricity bill." not in out
    # A row without a note of its own still shows its summary.
    assert "Note: Unreadable scan." in out


def test_history_columns_line_up_for_every_status(mock_app_dir: Path, capsys):
    _write_history(
        mock_app_dir,
        [
            {"status": status, "original_filename": "scan.pdf", "new_filename": "x.pdf"}
            for status in FILING_STATUSES
        ],
    )

    assert main_cli(["history"]) == 0
    lines = capsys.readouterr().out.splitlines()
    (header,) = [line for line in lines if "Original File" in line]
    rows = [line for line in lines if "scan.pdf" in line]
    assert len(rows) == len(FILING_STATUSES)
    assert {row.index("scan.pdf") for row in rows} == {header.index("Original File")}


def test_history_status_filter_lists_dismissed_scans(
    mock_app_dir: Path, sample_history_records: list[dict], capsys
):
    dismissed = {
        **sample_history_records[0],
        "new_filename": "260901_Old_Flyer.pdf",
        "status": "DISMISSED",
    }
    _write_history(mock_app_dir, [*sample_history_records, dismissed])

    assert main_cli(["history", "--status", "DISMISSED"]) == 0
    out = capsys.readouterr().out
    assert "260901_Old_Flyer.pdf" in out
    assert "Electricity_Bill" not in out


def test_history_reports_an_app_folder_that_cannot_be_opened(tmp_path: Path, capsys):
    """Python answers ``exists()`` with False when a folder denies the access."""
    with (
        patch("scansort.cli.history.get_default_app_dir", return_value=tmp_path),
        patch.object(Path, "stat", side_effect=PermissionError("denied")),
    ):
        assert main_cli(["history"]) == 1
    captured = capsys.readouterr()
    assert "No filing history found" not in captured.out
    assert "Error reading history file: denied" in captured.err


def test_history_shows_no_note_for_a_renamed_filing(tmp_path: Path, capsys):
    rows = [
        {
            "status": status,
            "new_filename": f"{status}.pdf",
            "summary": f"About {status}",
        }
        for status in ("SUCCESS", "COLLISION_RENAMED", "REVIEWED")
    ]
    (tmp_path / "history.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    with patch("scansort.cli.history.get_default_app_dir", return_value=tmp_path):
        assert main_cli(["history"]) == 0
    out = capsys.readouterr().out
    assert "COLLISION_RENAMED.pdf" in out
    notes = [line for line in out.splitlines() if "Note:" in line]
    assert notes == ["  └─ Note: About REVIEWED"]


def test_history_finds_a_folder_whose_name_is_not_valid_unicode(
    mock_app_dir: Path, capsys
):
    folder = "Re\udce7us"  # an old Linux file system can hold such a name
    save_config(AppConfig(fallback_folder=folder))
    row = {"status": "SUCCESS", "original_filename": "a.pdf"}
    _write_history(
        mock_app_dir,
        [
            row | {"destination_folder": folder, "routing_rationale": "unsure"},
            row | {"destination_folder": "Bills"},
        ],
    )
    assert main_cli(["history"]) == 0
    assert "Why: unsure" in capsys.readouterr().out

    assert main_cli(["history", "--search", "re\udce7US", "--json"]) == 0
    (found,) = json.loads(capsys.readouterr().out)
    assert found["destination_folder"] == folder
