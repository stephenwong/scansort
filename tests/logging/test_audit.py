"""Unit tests for scansort.logging.audit module."""

import csv
import io
import json
from datetime import datetime as _dt
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scansort.cli.history import load_history_records
from scansort.logging import AuditLogger
from scansort.logging import audit as audit_module
from scansort.platform.instance_guard import instance_guard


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


def test_audit_logger_ensure_csv_headers_os_error(tmp_path: Path, caplog):
    """_ensure_csv_headers should handle OSError gracefully."""
    error_csv = tmp_path / "error.csv"
    error_csv.touch()
    logger = AuditLogger(
        jsonl_path=tmp_path / "history.jsonl",
        csv_path=tmp_path / "history.csv",
    )
    with patch(
        "scansort.logging.audit.interprocess_file_lock",
        side_effect=OSError("Disk error"),
    ):
        logger._ensure_csv_headers(error_csv)
    assert error_csv.read_bytes() == b""
    assert f"Failed to initialize CSV header at {error_csv}: Disk error" in caplog.text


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

    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))
    assert rows[0] == audit_module.CSV_HEADERS
    assert all(len(row) == len(audit_module.CSV_HEADERS) for row in rows)
    assert rows[1][2] == "scan.pdf"
    assert rows[1][8] == "SUCCESS"
    assert rows[1][9:] == ["", ""]

    # Subsequent appends stay aligned with the migrated header.
    logger.log_scan({"status": "SUCCESS", "original_filename": "next.pdf"})
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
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


def _audit_logger(folder: Path, mirror: Path | None = None) -> AuditLogger:
    return AuditLogger(
        jsonl_path=folder / "history.jsonl",
        csv_path=folder / "history.csv",
        mirror_csv_path=mirror,
    )


def _csv_rows(path: Path) -> list[list[str]]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.reader(f))


@pytest.mark.parametrize("tail", [b'{"status": "SUCC', b"\0" * 64, b""])
def test_record_after_an_unfinished_line_is_not_lost(tmp_path: Path, tail: bytes):
    """A power cut can leave a line without its end, or zero bytes."""
    logger = _audit_logger(tmp_path)
    logger.log_scan({"status": "SUCCESS", "new_filename": "first.pdf"})
    for path in (logger.jsonl_path, logger.csv_path):
        path.write_bytes(
            path.read_bytes().rstrip(b"\r\n") + (b"\n" + tail) * bool(tail)
        )

    logger.log_scan({"status": "SUCCESS", "new_filename": "second.pdf"})

    records = load_history_records(logger.jsonl_path)
    assert records is not None
    assert [r["new_filename"] for r in records] == ["first.pdf", "second.pdf"]
    names = [row[3] for row in _csv_rows(logger.csv_path)[1:] if len(row) > 3]
    assert names == ["first.pdf", "second.pdf"]


@pytest.mark.parametrize("cut", [b'"Bill, for po', b'"Bill, for ""po', b'"Bill, for "'])
def test_row_cut_off_in_a_quoted_cell_does_not_swallow_the_next_rows(
    tmp_path: Path, cut: bytes
):
    logger = _audit_logger(tmp_path)
    logger.log_scan({"status": "SUCCESS", "new_filename": "first.pdf"})
    with open(logger.csv_path, "ab") as f:
        f.write(b"2026-01-01,2026-01-01,a.pdf,cut.pdf,Bills,a,b," + cut)

    for name in ("second.pdf", "third.pdf"):
        logger.log_scan({"status": "SUCCESS", "new_filename": name})

    names = [row[3] for row in _csv_rows(logger.csv_path)[1:]]
    assert names == ["first.pdf", "cut.pdf", "second.pdf", "third.pdf"]


def test_last_history_record_without_a_line_end_stays_readable(tmp_path: Path):
    """An editor can remove the last line end; a quote in the text is no damage."""
    logger = _audit_logger(tmp_path)
    logger.log_scan({"status": "SUCCESS", "new_filename": '5" disk.pdf'})
    logger.jsonl_path.write_bytes(logger.jsonl_path.read_bytes().rstrip())

    logger.log_scan({"status": "SUCCESS", "new_filename": "second.pdf"})

    records = load_history_records(logger.jsonl_path) or []
    assert [r["new_filename"] for r in records] == ['5" disk.pdf', "second.pdf"]


