"""Unit tests for scansort.ui.drop_zone module."""

import contextlib
import gc
import runpy
import threading
import time
import tkinter as tk
import weakref
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scansort.core.config import AppConfig
from scansort.ui import drop_zone
from scansort.ui.drop_zone import DropZoneWindow, open_drop_zone_window


@pytest.fixture
def tk_root():
    """Create a headless root Tkinter instance and destroy it after test."""
    try:
        root = tk.Tk()
        root.withdraw()
    except tk.TclError:
        pytest.skip("Tkinter display not available")
    yield root
    with contextlib.suppress(tk.TclError):
        root.destroy()


def _file(window: DropZoneWindow, paths: list[Path], copy_mode: bool = False) -> str:
    """File without the background thread; return the closing text."""
    return drop_zone._file_batch(paths, copy_mode, window.pipeline, window.on_filed)


def test_drop_zone_initialization(tk_root, tmp_path: Path):
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )
    window = DropZoneWindow(master=tk_root, config=cfg)
    assert window.title() == "ScanSort Quick File & Drop Zone"
    assert window.copy_var.get() is False
    assert window.topmost_var.get() is False
    assert "Ready" in window.status_var.get()
    window.destroy()


def test_drop_zone_file_documents_success(tk_root, tmp_path: Path):
    test_pdf = tmp_path / "receipt.pdf"
    test_pdf.write_bytes(b"%PDF-1.4")
    dest_pdf = tmp_path / "Documents" / "Receipts" / "260912_Receipt.pdf"

    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )

    mock_pipeline = MagicMock()
    mock_pipeline.process_file.return_value = dest_pdf
    filed_callbacks = []

    window = DropZoneWindow(
        master=tk_root,
        config=cfg,
        pipeline=mock_pipeline,
        on_filed=lambda p: filed_callbacks.append(p),
    )

    assert "Filed 1 document(s)" in _file(window, [test_pdf])

    assert len(filed_callbacks) == 1
    assert filed_callbacks[0] == dest_pdf
    window.destroy()


def test_drop_zone_file_documents_copy_toggle(tk_root, tmp_path: Path):
    test_pdf = tmp_path / "receipt.pdf"
    test_pdf.write_bytes(b"%PDF-1.4")
    dest_pdf = tmp_path / "Documents" / "Receipts" / "260912_Receipt.pdf"

    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )

    mock_pipeline = MagicMock()
    mock_pipeline.process_file.return_value = dest_pdf

    window = DropZoneWindow(master=tk_root, config=cfg, pipeline=mock_pipeline)
    window.copy_var.set(True)

    _file(window, [test_pdf], copy_mode=True)

    mock_pipeline.process_file.assert_called_once_with(
        test_pdf.resolve(), preserve_source=True
    )
    window.destroy()


def test_drop_zone_file_documents_unsupported_or_missing(tk_root, tmp_path: Path):
    bad_txt = tmp_path / "notes.txt"
    bad_txt.write_text("Hello")
    ghost = tmp_path / "ghost.pdf"

    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )
    mock_pipeline = MagicMock()

    window = DropZoneWindow(master=tk_root, config=cfg, pipeline=mock_pipeline)
    text = _file(window, [bad_txt, ghost])

    assert mock_pipeline.process_file.call_count == 0
    assert "2 error(s)" in text
    window.destroy()


def test_drop_zone_file_documents_exception(tk_root, tmp_path: Path):
    test_pdf = tmp_path / "crash.pdf"
    test_pdf.write_bytes(b"%PDF-1.4")

    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )
    mock_pipeline = MagicMock()
    mock_pipeline.process_file.side_effect = RuntimeError("Disk fault")

    window = DropZoneWindow(master=tk_root, config=cfg, pipeline=mock_pipeline)
    assert "1 error(s)" in _file(window, [test_pdf])
    window.destroy()


