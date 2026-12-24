"""Unit tests for scansort.core.fs module."""

import errno
import os
import stat
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scansort.core.fs import (
    atomic_write,
    folder_key,
    interprocess_file_lock,
    is_review_folder,
    move_into,
    normalize_relative_folder,
    relative_folder_is_safe,
    remove_file,
    resolve_collision,
)


def test_atomic_write_text_creates_file(tmp_path):
    target = tmp_path / "nested" / "out.json"
    atomic_write(target, '{"a": 1}')
    assert target.read_text(encoding="utf-8") == '{"a": 1}'


def test_atomic_write_bytes_creates_file(tmp_path):
    target = tmp_path / "data.bin"
    atomic_write(target, b"\x00\x01\xff")
    assert target.read_bytes() == b"\x00\x01\xff"


def test_atomic_write_overwrites_existing_file(tmp_path):
    target = tmp_path / "file.txt"
    target.write_text("old", encoding="utf-8")
    atomic_write(target, "new")
    assert target.read_text(encoding="utf-8") == "new"


def test_atomic_write_cleans_up_temp_file_on_replace_error(tmp_path):
    target = tmp_path / "file.txt"
    with (
        patch.object(type(target), "replace", side_effect=OSError("Read-only fs")),
        pytest.raises(OSError),
    ):
        atomic_write(target, "data")
    assert not target.exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_atomic_write_error_propagates_and_no_temp_leak(tmp_path):
    target = tmp_path / "file.txt"
    with (
        patch("tempfile.NamedTemporaryFile", side_effect=OSError("Disk full")),
        pytest.raises(OSError),
    ):
        atomic_write(target, "data")
    assert list(tmp_path.glob("*.tmp")) == []


def test_relative_folder_is_safe_accepts_plain_paths():
    assert relative_folder_is_safe("Finances")
    assert relative_folder_is_safe("Finances/Banking/ANZ")
    assert relative_folder_is_safe("Finances\\Banking")
    assert relative_folder_is_safe(".")


def test_relative_folder_is_safe_rejects_absolutes_and_traversal():
    assert not relative_folder_is_safe("/absolute/path")
    assert not relative_folder_is_safe("\\absolute\\path")
    assert not relative_folder_is_safe("C:/Drive")
    assert not relative_folder_is_safe("C:\\Drive")
    assert not relative_folder_is_safe("../Escaped")
    assert not relative_folder_is_safe("Finances/../../Escaped")
    assert not relative_folder_is_safe("")
    assert not relative_folder_is_safe("   ")


def test_relative_folder_is_safe_rejects_nul_bytes():
    """NUL passes mkdir validation as 'embedded null character' — reject at the gate."""
    assert not relative_folder_is_safe("a\x00b")
    assert not relative_folder_is_safe("Finances/\x00Escaped")


def test_normalize_relative_folder():
    assert normalize_relative_folder("Finances/Banking") == "Finances/Banking"
    assert normalize_relative_folder("Finances\\Banking\\ANZ") == "Finances/Banking/ANZ"
    assert normalize_relative_folder("/Finances/Banking/") == "Finances/Banking"
    assert normalize_relative_folder("\\Finances\\Banking\\") == "Finances/Banking"
    assert normalize_relative_folder("  Finances /  Taxes  ") == "Finances/Taxes"
    assert normalize_relative_folder(".") == ""
    assert normalize_relative_folder("") == ""
    assert normalize_relative_folder("   ") == ""


def test_atomic_write_callable_and_fsync(tmp_path):
    target = tmp_path / "streamed.txt"

    def write_stream(f):
        f.write(b"streamed content")

    atomic_write(target, write_stream)
    assert target.read_text(encoding="utf-8") == "streamed content"


