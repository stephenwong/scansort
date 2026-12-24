"""Interactive review and self-learning modal dialog for ScanSort using Tkinter."""

import contextlib
import logging
import threading
import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from tkinter import messagebox, ttk

from scansort.classification.memory import default_hint
from scansort.classification.taxonomy import scan_documents_folders
from scansort.core.config import AppConfig, load_config
from scansort.core.constants import DRY_RUN_REFUSAL
from scansort.core.fs import open_in_file_manager
from scansort.pipeline.dispatcher import resolve_duplicates_dir
from scansort.pipeline.review import (
    ReviewItem,
    dismiss_review_item,
    file_reviewed_item,
    get_review_queue,
)
from scansort.platform.toasts import show_toast
from scansort.ui.singleton_window import bring_to_front, report_callback_error

logger = logging.getLogger(__name__)

_ACTIVE_REVIEW_DIALOG: "ReviewDialog | None" = None
_DIALOG_LOCK = threading.Lock()

_DOUBLE_CLICK_MS = 500
_DIAGNOSIS_COLOR = "#B05000"
_REASON_WRAPLENGTH = 580
_FONT_TITLE = ("TkDefaultFont", 12, "bold")
_FONT_SUBTITLE = ("TkDefaultFont", 10, "bold")
_FONT_LABEL = ("TkDefaultFont", 9, "bold")
_FONT_HINT = ("TkDefaultFont", 8, "italic")


def open_review_dialog(
    config: AppConfig | None = None,
    on_filed: Callable[[Path], None] | None = None,
) -> "ReviewDialog":
    """Open the singleton review dialog window, or focus it and reload its list.

    Thread-safe via ``_DIALOG_LOCK``; returns the existing open instance if one
    is already active, or instantiates a new one.
    """
    global _ACTIVE_REVIEW_DIALOG
    dead: ReviewDialog | None = None
    while True:
        with _DIALOG_LOCK:
            existing = _ACTIVE_REVIEW_DIALOG
            if existing is None or existing is dead:
                dialog = ReviewDialog(config=config, on_filed=on_filed)
                _ACTIVE_REVIEW_DIALOG = dialog
                return dialog
        if bring_to_front(existing):
            with contextlib.suppress(tk.TclError, RuntimeError):
                existing.after(0, existing.reload_queue, config)
            return existing
        dead = existing


def apply_settings_to_open_review(config: AppConfig) -> None:
    """Hand changed settings to the Review window, if one is open."""
    with _DIALOG_LOCK:
        existing = _ACTIVE_REVIEW_DIALOG
    if existing is not None:
        with contextlib.suppress(tk.TclError, RuntimeError):
            existing.after(0, existing.reload_queue, config)