def test_drop_zone_file_documents_async_thread(tk_root, tmp_path: Path):
    test_pdf = tmp_path / "doc.pdf"
    test_pdf.write_bytes(b"%PDF-1.4")

    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )
    mock_pipeline = MagicMock()
    mock_pipeline.process_file.return_value = tmp_path / "Documents" / "doc.pdf"

    window = DropZoneWindow(master=tk_root, config=cfg, pipeline=mock_pipeline)

    worker_done = threading.Event()
    with (
        patch("scansort.ui.drop_zone.get_api_key", return_value="key"),
        patch.object(window.progress, "start") as mock_start,
        patch(
            "scansort.ui.drop_zone._file_batch",
            side_effect=lambda *args: worker_done.set() or "Filed.",
        ) as mock_batch,
    ):
        window.copy_var.set(True)
        window.file_documents([test_pdf])
        mock_start.assert_called_once()
        # Deterministic: wait for the worker thread to invoke _file_batch
        assert worker_done.wait(timeout=5)
        mock_batch.assert_called_once_with([test_pdf], True, mock_pipeline, None)
    window.destroy()


def test_drop_zone_browse_files(tk_root, tmp_path: Path):
    test_pdf = tmp_path / "browse.pdf"
    test_pdf.write_bytes(b"%PDF-1.4")

    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )
    mock_pipeline = MagicMock()
    mock_pipeline.process_file.return_value = tmp_path / "Documents" / "browse.pdf"

    window = DropZoneWindow(master=tk_root, config=cfg, pipeline=mock_pipeline)
    with (
        patch("tkinter.filedialog.askopenfilenames", return_value=[str(test_pdf)]),
        patch.object(window, "file_documents") as mock_file,
    ):
        window.browse_files()
        mock_file.assert_called_once_with([test_pdf])
    window.destroy()


def test_drop_zone_paste_clipboard_missing(tk_root, tmp_path: Path):
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )
    window = DropZoneWindow(master=tk_root, config=cfg)
    with patch.object(window, "clipboard_get", return_value="/nonexistent/path.pdf"):
        window.paste_from_clipboard()
        assert "not found" in window.status_var.get().lower()

    with patch.object(window, "clipboard_get", side_effect=tk.TclError("No clipboard")):
        window.paste_from_clipboard()
        assert "could not read clipboard" in window.status_var.get().lower()
    window.destroy()


def test_drop_zone_paste_clipboard(tk_root, tmp_path: Path):
    test_pdf = tmp_path / "clip.pdf"
    test_pdf.write_bytes(b"%PDF-1.4")

    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )
    mock_pipeline = MagicMock()

    window = DropZoneWindow(master=tk_root, config=cfg, pipeline=mock_pipeline)
    with (
        patch.object(window, "clipboard_get", return_value=f'"{test_pdf}"'),
        patch.object(window, "file_documents") as mock_file,
    ):
        window.paste_from_clipboard()
        mock_file.assert_called_once_with([test_pdf])
    window.destroy()


def test_drop_zone_toggle_topmost(tk_root, tmp_path: Path):
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )
    window = DropZoneWindow(master=tk_root, config=cfg)
    with patch.object(window, "attributes") as mock_attr:
        window.topmost_var.set(True)
        window._toggle_topmost()
        mock_attr.assert_called_with("-topmost", True)

        window.topmost_var.set(False)
        window._toggle_topmost()
        mock_attr.assert_called_with("-topmost", False)
    window.destroy()


def test_open_drop_zone_window_singleton(tk_root, tmp_path: Path):
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )
    win1 = open_drop_zone_window(master=tk_root, config=cfg)
    win2 = open_drop_zone_window(master=tk_root, config=cfg)
    assert win1 is win2
    assert drop_zone._ACTIVE_DROP_ZONE_INSTANCE is win1
    win1.destroy()

    assert drop_zone._ACTIVE_DROP_ZONE_INSTANCE is None

    win3 = open_drop_zone_window(master=tk_root, config=cfg)
    assert win3 is not win1
    assert drop_zone._ACTIVE_DROP_ZONE_INSTANCE is win3
    win3.destroy()


