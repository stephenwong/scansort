"""Unit tests for scansort.ui.tray module."""

import gc
import queue
import runpy
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scansort import __version__
from scansort.classification.taxonomy import (
    FolderMapper,
    run_rescan,
    scan_documents_folders,
)
from scansort.core.config import AppConfig
from scansort.pipeline.undo import UndoResult
from scansort.pipeline.watcher import DropFolderWatcher
from scansort.ui import tray
from scansort.ui.tray import SystemTrayApp
from scansort.updater.feed import (
    WINDOWS_ASSET_PREFIX,
    WINDOWS_ASSET_SUFFIX,
    ReleaseInfo,
    UpdateError,
    parse_version,
)

_current_v = parse_version(__version__) or (1, 0, 0)
NEXT_VERSION = f"{_current_v[0] + 1}.0.0"
NEXT_TAG = f"v{NEXT_VERSION}"
NEXT_ZIP = f"{WINDOWS_ASSET_PREFIX}{NEXT_TAG}{WINDOWS_ASSET_SUFFIX}"


def _create_app(tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Documents"
    inbox.mkdir()
    docs.mkdir()
    (docs / "Receipts" / "2026").mkdir(parents=True)

    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    mock_watcher = MagicMock()
    mock_watcher.is_paused.return_value = False
    mock_pipeline = MagicMock()
    mock_pipeline.config = cfg
    mock_pipeline.folder_mapper = MagicMock(wraps=FolderMapper(docs))
    stop_event = threading.Event()

    app = SystemTrayApp(
        config=cfg,
        watcher=mock_watcher,
        pipeline=mock_pipeline,
        stop_event=stop_event,
    )
    return app, cfg, mock_watcher, mock_pipeline, stop_event


def test_tray_app_initialization(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)
    assert app.config == cfg
    assert app.watcher is mock_watcher
    assert app.pipeline is mock_pipeline
    assert app.icon is not None
    assert app.icon.title == "ScanSort"


def test_tray_app_toggle_pause(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)

    with patch("scansort.ui.tray.show_toast") as mock_toast:
        # Pause
        app.toggle_pause()
        mock_watcher.pause.assert_called_once()
        mock_toast.assert_called_with("ScanSort", "Monitoring paused.")

        # Resume
        mock_watcher.is_paused.return_value = True
        app.toggle_pause()
        mock_watcher.resume.assert_called_once()
        mock_toast.assert_called_with("ScanSort", "Monitoring resumed.")


def test_tray_app_undo_action(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)

    with (
        patch(
            "scansort.ui.tray.run_undo",
            return_value=UndoResult(True, "Restored scan.pdf", Path("/inbox/scan.pdf")),
        ) as mock_undo,
        patch("scansort.ui.tray.show_toast") as mock_toast,
    ):
        app.undo_last(async_task=False)
        mock_undo.assert_called_once_with(cfg)
        mock_toast.assert_called_with("ScanSort Undo", "Restored scan.pdf")


def test_undo_updates_the_counts_in_the_menu(tmp_path: Path):
    app, cfg, *_ = _create_app(tmp_path)
    review_folder = cfg.documents_root / cfg.fallback_folder
    assert "Review Documents..." in _menu_texts(app.icon.menu)

    def _undo(_config) -> UndoResult:
        review_folder.mkdir()
        (review_folder / "scan.pdf").write_bytes(b"%PDF-1.4")
        return UndoResult(True, "Restored scan.pdf", review_folder / "scan.pdf")

    with (
        patch("scansort.ui.tray.run_undo", side_effect=_undo),
        patch("scansort.ui.tray.show_toast"),
    ):
        app.undo_last(async_task=False)
    assert "Review Needed (1)..." in _menu_texts(app.icon.menu)


def test_tray_app_rescan_action(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)
    mock_pipeline.folder_mapper.refresh.return_value = [
        "Receipts",
        "Receipts/2026",
    ]

    with (
        patch("scansort.ui.tray.run_rescan") as mock_rescan,
        patch("scansort.ui.tray.show_toast") as mock_toast,
    ):
        app.rescan_taxonomy(async_task=False)
        # With a pipeline mapper available, refresh once rather than rescanning.
        mock_rescan.assert_not_called()
        mock_pipeline.folder_mapper.refresh.assert_called_once()
        mock_toast.assert_called_with(
            "ScanSort Taxonomy", "Discovered 2 destination folders under Documents."
        )


def test_rescan_reports_an_unreachable_documents_folder(tmp_path: Path):
    app, cfg, *_ = _create_app(tmp_path)
    cfg.documents_root.rename(tmp_path / "away")
    with patch("scansort.ui.tray.show_toast") as mock_toast:
        app.rescan_taxonomy(async_task=False)
    mock_toast.assert_called_once_with(
        "ScanSort Taxonomy",
        f"Documents folder not found: {cfg.documents_root}. Is the drive connected?",
    )


def test_tray_app_open_folders(tmp_path: Path):

    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)
    app_dir = tmp_path / "app_dir"
    app_dir.mkdir(parents=True, exist_ok=True)

    with (
        patch("scansort.ui.tray.get_default_app_dir", return_value=app_dir),
        patch("scansort.ui.tray.open_in_file_manager") as mock_open,
    ):
        app.open_drop_folder()
        mock_open.assert_called_once_with(cfg.watch_folder)

        mock_open.reset_mock()
        app.open_docs_folder()
        mock_open.assert_called_once_with(cfg.documents_root)

        mock_open.reset_mock()
        app.open_log_folder()
        mock_open.assert_called_once_with(app_dir)

        mock_open.reset_mock()
        app.view_scan_history()
        mock_open.assert_called_once_with(app_dir)