class ReviewDialog(tk.Toplevel):
    """Tkinter modal window for reviewing and manually filing unfiled scans."""

    def __init__(
        self,
        master: tk.Misc | None = None,
        config: AppConfig | None = None,
        on_filed: Callable[[Path], None] | None = None,
    ) -> None:
        self._owns_root = False
        self._mainloop_running = False
        if master is None:
            root = tk.Tk()
            root.report_callback_exception = report_callback_error
            root.withdraw()
            super().__init__(root)
            self._owns_root = True
        else:
            super().__init__(master)

        try:
            self.title("ScanSort — Review Unfiled Documents")
            self.resizable(True, True)
            self.minsize(640, 560)
            self.protocol("WM_DELETE_WINDOW", self.destroy)

            self.app_config: AppConfig = config or load_config()
            self.on_filed = on_filed

            self.queue: list[ReviewItem] = get_review_queue(
                self.app_config.documents_root, self.app_config.fallback_folder
            )
            self._current_index = 0
            # Typed form values of documents that are not on screen.
            self._drafts: dict[tuple, tuple] = {}
            # Images that could not be deleted after their PDF was filed.
            self._leftovers: set[tuple] = set()

            self.header_var = tk.StringVar(master=self)
            self.summary_var = tk.StringVar(master=self)
            self.diagnosis_var = tk.StringVar(master=self)
            self.reasoning_var = tk.StringVar(master=self)
            self.folder_var = tk.StringVar(master=self)
            self.date_var = tk.StringVar(master=self)
            self.desc_var = tk.StringVar(master=self)
            self.hint_var = tk.BooleanVar(master=self, value=True)
            self.hint_kw_var = tk.StringVar(master=self)
            self.preview_filename_var = tk.StringVar(master=self)
            self._auto_hint = ""
            self._hint_declined = False  # the user has unticked the box
            self._desc_trace = self.desc_var.trace_add(
                "write", lambda *_: self._refresh_hint()
            )

            self._build_ui()
            self._load_current_item()
        except BaseException:
            # Not destroy(): the opener holds the lock that it takes.
            self._tear_down()
            raise

    def mainloop(self, n: int = 0) -> None:
        """Run Tkinter mainloop safely, ignoring redundant concurrent calls."""
        with _DIALOG_LOCK:
            if self._mainloop_running:
                return
            self._mainloop_running = True
        try:
            super().mainloop(n)
        finally:
            with _DIALOG_LOCK:
                self._mainloop_running = False

    def destroy(self) -> None:
        """Clean up singleton reference and master root if owned."""
        global _ACTIVE_REVIEW_DIALOG
        with _DIALOG_LOCK:
            if _ACTIVE_REVIEW_DIALOG is self:
                _ACTIVE_REVIEW_DIALOG = None
        self._tear_down()

    def _tear_down(self) -> None:
        """Destroy the window and its owned root without touching the registry."""
        # Tcl keeps the callback, which would keep every closed window in memory.
        with contextlib.suppress(AttributeError, tk.TclError):  # half-built or gone
            self.desc_var.trace_remove("write", self._desc_trace)
        with contextlib.suppress(tk.TclError):
            super().destroy()
        if self._owns_root:
            with contextlib.suppress(tk.TclError):
                self.master.destroy()

    def _build_ui(self) -> None:
        self.container = ttk.Frame(self, padding="14 14 14 14")
        self.container.pack(fill=tk.BOTH, expand=True)

        if not self.queue:
            empty_frame = ttk.Frame(self.container, padding="40 40 40 40")
            empty_frame.pack(fill=tk.BOTH, expand=True)
            if self.app_config.documents_root.is_dir():
                title = "No documents currently require review."
                detail = f"All scans in '{self.app_config.fallback_folder}' have been organized."
            else:
                title = "The Documents folder cannot be reached."
                detail = str(self.app_config.documents_root)
            ttk.Label(empty_frame, text=title, font=_FONT_TITLE).pack(pady=(0, 10))
            ttk.Label(empty_frame, text=detail).pack(pady=(0, 20))
            ttk.Button(empty_frame, text="Close", command=self.destroy).pack()
            return

        # Top Navigation Bar
        nav_frame = ttk.Frame(self.container)
        nav_frame.pack(fill=tk.X, pady=(0, 10))

        self.btn_prev = ttk.Button(
            nav_frame, text="◀ Previous", command=self._prev_item
        )
        self.btn_prev.pack(side=tk.LEFT)

        self.lbl_counter = ttk.Label(
            nav_frame,
            textvariable=self.header_var,
            font=_FONT_SUBTITLE,
        )
        self.lbl_counter.pack(side=tk.LEFT, padx=10)

        self.btn_next = ttk.Button(nav_frame, text="Next ▶", command=self._next_item)
        self.btn_next.pack(side=tk.LEFT)

        btn_open = ttk.Button(
            nav_frame,
            text="Open in Viewer",
            command=self._open_in_viewer,
        )
        btn_open.pack(side=tk.RIGHT)

        # 1. AI Diagnosis Card
        diag_frame = ttk.LabelFrame(
            self.container, text="AI Diagnosis & Context", padding="10 10 10 10"
        )
        diag_frame.pack(fill=tk.X, pady=(0, 10))

        ttk.Label(
            diag_frame,
            textvariable=self.diagnosis_var,
            font=_FONT_LABEL,
            foreground=_DIAGNOSIS_COLOR,
        ).pack(anchor=tk.W, pady=(0, 4))

        ttk.Label(
            diag_frame, textvariable=self.summary_var, wraplength=_REASON_WRAPLENGTH
        ).pack(anchor=tk.W, pady=(0, 4))

        reason_lbl = ttk.Label(
            diag_frame,
            textvariable=self.reasoning_var,
            font=_FONT_HINT,
            wraplength=_REASON_WRAPLENGTH,
        )
        reason_lbl.pack(anchor=tk.W, pady=(0, 6))

        self.sugg_btn = ttk.Button(
            diag_frame,
            text="Use Suggestion",
            command=self._use_suggestion,
        )
        self.sugg_btn.pack(anchor=tk.W)

        # 2. Destination & Naming Card
        file_frame = ttk.LabelFrame(
            self.container, text="Filing Destination & Naming", padding="10 10 10 10"
        )
        file_frame.pack(fill=tk.X, pady=(0, 10))

        ttk.Label(file_frame, text="Target Folder:").grid(
            row=0, column=0, sticky=tk.W, pady=2
        )
        self.folder_combo = ttk.Combobox(
            file_frame,
            textvariable=self.folder_var,
            values=self._list_folders(),
        )
        self.folder_combo.grid(row=0, column=1, sticky=tk.EW, padx=(6, 0), pady=2)

        ttk.Label(file_frame, text="Document Date (YYMMDD):").grid(
            row=1, column=0, sticky=tk.W, pady=2
        )
        date_entry = ttk.Entry(file_frame, textvariable=self.date_var)
        date_entry.grid(row=1, column=1, sticky=tk.EW, padx=(6, 0), pady=2)

        ttk.Label(file_frame, text="Description:").grid(
            row=2, column=0, sticky=tk.W, pady=2
        )
        desc_entry = ttk.Entry(file_frame, textvariable=self.desc_var)
        desc_entry.grid(row=2, column=1, sticky=tk.EW, padx=(6, 0), pady=2)

        file_frame.columnconfigure(1, weight=1)

        # 3. Self-Learning Keyword Hints Card
        hint_frame = ttk.LabelFrame(
            self.container, text="Self-Learning Keyword Rules", padding="10 10 10 10"
        )
        hint_frame.pack(fill=tk.X, pady=(0, 10))

        self.chk_hint = ttk.Checkbutton(
            hint_frame,
            text="Remember keyword hint for future scans to this folder:",
            variable=self.hint_var,
            command=self._note_hint_choice,
        )
        self.chk_hint.pack(anchor=tk.W, pady=(0, 4))

        self.hint_entry = ttk.Entry(hint_frame, textvariable=self.hint_kw_var)
        self.hint_entry.pack(fill=tk.X, pady=(0, 4))

        ttk.Label(
            hint_frame,
            text="Future scans matching this keyword will be filed automatically with high confidence.",
            font=_FONT_HINT,
        ).pack(anchor=tk.W)

        # Action Buttons Footer
        act_frame = ttk.Frame(self.container)
        act_frame.pack(fill=tk.X, pady=(6, 0))

        btn_dismiss = ttk.Button(
            act_frame,
            text="Dismiss / Delete",
            command=self._dismiss_current_item,
        )
        btn_dismiss.pack(side=tk.LEFT)

        self.btn_skip = ttk.Button(
            act_frame, text="Skip for Now", command=self._next_item
        )
        self.btn_skip.pack(side=tk.LEFT, padx=6)

        self.btn_file = ttk.Button(
            act_frame,
            text="File Document",
            command=self._file_current_item,
        )
        self.btn_file.pack(side=tk.RIGHT)

    def _list_folders(self) -> list[str]:
        return sorted(
            scan_documents_folders(
                docs_root=self.app_config.documents_root,
                max_depth=self.app_config.max_folder_depth,
                fallback_folder=self.app_config.fallback_folder,
            )
        )

    @staticmethod
    def _document_key(item: ReviewItem) -> tuple:
        """Identify the listed document, not just whatever file has its name now."""
        return item.file_path, item.listed_stat

    def _update_navigation(self) -> None:
        """Show the position in the queue without touching the form."""
        item = self.queue[self._current_index]
        self.header_var.set(
            f"Item {self._current_index + 1} of {len(self.queue)}: {item.filename}"
        )
        self.btn_prev.config(
            state=tk.NORMAL if self._current_index > 0 else tk.DISABLED
        )
        has_next = self._current_index < len(self.queue) - 1
        for button in (self.btn_next, self.btn_skip):
            button.config(state=tk.NORMAL if has_next else tk.DISABLED)

    def reload_queue(self, config: AppConfig | None = None) -> None:
        """Read the review folder again; keep the form while its document is listed.

        *config* replaces the settings that the window was opened with.
        """
        if config is not None and config != self.app_config:
            self.app_config = config
            if self.queue:  # the empty page has no folder list
                self.folder_combo.config(values=self._list_folders())
        try:
            fresh = get_review_queue(
                self.app_config.documents_root, self.app_config.fallback_folder
            )
        except (OSError, ValueError) as e:
            logger.warning("Could not reload the review queue: %s", e)
            return
        listed = {self._document_key(item): item for item in self.queue}
        current = (
            self._document_key(self.queue[self._current_index]) if self.queue else None
        )
        keys = [self._document_key(item) for item in fresh]
        for key, item in zip(keys, fresh, strict=True):
            # From a failed filing attempt, which has already rewritten the file.
            if key in listed:
                item.sha256 = listed[key].sha256 or item.sha256
                item.unlocked = listed[key].unlocked
        self._drafts = {k: v for k, v in self._drafts.items() if k in keys}
        self.queue = fresh
        if current in keys:
            self._current_index = keys.index(current)
            self._update_navigation()
            self._show_diagnosis()
            return
        if fresh and not listed:  # the empty page has no form to fill
            self.container.destroy()
            self._build_ui()
        self._current_index = 0
        self._load_current_item()

    def _show_diagnosis(self) -> None:
        """Show what the classifier says without touching the form."""
        item = self.queue[self._current_index]
        conf_pct = f"{item.confidence * 100:.0f}%" if item.confidence else "Uncertain"
        self.diagnosis_var.set(f"Type: {item.document_type} | Confidence: {conf_pct}")
        self.summary_var.set(f"Summary: {item.summary or 'No summary available.'}")
        reasoning = (
            item.folder_reasoning or item.routing_rationale or "No reasoning recorded."
        )
        if "calibrated" in str(item.routing_rationale or "").lower():
            reasoning += (
                " This folder needs higher confidence because past filings "
                "into it were corrected."
            )
        self.reasoning_var.set(f"Reasoning: {reasoning}")

        if item.suggested_folder:
            self.sugg_btn.config(
                text=f"Use AI Suggestion: {item.suggested_folder}",
                state=tk.NORMAL,
            )
        else:
            self.sugg_btn.config(text="No AI Suggestion", state=tk.DISABLED)

    def _load_current_item(self) -> None:
        """Update form fields to match current queue item."""
        if not self.queue:
            if hasattr(self, "container"):
                self.container.destroy()
            self._build_ui()
            return

        item = self.queue[self._current_index]
        self._update_navigation()
        self._show_diagnosis()

        self._hint_declined = False
        self.folder_var.set(item.suggested_folder)
        self.date_var.set(item.document_date)
        self.desc_var.set(item.description)

        self.hint_kw_var.set(self._auto_hint)
        self._refresh_hint()

        draft = self._drafts.get(self._document_key(item))
        if draft is not None:
            folder, date, description, hint, hint_ticked, hint_declined = draft
            self.folder_var.set(folder)
            self.date_var.set(date)
            # Before the hint: a changed description rewrites the hint and its tick.
            self.desc_var.set(description)
            self.hint_kw_var.set(hint)
            self.hint_var.set(hint_ticked)
            self._hint_declined = hint_declined

    def _store_draft(self) -> None:
        """Remember the form of the current document while another one is shown."""
        self._drafts[self._document_key(self.queue[self._current_index])] = (
            self.folder_var.get(),
            self.date_var.get(),
            self.desc_var.get(),
            self.hint_kw_var.get(),
            self.hint_var.get(),
            self._hint_declined,
        )

    def _note_hint_choice(self) -> None:
        """Remember an unticked hint, so that typing does not tick it again."""
        self._hint_declined = not self.hint_var.get()

    def _refresh_hint(self) -> None:
        """Follow the description until the user types an own hint."""
        if not self.queue or self.hint_kw_var.get() != self._auto_hint:
            return
        item = self.queue[self._current_index]
        description = self.desc_var.get()
        self._auto_hint = default_hint(
            description,
            item.summary,
            status=item.status,
            edited=description != item.description,
        )
        self.hint_kw_var.set(self._auto_hint)
        self.hint_var.set(bool(self._auto_hint) and not self._hint_declined)

    def _use_suggestion(self) -> None:
        if not self.queue:
            return
        item = self.queue[self._current_index]
        if item.suggested_folder:
            self.folder_var.set(item.suggested_folder)

    def _prev_item(self) -> None:
        if self._current_index > 0:
            self._store_draft()
            self._current_index -= 1
            self._load_current_item()

    def _next_item(self) -> None:
        if self._current_index < len(self.queue) - 1:
            self._store_draft()
            self._current_index += 1
            self._load_current_item()

    def _open_in_viewer(self) -> None:
        if not self.queue:
            return
        item = self.queue[self._current_index]
        if not open_in_file_manager(item.file_path):
            messagebox.showwarning(
                "Open Error",
                f"Could not open {item.filename}.",
                parent=self,
            )

    def _file_current_item(self) -> None:
        if not self.queue:
            return
        item = self.queue[self._current_index]
        config = self.app_config  # Settings can replace it during a question
        # Not stripped: a folder name on disk can start or end with a blank.
        target_folder = self.folder_var.get()
        if not target_folder.strip():
            messagebox.showwarning(
                "Missing Folder",
                "Please select or specify a destination folder.",
                parent=self,
            )
            return
        self.btn_file.state(["disabled"])

        date_val = self.date_var.get().strip()
        desc_val = self.desc_var.get().strip()
        hint_kw = self.hint_kw_var.get().strip() if self.hint_var.get() else None

        indexed = False

        def _record_indexed(value: bool) -> None:
            nonlocal indexed
            indexed = value

        try:
            dest = file_reviewed_item(
                item=item,
                target_folder=target_folder,
                document_date=date_val,
                description=desc_val,
                config=config,
                keyword_hint=hint_kw,
                on_duplicate=self._confirm_duplicate,
                on_indexed=_record_indexed,
            )
            dup_dir = resolve_duplicates_dir(
                config.documents_root, config.fallback_folder
            )
            if dest.parent == dup_dir:
                show_toast(
                    "ScanSort",
                    f"Duplicate '{dest.name}' moved to the Duplicates folder.",
                )
            else:
                learned = " — remembered for future documents" if indexed else ""
                unlocked = (
                    "\nCopy and print restrictions removed." if item.unlocked else ""
                )
                folder = dest.parent.relative_to(config.documents_root.resolve())
                show_toast(
                    "ScanSort",
                    f"Filed '{dest.name}' into '{folder.as_posix()}'{learned}."
                    f"{unlocked}",
                )
            self._notify_owner(dest)
            self._remove_item(item)

        except (OSError, ValueError) as e:
            messagebox.showerror(
                "Filing Error",
                f"Could not file document: {e}",
                parent=self,
            )
        finally:
            # Not at once: the second click of a double click is delivered after
            # this handler returns and would file the next document unseen.
            self.after(_DOUBLE_CLICK_MS, self._enable_file_button)

    def _notify_owner(self, path: Path) -> None:
        """Tell the owner that a document has left the queue; its errors are only logged."""
        if self.on_filed:
            try:
                self.on_filed(path)
            except Exception as e:
                logger.exception("Error in on_filed callback for '%s': %s", path, e)

    def _enable_file_button(self) -> None:
        if self.btn_file.winfo_exists():  # the empty page has no such button
            self.btn_file.state(["!disabled"])

    def _confirm_duplicate(self, record: dict) -> bool:
        """Prompt whether to file content identical to a previous filing."""
        previous = record.get("new_filename") or "a previously filed document"
        file_anyway = messagebox.askyesno(
            "Duplicate Detected",
            f"This document appears identical to '{previous}', "
            "which has already been filed.\n\nFile it anyway?",
            parent=self,
        )
        if self.app_config.dry_run:  # switched on while the question was open
            raise ValueError(DRY_RUN_REFUSAL)
        return bool(file_anyway)

    def _remove_item(self, handled: ReviewItem) -> None:
        """Drop the handled document and show the next one, if any.

        It is looked up by its path because the list may have been reloaded while
        a question was open. An empty list is read again, so that scans which
        arrived in the meantime are shown.
        """
        removed = self._document_key(handled)
        self._drafts.pop(removed, None)
        if handled.file_path.exists():
            self._leftovers.add(removed)
        self.queue = [i for i in self.queue if i.file_path != handled.file_path]
        if not self.queue:
            # A leftover image is still in the folder; it must not be offered
            # again at once.
            with contextlib.suppress(OSError, ValueError):
                self.queue = [
                    item
                    for item in get_review_queue(
                        self.app_config.documents_root, self.app_config.fallback_folder
                    )
                    if self._document_key(item) not in self._leftovers
                ]
        self._current_index = min(self._current_index, max(len(self.queue) - 1, 0))
        self._load_current_item()

    def _dismiss_current_item(self, confirm: bool = True) -> None:
        if not self.queue:
            return
        item = self.queue[self._current_index]
        config = self.app_config
        if (
            confirm
            and not config.dry_run
            and not messagebox.askyesno(
                "Confirm Dismissal",
                f"Are you sure you want to permanently delete {item.filename}?",
                parent=self,
            )
        ):
            return
        # After the question: Settings can be saved while it is open.
        if self.app_config.dry_run:
            messagebox.showinfo("Dry-Run Mode", DRY_RUN_REFUSAL, parent=self)
            return

        try:
            dismiss_review_item(
                item,
                mirror_csv_path=config.mirror_csv_path,
                docs_root=config.documents_root,
            )
            self._notify_owner(item.file_path)
            self._remove_item(item)
        except (OSError, ValueError) as e:
            messagebox.showerror(
                "Dismiss Error",
                f"Could not dismiss document: {e}",
                parent=self,
            )
