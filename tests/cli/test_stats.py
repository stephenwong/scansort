"""Unit tests for scansort.cli.stats module."""

import json
from pathlib import Path

import pytest

from scansort.__main__ import main_cli
from scansort.core.config import AppConfig, save_config
from scansort.core.constants import HISTORY_JSONL_NAME


def _write_stats_records(app_dir: Path, records: list[dict]) -> Path:
    history_file = app_dir / HISTORY_JSONL_NAME
    content = "\n".join(json.dumps(r) for r in records) + "\n"
    history_file.write_text(content, encoding="utf-8")
    return history_file


@pytest.mark.parametrize("file_content", [None, ""])
def test_stats_missing_or_empty(mock_app_dir: Path, capsys, file_content: str | None):
    if file_content is not None:
        (mock_app_dir / HISTORY_JSONL_NAME).write_text(file_content, encoding="utf-8")

    exit_code = main_cli(["stats"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "No filing history found" in captured.out


@pytest.mark.parametrize("file_content", [None, "", "not json\n"])
def test_stats_json_without_history(
    mock_app_dir: Path, capsys, file_content: str | None
):
    if file_content is not None:
        (mock_app_dir / HISTORY_JSONL_NAME).write_text(file_content, encoding="utf-8")

    assert main_cli(["stats", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["total_scans"] == 0
    assert data["success_rate_pct"] == 0.0


def test_stats_display(mock_app_dir: Path, sample_history_records: list[dict], capsys):
    _write_stats_records(mock_app_dir, sample_history_records)

    exit_code = main_cli(["stats"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "Total Scans:        4" in captured.out
    assert "SUCCESS:" in captured.out
    assert "DUPLICATE:" in captured.out
    assert "FAILED:" in captured.out
    assert "Estimated Cost:" in captured.out
    assert "Total Tokens:" in captured.out
    assert "Utilities" in captured.out


def test_stats_fallback_cost_calculation(mock_app_dir: Path, capsys):
    record = {
        "status": "SUCCESS",
        "gemini_model": "gemini-3.1-flash-lite",
        "tokens": {"prompt": 1000000, "candidates": 1000000, "total": 2000000},
    }
    _write_stats_records(mock_app_dir, [record])

    exit_code = main_cli(["stats", "--json"])
    assert exit_code == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    # Pricing for gemini-3.1-flash-lite: 0.25 + 1.50 = 1.75
    assert data["total_cost_usd"] == 1.75


def test_stats_fallback_cost_with_cached_and_thoughts_tokens(
    mock_app_dir: Path, capsys
):
    record = {
        "status": "SUCCESS",
        "gemini_model": "gemini-3.5-flash-lite",
        "tokens": {
            "prompt": 1000000,
            "candidates": 500000,
            "cached": 800000,
            "thoughts": 500000,
            "total": 2000000,
        },
    }
    _write_stats_records(mock_app_dir, [record])

    exit_code = main_cli(["stats", "--json"])
    assert exit_code == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    # 200k uncached * 0.30 + 800k cached * 0.03 + 1M output (500k + 500k) * 2.50
    # = 0.06 + 0.024 + 2.50 = 2.584
    assert data["total_cost_usd"] == 2.584


def test_stats_json_output(
    mock_app_dir: Path, sample_history_records: list[dict], capsys
):
    _write_stats_records(mock_app_dir, sample_history_records)

    exit_code = main_cli(["stats", "--json"])
    assert exit_code == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["total_scans"] == 4
    assert data["status_counts"]["SUCCESS"] == 2
    assert data["status_counts"]["DUPLICATE"] == 1
    assert data["status_counts"]["FAILED"] == 1
    assert data["success_rate_pct"] == 50.0
    assert data["tokens"]["total"] == 1950
    assert data["total_cost_usd"] > 0
    assert "Utilities" in data["top_folders"]


def test_stats_explicit_null_values(mock_app_dir: Path, capsys):
    records = [
        {
            "status": None,
            "destination_folder": None,
            "document_type": None,
            "tokens": None,
            "estimated_cost_usd": None,
        }
    ]
    _write_stats_records(mock_app_dir, records)

    exit_code = main_cli(["stats", "--json"])
    assert exit_code == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["total_scans"] == 1
    assert data["status_counts"]["UNKNOWN"] == 1
    assert "NONE" not in data["status_counts"]


def test_stats_success_rate_ignores_backfill_and_reviewed():
    """Maintenance/review outcomes are no scans and must not change the success rate."""
    from scansort.cli.stats import _calculate_metrics

    metrics = _calculate_metrics(
        [
            {"status": "SUCCESS"},
            {"status": "OCR_BACKFILLED"},
            {"status": "REVIEWED"},
            {"status": "FAILED"},
        ]
    )
    assert metrics["total_scans"] == 2
    assert metrics["success_rate_pct"] == 50.0


def test_stats_success_rate_counts_only_scans_that_were_filed():
    """A scan parked for review is logged as SUCCESS as well."""
    from scansort.cli.stats import _calculate_metrics

    metrics = _calculate_metrics(
        [
            {"status": "SUCCESS", "destination_folder": "Utilities"},
            {"status": "SUCCESS", "destination_folder": "_Review_Needed"},
            {"status": "REVIEWED", "destination_folder": "Health"},
            *[{"status": "OCR_BACKFILLED", "destination_folder": "Archive"}] * 3,
        ]
    )
    assert metrics["total_scans"] == 2
    assert metrics["success_rate_pct"] == 50.0
    assert metrics["top_folders"] == {"Utilities": 1, "Health": 1}


def test_stats_counts_each_scan_and_gemini_call_once():
    """Undo, dismissal and a Taxonomy Doctor merge add rows but no scan."""
    from scansort.cli.stats import _calculate_metrics

    filing = {
        "status": "SUCCESS",
        "destination_folder": "Utilities",
        "document_type": "Bill",
        "tokens": {"prompt": 1000, "candidates": 200},
        "estimated_cost_usd": 0.0008,
    }
    merged = {"status": "DOCTOR_MERGED", "destination_folder": "Utilities"}
    metrics = _calculate_metrics(
        [
            filing,
            filing | {"status": "UNDONE"},
            {"status": "DISMISSED", "document_type": "Bill"},
            *[merged] * 3,
        ]
    )
    assert metrics["total_scans"] == 1
    assert metrics["success_rate_pct"] == 100.0
    assert metrics["tokens"]["total"] == 1200
    assert metrics["total_cost_usd"] == 0.0008
    assert metrics["top_folders"] == {"Utilities": 1}
    assert metrics["top_document_types"] == {"Bill": 1}
    assert metrics["status_counts"] == {
        "SUCCESS": 1,
        "UNDONE": 1,
        "DISMISSED": 1,
        "DOCTOR_MERGED": 3,
    }


def test_stats_does_not_count_a_failed_ocr_backfill_as_a_scan():
    from scansort.cli.stats import _calculate_metrics

    backfill, scan = (
        {
            "status": "FAILED",
            "destination_folder": "_Review_Needed",
            "summary": f"{step} failed; routed to review folder (page is damaged).",
        }
        for step in ("OCR backfill", "Processing")
    )
    filed = {"status": "SUCCESS", "destination_folder": "Bills"}

    metrics = _calculate_metrics([filed, backfill])
    assert (metrics["total_scans"], metrics["success_rate_pct"]) == (1, 100.0)
    assert metrics["status_counts"] == {"SUCCESS": 1, "FAILED": 1}
    metrics = _calculate_metrics([filed, scan])
    assert (metrics["total_scans"], metrics["success_rate_pct"]) == (2, 50.0)


def test_stats_counts_a_duplicate_only_when_it_was_scanned():
    """A duplicate that was declined in review already has the row of its scan."""
    from scansort.cli.stats import _calculate_metrics

    scans = [
        {"status": "FAILED", "summary": "Failed processing; routed to review folder."},
        {"status": "SUCCESS", "destination_folder": "Bills", "document_type": "Bill"},
    ]
    scanned = {
        "status": "DUPLICATE",
        "destination_folder": "_Review_Needed/Duplicates",
        "summary": "Duplicate scan of 260901_Bill.pdf",
    }
    declined = scanned | {"document_type": "Other"}

    metrics = _calculate_metrics([*scans, declined])
    assert (metrics["total_scans"], metrics["success_rate_pct"]) == (2, 50.0)
    assert metrics["top_document_types"] == {"Bill": 1}
    assert _calculate_metrics([*scans, scanned])["total_scans"] == 3


def test_stats_reports_a_history_that_holds_no_scan(mock_app_dir: Path, capsys):
    _write_stats_records(mock_app_dir, [{"status": "OCR_BACKFILLED"}])

    assert main_cli(["stats"]) == 0
    out = capsys.readouterr().out
    assert "Total Scans:        0" in out
    assert "OCR_BACKFILLED:" in out


@pytest.mark.parametrize(
    ("stored_cost", "expected"),
    [
        (0.00017475, 0.000643),  # rate of releases 0.3.0 to 2.0.0
        (0.0002, 0.0002),
    ],
)
def test_stats_recalculates_only_costs_at_the_retired_rate(
    stored_cost: float, expected: float
):
    from scansort.cli.stats import _calculate_metrics

    metrics = _calculate_metrics(
        [
            {
                "status": "SUCCESS",
                "gemini_model": "gemini-3.1-flash-lite",
                "tokens": {"prompt": 1850, "candidates": 120},
                "estimated_cost_usd": stored_cost,
            }
        ]
    )
    assert metrics["total_cost_usd"] == expected


@pytest.mark.parametrize(
    "bad_field",
    [
        {"tokens": {"prompt": "1,850", "candidates": 10}},
        {"tokens": {"prompt": float("inf")}},
        {"tokens": {"prompt": [1850]}},
        {"destination_folder": 2026},
        {"document_type": 7},
        {"document_type": ["Bill"]},
    ],
)
@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_stats_tolerates_values_of_an_unexpected_type(
    mock_app_dir: Path, capsys, bad_field: dict, flags: list[str]
):
    good = {"status": "SUCCESS", "tokens": {"prompt": 4321, "candidates": 0}}
    _write_stats_records(mock_app_dir, [good, {"status": "SUCCESS"} | bad_field])

    assert main_cli(["stats", *flags]) == 0
    out = capsys.readouterr().out
    if flags:
        assert json.loads(out)["tokens"]["prompt"] == 4321
        assert json.loads(out)["total_scans"] == 2
    else:
        assert "Prompt Tokens:    4,321" in out


def test_stats_shows_a_folder_whose_name_is_not_valid_unicode(
    mock_app_dir: Path, capsys
):
    """Such names come from old Linux file systems; a terminal cannot encode them."""
    _write_stats_records(
        mock_app_dir, [{"status": "SUCCESS", "destination_folder": "Re\udce7us"}]
    )
    assert main_cli(["stats"]) == 0
    out = capsys.readouterr().out
    assert "Re?us:" in out
    out.encode("utf-8")


def test_stats_lists_a_folder_whose_name_starts_like_the_review_folder():
    from scansort.cli.stats import _calculate_metrics

    folders = ("_Review_Needed", "_Review_Needed/Duplicates", "_Review_Needed_Archive")
    metrics = _calculate_metrics(
        [{"status": "SUCCESS", "destination_folder": folder} for folder in folders]
    )
    assert metrics["top_folders"] == {"_Review_Needed_Archive": 1}


def test_stats_excludes_the_configured_fallback_folder(mock_app_dir: Path, capsys):
    (mock_app_dir / "config.json").write_text(
        json.dumps({"fallback_folder": "Unsorted"}), encoding="utf-8"
    )
    folders = ("_Review_Needed", "Unsorted", "Unsorted/Duplicates", "Unsorted Bills")
    _write_stats_records(
        mock_app_dir,
        [{"status": "SUCCESS", "destination_folder": folder} for folder in folders],
    )

    assert main_cli(["stats", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["top_folders"] == {"Unsorted Bills": 1}
    assert data["success_rate_pct"] == 25.0


def test_stats_works_with_an_invalid_config_file(mock_app_dir: Path, capsys):
    (mock_app_dir / "config.json").write_text(
        json.dumps({"max_folder_depth": -1}), encoding="utf-8"
    )
    _write_stats_records(
        mock_app_dir, [{"status": "SUCCESS", "destination_folder": "_Review_Needed"}]
    )

    assert main_cli(["stats", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["top_folders"] == {}


def test_stats_excludes_review_folder_case_insensitively():
    """F26: review/fallback folders of any casing must not appear as destinations."""
    from scansort.cli.stats import _calculate_metrics

    records = [
        {"status": "FAILED", "destination_folder": "_review_needed"},
        {"status": "DUPLICATE", "destination_folder": "_REVIEW_NEEDED"},
        {"status": "SUCCESS", "destination_folder": "Utilities"},
    ]
    metrics = _calculate_metrics(records)
    assert metrics["top_folders"] == {"Utilities": 1}


def test_stats_shows_the_learned_time_in_local_time(mock_app_dir: Path, capsys):
    from scansort.classification.memory import MemoryStore, memory_db_path_for

    _write_stats_records(mock_app_dir, [{"status": "SUCCESS"}])
    MemoryStore(memory_db_path_for(mock_app_dir)).index_record(
        {
            "sha256": "a" * 64,
            "status": "SUCCESS",
            "destination_folder": "Utilities",
            "timestamp": "2026-12-14T21:05:00+00:00",
        }
    )
    assert main_cli(["stats"]) == 0
    assert "2026-12-15 08:05" in capsys.readouterr().out


def test_stats_shows_memory_section(mock_app_dir: Path, capsys):
    from unittest.mock import patch

    _write_stats_records(mock_app_dir, [{"status": "SUCCESS"}])
    summary = {
        "examples": 412,
        "calibrated_folders": {"Finances/Utilities": 0.8},
        "last_learned": "2026-09-13T14:22:00",
        "db_path": str(mock_app_dir / "vectors" / "memory.sqlite3"),
    }
    with patch(
        "scansort.cli.stats._memory_overview", return_value=(summary, "Enabled")
    ):
        assert main_cli(["stats"]) == 0
    out = capsys.readouterr().out
    assert "Filing Memory:" in out
    assert "Examples Learned: 412" in out
    assert "Finances/Utilities 0.80" in out
    assert "2026-09-13 14:22" in out


def test_stats_memory_json_payload(mock_app_dir: Path, capsys):
    from unittest.mock import patch

    _write_stats_records(mock_app_dir, [{"status": "SUCCESS"}])
    summary = {
        "examples": 3,
        "calibrated_folders": {},
        "last_learned": None,
        "db_path": "db",
    }
    with patch(
        "scansort.cli.stats._memory_overview", return_value=(summary, "Enabled")
    ):
        assert main_cli(["stats", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["memory"]["examples"] == 3
    assert data["memory"]["status"] == "Enabled"


def test_memory_overview_status_unknown_on_bad_config():
    from unittest.mock import patch

    from scansort.cli.stats import _memory_overview

    with patch("scansort.core.config.load_config", side_effect=ValueError("bad")):
        assert _memory_overview()[1] == "Unknown"
    with patch("scansort.core.config.load_config", side_effect=RuntimeError("boom")):
        assert _memory_overview()[1] == "Unknown"


def test_format_calibrated_renders_bars():
    from scansort.cli.stats import _format_calibrated

    assert _format_calibrated({}) == "0"
    assert _format_calibrated({"A/B": 0.8, "C": 0.75}) == "2 (A/B 0.80, C 0.75)"


def test_stats_memory_failure_does_not_crash(mock_app_dir: Path, capsys):
    from unittest.mock import patch

    _write_stats_records(mock_app_dir, [{"status": "SUCCESS"}])
    with patch(
        "scansort.classification.memory.memory_summary",
        side_effect=RuntimeError("boom"),
    ):
        assert main_cli(["stats"]) == 0
        assert "Total Scans:" in capsys.readouterr().out
    with patch(
        "scansort.classification.memory.memory_summary",
        side_effect=RuntimeError("boom"),
    ):
        assert main_cli(["stats", "--json"]) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["total_scans"] == 1


def test_stats_recognises_a_review_folder_whose_name_is_not_valid_unicode(
    mock_app_dir: Path, capsys
):
    folder = "Re\udce7us"  # an old Linux file system can hold such a name
    save_config(AppConfig(fallback_folder=folder))
    rows = [
        {"status": "SUCCESS", "destination_folder": name} for name in (folder, "Bills")
    ]
    (mock_app_dir / HISTORY_JSONL_NAME).write_text(
        "".join(json.dumps(row) + "\n" for row in rows)
    )
    assert main_cli(["stats", "--json"]) == 0
    metrics = json.loads(capsys.readouterr().out)
    assert metrics["success_rate_pct"] == 50.0
    assert metrics["top_folders"] == {"Bills": 1}