def test_partly_written_line_is_removed_before_it_is_repeated(
    tmp_path: Path, monkeypatch
):
    """On a full drive only the first part of a line may reach the file."""
    monkeypatch.setattr(audit_module, "JSONL_RETRY_S", 0.0)
    logger = _audit_logger(tmp_path)
    logger.log_scan({"status": "SUCCESS", "new_filename": "a.pdf"})
    before = [p.read_bytes() for p in (logger.jsonl_path, logger.csv_path)]

    class _FullDrive(io.FileIO):
        def write(self, data) -> int:
            return super().write(bytes(data)[:20])

    def _open_on_full_drive(file, mode="r", *args, **kwargs):
        if mode == "ab+":
            return _FullDrive(file, "ab+")
        return open(file, mode, *args, **kwargs)

    with patch("scansort.logging.audit.open", _open_on_full_drive, create=True):
        assert logger.log_scan({"status": "SUCCESS", "new_filename": "b.pdf"}) is False
    assert [p.read_bytes() for p in (logger.jsonl_path, logger.csv_path)] == before

    logger.log_scan({"status": "SUCCESS", "new_filename": "c.pdf"})
    assert [row[3] for row in _csv_rows(logger.csv_path)[1:]] == [
        "a.pdf",
        "b.pdf",
        "c.pdf",
    ]


@pytest.mark.parametrize("error", [None, OSError("not supported on this share")])
def test_appended_line_is_synced_and_written_once(tmp_path: Path, monkeypatch, error):
    """The line is already in the file when the sync fails."""
    fsync = MagicMock(side_effect=error)
    monkeypatch.setattr("scansort.logging.audit.os.fsync", fsync)
    logger = _audit_logger(tmp_path)

    assert logger.log_scan({"status": "SUCCESS", "sha256": "a"}) is True

    assert fsync.call_count == 2  # history.jsonl and history.csv
    assert len(load_history_records(logger.jsonl_path) or []) == 1
    assert len(_csv_rows(logger.csv_path)) == 2


def _refuse_appends(path: Path, times: int):
    """Return an ``open`` that refuses *path* for writing the first *times* times."""
    refused = 0

    def guarded_open(file, mode="r", *args, **kwargs):
        nonlocal refused
        if Path(file) == path and "r" not in mode and refused < times:
            refused += 1
            raise PermissionError("in use by another program")
        return open(file, mode, *args, **kwargs)

    return guarded_open


def test_history_record_is_written_after_a_short_refusal(tmp_path: Path):
    logger = _audit_logger(tmp_path)
    refusing = _refuse_appends(logger.jsonl_path, 2)
    with patch("scansort.logging.audit.open", refusing, create=True):
        assert logger.log_scan({"status": "SUCCESS", "sha256": "a"}) is True
    assert [r["sha256"] for r in load_history_records(logger.jsonl_path) or []] == ["a"]