@pytest.fixture
def app_dir(tmp_path: Path, monkeypatch) -> Path:
    folder = tmp_path / "app_dir"
    folder.mkdir()
    monkeypatch.setattr("scansort.ui.tray.get_default_app_dir", lambda: folder)
    return folder


def test_view_scan_history_opens_a_copy(tmp_path: Path, app_dir: Path, monkeypatch):
    """Excel locks the file it shows, so the live history must not be that file."""
    app, *_ = _create_app(tmp_path)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    content = "Timestamp,New Filename\r\n1,Caf\xe9.pdf\r\n".encode()
    (app_dir / "history.csv").write_bytes(content)

    with patch("scansort.ui.tray.open_in_file_manager") as mock_open:
        app.view_scan_history()
        app.view_scan_history()

    first, second = (call.args[0] for call in mock_open.call_args_list)
    assert first != second  # Excel refuses two workbooks with the same name
    for copy in (first, second):
        assert copy.parent != app_dir
        assert copy.suffix == ".csv"
        assert copy.read_bytes() == content


def test_view_scan_history_opens_the_folder_if_no_copy_is_possible(
    tmp_path: Path, app_dir: Path, monkeypatch
):
    app, *_ = _create_app(tmp_path)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "missing"))
    (app_dir / "history.csv").write_text("Timestamp\r\n", encoding="utf-8")
    with patch("scansort.ui.tray.open_in_file_manager") as mock_open:
        app.view_scan_history()
    mock_open.assert_called_once_with(app_dir)


def test_folder_that_cannot_be_opened_is_reported(tmp_path: Path, app_dir: Path):
    app, cfg, *_ = _create_app(tmp_path)
    receipts = next(
        item.submenu
        for item in app._build_taxonomy_submenus().items
        if item.text == "Receipts"
    )
    clicks = {
        cfg.watch_folder: app.open_drop_folder,
        cfg.documents_root: app.open_docs_folder,
        app_dir: app.open_log_folder,
        cfg.documents_root / "Receipts": lambda: receipts.items[0](app.icon),
        cfg.documents_root / "Receipts" / "2026": lambda: receipts.items[-1](app.icon),
    }
    for folder, click in clicks.items():
        with (
            patch("scansort.ui.tray.open_in_file_manager", return_value=False),
            patch("scansort.ui.tray.show_toast") as mock_toast,
        ):
            click()
        mock_toast.assert_called_once()
        assert f"Could not open {folder}." in mock_toast.call_args.args[1]


@pytest.mark.parametrize(
    ("platform", "shown"), [("win32", "Tax && Super"), ("linux", "Tax & Super")]
)
def test_ampersand_in_a_folder_name_stays_visible(
    tmp_path: Path, monkeypatch, platform: str, shown: str
):
    """Windows takes a single one in a menu text as a keyboard marker."""
    app, cfg, *_ = _create_app(tmp_path)
    folder = cfg.documents_root / "Tax & Super"
    (folder / "R&D").mkdir(parents=True)
    app.pipeline.folder_mapper.refresh()
    monkeypatch.setattr("scansort.ui.tray.sys.platform", platform)

    entry = next(i for i in app._build_taxonomy_submenus().items if "Tax" in i.text)

    texts = [item.text for item in entry.submenu.items]
    assert entry.text == shown
    assert texts[0] == f"Open '{shown}' folder"
    assert texts[-1] == ("R&&D" if platform == "win32" else "R&D")
    with patch("scansort.ui.tray.open_in_file_manager") as mock_open:
        entry.submenu.items[-1](app.icon)
    mock_open.assert_called_once_with(folder / "R&D")


@pytest.mark.parametrize(
    ("entry", "opener", "message"),
    [
        ("undo_last", "scansort.pipeline.undo.run_undo", "Undo failed"),
        (
            "open_settings",
            "scansort.ui.settings.open_settings_dialog",
            "Could not open Settings",
        ),
        (
            "open_taxonomy_doctor",
            "scansort.ui.settings.open_settings_dialog",
            "Could not run Taxonomy Doctor",
        ),
        (
            "open_review",
            "scansort.ui.review.open_review_dialog",
            "Could not open Review",
        ),
        (
            "open_memory",
            "scansort.ui.memory.open_memory_dialog",
            "Could not open Filing Memory",
        ),
        (
            "open_drop_zone",
            "scansort.ui.drop_zone.open_drop_zone_window",
            "Could not open Drop Zone",
        ),
        ("file_documents_dialog", "tkinter.Tk", "Could not open file picker"),
    ],
)
def test_command_that_fails_tells_the_user_why(
    tmp_path: Path, caplog, entry: str, opener: str, message: str
):
    app, *_ = _create_app(tmp_path)
    with (
        patch(opener, side_effect=OSError("disk is offline")) as mock_open,
        patch("scansort.ui.tray.get_api_key", return_value="key"),
        patch("scansort.ui.tray.show_toast") as mock_toast,
    ):
        getattr(app, entry)(async_task=False)
    mock_open.assert_called_once()
    mock_toast.assert_called_once()
    assert mock_toast.call_args.args[1] == f"{message}: disk is offline"
    assert "Traceback" in caplog.text


