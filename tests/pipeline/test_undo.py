"""Unit tests for scansort.undo module."""

import csv
import errno
import hashlib
import json
import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest

from scansort.core.config import AppConfig
from scansort.logging import AuditLogger
from scansort.pipeline.undo import preview_undo, run_undo, undo_last_move
from scansort.pipeline.watcher import should_process_path


def _create_undo_entry(original_path: Path, destination_path: Path) -> dict:
    return {
        "status": "SUCCESS",
        "original_filename": original_path.name,
        "new_filename": destination_path.name,
        "original_path": str(original_path),
        "destination_path": str(destination_path),
        "target_folder": "Utilities",
        "confidence": 0.95,
        "summary": "Bill",
        "sha256": "fakehash",
    }


def test_undo_last_move_success(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs = tmp_path / "Documents" / "Utilities"
    docs.mkdir(parents=True)

    moved_file = docs / "260901_Origin_Energy_Bill.pdf"
    moved_file.write_bytes(b"content")

    jsonl_path = tmp_path / "history.jsonl"
    original_inbox_file = inbox / "scan001.pdf"

    entry = _create_undo_entry(original_inbox_file, moved_file)
    jsonl_path.write_text(f"{json.dumps(entry)}\n", encoding="utf-8")

    undone_path = undo_last_move(jsonl_path)
    assert undone_path == inbox / f"_undone_{original_inbox_file.name}"
    assert undone_path.exists()
    assert not moved_file.exists()

    # Check status was updated
    last_line = jsonl_path.read_text(encoding="utf-8").strip().splitlines()[-1]
    assert json.loads(last_line)["status"] == "UNDONE"


def test_undo_last_move_survives_corrupt_history_bytes(tmp_path: Path):
    """The filing before the damaged line can still be undone."""
    filed = tmp_path / "Documents" / "260901_Bill.pdf"
    filed.parent.mkdir()
    filed.write_bytes(b"content")
    entry = _create_undo_entry(tmp_path / "Inbox" / "scan.pdf", filed)
    jsonl_path = tmp_path / "history.jsonl"
    jsonl_path.write_bytes(json.dumps(entry).encode() + b"\n\xff\n")

    assert undo_last_move(jsonl_path) == tmp_path / "Inbox" / "_undone_scan.pdf"


@pytest.mark.parametrize("with_mirror", [False, True])
def test_undo_updates_csv_audit_logs(tmp_path: Path, with_mirror: bool):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs = tmp_path / "Documents" / "Utilities"
    docs.mkdir(parents=True)

    moved_file = docs / "260901_Bill.pdf"
    moved_file.write_bytes(b"content")

    jsonl_path = tmp_path / "history.jsonl"
    csv_path = tmp_path / "history.csv"
    mirror_csv = (
        (tmp_path / "Documents" / "_ScanSort_History.csv") if with_mirror else None
    )
    orig_file = inbox / "bill.pdf"

    AuditLogger(
        jsonl_path=jsonl_path, csv_path=csv_path, mirror_csv_path=mirror_csv
    ).log_scan(_create_undo_entry(orig_file, moved_file))

    restored = undo_last_move(jsonl_path, csv_path=csv_path, mirror_csv_path=mirror_csv)
    assert restored is not None

    targets = [csv_path] + ([mirror_csv] if with_mirror else [])
    for target in targets:
        with open(target, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
            assert len(rows) == 2
            assert rows[-1]["Status"] == "UNDONE"


def test_undo_skips_missing_destination_and_restores_earlier(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs = tmp_path / "Documents" / "Utilities"
    docs.mkdir(parents=True)

    # Earlier file exists
    f1 = docs / "260901_Older.pdf"
    f1.write_bytes(b"older")
    # Later file does not exist (was deleted manually by user)
    f2 = docs / "260902_Newer.pdf"

    jsonl_path = tmp_path / "history.jsonl"
    r1 = {
        "status": "SUCCESS",
        "destination_path": str(f1),
        "original_path": str(inbox / "older.pdf"),
    }
    r2 = {
        "status": "SUCCESS",
        "destination_path": str(f2),
        "original_path": str(inbox / "newer.pdf"),
    }
    jsonl_path.write_text(f"{json.dumps(r1)}\n{json.dumps(r2)}\n", encoding="utf-8")

    # Should skip missing f2 and restore f1
    restored = undo_last_move(jsonl_path)
    assert restored is not None
    assert restored == inbox / "_undone_older.pdf"
    assert restored.exists()
    assert not f1.exists()


def test_undo_permission_error_handled_cleanly(tmp_path: Path):
    docs = tmp_path / "docs"
    docs.mkdir()
    f = docs / "locked.pdf"
    f.touch()

    jsonl_path = tmp_path / "history.jsonl"
    r = {
        "status": "SUCCESS",
        "destination_path": str(f),
        "original_path": str(tmp_path / "inbox" / "scan.pdf"),
    }
    jsonl_path.write_text(json.dumps(r) + "\n", encoding="utf-8")

    with (
        patch("scansort.core.fs.os.replace", side_effect=OSError(18, "other drive")),
        patch(
            "scansort.core.fs._copy_complete",
            side_effect=PermissionError("[WinError 32] File locked"),
        ),
        pytest.raises(PermissionError, match="File locked"),
    ):
        undo_last_move(jsonl_path)

    # Ensure no UNDONE status was recorded in history
    last_line = jsonl_path.read_text(encoding="utf-8").strip().splitlines()[-1]
    assert json.loads(last_line)["status"] == "SUCCESS"


def test_undo_skips_record_missing_original_path(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs = tmp_path / "Documents" / "Utilities"
    docs.mkdir(parents=True)

    older = docs / "260901_Older.pdf"
    older.write_bytes(b"older")
    newer = docs / "260902_Newer.pdf"
    newer.write_bytes(b"newer")

    jsonl_path = tmp_path / "history.jsonl"
    malformed = {
        "status": "SUCCESS",
        "destination_path": str(newer),  # existing, but missing original_path
    }
    valid = {
        "status": "SUCCESS",
        "destination_path": str(older),
        "original_path": str(inbox / "older.pdf"),
    }
    jsonl_path.write_text(f"{json.dumps(malformed)}\n{json.dumps(valid)}\n")

    restored = undo_last_move(jsonl_path)
    assert restored is not None
    assert restored == inbox / "_undone_older.pdf"
    assert not older.exists()


def test_undo_skips_directory_at_recorded_destination(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs = tmp_path / "Documents"
    docs.mkdir(parents=True)

    # The recorded "file" destination is now a populated directory.
    folder_dest = docs / "260901_Bill.pdf"
    folder_dest.mkdir()
    (folder_dest / "child.txt").write_text("user data")

    jsonl_path = tmp_path / "history.jsonl"
    r = {
        "status": "SUCCESS",
        "destination_path": str(folder_dest),
        "original_path": str(inbox / "scan.pdf"),
    }
    jsonl_path.write_text(json.dumps(r) + "\n")

    assert undo_last_move(jsonl_path) is None
    assert folder_dest.is_dir()
    assert (folder_dest / "child.txt").exists()
    assert not (inbox / "_undone_scan.pdf").exists()


def test_undo_nonexistent_history_file(tmp_path: Path):
    missing_file = tmp_path / "does_not_exist.jsonl"
    assert undo_last_move(missing_file) is None


def test_undo_empty_history_file(tmp_path: Path):
    empty_file = tmp_path / "empty.jsonl"
    empty_file.touch()
    assert undo_last_move(empty_file) is None


def test_undo_no_reversible_records(tmp_path: Path):
    no_rev_file = tmp_path / "no_rev.jsonl"
    no_rev_file.write_text('{"status": "DUPLICATE"}\n{invalid json\n', encoding="utf-8")
    assert undo_last_move(no_rev_file) is None


def test_undo_destination_file_missing(tmp_path: Path):
    hist_file = tmp_path / "hist.jsonl"
    entry = {
        "status": "SUCCESS",
        "destination_path": str(tmp_path / "ghost.pdf"),
        "original_path": str(tmp_path / "orig.pdf"),
    }
    hist_file.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    assert undo_last_move(hist_file) is None


def test_undo_does_not_clobber_existing_file(tmp_path: Path):
    history_file = tmp_path / "history.jsonl"
    filed_pdf = tmp_path / "docs" / "260901_Bill.pdf"
    filed_pdf.parent.mkdir(parents=True)
    filed_pdf.write_bytes(b"OLD FILED BILL")
    drop_file = tmp_path / "inbox" / "_undone_scan.pdf"
    drop_file.parent.mkdir(parents=True)
    drop_file.write_bytes(b"NEW ARRIVING SCAN")
    record = {
        "status": "SUCCESS",
        "destination_path": str(filed_pdf),
        "original_path": str(tmp_path / "inbox" / "scan.pdf"),
        "new_filename": "260901_Bill.pdf",
    }
    history_file.write_text(json.dumps(record) + "\n")
    restored = undo_last_move(history_file)
    assert drop_file.read_bytes() == b"NEW ARRIVING SCAN"
    assert restored != drop_file
    assert restored.read_bytes() == b"OLD FILED BILL"


def test_undo_preserves_pdf_extension_for_converted_images(tmp_path: Path):
    history_file = tmp_path / "history.jsonl"
    dest_pdf = tmp_path / "docs" / "filed.pdf"
    dest_pdf.parent.mkdir(parents=True)
    dest_pdf.write_bytes(b"%PDF-1.4")
    orig_jpg = tmp_path / "inbox" / "scan.jpg"
    record = {
        "status": "SUCCESS",
        "destination_path": str(dest_pdf),
        "original_path": str(orig_jpg),
    }
    history_file.write_text(json.dumps(record) + "\n")
    restored = undo_last_move(history_file)
    assert restored.suffix == ".pdf"


def test_undo_multiple_moves(tmp_path: Path):
    hist = tmp_path / "history.jsonl"
    f1 = tmp_path / "d1.pdf"
    f1.touch()
    f2 = tmp_path / "d2.pdf"
    f2.touch()
    r1 = {
        "status": "SUCCESS",
        "destination_path": str(f1),
        "original_path": str(tmp_path / "o1.pdf"),
    }
    r2 = {
        "status": "SUCCESS",
        "destination_path": str(f2),
        "original_path": str(tmp_path / "o2.pdf"),
    }
    hist.write_text(f"{json.dumps(r1)}\n{json.dumps(r2)}\n")
    assert undo_last_move(hist) is not None
    assert undo_last_move(hist) is not None
    assert undo_last_move(hist) is None


def test_undo_log_write_os_error(tmp_path: Path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    docs = tmp_path / "docs"
    docs.mkdir()

    f = docs / "doc.pdf"
    f.touch()

    jsonl_path = tmp_path / "hist.jsonl"
    r = {
        "status": "SUCCESS",
        "destination_path": str(f),
        "original_path": str(inbox / "scan.pdf"),
    }
    jsonl_path.write_text(json.dumps(r) + "\n")

    orig_open = open

    def mock_open_append(file, mode="r", *args, **kwargs):
        if str(file) == str(jsonl_path) and "a" in mode:
            raise OSError("Read-only filesystem")
        return orig_open(file, mode, *args, **kwargs)

    with patch("builtins.open", side_effect=mock_open_append):
        # Even if appending to jsonl fails, undo restores the file
        restored = undo_last_move(jsonl_path)
        assert restored is not None


def test_undo_csv_write_os_error(tmp_path: Path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    docs = tmp_path / "docs"
    docs.mkdir()

    f = docs / "doc.pdf"
    f.touch()

    jsonl_path = tmp_path / "hist.jsonl"
    csv_path = tmp_path / "hist.csv"
    csv_path.touch()

    r = {
        "status": "SUCCESS",
        "destination_path": str(f),
        "original_path": str(inbox / "scan.pdf"),
    }
    jsonl_path.write_text(json.dumps(r) + "\n")

    orig_open = open

    def mock_open_csv_fail(file, mode="r", *args, **kwargs):
        if str(file) == str(csv_path) and "a" in mode:
            raise OSError("CSV locked")
        return orig_open(file, mode, *args, **kwargs)

    with patch("builtins.open", side_effect=mock_open_csv_fail):
        restored = undo_last_move(jsonl_path)
        assert restored is not None


def test_undo_read_os_error(tmp_path: Path):
    """An unreadable history must not look like one without a filing."""
    jsonl_path = tmp_path / "history.jsonl"
    jsonl_path.write_text('{"status": "SUCCESS"}\n', encoding="utf-8")

    with (
        patch(
            "scansort.pipeline.undo.iter_lines_reversed",
            side_effect=PermissionError("Disk unreadable"),
        ),
        pytest.raises(PermissionError, match="Disk unreadable"),
    ):
        undo_last_move(jsonl_path)


def test_run_undo_reports_an_unreadable_history(tmp_path: Path):
    (tmp_path / "history.jsonl").mkdir()
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    result = run_undo(cfg, app_dir=tmp_path)
    assert result.success is False
    assert result.no_action is False
    assert "Error reversing last move" in result.message


def test_undo_skips_non_dict_and_blank_lines(tmp_path: Path):
    jsonl_path = tmp_path / "history.jsonl"
    jsonl_path.write_text('\n\n12345\n   \n"just a string"\n', encoding="utf-8")
    assert undo_last_move(jsonl_path) is None


def test_run_undo_success(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    docs = tmp_path / "Documents"
    docs.mkdir()
    moved_file = docs / "260901_Bill.pdf"
    moved_file.write_bytes(b"content")

    app_dir = tmp_path / "app_dir"
    app_dir.mkdir()
    jsonl_path = app_dir / "history.jsonl"
    entry = _create_undo_entry(inbox / "scan001.pdf", moved_file)
    jsonl_path.write_text(f"{json.dumps(entry)}\n", encoding="utf-8")

    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    with (
        patch("scansort.pipeline.undo.get_default_app_dir", return_value=app_dir),
        patch("scansort.pipeline.undo.load_config", return_value=cfg),
    ):
        result = run_undo(cfg)
        assert result.success is True
        assert result.restored == inbox / "_undone_scan001.pdf"
        assert "Successfully reversed move" in result.message
        assert result.restored.exists()


def test_run_undo_no_action(tmp_path: Path):
    app_dir = tmp_path / "app_dir"
    app_dir.mkdir()
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Documents"
    )
    with patch("scansort.pipeline.undo.get_default_app_dir", return_value=app_dir):
        result = run_undo(cfg)
        assert result.success is False
        assert result.restored is None
        assert result.no_action is True
        assert "No reversible document filing action found" in result.message


def test_run_undo_os_error(tmp_path: Path):
    app_dir = tmp_path / "app_dir"
    app_dir.mkdir()
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Documents"
    )
    with (
        patch("scansort.pipeline.undo.get_default_app_dir", return_value=app_dir),
        patch(
            "scansort.pipeline.undo.undo_last_move", side_effect=OSError("Disk failed")
        ),
    ):
        result = run_undo(cfg)
        assert result.success is False
        assert result.restored is None
        assert result.no_action is False
        assert "Error reversing last move" in result.message


def test_run_undo_cfg_none_config_error():
    with patch(
        "scansort.pipeline.undo.load_config", side_effect=ValueError("corrupt config")
    ):
        result = run_undo(None)
        assert result.success is False
        assert "Configuration error: corrupt config" in result.message
        assert result.restored is None


def test_run_undo_takes_back_a_review_filing(tmp_path: Path):
    """The newest filing came from the review queue; the older one must stay."""
    docs = tmp_path / "Documents"
    older = docs / "Finances" / "240510_Bank_Statement.pdf"
    reviewed = docs / "Insurance" / "240510_Dentist_Invoice.pdf"
    review_folder = docs / "_Review_Needed"
    for path in (older, reviewed):
        path.parent.mkdir(parents=True)
        path.write_bytes(path.name.encode())
    review_folder.mkdir()

    records = [
        _create_undo_entry(tmp_path / "Inbox" / "scan001.pdf", older),
        {
            **_create_undo_entry(review_folder / reviewed.name, reviewed),
            "status": "REVIEWED",
            "destination_folder": "Insurance",
        },
    ]
    app_dir = tmp_path / "app_dir"
    app_dir.mkdir()
    (app_dir / "history.jsonl").write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=docs)

    result = run_undo(cfg, app_dir=app_dir)
    assert result.success is True
    assert result.restored == review_folder / "240510_Dentist_Invoice.pdf"
    assert result.restored.read_bytes() == reviewed.name.encode()
    assert not reviewed.exists()
    assert older.exists()
    assert "'240510_Dentist_Invoice.pdf' into 'Insurance'" in result.message

    result = run_undo(cfg, app_dir=app_dir)
    assert result.restored == tmp_path / "Inbox" / "_undone_scan001.pdf"
    assert "'240510_Bank_Statement.pdf'" in result.message


class _Filings:
    """A drop folder, a documents folder and the history of their filings."""

    def __init__(self, root: Path, *, dry_run: bool = False) -> None:
        self.app_dir = root / "app"
        self.inbox = root / "Inbox"
        self.docs = root / "Documents"
        for folder in (self.app_dir, self.inbox, self.docs / "Bills"):
            folder.mkdir(parents=True)
        self.history = self.app_dir / "history.jsonl"
        self.cfg = AppConfig(
            watch_folder=self.inbox, documents_root=self.docs, dry_run=dry_run
        )

    def add(self, name: str, *, original: Path | None = None, **fields) -> Path:
        """File a document that contains its own name and return its new path."""
        filed = self.docs / "Bills" / f"260901_{name}"
        content = name.encode()
        filed.write_bytes(content)
        self.log(
            **{
                "status": "SUCCESS",
                "sha256": hashlib.sha256(content).hexdigest(),
                "original_path": str(original or self.inbox / name),
                "destination_path": str(filed),
                **fields,
            }
        )
        return filed

    def log(self, **record) -> None:
        with open(self.history, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")

    def undo(self):
        return run_undo(self.cfg, app_dir=self.app_dir)

    def in_inbox(self) -> dict[str, bytes]:
        return {path.name: path.read_bytes() for path in self.inbox.iterdir()}


@pytest.mark.parametrize("status", ["DOCTOR_MERGED", "DUPLICATE", "FAILED"])
def test_undo_never_moves_another_document_that_took_the_recorded_path(
    tmp_path: Path, status: str
):
    filings = _Filings(tmp_path)
    older = filings.add("older.pdf")
    filed = filings.add("scan.pdf")
    filed.write_bytes(b"another document")
    filings.log(status=status, destination_path=str(filed), original_path="elsewhere")

    result = filings.undo()
    assert filed.read_bytes() == b"another document"
    assert result.restored == filings.inbox / "_undone_older.pdf"
    assert not older.exists()
    assert filings.undo().no_action is True


def test_undo_still_works_after_a_text_layer_was_added(tmp_path: Path):
    filings = _Filings(tmp_path)
    filed = filings.add("scan.pdf")
    filings.log(
        status="OCR_BACKFILLED", destination_path=str(filed), original_path=str(filed)
    )
    assert filings.undo().restored == filings.inbox / "_undone_scan.pdf"


@pytest.mark.parametrize("status", ["SUCCESS", "REVIEWED"])
def test_undo_uses_the_drop_folder_when_the_original_folder_is_gone(
    tmp_path: Path, status: str
):
    """The newest filing came from a USB stick that was unplugged since."""
    filings = _Filings(tmp_path)
    stick = tmp_path / "stick"
    stick.write_text("not a folder: it cannot be created")
    filings.add("older.pdf")
    filings.add("newest.pdf", original=stick / "newest.pdf", status=status)

    # The prefix keeps the watcher from filing the document again.
    first = filings.undo()
    assert first.restored == filings.inbox / "_undone_newest.pdf"
    assert str(first.restored) in first.message
    assert filings.undo().restored == filings.inbox / "_undone_older.pdf"
    assert filings.in_inbox() == {
        "_undone_newest.pdf": b"newest.pdf",
        "_undone_older.pdf": b"older.pdf",
    }


def test_undo_of_a_locked_document_is_still_reported(tmp_path: Path):
    filings = _Filings(tmp_path)
    stick = tmp_path / "stick"
    stick.mkdir()
    filed = filings.add("scan.pdf", original=stick / "scan.pdf")
    with patch(
        "scansort.pipeline.undo.move_into", side_effect=PermissionError("in use")
    ):
        result = filings.undo()
    assert result.success is False
    assert "in use" in result.message
    assert filed.exists()
    assert len(filings.history.read_text(encoding="utf-8").splitlines()) == 1


def test_undo_renames_an_original_that_was_left_in_the_drop_folder(tmp_path: Path):
    """The next start would file it again."""
    filings = _Filings(tmp_path)
    filings.add("scan.pdf")
    (filings.inbox / "scan.pdf").write_bytes(b"scan.pdf")

    result = filings.undo()
    assert result.success is True
    assert sorted(filings.in_inbox()) == ["_undone_scan.pdf", "_undone_scan_1.pdf"]
    assert not any(should_process_path(path) for path in filings.inbox.iterdir())
    assert "will be filed again" not in result.message


def test_undo_leaves_other_files_under_the_original_name_alone(tmp_path: Path):
    filings = _Filings(tmp_path)
    kept = tmp_path / "Downloads" / "copied.pdf"
    kept.parent.mkdir()
    kept.write_bytes(b"copied.pdf")  # scansort file --copy
    filings.add("copied.pdf", original=kept)
    filings.add("scan.pdf")
    newer = filings.inbox / "scan.pdf"
    newer.write_bytes(b"the next scan with the same name")

    assert filings.undo().success is True
    assert newer.read_bytes() == b"the next scan with the same name"
    assert filings.undo().success is True
    assert kept.exists()


def test_undo_tells_when_the_original_scan_stays_in_the_drop_folder(tmp_path: Path):
    filings = _Filings(tmp_path)
    filings.add("scan.pdf")
    original = filings.inbox / "scan.pdf"
    original.write_bytes(b"scan.pdf")
    with patch(
        "scansort.pipeline.undo.compute_file_sha256",
        side_effect=PermissionError("in use"),
    ):
        result = filings.undo()
    assert result.success is True
    assert original.exists()
    assert result.message.endswith(
        "The original scan scan.pdf is still in the drop folder and will be filed "
        "again."
    )


def test_undo_of_a_write_protected_document_leaves_one_copy(tmp_path: Path):
    """Documents lie on another drive, and Windows refuses to delete them."""
    filings = _Filings(tmp_path)
    filed = filings.add("scan.pdf")
    filed.chmod(stat.S_IREAD)
    real_replace, real_unlink = os.replace, Path.unlink

    def replace(src, dst):
        if Path(src).parent != Path(dst).parent:
            raise OSError(errno.EXDEV, "different drive")
        real_replace(src, dst)

    def unlink(self, missing_ok=False):
        if self.exists() and not self.stat().st_mode & stat.S_IWRITE:
            raise PermissionError(errno.EACCES, "Access is denied", str(self))
        real_unlink(self, missing_ok=missing_ok)

    with (
        patch("scansort.core.fs.os.replace", replace),
        patch.object(Path, "unlink", unlink),
    ):
        result = filings.undo()
    assert result.success is True
    assert not filed.exists()
    assert filings.in_inbox() == {"_undone_scan.pdf": b"scan.pdf"}


def test_undo_names_the_document_that_cannot_be_moved(tmp_path: Path):
    """Not the copy, which cannot be deleted again for the same reason."""
    filings = _Filings(tmp_path)
    filed = filings.add("scan.pdf")
    real_replace = os.replace

    def on_one_drive(source, target):
        if Path(source).parent != Path(target).parent:
            raise OSError(errno.EXDEV, "other drive")
        real_replace(source, target)

    def refuse(path, missing_ok=False):
        raise PermissionError(errno.EACCES, "Access is denied", str(path))

    with (
        patch("scansort.core.fs.os.replace", on_one_drive),
        patch.object(Path, "unlink", refuse),
    ):
        result = filings.undo()
    assert result.success is False
    assert repr(str(filed)) in result.message  # as OSError prints it
    assert filed.exists()


def test_run_undo_changes_nothing_in_dry_run_mode(tmp_path: Path):
    filings = _Filings(tmp_path, dry_run=True)
    filed = filings.add("scan.pdf")
    before = filings.history.read_bytes()
    result = filings.undo()
    assert result.success is False
    assert result.no_action is True
    assert str(filed) in result.message
    assert "No files were changed" in result.message
    assert filed.exists()
    assert filings.in_inbox() == {}
    assert filings.history.read_bytes() == before


def test_preview_names_the_paths_that_undo_then_uses(tmp_path: Path):
    filings = _Filings(tmp_path)
    filed = filings.add("scan.pdf")
    (filings.inbox / "_undone_scan.pdf").write_bytes(b"from an earlier undo")
    planned = preview_undo(filings.history)
    assert planned == (filed, filings.inbox / "_undone_scan_1.pdf")
    assert filings.undo().restored == planned[1]
    assert preview_undo(filings.history) is None


def test_undo_takes_back_two_reviewed_scans_that_had_the_same_review_name(
    tmp_path: Path,
):
    filings = _Filings(tmp_path)
    older = filings.add("older.pdf")
    waiting = filings.docs / "_Review_Needed" / "260901_Scan.pdf"
    waiting.parent.mkdir()
    for name in ("first.pdf", "second.pdf"):
        filings.log(
            status="SUCCESS",
            sha256=hashlib.sha256(name.encode()).hexdigest(),
            original_path=str(filings.inbox / name),
            destination_path=str(waiting),
        )
        filings.add(name, original=waiting, status="REVIEWED")

    assert [filings.undo().restored for _ in range(4)] == [
        waiting,
        filings.inbox / "_undone_second.pdf",
        waiting,
        filings.inbox / "_undone_first.pdf",
    ]
    assert filings.in_inbox() == {
        "_undone_first.pdf": b"first.pdf",
        "_undone_second.pdf": b"second.pdf",
    }
    assert older.exists()


@pytest.mark.parametrize("second_status", ["SUCCESS", "FAILED"])
def test_undo_skips_a_dismissed_scan_that_had_the_same_review_name(
    tmp_path: Path, second_status: str
):
    filings = _Filings(tmp_path)
    waiting = filings.docs / "_Review_Needed" / "260901_Scan.pdf"
    waiting.parent.mkdir()
    for name, status in (("first.pdf", "SUCCESS"), ("second.pdf", second_status)):
        filings.log(
            status=status,
            original_path=str(filings.inbox / name),
            destination_path=str(waiting),
        )
        if name == "first.pdf":
            filings.add(name, original=waiting, status="REVIEWED")
    filings.log(status="DISMISSED", original_path=str(waiting), destination_path="")

    assert filings.undo().restored == waiting
    assert filings.undo().restored == filings.inbox / "_undone_first.pdf"


def test_undo_gives_no_false_notice_while_the_drop_folder_is_unreachable(
    tmp_path: Path,
):
    filings = _Filings(tmp_path)
    kept = tmp_path / "Downloads" / "copied.pdf"
    kept.parent.mkdir()
    kept.write_bytes(b"copied.pdf")  # scansort file --copy
    filings.add("copied.pdf", original=kept)
    real_resolve = Path.resolve

    def resolve(self, strict=False):
        if self == filings.inbox:
            raise OSError(1231, "The network location cannot be reached")
        return real_resolve(self, strict)

    with patch.object(Path, "resolve", resolve):
        result = filings.undo()
    assert result.success is True
    assert kept.exists()
    assert "still in the drop folder" not in result.message


def test_preview_mentions_the_drop_folder_when_the_original_folder_is_gone(
    tmp_path: Path,
):
    filings = _Filings(tmp_path, dry_run=True)
    stick = tmp_path / "stick"
    filings.add("scan.pdf", original=stick / "scan.pdf")
    hint = "or to the drop folder if that folder cannot be reached"

    assert f"{stick / '_undone_scan.pdf'}, {hint}." in filings.undo().message
    stick.mkdir()
    assert hint not in filings.undo().message


@pytest.mark.parametrize("second_status", ["SUCCESS", "FAILED"])
def test_undo_skips_a_reviewed_scan_that_is_gone_and_had_the_same_review_name(
    tmp_path: Path, second_status: str
):
    filings = _Filings(tmp_path)
    older = filings.add("older.pdf")
    waiting = filings.docs / "_Review_Needed" / "260901_Scan.pdf"
    waiting.parent.mkdir()
    for name, status in (("first.pdf", "SUCCESS"), ("second.pdf", second_status)):
        filings.log(
            status=status,
            sha256=hashlib.sha256(name.encode()).hexdigest(),
            original_path=str(filings.inbox / name),
            destination_path=str(waiting),
        )
        filed = filings.add(name, original=waiting, status="REVIEWED")
    filed.unlink()

    assert filings.undo().restored == waiting
    assert filings.undo().restored == filings.inbox / "_undone_first.pdf"
    undone = json.loads(filings.history.read_text().splitlines()[-1])
    assert undone["sha256"] == hashlib.sha256(b"first.pdf").hexdigest()
    assert older.exists()