def test_log_scan_tells_when_the_history_record_is_missing(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(audit_module, "JSONL_RETRY_S", 0.0)
    logger = _audit_logger(tmp_path)
    refusing = _refuse_appends(logger.jsonl_path, 100)
    with patch("scansort.logging.audit.open", refusing, create=True):
        assert logger.log_scan({"status": "SUCCESS", "sha256": "a"}) is False
    assert not logger.jsonl_path.exists()
    assert len(_csv_rows(logger.csv_path)) == 2


def test_history_csv_is_locked_during_the_header_check_and_the_append(tmp_path: Path):
    """A header upgrade in between would replace the file and lose the new row."""
    logger = _audit_logger(tmp_path)
    logger.csv_path.write_text("Timestamp,Local Time\n", encoding="utf-8")
    held: list[bool] = []

    def recording_open(file, *args, **kwargs):
        if Path(file) == logger.csv_path:
            with instance_guard(tmp_path / "history.csv.lock") as acquired:
                held.append(not acquired)
        return open(file, *args, **kwargs)

    with patch("scansort.logging.audit.open", recording_open, create=True):
        logger.log_scan({"status": "SUCCESS", "new_filename": "new.pdf"})
    assert len(held) == 4  # header check, two reads for the upgrade, append
    assert all(held)
    assert _csv_rows(logger.csv_path)[-1][3] == "new.pdf"


def test_csv_row_is_written_although_the_lock_cannot_be_taken(tmp_path: Path):
    logger = _audit_logger(tmp_path)
    with patch(
        "scansort.logging.audit.interprocess_file_lock",
        side_effect=OSError("no locks on this mount"),
    ):
        logger.log_scan({"status": "SUCCESS", "new_filename": "new.pdf"})
    assert [row[3] for row in _csv_rows(logger.csv_path)] == ["New Filename", "new.pdf"]


def test_damaged_history_csv_does_not_affect_the_filing(tmp_path: Path, caplog):
    logger = _audit_logger(tmp_path)
    logger.csv_path.write_bytes(b"\0" * 200_000)
    assert logger.log_scan({"status": "SUCCESS", "sha256": "a"}) is True
    assert len(load_history_records(logger.jsonl_path) or []) == 1
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1
    assert "Failed to inspect CSV header" in errors[0]


def test_new_mirror_starts_with_the_earlier_filings(tmp_path: Path):
    mirror = tmp_path / "Documents" / "_ScanSort_History.csv"
    logger = _audit_logger(tmp_path)
    for name in ("a.pdf", "b.pdf", "c.pdf"):
        logger.log_scan({"status": "SUCCESS", "new_filename": name})
    logger.mirror_csv_path = mirror
    logger.log_scan({"status": "SUCCESS", "new_filename": "d.pdf"})

    rows = _csv_rows(mirror)
    assert [row[3] for row in rows] == [
        "New Filename",
        "a.pdf",
        "b.pdf",
        "c.pdf",
        "d.pdf",
    ]
    assert rows == _csv_rows(logger.csv_path)


@pytest.mark.parametrize("change", ["deleted", "emptied"])
def test_missing_or_empty_mirror_is_restored_with_the_earlier_filings(
    tmp_path: Path, change: str
):
    mirror = tmp_path / "Documents" / "_ScanSort_History.csv"
    logger = _audit_logger(tmp_path, mirror)
    logger.log_scan({"status": "SUCCESS", "new_filename": "a.pdf"})
    for count, name in enumerate(("b.pdf", "c.pdf"), start=2):
        if change == "deleted":
            mirror.unlink()
        else:
            mirror.write_bytes(b"")
        logger.log_scan({"status": "SUCCESS", "new_filename": name})
        assert len(_csv_rows(mirror)) == 1 + count
        assert _csv_rows(mirror) == _csv_rows(logger.csv_path)


def _log(logger: AuditLogger, name: str) -> None:
    logger.log_scan({"status": "SUCCESS", "new_filename": name})


@pytest.mark.parametrize("locked", ["mirror", "history"])
def test_new_mirror_holds_the_rows_that_waited_once(tmp_path: Path, locked: str):
    """The mirror is created again while rows still wait for one of the files."""
    mirror = tmp_path / "Documents" / "_ScanSort_History.csv"
    logger = _audit_logger(tmp_path, mirror)
    _log(logger, "a.pdf")
    path = mirror if locked == "mirror" else logger.csv_path
    with patch("scansort.logging.audit.open", _refuse_appends(path, 100), create=True):
        _log(logger, "b.pdf")
        if locked == "history":
            mirror.unlink()
            _log(logger, "c.pdf")
    if locked == "mirror":
        mirror.unlink()
        _log(logger, "c.pdf")
    _log(logger, "d.pdf")

    assert [row[3] for row in _csv_rows(mirror)[1:]] == [
        "a.pdf",
        "b.pdf",
        "c.pdf",
        "d.pdf",
    ]
    assert _csv_rows(mirror) == _csv_rows(logger.csv_path)


def test_rows_wait_while_the_documents_drive_is_away(tmp_path: Path):
    """An existing mirror that is out of reach looks like a missing one."""
    documents = tmp_path / "Documents"
    logger = _audit_logger(tmp_path, documents / "_ScanSort_History.csv")
    _log(logger, "a.pdf")
    away = documents.rename(tmp_path / "away")
    documents.write_text("")  # the folder can neither be found nor created
    _log(logger, "b.pdf")
    _log(logger, "c.pdf")
    documents.unlink()
    away.rename(documents)
    _log(logger, "d.pdf")

    assert len(_csv_rows(logger.csv_path)) == 5
    assert _csv_rows(logger.mirror_csv_path) == _csv_rows(logger.csv_path)


@pytest.mark.parametrize("change", ["deleted", "emptied"])
def test_history_csv_gets_its_header_again(tmp_path: Path, change: str):
    """The user can remove or empty the file while ScanSort is running."""
    logger = _audit_logger(tmp_path)
    logger.log_scan({"status": "SUCCESS", "new_filename": "a.pdf"})
    if change == "deleted":
        logger.csv_path.unlink()
    else:
        logger.csv_path.write_bytes(b"")

    logger.log_scan({"status": "SUCCESS", "new_filename": "b.pdf"})

    header, *rows = _csv_rows(logger.csv_path)
    assert header == audit_module.CSV_HEADERS
    assert [row[3] for row in rows] == ["b.pdf"]


def test_history_csv_is_marked_as_utf8_for_excel(tmp_path: Path):
    mirror = tmp_path / "Documents" / "_ScanSort_History.csv"
    logger = _audit_logger(tmp_path, mirror)
    for summary in ("Zürich", "Café – 45 €"):
        logger.log_scan({"status": "SUCCESS", "summary": summary})

    mark = b"\xef\xbb\xbf"
    for path in (logger.csv_path, mirror):
        content = path.read_bytes()
        assert content.startswith(mark)
        assert content.count(mark) == 1
        assert content.count(b"Timestamp") == 1
        assert [row[7] for row in _csv_rows(path)[1:]] == ["Zürich", "Café – 45 €"]


def test_marked_csv_with_fewer_columns_is_still_upgraded(tmp_path: Path):
    logger = _audit_logger(tmp_path)
    old_header = ",".join(audit_module.CSV_HEADERS[:9])
    logger.csv_path.write_text(f"{old_header}\n", encoding="utf-8-sig")
    logger.log_scan({"status": "SUCCESS", "ocr_engine": "tesseract"})
    rows = _csv_rows(logger.csv_path)
    assert rows[0] == audit_module.CSV_HEADERS
    assert rows[1][9] == "tesseract"
    assert logger.csv_path.read_bytes().count(b"\xef\xbb\xbf") == 1


def test_rows_missed_while_excel_locks_the_csv_are_written_later(
    tmp_path: Path, monkeypatch
):
    paths = {
        "jsonl_path": tmp_path / "history.jsonl",
        "csv_path": tmp_path / "history.csv",
        "mirror_csv_path": tmp_path / "Documents" / "mirror.csv",
    }
    csv_path = paths["csv_path"]
    locked = False
    real_open = open

    def _open(file, mode="r", *args, **kwargs):
        if locked and Path(file) == csv_path and mode[0] != "r":
            raise PermissionError(13, "The file is used by another process")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(audit_module, "open", _open, raising=False)

    def _log(name: str) -> None:
        # Undo and the windows each create a logger of their own.
        AuditLogger(**paths).log_scan({"new_filename": name, "status": "SUCCESS"})

    _log("a.pdf")
    locked = True
    _log("b.pdf")
    _log("c.pdf")
    locked = False
    _log("d.pdf")
    _log("e.pdf")

    for path in (csv_path, paths["mirror_csv_path"]):
        with real_open(path, newline="", encoding="utf-8-sig") as f:
            names = [row["New Filename"] for row in csv.DictReader(f)]
        assert names == ["a.pdf", "b.pdf", "c.pdf", "d.pdf", "e.pdf"], path
