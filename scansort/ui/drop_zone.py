"""Quick File & Drop Zone modal dialog for ScanSort using Tkinter."""

import contextlib
import logging
import sys
import threading
import tkinter as tk
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from tkinter import filedialog, ttk
from typing import Any

from scansort.core.config import AppConfig, load_config
from scansort.core.constants import SUPPORTED_EXTENSIONS
from scansort.core.fs import remove_link
from scansort.pipeline.coordinator import ScanSortPipeline
from scansort.pipeline.dispatcher import filing_outcome
from scansort.platform.notifications import MISSING_KEY_TEXT, set_aside_text
from scansort.platform.secrets import get_api_key
from scansort.platform.toasts import show_toast
from scansort.ui.singleton_window import SingletonToplevel, bring_to_front

logger = logging.getLogger(__name__)

_ACTIVE_DROP_ZONE_INSTANCE: "DropZoneWindow | None" = None
_DROP_ZONE_LOCK = threading.Lock()
# Held while a batch runs, which goes on when its window is closed.
_BATCH_LOCK = threading.Lock()
# Closing text of the last batch; written before the lock is released.
_batch_text = ""

_BATCH_POLL_MS = 200

# Tk file-picker pattern derived from the single supported-extension source.
# Tk's own dialog on Linux distinguishes upper and lower case.
_SUPPORTED_FILETYPE_PATTERN = " ".join(
    f"*{ext}" if sys.platform == "win32" else f"*{ext} *{ext.upper()}"
    for ext in sorted(SUPPORTED_EXTENSIONS)
)


def open_drop_zone_window(
    master: tk.Misc | None = None,
    config: AppConfig | None = None,
    pipeline: Any = None,
    on_filed: Callable[[Path], None] | None = None,
) -> "DropZoneWindow":
    """Open or focus the singleton Drop Zone window."""
    dead: DropZoneWindow | None = None
    while True:
        with _DROP_ZONE_LOCK:
            existing = DropZoneWindow._instance()
            if existing is None or existing is dead:
                dialog = DropZoneWindow(
                    master=master,
                    config=config,
                    pipeline=pipeline,
                    on_filed=on_filed,
                )
                DropZoneWindow._set_instance(dialog)
                return dialog
        if bring_to_front(existing):
            return existing
        dead = existing