def test_window_that_crashes_is_logged_and_the_menu_still_updated(
    tmp_path: Path, caplog
):
    app, cfg, *_ = _create_app(tmp_path)
    review_folder = cfg.documents_root / cfg.fallback_folder

    def _crash() -> None:
        review_folder.mkdir()
        (review_folder / "scan.pdf").write_bytes(b"%PDF-1.4")
        raise RuntimeError("main loop broke")

    window = MagicMock(_owns_root=True, _mainloop_running=False)
    window.mainloop.side_effect = _crash
    with patch("scansort.ui.review.open_review_dialog", return_value=window):
        app.open_review(async_task=False)

    assert "main loop broke" in caplog.text
    assert "Review Needed (1)..." in _menu_texts(app.icon.menu)


def test_rescan_without_a_pipeline_finds_a_new_folder(tmp_path: Path):
    _, cfg, *_ = _create_app(tmp_path)
    app = SystemTrayApp(config=cfg)
    (cfg.documents_root / "Pets").mkdir()
    assert "Pets" not in _menu_texts(app.icon.menu)

    with patch("scansort.ui.tray.show_toast") as mock_toast:
        app.rescan_taxonomy(async_task=False)

    assert "Pets" in _menu_texts(app.icon.menu)
    mock_toast.assert_called_once_with(
        "ScanSort Taxonomy", "Discovered 3 destination folders under Documents."
    )


def test_document_filed_in_the_drop_zone_updates_the_menu(tmp_path: Path):
    app, cfg, *_ = _create_app(tmp_path)
    with patch(
        "scansort.ui.drop_zone.open_drop_zone_window",
        return_value=MagicMock(_owns_root=False),
    ) as mock_open:
        app.open_drop_zone(async_task=False)
    assert "Review Documents..." in _menu_texts(app.icon.menu)

    parked = cfg.documents_root / cfg.fallback_folder / "scan.pdf"
    parked.parent.mkdir()
    parked.write_bytes(b"%PDF-1.4")
    mock_open.call_args.kwargs["on_filed"](parked)

    assert "Review Needed (1)..." in _menu_texts(app.icon.menu)


def test_tray_app_check_updates(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)

    fake_release = ReleaseInfo(
        version=NEXT_VERSION,
        tag_name=NEXT_TAG,
        asset_name=NEXT_ZIP,
        download_url="https://example.com",
        size_bytes=1000,
        sha256=None,
        published_at=None,
    )

    with (
        patch("scansort.ui.tray.check_for_updates", return_value=(fake_release, None)),
        patch("scansort.ui.tray.show_toast") as mock_toast,
    ):
        app.check_updates(async_task=False)
        mock_toast.assert_called_with(
            "ScanSort Update Available",
            f"Version {NEXT_VERSION} is available to download.",
        )


def test_tray_app_hot_reload_on_settings_applied(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)

    new_inbox = tmp_path / "NewInbox"
    new_inbox.mkdir()
    new_cfg = AppConfig(watch_folder=new_inbox, documents_root=cfg.documents_root)

    # The new settings reach a Review window that is open.
    with patch("scansort.ui.review.apply_settings_to_open_review") as mock_review:
        threads: queue.Queue = queue.Queue()
        mock_review.side_effect = lambda _config: threads.put(
            threading.current_thread()
        )
        app.on_settings_applied(new_cfg)
        # Settings must not wait for that window, which can be filing a document.
        assert threads.get(timeout=5) is not threading.current_thread()
    mock_review.assert_called_once_with(new_cfg)
    assert app.config == new_cfg
    mock_watcher.switch_folder.assert_called_once_with(new_inbox)
    assert mock_pipeline.config == new_cfg
    mock_pipeline.update_config.assert_called_once_with(new_cfg)


def test_click_does_not_wait_while_new_settings_are_applied(tmp_path: Path):
    """Listing the folders of a network drive can take long."""
    app, cfg, _, mock_pipeline, _ = _create_app(tmp_path)
    clicks_wait: list[bool] = []
    mock_pipeline.update_config.side_effect = lambda _config: clicks_wait.append(
        app._lock.locked()
    )
    with patch.object(app, "_build_menu") as mock_build:
        app.on_settings_applied(cfg.model_copy(update={"ocr_enabled": True}))
    assert clicks_wait == [False]
    # Nor does the window wait for the menu, which follows when it has closed.
    mock_build.assert_not_called()


