"""System tray integration for ScanSort using pystray and Pillow."""

import contextlib
import gc
import logging
import sys
import tempfile
import threading
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

# On Linux the import already opens the display. Only the icon needs one.
lazy import pystray

from scansort import __version__
from scansort.classification.taxonomy import (
    build_taxonomy_tree,
    run_rescan,
    scan_documents_folders,
)
from scansort.core.config import AppConfig, get_default_app_dir
from scansort.core.constants import HISTORY_CSV_NAME, SUPPORTED_EXTENSIONS
from scansort.core.fs import open_in_file_manager, remove_link
from scansort.pipeline.dispatcher import filing_outcome
from scansort.pipeline.review import get_review_queue
from scansort.platform.notifications import MISSING_KEY_TEXT, set_aside_text
from scansort.platform.secrets import get_api_key
from scansort.platform.toasts import show_toast
from scansort.ui.icon import get_tray_icon

# Lazily loaded on dialog/action invocation to keep idle tray RAM low;
# module-level bindings remain patchable in tests.
open_review_dialog: Any = None
open_settings_dialog: Any = None
check_for_updates: Any = None
run_undo: Any = None

logger = logging.getLogger(__name__)

# Tk file-picker pattern derived from the single supported-extension source.
# Tk's own dialog on Linux distinguishes upper and lower case.
_SUPPORTED_FILETYPE_PATTERN = " ".join(
    f"*{ext}" if sys.platform == "win32" else f"*{ext} *{ext.upper()}"
    for ext in sorted(SUPPORTED_EXTENSIONS)
)


def _open_or_notify(path: Path) -> None:
    """Open *path* in the file manager, or tell the user that this failed."""
    if not open_in_file_manager(path):
        show_toast(
            "ScanSort",
            f"Could not open {path}. It may be offline, renamed or deleted.",
        )