class DropZoneWindow(SingletonToplevel):
    """Tkinter window for quickly filing picked or pasted documents."""

    @classmethod
    def _instance(cls) -> "DropZoneWindow | None":
        return _ACTIVE_DROP_ZONE_INSTANCE

    @classmethod
    def _set_instance(cls, value: "DropZoneWindow | None") -> None:
        global _ACTIVE_DROP_ZONE_INSTANCE
        _ACTIVE_DROP_ZONE_INSTANCE = value

    @classmethod
    def _lock(cls) -> threading.Lock:
        return _DROP_ZONE_LOCK

    def __init__(
        self,
        master: tk.Misc | None = None,
        config: AppConfig | None = None,
        pipeline: Any = None,
        on_filed: Callable[[Path], None] | None = None,
    ) -> None:
        super().__init__(master)

        try:
            self.title("ScanSort Quick File & Drop Zone")
            self.resizable(True, True)
            self.minsize(440, 320)
            self.protocol("WM_DELETE_WINDOW", self.destroy)

            self.app_config: AppConfig = config or load_config()
            self.pipeline = pipeline or ScanSortPipeline(config=self.app_config)
            self.on_filed = on_filed

            # Also True while a batch runs whose window was closed.
            self._processing = _BATCH_LOCK.locked()
            self._poll_id: str | None = None
            self.copy_var = tk.BooleanVar(master=self, value=False)
            self.topmost_var = tk.BooleanVar(master=self, value=False)
            self.status_var = tk.StringVar(
                master=self,
                value="Still filing the previous batch; please wait..."
                if self._processing
                else "Ready to file documents.",
            )

            self._build_ui()
            if self._processing:
                self._await_batch()
        except BaseException:
            # Not destroy(): the opener holds the lock that it takes.
            self._tear_down()
            raise

    def _build_ui(self) -> None:
        container = ttk.Frame(self, padding="16 16 16 16")
        container.pack(fill=tk.BOTH, expand=True)

        # 1. File Selection
        target_frame = ttk.LabelFrame(
            container, text="File Documents", padding="16 16 16 16"
        )
        target_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        lbl_instruct = ttk.Label(
            target_frame,
            text="Select digital PDFs or image scans to file into Documents:",
            wraplength=380,
            justify=tk.CENTER,
            font=("TkDefaultFont", 10),
        )
        lbl_instruct.pack(pady=(4, 12))

        btn_bar = ttk.Frame(target_frame)
        btn_bar.pack(pady=6)

        btn_browse = ttk.Button(
            btn_bar, text="Browse Document(s)...", command=self.browse_files
        )
        btn_browse.pack(side=tk.LEFT, padx=6)

        btn_paste = ttk.Button(
            btn_bar, text="Paste Clipboard Path", command=self.paste_from_clipboard
        )
        btn_paste.pack(side=tk.LEFT, padx=6)

        # 2. Options
        opts_frame = ttk.Frame(container)
        opts_frame.pack(fill=tk.X, pady=(0, 10))

        ttk.Checkbutton(
            opts_frame,
            text="Preserve original file (copy into taxonomy)",
            variable=self.copy_var,
        ).pack(side=tk.LEFT, padx=(0, 12))

        ttk.Checkbutton(
            opts_frame,
            text="Always on top",
            variable=self.topmost_var,
            command=self._toggle_topmost,
        ).pack(side=tk.LEFT)

        # 3. Status Bar & Progress
        status_frame = ttk.LabelFrame(
            container, text="Activity Status", padding="8 8 8 8"
        )
        status_frame.pack(fill=tk.X, side=tk.BOTTOM)

        self.lbl_status = ttk.Label(
            status_frame,
            textvariable=self.status_var,
            font=("TkDefaultFont", 9),
            wraplength=380,
        )
        self.lbl_status.pack(fill=tk.X, pady=(0, 4))

        self.progress = ttk.Progressbar(status_frame, mode="indeterminate")
        self.progress.pack(fill=tk.X)

    def _toggle_topmost(self) -> None:
        self.attributes("-topmost", self.topmost_var.get())

    def browse_files(self) -> None:
        """Open native file dialog to select documents to file."""
        chosen = filedialog.askopenfilenames(
            parent=self,
            title="Select Documents to File",
            filetypes=[
                ("Supported Documents", _SUPPORTED_FILETYPE_PATTERN),
                ("All Files", "*.*"),
            ],
        )
        if chosen:
            paths = [Path(p) for p in chosen]
            self.file_documents(paths)

    def paste_from_clipboard(self) -> None:
        """File the documents whose paths are in the clipboard, one per line."""
        try:
            lines = (s.strip().strip("\"'") for s in self.clipboard_get().split("\n"))
            paths = [Path(s) for s in lines if s]
            # Any other line means that the clipboard holds ordinary text.
            bad = [p for p in paths if not p.is_file()]
            if paths and not bad:
                self.file_documents(paths)
            else:
                shown = str(bad[0])[:200] if bad else "(no path)"
                self.status_var.set(f"Clipboard path not found: {shown}")
        except Exception as e:  # noqa: BLE001
            self.status_var.set(f"Could not read clipboard: {e}")

    def file_documents(self, file_paths: list[Path]) -> None:
        """Process documents asynchronously on a background thread."""
        busy_text = "Already processing documents; please wait..."
        if self._processing:
            self.status_var.set(busy_text)
            return
        if not get_api_key():
            self.status_var.set(MISSING_KEY_TEXT)
            return
        copy_mode = self.copy_var.get()
        # Last of the checks: the lock is released only when the batch has ended.
        if not _BATCH_LOCK.acquire(blocking=False):
            self.status_var.set(busy_text)
            return

        # The thread must not know the window: a Tk call from it never returns when
        # the window closes first, and its reference would keep a closed window alive.
        pipeline, on_filed = self.pipeline, self.on_filed

        def _worker() -> None:
            global _batch_text
            text = "The batch was interrupted. Details are in scansort.log."
            try:
                text = _file_batch(file_paths, copy_mode, pipeline, on_filed)
            except Exception:
                logger.exception("The Drop Zone batch was interrupted")
            finally:
                _batch_text = text
                _BATCH_LOCK.release()
            show_toast("ScanSort Drop Zone", text)

        try:
            threading.Thread(target=_worker, daemon=True).start()
        except RuntimeError:
            _BATCH_LOCK.release()
            raise
        self._processing = True
        self.progress.start(10)
        self.status_var.set(f"Processing {len(file_paths)} document(s)...")
        self._await_batch()

    def _await_batch(self) -> None:
        """Look at intervals whether the batch has ended, then show its closing text."""
        if _BATCH_LOCK.locked():
            self._poll_id = self.after(_BATCH_POLL_MS, self._await_batch)
            return
        self._poll_id = None
        self._processing = False
        self.progress.stop()
        self.status_var.set(_batch_text)

    def destroy(self) -> None:
        """Close the window; a running batch goes on without it."""
        if self._poll_id is not None:
            with contextlib.suppress(tk.TclError):
                self.after_cancel(self._poll_id)
            self._poll_id = None
        super().destroy()


