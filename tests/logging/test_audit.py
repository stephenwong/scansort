"""Unit tests for scansort.logging.audit module."""

import csv
import json
from datetime import datetime as _dt
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from scansort.logging import AuditLogger
from scansort.logging import audit as audit_module


def test_audit_logger_records_jsonl_and_csv(tmp_path: Path):
    log_dir = tmp_path / "logs"
    jsonl_path = log_dir / "history.jsonl"
    csv_path = log_dir / "history.csv"
    mirror_csv = tmp_path / "Documents" / "_ScanSort_History.csv"

    logger = AuditLogger(
        jsonl_path=jsonl_path, csv_path=csv_path, mirror_csv_path=mirror_csv
    )

    entry = {
        "sha256": "abc1234567890",
        "original_filename": "scan001.pdf",
        "original_path": "/inbox/scan001.pdf",
        "new_filename": "260901_Origin_Energy_Bill.pdf",
        "destination_folder": "Utilities/Electricity",
        "destination_path": "/docs/Utilities/Electricity/260901_Origin_Energy_Bill.pdf",
        "summary": "Electricity bill",
        "status": "SUCCESS",
    }

    logger.log_scan(entry)

    assert jsonl_path.exists()
    assert csv_path.exists()
    assert mirror_csv.exists()

    # Verify JSONL
    line = jsonl_path.read_text(encoding="utf-8").strip()
    data = json.loads(line)
    assert data["sha256"] == "abc1234567890"
    assert data["new_filename"] == "260901_Origin_Energy_Bill.pdf"
    assert "timestamp" in data

    # Verify CSV
    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
        assert len(rows) == 1
        assert rows[0]["New Filename"] == "260901_Origin_Energy_Bill.pdf"
        assert rows[0]["Folder"] == "Utilities/Electricity"


def test_audit_logger_ensure_csv_headers_atomic(tmp_path: Path):
    """Verify that _ensure_csv_headers creates headers if file doesn't exist."""
    csv_path = tmp_path / "history.csv"
    logger = AuditLogger(
        jsonl_path=tmp_path / "history.jsonl",
        csv_path=csv_path,
    )

    # First write should create headers
    entry = {
        "sha256": "hash1",
        "original_filename": "orig.pdf",
        "original_path": "/path/orig.pdf",
        "new_filename": "new.pdf",
        "destination_folder": "Docs",
        "destination_path": "/docs/new.pdf",
        "summary": "Summary",
        "status": "SUCCESS",
    }
    logger.log_scan(entry)

    with open(csv_path, newline="", encoding="utf-8") as f:
        lines = f.readlines()
        assert len(lines) == 2  # Header + 1 record
        assert "Timestamp" in lines[0]
        assert "New Filename" in lines[0]


def test_audit_logger_os_error_handling(tmp_path: Path):
    """Audit logger should survive OSError when writing files without crashing."""
    logger = AuditLogger(
        jsonl_path=tmp_path / "history.jsonl",
        csv_path=tmp_path / "history.csv",
    )
    with patch("builtins.open", side_effect=OSError("Read-only filesystem")):
        # Should not raise exception
        logger.log_scan({"status": "SUCCESS"})


def test_audit_logger_ensure_csv_headers_zero_byte_file(tmp_path: Path):
    """_ensure_csv_headers should write header if file exists but is 0 bytes."""
    csv_path = tmp_path / "history.csv"
    csv_path.touch()  # 0 bytes
    logger = AuditLogger(
        jsonl_path=tmp_path / "history.jsonl",
        csv_path=csv_path,
    )
    logger._ensure_csv_headers(csv_path)
    content = csv_path.read_text(encoding="utf-8")
    assert "Timestamp" in content