def test_previewed_scans_are_queued_when_dry_run_is_switched_off(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, _ = _create_app(tmp_path)
    file_queue: queue.Queue = queue.Queue()
    app.watcher = DropFolderWatcher(
        watch_folder=cfg.watch_folder, file_queue=file_queue
    )
    scan = cfg.watch_folder / "scan.pdf"
    scan.write_bytes(b"%PDF-1.4")
    dry_runs_at_put: list[bool] = []
    menu_blocked_at_put: list[bool] = []
    real_put = file_queue.put
    file_queue.put = lambda item: (
        dry_runs_at_put.append(mock_pipeline.config.dry_run),
        menu_blocked_at_put.append(app._lock.locked()),
        real_put(item),
    )

    def _apply(**changes) -> list[Path]:
        app.on_settings_applied(app.config.model_copy(update=changes))
        return [file_queue.get_nowait() for _ in range(file_queue.qsize())]

    app.watcher._sweep_preexisting_files(cfg.watch_folder)
    assert file_queue.get_nowait() == scan
    assert _apply(dry_run=True) == []
    assert _apply(ocr_enabled=True) == []
    assert _apply(dry_run=False) == [scan]
    assert _apply(ocr_enabled=False) == []
    # The worker must not meet the scan again with the old setting.
    assert dry_runs_at_put[-1] is False
    assert menu_blocked_at_put[-1] is False  # the sweep of a share can be slow


def test_tray_app_exit(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)
    mock_icon = MagicMock()
    app.icon = mock_icon

    app.exit_app()
    assert stop_event.is_set()
    mock_watcher.stop.assert_called_once()
    mock_icon.stop.assert_called_once()


def test_tray_exit_stops_watcher_before_signalling_worker(tmp_path: Path):
    """The watcher must be stopped first so it cannot enqueue after shutdown starts."""
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)
    app.icon = MagicMock()

    observed = {}
    mock_watcher.stop.side_effect = lambda: observed.setdefault(
        "stop_before_signal", not stop_event.is_set()
    )

    app.exit_app()
    assert observed["stop_before_signal"] is True


def test_tray_app_check_updates_no_update_and_error(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)

    # No update available
    with (
        patch("scansort.ui.tray.check_for_updates", return_value=(None, None)),
        patch("scansort.ui.tray.show_toast") as mock_toast,
    ):
        app.check_updates(async_task=False)
        mock_toast.assert_called_with(
            "ScanSort Update", "ScanSort is up to date. No updates available."
        )

    # Error checking for updates
    with (
        patch(
            "scansort.ui.tray.check_for_updates",
            return_value=(None, "GitHub unreachable"),
        ),
        patch("scansort.ui.tray.show_toast") as mock_toast,
    ):
        app.check_updates(async_task=False)
        mock_toast.assert_called_with(
            "ScanSort Update", "Update check failed: GitHub unreachable"
        )


def test_failed_update_check_is_named_once(tmp_path: Path):
    app, *_ = _create_app(tmp_path)
    error = UpdateError("Update check failed: offline")
    with (
        patch("scansort.updater.feed.fetch_latest_release", side_effect=error),
        patch("scansort.ui.tray.show_toast") as mock_toast,
    ):
        app.check_updates(async_task=False)
    mock_toast.assert_called_once_with(
        "ScanSort Update", "Update check failed: offline"
    )


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_tray_app_start_stop(tmp_path: Path, monkeypatch, platform: str):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)
    mock_icon = MagicMock()
    app.icon = mock_icon
    monkeypatch.setattr("scansort.ui.tray.sys.platform", platform)
    runners: queue.Queue = queue.Queue()
    mock_icon.run.side_effect = lambda: runners.put(threading.current_thread())

    app.start()
    if platform == "linux":
        # run_detached() would leave a thread behind that outlives Ctrl+C.
        runner = runners.get(timeout=5)
        assert runner is not threading.current_thread()
        assert runner.daemon
        mock_icon.run_detached.assert_not_called()
    else:
        mock_icon.run_detached.assert_called_once()
        mock_icon.run.assert_not_called()

    app.stop()
    mock_icon.stop.assert_called_once()


@pytest.mark.parametrize("has_menu", [False, True])
def test_tray_without_a_menu_names_the_commands(tmp_path: Path, caplog, has_menu: bool):
    app, *_ = _create_app(tmp_path)
    app.icon = MagicMock(HAS_MENU=has_menu)
    app.start()
    if has_menu:
        assert not caplog.records
    else:
        assert "scansort config" in caplog.text


def test_closed_window_is_freed_on_its_own_thread(tmp_path: Path):
    """Elsewhere each of its Tk variables waits a second for the ended main loop."""
    app, *_ = _create_app(tmp_path)
    freed_on: list[int] = []

    class _Window:
        def __init__(self) -> None:
            self.itself = self

        def __del__(self) -> None:
            freed_on.append(threading.get_ident())

    window_threads: list[int] = []

    def _task() -> None:
        window_threads.append(threading.get_ident())
        _Window()

    app._offload(_task, True).join(10)
    gc.collect()
    assert freed_on == window_threads


def test_tray_app_empty_taxonomy_submenus(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)

    mock_pipeline.folder_mapper.get_taxonomy.return_value = []
    menu = app._build_taxonomy_submenus()
    assert [i.text for i in menu.items] == ["No destination folders discovered"]