def test_drop_zone_destroy_releases_owned_root(tmp_path: Path):
    """A Drop Zone window that created its own root must tear that root down."""
    try:
        probe = tk.Tk()
        probe.withdraw()
        probe.destroy()
    except tk.TclError:
        pytest.skip("Tkinter display not available")

    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )
    window = DropZoneWindow(config=cfg)
    assert window._owns_root is True
    owned_root = window.master
    original_destroy = owned_root.destroy
    with patch.object(owned_root, "destroy") as mock_destroy:
        window.destroy()
    mock_destroy.assert_called_once()
    with contextlib.suppress(tk.TclError):
        original_destroy()


@pytest.mark.parametrize(
    "error",
    [
        tk.TclError("interpreter gone"),
        RuntimeError("main thread is not in main loop"),  # its event loop has ended
    ],
)
def test_open_drop_zone_window_after_dead_instance(
    tk_root, tmp_path: Path, error: Exception
):
    """A stale singleton whose Tcl interpreter is gone must not raise; a fresh window opens."""
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )
    win = open_drop_zone_window(master=tk_root, config=cfg)
    stale = MagicMock()
    stale.winfo_exists.side_effect = error
    from scansort.ui import drop_zone as dz

    with dz._DROP_ZONE_LOCK:
        dz._ACTIVE_DROP_ZONE_INSTANCE = stale
    win_new = open_drop_zone_window(master=tk_root, config=cfg)
    assert win_new is not stale
    assert dz._ACTIVE_DROP_ZONE_INSTANCE is win_new
    win_new.destroy()
    # Restore: destroy the lingering original window so tk_root stays clean
    with contextlib.suppress(tk.TclError):
        win.destroy()


def test_drop_zone_mainloop_guard(tk_root, tmp_path: Path):
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
    )
    window = DropZoneWindow(master=tk_root, config=cfg)
    with patch("tkinter.Toplevel.mainloop") as mock_loop:
        window.mainloop()
        mock_loop.assert_called_once()
        # Redundant call while already marked running
        window._mainloop_running = True
        window.mainloop()
        assert mock_loop.call_count == 1
    window.destroy()


def test_drop_zone_does_not_shadow_tk_config_method(tk_root, tmp_path: Path):
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Documents"
    )
    window = DropZoneWindow(master=tk_root, config=cfg, pipeline=MagicMock())
    assert window.app_config is cfg
    assert callable(window.config)
    window.destroy()


def test_drop_zone_busy_guard_blocks_overlapping_runs(tk_root, tmp_path: Path):
    test_pdf = tmp_path / "doc.pdf"
    test_pdf.write_bytes(b"%PDF-1.4")
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Documents"
    )
    mock_pipeline = MagicMock()
    mock_pipeline.process_file.return_value = tmp_path / "Documents" / "doc.pdf"
    window = DropZoneWindow(master=tk_root, config=cfg, pipeline=mock_pipeline)

    window._processing = True
    with patch("scansort.ui.drop_zone._file_batch") as mock_batch:
        window.file_documents([test_pdf])
    mock_batch.assert_not_called()
    assert "already processing" in window.status_var.get().lower()
    window.destroy()


def test_drop_zone_on_filed_called_once_per_batch(tk_root, tmp_path: Path):
    files = []
    for i in range(3):
        f = tmp_path / f"doc{i}.pdf"
        f.write_bytes(b"%PDF-1.4")
        files.append(f)
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Documents"
    )
    mock_pipeline = MagicMock()
    mock_pipeline.process_file.side_effect = [
        tmp_path / "Documents" / f"doc{i}.pdf" for i in range(3)
    ]
    calls = []
    window = DropZoneWindow(
        master=tk_root,
        config=cfg,
        pipeline=mock_pipeline,
        on_filed=lambda d: calls.append(d),
    )
    _file(window, files)
    assert len(calls) == 1
    window.destroy()


