"""Unit tests for scansort.file_stabilizer module."""

import errno
import os
import signal
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scansort.pipeline.stabilizer import (
    is_file_locked,
    lacks_read_permission,
    wait_for_file_stability,
)


def test_wait_for_file_stability_immediate_for_static_file(tmp_path: Path):
    test_file = tmp_path / "sample.pdf"
    test_file.write_text("fixed content", encoding="utf-8")

    assert (
        wait_for_file_stability(
            test_file, timeout=1.0, poll_interval=0.01, stable_count=2
        )
        is True
    )


def test_wait_for_file_stability_nonexistent_file(tmp_path: Path):
    missing_file = tmp_path / "ghost.pdf"
    assert (
        wait_for_file_stability(missing_file, timeout=0.1, poll_interval=0.01) is False
    )


def test_wait_for_file_stability_vanished_file_fails_fast(tmp_path: Path):
    """A file that vanishes mid-wait (ghost queue item) must not spin the timeout."""
    ghost = tmp_path / "vanished.pdf"
    ghost.write_text("content", encoding="utf-8")

    def vanish_then_stat(*args, **kwargs):
        if ghost.exists():
            ghost.unlink()
        raise FileNotFoundError("No such file")

    t0 = time.monotonic()
    with patch.object(Path, "stat", side_effect=vanish_then_stat):
        result = wait_for_file_stability(
            ghost, timeout=5.0, poll_interval=0.1, stable_count=2
        )
    duration = time.monotonic() - t0

    assert result is False
    assert duration < 1.0


def test_wait_for_file_stability_zero_byte_file_waits_for_data(tmp_path: Path):
    zero_file = tmp_path / "empty.pdf"
    zero_file.touch()

    assert wait_for_file_stability(zero_file, timeout=0.1, poll_interval=0.02) is False


def test_wait_for_file_stability_waits_while_growing(tmp_path: Path):
    growing_file = tmp_path / "scan_in_progress.pdf"
    growing_file.write_bytes(b"initial")

    def simulate_scanner_appends():
        time.sleep(0.05)
        with open(growing_file, "ab") as f:
            f.write(b" more data")

    writer = threading.Thread(target=simulate_scanner_appends)
    writer.start()

    assert (
        wait_for_file_stability(
            growing_file,
            timeout=2.0,
            poll_interval=0.05,
            stable_count=2,
        )
        is True
    )
    writer.join()


def test_is_file_locked(tmp_path: Path):
    test_file = tmp_path / "ready.pdf"
    test_file.write_text("content", encoding="utf-8")
    assert is_file_locked(test_file) is False


def test_is_file_locked_nonexistent(tmp_path: Path):
    missing_file = tmp_path / "nonexistent.pdf"
    assert is_file_locked(missing_file) is True


def test_wait_for_file_stability_fails_fast_only_when_gone(tmp_path: Path):
    test_file = tmp_path / "gone.pdf"
    test_file.write_text("data", encoding="utf-8")

    with patch.object(Path, "stat", side_effect=FileNotFoundError("gone")):
        assert (
            wait_for_file_stability(test_file, timeout=0.5, poll_interval=0.01) is False
        )