def test_tray_app_open_settings(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)

    with patch("scansort.ui.tray.open_settings_dialog") as mock_dialog:
        app.open_settings(async_task=False)
        mock_dialog.assert_called_once()
        # Exit waits only for the documents of this pipeline, and saved settings
        # reach only its batches.
        assert mock_dialog.call_args.kwargs["pipeline"] is mock_pipeline

    with patch("scansort.ui.tray.open_settings_dialog") as mock_doctor_dialog:
        app.open_taxonomy_doctor(async_task=False)
        assert mock_doctor_dialog.call_args.kwargs.get("doctor") is True
        assert mock_doctor_dialog.call_args.kwargs["pipeline"] is mock_pipeline


def test_tray_menu_contains_taxonomy_doctor(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)
    menu_texts = [getattr(item, "text", "") for item in app._build_menu().items]
    assert "Taxonomy Doctor..." in menu_texts


def test_tray_app_is_paused_none():
    cfg = AppConfig()
    app = SystemTrayApp(config=cfg, watcher=None)
    assert app.is_paused() is False


def test_tray_app_open_review(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)

    mock_dialog = MagicMock()
    mock_dialog._owns_root = True
    mock_dialog._mainloop_running = False

    with patch(
        "scansort.ui.tray.open_review_dialog", return_value=mock_dialog
    ) as mock_open:
        app.open_review(async_task=False)
        mock_open.assert_called_once()
        mock_dialog.mainloop.assert_called_once()


def test_tray_app_menu_shows_review_count(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)

    with patch(
        "scansort.ui.tray.get_review_queue", return_value=[MagicMock(), MagicMock()]
    ):
        menu = app._build_menu()
        review_item = [
            item
            for item in menu.items
            if "Review Needed (2)" in getattr(item, "text", "")
        ]
        assert len(review_item) == 1


def test_tray_app_menu_shows_version_in_status_item(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)

    menu = app._build_menu()
    status_item = menu.items[0]
    assert status_item.text.startswith(f"ScanSort {__version__}: Monitoring Active")

    mock_watcher.is_paused.return_value = True
    menu_paused = app._build_menu()
    status_item_paused = menu_paused.items[0]
    assert status_item_paused.text.startswith(
        f"ScanSort {__version__}: Monitoring Paused"
    )


def test_tray_menu_shows_memory_count(tmp_path: Path):
    app, cfg, *_ = _create_app(tmp_path)
    with (
        patch("scansort.ui.tray.get_default_app_dir", return_value=tmp_path),
        patch("scansort.classification.memory.MemoryStore.count", return_value=412),
    ):
        menu = app._build_menu()
    assert "Memory: 412" in menu.items[0].text


def test_tray_menu_shows_memory_off_when_disabled(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)
    app.config = AppConfig(
        watch_folder=cfg.watch_folder,
        documents_root=cfg.documents_root,
        rag_memory_enabled=False,
    )
    menu = app._build_menu()
    assert "Memory: off" in menu.items[0].text


def test_tray_menu_survives_memory_failure(tmp_path: Path):
    app, cfg, *_ = _create_app(tmp_path)
    with patch(
        "scansort.ui.tray.get_default_app_dir", side_effect=RuntimeError("boom")
    ):
        menu = app._build_menu()
    assert menu.items[0].text.startswith(f"ScanSort {__version__}: Monitoring")


def test_tray_app_menu_contains_file_and_drop_zone(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)
    menu = app._build_menu()
    menu_texts = [getattr(item, "text", "") for item in menu.items]
    assert "File Document(s)..." in menu_texts
    assert "Drop Zone..." in menu_texts


def test_tray_app_file_documents_dialog(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)
    test_pdf = tmp_path / "test.pdf"
    test_pdf.write_bytes(b"%PDF-1.4")
    mock_pipeline.process_file.return_value = tmp_path / "Documents" / "test.pdf"

    with (
        patch("tkinter.filedialog.askopenfilenames", return_value=[str(test_pdf)]),
        patch("tkinter.Tk"),
        patch("scansort.ui.tray.get_api_key", return_value="key"),
        patch("scansort.ui.tray.show_toast") as mock_toast,
    ):
        app.file_documents_dialog(async_task=False)
        mock_pipeline.process_file.assert_called_once_with(
            test_pdf.resolve(), preserve_source=False
        )
        assert mock_toast.call_count >= 1

    # Empty selection test
    with (
        patch("tkinter.filedialog.askopenfilenames", return_value=[]) as mock_pick,
        patch("tkinter.Tk"),
        patch("scansort.ui.tray.get_api_key", return_value="key"),
    ):
        mock_pipeline.reset_mock()
        app.file_documents_dialog(async_task=False)
        mock_pick.assert_called_once()
        mock_pipeline.process_file.assert_not_called()