def test_drop_zone_on_filed_exception_does_not_count_as_filing_error(
    tk_root, tmp_path: Path
):
    test_pdf = tmp_path / "doc.pdf"
    test_pdf.write_bytes(b"%PDF-1.4")
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Documents"
    )
    mock_pipeline = MagicMock()
    mock_pipeline.process_file.return_value = tmp_path / "Documents" / "doc.pdf"

    def _boom(_dest):
        raise RuntimeError("tray rebuild failed")

    window = DropZoneWindow(
        master=tk_root, config=cfg, pipeline=mock_pipeline, on_filed=_boom
    )
    assert "Filed 1 document(s) successfully" in _file(window, [test_pdf])
    window.destroy()


def test_drop_zone_filetypes_use_space_separated_patterns(tk_root, tmp_path: Path):
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Documents"
    )
    window = DropZoneWindow(master=tk_root, config=cfg, pipeline=MagicMock())
    captured = {}

    def _fake(**kwargs):
        captured.update(kwargs)
        return ()

    with patch("tkinter.filedialog.askopenfilenames", side_effect=_fake):
        window.browse_files()
    pattern = dict(captured["filetypes"])["Supported Documents"]
    assert ";" not in pattern
    assert "*.pdf" in pattern
    window.destroy()


def test_drop_zone_works_while_another_window_is_open(tk_root, tmp_path: Path):
    """Every ScanSort window has its own Tk root; the first one is the default."""
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Documents"
    )
    own_root = tk.Tk()
    try:
        window = DropZoneWindow(master=own_root, config=cfg, pipeline=MagicMock())
        labels, boxes = [], []
        pending = [window]
        while pending:
            widget = pending.pop()
            pending += widget.winfo_children()
            if widget.winfo_class() == "TLabel":
                labels.append(str(widget.cget("text")))
            elif widget.winfo_class() == "TCheckbutton":
                boxes.append(widget)
        assert "Ready to file documents." in labels

        for box in boxes:
            box.invoke()

        assert window.copy_var.get() is True
        assert window.topmost_var.get() is True
    finally:
        own_root.destroy()


@pytest.mark.parametrize(
    ("copy_mode", "dry_run", "link_stays"),
    [(False, False, False), (True, False, True), (False, True, True)],
)
def test_drop_zone_filing_a_link_keeps_the_original(
    tk_root, tmp_path: Path, copy_mode, dry_run, link_stays
):
    original = tmp_path / "Work" / "contract.pdf"
    original.parent.mkdir()
    original.write_bytes(b"%PDF-1.4")
    link = tmp_path / "contract.pdf"
    try:
        link.symlink_to(original)
    except OSError:
        pytest.skip("symbolic links are not permitted here")
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Documents",
        dry_run=dry_run,
    )
    mock_pipeline = MagicMock(config=cfg)
    mock_pipeline.process_file.return_value = tmp_path / "Documents" / "contract.pdf"

    window = DropZoneWindow(master=tk_root, config=cfg, pipeline=mock_pipeline)
    _file(window, [link], copy_mode=copy_mode)
    window.destroy()

    mock_pipeline.process_file.assert_called_once_with(
        original.resolve(), preserve_source=True
    )
    assert link.is_symlink() is link_stays


def test_drop_zone_status_names_what_was_not_filed(tk_root, tmp_path: Path):
    """Only documents that reached their folder may be reported as filed."""
    docs = tmp_path / "Documents"
    destinations = [
        docs / "Bills" / "a.pdf",
        docs / "_Review_Needed" / "b.pdf",
        docs / "_Review_Needed" / "Duplicates" / "c.pdf",
    ]
    files = [tmp_path / d.name for d in destinations]
    for f in files:
        f.write_bytes(b"%PDF-1.4")
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=docs)
    pipeline = MagicMock(config=cfg)
    window = DropZoneWindow(master=tk_root, config=cfg, pipeline=pipeline)

    pipeline.process_file.side_effect = destinations
    assert _file(window, files) == (
        "Filed 1 document(s). 1 sent to review. 1 set aside as duplicate."
    )

    # Dry run counts by the setting of the pipeline, which Settings can change.
    pipeline.config = cfg.model_copy(update={"dry_run": True})
    pipeline.process_file.side_effect = [destinations[0], None]
    assert _file(window, files[:2]) == (
        "Filed 0 document(s) with 1 error(s). 1 simulated, not moved."
    )
    window.destroy()


