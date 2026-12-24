"""Unit tests for scansort.cli.watch module."""

import os
import queue
import shutil
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from scansort.classification.models import DocumentClassification
from scansort.cli.root import main_cli
from scansort.cli.watch import _run_monitor
from scansort.core.config import AppConfig, get_default_app_dir
from scansort.core.constants import DEFAULT_GEMINI_MODEL
from scansort.pipeline.coordinator import ScanSortPipeline
from scansort.platform.autorun import (
    enable_autorun,
    is_autorun_enabled,
    registered_autorun_command,
)
from scansort.platform.context_menu import (
    enable_context_menu,
    enable_ocr_menu,
    is_context_menu_enabled,
)
from scansort.ui.tray import SystemTrayApp


@pytest.fixture(autouse=True)
def toasts(monkeypatch) -> list[str]:
    """Collect the texts of all notifications instead of showing them."""
    texts: list[str] = []
    for module in (
        "cli.config",
        "cli.watch",
        "platform.notifications",
        "ui.tray",
    ):
        monkeypatch.setattr(
            f"scansort.{module}.show_toast",
            lambda _title, text, **_kwargs: texts.append(text),
        )
    return texts


@contextmanager
def _granted_guard(*args, **kwargs):
    yield True


@contextmanager
def _denied_guard(*args, **kwargs):
    yield False


def test_cli_watch_overrides(capsys, tmp_path: Path, mock_watch_stack):
    mock_watcher, _, _ = mock_watch_stack
    custom_inbox = tmp_path / "MyInbox"
    custom_docs = tmp_path / "MyDocs"
    exit_code = main_cli(
        [
            "watch",
            "--watch-folder",
            str(custom_inbox),
            "--documents-root",
            str(custom_docs),
            "--dry-run",
        ]
    )
    assert exit_code == 0
    mock_watcher.start.assert_called_once()
    captured = capsys.readouterr()
    assert str(custom_inbox) in captured.out
    assert str(custom_docs) in captured.out
    assert "DRY-RUN MODE ACTIVE" in captured.out