def test_tray_app_file_documents_dialog_leaves_unsupported_files(tmp_path: Path):
    app, cfg, _, mock_pipeline, _ = _create_app(tmp_path)
    thesis, bill = tmp_path / "thesis.docx", tmp_path / "bill.PDF"
    for path in (thesis, bill):
        path.write_bytes(b"content")
    mock_pipeline.process_file.return_value = cfg.documents_root / "bill.pdf"

    with (
        patch(
            "tkinter.filedialog.askopenfilenames", return_value=[str(thesis), str(bill)]
        ),
        patch("tkinter.Tk"),
        patch("scansort.ui.tray.get_api_key", return_value="key"),
        patch("scansort.ui.tray.show_toast") as mock_toast,
    ):
        app.file_documents_dialog(async_task=False)

    mock_pipeline.process_file.assert_called_once_with(bill, preserve_source=False)
    assert thesis.is_file()
    mock_toast.assert_called_with(
        "ScanSort", "Filed 1 of 2 document(s). 1 unsupported file(s) left in place."
    )


def test_tray_app_file_documents_dialog_with_a_link_keeps_the_original(
    tmp_path: Path,
):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)
    original = tmp_path / "Work" / "contract.pdf"
    original.parent.mkdir()
    original.write_bytes(b"%PDF-1.4")
    link = tmp_path / "contract.pdf"
    try:
        link.symlink_to(original)
    except OSError:
        pytest.skip("symbolic links are not permitted here")
    mock_pipeline.process_file.return_value = cfg.documents_root / "contract.pdf"

    with (
        patch("tkinter.filedialog.askopenfilenames", return_value=[str(link)]),
        patch("tkinter.Tk"),
        patch("scansort.ui.tray.get_api_key", return_value="key"),
        patch("scansort.ui.tray.show_toast"),
    ):
        app.file_documents_dialog(async_task=False)

    mock_pipeline.process_file.assert_called_once_with(
        original.resolve(), preserve_source=True
    )
    assert not link.is_symlink()


def test_tray_file_picker_names_what_was_not_filed(tmp_path: Path):
    app, cfg, _, mock_pipeline, _ = _create_app(tmp_path)
    destinations = [
        cfg.documents_root / "Receipts" / "a.pdf",
        cfg.documents_root / "_Review_Needed" / "b.pdf",
        cfg.documents_root / "_Review_Needed" / "Duplicates" / "c.pdf",
    ]
    chosen = [str(tmp_path / d.name) for d in destinations]

    with (
        patch("tkinter.filedialog.askopenfilenames", return_value=chosen),
        patch("tkinter.Tk"),
        patch("scansort.ui.tray.get_api_key", return_value="key"),
        patch("scansort.ui.tray.show_toast") as mock_toast,
    ):
        mock_pipeline.process_file.side_effect = destinations
        app.file_documents_dialog(async_task=False)
        mock_toast.assert_called_with(
            "ScanSort",
            "Filed 1 of 3 document(s). 1 sent to review. 1 set aside as duplicate.",
        )

        mock_pipeline.config = cfg.model_copy(update={"dry_run": True})
        mock_pipeline.process_file.side_effect = destinations
        app.file_documents_dialog(async_task=False)
        mock_toast.assert_called_with(
            "ScanSort", "Filed 0 of 3 document(s). 3 simulated, not moved."
        )


def test_tray_file_picker_goes_on_after_a_document_that_fails(tmp_path: Path, caplog):
    app, cfg, _, mock_pipeline, _ = _create_app(tmp_path)
    mock_pipeline.process_file.side_effect = [
        OSError("disk is offline"),
        cfg.documents_root / "Receipts" / "b.pdf",
    ]
    chosen = [str(tmp_path / name) for name in ("a.pdf", "b.pdf")]
    with (
        patch("tkinter.filedialog.askopenfilenames", return_value=chosen),
        patch("tkinter.Tk"),
        patch("scansort.ui.tray.get_api_key", return_value="key"),
        patch("scansort.ui.tray.show_toast") as mock_toast,
    ):
        app.file_documents_dialog(async_task=False)

    assert mock_pipeline.process_file.call_count == 2
    mock_toast.assert_called_with("ScanSort", "Filed 1 of 2 document(s).")
    assert "a.pdf: disk is offline" in caplog.text


def test_tray_file_picker_counts_by_the_settings_it_filed_with(tmp_path: Path):
    """Settings can be saved while a document is being filed."""
    app, cfg, _, mock_pipeline, _ = _create_app(tmp_path)
    mock_pipeline.config = cfg.model_copy(update={"dry_run": True})

    def _simulate(path, **kwargs):
        mock_pipeline.config = cfg
        return cfg.documents_root / "Receipts" / path.name

    mock_pipeline.process_file.side_effect = _simulate
    with (
        patch(
            "tkinter.filedialog.askopenfilenames",
            return_value=[str(tmp_path / "a.pdf")],
        ),
        patch("tkinter.Tk"),
        patch("scansort.ui.tray.get_api_key", return_value="key"),
        patch("scansort.ui.tray.show_toast") as mock_toast,
    ):
        app.file_documents_dialog(async_task=False)
    mock_toast.assert_called_with(
        "ScanSort", "Filed 0 of 1 document(s). 1 simulated, not moved."
    )


def test_tray_file_picker_does_not_open_without_an_api_key(tmp_path: Path):
    app, *_ = _create_app(tmp_path)
    with (
        patch("tkinter.filedialog.askopenfilenames") as mock_pick,
        patch("tkinter.Tk"),
        patch("scansort.ui.tray.show_toast") as mock_toast,
    ):
        app.file_documents_dialog(async_task=False)
    mock_pick.assert_not_called()
    mock_toast.assert_called_once()
    assert "No Gemini API key is set" in mock_toast.call_args.args[1]