def _file_batch(
    file_paths: list[Path],
    copy_mode: bool,
    pipeline: Any,
    on_filed: Callable[[Path], None] | None,
) -> str:
    """File the documents one after the other and return the closing text.

    Args:
        file_paths: Documents to file.
        copy_mode: Preserve the original files.
        pipeline: Files each document.
        on_filed: Called once, after the last document, with its destination.
    """
    outcomes: Counter[str] = Counter()
    error_count = 0
    last_dest: Path | None = None

    for path in file_paths:
        is_link = path.is_symlink()
        try:
            resolved = path.resolve()
        except OSError as e:
            # F28: a resolve failure must not kill the worker mid-batch and
            # leave the status stuck on "Processing...".
            logger.warning("Could not resolve Drop Zone path %s: %s", path, e)
            error_count += 1
            continue
        if not resolved.is_file():
            logger.warning("Drop Zone file not found: %s", path)
            error_count += 1
            continue

        if resolved.suffix.lower() not in SUPPORTED_EXTENSIONS:
            logger.warning("Unsupported file type in Drop Zone: %s", resolved.suffix)
            error_count += 1
            continue

        # A save in Settings can replace it while this document is being filed.
        config = pipeline.config
        try:
            dest = pipeline.process_file(resolved, preserve_source=copy_mode or is_link)
            if dest is not None:
                outcomes[filing_outcome(config, dest)] += 1
        except Exception as e:  # noqa: BLE001
            logger.error("Error filing %s: %s", resolved.name, e)
            error_count += 1
            continue

        if dest is not None:
            last_dest = dest
            if is_link and not copy_mode and not config.dry_run:
                remove_link(path)
        else:
            error_count += 1

    # Notify once per batch: rebuilds are expensive (history parse + tree
    # scan), so per-file callbacks would make an N-file batch O(N^2).
    if last_dest is not None and on_filed:
        try:
            on_filed(last_dest)
        except Exception as e:  # noqa: BLE001
            logger.error("on_filed callback failed for %s: %s", last_dest, e)

    status = f"Filed {outcomes['filed']} document(s)"
    if error_count:
        status += f" with {error_count} error(s)."
    else:
        status += "." if outcomes.total() > outcomes["filed"] else " successfully."
    return status + set_aside_text(outcomes)
