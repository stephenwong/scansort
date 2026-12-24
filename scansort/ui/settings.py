"""Settings modal dialog for ScanSort using Tkinter."""

import contextlib
import logging
import threading
import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

from pydantic import ValidationError

from scansort.classification.doctor import (
    DoctorFinding,
    apply_doctor_action,
    describe_doctor_action,
    run_doctor,
)
from scansort.classification.taxonomy import (
    build_taxonomy_tree,
    run_rescan,
    scan_documents_folders,
)
from scansort.core.config import (
    AppConfig,
    absolute_folder,
    expand_folder,
    get_default_app_dir,
    load_config,
    resolve_folder,
    save_config,
)
from scansort.core.constants import OPERATIONS_LOCK_FILENAME, SUPPORTED_GEMINI_MODELS
from scansort.core.fs import interprocess_file_lock
from scansort.platform.autorun import (
    disable_autorun,
    enable_autorun,
    is_autorun_enabled,
)
from scansort.platform.context_menu import (
    disable_context_menu,
    disable_ocr_menu,
    enable_context_menu,
    enable_ocr_menu,
    is_context_menu_enabled,
    is_ocr_menu_enabled,
)
from scansort.platform.secrets import (
    delete_api_key,
    get_api_key,
    mask_api_key,
    set_api_key,
)
from scansort.platform.toasts import show_toast
from scansort.ui.singleton_window import SingletonToplevel

logger = logging.getLogger(__name__)

_ACTIVE_DIALOG_INSTANCE: "SettingsDialog | None" = None
_DIALOG_LOCK = threading.Lock()

_FOOTNOTE_FONT = ("TkDefaultFont", 8, "italic")

#: Fields the Settings dialog shows. A save writes only those that the user changed;
#: everything else is merged from disk, so that neither a concurrent CLI mutation is
#: clobbered nor a one-time option such as ``watch --dry-run`` made permanent.
_DIALOG_MANAGED_FIELDS: tuple[str, ...] = (
    "watch_folder",
    "documents_root",
    "gemini_model",
    "fallback_folder",
    "dry_run",
    "start_on_boot",
    "ocr_enabled",
    "rag_memory_enabled",
)


def open_settings_dialog(
    config: AppConfig | None = None,
    on_applied: Callable[[AppConfig], None] | None = None,
    doctor: bool = False,
    pipeline: Any = None,
) -> "SettingsDialog":
    """Open or focus the singleton settings dialog window.

    Thread-safe via ``_DIALOG_LOCK``; returns the existing open instance if one
    is already active, or instantiates a new one. When ``doctor`` is True, the
    Taxonomy Doctor analysis runs as soon as the window handles events. The
    ``ScanSortPipeline`` in ``pipeline`` files what the Drop Zone receives and
    takes over the saved settings.
    """
    existing = SettingsDialog.focus_existing()
    if existing is not None:
        if doctor:
            # Marshal onto the dialog's Tk thread; the tray calls this from a
            # worker thread, so a direct widget call would be unsafe.
            with contextlib.suppress(tk.TclError, RuntimeError):
                existing.after(0, existing.run_taxonomy_doctor)
        return existing

    # Construct outside the lock: __init__ performs keyring/registry I/O and a
    # recursive taxonomy scan, which must not block other tray interactions.
    dialog = SettingsDialog(
        config=config, on_applied=on_applied, doctor=doctor, pipeline=pipeline
    )
    return SettingsDialog.register_or_existing(dialog)