def test_drop_zone_reports_a_document_by_the_settings_it_was_filed_with(
    tk_root, tmp_path: Path
):
    """Settings can be saved while a document is being filed."""
    original = tmp_path / "Work" / "contract.pdf"
    original.parent.mkdir()
    original.write_bytes(b"%PDF-1.4")
    link = tmp_path / "contract.pdf"
    try:
        link.symlink_to(original)
    except OSError:
        pytest.skip("symbolic links are not permitted here")
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs", dry_run=True
    )
    pipeline = MagicMock(config=cfg)

    def _simulate(path, **kwargs):
        pipeline.config = cfg.model_copy(update={"dry_run": False})
        return cfg.documents_root / path.name

    pipeline.process_file.side_effect = _simulate
    window = DropZoneWindow(master=tk_root, config=cfg, pipeline=pipeline)
    text = _file(window, [link])

    assert text == "Filed 0 document(s). 1 simulated, not moved."
    assert link.is_symlink()
    window.destroy()


@pytest.mark.parametrize("layout", ["{0}\n{1}", '"{0}"\r\n"{1}"\r\n', "\n {0} \n\n{1}"])
def test_drop_zone_pastes_several_paths(tk_root, tmp_path: Path, layout: str):
    files = [tmp_path / "first scan.pdf", tmp_path / "second.pdf"]
    for f in files:
        f.write_bytes(b"%PDF-1.4")
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    window = DropZoneWindow(master=tk_root, config=cfg, pipeline=MagicMock())

    with (
        patch.object(window, "clipboard_get", return_value=layout.format(*files)),
        patch.object(window, "file_documents") as mock_file,
    ):
        window.paste_from_clipboard()
    mock_file.assert_called_once_with(files)
    window.destroy()


@pytest.mark.parametrize("text", ["", "  \n ", '""', "{folder}", "{file}\nand more"])
def test_drop_zone_files_nothing_for_other_clipboard_text(
    tk_root, tmp_path: Path, text: str
):
    test_pdf = tmp_path / "scan.pdf"
    test_pdf.write_bytes(b"%PDF-1.4")
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    window = DropZoneWindow(master=tk_root, config=cfg, pipeline=MagicMock())

    clipboard = text.format(folder=tmp_path, file=test_pdf)
    with (
        patch.object(window, "clipboard_get", return_value=clipboard),
        patch.object(window, "file_documents") as mock_file,
    ):
        window.paste_from_clipboard()
    mock_file.assert_not_called()
    assert "Clipboard path not found" in window.status_var.get()
    window.destroy()


def test_drop_zone_file_picker_finds_upper_case_names_on_linux(monkeypatch):
    """Tk's own dialog compares names exactly; scanners often write ``.PDF``."""
    monkeypatch.setattr("sys.platform", "linux")
    module = runpy.run_path(drop_zone.__file__)
    assert {"*.pdf", "*.PDF"} <= set(module["_SUPPORTED_FILETYPE_PATTERN"].split())


def test_drop_zone_without_an_api_key_moves_nothing(tk_root, tmp_path: Path):
    test_pdf = tmp_path / "scan.pdf"
    test_pdf.write_bytes(b"%PDF-1.4")
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    pipeline = MagicMock(config=cfg)
    window = DropZoneWindow(master=tk_root, config=cfg, pipeline=pipeline)

    with (
        patch("scansort.ui.drop_zone.get_api_key", return_value=None),
        patch("scansort.ui.drop_zone._file_batch") as mock_batch,
    ):
        window.file_documents([test_pdf])
    assert "No Gemini API key is set" in window.status_var.get()
    # Neither this batch nor the next one may be left marked as running.
    assert drop_zone._BATCH_LOCK.locked() is False
    mock_batch.assert_not_called()
    window.destroy()