def test_resolve_collision(tmp_path):
    # Initial file does not exist
    path1 = resolve_collision(tmp_path, "doc.pdf")
    assert path1 == tmp_path / "doc.pdf"

    # Create it
    path1.write_bytes(b"1")
    path2 = resolve_collision(tmp_path, "doc.pdf")
    assert path2 == tmp_path / "doc_1.pdf"

    # Create collision 1
    path2.write_bytes(b"2")
    path3 = resolve_collision(tmp_path, "doc.pdf")
    assert path3 == tmp_path / "doc_2.pdf"


def test_interprocess_file_lock_serializes_concurrent_movers(tmp_path):
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    lock_path = tmp_path / "operations.lock"
    errors: list[BaseException] = []

    def mover(tag: bytes) -> None:
        try:
            src = tmp_path / f"src_{tag.decode()}"
            src.write_bytes(tag * 10)
            with interprocess_file_lock(lock_path):
                chosen = resolve_collision(dest_dir, "260901_Doc.pdf")
                import shutil

                shutil.move(str(src), str(chosen))
        except OSError as exc:  # pragma: no cover - failure reporting only
            errors.append(exc)

    threads = [threading.Thread(target=mover, args=(t,)) for t in (b"A", b"B")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    filed = sorted(p.name for p in dest_dir.iterdir())
    assert filed == ["260901_Doc.pdf", "260901_Doc_1.pdf"]
    assert (dest_dir / "260901_Doc.pdf").read_bytes() != (
        dest_dir / "260901_Doc_1.pdf"
    ).read_bytes()


def test_interprocess_file_lock_windows_branch(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    mock_msvcrt = MagicMock()
    mock_msvcrt.LK_LOCK = 1
    mock_msvcrt.LK_UNLCK = 2
    with (
        patch.dict("sys.modules", {"msvcrt": mock_msvcrt}),
        interprocess_file_lock(tmp_path / "operations.lock"),
    ):
        pass
    assert mock_msvcrt.locking.call_count == 2
    assert mock_msvcrt.locking.call_args_list[0][0][1] == mock_msvcrt.LK_LOCK
    assert mock_msvcrt.locking.call_args_list[1][0][1] == mock_msvcrt.LK_UNLCK


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl is POSIX-only")
def test_interprocess_file_lock_posix_branch(tmp_path):
    import fcntl

    lock_path = tmp_path / "operations.lock"
    with interprocess_file_lock(lock_path):
        assert lock_path.exists()
        # Verify mutual exclusion: another open file descriptor fails non-blocking exclusive lock
        with open(lock_path, "a+b") as second_fd, pytest.raises(OSError):
            fcntl.flock(second_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    # Lock must be released: a second acquisition succeeds immediately.
    with interprocess_file_lock(lock_path):
        pass


def test_open_in_file_manager_nonexistent(tmp_path: Path):
    from scansort.core.fs import open_in_file_manager

    missing = tmp_path / "does_not_exist"
    assert open_in_file_manager(missing) is False


def test_open_in_file_manager_windows(tmp_path: Path, monkeypatch):
    from scansort.core.fs import open_in_file_manager

    monkeypatch.setattr("sys.platform", "win32")
    folder = tmp_path / "Folder"
    folder.mkdir()

    mock_startfile = MagicMock()
    monkeypatch.setattr("os.startfile", mock_startfile, raising=False)

    assert open_in_file_manager(folder) is True
    mock_startfile.assert_called_once_with(str(folder))


def test_open_in_file_manager_linux(tmp_path: Path, monkeypatch):
    from scansort.core.fs import open_in_file_manager

    monkeypatch.setattr("sys.platform", "linux")
    folder = tmp_path / "Folder"
    folder.mkdir()

    with patch("subprocess.Popen") as mock_popen:
        assert open_in_file_manager(folder) is True
        mock_popen.assert_called_once_with(["xdg-open", str(folder)])


def test_open_in_file_manager_os_error(tmp_path: Path, monkeypatch):
    from scansort.core.fs import open_in_file_manager

    monkeypatch.setattr("sys.platform", "linux")
    folder = tmp_path / "Folder"
    folder.mkdir()

    with patch("subprocess.Popen", side_effect=OSError("spawn failed")):
        assert open_in_file_manager(folder) is False


def test_interprocess_file_lock_does_not_unlock_when_acquire_fails(
    tmp_path, monkeypatch
):
    """F67: a failed acquire must not attempt to unlock an unheld region."""
    monkeypatch.setattr("sys.platform", "win32")
    mock_msvcrt = MagicMock()
    mock_msvcrt.LK_LOCK = 1
    mock_msvcrt.LK_UNLCK = 2
    calls: list[int] = []

    def fake_locking(_fd, mode, _n):
        calls.append(mode)
        if mode == mock_msvcrt.LK_LOCK:
            raise OSError("lock busy")

    mock_msvcrt.locking = fake_locking

    with (
        patch.dict("sys.modules", {"msvcrt": mock_msvcrt}),
        pytest.raises(OSError, match="lock busy"),
        interprocess_file_lock(tmp_path / "operations.lock"),
    ):
        pass

    assert mock_msvcrt.LK_UNLCK not in calls


def test_iter_lines_reversed_handles_multibyte_utf8_across_chunks(tmp_path: Path):
    """iter_lines_reversed yields lines newest-first even when UTF-8 spans chunks."""
    from scansort.core.fs import iter_lines_reversed

    p = tmp_path / "log.jsonl"
    lines = [f'{{"idx": {i}, "label": "café_日本語_{i}"}}' for i in range(10)]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    got = list(iter_lines_reversed(p, chunk_size=17))
    assert got == list(reversed(lines))

    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    assert list(iter_lines_reversed(empty, chunk_size=16)) == []
    assert list(iter_lines_reversed(tmp_path / "missing.jsonl")) == []


@pytest.mark.parametrize(
    "spelling",
    ["Finances/Bills", "finances\\bills/", " Finances / Bills ", "FINANCES/BILLS"],
)
def test_folder_key_is_equal_for_every_spelling_of_one_folder(spelling: str):
    assert folder_key(spelling) == folder_key("Finances/Bills")


def test_folder_key_ignores_how_accents_are_composed():
    assert folder_key("Cafe\u0301") == folder_key("Caf\u00e9")
    assert folder_key("Cafe") != folder_key("Caf\u00e9")


@pytest.mark.parametrize(
    ("folder", "expected"),
    [
        ("_Review_Needed", True),
        ("_Review_Needed/Blank_Scans", True),
        ("_review_needed\\Blank_Scans", True),
        ("to review", True),
        ("To Review/Duplicates", True),
        ("To Reviewers", False),
        ("Finances/_Review_Needed", False),
    ],
)
def test_is_review_folder_knows_both_names(folder: str, expected: bool):
    assert is_review_folder(folder, "To Review") is expected


@pytest.mark.parametrize("fallback", ["", "."])
def test_is_review_folder_with_an_empty_fallback_name(fallback: str):
    assert is_review_folder("Finances", fallback) is False
    assert is_review_folder("_Review_Needed/Blank_Scans", fallback) is True


posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="file modes and folder handles are POSIX-only"
)


@posix_only
def test_atomic_write_gives_files_the_usual_mode(tmp_path: Path):
    """Other accounts could not open a filed PDF with the mode of a temporary file."""
    plain = tmp_path / "plain.pdf"
    plain.write_bytes(b"created by hand")
    new = tmp_path / "new.pdf"
    atomic_write(new, b"filed")
    assert stat.S_IMODE(new.stat().st_mode) == stat.S_IMODE(plain.stat().st_mode)

    for mode in (0o640, 0o600):
        new.chmod(mode)
        atomic_write(new, b"replaced")
        assert stat.S_IMODE(new.stat().st_mode) == mode


@posix_only
def test_atomic_write_ignores_a_mount_that_refuses_chmod(tmp_path: Path):
    target = tmp_path / "filed.pdf"
    with patch.object(Path, "chmod", side_effect=PermissionError("refused")):
        atomic_write(target, b"filed")
    assert target.read_bytes() == b"filed"


@posix_only
def test_atomic_write_syncs_the_folder_after_the_rename(tmp_path: Path, monkeypatch):
    """Without it a power cut can leave the data under the temporary name."""
    target = tmp_path / "filed.pdf"
    synced: list[tuple[bool, bool]] = []
    real_fsync = os.fsync

    def recording_fsync(fd: int) -> None:
        is_folder = stat.S_ISDIR(os.fstat(fd).st_mode)
        synced.append((is_folder, target.exists()))
        real_fsync(fd)

    monkeypatch.setattr("scansort.core.fs.os.fsync", recording_fsync)
    atomic_write(target, b"filed")
    assert synced == [(False, False), (True, True)]


def test_atomic_write_repeats_a_refused_rename(tmp_path: Path, monkeypatch):
    """A virus scanner or a sync program can hold a file for a moment."""
    target = tmp_path / "settings.json"
    target.write_bytes(b"old")
    attempts = 0
    real_replace = Path.replace

    def refused_twice(self, destination):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise PermissionError("in use")
        return real_replace(self, destination)

    monkeypatch.setattr("scansort.core.fs.time.sleep", lambda _seconds: None)
    with patch.object(Path, "replace", refused_twice):
        atomic_write(target, b"new")
    assert target.read_bytes() == b"new"
    assert attempts == 3
    assert list(tmp_path.glob("*.tmp")) == []


def _fake_msvcrt(*lock_results: OSError | None) -> MagicMock:
    """Return a stand-in whose LK_LOCK calls give *lock_results* one by one."""
    results = iter(lock_results)
    module = MagicMock(LK_LOCK=1, LK_UNLCK=2)

    def locking(_fileno, mode, _nbytes):
        error = next(results) if mode == module.LK_LOCK else None
        if error is not None:
            raise error

    module.locking.side_effect = locking
    return module


def test_windows_lock_waits_longer_than_ten_seconds(tmp_path: Path, monkeypatch):
    """LK_LOCK gives up after ten attempts of one second each."""
    monkeypatch.setattr("sys.platform", "win32")
    gave_up = OSError(errno.EDEADLK, "gave up")
    msvcrt = _fake_msvcrt(gave_up, gave_up, None)
    entered = False
    with (
        patch.dict("sys.modules", {"msvcrt": msvcrt}),
        interprocess_file_lock(tmp_path / "operations.lock"),
    ):
        entered = True
    assert entered
    modes = [call.args[1] for call in msvcrt.locking.call_args_list]
    assert modes == [msvcrt.LK_LOCK] * 3 + [msvcrt.LK_UNLCK]


@pytest.mark.parametrize(
    ("code", "limit"), [(errno.EACCES, 300.0), (errno.EDEADLK, 0.0)]
)
def test_windows_lock_reports_other_errors_and_a_lock_that_stays_busy(
    tmp_path: Path, monkeypatch, code: int, limit: float
):
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr("scansort.core.fs.LOCK_WAIT_S", limit)
    msvcrt = _fake_msvcrt(OSError(code, "refused"), AssertionError("asked again"))
    with (
        patch.dict("sys.modules", {"msvcrt": msvcrt}),
        pytest.raises(OSError, match="refused"),
        interprocess_file_lock(tmp_path / "operations.lock"),
    ):
        pass
    assert msvcrt.locking.call_count == 1


def test_folder_names_lose_their_trailing_periods_only_on_windows(monkeypatch):
    """Windows creates 'Acme Inc.' as 'Acme Inc', and hints are kept by that name."""
    monkeypatch.setattr("sys.platform", "win32")
    assert normalize_relative_folder("Vendors/Acme Inc.") == "Vendors/Acme Inc"
    assert normalize_relative_folder("Misc. ./2024") == "Misc/2024"
    assert normalize_relative_folder("Vendors/../..") == "Vendors/../.."
    assert folder_key("vendors/acme inc") == folder_key("Vendors/Acme Inc.")
    monkeypatch.setattr("sys.platform", "linux")
    assert normalize_relative_folder("Vendors/Acme Inc.") == "Vendors/Acme Inc."


_real_replace = os.replace


def _replace_on_one_drive(src, dst) -> None:
    """Rename like a system on which every folder is another drive."""
    if Path(src).parent != Path(dst).parent:
        raise OSError(errno.EXDEV, "different drive")
    _real_replace(src, dst)


def test_move_into_never_shares_a_name_with_another_computer(tmp_path: Path):
    """Two computers that file into one shared folder have no common lock."""
    ours, theirs = tmp_path / "ours.pdf", tmp_path / "theirs.pdf"
    ours.write_bytes(b"ours")
    theirs.write_bytes(b"theirs")
    target = tmp_path / "Bills"
    filed: list[Path] = []

    def replace(src, dst):
        # The other computer files after our name was chosen and before we move.
        if src == ours:
            filed.append(move_into(theirs, target, "bill.pdf"))
        _real_replace(src, dst)

    with patch("scansort.core.fs.os.replace", replace):
        filed.append(move_into(ours, target, "bill.pdf"))

    assert [path.read_bytes() for path in filed] == [b"theirs", b"ours"]
    assert sorted(path.name for path in target.iterdir()) == ["bill.pdf", "bill_1.pdf"]


@pytest.mark.parametrize("name", ["bill.pdf", "bill_1.pdf", "v1.2 bill"])
def test_move_into_uses_the_name_that_a_preview_shows(tmp_path: Path, name: str):
    folder = tmp_path / "Bills"
    for _ in range(3):
        source = tmp_path / "scan.pdf"
        source.write_bytes(b"scan")
        planned = resolve_collision(folder, name)
        assert move_into(source, folder, name) == planned


def test_move_into_keeps_a_document_whose_move_only_looked_failed(tmp_path: Path):
    """A network drive can carry out a rename and still report an error."""
    source = tmp_path / "scan.pdf"
    source.write_bytes(b"the only copy")

    def replace_and_fail(src, dst):
        _real_replace(src, dst)
        raise FileNotFoundError("the server did not answer in time")

    with patch("scansort.core.fs.os.replace", replace_and_fail):
        dest = move_into(source, tmp_path / "Bills", "bill.pdf")
    assert dest.read_bytes() == b"the only copy"


def test_ctrl_c_after_the_rename_does_not_delete_the_only_copy(tmp_path: Path):
    source = tmp_path / "scan.pdf"
    source.write_bytes(b"the only copy")

    def replace_and_stop(src, dst):
        _real_replace(src, dst)
        raise KeyboardInterrupt

    with (
        patch("scansort.core.fs.os.replace", replace_and_stop),
        pytest.raises(KeyboardInterrupt),
    ):
        move_into(source, tmp_path / "Bills", "bill.pdf")
    assert (tmp_path / "Bills" / "bill.pdf").read_bytes() == b"the only copy"


@pytest.mark.parametrize("error", [OSError("disk full"), KeyboardInterrupt()])
def test_move_into_leaves_nothing_behind_when_a_copy_is_interrupted(
    tmp_path: Path, error: BaseException
):
    source = tmp_path / "scan.pdf"
    source.write_bytes(b"a complete document")
    target = tmp_path / "Bills"

    def copy_half(src, out):
        out.write(src.read(5))
        raise error

    with (
        patch("scansort.core.fs.os.replace", _replace_on_one_drive),
        patch("scansort.core.fs.shutil.copyfileobj", copy_half),
        pytest.raises(type(error)),
    ):
        move_into(source, target, "bill.pdf")
    assert list(target.iterdir()) == []
    assert source.read_bytes() == b"a complete document"


@pytest.mark.parametrize("keep_source", [False, True])
def test_move_into_leaves_nothing_behind_when_the_source_folder_disappears(
    tmp_path: Path, keep_source: bool
):
    """The empty file would wait in the review folder as a document."""
    share = tmp_path / "share"
    share.mkdir()
    source = share / "scan.pdf"
    source.write_bytes(b"a complete document")
    target = tmp_path / "Bills"

    def connection_drops(src, out):
        out.write(src.read(5))
        src.close()
        share.rename(tmp_path / "offline")
        raise OSError(errno.EIO, "the share is gone")

    with (
        patch("scansort.core.fs.os.replace", _replace_on_one_drive),
        patch("scansort.core.fs.shutil.copyfileobj", connection_drops),
        pytest.raises(OSError, match="the share is gone"),
    ):
        move_into(source, target, "bill.pdf", keep_source=keep_source)
    assert list(target.iterdir()) == []


@pytest.mark.parametrize("mode", [0o644, 0o444])
def test_remove_file_keeps_the_mode_of_a_file_it_cannot_delete(
    tmp_path: Path, mode: int
):
    """The folder can refuse it, or on Windows a program that has the file open."""
    document = tmp_path / "document.pdf"
    document.write_bytes(b"document")
    document.chmod(mode)
    before = document.stat().st_mode
    try:
        with (
            patch.object(Path, "unlink", side_effect=PermissionError("refused")),
            pytest.raises(PermissionError, match="refused"),
        ):
            remove_file(document)
        assert document.stat().st_mode == before
    finally:
        document.chmod(0o644)  # Windows could not clean up tmp_path otherwise


def test_move_into_moves_a_write_protected_document(tmp_path: Path):
    """Windows refuses to delete a write-protected file."""
    source = tmp_path / "scan.pdf"
    source.write_bytes(b"document")
    source.chmod(stat.S_IREAD)
    real_unlink = Path.unlink

    def windows_unlink(self, missing_ok=False):
        if self.exists() and not self.stat().st_mode & stat.S_IWRITE:
            raise PermissionError(errno.EACCES, "Access is denied", str(self))
        real_unlink(self, missing_ok=missing_ok)

    with (
        patch("scansort.core.fs.os.replace", _replace_on_one_drive),
        patch.object(Path, "unlink", windows_unlink),
    ):
        dest = move_into(source, tmp_path / "Bills", "bill.pdf")
    assert dest.read_bytes() == b"document"
    assert not source.exists()


@posix_only
def test_move_to_another_drive_flushes_the_copy_before_the_source_goes(tmp_path: Path):
    source = tmp_path / "scan.pdf"
    source.write_bytes(b"the only copy")
    events: list[str] = []
    real_fsync, real_unlink = os.fsync, Path.unlink

    def recording_fsync(fd: int) -> None:
        events.append("folder" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
        real_fsync(fd)

    def recording_unlink(self, missing_ok=False):
        events.append(f"delete {self.name}")
        real_unlink(self, missing_ok=missing_ok)

    with (
        patch("scansort.core.fs.os.replace", _replace_on_one_drive),
        patch("scansort.core.fs.os.fsync", recording_fsync),
        patch.object(Path, "unlink", recording_unlink),
    ):
        move_into(source, tmp_path / "Bills", "bill.pdf")
    assert events == ["file", "folder", "delete scan.pdf"]


@pytest.mark.parametrize("failing", ["os.utime", "remove_file"])
def test_staged_move_succeeds_when_only_the_clean_up_fails(
    tmp_path: Path, failing: str
):
    source = tmp_path / "staged.pdf"
    source.write_bytes(b"document")
    with (
        patch("scansort.core.fs.os.replace", _replace_on_one_drive),
        patch(f"scansort.core.fs.{failing}", side_effect=PermissionError("refused")),
    ):
        dest = move_into(source, tmp_path / "Bills", "bill.pdf", staged=True)
    assert dest.read_bytes() == b"document"