class SystemTrayApp:
    """Coordinates the system tray icon, context menu, and ScanSort pipeline lifecycle."""

    def __init__(
        self,
        config: AppConfig,
        watcher: Any = None,
        pipeline: Any = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.config = config
        self.watcher = watcher
        self.pipeline = pipeline
        self.stop_event = stop_event or threading.Event()
        self._lock = threading.Lock()
        self._menu_builds = 0
        self._menu_shown = 0
        self._shutting_down = False

        self.icon = pystray.Icon(
            name="ScanSort",
            icon=get_tray_icon(paused=self.is_paused()),
            title="ScanSort",
            menu=self._build_menu(),
        )
        if watcher is not None and hasattr(watcher, "on_availability_change"):
            watcher.on_availability_change = self._on_availability_change

    def _on_availability_change(self, unavailable: bool) -> None:
        """Show a lost or returned drop folder; called on the watcher thread."""

        def _task() -> None:
            if unavailable:
                show_toast(
                    "ScanSort",
                    f"The drop folder cannot be reached: {self.config.watch_folder}",
                )
            self._refresh_menu()

        self._offload(_task, True)

    def is_paused(self) -> bool:
        """Check whether the drop folder watcher is currently paused."""
        if self.watcher is not None and hasattr(self.watcher, "is_paused"):
            return self.watcher.is_paused()
        return False

    def _refresh_menu(self) -> None:
        """Rebuild the tray menu outside the lock, then publish it under the lock."""
        if self.icon is None or self._shutting_down:
            return
        # Rebuilds run in parallel: a slow older one must not replace a newer menu.
        with self._lock:
            self._menu_builds += 1
            build = self._menu_builds
        menu = self._build_menu()
        with self._lock:
            if (
                self.icon is not None
                and not self._shutting_down
                and build > self._menu_shown
            ):
                self._menu_shown = build
                self.icon.menu = menu

    def refresh_menu(self) -> None:
        """Rebuild the tray menu in the background; callable from every thread."""
        self._offload(self._refresh_menu, True)

    @staticmethod
    def _offload(task: Callable[[], None], async_task: bool) -> threading.Thread | None:
        """Run *task* synchronously, or in a daemon thread when async is requested."""
        if not async_task:
            task()
            return None

        def _run() -> None:
            try:
                task()
            finally:
                # Free a closed window here: on another thread, each of its Tk
                # variables would wait a second for the ended main loop.
                gc.collect()

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        return thread

    @staticmethod
    def _run_owned_mainloop(dialog: Any) -> None:
        """Run a dialog's mainloop once when it owns an unstarted Tk root."""
        if (
            dialog is not None
            and getattr(dialog, "_owns_root", False)
            and not getattr(dialog, "_mainloop_running", False)
        ):
            try:
                dialog.mainloop()
            except Exception:
                # F39: never swallow a teardown failure without diagnostics.
                logger.exception("Dialog mainloop failed")

    def _build_taxonomy_submenus(self) -> pystray.Menu:
        """Dynamically build nested submenus reflecting destination folder taxonomy."""
        if self.pipeline is not None:
            # Its list is cached, and it follows every change made in the app.
            folders = self.pipeline.folder_mapper.get_taxonomy()
        else:
            folders = scan_documents_folders(
                docs_root=self.config.documents_root,
                max_depth=self.config.max_folder_depth,
                fallback_folder=self.config.fallback_folder,
            )
        if not folders:
            return pystray.Menu(
                pystray.MenuItem(
                    "No destination folders discovered", None, enabled=False
                )
            )

        tree = build_taxonomy_tree(folders)

        def _build_recursive(
            node: dict, current_rel_path: str = ""
        ) -> list[pystray.MenuItem]:
            items: list[pystray.MenuItem] = []
            for name, children in sorted(node.items()):
                rel_path = f"{current_rel_path}/{name}" if current_rel_path else name
                # Windows takes a single "&" in a menu text as a keyboard marker.
                label = name.replace("&", "&&") if sys.platform == "win32" else name
                target_dir = self.config.documents_root / rel_path

                def _make_action(dir_to_open: Path) -> Callable[[], None]:
                    return lambda: _open_or_notify(dir_to_open)

                if children:
                    sub_items = _build_recursive(children, rel_path)
                    # Include an option at the top to open the folder itself
                    sub_items.insert(
                        0,
                        pystray.MenuItem(
                            f"Open '{label}' folder", _make_action(target_dir)
                        ),
                    )
                    sub_items.insert(1, pystray.Menu.SEPARATOR)
                    items.append(pystray.MenuItem(label, pystray.Menu(*sub_items)))
                else:
                    items.append(pystray.MenuItem(label, _make_action(target_dir)))
            return items

        return pystray.Menu(*_build_recursive(tree))

    def _memory_status_suffix(self) -> str:
        """Return the tray memory segment, or "" when it must be omitted.

        Best-effort: any failure degrades to no segment so the menu rebuild
        can never fail.
        """
        try:
            if not getattr(self.config, "rag_memory_enabled", True):
                return " · Memory: off"
            # Count only: the menu rebuilds often and must not parse history.
            from scansort.classification.memory import (
                MemoryStore,
                memory_db_path_for,
            )

            store = MemoryStore(memory_db_path_for(get_default_app_dir()))
            return f" · Memory: {store.count()}"
        except Exception:  # noqa: BLE001 - menu rebuild must never fail
            logger.debug("Tray memory status unavailable", exc_info=True)
            return ""

    def _build_menu(self) -> pystray.Menu:
        """Construct the complete right-click context menu.

        The status line and the pause entry are functions of the current state, so
        that a menu whose build began before a change does not show the old state.
        """
        memory_suffix = self._memory_status_suffix()

        def _status_text(_item: Any) -> str:
            if getattr(self.watcher, "unavailable", False) is True:
                state = "Drop Folder Unavailable"
            elif self.is_paused():
                state = "Monitoring Paused"
            else:
                state = "Monitoring Active"
            return f"ScanSort {__version__}: {state}{memory_suffix}"

        def _pause_text(_item: Any) -> str:
            return "Resume Monitoring" if self.is_paused() else "Pause Monitoring"

        try:
            review_items = get_review_queue(
                self.config.documents_root, self.config.fallback_folder
            )
        except (OSError, ValueError) as e:  # a menu without the count is still usable
            logger.warning("Could not read the review folder: %s", e)
            review_items = []
        review_count = len(review_items)
        review_text = (
            f"Review Needed ({review_count})..."
            if review_count > 0
            else "Review Documents..."
        )

        return pystray.Menu(
            pystray.MenuItem(_status_text, None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "File Document(s)...", lambda icon, item: self.file_documents_dialog()
            ),
            pystray.MenuItem("Drop Zone...", lambda icon, item: self.open_drop_zone()),
            pystray.MenuItem(_pause_text, lambda icon, item: self.toggle_pause()),
            pystray.MenuItem(review_text, lambda icon, item: self.open_review()),
            pystray.MenuItem("Undo Last Move", lambda icon, item: self.undo_last()),
            pystray.MenuItem(
                "Rescan / Refresh Taxonomies", lambda icon, item: self.rescan_taxonomy()
            ),
            pystray.MenuItem(
                "Taxonomy Doctor...", lambda icon, item: self.open_taxonomy_doctor()
            ),
            pystray.MenuItem("Filing Memory...", lambda icon, item: self.open_memory()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Open Drop Folder", lambda icon, item: self.open_drop_folder()
            ),
            pystray.MenuItem(
                "Open Documents Folder", lambda icon, item: self.open_docs_folder()
            ),
            pystray.MenuItem(
                "Browse Destination Folders", self._build_taxonomy_submenus()
            ),
            pystray.MenuItem(
                "View Scan History", lambda icon, item: self.view_scan_history()
            ),
            pystray.MenuItem(
                "Open Log Folder", lambda icon, item: self.open_log_folder()
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Settings...", lambda icon, item: self.open_settings()),
            pystray.MenuItem(
                "Check for Updates...", lambda icon, item: self.check_updates()
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Exit ScanSort", lambda icon, item: self.exit_app()),
        )

    def toggle_pause(self) -> None:
        """Toggle the pause state of monitoring."""
        if self.is_paused():
            if self.watcher is not None and hasattr(self.watcher, "resume"):
                self.watcher.resume()
            show_toast("ScanSort", "Monitoring resumed.")
        else:
            if self.watcher is not None and hasattr(self.watcher, "pause"):
                self.watcher.pause()
            show_toast("ScanSort", "Monitoring paused.")

        is_now_paused = self.is_paused()
        with self._lock:
            if self.icon is not None:
                self.icon.icon = get_tray_icon(paused=is_now_paused)
                self.icon.title = f"ScanSort{' (Paused)' if is_now_paused else ''}"
        # F36: rebuilding the menu scans the taxonomy and history; keep it off
        # pystray's event thread.
        self.refresh_menu()

    def undo_last(self, async_task: bool = True) -> threading.Thread | None:
        """Reverse the most recent filing move and notify the user."""

        def _task():
            try:
                fn = run_undo
                if fn is None:
                    from scansort.pipeline.undo import run_undo as fn
                result = fn(self.config)
                show_toast("ScanSort Undo", result.message)
            except Exception as e:
                logger.exception("Undo failed: %s", e)
                show_toast("ScanSort Undo", f"Undo failed: {e}")
            self._refresh_menu()

        return self._offload(_task, async_task)

    def rescan_taxonomy(self, async_task: bool = True) -> threading.Thread | None:
        """Refresh folder taxonomy discovery."""

        def _task():
            if self.pipeline is not None and hasattr(self.pipeline, "folder_mapper"):
                folders = self.pipeline.folder_mapper.refresh()
            else:
                folders = run_rescan(self.config)
            self._refresh_menu()
            root = self.config.documents_root
            show_toast(
                "ScanSort Taxonomy",
                f"Discovered {len(folders)} destination folders under Documents."
                if root.is_dir()
                else f"Documents folder not found: {root}. Is the drive connected?",
            )

        return self._offload(_task, async_task)

    def open_taxonomy_doctor(self, async_task: bool = True) -> threading.Thread | None:
        """Open Settings and run the Taxonomy Doctor folder-health analysis."""

        def _task():
            try:
                fn = open_settings_dialog
                if fn is None:
                    from scansort.ui.settings import open_settings_dialog as fn
                dialog = fn(
                    config=self.config,
                    on_applied=self.on_settings_applied,
                    doctor=True,
                    pipeline=self.pipeline,
                )
                self._run_owned_mainloop(dialog)
            except Exception as e:  # noqa: BLE001
                logger.exception("Taxonomy Doctor failed: %s", e)
                show_toast("ScanSort", f"Could not run Taxonomy Doctor: {e}")
            finally:
                # Saved settings and approved findings change it.
                self._refresh_menu()

        return self._offload(_task, async_task)

    def open_memory(self, async_task: bool = True) -> threading.Thread | None:
        """Display the filing-memory dialog."""

        def _task():
            try:
                from scansort.ui.memory import open_memory_dialog

                dialog = open_memory_dialog(
                    config=self.config,
                    # Off the window's own thread, which would freeze meanwhile.
                    on_changed=self.refresh_menu,
                )
                self._run_owned_mainloop(dialog)
            except Exception as e:  # noqa: BLE001
                logger.exception("Filing Memory dialog failed: %s", e)
                show_toast("ScanSort", f"Could not open Filing Memory: {e}")

        return self._offload(_task, async_task)

    def open_drop_folder(self) -> None:
        """Open the monitored scanner drop directory."""
        _open_or_notify(self.config.watch_folder)

    def open_docs_folder(self) -> None:
        """Open the root destination Documents directory."""
        _open_or_notify(self.config.documents_root)

    def view_scan_history(self) -> None:
        """Open a copy of the audit history CSV (or the folder if there is none).

        Excel locks the file it shows, and the live file must stay free for new rows.
        """
        target = get_default_app_dir()
        history_csv = target / HISTORY_CSV_NAME
        if history_csv.exists():
            try:
                content = history_csv.read_bytes()
                # A new name each time: Excel refuses two workbooks with the same one.
                with tempfile.NamedTemporaryFile(
                    prefix="ScanSort_History_", suffix=".csv", delete=False
                ) as copy:
                    copy.write(content)
                target = Path(copy.name)
            except OSError as e:
                logger.warning("Could not copy the scan history: %s", e)
        _open_or_notify(target)

    def open_log_folder(self) -> None:
        """Open the application data / log directory in Windows Explorer."""
        _open_or_notify(get_default_app_dir())

    def open_settings(self, async_task: bool = True) -> threading.Thread | None:
        """Display the Tkinter settings dialog with instant hot-reload."""

        def _task():
            try:
                fn = open_settings_dialog
                if fn is None:
                    from scansort.ui.settings import open_settings_dialog as fn
                dialog = fn(
                    config=self.config,
                    on_applied=self.on_settings_applied,
                    pipeline=self.pipeline,
                )
                self._run_owned_mainloop(dialog)
            except Exception as e:  # noqa: BLE001
                logger.exception("Settings dialog failed: %s", e)
                show_toast("ScanSort", f"Could not open Settings: {e}")
            finally:
                # Saved settings and approved findings change it.
                self._refresh_menu()

        return self._offload(_task, async_task)

    def open_review(self, async_task: bool = True) -> threading.Thread | None:
        """Display the Tkinter review dialog with instant queue triage."""

        def _task():
            def _on_filed(_dest: Path) -> None:
                # Off the window's own thread, which would freeze meanwhile.
                self.refresh_menu()

            try:
                fn = open_review_dialog
                if fn is None:
                    from scansort.ui.review import open_review_dialog as fn
                dialog = fn(
                    config=self.config,
                    on_filed=_on_filed,
                )
                self._run_owned_mainloop(dialog)
            except Exception as e:  # noqa: BLE001
                logger.exception("Review dialog failed: %s", e)
                show_toast("ScanSort", f"Could not open Review: {e}")
            finally:
                self._refresh_menu()

        return self._offload(_task, async_task)

    def file_documents_dialog(self, async_task: bool = True) -> threading.Thread | None:
        """Prompt user with native file picker and file selected documents."""

        def _task():
            import tkinter as tk
            from tkinter import filedialog

            try:
                if not get_api_key():
                    show_toast("ScanSort", MISSING_KEY_TEXT)
                    return
                root = tk.Tk()
                root.withdraw()
                try:
                    chosen = filedialog.askopenfilenames(
                        parent=root,
                        title="Select Documents to File",
                        filetypes=[
                            ("Supported Documents", _SUPPORTED_FILETYPE_PATTERN),
                            ("All Files", "*.*"),
                        ],
                    )
                finally:
                    root.destroy()

                if not chosen:
                    return

                paths = [Path(p) for p in chosen]
                show_toast("ScanSort", f"Filing {len(paths)} document(s)...")
                outcomes: Counter[str] = Counter()
                unsupported = 0
                if self.pipeline is not None:
                    for p in paths:
                        try:
                            resolved = p.resolve()
                            if resolved.suffix.lower() not in SUPPORTED_EXTENSIONS:
                                logger.warning("Unsupported file type: %s", p.name)
                                unsupported += 1
                                continue
                            is_link = p.is_symlink()
                            # Settings can replace it while a document is being filed.
                            cfg = self.pipeline.config
                            dest = self.pipeline.process_file(
                                resolved, preserve_source=is_link
                            )
                            if dest is not None:
                                outcomes[filing_outcome(cfg, dest)] += 1
                                if is_link and not cfg.dry_run:
                                    remove_link(p)
                        except Exception as e:  # noqa: BLE001
                            logger.error("Error filing document %s: %s", p.name, e)

                message = f"Filed {outcomes['filed']} of {len(paths)} document(s)."
                message += set_aside_text(outcomes)
                if unsupported:
                    message += f" {unsupported} unsupported file(s) left in place."
                show_toast("ScanSort", message)
                self._refresh_menu()
            except Exception as e:  # noqa: BLE001
                logger.exception("File Document(s) dialog failed: %s", e)
                show_toast("ScanSort", f"Could not open file picker: {e}")

        return self._offload(_task, async_task)

    def open_drop_zone(self, async_task: bool = True) -> threading.Thread | None:
        """Display the Tkinter quick-filing Drop Zone window."""

        def _task():
            from scansort.ui.drop_zone import open_drop_zone_window

            def _on_filed(_dest: Path) -> None:
                self._refresh_menu()

            try:
                dialog = open_drop_zone_window(
                    config=self.config,
                    pipeline=self.pipeline,
                    on_filed=_on_filed,
                )
                self._run_owned_mainloop(dialog)
            except Exception as e:  # noqa: BLE001
                logger.exception("Drop Zone window failed: %s", e)
                show_toast("ScanSort", f"Could not open Drop Zone: {e}")

        return self._offload(_task, async_task)

    def check_updates(self, async_task: bool = True) -> threading.Thread | None:
        """Check for updates on GitHub Releases."""

        def _task():
            fn = check_for_updates
            if fn is None:
                from scansort.updater.feed import check_for_updates as fn
            rel, err = fn(get_default_app_dir())
            if err:
                reason = err.removeprefix("Update check failed: ")
                show_toast("ScanSort Update", f"Update check failed: {reason}")
            elif rel:
                show_toast(
                    "ScanSort Update Available",
                    f"Version {rel.version} is available to download.",
                )
            else:
                show_toast(
                    "ScanSort Update",
                    "ScanSort is up to date. No updates available.",
                )

        return self._offload(_task, async_task)

    def on_settings_applied(self, new_cfg: AppConfig) -> None:
        """Hot-reload configuration changes into the running parts of the app.

        The menu follows when the Settings window closes.
        """
        # Without self._lock: listing the folders of a network drive can be slow, and
        # a click in the menu would wait for it.
        old_cfg, self.config = self.config, new_cfg
        # First: this takes back the scans that wait with the old settings.
        if self.watcher is not None and old_cfg.watch_folder != new_cfg.watch_folder:
            self.watcher.switch_folder(new_cfg.watch_folder)
        if self.pipeline is not None:
            self.pipeline.config = new_cfg
            if hasattr(self.pipeline, "update_config"):
                self.pipeline.update_config(new_cfg)
        if self.watcher is not None and old_cfg.dry_run and not new_cfg.dry_run:
            self.watcher.rescan()

        def _update_review() -> None:
            from scansort.ui.review import apply_settings_to_open_review

            apply_settings_to_open_review(self.config)

        # Off this thread: the Review window answers only after a running filing.
        self._offload(_update_review, True)

    def exit_app(self) -> None:
        """Cleanly terminate the application and its worker threads."""
        # Stop the producer before signalling the worker so the watcher cannot
        # enqueue an item into a queue the worker is already draining to exit.
        if self.watcher is not None and hasattr(self.watcher, "stop"):
            self.watcher.stop()
        self.stop_event.set()
        with self._lock:
            self._shutting_down = True
        if self.icon is not None:
            with contextlib.suppress(Exception):
                self.icon.stop()

    def start(self) -> None:
        """Launch the system tray icon without blocking the caller."""
        if not getattr(self.icon, "HAS_MENU", True):
            logger.warning(
                "The tray menu is not available on this desktop. Use 'scansort config', "
                "'scansort review' and 'scansort undo' instead."
            )
        if sys.platform.startswith("linux"):
            # run_detached() leaves a waiting thread behind with X11, which keeps the
            # process alive, and with GTK it needs a main loop that nobody runs.
            threading.Thread(
                target=self.icon.run, name="tray-icon", daemon=True
            ).start()
        else:
            self.icon.run_detached()

    def stop(self) -> None:
        """Stop the system tray icon."""
        if self.icon is not None:
            with contextlib.suppress(Exception):
                self.icon.stop()
