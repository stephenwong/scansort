"""Unit tests for scansort.watcher module."""

import logging
import os
import queue
import shutil
import threading
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from watchfiles import Change

from scansort.pipeline.watcher import DropFolderWatcher, should_process_path


def _make_watcher(folder: Path) -> tuple[DropFolderWatcher, queue.Queue]:
    folder.mkdir(exist_ok=True)
    file_queue: queue.Queue = queue.Queue()
    return DropFolderWatcher(watch_folder=folder, file_queue=file_queue), file_queue


def _drain(file_queue: queue.Queue) -> list[Path]:
    """Take all waiting entries, as the worker would."""
    taken = []
    while not file_queue.empty():
        taken.append(file_queue.get_nowait())
        file_queue.task_done()
    return taken


def test_should_process_path():
    assert should_process_path(Path("C:/Scans/scan001.pdf")) is True
    assert should_process_path(Path("C:/Scans/scan001.jpg")) is True
    assert should_process_path(Path("C:/Scans/scan001.PNG")) is True
    assert should_process_path(Path("C:/Scans/scan001.tmp")) is False
    assert should_process_path(Path("C:/Scans/~scan001.pdf")) is False
    assert should_process_path(Path("C:/Scans/.hidden.pdf")) is False
    assert should_process_path(Path("C:/Scans/subfolder")) is False
    # S2-05: multipart file names like scan.part1.pdf should be allowed
    assert should_process_path(Path("C:/Scans/scan.part1.pdf")) is True
    assert should_process_path(Path("C:/Scans/doc.part2.jpg")) is True
    # S2-05: actual partial downloads should be rejected
    assert should_process_path(Path("C:/Scans/scan.pdf.part")) is False
    assert should_process_path(Path("C:/Scans/scan.pdf.crdownload")) is False
    # S1-07: undone restored files should be ignored to prevent re-ingestion loops
    assert should_process_path(Path("C:/Scans/_undone_scan001.pdf")) is False