def test_audit_logger_ensure_csv_headers_os_error(tmp_path: Path):
    """_ensure_csv_headers should handle OSError gracefully."""
    error_csv = tmp_path / "error.csv"
    error_csv.touch()
    logger = AuditLogger(
        jsonl_path=tmp_path / "history.jsonl",
        csv_path=tmp_path / "history.csv",
    )
    with patch.object(Path, "stat", side_effect=OSError("Disk error")):
        logger._ensure_csv_headers(error_csv)


def test_ensure_csv_headers_concurrent_creation_never_truncates(tmp_path: Path):
    """Header initialization must never truncate rows another process appended."""
    csv_path = tmp_path / "history.csv"
    logger = AuditLogger(
        jsonl_path=tmp_path / "history.jsonl",
        csv_path=csv_path,
    )
    # Simulate a concurrent process that created the file and appended a row
    # before this writer acquired the lock.
    csv_path.write_text("MUST_SURVIVE\n", encoding="utf-8")

    with patch("scansort.logging.audit.open", wraps=open) as mock_open:
        logger._ensure_csv_headers(csv_path)

    modes = [call.args[1] for call in mock_open.call_args_list if len(call.args) > 1]
    assert "w" not in modes and "x" not in modes
    assert csv_path.read_text(encoding="utf-8") == "MUST_SURVIVE\n"