class SettingsDialog(SingletonToplevel):
    """Tkinter modal window for configuring ScanSort paths, models, and options."""

    @classmethod
    def _instance(cls) -> "SettingsDialog | None":
        return _ACTIVE_DIALOG_INSTANCE

    @classmethod
    def _set_instance(cls, value: "SettingsDialog | None") -> None:
        global _ACTIVE_DIALOG_INSTANCE
        _ACTIVE_DIALOG_INSTANCE = value

    @classmethod
    def _lock(cls) -> threading.Lock:
        return _DIALOG_LOCK

    def __init__(
        self,
        master: tk.Misc | None = None,
        config: AppConfig | None = None,
        on_applied: Callable[[AppConfig], None] | None = None,
        doctor: bool = False,
        pipeline: Any = None,
    ) -> None:
        super().__init__(master)

        try:
            self.title("ScanSort Settings")
            self.resizable(True, True)
            self.minsize(580, 620)
            self.protocol("WM_DELETE_WINDOW", self.destroy)

            self.app_config: AppConfig = config or load_config()
            self.on_applied = on_applied
            self._pipeline = pipeline

            self.watch_var = tk.StringVar(
                master=self, value=str(self.app_config.watch_folder)
            )
            self.docs_var = tk.StringVar(
                master=self, value=str(self.app_config.documents_root)
            )
            self.api_key_var = tk.StringVar(master=self)
            self.show_key_var = tk.BooleanVar(master=self, value=False)
            self.model_var = tk.StringVar(
                master=self, value=self.app_config.gemini_model
            )
            self.fallback_var = tk.StringVar(
                master=self, value=self.app_config.fallback_folder
            )
            self.dry_run_var = tk.BooleanVar(master=self, value=self.app_config.dry_run)
            self.autorun_var = tk.BooleanVar(master=self, value=is_autorun_enabled())
            self.context_menu_var = tk.BooleanVar(
                master=self, value=is_context_menu_enabled()
            )
            self.ocr_var = tk.BooleanVar(master=self, value=self.app_config.ocr_enabled)
            self.ocr_menu_var = tk.BooleanVar(master=self, value=is_ocr_menu_enabled())
            self.rag_memory_var = tk.BooleanVar(
                master=self, value=self.app_config.rag_memory_enabled
            )
            self._doctor_findings: list[DoctorFinding] = []
            self._doctor_root: Path | None = None
            self._dismissed_finding_ids: set[str] = set()

            self._build_ui()
            self.refresh_taxonomy_tree()
            if doctor:
                # Not here: its message box would wait for an answer before the
                # window is registered, and a second click would open another one.
                self.after(0, self.run_taxonomy_doctor)
        except BaseException:
            self.destroy()
            raise

    def _build_ui(self) -> None:
        container = ttk.Frame(self, padding="16 16 16 16")
        container.pack(fill=tk.BOTH, expand=True)

        # 1. Monitored Drop Folder
        folder_frame = ttk.LabelFrame(
            container, text="Directories", padding="10 10 10 10"
        )
        folder_frame.pack(fill=tk.X, pady=(0, 10))

        ttk.Label(folder_frame, text="Scanner Drop Folder (Watch):").grid(
            row=0, column=0, sticky=tk.W, pady=2
        )
        watch_entry = ttk.Entry(folder_frame, textvariable=self.watch_var)
        watch_entry.grid(row=1, column=0, sticky=tk.EW, padx=(0, 5), pady=2)
        ttk.Button(
            folder_frame, text="Browse...", command=self._browse_watch_folder
        ).grid(row=1, column=1, pady=2)

        ttk.Label(folder_frame, text="Documents Destination Root:").grid(
            row=2, column=0, sticky=tk.W, pady=(8, 2)
        )
        docs_entry = ttk.Entry(folder_frame, textvariable=self.docs_var)
        docs_entry.grid(row=3, column=0, sticky=tk.EW, padx=(0, 5), pady=2)
        ttk.Button(
            folder_frame, text="Browse...", command=self._browse_docs_folder
        ).grid(row=3, column=1, pady=2)
        folder_frame.columnconfigure(0, weight=1)

        # 2. Taxonomy Hierarchy Explorer
        tree_frame = ttk.LabelFrame(
            container, text="Discovered Taxonomies (Hierarchy)", padding="10 10 10 10"
        )
        tree_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        tree_scroll = ttk.Scrollbar(tree_frame)
        tree_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree = ttk.Treeview(
            tree_frame, yscrollcommand=tree_scroll.set, selectmode="browse", height=4
        )
        self.tree.heading("#0", text="Folder Structure", anchor=tk.W)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tree_scroll.config(command=self.tree.yview)

        btn_refresh = ttk.Button(
            tree_frame, text="Refresh Folders", command=self.refresh_taxonomy_tree
        )
        btn_refresh.pack(side=tk.BOTTOM, anchor=tk.E, pady=(6, 0))

        # 2b. Taxonomy Doctor (folder-health findings)
        doctor_frame = ttk.LabelFrame(
            container, text="Taxonomy Doctor Findings", padding="10 10 10 10"
        )
        doctor_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        doctor_scroll = ttk.Scrollbar(doctor_frame)
        doctor_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.doctor_tree = ttk.Treeview(
            doctor_frame,
            columns=("severity", "finding"),
            show="headings",
            yscrollcommand=doctor_scroll.set,
            selectmode="browse",
            height=4,
        )
        self.doctor_tree.heading("severity", text="Severity", anchor=tk.W)
        self.doctor_tree.heading("finding", text="Finding", anchor=tk.W)
        self.doctor_tree.column("severity", width=80, stretch=False)
        self.doctor_tree.column("finding", width=420)
        self.doctor_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        doctor_scroll.config(command=self.doctor_tree.yview)

        doctor_bar = ttk.Frame(doctor_frame)
        doctor_bar.pack(side=tk.BOTTOM, fill=tk.X, pady=(6, 0))
        ttk.Button(
            doctor_bar, text="Run Taxonomy Doctor", command=self.run_taxonomy_doctor
        ).pack(side=tk.LEFT)
        ttk.Button(
            doctor_bar,
            text="Approve",
            command=self.approve_selected_doctor_finding,
        ).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(
            doctor_bar,
            text="Dismiss",
            command=self.dismiss_selected_doctor_finding,
        ).pack(side=tk.RIGHT)

        # 3. Gemini API & Classification
        gemini_frame = ttk.LabelFrame(
            container, text="Gemini AI Configuration", padding="10 10 10 10"
        )
        gemini_frame.pack(fill=tk.X, pady=(0, 10))

        current_key = get_api_key()
        masked_display = mask_api_key(current_key)
        key_label_text = f"API Key: (Current in vault: {masked_display})"
        ttk.Label(gemini_frame, text=key_label_text).grid(
            row=0, column=0, columnspan=2, sticky=tk.W, pady=2
        )

        self.key_entry = ttk.Entry(
            gemini_frame, textvariable=self.api_key_var, show="*"
        )
        self.key_entry.grid(row=1, column=0, sticky=tk.EW, padx=(0, 5), pady=2)

        chk_show = ttk.Checkbutton(
            gemini_frame,
            text="Show",
            variable=self.show_key_var,
            command=self._toggle_show_key,
        )
        chk_show.grid(row=1, column=1, sticky=tk.W, pady=2)

        ttk.Label(
            gemini_frame,
            text="Leave blank to retain current key stored in OS Credential Vault.",
            font=_FOOTNOTE_FONT,
        ).grid(row=2, column=0, columnspan=2, sticky=tk.W, pady=(0, 6))

        ttk.Label(gemini_frame, text="Gemini Model:").grid(
            row=3, column=0, sticky=tk.W, pady=(4, 2)
        )
        model_combo = ttk.Combobox(
            gemini_frame,
            textvariable=self.model_var,
            values=list(SUPPORTED_GEMINI_MODELS),
            state="readonly",
        )
        model_combo.grid(row=4, column=0, sticky=tk.W, pady=2)

        ttk.Label(gemini_frame, text="Fallback Folder:").grid(
            row=5, column=0, sticky=tk.W, pady=(6, 2)
        )
        ttk.Entry(gemini_frame, textvariable=self.fallback_var).grid(
            row=6, column=0, sticky=tk.EW, pady=2
        )
        gemini_frame.columnconfigure(0, weight=1)

        # 4. Toggles
        opts_frame = ttk.Frame(container)
        opts_frame.pack(fill=tk.X, pady=(0, 10))

        ttk.Checkbutton(
            opts_frame, text="Start ScanSort with Windows", variable=self.autorun_var
        ).pack(anchor=tk.W, pady=2)
        ttk.Checkbutton(
            opts_frame,
            text="Enable 'File with ScanSort' in Explorer context menu",
            variable=self.context_menu_var,
        ).pack(anchor=tk.W, pady=2)
        ttk.Checkbutton(
            opts_frame,
            text="Embed searchable OCR text layer in new scans (requires Tesseract)",
            variable=self.ocr_var,
        ).pack(anchor=tk.W, pady=2)
        ttk.Checkbutton(
            opts_frame,
            text="Enable 'Make searchable with ScanSort' for PDFs in Explorer",
            variable=self.ocr_menu_var,
        ).pack(anchor=tk.W, pady=2)
        ttk.Checkbutton(
            opts_frame,
            text="Dry-Run Mode (simulate filing without moving files)",
            variable=self.dry_run_var,
        ).pack(anchor=tk.W, pady=2)
        ttk.Button(
            opts_frame,
            text="Open Quick File / Drop Zone...",
            command=self._open_drop_zone,
        ).pack(anchor=tk.W, pady=(6, 2))

        # 4b. Filing Memory
        memory_frame = ttk.LabelFrame(
            container, text="Filing Memory", padding="10 10 10 10"
        )
        memory_frame.pack(fill=tk.X, pady=(0, 10))
        ttk.Checkbutton(
            memory_frame,
            text="Learn from my past filings (short summaries of them go to Gemini)",
            variable=self.rag_memory_var,
            command=self._refresh_memory_count,
        ).pack(anchor=tk.W, pady=2)
        self.memory_count_var = tk.StringVar(master=self)
        ttk.Label(memory_frame, textvariable=self.memory_count_var).pack(
            anchor=tk.W, pady=2
        )
        ttk.Button(
            memory_frame, text="Clear Memory...", command=self._clear_memory
        ).pack(anchor=tk.W, pady=(4, 0))
        self._refresh_memory_count()

        # 5. Buttons
        btn_bar = ttk.Frame(container)
        btn_bar.pack(fill=tk.X, side=tk.BOTTOM, pady=(8, 0), before=folder_frame)

        ttk.Button(btn_bar, text="Save & Apply", command=self.on_save).pack(
            side=tk.RIGHT, padx=(6, 0)
        )
        ttk.Button(btn_bar, text="Cancel", command=self.destroy).pack(side=tk.RIGHT)

    def _toggle_show_key(self) -> None:
        self.key_entry.config(show="" if self.show_key_var.get() else "*")

    def _refresh_memory_count(self) -> None:
        """Update the filing-memory count label best-effort; never raises."""
        try:
            if not self.rag_memory_var.get():
                self.memory_count_var.set("Memory is off")
                return
            from scansort.classification.memory import (
                memory_db_path_for,
                memory_summary,
            )
            from scansort.core.constants import HISTORY_JSONL_NAME

            app_dir = get_default_app_dir()
            summary = memory_summary(
                memory_db_path_for(app_dir), app_dir / HISTORY_JSONL_NAME
            )
            self.memory_count_var.set(
                f"{int(summary.get('examples', 0) or 0)} examples learned"
            )
        except Exception:  # noqa: BLE001 - count label must never break settings
            with contextlib.suppress(tk.TclError):
                self.memory_count_var.set("Memory status unavailable")

    def _clear_memory(self) -> None:
        """Clear filing memory after an honest confirm; refresh the count."""
        confirmed = messagebox.askyesno(
            "Clear Filing Memory",
            "Forget all learned examples? ScanSort will re-learn from your "
            "filing history on the next scan unless memory is turned off.",
            parent=self,
        )
        if not confirmed:
            return
        try:
            from scansort.classification.memory import (
                MemoryStore,
                memory_db_path_for,
            )

            MemoryStore(memory_db_path_for(get_default_app_dir())).clear(
                raise_errors=True
            )
            self._refresh_memory_count()
        except Exception as e:  # noqa: BLE001 - best-effort with user feedback
            messagebox.showerror(
                "Clear Filing Memory", f"Could not clear memory: {e}", parent=self
            )

    def _browse_folder(
        self,
        var: tk.StringVar,
        title: str,
        on_choose: Callable[[], None] | None = None,
    ) -> None:
        """Prompt for a directory and store its resolved path in *var*."""
        chosen = filedialog.askdirectory(
            parent=self,
            title=title,
            initialdir=var.get(),
            mustexist=True,
        )
        if chosen:
            var.set(str(Path(chosen).resolve()))
            if on_choose is not None:
                on_choose()

    def _browse_watch_folder(self) -> None:
        self._browse_folder(self.watch_var, "Select Scanner Drop Folder")

    def _browse_docs_folder(self) -> None:
        self._browse_folder(
            self.docs_var,
            "Select Documents Destination Root",
            on_choose=self.refresh_taxonomy_tree,
        )

    def refresh_taxonomy_tree(self) -> None:
        """Scan current documents folder and populate treeview."""
        for item in self.tree.get_children():
            self.tree.delete(item)

        docs_path = expand_folder(self.docs_var.get())
        if not docs_path.is_dir():
            return

        folders = scan_documents_folders(
            docs_root=docs_path,
            max_depth=self.app_config.max_folder_depth,
            fallback_folder=self.app_config.fallback_folder,
        )
        tree_dict = build_taxonomy_tree(folders)

        def _insert_nodes(parent_id: str, node: dict) -> None:
            for name, children in sorted(node.items()):
                item_id = self.tree.insert(parent_id, tk.END, text=name, open=True)
                _insert_nodes(item_id, children)

        _insert_nodes("", tree_dict)

    def run_taxonomy_doctor(self) -> None:
        """Analyze the current documents tree and populate the findings list."""
        docs_raw = self.docs_var.get().strip()
        docs_path = expand_folder(docs_raw) if docs_raw else None
        if docs_path is None or not docs_path.is_dir():
            self._doctor_findings = []
            self._doctor_root = None
            self._populate_doctor_tree()
            problem = (
                "Documents Destination Root cannot be empty."
                if docs_path is None
                else f"Documents folder not found: {docs_path}. Is the drive connected?"
            )
            messagebox.showerror("Taxonomy Doctor", problem, parent=self)
            return

        # Pin the analyzed root so an Approve can never act on a root different
        # from the one the findings were computed against.
        self._doctor_root = docs_path.resolve()
        temp_cfg = self._doctor_config(self._doctor_root)
        try:
            report = run_doctor(temp_cfg)
        except (OSError, ValueError) as e:
            logger.warning("Taxonomy Doctor analysis failed: %s", e)
            self._doctor_findings = []
            self._populate_doctor_tree()
            messagebox.showerror("Taxonomy Doctor", str(e), parent=self)
            return
        self._doctor_findings = [
            finding
            for finding in report.findings
            if finding.finding_id not in self._dismissed_finding_ids
        ]
        self._populate_doctor_tree()

    def _doctor_config(self, docs_root: Path) -> AppConfig:
        """Build a config snapshot rooted at *docs_root* for doctor operations."""
        return self.app_config.model_copy(update={"documents_root": docs_root})

    def _populate_doctor_tree(self) -> None:
        """Render the current findings into the doctor treeview."""
        for item in self.doctor_tree.get_children():
            self.doctor_tree.delete(item)
        for index, finding in enumerate(self._doctor_findings):
            # In front of the message, whose end is often outside the column.
            action = describe_doctor_action(finding)
            prefix = f"[{action}]  " if action else ""
            self.doctor_tree.insert(
                "",
                tk.END,
                iid=str(index),
                values=(finding.severity, f"{prefix}{finding.message}"),
            )

    def _selected_doctor_finding(self) -> DoctorFinding | None:
        """Return the selected finding, or None when nothing is selected."""
        selection = self.doctor_tree.selection()
        if not selection:
            return None
        try:
            return self._doctor_findings[int(selection[0])]
        except IndexError, ValueError:
            return None

    def approve_selected_doctor_finding(self) -> None:
        """Apply the selected finding's action after re-validating containment."""
        finding = self._selected_doctor_finding()
        if finding is None:
            messagebox.showinfo(
                "Taxonomy Doctor",
                "Select a finding to approve.",
                parent=self,
            )
            return
        if self._doctor_root is None:
            messagebox.showerror(
                "Taxonomy Doctor",
                "Run the Taxonomy Doctor analysis before approving a finding.",
                parent=self,
            )
            return
        temp_cfg = self._doctor_config(self._doctor_root)
        try:
            message = apply_doctor_action(finding, temp_cfg)
        except (OSError, ValueError) as e:
            messagebox.showerror("Taxonomy Doctor", str(e), parent=self)
            return
        show_toast("ScanSort Taxonomy Doctor", message)
        # The running classifier reads the folder list that this rewrites.
        run_rescan(self.app_config)
        self.refresh_taxonomy_tree()
        self.run_taxonomy_doctor()

    def dismiss_selected_doctor_finding(self) -> None:
        """Hide the selected finding for this session without changing files."""
        finding = self._selected_doctor_finding()
        if finding is None:
            messagebox.showinfo(
                "Taxonomy Doctor",
                "Select a finding to dismiss.",
                parent=self,
            )
            return
        self._dismissed_finding_ids.add(finding.finding_id)
        self._doctor_findings = [
            f for f in self._doctor_findings if f.finding_id != finding.finding_id
        ]
        self._populate_doctor_tree()

    def _resolve_new_config(self) -> AppConfig | None:
        """Validate dialog inputs and build the updated config, or None on error."""
        updated_dict = self.app_config.model_dump()
        for field, label, var in (
            ("watch_folder", "Scanner Drop Folder", self.watch_var),
            ("documents_root", "Documents Destination Root", self.docs_var),
        ):
            raw = var.get().strip()
            try:
                updated_dict[field] = resolve_folder(absolute_folder(raw))
            except ValueError as e:
                problem = f"{label}: {e}" if raw else f"{label} cannot be empty."
                messagebox.showerror("Configuration Error", problem, parent=self)
                return None

        try:
            updated_dict["gemini_model"] = self.model_var.get().strip()
            updated_dict["fallback_folder"] = self.fallback_var.get().strip()
            updated_dict["dry_run"] = self.dry_run_var.get()
            updated_dict["start_on_boot"] = self.autorun_var.get()
            updated_dict["ocr_enabled"] = self.ocr_var.get()
            updated_dict["rag_memory_enabled"] = self.rag_memory_var.get()
            new_cfg = AppConfig(**updated_dict)
            new_cfg.ensure_directories()
        except (ValueError, OSError) as e:
            problem = str(e)
            if isinstance(e, ValidationError):  # its text is written for programmers
                problem = "\n".join(
                    error["msg"].removeprefix("Value error, ") for error in e.errors()
                )
            messagebox.showerror("Configuration Error", problem, parent=self)
            return None
        return new_cfg

    def _persist_config_with_key_rollback(
        self, new_cfg: AppConfig, new_key: str, prior_key: str | None
    ) -> AppConfig | None:
        """Persist *new_cfg*, rolling back the saved credential on failure.

        Reloads the on-disk config inside the lock and overlays only the fields
        that the user changed in this dialog, so a concurrent CLI mutation is
        not silently reverted by the dialog's stale snapshot. Returns the config
        for the running app, which keeps every value that the dialog shows (or
        None on failure).
        """
        try:
            op_lock = get_default_app_dir() / OPERATIONS_LOCK_FILENAME
            with interprocess_file_lock(op_lock):
                try:
                    disk_cfg = load_config(strict=True)
                except ValueError:
                    disk_cfg = new_cfg
                shown = {f: getattr(new_cfg, f) for f in _DIALOG_MANAGED_FIELDS}
                before = self.app_config.model_dump()
                for field in ("watch_folder", "documents_root"):
                    before[field] = resolve_folder(before[field])
                # Autorun is read from the system, not from the config.
                changed = {
                    field: value
                    for field, value in shown.items()
                    if field == "start_on_boot" or value != before[field]
                }
                stored = disk_cfg.model_dump()
                session_cfg = AppConfig(**stored | shown)
                save_config(AppConfig(**stored | changed))
            return session_cfg
        except (OSError, ValueError) as e:
            # Roll back the credential so the vault does not disagree with the
            # config that failed to persist.
            if new_key:
                with contextlib.suppress(OSError, ValueError):
                    if prior_key:
                        set_api_key(prior_key)
                    else:
                        delete_api_key()
            messagebox.showerror(
                "Save Error", f"Failed to save config file: {e}", parent=self
            )
            return None

    def _apply_system_integrations(self, new_cfg: AppConfig) -> tuple[bool, bool, bool]:
        """Reconcile OS state; returns (autorun_ok, menu_ok, ocr_menu_ok)."""
        autorun_ok = True
        try:
            if self.autorun_var.get():
                autorun_ok = enable_autorun()
            else:
                autorun_ok = disable_autorun()
        except OSError as e:
            logger.warning("Could not update autorun setting: %s", e)
            autorun_ok = False
        if not autorun_ok:
            # Reconcile the persisted flag with the real OS state.
            actual_autorun = is_autorun_enabled()
            if new_cfg.start_on_boot != actual_autorun:
                new_cfg.start_on_boot = actual_autorun
                try:
                    op_lock = get_default_app_dir() / OPERATIONS_LOCK_FILENAME
                    with interprocess_file_lock(op_lock):
                        try:
                            disk_cfg = load_config(strict=True)
                        except ValueError:
                            disk_cfg = new_cfg
                        disk_cfg.start_on_boot = actual_autorun
                        save_config(disk_cfg)
                except OSError as e:
                    # F32: never silently diverge config.json from OS state.
                    logger.warning(
                        "Could not persist reconciled start_on_boot setting: %s", e
                    )

        try:
            if self.context_menu_var.get():
                context_menu_ok = enable_context_menu()
            else:
                context_menu_ok = disable_context_menu()
            if not context_menu_ok:
                logger.warning("Could not update context menu setting.")
        except OSError as e:
            logger.warning("Could not update context menu setting: %s", e)
            context_menu_ok = False

        ocr_menu_ok = True
        try:
            if self.ocr_menu_var.get():
                ocr_menu_ok = enable_ocr_menu()
            elif is_ocr_menu_enabled():
                ocr_menu_ok = disable_ocr_menu()
            if not ocr_menu_ok:
                logger.warning("Could not update OCR context menu setting.")
        except OSError as e:
            logger.warning("Could not update OCR context menu setting: %s", e)
            ocr_menu_ok = False
        return autorun_ok, context_menu_ok, ocr_menu_ok

    def on_save(self) -> None:
        """Validate inputs, save configuration and credentials, and notify."""
        new_cfg = self._resolve_new_config()
        if new_cfg is None:
            return

        new_key = self.api_key_var.get().strip()
        prior_key: str | None = None
        if new_key:
            prior_key = get_api_key(include_env=False)
            try:
                set_api_key(new_key)
            except (ValueError, OSError) as e:
                messagebox.showerror(
                    "API Key Error", f"Failed to save API key: {e}", parent=self
                )
                return

        saved_cfg = self._persist_config_with_key_rollback(new_cfg, new_key, prior_key)
        if saved_cfg is None:
            return
        new_cfg = saved_cfg

        autorun_ok, context_menu_ok, ocr_menu_ok = self._apply_system_integrations(
            new_cfg
        )

        self.app_config = new_cfg
        applied = True
        try:
            # First: it takes back the scans that wait with the old settings.
            if self.on_applied is not None:
                self.on_applied(new_cfg)
            # A Drop Zone opened here can have a pipeline that the app does not know.
            if self._pipeline is not None and self._pipeline.config is not new_cfg:
                self._pipeline.update_config(new_cfg)
        except Exception as e:  # noqa: BLE001
            logger.error("The running app could not take over the settings: %s", e)
            applied = False

        if not applied:
            show_toast(
                "ScanSort Settings",
                "Settings saved, but the running monitor could not take them over. "
                "Restart ScanSort to apply them.",
            )
        elif context_menu_ok and autorun_ok and ocr_menu_ok:
            show_toast("ScanSort Settings", "Settings saved and applied successfully.")
        else:
            show_toast(
                "ScanSort Settings",
                "Settings saved, but some system integrations could not be updated.",
            )
        self.destroy()

    def _open_drop_zone(self) -> None:
        from scansort.ui.drop_zone import open_drop_zone_window

        if self._pipeline is None:
            from scansort.pipeline.coordinator import ScanSortPipeline

            self._pipeline = ScanSortPipeline(self.app_config)
        open_drop_zone_window(
            master=self, config=self.app_config, pipeline=self._pipeline
        )