def test_drop_zone_stays_usable_when_a_batch_cannot_start(tk_root, tmp_path: Path):
    test_pdf = tmp_path / "scan.pdf"
    test_pdf.write_bytes(b"%PDF-1.4")
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    window = DropZoneWindow(master=tk_root, config=cfg, pipeline=MagicMock(config=cfg))

    with (
        patch("scansort.ui.drop_zone.get_api_key", return_value="key"),
        patch.object(
            drop_zone.threading.Thread, "start", side_effect=RuntimeError("no thread")
        ),
        pytest.raises(RuntimeError),
    ):
        window.file_documents([test_pdf])
    assert drop_zone._BATCH_LOCK.locked() is False
    assert window._processing is False
    window.destroy()


def test_drop_zone_closed_during_file_selection_does_not_block_later_batches(
    tk_root, tmp_path: Path
):
    """Reading the box of a window that is gone fails; the next window must work."""
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    window = DropZoneWindow(master=tk_root, config=cfg, pipeline=MagicMock(config=cfg))

    with (
        patch("scansort.ui.drop_zone.get_api_key", return_value="key"),
        patch.object(window.copy_var, "get", side_effect=tk.TclError("destroyed")),
        pytest.raises(tk.TclError),
    ):
        window.file_documents([tmp_path / "scan.pdf"])
    locked = drop_zone._BATCH_LOCK.locked()
    if locked:  # do not pass the failure on to the other tests
        drop_zone._BATCH_LOCK.release()
    assert locked is False
    window.destroy()


def test_reopened_drop_zone_does_not_file_the_same_documents_twice(
    tk_root, tmp_path: Path
):
    """Closing the window does not stop its batch."""
    test_pdf = tmp_path / "scan.pdf"
    test_pdf.write_bytes(b"%PDF-1.4")
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    pipeline = MagicMock(config=cfg)
    started, go_on = threading.Event(), threading.Event()

    def _slow_filing(path, **kwargs):
        started.set()
        go_on.wait(timeout=5)
        return cfg.documents_root / path.name

    pipeline.process_file.side_effect = _slow_filing
    with (
        patch("scansort.ui.drop_zone.get_api_key", return_value="key"),
        patch("scansort.ui.drop_zone.show_toast"),
        patch.object(DropZoneWindow, "after"),  # no event loop runs in this test
    ):
        try:
            first = open_drop_zone_window(tk_root, cfg, pipeline)
            first.file_documents([test_pdf])
            assert started.wait(timeout=5)
            first.destroy()

            second = open_drop_zone_window(tk_root, cfg, pipeline)
            assert second is not first
            assert "Still filing the previous batch" in second.status_var.get()
            second.file_documents([test_pdf])
            assert "Already processing" in second.status_var.get()
            pipeline.process_file.assert_called_once()
        finally:
            go_on.set()

        # The end of the batch makes way for the next one.
        assert drop_zone._BATCH_LOCK.acquire(timeout=5)
        drop_zone._BATCH_LOCK.release()
        second.destroy()
        third = open_drop_zone_window(tk_root, cfg, pipeline)
        assert third.status_var.get() == "Ready to file documents."
        third.destroy()