def test_ensure_csv_headers_migrates_legacy_schema(tmp_path: Path):
    """An existing short-header CSV is padded to the canonical schema."""
    csv_path = tmp_path / "history.csv"
    legacy_headers = [header for header, _ in audit_module.CSV_FIELD_MAPPING][:-2]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(legacy_headers)
        writer.writerow(
            [
                "2026-01-01T00:00:00+00:00",
                "2026-01-01 11:00:00",
                "scan.pdf",
                "260101_Scan.pdf",
                "Utilities",
                "/docs/Utilities/260101_Scan.pdf",
                "abc123",
                "Electricity bill",
                "SUCCESS",
            ]
        )

    logger = AuditLogger(jsonl_path=tmp_path / "h.jsonl", csv_path=csv_path)
    logger._ensure_csv_headers(csv_path)

    with open(csv_path, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    assert rows[0] == audit_module.CSV_HEADERS
    assert all(len(row) == len(audit_module.CSV_HEADERS) for row in rows)
    assert rows[1][2] == "scan.pdf"
    assert rows[1][8] == "SUCCESS"
    assert rows[1][9:] == ["", ""]

    # Subsequent appends stay aligned with the migrated header.
    logger.log_scan({"status": "SUCCESS", "original_filename": "next.pdf"})
    with open(csv_path, newline="", encoding="utf-8") as f:
        final_rows = list(csv.reader(f))
    assert all(len(row) == len(audit_module.CSV_HEADERS) for row in final_rows)


def test_ensure_csv_headers_leaves_unknown_header_untouched(tmp_path: Path):
    """A foreign CSV shape is never rewritten (only recognized prefix schemas)."""
    csv_path = tmp_path / "history.csv"
    original = "Foo,Bar\n1,2\n"
    csv_path.write_text(original, encoding="utf-8")

    logger = AuditLogger(jsonl_path=tmp_path / "h.jsonl", csv_path=csv_path)
    logger._ensure_csv_headers(csv_path)

    assert csv_path.read_text(encoding="utf-8") == original


def test_migrate_csv_header_skips_blank_first_line(tmp_path: Path):
    csv_path = tmp_path / "history.csv"
    csv_path.write_text("\nrowdata\n", encoding="utf-8")
    logger = AuditLogger(jsonl_path=tmp_path / "h.jsonl", csv_path=csv_path)

    logger._migrate_csv_header(csv_path)

    assert csv_path.read_text(encoding="utf-8") == "\nrowdata\n"


def test_migrate_csv_header_survives_unreadable_file(tmp_path: Path):
    csv_path = tmp_path / "history.csv"
    legacy_headers = [header for header, _ in audit_module.CSV_FIELD_MAPPING][:-2]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(legacy_headers)
    logger = AuditLogger(jsonl_path=tmp_path / "h.jsonl", csv_path=csv_path)

    with patch("scansort.logging.audit.open", side_effect=OSError("locked")):
        logger._migrate_csv_header(csv_path)

    assert csv_path.read_text(encoding="utf-8").startswith("Timestamp")


def test_migrate_csv_header_survives_full_read_error(tmp_path: Path):
    csv_path = tmp_path / "history.csv"
    legacy_headers = [header for header, _ in audit_module.CSV_FIELD_MAPPING][:-2]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(legacy_headers)
    logger = AuditLogger(jsonl_path=tmp_path / "h.jsonl", csv_path=csv_path)

    real_open = open
    calls = {"count": 0}

    def flaky_open(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] >= 2:
            raise OSError("gone")
        return real_open(*args, **kwargs)

    with patch("scansort.logging.audit.open", side_effect=flaky_open):
        logger._migrate_csv_header(csv_path)

    assert calls["count"] == 2


def test_migrate_csv_header_survives_rewrite_failure(tmp_path: Path):
    csv_path = tmp_path / "history.csv"
    legacy_headers = [header for header, _ in audit_module.CSV_FIELD_MAPPING][:-2]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(legacy_headers)
        writer.writerow(["x"] * len(legacy_headers))
    logger = AuditLogger(jsonl_path=tmp_path / "h.jsonl", csv_path=csv_path)

    with patch("scansort.logging.audit.atomic_write", side_effect=OSError("read-only")):
        logger._migrate_csv_header(csv_path)

    with open(csv_path, newline="", encoding="utf-8") as f:
        assert next(csv.reader(f)) == legacy_headers


def test_failed_migration_is_not_retried_on_every_append(tmp_path: Path):
    """A persistently failing migration must be attempted once, not O(N^2) times."""
    csv_path = tmp_path / "history.csv"
    legacy_headers = [header for header, _ in audit_module.CSV_FIELD_MAPPING][:-2]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(legacy_headers)

    logger = AuditLogger(jsonl_path=tmp_path / "h.jsonl", csv_path=csv_path)
    with patch(
        "scansort.logging.audit.atomic_write", side_effect=OSError("read-only")
    ) as fake_atomic:
        for _ in range(5):
            logger.log_scan({"status": "SUCCESS"})

    assert fake_atomic.call_count == 1


def test_log_scan_neutralizes_spreadsheet_formula_cells(tmp_path: Path):
    jsonl_path = tmp_path / "history.jsonl"
    csv_path = tmp_path / "history.csv"
    logger = AuditLogger(jsonl_path=jsonl_path, csv_path=csv_path)

    logger.log_scan(
        {
            "sha256": "hash1",
            "original_filename": '=HYPERLINK("http://evil")-x.pdf',
            "new_filename": "260901_Doc.pdf",
            "destination_folder": "Utilities",
            "destination_path": "/docs/Utilities/260901_Doc.pdf",
            "summary": "=cmd|'/C calc'!A0",
            "status": "SUCCESS",
        }
    )

    text = csv_path.read_text(encoding="utf-8")
    assert "'=cmd|'/C calc'!A0" in text
    assert "'=HYPERLINK" in text
    assert ",=cmd|" not in text
    assert ',"=cmd|' not in text

    # JSONL stays verbatim (source of truth).
    jsonl_text = jsonl_path.read_text(encoding="utf-8")
    assert "=cmd|'/C calc'!A0" in jsonl_text


def test_log_scan_survives_lone_surrogates(tmp_path: Path):
    jsonl_path = tmp_path / "history.jsonl"
    csv_path = tmp_path / "history.csv"
    logger = AuditLogger(jsonl_path=jsonl_path, csv_path=csv_path)

    # A lone surrogate is not encodable under strict UTF-8.
    logger.log_scan(
        {
            "sha256": "hash2",
            "original_filename": "scan.pdf",
            "new_filename": "260901_Doc.pdf",
            "destination_folder": "Utilities",
            "destination_path": "/docs/260901_Doc.pdf",
            "summary": "caf\udce9 content",
            "status": "SUCCESS",
        }
    )

    csv_text = csv_path.read_text(encoding="utf-8")
    assert "caf? content" in csv_text
    jsonl_text = jsonl_path.read_text(encoding="utf-8")
    assert json.loads(jsonl_text)["summary"] == "caf\udce9 content"


def test_log_scan_local_time_always_australia_sydney(tmp_path, monkeypatch):
    sydney_tz = ZoneInfo("Australia/Sydney")

    # 2026-01-31T13:30Z == 2026-02-01 00:30 Sydney (AEDT, UTC+11).
    frozen_utc = _dt.fromisoformat("2026-01-31T13:30:00+00:00")

    class _FrozenDateTime(_dt):
        @classmethod
        def now(cls, tz=None):
            return frozen_utc if tz is None else frozen_utc.astimezone(tz)

    monkeypatch.setattr(audit_module, "datetime", _FrozenDateTime)

    jsonl_path = tmp_path / "history.jsonl"
    logger = AuditLogger(jsonl_path=jsonl_path, csv_path=tmp_path / "history.csv")

    logger.log_scan({"status": "SUCCESS"})

    record = json.loads(jsonl_path.read_text(encoding="utf-8").strip())
    assert record["local_time"].startswith("2026-02-01 00:30")
    # The machine-independent UTC instant is preserved as an ISO +00:00 stamp.
    assert record["timestamp"].endswith("+00:00")


def test_ensure_csv_headers_uses_interprocess_lock(tmp_path: Path):
    from unittest.mock import MagicMock, patch

    from scansort.logging.audit import AuditLogger

    csv_path = tmp_path / "history.csv"
    logger_ = AuditLogger(jsonl_path=tmp_path / "h.jsonl", csv_path=csv_path)

    with patch("scansort.logging.audit.interprocess_file_lock") as mock_lock:
        mock_lock.return_value.__enter__ = MagicMock(return_value=None)
        mock_lock.return_value.__exit__ = MagicMock(return_value=False)
        logger_._ensure_csv_headers(csv_path)

    mock_lock.assert_called_once()
    assert str(mock_lock.call_args[0][0]).endswith(".lock")


def test_log_scan_survives_unserializable_value(tmp_path: Path):
    """F66: a non-JSON value must not skip both audit sinks."""
    from datetime import UTC, datetime

    jsonl_path = tmp_path / "history.jsonl"
    csv_path = tmp_path / "history.csv"
    logger = AuditLogger(jsonl_path=jsonl_path, csv_path=csv_path)

    logger.log_scan({"status": "SUCCESS", "custom": datetime.now(UTC)})

    assert jsonl_path.exists()
    assert csv_path.exists()
    entry = json.loads(jsonl_path.read_text(encoding="utf-8").strip())
    assert entry["status"] == "SUCCESS"


def test_ensure_csv_headers_skips_repeat_lock_when_bootstrapped(tmp_path: Path):
    """log_scan holds interprocess_file_lock per CSV append to avoid migration races."""
    jsonl_path = tmp_path / "history.jsonl"
    csv_path = tmp_path / "history.csv"
    logger_ = AuditLogger(jsonl_path=jsonl_path, csv_path=csv_path)

    with patch(
        "scansort.logging.audit.interprocess_file_lock",
        side_effect=lambda *a, **kw: __import__("contextlib").nullcontext(),
    ) as mock_lock:
        logger_.log_scan({"status": "SUCCESS", "sha256": "1"})
        logger_.log_scan({"status": "SUCCESS", "sha256": "2"})
        logger_.log_scan({"status": "SUCCESS", "sha256": "3"})

    assert mock_lock.call_count == 3