def test_tray_file_picker_finds_upper_case_names_on_linux(monkeypatch):
    """Tk's own dialog compares names exactly; scanners often write ``.PDF``."""
    monkeypatch.setattr("sys.platform", "linux")
    module = runpy.run_path(tray.__file__)
    assert {"*.pdf", "*.PDF"} <= set(module["_SUPPORTED_FILETYPE_PATTERN"].split())


def test_tray_app_open_drop_zone(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)
    mock_dialog = MagicMock()
    mock_dialog._owns_root = True
    mock_dialog._mainloop_running = False

    with patch(
        "scansort.ui.drop_zone.open_drop_zone_window", return_value=mock_dialog
    ) as mock_open:
        app.open_drop_zone(async_task=False)
        mock_open.assert_called_once()
        mock_dialog.mainloop.assert_called_once()


def test_tray_file_picker_passes_explicit_parent(tmp_path: Path):
    """The picker must use its own root, not the process-wide _default_root."""
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)
    fake_root = MagicMock()

    with (
        patch("tkinter.Tk", return_value=fake_root),
        patch("tkinter.filedialog.askopenfilenames", return_value=[]) as mock_pick,
        patch("scansort.ui.tray.get_api_key", return_value="key"),
    ):
        app.file_documents_dialog(async_task=False)

    assert mock_pick.call_args.kwargs.get("parent") is fake_root


def test_tray_refresh_menu_skipped_while_shutting_down(tmp_path: Path):
    app, cfg, mock_watcher, mock_pipeline, stop_event = _create_app(tmp_path)
    app._shutting_down = True
    with patch.object(app, "_build_menu") as mock_build:
        app._refresh_menu()
    mock_build.assert_not_called()


def test_tray_menu_contains_memory_item(tmp_path: Path):
    app, cfg, *_ = _create_app(tmp_path)
    menu_texts = [getattr(item, "text", "") for item in app._build_menu().items]
    assert "Filing Memory..." in menu_texts


def test_tray_open_memory(tmp_path: Path):
    app, cfg, *_ = _create_app(tmp_path)
    mock_dialog = MagicMock()
    mock_dialog._owns_root = True
    mock_dialog._mainloop_running = False
    with patch(
        "scansort.ui.memory.open_memory_dialog", return_value=mock_dialog
    ) as mock_open:
        app.open_memory(async_task=False)
        mock_open.assert_called_once()
        assert mock_open.call_args.kwargs["config"] is app.config
        assert callable(mock_open.call_args.kwargs["on_changed"])
        mock_dialog.mainloop.assert_called_once()


@pytest.mark.parametrize("window", ["review", "memory"])
def test_windows_do_not_wait_for_the_tray_menu(tmp_path: Path, window: str):
    app, *_ = _create_app(tmp_path)
    mock_dialog = MagicMock(_owns_root=False)
    target = {
        "review": "scansort.ui.tray.open_review_dialog",
        "memory": "scansort.ui.memory.open_memory_dialog",
    }[window]
    with patch(target, return_value=mock_dialog) as mock_open:
        getattr(app, f"open_{window}")(async_task=False)
    kwargs = mock_open.call_args.kwargs
    release = threading.Event()
    rebuilt = threading.Event()

    def _slow_build():
        assert release.wait(5)
        rebuilt.set()
        return MagicMock()

    with patch.object(app, "_build_menu", side_effect=_slow_build):
        # Both calls would run into the timeout above if they built the menu here.
        if window == "review":
            kwargs["on_filed"](tmp_path / "filed.pdf")
        else:
            kwargs["on_changed"]()
        assert not rebuilt.is_set()
        release.set()
        assert rebuilt.wait(5)


def test_slow_menu_rebuild_does_not_replace_a_newer_menu(tmp_path: Path):
    app, *_ = _create_app(tmp_path)
    started, release = threading.Event(), threading.Event()
    older, newer = MagicMock(name="older"), MagicMock(name="newer")

    def _slow_build():
        started.set()
        release.wait(5)
        return older

    with patch.object(app, "_build_menu", side_effect=_slow_build):
        thread = threading.Thread(target=app._refresh_menu)
        thread.start()
        assert started.wait(5)
    with patch.object(app, "_build_menu", return_value=newer):
        app._refresh_menu()
    release.set()
    thread.join(5)

    assert app.icon.menu is newer


def test_late_menu_offers_what_a_click_will_do(tmp_path: Path):
    app, _, mock_watcher, *_ = _create_app(tmp_path)
    late_menu = app._build_menu()  # its build began before the click
    mock_watcher.is_paused.return_value = True
    texts = _menu_texts(late_menu)
    assert "Resume Monitoring" in texts
    assert "Pause Monitoring" not in texts
    assert "Monitoring Paused" in texts[0]


class _MenuSpy:
    """Icon stand-in that puts the status line of every new menu into a queue."""

    def __init__(self) -> None:
        self.status_lines: queue.Queue = queue.Queue()

    menu = property(fset=lambda self, menu: self.status_lines.put(menu.items[0].text))