def test_wait_for_file_stability_retries_transient_stat_errors(tmp_path: Path):
    """A transient PermissionError (AV/SMB) must not be treated as a vanished file."""
    test_file = tmp_path / "locked.pdf"
    test_file.write_text("data", encoding="utf-8")

    import os

    calls = 0
    real_stat = os.stat

    def flaky_stat(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise PermissionError("AV lock")
        return real_stat(self)

    with (
        patch.object(Path, "stat", flaky_stat),
        patch("scansort.pipeline.stabilizer.is_file_locked", return_value=False),
    ):
        assert (
            wait_for_file_stability(
                test_file, timeout=1.0, poll_interval=0.01, stable_count=2
            )
            is True
        )
    assert calls >= 2


def test_is_file_locked_readonly_file(tmp_path: Path):
    ro_file = tmp_path / "readonly.pdf"
    ro_file.write_bytes(b"some scan data")
    ro_file.chmod(0o444)
    try:
        assert is_file_locked(ro_file) is False
    finally:
        ro_file.chmod(0o666)


def test_is_file_locked_windows_mock(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(
        "scansort.pipeline.stabilizer._has_writer_windows", lambda _path: False
    )
    test_file = tmp_path / "win_locked.pdf"
    test_file.write_bytes(b"content")

    mock_msvcrt = MagicMock()
    mock_msvcrt.locking.side_effect = OSError("Lock violation")
    with patch.dict("sys.modules", {"msvcrt": mock_msvcrt}):
        assert is_file_locked(test_file) is True

    # Windows unlocked branch
    mock_msvcrt_unlocked = MagicMock()
    with patch.dict("sys.modules", {"msvcrt": mock_msvcrt_unlocked}):
        assert is_file_locked(test_file) is False
        assert mock_msvcrt_unlocked.locking.call_count == 2


def test_is_file_locked_posix_flock_error(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(signal, "SIGURG", 23, raising=False)  # missing on Windows
    test_file = tmp_path / "posix_locked.pdf"
    test_file.write_bytes(b"content")

    # fcntl does not exist on Windows runners; inject a mock via sys.modules
    # so the POSIX branch can be exercised identically on every platform.
    mock_fcntl = MagicMock()
    mock_fcntl.flock.side_effect = OSError("Resource temporarily unavailable")
    with patch.dict("sys.modules", {"fcntl": mock_fcntl}):
        assert is_file_locked(test_file) is True

    # POSIX unlocked branch
    mock_fcntl_unlocked = MagicMock()
    with patch.dict("sys.modules", {"fcntl": mock_fcntl_unlocked}):
        assert is_file_locked(test_file) is False
        assert mock_fcntl_unlocked.flock.call_count == 2


def test_is_file_locked_permission_denied(tmp_path: Path):
    test_file = tmp_path / "perm_denied.pdf"
    test_file.write_bytes(b"content")

    orig_open = open

    def guarded_open(file, *args, **kwargs):
        if str(file) == str(test_file):
            raise PermissionError("Permission denied")
        return orig_open(file, *args, **kwargs)

    with patch("builtins.open", guarded_open):
        assert is_file_locked(test_file) is True


def test_wait_for_file_stability_directory_fails_fast(tmp_path: Path):
    sub_dir = tmp_path / "sub_dir"
    sub_dir.mkdir()

    t0 = time.monotonic()
    # Should fail fast without waiting for the 2.0s timeout
    result = wait_for_file_stability(sub_dir, timeout=2.0, poll_interval=0.01)
    duration = time.monotonic() - t0

    assert result is False
    assert duration < 0.2


def test_is_file_locked_directory(tmp_path: Path):
    sub_dir = tmp_path / "sub_dir"
    sub_dir.mkdir()
    assert is_file_locked(sub_dir) is True


def test_wait_for_file_stability_resets_last_size_on_empty(tmp_path: Path):
    test_file = tmp_path / "delayed.pdf"
    test_file.touch()  # Starts empty (0 bytes)

    poll_count = 0

    def mock_stat(self, *args, **kwargs):
        nonlocal poll_count
        poll_count += 1
        stat_res = MagicMock()
        stat_res.st_mode = 0o100644
        stat_res.st_mtime_ns = 1
        if poll_count == 1:
            stat_res.st_size = 0  # First poll is 0 bytes
        elif poll_count == 2:
            stat_res.st_size = (
                100  # Second poll wrote 100 bytes (first time seeing 100)
            )
        else:
            stat_res.st_size = (
                100  # Third poll remains 100 bytes (second time seeing 100)
            )
        return stat_res

    with (
        patch.object(Path, "stat", mock_stat),
        patch("scansort.pipeline.stabilizer.is_file_locked", return_value=False),
    ):
        result = wait_for_file_stability(
            test_file, timeout=1.0, poll_interval=0.01, stable_count=2
        )
        assert result is True
        # Must have required 3 polls total (0 bytes, 100 bytes once, 100 bytes twice),
        # NOT declared stable on poll 2
        assert poll_count >= 3


def test_is_file_locked_avoids_pre_open_exists_and_is_dir(tmp_path: Path, monkeypatch):
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"hello")
    missing = tmp_path / "missing.pdf"
    folder = tmp_path / "dir"
    folder.mkdir()

    targets = {pdf, missing, folder}
    orig_exists = Path.exists
    orig_is_dir = Path.is_dir

    def _guard_exists(self, *args, **kwargs):
        if self in targets:
            raise AssertionError(
                "is_file_locked should open directly without Path.exists"
            )
        return orig_exists(self, *args, **kwargs)

    def _guard_is_dir(self, *args, **kwargs):
        if self in targets:
            raise AssertionError(
                "is_file_locked should open directly without Path.is_dir"
            )
        return orig_is_dir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", _guard_exists)
    monkeypatch.setattr(Path, "is_dir", _guard_is_dir)

    assert is_file_locked(pdf) is False
    assert is_file_locked(missing) is True
    assert is_file_locked(folder) is True


@pytest.mark.skipif(sys.platform != "linux", reason="read leases exist on Linux only")
def test_is_file_locked_while_a_program_has_the_file_open_for_writing(tmp_path: Path):
    """A scan program that adds pages takes no lock while it keeps the file open."""
    scan = tmp_path / "scan.tif"
    with open(scan, "wb") as writer:
        writer.write(b"page 1")
        writer.flush()
        assert is_file_locked(scan) is True
        # Some network mounts report a writer that does not exist.
        long_ago = time.time() - 120
        os.utime(scan, (long_ago, long_ago))
        assert is_file_locked(scan) is False
        os.utime(scan)
    assert is_file_locked(scan) is False
    with open(scan, "rb"):
        assert is_file_locked(scan) is False


@pytest.mark.skipif(sys.platform != "linux", reason="read leases exist on Linux only")
def test_file_is_stable_only_after_its_writer_has_closed_it(tmp_path: Path):
    scan = tmp_path / "scan.tif"
    first_page_written = threading.Event()
    closed = threading.Event()

    def scan_two_pages():
        with open(scan, "wb") as f:
            f.write(b"page 1")
            f.flush()
            first_page_written.set()
            time.sleep(0.3)
            f.write(b"page 2")
            closed.set()

    writer = threading.Thread(target=scan_two_pages)
    writer.start()
    first_page_written.wait()
    assert wait_for_file_stability(scan, timeout=5.0, poll_interval=0.01) is True
    assert closed.is_set()
    writer.join()
    assert scan.read_bytes() == b"page 1page 2"


@pytest.mark.parametrize(
    ("handle", "error", "locked"),
    [
        (None, 32, True),  # sharing violation: somebody writes
        (None, 5, False),  # access denied: left to the ordinary open
        (7, 0, False),
    ],
)
def test_is_file_locked_asks_windows_for_a_writer(
    tmp_path: Path, monkeypatch, handle: int | None, error: int, locked: bool
):
    scan = tmp_path / "scan.tif"
    scan.write_bytes(b"page 1")
    kernel32 = MagicMock()
    kernel32.CreateFileW.return_value = handle
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(
        "ctypes.WinDLL", MagicMock(return_value=kernel32), raising=False
    )
    monkeypatch.setattr("ctypes.get_last_error", lambda: error, raising=False)
    with patch.dict("sys.modules", {"msvcrt": MagicMock()}):
        assert is_file_locked(scan) is locked
    path, access, sharing = kernel32.CreateFileW.call_args.args[:3]
    assert (path, access) == (str(scan), 0x80000000)
    assert not sharing & 0x2, "a writer must not be tolerated"
    assert kernel32.CloseHandle.call_count == (1 if handle else 0)


@pytest.mark.parametrize(
    ("platform", "error", "in_use", "expected"),
    [
        ("linux", PermissionError, False, True),
        ("win32", PermissionError, False, True),
        ("win32", PermissionError, True, False),  # another program has it open
        ("linux", FileNotFoundError, False, False),
        ("linux", None, False, False),
    ],
)
def test_lacks_read_permission(
    tmp_path: Path, monkeypatch, platform: str, error, in_use: bool, expected: bool
):
    """Windows refuses a file in use and a file without permission alike."""
    scan = tmp_path / "scan.pdf"
    scan.write_bytes(b"document")
    monkeypatch.setattr("sys.platform", platform)
    monkeypatch.setattr(
        "scansort.pipeline.stabilizer._has_writer_windows", lambda _path: in_use
    )
    with patch("scansort.pipeline.stabilizer.open", create=True) as opened:
        opened.side_effect = error
        assert lacks_read_permission(scan) is expected


@pytest.mark.skipif(sys.platform == "win32", reason="flock is POSIX-only")
def test_is_file_locked_accepts_the_lock_rules_of_nfs(tmp_path: Path, monkeypatch):
    """NFSv4 refuses an exclusive lock on a file that is open for reading."""
    import fcntl

    scan = tmp_path / "scan.pdf"
    scan.write_bytes(b"document")
    real_flock = fcntl.flock

    def nfs_flock(fd, operation):
        if operation & fcntl.LOCK_EX:
            raise OSError(errno.EBADF, "Bad file descriptor")
        real_flock(fd, operation)

    with open(scan, "rb") as other:
        real_flock(other, fcntl.LOCK_EX)
        assert is_file_locked(scan) is True
    monkeypatch.setattr("fcntl.flock", nfs_flock)
    assert is_file_locked(scan) is False


def test_file_of_full_size_that_is_still_being_filled_is_not_stable(tmp_path: Path):
    """Explorer sets the final size first and then copies the content."""
    scan = tmp_path / "scan.png"
    last_write = 0.0

    def copy_in_steps():
        nonlocal last_write
        for number in range(8):
            with open(scan, "r+b") as f:
                f.seek(number * 10)
                f.write(b"0123456789")
            last_write = time.monotonic()
            time.sleep(0.05)

    scan.write_bytes(bytes(80))
    copier = threading.Thread(target=copy_in_steps)
    copier.start()
    with patch("scansort.pipeline.stabilizer.is_file_locked", return_value=False):
        assert wait_for_file_stability(
            scan, timeout=5.0, poll_interval=0.05, stable_count=4
        )
    stable_at = time.monotonic()
    copier.join()
    assert stable_at > last_write
    assert scan.read_bytes() == b"0123456789" * 8


def test_file_that_is_closed_during_the_last_pause_is_stable(tmp_path: Path):
    scan = tmp_path / "scan.pdf"
    scan.write_bytes(b"document")
    clock = MagicMock(now=0.0)
    clock.monotonic = lambda: clock.now
    clock.sleep = lambda seconds: setattr(clock, "now", clock.now + seconds)
    with (
        patch("scansort.pipeline.stabilizer.time", clock),
        patch(
            "scansort.pipeline.stabilizer.is_file_locked",
            side_effect=lambda _path: clock.now < 2.0,
        ),
    ):
        assert wait_for_file_stability(scan, timeout=2.0, poll_interval=0.5) is True


def test_file_is_filed_after_its_folder_was_unreachable_for_a_moment(tmp_path: Path):
    """Windows reports a file on an unreachable server as missing."""
    share = tmp_path / "share"
    share.mkdir()
    scan = share / "scan.pdf"
    scan.write_bytes(b"document")
    share.rename(tmp_path / "offline")
    back = threading.Timer(0.15, (tmp_path / "offline").rename, args=(share,))
    back.start()
    assert wait_for_file_stability(scan, timeout=5.0, poll_interval=0.02) is True
    back.join()


def test_file_in_a_folder_that_stays_unreachable_is_given_up(tmp_path: Path):
    scan = tmp_path / "share" / "scan.pdf"
    started = time.monotonic()
    assert wait_for_file_stability(scan, timeout=0.2, poll_interval=0.02) is False
    assert time.monotonic() - started >= 0.2