def test_watcher_enqueue(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()

    file_queue = queue.Queue()
    watcher = DropFolderWatcher(watch_folder=inbox, file_queue=file_queue)

    test_file = inbox / "scan001.pdf"
    test_file.touch()

    # Simulate event notification
    watcher._handle_changes([(Change.added, str(test_file))])

    assert not file_queue.empty()
    queued_path = file_queue.get_nowait()
    assert queued_path == test_file


def test_watcher_ignores_temporary_and_unsupported(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()

    file_queue = queue.Queue()
    watcher = DropFolderWatcher(watch_folder=inbox, file_queue=file_queue)

    tmp_file = inbox / "scanner_buffer.tmp"
    tmp_file.touch()
    txt_file = inbox / "notes.txt"
    txt_file.touch()

    watcher._handle_changes(
        [
            (Change.added, str(tmp_file)),
            (Change.modified, str(txt_file)),
        ]
    )

    assert file_queue.empty()


def test_watcher_hot_switch_folder(tmp_path: Path):
    folder_a = tmp_path / "FolderA"
    folder_b = tmp_path / "FolderB"
    folder_a.mkdir()
    folder_b.mkdir()

    watcher = DropFolderWatcher(watch_folder=folder_a, file_queue=queue.Queue())
    assert watcher.watch_folder == folder_a

    watcher.switch_folder(folder_b)
    assert watcher.watch_folder == folder_b


def test_watcher_start_and_stop_cleanly(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()

    file_queue = queue.Queue()
    watcher = DropFolderWatcher(watch_folder=inbox, file_queue=file_queue)

    started = threading.Event()

    # Mock watchfiles.watch as a generator
    def mock_watch(*args, **kwargs):
        started.set()
        watcher._stop_event.wait(timeout=2.0)
        yield []

    with patch("scansort.pipeline.watcher.watch", side_effect=mock_watch):
        thread = threading.Thread(target=watcher.start)
        thread.start()

        started.wait(timeout=2.0)
        assert watcher.is_running() is True

        watcher.stop()
        thread.join(timeout=1.0)
        assert not thread.is_alive()
        assert watcher.is_running() is False


def test_watcher_switch_same_folder(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    watcher = DropFolderWatcher(watch_folder=inbox, file_queue=queue.Queue())
    watcher.switch_folder(inbox)
    assert watcher.watch_folder == inbox


def test_watcher_handles_error_in_watch(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    watcher = DropFolderWatcher(watch_folder=inbox, file_queue=queue.Queue())

    calls = 0

    def mock_watch_error(*args, **kwargs):
        nonlocal calls
        calls += 1
        watcher.stop()
        raise OSError("Disk disconnected")

    with patch("scansort.pipeline.watcher.watch", side_effect=mock_watch_error):
        watcher.start()
        assert calls == 1


def test_should_process_path_directory(tmp_path: Path):
    pdf_dir = tmp_path / "SubFolder.pdf"
    pdf_dir.mkdir()
    assert should_process_path(pdf_dir) is False


def test_watcher_batch_deduplication(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    scan = inbox / "scan.pdf"
    scan.touch()

    file_queue = queue.Queue()
    watcher = DropFolderWatcher(watch_folder=inbox, file_queue=file_queue)
    watcher._handle_changes(
        [
            (Change.added, str(scan)),
            (Change.modified, str(scan)),
        ]
    )
    assert file_queue.qsize() == 1


def test_switch_folder_unblocks_watch(tmp_path: Path):
    folder_a = tmp_path / "A"
    folder_b = tmp_path / "B"
    folder_a.mkdir()
    folder_b.mkdir()

    w = DropFolderWatcher(watch_folder=folder_a, file_queue=queue.Queue())
    watched = []
    folder_a_watched = threading.Event()
    folder_b_watched = threading.Event()

    def mock_watch(folder, *args, **kwargs):
        watched.append(folder)
        if folder == folder_a:
            folder_a_watched.set()
        elif folder == folder_b:
            folder_b_watched.set()
        stop_event = kwargs.get("stop_event")
        if stop_event:
            stop_event.wait(timeout=2.0)
        yield []

    with patch("scansort.pipeline.watcher.watch", side_effect=mock_watch):
        t = threading.Thread(target=w.start)
        t.start()
        folder_a_watched.wait(timeout=2.0)
        w.switch_folder(folder_b)
        folder_b_watched.wait(timeout=2.0)
        w.stop()
        t.join(timeout=1.0)
        assert folder_b in watched


def test_watcher_sweeps_preexisting_files_on_start(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    stale = inbox / "stale.pdf"
    stale.write_bytes(b"%PDF-1.4 stale")
    (inbox / "notes.txt").write_text("ignored")

    file_queue = queue.Queue()
    watcher = DropFolderWatcher(watch_folder=inbox, file_queue=file_queue)

    def mock_watch(*args, **kwargs):
        watcher._stop_event.set()
        yield []

    with patch("scansort.pipeline.watcher.watch", side_effect=mock_watch):
        watcher.start()

    assert file_queue.qsize() == 1
    assert file_queue.get_nowait() == stale


def test_scan_reported_after_stop_waits_for_the_next_start(tmp_path: Path, caplog):
    watcher, file_queue = _make_watcher(tmp_path / "Inbox")
    scan = watcher.watch_folder / "final_scan.pdf"
    scan.touch()

    watcher.stop()
    with caplog.at_level(logging.DEBUG):
        watcher._handle_changes({(Change.added, str(scan))})

    assert _drain(file_queue) == []
    assert "stopped" in caplog.text


def test_watcher_mkdir_error_retried(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    file_queue = queue.Queue()
    watcher = DropFolderWatcher(watch_folder=inbox, file_queue=file_queue)

    attempt = 0

    def mock_mkdir(*args, **kwargs):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise OSError("Access denied temporarily")
        # On second attempt, stop the watcher
        watcher.stop()

    with (
        patch.object(Path, "mkdir", side_effect=mock_mkdir),
        patch.object(watcher._stop_event, "wait", return_value=True),
    ):
        watcher.start()

    assert attempt >= 2


def test_watcher_pause_resume(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    file_queue = queue.Queue()
    watcher = DropFolderWatcher(watch_folder=inbox, file_queue=file_queue)

    assert watcher.is_paused() is False

    scan = inbox / "scan001.pdf"
    scan.touch()

    # Pause watcher
    watcher.pause()
    assert watcher.is_paused() is True

    # When paused, changes are ignored
    watcher._handle_changes([(Change.added, str(scan))])
    assert file_queue.empty()

    # Resume watcher: sweeps pre-existing files in drop folder
    watcher.resume()
    assert watcher.is_paused() is False
    assert file_queue.qsize() == 1
    assert file_queue.get_nowait() == scan

    # Calling resume when already unpaused is a no-op (idempotent, no re-sweep)
    watcher.resume()
    assert file_queue.empty()


def test_watcher_paused_cycle_skips_preexisting_sweep(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    file_queue = queue.Queue()
    watcher = DropFolderWatcher(watch_folder=inbox, file_queue=file_queue)

    scan = inbox / "scan002.pdf"
    scan.touch()

    watcher.pause()
    stop_event = threading.Event()
    stop_event.set()  # Stop watch loop immediately

    # Run cycle while paused
    with patch("scansort.pipeline.watcher.watch", return_value=[]):
        watcher._run_watch_cycle(inbox, stop_event)

    # Queue should still be empty because watcher is paused
    assert file_queue.empty()

    # Subsequently resuming discovers the skipped file
    watcher.resume()
    assert file_queue.qsize() == 1
    assert file_queue.get_nowait() == scan


def test_watcher_stop_before_start_is_honored(tmp_path: Path):
    """A stop() that lands before start() must not be erased by start()."""
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    watcher = DropFolderWatcher(watch_folder=inbox, file_queue=queue.Queue())
    watcher.stop()

    def mock_watch(*args, **kwargs):
        yield []

    with patch("scansort.pipeline.watcher.watch", side_effect=mock_watch):
        thread = threading.Thread(target=watcher.start)
        thread.start()
        thread.join(timeout=1.0)

    assert not thread.is_alive()


def test_watcher_sweep_covers_file_created_before_baseline(tmp_path: Path):
    """A file landing between the initial sweep and watch registration must be queued."""
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    file_queue = queue.Queue()
    watcher = DropFolderWatcher(watch_folder=inbox, file_queue=file_queue)

    def mock_watch(*args, **kwargs):
        (inbox / "gap.pdf").write_bytes(b"%PDF-1.4")
        yield []
        watcher._stop_event.set()
        yield []

    with patch("scansort.pipeline.watcher.watch", side_effect=mock_watch):
        watcher._stop_event.set()
        watcher._run_watch_cycle(inbox, threading.Event())

    queued = []
    while not file_queue.empty():
        queued.append(file_queue.get_nowait())
    assert inbox / "gap.pdf" in queued


def test_enqueue_candidate_refuses_when_paused(tmp_path: Path):
    """F04: a candidate racing a pause() must not be enqueued."""
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    scan = inbox / "scan.pdf"
    scan.touch()
    file_queue = queue.Queue()
    watcher = DropFolderWatcher(watch_folder=inbox, file_queue=file_queue)

    watcher.pause()
    assert watcher._enqueue_candidate(scan, {}, "racing candidate") is False
    assert file_queue.empty()


def test_resume_and_cycle_sweeps_share_dedup(tmp_path: Path):
    """F03: the resume sweep and a cycle sweep must not double-enqueue a file."""
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    scan = inbox / "scan.pdf"
    scan.write_bytes(b"%PDF-1.4")

    file_queue = queue.Queue()
    watcher = DropFolderWatcher(watch_folder=inbox, file_queue=file_queue)
    watcher.pause()
    watcher.resume()
    assert file_queue.qsize() == 1

    stop_event = threading.Event()
    stop_event.set()
    with patch("scansort.pipeline.watcher.watch", return_value=iter([])):
        watcher._run_watch_cycle(inbox, stop_event)

    assert file_queue.qsize() == 1


def test_watcher_resweeps_file_that_grew_before_first_wake(tmp_path: Path):
    """F07: a file that grew since the initial sweep must be retried."""
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    scan = inbox / "growing.pdf"
    scan.write_bytes(b"%PDF-1.4")
    initial_mtime = scan.stat().st_mtime_ns

    file_queue = queue.Queue()
    watcher = DropFolderWatcher(watch_folder=inbox, file_queue=file_queue)

    def mock_watch(*args, **kwargs):
        assert file_queue.get_nowait() == scan  # the worker takes the first version
        os.utime(scan, ns=(initial_mtime, initial_mtime + 1_000_000_000))
        yield []
        watcher._stop_event.set()
        yield []

    with patch("scansort.pipeline.watcher.watch", side_effect=mock_watch):
        watcher._run_watch_cycle(inbox, threading.Event())

    assert _drain(file_queue) == [scan]


def test_sweep_preexisting_files_uses_scandir(tmp_path: Path, monkeypatch):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "scan1.pdf").write_bytes(b"%PDF-1.4")
    (inbox / "_undone_old.pdf").write_bytes(b"%PDF-1.4")
    (inbox / "subdir").mkdir()

    scandir_calls = 0
    real_scandir = os.scandir

    def _spy_scandir(path):
        nonlocal scandir_calls
        scandir_calls += 1
        return real_scandir(path)

    monkeypatch.setattr("scansort.pipeline.watcher.os.scandir", _spy_scandir)
    monkeypatch.setattr(
        Path,
        "iterdir",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError("sweep should use os.scandir instead of Path.iterdir")
        ),
    )

    fq = queue.Queue()
    watcher = DropFolderWatcher(watch_folder=inbox, file_queue=fq)
    watcher._sweep_preexisting_files(inbox)

    assert scandir_calls == 1
    assert fq.qsize() == 1
    assert fq.get_nowait() == inbox / "scan1.pdf"


def test_scan_that_was_left_open_is_queued_once_it_is_closed(
    tmp_path: Path, monkeypatch
):
    scan = tmp_path / "scan.pdf"
    scan.write_bytes(b"%PDF-1.4 scan")
    opened = {scan}
    monkeypatch.setattr(
        "scansort.pipeline.watcher.is_file_locked", lambda path: path in opened
    )
    file_queue = queue.Queue()
    watcher = DropFolderWatcher(watch_folder=tmp_path, file_queue=file_queue)
    watcher._sweep_preexisting_files(tmp_path)
    assert file_queue.get_nowait() == scan  # the worker finds it open and gives up

    watcher.requeue(scan)
    watcher._sweep_preexisting_files(tmp_path)
    assert file_queue.empty()

    opened.clear()
    watcher._sweep_preexisting_files(tmp_path)
    watcher._sweep_preexisting_files(tmp_path)
    assert list(file_queue.queue) == [scan]


@pytest.mark.parametrize("taken_before_it_is_closed", [True, False])
@pytest.mark.parametrize("page_comes_first", [True, False])
def test_open_scan_with_a_new_page_is_queued_once(
    tmp_path: Path,
    monkeypatch,
    page_comes_first: bool,
    taken_before_it_is_closed: bool,
):
    """The new page has its own entry, so closing the file must not add another."""
    watcher, file_queue = _make_watcher(tmp_path)
    scan = tmp_path / "scan.pdf"
    scan.write_bytes(b"%PDF-1.4 page 1")
    opened = {scan}
    monkeypatch.setattr(
        "scansort.pipeline.watcher.is_file_locked", lambda path: path in opened
    )
    watcher._sweep_preexisting_files(tmp_path)
    assert _drain(file_queue) == [scan]

    if not page_comes_first:
        watcher.requeue(scan)
    mtime_ns = scan.stat().st_mtime_ns + 1_000_000_000
    os.utime(scan, ns=(mtime_ns, mtime_ns))
    watcher._handle_changes({(Change.modified, str(scan))})
    if page_comes_first:
        watcher.requeue(scan)
    assert list(file_queue.queue) == [scan]

    if taken_before_it_is_closed:
        _drain(file_queue)
    opened.clear()
    watcher._sweep_preexisting_files(tmp_path)
    assert _drain(file_queue) == ([] if taken_before_it_is_closed else [scan])
    watcher._sweep_preexisting_files(tmp_path)
    assert _drain(file_queue) == []


def test_scan_that_is_still_open_at_the_second_try_is_not_lost(
    tmp_path: Path, monkeypatch
):
    watcher, file_queue = _make_watcher(tmp_path)
    scan = tmp_path / "scan.pdf"
    scan.write_bytes(b"%PDF-1.4 page 1")
    opened = {scan}
    monkeypatch.setattr(
        "scansort.pipeline.watcher.is_file_locked", lambda path: path in opened
    )
    watcher._sweep_preexisting_files(tmp_path)
    for second in (1, 2):
        assert _drain(file_queue) == [scan]
        watcher.requeue(scan)
        if second == 1:
            mtime_ns = scan.stat().st_mtime_ns + 1_000_000_000
            os.utime(scan, ns=(mtime_ns, mtime_ns))
            watcher._handle_changes({(Change.modified, str(scan))})

    opened.clear()
    watcher._sweep_preexisting_files(tmp_path)
    assert _drain(file_queue) == [scan]


def test_two_sweeps_release_a_closed_scan_once(tmp_path: Path, monkeypatch):
    """The sweep of Resume runs on another thread than that of the watch loop."""
    watcher, file_queue = _make_watcher(tmp_path)
    scan = tmp_path / "scan.pdf"
    scan.write_bytes(b"%PDF-1.4 scan")
    watcher._sweep_preexisting_files(tmp_path)
    assert _drain(file_queue) == [scan]
    watcher.requeue(scan)
    other_sweeps = [watcher._sweep_preexisting_files]

    def _closed_after_another_sweep(path: Path) -> bool:
        if other_sweeps:
            other_sweeps.pop()(tmp_path)
        return False

    monkeypatch.setattr(
        "scansort.pipeline.watcher.is_file_locked", _closed_after_another_sweep
    )
    watcher._sweep_preexisting_files(tmp_path)

    assert _drain(file_queue) == [scan]


def test_scan_outside_the_monitored_folder_is_not_taken_back(tmp_path: Path):
    watcher, _ = _make_watcher(tmp_path / "Inbox")
    assert watcher.requeue(watcher.watch_folder / "scan.pdf") is True
    assert watcher.requeue(tmp_path / "Desktop" / "letter.pdf") is False


def test_scan_that_was_left_open_waits_while_scansort_is_paused(tmp_path: Path):
    scan = tmp_path / "scan.pdf"
    scan.write_bytes(b"%PDF-1.4 scan")
    file_queue = queue.Queue()
    watcher = DropFolderWatcher(watch_folder=tmp_path, file_queue=file_queue)
    watcher._sweep_preexisting_files(tmp_path)
    file_queue.get_nowait()

    watcher.pause()
    watcher.requeue(scan)
    watcher._sweep_preexisting_files(tmp_path)
    assert file_queue.empty()

    watcher.resume()
    assert list(file_queue.queue) == [scan]


def test_pause_takes_back_waiting_scans(tmp_path: Path):
    watcher, file_queue = _make_watcher(tmp_path / "Inbox")
    scans = [watcher.watch_folder / f"scan{i}.pdf" for i in range(3)]
    for scan in scans:
        scan.write_bytes(b"%PDF-1.4")
    watcher._sweep_preexisting_files(watcher.watch_folder)
    assert file_queue.qsize() == 3

    watcher.pause()
    assert _drain(file_queue) == []

    watcher.resume()
    assert _drain(file_queue) == scans


def test_switch_folder_takes_back_waiting_scans(tmp_path: Path):
    watcher, file_queue = _make_watcher(tmp_path / "Downloads")
    old_scan = watcher.watch_folder / "private.pdf"
    old_scan.write_bytes(b"%PDF-1.4")
    watcher._sweep_preexisting_files(watcher.watch_folder)

    watcher.switch_folder(tmp_path / "Inbox")

    assert _drain(file_queue) == []
    assert old_scan.exists()


def test_switch_folder_ends_a_running_sweep_of_the_old_folder(tmp_path: Path):
    watcher, file_queue = _make_watcher(tmp_path / "Downloads")
    old_folder = watcher.watch_folder
    (old_folder / "private.pdf").write_bytes(b"%PDF-1.4")

    def _scandir_then_switch(folder):
        listing = os_scandir(folder)
        watcher.switch_folder(tmp_path / "Inbox")
        return listing

    os_scandir = os.scandir
    with patch("scansort.pipeline.watcher.os.scandir", _scandir_then_switch):
        watcher._sweep_preexisting_files(old_folder)

    assert _drain(file_queue) == []


def test_switch_folder_ends_a_running_event_batch_of_the_old_folder(tmp_path: Path):
    watcher, file_queue = _make_watcher(tmp_path / "Downloads")
    scan = watcher.watch_folder / "private.pdf"
    scan.write_bytes(b"%PDF-1.4")

    watcher.switch_folder(tmp_path / "Inbox")
    watcher._handle_changes([(Change.added, str(scan))])

    assert _drain(file_queue) == []


@pytest.mark.parametrize("found_by", ["sweep", "event"])
def test_pause_leaves_no_scan_that_is_just_being_queued(tmp_path: Path, found_by: str):
    pausing: list[threading.Thread] = []

    class _PausedWhilePutting(queue.Queue):
        def put(self, item, block=True, timeout=None):
            pausing.append(threading.Thread(target=watcher.pause))
            pausing[0].start()
            pausing[0].join(timeout=0.2)
            super().put(item, block, timeout)

    watcher, _ = _make_watcher(tmp_path / "Inbox")
    watcher.file_queue = _PausedWhilePutting()
    scan = watcher.watch_folder / "scan.pdf"
    scan.write_bytes(b"%PDF-1.4")

    if found_by == "sweep":
        watcher._sweep_preexisting_files(watcher.watch_folder)
    else:
        watcher._handle_changes([(Change.added, str(scan))])
    pausing[0].join(timeout=5.0)

    assert watcher.is_paused()
    assert _drain(watcher.file_queue) == []


def test_two_sweeps_can_forget_the_same_scan(tmp_path: Path):
    """The sweep of Resume and that of the watch loop can overlap."""

    class _EmptiedByTheOtherSweep(dict):
        def __iter__(self):
            keys = list(self.keys())
            self.clear()
            return iter(keys)

    watcher, file_queue = _make_watcher(tmp_path / "Inbox")
    watcher._swept = _EmptiedByTheOtherSweep({watcher.watch_folder / "filed.pdf": 1})
    scan = watcher.watch_folder / "scan.pdf"
    scan.write_bytes(b"%PDF-1.4")

    watcher._sweep_preexisting_files(watcher.watch_folder)

    assert _drain(file_queue) == [scan]


@pytest.mark.parametrize("batches", [1, 2])
def test_scan_that_returns_to_the_folder_is_queued_again(tmp_path: Path, batches: int):
    watcher, file_queue = _make_watcher(tmp_path / "Inbox")
    scan = watcher.watch_folder / "scan.pdf"
    scan.write_bytes(b"%PDF-1.4")
    watcher._handle_changes({(Change.added, str(scan))})
    assert _drain(file_queue) == [scan]

    # Moving a file keeps its modification time.
    review_copy = tmp_path / "scan.pdf"
    shutil.move(scan, review_copy)
    shutil.move(review_copy, scan)
    changes = [(Change.added, str(scan)), (Change.deleted, str(scan))]
    if batches == 1:
        watcher._handle_changes(changes)
    else:
        watcher._handle_changes(changes[1:])
        watcher._handle_changes(changes[:1])

    assert _drain(file_queue) == [scan]


def test_rescan_queues_a_handled_scan_again_and_a_waiting_one_once(tmp_path: Path):
    watcher, file_queue = _make_watcher(tmp_path / "Inbox")
    previewed = watcher.watch_folder / "a_previewed.pdf"
    previewed.write_bytes(b"%PDF-1.4")
    watcher._sweep_preexisting_files(watcher.watch_folder)
    assert _drain(file_queue) == [previewed]
    waiting = watcher.watch_folder / "b_waiting.pdf"
    waiting.write_bytes(b"%PDF-1.4")
    watcher._handle_changes([(Change.added, str(waiting))])

    watcher.rescan()

    assert _drain(file_queue) == [previewed, waiting]


def test_rescan_waits_for_resume_while_paused(tmp_path: Path):
    watcher, file_queue = _make_watcher(tmp_path / "Inbox")
    scan = watcher.watch_folder / "scan.pdf"
    scan.write_bytes(b"%PDF-1.4")
    watcher.pause()
    watcher.rescan()
    assert _drain(file_queue) == []
    watcher.resume()
    assert _drain(file_queue) == [scan]


@pytest.mark.parametrize("found_by", ["sweep", "event", "replacement"])
def test_growing_scan_waits_only_once(tmp_path: Path, found_by: str):
    watcher, file_queue = _make_watcher(tmp_path / "Inbox")
    scan = watcher.watch_folder / "growing.pdf"
    scan.write_bytes(b"%PDF-1.4")
    start = scan.stat().st_mtime_ns

    def _grow(step: int) -> None:
        os.utime(scan, ns=(start, start + step * 100_000_000))
        if found_by == "sweep":
            watcher._sweep_preexisting_files(watcher.watch_folder)
        elif found_by == "event":
            watcher._handle_changes([(Change.modified, str(scan))])
        else:  # the program writes a new file and gives it the old name
            replaced = [(Change.deleted, str(scan)), (Change.added, str(scan))]
            watcher._handle_changes(replaced)

    for step in range(5):
        _grow(step)
    assert _drain(file_queue) == [scan]

    _grow(5)  # while the worker processes the first entry
    assert _drain(file_queue) == [scan]


def test_quiet_wake_finds_a_scan_without_a_change_event(tmp_path: Path):
    watcher, file_queue = _make_watcher(tmp_path / "Inbox")
    scan = watcher.watch_folder / "scan.pdf"

    def _silent_watch(*args, **kwargs):
        yield set()
        scan.write_bytes(b"%PDF-1.4")
        yield set()

    with patch("scansort.pipeline.watcher.watch", side_effect=_silent_watch):
        watcher._run_watch_cycle(watcher.watch_folder, threading.Event())

    assert _drain(file_queue) == [scan]


def test_closed_scan_is_queued_while_another_file_keeps_changing(
    tmp_path: Path, monkeypatch
):
    """A program that writes every second must not hold back the other scans."""
    watcher, file_queue = _make_watcher(tmp_path / "Inbox")
    scan = watcher.watch_folder / "scan.pdf"
    scan.write_bytes(b"%PDF-1.4")
    opened = {scan}
    monkeypatch.setattr(
        "scansort.pipeline.watcher.is_file_locked", lambda path: path in opened
    )

    def _busy_watch(folder, *args, **kwargs):
        busy = {(Change.modified, str(folder / "other.log"))}
        yield busy
        assert _drain(file_queue) == [scan]
        watcher.requeue(scan)
        yield busy
        assert _drain(file_queue) == []
        opened.clear()
        yield busy

    with patch("scansort.pipeline.watcher.watch", side_effect=_busy_watch):
        watcher._run_watch_cycle(watcher.watch_folder, threading.Event())

    assert _drain(file_queue) == [scan]


def _listed(scan: Path) -> MagicMock:
    """Return a stand-in for the directory entry of *scan*."""
    entry = MagicMock(path=str(scan))
    entry.name = scan.name
    entry.is_dir.return_value = False
    return entry


@pytest.mark.parametrize("refused", ["the folder", "the file"])
def test_scan_that_cannot_be_looked_up_for_a_moment_stays_known(
    tmp_path: Path, refused: str
):
    """After a dry run the scan is still there; a second try costs a request."""
    watcher, file_queue = _make_watcher(tmp_path / "Inbox")
    scan = watcher.watch_folder / "scan.pdf"
    scan.write_bytes(b"%PDF-1.4")
    watcher._sweep_preexisting_files(watcher.watch_folder)
    assert _drain(file_queue) == [scan]
    entry = _listed(scan)
    entry.stat.side_effect = OSError("busy")
    answer = OSError("busy") if refused == "the folder" else [nullcontext([entry])]

    with patch("scansort.pipeline.watcher.os.scandir", side_effect=answer):
        watcher._sweep_preexisting_files(watcher.watch_folder)
    watcher._sweep_preexisting_files(watcher.watch_folder)

    assert _drain(file_queue) == []


def test_scan_that_is_replaced_while_it_waits_keeps_its_one_entry(tmp_path: Path):
    """The sweep can run between the removal of the file and its return."""
    watcher, file_queue = _make_watcher(tmp_path / "Inbox")
    scan = watcher.watch_folder / "scan.pdf"
    scan.write_bytes(b"%PDF-1.4")

    def _replacing_watch(*_args, **_kwargs):
        yield {(Change.added, str(scan))}
        scan.unlink()
        yield {(Change.deleted, str(scan))}
        scan.write_bytes(b"%PDF-1.4 second version")
        yield {(Change.added, str(scan))}

    with patch("scansort.pipeline.watcher.watch", side_effect=_replacing_watch):
        watcher._run_watch_cycle(watcher.watch_folder, threading.Event())

    assert _drain(file_queue) == [scan]


def test_outdated_time_in_the_listing_does_not_queue_a_scan_again(
    tmp_path: Path, monkeypatch
):
    """Windows can list an older time than that of the file while it is open."""
    watcher, file_queue = _make_watcher(tmp_path / "Inbox")
    scan = watcher.watch_folder / "scan.pdf"
    scan.write_bytes(b"%PDF-1.4")
    watcher._handle_changes({(Change.added, str(scan))})
    assert _drain(file_queue) == [scan]
    entry = _listed(scan)
    entry.stat.return_value.st_mtime_ns = scan.stat().st_mtime_ns - 1_000_000_000
    monkeypatch.setattr(
        "scansort.pipeline.watcher.os.scandir", lambda _folder: nullcontext([entry])
    )

    watcher._sweep_preexisting_files(watcher.watch_folder)

    assert _drain(file_queue) == []


@pytest.mark.parametrize("polling", [False, True])
def test_watch_cycle_ends_when_the_folder_is_gone(tmp_path: Path, polling: bool):
    watcher, _ = _make_watcher(tmp_path / "Inbox")
    folder = watcher.watch_folder

    def _watch(*args, **kwargs):
        yield set()
        folder.rmdir()
        # Polling reports the missing folder again and again, native events do not.
        yield {(Change.deleted, str(folder))} if polling else set()

    with (
        patch("scansort.pipeline.watcher.watch", side_effect=_watch),
        pytest.raises(FileNotFoundError),
    ):
        watcher._run_watch_cycle(watcher.watch_folder, threading.Event())


def test_lost_folder_is_reported_once_per_outage(tmp_path: Path, monkeypatch, caplog):
    """The retry every few seconds must neither fill the log nor repeat the news."""
    monkeypatch.setattr("scansort.pipeline.watcher.WATCHER_ERROR_BACKOFF_S", 0.001)
    watcher, _ = _make_watcher(tmp_path / "Inbox")
    outcomes = iter(["limit", "limit", None, "limit", "refused", "limit"])

    def _watch(*args, **kwargs):
        outcome = next(outcomes, "stop")
        if outcome == "stop":
            watcher.stop()
        elif outcome is not None:
            raise OSError(outcome)
        yield set()

    availability: list[bool] = []
    watcher.on_availability_change = availability.append
    with (
        caplog.at_level(logging.INFO),
        patch("scansort.pipeline.watcher.watch", side_effect=_watch),
    ):
        watcher.start()

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert [text.rpartition(": ")[2] for text in warnings] == [
        "limit",
        "limit",  # a new outage
        "refused",
    ]
    assert availability == [True, False, True, False]
    assert watcher.unavailable is False
    # "Listening" is only true once the watch exists.
    assert sum("listening on" in r.getMessage() for r in caplog.records) == 2


def test_error_of_a_replaced_folder_is_not_reported(tmp_path: Path, caplog):
    watcher, _ = _make_watcher(tmp_path / "Share")

    def _watch(folder, **_kwargs):
        if folder.name == "Share":
            # The user picks another folder while the lost share does not answer.
            watcher.switch_folder(tmp_path / "Inbox")
            raise OSError("share is offline")
        watcher.stop()
        yield set()

    availability: list[bool] = []
    watcher.on_availability_change = availability.append
    with patch("scansort.pipeline.watcher.watch", side_effect=_watch):
        watcher.start()

    assert availability == []
    assert "share is offline" not in caplog.text


def test_repeated_error_is_logged_again_after_the_reminder_time(
    tmp_path: Path, monkeypatch, caplog
):
    watcher, _ = _make_watcher(tmp_path / "Inbox")
    monkeypatch.setattr("scansort.pipeline.watcher.ERROR_REMINDER_S", 0.0)
    for _ in range(2):
        watcher._log_error("share is offline")
    assert [r.levelname for r in caplog.records] == ["WARNING", "WARNING"]