def test_lost_drop_folder_is_shown_and_reported_once(tmp_path: Path, monkeypatch):
    _, cfg, *_ = _create_app(tmp_path)
    monkeypatch.setattr("scansort.pipeline.watcher.WATCHER_ERROR_BACKOFF_S", 0.001)
    watcher = DropFolderWatcher(watch_folder=cfg.watch_folder, file_queue=queue.Queue())
    app = SystemTrayApp(config=cfg, watcher=watcher)
    app.icon = _MenuSpy()
    shown = app.icon.status_lines
    outcomes = iter([OSError("share is offline")] * 3 + [None])

    def _watch(*_args, **_kwargs):
        if error := next(outcomes, None):
            raise error
        assert "Drop Folder Unavailable" in shown.get(timeout=5)
        yield set()
        assert "Monitoring Active" in shown.get(timeout=5)
        watcher.stop()

    with (
        patch("scansort.pipeline.watcher.watch", side_effect=_watch),
        patch("scansort.ui.tray.show_toast") as mock_toast,
    ):
        watcher.start()

    mock_toast.assert_called_once()
    assert str(cfg.watch_folder) in mock_toast.call_args.args[1]


@pytest.mark.parametrize(
    ("entry", "opener"),
    [
        ("open_review", "open_review_dialog"),
        ("open_settings", "open_settings_dialog"),
        ("open_taxonomy_doctor", "open_settings_dialog"),
    ],
)
def test_folder_menu_follows_a_change_made_in_a_window(
    tmp_path: Path, entry: str, opener: str
):
    app, cfg, *_ = _create_app(tmp_path)
    mock_dialog = MagicMock(_owns_root=True, _mainloop_running=False)

    def _change_folders() -> None:
        (cfg.documents_root / "Receipts" / "2026").rmdir()
        (cfg.documents_root / "Pets").mkdir()
        run_rescan(cfg)  # as Review and the Taxonomy Doctor do

    mock_dialog.mainloop.side_effect = _change_folders
    with patch(f"scansort.ui.tray.{opener}", return_value=mock_dialog):
        getattr(app, entry)(async_task=False)

    texts = _menu_texts(app.icon.menu)
    assert "Pets" in texts
    assert "2026" not in texts


@pytest.mark.parametrize("rescan", [False, True])
def test_folder_menu_fills_again_when_the_documents_folder_is_back(
    tmp_path: Path, rescan: bool
):
    _, cfg, mock_watcher, mock_pipeline, _ = _create_app(tmp_path)
    away = cfg.documents_root.rename(tmp_path / "away")
    mock_pipeline.folder_mapper = FolderMapper(cfg.documents_root)
    app = SystemTrayApp(config=cfg, watcher=mock_watcher, pipeline=mock_pipeline)
    if rescan:
        with patch("scansort.ui.tray.show_toast"):
            app.rescan_taxonomy(async_task=False)
    assert "No destination folders discovered" in _menu_texts(app.icon.menu)

    away.rename(cfg.documents_root)
    app._refresh_menu()

    assert "Receipts" in _menu_texts(app.icon.menu)


def test_folder_list_read_before_new_settings_is_not_kept(tmp_path: Path):
    app, cfg, _, mock_pipeline, _ = _create_app(tmp_path)
    mapper = FolderMapper(cfg.documents_root, cache_path=tmp_path / "empty.json")
    mock_pipeline.folder_mapper = mapper
    mock_pipeline.update_config.side_effect = lambda new: mapper.reconfigure(
        new.documents_root, new.max_folder_depth, new.fallback_folder
    )
    (tmp_path / "Other" / "Pets").mkdir(parents=True)
    new_cfg = cfg.model_copy(update={"documents_root": tmp_path / "Other"})
    listed, release = threading.Event(), threading.Event()

    def _slow_scan(*args, **kwargs):
        folders = scan_documents_folders(*args, **kwargs)
        if threading.current_thread() is rebuild:
            listed.set()
            release.wait(5)
        return folders

    rebuild = threading.Thread(target=app._refresh_menu)
    with (
        patch("scansort.classification.taxonomy.scan_documents_folders", _slow_scan),
        patch("scansort.ui.tray.scan_documents_folders", _slow_scan),
    ):
        rebuild.start()
        assert listed.wait(5)
        threading.Timer(0.2, release.set).start()
        app.on_settings_applied(new_cfg)
        rebuild.join(5)
        app._refresh_menu()

    texts = _menu_texts(app.icon.menu)
    assert "Pets" in texts
    assert "Receipts" not in texts


def _menu_texts(menu) -> list[str]:
    texts = []
    for item in menu.items:
        texts.append(str(item.text))
        if item.submenu is not None:
            texts += _menu_texts(item.submenu)
    return texts


@pytest.mark.parametrize("error", [ValueError("escapes"), PermissionError("denied")])
def test_tray_starts_although_the_review_folder_cannot_be_used(
    tmp_path: Path, error: Exception
):
    with patch("scansort.ui.tray.get_review_queue", side_effect=error):
        app, *_ = _create_app(tmp_path)
        assert app.icon is not None
        assert "Review Documents..." in _menu_texts(app._build_menu())