class _Batch:
    """Windows whose batches file one document, which takes until ``go_on`` is set."""

    def __init__(self, root: tk.Tk, tmp_path: Path) -> None:
        self.root = root
        self.scan = tmp_path / "scan.pdf"
        self.scan.write_bytes(b"%PDF-1.4")
        docs = tmp_path / "Docs"
        self.config = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=docs)
        self.started = started = threading.Event()
        self.go_on = go_on = threading.Event()

        # Not a mock, which would keep the callers in memory.
        def _slow_filing(path: Path, **_kwargs) -> Path:
            started.set()
            go_on.wait(5)
            return docs / path.name

        self.pipeline = MagicMock(config=self.config, process_file=_slow_filing)

    def open(self) -> DropZoneWindow:
        window = open_drop_zone_window(self.root, self.config, self.pipeline)
        window.withdraw()
        return window

    def start(self) -> DropZoneWindow:
        window = self.open()
        window.file_documents([self.scan])
        assert self.started.wait(5)
        return window

    def end(self) -> None:
        self.go_on.set()
        for thread in threading.enumerate():
            if "(_worker)" in thread.name:
                thread.join(5)
        assert not drop_zone._BATCH_LOCK.locked()


@pytest.fixture
def batch(tk_root, tmp_path: Path):
    gc.collect()  # here, not on the batch thread: closed windows of other tests
    batch = _Batch(tk_root, tmp_path)
    with (
        patch("scansort.ui.drop_zone.get_api_key", return_value="key"),
        patch("scansort.ui.drop_zone.show_toast") as batch.toast,
    ):
        yield batch
        batch.end()


def _wait_for_status(window: DropZoneWindow, text: str) -> None:
    deadline = time.monotonic() + 5
    while window.status_var.get() != text and time.monotonic() < deadline:
        window.update()
        time.sleep(0.01)
    assert window.status_var.get() == text


def test_batch_thread_never_calls_tk(batch):
    """Such a call never returns when Settings closes the window meanwhile."""
    callers = []
    with patch.object(
        DropZoneWindow,
        "after",
        side_effect=lambda *args: callers.append(threading.current_thread()),
    ):
        window = batch.start()
        batch.end()
    assert set(callers) == {threading.current_thread()}
    window.destroy()


def test_window_shows_and_announces_the_end_of_its_batch(batch):
    window = batch.start()
    assert window.status_var.get() == "Processing 1 document(s)..."
    window.file_documents([batch.scan])
    assert "Already processing" in window.status_var.get()

    batch.end()

    with patch.object(window.progress, "stop") as mock_stop:
        _wait_for_status(window, "Filed 1 document(s) successfully.")
    mock_stop.assert_called_once()
    batch.toast.assert_called_once_with(
        "ScanSort Drop Zone", "Filed 1 document(s) successfully."
    )
    batch.go_on.clear()
    window.file_documents([batch.scan])
    assert window.status_var.get() == "Processing 1 document(s)..."
    window.destroy()


def test_reopened_window_shows_the_end_of_the_batch(batch):
    batch.start().destroy()
    second = batch.open()
    assert "Still filing" in second.status_var.get()

    batch.go_on.set()

    _wait_for_status(second, "Filed 1 document(s) successfully.")
    second.destroy()


def test_window_closed_during_a_batch_causes_no_background_error(tk_root, batch):
    """Tk shows such an error in a dialog of its own when Settings stays open."""
    errors = []
    tk_root.tk.createcommand("bgerror", lambda *args: errors.append(args))
    batch.start().destroy()
    batch.open().destroy()

    tk_root.after(300, tk_root.quit)  # longer than the window waits between looks
    tk_root.mainloop()

    assert errors == []


def test_window_closed_during_its_batch_is_freed_at_once(batch):
    """Later its Tk variables would be freed on another thread, a second each."""
    window = batch.start()
    freed = weakref.ref(window)

    window.destroy()
    del window
    gc.collect()

    assert drop_zone._BATCH_LOCK.locked()
    assert freed() is None


def test_batch_that_breaks_off_is_reported_and_makes_way(batch, caplog):
    broken = RuntimeError("unexpected")
    with patch("scansort.ui.drop_zone._file_batch", side_effect=broken):
        window = batch.open()
        window.file_documents([batch.scan])
        _wait_for_status(
            window, "The batch was interrupted. Details are in scansort.log."
        )
    assert "unexpected" in caplog.text
    window.destroy()