def test_cli_watch_minimized_suppresses_banner(capsys, mock_watch_stack):
    exit_code = main_cli(["watch", "--minimized"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "Starting ScanSort monitor" not in captured.out


def test_cli_watch_worker_join_timeout(mock_watch_stack, monkeypatch):
    mock_thread = MagicMock()
    mock_thread.is_alive.return_value = True
    monkeypatch.setattr(
        "scansort.cli.watch.threading.Thread", MagicMock(return_value=mock_thread)
    )

    exit_code = main_cli(["watch"])
    assert exit_code == 0
    mock_thread.join.assert_called_once_with(timeout=20.0)


def test_cli_watch_keyboard_interrupt(mock_watch_stack):
    mock_watcher, _, _ = mock_watch_stack
    mock_watcher.start.side_effect = KeyboardInterrupt
    exit_code = main_cli(["watch"])
    assert exit_code == 0


def test_cli_watch_graceful_when_directories_unavailable(tmp_path: Path, capsys):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")

    with (
        patch("scansort.cli.config.load_config", return_value=cfg),
        patch.object(
            AppConfig,
            "ensure_directories",
            side_effect=OSError("Access denied"),
        ),
        patch("scansort.cli.watch.DropFolderWatcher") as mock_watcher_cls,
        patch("scansort.cli.watch.ScanSortPipeline"),
    ):
        exit_code = main_cli(["watch"])
        assert exit_code == 1
        mock_watcher_cls.return_value.start.assert_not_called()
        captured = capsys.readouterr()
        assert "Error preparing directories" in captured.err


def test_start_at_login_waits_for_a_missing_drive(
    tmp_path: Path, monkeypatch, mock_watch_stack, toasts
):
    mock_watcher, _, _ = mock_watch_stack
    monkeypatch.setattr("scansort.cli.watch.WATCHER_ERROR_BACKOFF_S", 0.001)
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    offline = OSError(2, "No such file or directory", "Z:/Scans")
    with (
        patch("scansort.cli.config.load_config", return_value=cfg),
        patch.object(
            AppConfig, "ensure_directories", side_effect=[offline, offline, None]
        ),
    ):
        assert main_cli(["watch", "--minimized"]) == 0

    mock_watcher.start.assert_called_once()
    (text,) = toasts
    assert "Waiting for it" in text
    assert "Z:/Scans" in text


def test_start_at_login_gives_up_on_a_missing_drive_with_a_message(
    tmp_path: Path, monkeypatch, mock_watch_stack, toasts, caplog
):
    mock_watcher, _, _ = mock_watch_stack
    monkeypatch.setattr("scansort.cli.watch.WATCHER_ERROR_BACKOFF_S", 0.001)
    monkeypatch.setattr("scansort.cli.watch.FOLDER_WAIT_S", 0.05)
    monkeypatch.setattr("sys.stdout", None)  # the packaged app has no console
    monkeypatch.setattr("sys.stderr", None)
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    with (
        patch("scansort.cli.config.load_config", return_value=cfg),
        patch.object(
            AppConfig, "ensure_directories", side_effect=OSError("Share is offline")
        ),
    ):
        assert main_cli(["watch", "--minimized"]) == 1

    mock_watcher.start.assert_not_called()
    waiting, ended = toasts
    assert "Waiting for it" in waiting
    assert "ScanSort was not started" in ended
    assert "Share is offline" in ended
    assert "Share is offline" in caplog.text


def test_cli_watch_applies_update_and_skips_watcher(tmp_path: Path):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    with (
        patch("scansort.cli.config.load_config", return_value=cfg),
        patch("scansort.cli.watch.instance_guard", _granted_guard),
        patch("scansort.cli.watch.maybe_apply_auto_update", return_value=True),
        patch("scansort.cli.watch.DropFolderWatcher") as mock_watcher_cls,
        patch("scansort.cli.watch.ScanSortPipeline"),
    ):
        assert main_cli(["watch", "--minimized"]) == 0
        mock_watcher_cls.return_value.start.assert_not_called()


@pytest.mark.parametrize(
    ("option", "updates"),
    [
        (["--dry-run"], False),
        (["--watch-folder", "Scans"], False),
        (["--documents-root", "Archive"], False),
        ([], True),
    ],
)
def test_cli_watch_updates_only_without_one_off_options(
    tmp_path: Path, monkeypatch, mock_watch_stack, option: list[str], updates: bool
):
    """The restart after an update would lose the options and file for real."""
    monkeypatch.chdir(tmp_path)
    mock_watcher, _, _ = mock_watch_stack
    with patch(
        "scansort.cli.watch.maybe_apply_auto_update", return_value=True
    ) as mock_update:
        assert main_cli(["watch", *option]) == 0
    assert mock_update.called is updates
    assert mock_watcher.start.called is not updates


def test_cli_watch_exits_when_another_instance_runs(
    tmp_path: Path, capsys, toasts, caplog
):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    with (
        patch("scansort.cli.config.load_config", return_value=cfg),
        patch("scansort.cli.watch.instance_guard", _denied_guard),
        patch("scansort.cli.watch.DropFolderWatcher") as mock_watcher_cls,
        patch("scansort.cli.watch.ScanSortPipeline"),
    ):
        assert main_cli(["watch", "--minimized"]) == 0
        mock_watcher_cls.return_value.start.assert_not_called()
        assert "already running" in capsys.readouterr().err
    assert toasts == [
        "ScanSort is already running or still closing. If its icon is gone, "
        "please start it again in a moment."
    ]
    assert "Start refused" in caplog.text


def test_cli_watch_config_error(capsys):
    with patch("scansort.cli.config.load_config", side_effect=ValueError("bad config")):
        assert main_cli(["watch"]) == 1
        assert "Configuration error" in capsys.readouterr().err


def test_cli_watch_invalid_updated_config(tmp_path: Path, capsys):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    with patch("scansort.cli.config.load_config", return_value=cfg):
        assert main_cli(["watch", "--watch-folder", str(tmp_path / "Docs")]) == 1
        assert "Configuration error" in capsys.readouterr().err


def test_cli_watch_instance_guard_os_error(tmp_path: Path, capsys):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    with (
        patch("scansort.cli.config.load_config", return_value=cfg),
        patch(
            "scansort.cli.watch.instance_guard",
            side_effect=OSError("Lock device unavailable"),
        ),
    ):
        assert main_cli(["watch"]) == 1
        assert "Error acquiring instance lock" in capsys.readouterr().err


def test_cli_watch_pipeline_os_error(tmp_path: Path, capsys):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    with (
        patch("scansort.cli.config.load_config", return_value=cfg),
        patch("scansort.cli.watch.instance_guard", _granted_guard),
        patch(
            "scansort.cli.watch.ScanSortPipeline",
            side_effect=OSError("Disk failed"),
        ),
    ):
        assert main_cli(["watch"]) == 1
        assert "Error preparing application directories" in capsys.readouterr().err


def test_cli_watch_initializes_system_tray(tmp_path: Path):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    with (
        patch("scansort.cli.config.load_config", return_value=cfg),
        patch("scansort.cli.watch.instance_guard", _granted_guard),
        patch("scansort.cli.watch.DropFolderWatcher"),
        patch("scansort.cli.watch.ScanSortPipeline"),
        patch("scansort.cli.watch.SystemTrayApp") as mock_tray_cls,
    ):
        mock_tray = mock_tray_cls.return_value
        exit_code = main_cli(["watch"])
        assert exit_code == 0
        mock_tray_cls.assert_called_once()
        mock_tray.start.assert_called_once()
        mock_tray.stop.assert_called_once()


def test_cli_watch_handles_tray_stop_error(tmp_path: Path):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    with (
        patch("scansort.cli.config.load_config", return_value=cfg),
        patch("scansort.cli.watch.instance_guard", _granted_guard),
        patch("scansort.cli.watch.DropFolderWatcher") as mock_watcher_cls,
        patch("scansort.cli.watch.ScanSortPipeline"),
        patch("scansort.cli.watch.SystemTrayApp") as mock_tray_cls,
    ):
        mock_tray = mock_tray_cls.return_value
        mock_tray.stop.side_effect = RuntimeError("Tray shutdown failure")
        mock_watcher = mock_watcher_cls.return_value

        exit_code = main_cli(["watch"])
        assert exit_code == 0
        mock_watcher.stop.assert_called_once()


def test_cli_watch_downstream_oserror_not_mislabeled_as_lock(tmp_path: Path, capsys):
    """F27: a runtime OSError must not be reported as an instance-lock failure."""
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    with (
        patch("scansort.cli.config.load_config", return_value=cfg),
        patch("scansort.cli.watch.instance_guard", _granted_guard),
        patch("scansort.cli.watch.announce_applied_update"),
        patch("scansort.cli.watch.maybe_apply_auto_update", return_value=False),
        patch(
            "scansort.cli.watch._run_monitor",
            side_effect=OSError("console pipe broken"),
        ),
    ):
        assert main_cli(["watch", "--minimized"]) == 1
    assert "acquiring instance lock" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "failing",
    [
        "scansort.core.config.AppConfig.ensure_directories",
        "scansort.cli.watch.instance_guard",
        "scansort.cli.watch.ScanSortPipeline",
        "scansort.cli.watch._run_monitor",
        "scansort.cli.config.AppConfig",
    ],
)
def test_cli_watch_reports_a_failed_start_without_a_console(
    tmp_path: Path, monkeypatch, mock_watch_stack, toasts, failing: str
):
    """The packaged app has no output streams when it is started from Explorer."""
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    error = (
        ValueError("Share is offline")
        if failing.endswith("config.AppConfig")
        else OSError("Share is offline")
    )
    monkeypatch.setattr("sys.stdout", None)
    monkeypatch.setattr("sys.stderr", None)
    with (
        patch("scansort.cli.config.load_config", return_value=cfg),
        patch(failing, side_effect=error),
    ):
        assert main_cli(["watch"]) == 1
    (text,) = toasts
    assert "Share is offline" in text


def test_cli_watch_expands_the_folders_of_one_run(
    tmp_path: Path, monkeypatch, mock_watch_stack, capsys
):
    monkeypatch.chdir(tmp_path)
    folders = ["--watch-folder=~/Scans", "--documents-root=~/Docs"]
    assert main_cli(["watch", *folders]) == 0
    assert (Path.home() / "Scans").is_dir()
    assert (Path.home() / "Docs").is_dir()
    assert not (tmp_path / "~").exists()


def test_cli_watch_removes_working_copies_that_a_crash_left_behind(
    mock_watch_stack, mock_app_dir: Path, monkeypatch
):
    monkeypatch.setattr("scansort.cli.watch.get_default_app_dir", lambda: mock_app_dir)
    tmp_dir = mock_app_dir / "tmp"
    tmp_dir.mkdir()
    names = ("payslip_1a2b3c4d.pdf", "payslip.pdf.5e6f7a8b.tmp", "update.zip")
    for name in names:
        (tmp_dir / name).write_bytes(b"content")

    main_cli(["watch"])
    # The date of the original scan, which the copy has taken over, does not count.
    os.utime(tmp_dir / names[0], (1_000_000_000, 1_000_000_000))
    main_cli(["watch"])
    assert sorted(path.name for path in tmp_dir.iterdir()) == sorted(names)

    now = time.time()
    monkeypatch.setattr("scansort.cli.watch.time.time", lambda: now + 25 * 3600)
    main_cli(["watch"])
    assert [path.name for path in tmp_dir.iterdir()] == ["update.zip"]


def test_cli_watch_gives_open_scans_back_to_the_watcher(mock_watch_stack):
    mock_watcher, mock_pipeline, _ = mock_watch_stack
    main_cli(["watch"])
    assert mock_pipeline.requeue is mock_watcher.requeue


def test_cli_watch_leaves_the_terminal_before_monitoring(mock_watch_stack):
    """Windows ends every process of a console whose window is closed."""
    steps: list[str] = []
    with (
        patch(
            "scansort.cli.watch.detach_parent_console",
            side_effect=lambda: steps.append("detached"),
        ),
        patch(
            "scansort.cli.watch._run_monitor",
            side_effect=lambda cfg: steps.append("monitoring") or 0,
        ),
    ):
        assert main_cli(["watch"]) == 0
    assert steps == ["detached", "monitoring"]


def _start_packaged_app() -> None:
    with (
        patch("scansort.cli.watch.maybe_apply_auto_update", return_value=False),
        patch("scansort.cli.watch.detach_parent_console"),
        patch("scansort.cli.root.attach_parent_console"),
    ):
        assert main_cli(["watch", "--minimized"]) == 0


def test_cli_watch_renews_entries_that_name_the_old_program_folder(
    fake_registry, frozen_windows_env, mock_watch_stack
):
    _, _, exe_path = frozen_windows_env
    old_exe = r"C:\Downloads\ScanSort\ScanSort.exe"
    enable_autorun(old_exe)
    enable_context_menu(old_exe)
    enable_ocr_menu(old_exe)

    _start_packaged_app()

    assert registered_autorun_command() == f'"{exe_path}" watch --minimized'
    values = [str(v) for key in fake_registry.keys.values() for v in key.values()]
    assert f'"{exe_path}" file "%1"' in values
    assert f'"{exe_path}" ocr-backfill "%1"' in values
    assert not [v for v in values if "Downloads" in v]


def test_cli_watch_leaves_correct_and_disabled_entries_alone(
    fake_registry, frozen_windows_env, mock_watch_stack
):
    enable_autorun()
    fake_registry.written.clear()

    _start_packaged_app()
    assert fake_registry.written == []
    assert is_context_menu_enabled() is False

    fake_registry.keys.clear()
    _start_packaged_app()
    assert is_autorun_enabled() is False


@contextmanager
def _running_monitor(cfg: AppConfig):
    """Run the monitor in a thread and yield its tray app and the thread."""
    cfg.ensure_directories()
    created: queue.Queue = queue.Queue()

    def _create(**kwargs) -> SystemTrayApp:
        app = SystemTrayApp(**kwargs)
        created.put(app)
        return app

    with patch("scansort.cli.watch.SystemTrayApp", side_effect=_create):
        thread = threading.Thread(target=_run_monitor, args=(cfg,), daemon=True)
        thread.start()
        app = created.get(timeout=20)
        try:
            yield app, thread
        finally:
            app.exit_app()
            thread.join(30)
    assert not thread.is_alive()


def test_tray_counts_follow_the_scans_of_the_watcher(tmp_path: Path, monkeypatch):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    review_folder = cfg.documents_root / cfg.fallback_folder

    def _move_to_review(_pipeline, path: Path) -> None:
        shutil.move(path, review_folder / path.name)

    def _review_entry() -> str:
        return next(i.text for i in app.icon.menu.items if "Review" in i.text)

    monkeypatch.setattr(ScanSortPipeline, "process_file", _move_to_review)
    with _running_monitor(cfg) as (app, _):
        assert _review_entry() == "Review Documents..."
        (cfg.watch_folder / "scan.pdf").write_bytes(b"%PDF-1.4")
        deadline = time.monotonic() + 20
        while _review_entry() == "Review Documents..." and time.monotonic() < deadline:
            time.sleep(0.02)
        assert _review_entry() == "Review Needed (1)..."


@pytest.mark.parametrize("worker_is_busy", [False, True])
def test_exit_finishes_the_documents_in_progress_and_takes_no_other(
    tmp_path: Path, monkeypatch, toasts, worker_is_busy: bool
):
    """The batch of the tray must not go on while the worker finishes its scan."""
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    cfg.watch_folder.mkdir()
    scan = cfg.watch_folder / "scan.jpg"
    sources = [tmp_path / "first.jpg", tmp_path / "second.jpg"]
    for color, source in zip(("green", "red", "blue"), (scan, *sources), strict=True):
        Image.new("RGB", (200, 200), color=color).save(source)
    if not worker_is_busy:
        scan.unlink()
    (cfg.documents_root / "Bills").mkdir(parents=True)
    started: queue.Queue = queue.Queue()
    release = {name: threading.Event() for name in ("scan", "first", "second")}
    release["second"].set()

    def _classify(staging_pdf: Path, **_kwargs) -> DocumentClassification:
        name = staging_pdf.name.partition("_")[0]
        started.put(name)
        assert release[name].wait(20)
        return DocumentClassification(
            document_date="260901",
            description="Water_Bill",
            target_folder="Bills",
            confidence=0.95,
        )

    classifier = MagicMock(model=DEFAULT_GEMINI_MODEL)
    classifier.classify_document.side_effect = _classify
    monkeypatch.setattr(
        "scansort.pipeline.coordinator.GeminiClassifier", lambda **_kwargs: classifier
    )
    monkeypatch.setattr(
        "scansort.pipeline.coordinator.wait_for_file_stability", lambda *_a, **_k: True
    )
    chosen = [str(source) for source in sources]
    with (
        patch("tkinter.Tk"),
        patch("tkinter.filedialog.askopenfilenames", return_value=chosen),
        patch("scansort.ui.tray.get_api_key", return_value="key"),
        _running_monitor(cfg) as (app, monitor),
    ):
        if worker_is_busy:
            assert started.get(timeout=20) == "scan"
        app.file_documents_dialog()
        assert started.get(timeout=20) == "first"
        app.exit_app()
        monitor.join(0.3)
        assert monitor.is_alive()
        release["first"].set()
        if worker_is_busy:
            deadline = time.monotonic() + 20
            while not any(text.startswith("Filed") for text in toasts):
                assert time.monotonic() < deadline
                time.sleep(0.02)
            assert monitor.is_alive()
            release["scan"].set()
        monitor.join(20)
        # Here the process would end.
        left = [source.name for source in sources if source.exists()]
        working_copies = list((get_default_app_dir() / "tmp").iterdir())
        messages = list(toasts)

    assert left == ["second.jpg"]
    assert not scan.exists()
    assert working_copies == []
    assert "Filed 1 of 2 document(s)." in messages
    filed = list((cfg.documents_root / "Bills").iterdir())
    assert len(filed) == (2 if worker_is_busy else 1)
