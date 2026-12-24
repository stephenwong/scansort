"""Filing-memory inspection dialog for ScanSort using Tkinter."""

import logging
import threading
import tkinter as tk
from collections.abc import Callable
from tkinter import messagebox, ttk

from scansort.core.config import AppConfig, get_default_app_dir, load_config
from scansort.core.constants import MEMORY_SEARCH_CANDIDATE_LIMIT
from scansort.core.timeutil import format_sydney_minute
from scansort.ui.singleton_window import SingletonToplevel

logger = logging.getLogger(__name__)

_ACTIVE_MEMORY_DIALOG: "MemoryDialog | None" = None
_MEMORY_LOCK = threading.Lock()


def open_memory_dialog(
    config: AppConfig | None = None,
    on_changed: Callable[[], None] | None = None,
) -> "MemoryDialog":
    """Open or focus the singleton filing-memory dialog."""
    existing = MemoryDialog.focus_existing()
    if existing is not None:
        return existing
    dialog = MemoryDialog(config=config, on_changed=on_changed)
    return MemoryDialog.register_or_existing(dialog)


class MemoryDialog(SingletonToplevel):
    """Tkinter window listing learned filing examples with forget/clear/rebuild."""

    @classmethod
    def _instance(cls) -> "MemoryDialog | None":
        return _ACTIVE_MEMORY_DIALOG

    @classmethod
    def _set_instance(cls, value: "MemoryDialog | None") -> None:
        global _ACTIVE_MEMORY_DIALOG
        _ACTIVE_MEMORY_DIALOG = value

    @classmethod
    def _lock(cls) -> threading.Lock:
        return _MEMORY_LOCK

    def __init__(
        self,
        master: tk.Misc | None = None,
        config: AppConfig | None = None,
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(master)
        try:
            self.title("ScanSort — Filing Memory")
            self.resizable(True, True)
            self.minsize(640, 400)
            self.protocol("WM_DELETE_WINDOW", self.destroy)
            try:
                self.app_config: AppConfig = config or load_config()
            except ValueError:
                self.app_config = AppConfig()
            self.on_changed = on_changed
            self._rows: list[dict] = []
            self._build_ui()
            self.refresh_examples()
        except BaseException:
            self.destroy()
            raise

    def _build_ui(self) -> None:
        container = ttk.Frame(self, padding="14 14 14 14")
        container.pack(fill=tk.BOTH, expand=True)

        tree_frame = ttk.Frame(container)
        tree_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        scroll = ttk.Scrollbar(tree_frame)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree = ttk.Treeview(
            tree_frame,
            columns=("folder", "summary", "learned", "status"),
            show="headings",
            yscrollcommand=scroll.set,
            selectmode="browse",
        )
        self.tree.heading("folder", text="Folder", anchor=tk.W)
        self.tree.heading("summary", text="Summary", anchor=tk.W)
        self.tree.heading("learned", text="Learned", anchor=tk.W)
        self.tree.heading("status", text="Status", anchor=tk.W)
        self.tree.column("folder", width=180)
        self.tree.column("summary", width=260)
        self.tree.column("learned", width=120, stretch=False)
        self.tree.column("status", width=90, stretch=False)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.config(command=self.tree.yview)

        self.list_note_var = tk.StringVar(self)
        ttk.Label(container, textvariable=self.list_note_var).pack(anchor=tk.W)

        bar = ttk.Frame(container)
        bar.pack(fill=tk.X, pady=(6, 0))
        ttk.Button(bar, text="Forget Selected", command=self.forget_selected).pack(
            side=tk.LEFT
        )
        ttk.Button(bar, text="Clear All...", command=self.clear_all).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        ttk.Button(
            bar, text="Rebuild from History", command=self.rebuild_from_history
        ).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(bar, text="Close", command=self.destroy).pack(side=tk.RIGHT)

    def _notify_changed(self) -> None:
        if self.on_changed is not None:
            try:
                self.on_changed()
            except Exception as e:  # noqa: BLE001 - callback must not break dialog
                logger.exception("Error in on_changed callback: %s", e)

    def refresh_examples(self) -> None:
        """Reload learned examples into the treeview best-effort."""
        for item in self.tree.get_children():
            self.tree.delete(item)
        self._rows = []
        self.list_note_var.set("")
        try:
            from scansort.classification.memory import (
                MemoryStore,
                memory_db_path_for,
            )

            store = MemoryStore(memory_db_path_for(get_default_app_dir()))
            # The search considers the same rows, so nothing that can influence
            # filing is out of reach here.
            rows = store.list_examples(limit=MEMORY_SEARCH_CANDIDATE_LIMIT)
            total = store.count()
        except Exception as e:  # noqa: BLE001 - dialog must never crash
            logger.warning("Could not load filing memory: %s", e)
            return
        self._rows = rows
        if total > len(rows):
            self.list_note_var.set(
                f"Showing the newest {len(rows):,} of {total:,} examples."
            )
        for index, row in enumerate(rows):
            learned = format_sydney_minute(row.get("timestamp"))
            self.tree.insert(
                "",
                tk.END,
                iid=str(index),
                values=(
                    row.get("folder", ""),
                    row.get("summary", ""),
                    learned,
                    row.get("status", ""),
                ),
            )

    def _selected_sha(self) -> str | None:
        selection = self.tree.selection()
        if not selection:
            return None
        try:
            return str(self._rows[int(selection[0])].get("sha256", "") or "") or None
        except IndexError, ValueError:
            return None

    def forget_selected(self) -> None:
        """Forget the selected learned example."""
        sha256 = self._selected_sha()
        if not sha256:
            messagebox.showinfo(
                "Filing Memory", "Select a learned example to forget.", parent=self
            )
            return
        try:
            from scansort.classification.memory import (
                MemoryStore,
                memory_db_path_for,
            )

            removed = MemoryStore(memory_db_path_for(get_default_app_dir())).remove(
                sha256, forget=True, raise_errors=True
            )
        except Exception as e:  # noqa: BLE001 - best-effort with user feedback
            messagebox.showerror(
                "Filing Memory", f"Could not forget the example: {e}", parent=self
            )
            return
        if not removed:
            messagebox.showinfo(
                "Filing Memory",
                "This example was already forgotten.",
                parent=self,
            )
        self.refresh_examples()
        self._notify_changed()

    def clear_all(self) -> None:
        """Clear all learned examples after an honest confirm."""
        if not messagebox.askyesno(
            "Clear Filing Memory",
            "Forget all learned examples? ScanSort will re-learn from your "
            "filing history on the next scan unless memory is turned off.",
            parent=self,
        ):
            return
        try:
            from scansort.classification.memory import (
                MemoryStore,
                memory_db_path_for,
            )

            removed = MemoryStore(memory_db_path_for(get_default_app_dir())).clear(
                raise_errors=True
            )
        except Exception as e:  # noqa: BLE001 - best-effort with user feedback
            messagebox.showerror(
                "Filing Memory", f"Could not clear memory: {e}", parent=self
            )
            return
        if not removed:
            messagebox.showinfo("Filing Memory", "Nothing to clear.", parent=self)
        self.refresh_examples()
        self._notify_changed()

    def rebuild_from_history(self) -> None:
        """Rebuild filing memory from history and refresh the view."""
        try:
            # Read again: Settings may have changed while this window was open.
            config = load_config()
        except ValueError:
            config = self.app_config
        if not config.rag_memory_enabled:
            messagebox.showinfo(
                "Filing Memory",
                "Filing memory is turned off. Turn it on in Settings first.",
                parent=self,
            )
            return
        try:
            from scansort.classification.memory import (
                memory_db_path_for,
                memory_lock_path_for,
                rebuild_memory,
            )
            from scansort.core.constants import HISTORY_JSONL_NAME

            app_dir = get_default_app_dir()
            learned = rebuild_memory(
                memory_db_path_for(app_dir),
                app_dir / HISTORY_JSONL_NAME,
                memory_lock_path_for(app_dir),
                review_folder=config.fallback_folder,
                raise_errors=True,
            )
        except Exception as e:  # noqa: BLE001 - best-effort with user feedback
            self.refresh_examples()
            # A damaged store is cleared before its second attempt, which can fail too.
            kept = "\n\nThe learned examples were kept." if self._rows else ""
            messagebox.showerror(
                "Filing Memory", f"Could not rebuild memory: {e}{kept}", parent=self
            )
            return
        self.refresh_examples()
        if learned == 0:
            messagebox.showinfo(
                "Filing Memory",
                "No filing history was found. The learned examples were kept."
                if self._rows
                else "No filing history to learn from yet.",
                parent=self,
            )
        self._notify_changed()
