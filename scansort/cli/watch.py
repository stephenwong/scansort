"""Watch CLI subcommand handler and background monitoring runner."""

import argparse
import contextlib
import logging
import queue
import sys
import threading
import time
from pathlib import Path

from scansort.cli.args import CliArgs
from scansort.cli.config import (
    _load_config_or_exit,
    _with_overrides,
    report_outcome,
)
from scansort.cli.update import (
    announce_applied_update,
    maybe_apply_auto_update,
)
from scansort.core.config import (
    AppConfig,
    expand_folder,
    get_default_app_dir,
    resolve_folder,
)
from scansort.core.constants import INSTANCE_LOCK_FILENAME, WATCHER_ERROR_BACKOFF_S
from scansort.pipeline.coordinator import ScanSortPipeline
from scansort.pipeline.watcher import DropFolderWatcher
from scansort.platform.autorun import renew_integrations
from scansort.platform.console import detach_parent_console
from scansort.platform.instance_guard import instance_guard
from scansort.platform.notifications import notify_folder_unavailable
from scansort.platform.toasts import show_toast
from scansort.ui import SystemTrayApp

logger = logging.getLogger(__name__)

STALE_COPY_AGE_S = 24 * 3600


def _remove_stale_copies(tmp_dir: Path) -> None:
    """Delete working copies of scans that an ended process has left behind."""
    # Not the modification time: a working copy has the date of its original.
    limit = time.time() - STALE_COPY_AGE_S
    for pattern in ("*.pdf", "*.tmp"):
        for path in tmp_dir.glob(pattern):
            with contextlib.suppress(OSError):
                if path.stat().st_ctime < limit:
                    path.unlink()


# How long a start at login waits for a drive that is not connected yet.
FOLDER_WAIT_S = 600.0
# How long the shutdown waits for documents that are being filed.
SHUTDOWN_WAIT_S = 20.0


def _prepare_folders(cfg: AppConfig, wait: bool) -> bool:
    """Create the drop folder and the Documents folder.

    With *wait*, a folder that is out of reach is retried for ``FOLDER_WAIT_S``. The
    monitor must not start without it: scans that fail meanwhile are not tried again.
    """
    deadline = time.monotonic() + FOLDER_WAIT_S
    told = False
    while True:
        try:
            cfg.ensure_directories()
            return True
        except OSError as e:
            if not wait:
                report_outcome(f"Error preparing directories: {e}", error=True)
                return False
            waiting = time.monotonic() < deadline
            if not told or not waiting:
                told = True
                logger.error("Error preparing directories: %s", e)
                notify_folder_unavailable(str(e), waiting)
            if not waiting:
                return False
        time.sleep(WATCHER_ERROR_BACKOFF_S)


def _run_monitor(cfg: AppConfig, start_tray: bool = True) -> int:
    """Run the drop folder watcher and its pipeline worker until stopped."""
    file_queue: queue.Queue = queue.Queue()
    stop_event = threading.Event()
    try:
        pipeline = ScanSortPipeline(config=cfg)
    except OSError as e:
        report_outcome(f"Error preparing application directories: {e}", error=True)
        return 1
    watcher = DropFolderWatcher(watch_folder=cfg.watch_folder, file_queue=file_queue)
    pipeline.requeue = watcher.requeue
    _remove_stale_copies(get_default_app_dir() / "tmp")

    tray_app: SystemTrayApp | None = None

    def _on_processed() -> None:
        if tray_app is not None:
            tray_app.refresh_menu()

    worker_thread = threading.Thread(
        target=pipeline.run_worker,
        args=(file_queue, stop_event, _on_processed),
        daemon=True,
    )
    worker_thread.start()

    if start_tray:
        try:
            tray_app = SystemTrayApp(
                config=cfg,
                watcher=watcher,
                pipeline=pipeline,
                stop_event=stop_event,
            )
            tray_app.start()
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not initialize system tray: %s", e)

    try:
        watcher.start()
    except KeyboardInterrupt:
        pass
    finally:
        if tray_app is not None:
            try:
                tray_app.stop()
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Error stopping system tray; continuing shutdown.", exc_info=True
                )
        watcher.stop()
        stop_event.set()
        deadline = time.monotonic() + SHUTDOWN_WAIT_S
        # Refuse new documents first: a batch from the tray or the Drop Zone would
        # otherwise go on while the worker finishes its scan.
        pipeline.close(timeout=0.0)
        worker_thread.join(timeout=SHUTDOWN_WAIT_S)
        if worker_thread.is_alive():
            logger.warning(
                "Worker thread did not terminate within %d seconds.", SHUTDOWN_WAIT_S
            )
        pipeline.close(timeout=max(0.0, deadline - time.monotonic()))

    return 0


def handle_watch(parsed: argparse.Namespace) -> int:
    """Handle 'watch' command to start monitoring the drop folder."""
    args = CliArgs.from_namespace(parsed)
    cfg = _load_config_or_exit()
    if cfg is None:
        return 1
    new_watch = (
        resolve_folder(expand_folder(args.watch_folder))
        if args.watch_folder
        else cfg.watch_folder
    )
    new_docs = (
        resolve_folder(expand_folder(args.documents_root))
        if args.documents_root
        else cfg.documents_root
    )
    dry_run = args.dry_run or cfg.dry_run

    new_cfg = _with_overrides(
        cfg, watch_folder=new_watch, documents_root=new_docs, dry_run=dry_run
    )
    if new_cfg is None:
        return 1
    cfg = new_cfg

    if not _prepare_folders(cfg, wait=bool(args.minimized)):
        return 1

    if not args.minimized:
        print(f"Starting ScanSort monitor on: {cfg.watch_folder}")
        print(f"Destination Documents root: {cfg.documents_root}")
        if cfg.dry_run:
            print("[DRY-RUN MODE ACTIVE: No files will be moved]")

    app_dir = get_default_app_dir()
    try:
        guard = instance_guard(app_dir / INSTANCE_LOCK_FILENAME)
        acquired = guard.__enter__()
    except OSError as e:
        report_outcome(f"Error acquiring instance lock: {e}", error=True)
        return 1
    try:
        if not acquired:
            print("Another ScanSort instance is already running.", file=sys.stderr)
            logger.warning("Start refused: another ScanSort instance holds the lock.")
            show_toast(
                "ScanSort",
                "ScanSort is already running or still closing. If its icon is gone, "
                "please start it again in a moment.",
            )
            return 0
        renew_integrations()
        announce_applied_update(app_dir)
        if args.dry_run or args.watch_folder or args.documents_root:
            # The restart after an update would lose these options and, for example,
            # really file what the user only wanted to preview.
            logger.info("One-off options given: updates wait for a normal start.")
        elif maybe_apply_auto_update(cfg, app_dir):
            return 0
        try:
            # From here on the app must survive the closing of its terminal.
            detach_parent_console()
            return _run_monitor(cfg)
        except OSError as e:
            report_outcome(f"Error during monitoring: {e}", error=True)
            return 1
    finally:
        guard.__exit__(None, None, None)
