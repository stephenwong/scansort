"""Unit tests for scansort.ui.settings module."""

import contextlib
import os
import queue
import threading
import tkinter as tk
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scansort.core.config import (
    AppConfig,
    get_default_config_path,
    load_config,
    save_config,
)
from scansort.ui import drop_zone
from scansort.ui.settings import SettingsDialog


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


def test_settings_dialog_initialization(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Documents"
    inbox.mkdir()
    docs.mkdir()

    cfg = AppConfig(
        watch_folder=inbox,
        documents_root=docs,
        fallback_folder="_Review_Needed",
        gemini_model="gemini-3.1-flash-lite",
        dry_run=True,
    )

    with (
        patch(
            "scansort.ui.settings.get_api_key",
            return_value="AIzaSyDummyKey1234567890abcdef",
        ),
        patch("scansort.ui.settings.is_autorun_enabled", return_value=True),
        patch("scansort.ui.settings.is_context_menu_enabled", return_value=True),
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg)

        assert dialog.watch_var.get() == str(inbox)
        assert dialog.docs_var.get() == str(docs)
        assert dialog.model_var.get() == "gemini-3.1-flash-lite"
        assert dialog.fallback_var.get() == "_Review_Needed"
        assert dialog.dry_run_var.get() is True
        assert dialog.autorun_var.get() is True
        assert dialog.context_menu_var.get() is True
        dialog.destroy()


def test_settings_dialog_treeview_population(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Documents"
    (docs / "Finances" / "Banking").mkdir(parents=True)
    inbox.mkdir()

    cfg = AppConfig(watch_folder=inbox, documents_root=docs)

    dialog = SettingsDialog(master=tk_root, config=cfg)
    dialog.refresh_taxonomy_tree()

    # Verify root nodes in Treeview
    children = dialog.tree.get_children()
    assert len(children) >= 1
    dialog.destroy()


def test_settings_dialog_save_success(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Documents"
    inbox.mkdir()
    docs.mkdir()

    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    on_applied_mock = MagicMock()

    with (
        patch("scansort.ui.settings.save_config") as mock_save_cfg,
        patch("scansort.ui.settings.set_api_key") as mock_set_key,
        patch("scansort.ui.settings.enable_autorun") as mock_enable_autorun,
        patch("scansort.ui.settings.show_toast") as mock_toast,
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg, on_applied=on_applied_mock)
        dialog.api_key_var.set("AIzaSyNewKeyUpdated1234567890abcdef")
        dialog.autorun_var.set(True)
        dialog.dry_run_var.set(False)

        dialog.on_save()

        mock_set_key.assert_called_once_with("AIzaSyNewKeyUpdated1234567890abcdef")
        mock_save_cfg.assert_called_once()
        mock_enable_autorun.assert_called_once()
        on_applied_mock.assert_called_once()
        mock_toast.assert_called_once()


def test_settings_dialog_save_validation_error(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()

    # Same folder for watch and docs (illegal)
    cfg = AppConfig(watch_folder=inbox, documents_root=tmp_path / "Docs")

    with patch("tkinter.messagebox.showerror") as mock_error:
        dialog = SettingsDialog(master=tk_root, config=cfg)
        dialog.docs_var.set(str(inbox))  # illegal: same as watch folder

        dialog.on_save()
        mock_error.assert_called_once()
        dialog.destroy()


def test_settings_dialog_rejects_a_folder_without_a_full_path(tk_root, tmp_path: Path):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    with (
        patch("tkinter.messagebox.showerror") as mock_error,
        patch("scansort.ui.settings.save_config") as mock_save,
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg)
        dialog.docs_var.set("Docs")
        dialog.on_save()
        dialog.destroy()
    mock_save.assert_not_called()
    mock_error.assert_called_once()
    assert mock_error.call_args.args[1] == (
        "Documents Destination Root: folder must be a full path, got 'Docs'"
    )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        (
            "fallback_var",
            "..",
            "fallback_folder cannot contain absolute paths or '..' traversal segments",
        ),
        (
            "watch_var",
            "{docs}",
            "watch_folder and documents_root cannot be the same directory "
            "or contain each other",
        ),
    ],
)
def test_settings_dialog_explains_an_invalid_value_in_plain_words(
    tk_root, tmp_path: Path, field: str, value: str, message: str
):
    docs = tmp_path / "Docs"
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=docs)
    dialog = SettingsDialog(master=tk_root, config=cfg)
    getattr(dialog, field).set(value.format(docs=docs))
    with patch("tkinter.messagebox.showerror") as mock_error:
        dialog.on_save()
    mock_error.assert_called_once_with("Configuration Error", message, parent=dialog)
    dialog.destroy()


def test_settings_dialog_save_expands_the_home_folder(tk_root, tmp_path: Path):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    with (
        patch("scansort.ui.settings.save_config") as mock_save,
        patch("scansort.ui.settings.show_toast"),
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg)
        dialog.docs_var.set("~/Documents")
        dialog.on_save()
    saved = mock_save.call_args_list[0].args[0]
    assert saved.documents_root == Path.home() / "Documents"


def test_settings_dialog_save_over_a_damaged_file_keeps_the_running_settings(
    tk_root, tmp_path: Path
):
    """Fields the dialog does not show must not fall back to the defaults."""
    cfg_file = get_default_config_path()
    cfg_file.parent.mkdir(parents=True)
    cfg_file.write_text('{"max_folder_depth": 7,}', encoding="utf-8")
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox",
        documents_root=tmp_path / "Docs",
        max_folder_depth=7,
    )
    with patch("scansort.ui.settings.show_toast"):
        dialog = SettingsDialog(master=tk_root, config=cfg)
        dialog.on_save()
    assert load_config(cfg_file).max_folder_depth == 7


def test_settings_dialog_toggle_show_key(tk_root, tmp_path: Path):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    dialog = SettingsDialog(master=tk_root, config=cfg)
    assert dialog.key_entry.cget("show") == "*"
    dialog.show_key_var.set(True)
    dialog._toggle_show_key()
    assert dialog.key_entry.cget("show") == ""
    dialog.show_key_var.set(False)
    dialog._toggle_show_key()
    assert dialog.key_entry.cget("show") == "*"
    dialog.destroy()


def test_settings_dialog_browse_buttons(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()

    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    dialog = SettingsDialog(master=tk_root, config=cfg)

    new_inbox = tmp_path / "NewInbox"
    new_inbox.mkdir()
    with patch("tkinter.filedialog.askdirectory", return_value=str(new_inbox)):
        dialog._browse_watch_folder()
        assert dialog.watch_var.get() == str(new_inbox)

    new_docs = tmp_path / "NewDocs"
    new_docs.mkdir()
    with patch("tkinter.filedialog.askdirectory", return_value=str(new_docs)):
        dialog._browse_docs_folder()
        assert dialog.docs_var.get() == str(new_docs)

    dialog.destroy()


def test_settings_dialog_save_key_and_config_errors(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)

    # 1. API key error
    with (
        patch("tkinter.messagebox.showerror") as mock_error,
        patch("scansort.ui.settings.set_api_key", side_effect=OSError("Vault locked")),
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg)
        dialog.api_key_var.set("AIzaSyTestKey1234567890abcdef")
        dialog.on_save()
        mock_error.assert_called_once()
        dialog.destroy()

    # 2. Config save error
    with (
        patch("tkinter.messagebox.showerror") as mock_error,
        patch("scansort.ui.settings.save_config", side_effect=OSError("Disk full")),
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg)
        dialog.on_save()
        mock_error.assert_called_once()
        dialog.destroy()


def test_settings_dialog_disable_autorun(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)

    with (
        patch("scansort.ui.settings.save_config") as mock_save,
        patch("scansort.ui.settings.disable_autorun") as mock_disable,
        patch("scansort.ui.settings.show_toast"),
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg)
        dialog.autorun_var.set(False)
        dialog.on_save()
        mock_disable.assert_called_once()
        mock_save.assert_called_once()
        assert mock_save.call_args[0][0].start_on_boot is False


def test_open_settings_dialog_singleton(tmp_path: Path):
    import scansort.ui.settings as settings_mod
    from scansort.ui.settings import open_settings_dialog

    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)

    dialog1 = open_settings_dialog(config=cfg)
    assert dialog1 is not None
    assert settings_mod._ACTIVE_DIALOG_INSTANCE is dialog1

    # Second call reuses and focuses the same instance
    dialog2 = open_settings_dialog(config=cfg)
    assert dialog2 is dialog1

    dialog1.destroy()
    assert settings_mod._ACTIVE_DIALOG_INSTANCE is None


def test_register_or_existing_discards_racing_loser(tk_root, tmp_path: Path):
    """A dialog constructed during a race is discarded for the live instance."""
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)

    winner = SettingsDialog(master=tk_root, config=cfg)
    SettingsDialog._set_instance(winner)
    loser = SettingsDialog(master=tk_root, config=cfg)

    result = SettingsDialog.register_or_existing(loser)

    assert result is winner
    assert not loser.winfo_exists()
    winner.destroy()


def test_settings_dialog_rejects_empty_paths(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)

    dialog = SettingsDialog(master=tk_root, config=cfg)
    with patch("tkinter.messagebox.showerror") as mock_error:
        # Empty watch folder
        dialog.watch_var.set("   ")
        dialog.on_save()
        mock_error.assert_called_once()
        assert mock_error.call_args[0][1] == "Scanner Drop Folder cannot be empty."

        mock_error.reset_mock()
        # Reset watch, empty docs root
        dialog.watch_var.set(str(inbox))
        dialog.docs_var.set("")
        dialog.on_save()
        mock_error.assert_called_once()
        assert mock_error.call_args[0][1] == (
            "Documents Destination Root cannot be empty."
        )
    dialog.destroy()


def test_settings_dialog_context_menu_toggle(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)

    with (
        patch("scansort.ui.settings.save_config"),
        patch("scansort.ui.settings.enable_context_menu") as mock_enable,
        patch("scansort.ui.settings.disable_context_menu") as mock_disable,
        patch("scansort.ui.settings.show_toast"),
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg)

        # Enable context menu
        dialog.context_menu_var.set(True)
        dialog.on_save()
        mock_enable.assert_called_once()

        # Disable context menu
        dialog = SettingsDialog(master=tk_root, config=cfg)
        dialog.context_menu_var.set(False)
        dialog.on_save()
        mock_disable.assert_called_once()


def test_settings_dialog_context_menu_failure_toast(tk_root, tmp_path: Path):
    """A failed context-menu toggle surfaces to the user instead of a plain success toast."""
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)

    with (
        patch("scansort.ui.settings.save_config"),
        patch("scansort.ui.settings.enable_context_menu", return_value=False),
        patch("scansort.ui.settings.show_toast") as mock_toast,
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg)
        dialog.context_menu_var.set(True)
        dialog.on_save()
        dialog.destroy()

    messages = " | ".join(str(c.args[1]) for c in mock_toast.call_args_list)
    assert "could not be updated" in messages


def test_settings_dialog_ocr_toggles(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)

    with (
        patch("scansort.ui.settings.save_config") as mock_save,
        patch("scansort.ui.settings.enable_ocr_menu") as mock_enable,
        patch("scansort.ui.settings.is_ocr_menu_enabled", return_value=False),
        patch("scansort.ui.settings.is_context_menu_enabled", return_value=False),
        patch("scansort.ui.settings.disable_context_menu"),
        patch("scansort.ui.settings.is_autorun_enabled", return_value=False),
        patch("scansort.ui.settings.disable_autorun"),
        patch("scansort.ui.settings.show_toast"),
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg)
        dialog.ocr_var.set(True)
        dialog.ocr_menu_var.set(True)
        dialog.on_save()

    mock_enable.assert_called_once()
    assert mock_save.call_args.args[0].ocr_enabled is True


def test_settings_dialog_ocr_menu_disable_when_enabled(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)

    with (
        patch("scansort.ui.settings.save_config"),
        patch("scansort.ui.settings.disable_ocr_menu") as mock_disable,
        patch("scansort.ui.settings.is_ocr_menu_enabled", return_value=True),
        patch("scansort.ui.settings.is_context_menu_enabled", return_value=False),
        patch("scansort.ui.settings.disable_context_menu"),
        patch("scansort.ui.settings.is_autorun_enabled", return_value=False),
        patch("scansort.ui.settings.disable_autorun"),
        patch("scansort.ui.settings.show_toast"),
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg)
        dialog.ocr_menu_var.set(False)
        dialog.on_save()

    mock_disable.assert_called_once()


def test_settings_dialog_open_drop_zone(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)

    # With a pipeline of its own, Exit would cut off the Drop Zone's batch.
    pipeline = MagicMock()
    dialog = SettingsDialog(master=tk_root, config=cfg, pipeline=pipeline)
    with patch("scansort.ui.drop_zone.open_drop_zone_window") as mock_open:
        dialog._open_drop_zone()
        mock_open.assert_called_once_with(
            master=dialog, config=dialog.app_config, pipeline=pipeline
        )
    dialog.destroy()


def test_settings_autorun_failure_reconciles_saved_flag(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)

    with (
        patch("scansort.ui.settings.save_config") as mock_save,
        patch("scansort.ui.settings.enable_autorun", return_value=False),
        patch("scansort.ui.settings.is_autorun_enabled", return_value=False),
        patch("scansort.ui.settings.show_toast"),
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg)
        dialog.autorun_var.set(True)
        dialog.on_save()

    saved_cfgs = [call.args[0] for call in mock_save.call_args_list]
    assert saved_cfgs[-1].start_on_boot is False


def test_open_settings_dialog_after_dead_instance(tmp_path: Path):
    import tkinter as tk

    import scansort.ui.settings as settings_mod
    from scansort.ui.settings import open_settings_dialog

    dead = MagicMock()
    dead.winfo_exists.side_effect = tk.TclError("application has been destroyed")
    settings_mod._ACTIVE_DIALOG_INSTANCE = dead

    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)

    dialog = open_settings_dialog(config=cfg)
    assert dialog is not dead
    assert settings_mod._ACTIVE_DIALOG_INSTANCE is dialog
    dialog.destroy()


def test_settings_destroy_twice_is_safe(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    dialog = SettingsDialog(master=tk_root, config=cfg)
    dialog.destroy()
    dialog.destroy()


def _doctor_report():
    from scansort.classification.doctor import (
        ACTION_CREATE_FOLDER,
        ACTION_NONE,
        KIND_OVERBROAD_FOLDER,
        KIND_REVIEW_CLUSTER,
        SEVERITY_LOW,
        SEVERITY_MEDIUM,
        DoctorFinding,
        DoctorReport,
    )

    return DoctorReport(
        folders=["Misc"],
        findings=[
            DoctorFinding(
                kind=KIND_REVIEW_CLUSTER,
                severity=SEVERITY_MEDIUM,
                message="Recurring theme 'Pet_Insurance'",
                action=ACTION_CREATE_FOLDER,
                target_folder="Pet_Insurance",
                keywords=["pet"],
            ),
            DoctorFinding(
                kind=KIND_OVERBROAD_FOLDER,
                severity=SEVERITY_LOW,
                message="Over-broad folder 'Misc'",
                action=ACTION_NONE,
                primary_folder="Misc",
            ),
        ],
    )


def test_settings_dialog_doctor_run_populate_and_dismiss(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    dialog = SettingsDialog(master=tk_root, config=cfg)

    with patch("scansort.ui.settings.run_doctor", return_value=_doctor_report()):
        dialog.run_taxonomy_doctor()

    assert len(dialog._doctor_findings) == 2
    assert len(dialog.doctor_tree.get_children()) == 2

    dialog.doctor_tree.selection_set("0")
    dialog.dismiss_selected_doctor_finding()
    assert len(dialog._doctor_findings) == 1
    assert len(dialog.doctor_tree.get_children()) == 1
    dialog.destroy()


def test_settings_dialog_doctor_approve_action(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    dialog = SettingsDialog(master=tk_root, config=cfg)

    with (
        patch("scansort.ui.settings.run_doctor", return_value=_doctor_report()),
        patch(
            "scansort.ui.settings.apply_doctor_action",
            return_value="Created destination folder 'Pet_Insurance'",
        ) as mock_apply,
        patch("scansort.ui.settings.show_toast") as mock_toast,
        patch("scansort.ui.settings.run_rescan"),
    ):
        dialog.run_taxonomy_doctor()
        dialog.doctor_tree.selection_set("0")
        dialog.approve_selected_doctor_finding()

    mock_apply.assert_called_once()
    assert mock_apply.call_args.args[0].target_folder == "Pet_Insurance"
    mock_toast.assert_called_once()
    dialog.destroy()


def test_settings_dialog_doctor_approve_without_selection(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    dialog = SettingsDialog(master=tk_root, config=cfg)

    with patch("tkinter.messagebox.showinfo") as mock_info:
        dialog.approve_selected_doctor_finding()
    mock_info.assert_called_once()
    dialog.destroy()


def test_settings_dialog_doctor_run_error_surfaces(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    dialog = SettingsDialog(master=tk_root, config=cfg)

    with (
        patch("scansort.ui.settings.run_doctor", side_effect=ValueError("bad root")),
        patch("tkinter.messagebox.showerror") as mock_error,
    ):
        dialog.run_taxonomy_doctor()
    mock_error.assert_called_once()
    dialog.destroy()


def test_open_settings_dialog_doctor_runs_analysis(tk_root, tmp_path: Path):
    from scansort.ui.settings import open_settings_dialog

    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)

    with patch(
        "scansort.ui.settings.run_doctor", return_value=_doctor_report()
    ) as mock_run:
        dialog = open_settings_dialog(config=cfg, doctor=True)
        dialog.withdraw()
        dialog.update()
    assert mock_run.call_count == 1
    assert dialog._doctor_findings
    dialog.destroy()


def test_doctor_message_waits_until_the_window_is_registered(tmp_path: Path):
    """While the message is open, a second click must find this window."""
    from scansort.ui.settings import open_settings_dialog

    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "usb")
    registered = []
    with patch(
        "tkinter.messagebox.showerror",
        side_effect=lambda *_args, **_kwargs: registered.append(
            SettingsDialog._instance()
        ),
    ):
        dialog = open_settings_dialog(config=cfg, doctor=True)
        dialog.withdraw()
        dialog.update()
    assert registered == [dialog]
    dialog.destroy()


def test_open_settings_dialog_doctor_runs_on_existing_instance(tmp_path: Path):
    from scansort.ui.settings import open_settings_dialog

    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)

    dialog = open_settings_dialog(config=cfg)
    with patch(
        "scansort.ui.settings.run_doctor", return_value=_doctor_report()
    ) as mock_run:
        again = open_settings_dialog(config=cfg, doctor=True)
        assert again is dialog
        # The queued after(0, ...) callback runs when the event loop updates.
        dialog.update()
    assert mock_run.call_count == 1
    dialog.destroy()


def test_settings_dialog_doctor_empty_root_does_not_scan(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    dialog = SettingsDialog(master=tk_root, config=cfg)

    dialog.docs_var.set("   ")
    with (
        patch("scansort.ui.settings.run_doctor") as mock_run,
        patch("tkinter.messagebox.showerror") as mock_error,
    ):
        dialog.run_taxonomy_doctor()

    mock_run.assert_not_called()
    mock_error.assert_called_once()
    assert dialog._doctor_findings == []
    assert dialog._doctor_root is None
    dialog.destroy()


def test_settings_dialog_doctor_reports_a_missing_folder(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "usb_drive"
    inbox.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    dialog = SettingsDialog(master=tk_root, config=cfg)

    with (
        patch("scansort.ui.settings.run_doctor") as mock_run,
        patch("tkinter.messagebox.showerror") as mock_error,
    ):
        dialog.run_taxonomy_doctor()

    mock_run.assert_not_called()
    mock_error.assert_called_once()
    assert str(docs) in mock_error.call_args.args[1]
    dialog.destroy()


def test_settings_dialog_lists_and_checks_a_folder_given_by_a_variable(
    tk_root, tmp_path: Path, monkeypatch
):
    """Save accepts this text too."""
    docs = tmp_path / "Docs"
    (docs / "Finances").mkdir(parents=True)
    monkeypatch.setenv("MYDOCS", str(docs))
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Old")
    dialog = SettingsDialog(master=tk_root, config=cfg)
    dialog.docs_var.set("$MYDOCS")

    dialog.refresh_taxonomy_tree()
    with patch(
        "scansort.ui.settings.run_doctor", return_value=_doctor_report()
    ) as mock_run:
        dialog.run_taxonomy_doctor()

    shown = [dialog.tree.item(i, "text") for i in dialog.tree.get_children()]
    assert shown == ["Finances"]
    assert mock_run.call_args.args[0].documents_root == docs.resolve()
    dialog.destroy()


def test_settings_dialog_doctor_approve_uses_analyzed_root(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs_a = tmp_path / "DocsA"
    docs_b = tmp_path / "DocsB"
    inbox.mkdir()
    docs_a.mkdir()
    docs_b.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs_a)
    dialog = SettingsDialog(master=tk_root, config=cfg)

    with patch("scansort.ui.settings.run_doctor", return_value=_doctor_report()):
        dialog.run_taxonomy_doctor()

    # The user edits the documents field after the analysis was computed.
    dialog.docs_var.set(str(docs_b))
    dialog.doctor_tree.selection_set("0")
    with (
        patch(
            "scansort.ui.settings.apply_doctor_action", return_value="ok"
        ) as mock_apply,
        patch("scansort.ui.settings.run_rescan"),
    ):
        dialog.approve_selected_doctor_finding()

    assert mock_apply.call_args.args[1].documents_root == docs_a.resolve()
    dialog.destroy()


def test_doctor_approve_in_another_folder_rescans_the_saved_one(
    tk_root, tmp_path: Path, cfg, no_toasts
):
    """The rewritten folder list belongs to the running classifier."""
    unsaved = tmp_path / "Unsaved"
    unsaved.mkdir()
    dialog = SettingsDialog(master=tk_root, config=cfg)
    dialog.docs_var.set(str(unsaved))
    with (
        patch("scansort.ui.settings.run_doctor", return_value=_doctor_report()),
        patch("scansort.ui.settings.apply_doctor_action", return_value="ok"),
        patch("scansort.ui.settings.run_rescan") as mock_rescan,
    ):
        dialog.run_taxonomy_doctor()
        dialog.doctor_tree.selection_set("0")
        dialog.approve_selected_doctor_finding()
    mock_rescan.assert_called_once_with(cfg)
    dialog.destroy()


def test_settings_dialog_doctor_dismiss_persists_across_rerun(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    dialog = SettingsDialog(master=tk_root, config=cfg)

    with patch("scansort.ui.settings.run_doctor", return_value=_doctor_report()):
        dialog.run_taxonomy_doctor()
    dialog.doctor_tree.selection_set("0")
    dismissed_id = dialog._doctor_findings[0].finding_id
    dialog.dismiss_selected_doctor_finding()

    with patch("scansort.ui.settings.run_doctor", return_value=_doctor_report()):
        dialog.run_taxonomy_doctor()

    assert all(f.finding_id != dismissed_id for f in dialog._doctor_findings)
    dialog.destroy()


def test_settings_rag_memory_toggle_persists(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Documents"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs, rag_memory_enabled=True)

    with (
        patch("scansort.ui.settings.load_config", return_value=cfg),
        patch("scansort.ui.settings.save_config") as mock_save,
        patch("scansort.ui.settings.set_api_key"),
        patch("scansort.ui.settings.enable_autorun", return_value=True),
        patch("scansort.ui.settings.disable_autorun", return_value=True),
        patch("scansort.ui.settings.enable_context_menu", return_value=True),
        patch("scansort.ui.settings.disable_context_menu", return_value=True),
        patch("scansort.ui.settings.enable_ocr_menu", return_value=True),
        patch("scansort.ui.settings.disable_ocr_menu", return_value=True),
        patch("scansort.ui.settings.is_autorun_enabled", return_value=False),
        patch("scansort.ui.settings.is_context_menu_enabled", return_value=False),
        patch("scansort.ui.settings.is_ocr_menu_enabled", return_value=False),
        patch("scansort.ui.settings.show_toast"),
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg)
        assert dialog.rag_memory_var.get() is True
        dialog.rag_memory_var.set(False)
        dialog.on_save()

    saved = mock_save.call_args.args[0]
    assert saved.rag_memory_enabled is False


def test_settings_save_merges_non_dialog_fields_from_disk(tk_root, tmp_path: Path):
    """A concurrent CLI change to a non-dialog field must survive a dialog save."""
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Documents"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs, max_folder_depth=3)
    disk_cfg = cfg.model_copy(update={"max_folder_depth": 5})

    with (
        patch("scansort.ui.settings.load_config", return_value=disk_cfg),
        patch("scansort.ui.settings.save_config") as mock_save,
        patch("scansort.ui.settings.set_api_key"),
        patch("scansort.ui.settings.enable_autorun", return_value=True),
        patch("scansort.ui.settings.disable_autorun", return_value=True),
        patch("scansort.ui.settings.enable_context_menu", return_value=True),
        patch("scansort.ui.settings.disable_context_menu", return_value=True),
        patch("scansort.ui.settings.enable_ocr_menu", return_value=True),
        patch("scansort.ui.settings.disable_ocr_menu", return_value=True),
        patch("scansort.ui.settings.is_autorun_enabled", return_value=False),
        patch("scansort.ui.settings.is_context_menu_enabled", return_value=False),
        patch("scansort.ui.settings.is_ocr_menu_enabled", return_value=False),
        patch("scansort.ui.settings.show_toast"),
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg)
        dialog.on_save()

    saved = mock_save.call_args.args[0]
    assert saved.max_folder_depth == 5


def test_settings_memory_group_defaults(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Documents"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs, rag_memory_enabled=True)
    summary = {
        "examples": 412,
        "calibrated_folders": {},
        "last_learned": None,
        "db_path": "db",
    }
    with patch("scansort.classification.memory.memory_summary", return_value=summary):
        dialog = SettingsDialog(master=tk_root, config=cfg)
        assert dialog.memory_count_var.get() == "412 examples learned"
        dialog.destroy()
    cfg_off = AppConfig(
        watch_folder=inbox, documents_root=docs, rag_memory_enabled=False
    )
    dialog = SettingsDialog(master=tk_root, config=cfg_off)
    assert dialog.memory_count_var.get() == "Memory is off"
    dialog.destroy()


def test_settings_memory_clear_confirms_and_clears(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Documents"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    dialog = SettingsDialog(master=tk_root, config=cfg)
    with (
        patch("tkinter.messagebox.askyesno", return_value=True),
        patch("scansort.classification.memory.MemoryStore") as mock_store,
    ):
        dialog._clear_memory()
        mock_store.return_value.clear.assert_called_once()
    dialog.destroy()


def test_settings_memory_clear_declined_does_nothing(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Documents"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    dialog = SettingsDialog(master=tk_root, config=cfg)
    with (
        patch("tkinter.messagebox.askyesno", return_value=False),
        patch("scansort.classification.memory.MemoryStore") as mock_store,
    ):
        dialog._clear_memory()
        mock_store.assert_not_called()
    dialog.destroy()


def test_settings_memory_count_unavailable_on_error(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Documents"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs, rag_memory_enabled=True)
    with patch(
        "scansort.classification.memory.memory_summary",
        side_effect=RuntimeError("locked"),
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg)
        assert dialog.memory_count_var.get() == "Memory status unavailable"
        dialog.destroy()


def test_settings_memory_clear_error_shows_error(tk_root, tmp_path: Path):
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Documents"
    inbox.mkdir()
    docs.mkdir()
    cfg = AppConfig(watch_folder=inbox, documents_root=docs)
    dialog = SettingsDialog(master=tk_root, config=cfg)
    with (
        patch("tkinter.messagebox.askyesno", return_value=True),
        patch(
            "scansort.classification.memory.MemoryStore",
            side_effect=RuntimeError("disk full"),
        ),
        patch("scansort.ui.settings.messagebox.showerror") as mock_err,
    ):
        dialog._clear_memory()
        mock_err.assert_called_once()
    dialog.destroy()


def test_approved_folder_is_known_to_the_running_classifier(tk_root, tmp_path: Path):
    from scansort.classification.taxonomy import FolderMapper

    docs = tmp_path / "Docs"
    (docs / "Medical").mkdir(parents=True)
    app_dir = tmp_path / "app_dir"
    app_dir.mkdir()
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=docs)

    with (
        patch(
            "scansort.classification.taxonomy.get_default_app_dir", return_value=app_dir
        ),
        patch(
            "scansort.classification.doctor.get_default_app_dir", return_value=app_dir
        ),
        patch(
            "scansort.classification.hints.get_default_app_dir", return_value=app_dir
        ),
        patch("scansort.ui.settings.run_doctor", return_value=_doctor_report()),
        patch("scansort.ui.settings.show_toast"),
    ):
        mapper = FolderMapper(docs, max_depth=cfg.max_folder_depth)
        assert mapper.get_taxonomy() == ["Medical"]
        # A minute later, long before the list is read again by itself.
        a_minute_ago = mapper.cache_path.stat().st_mtime - 60
        os.utime(mapper.cache_path, (a_minute_ago, a_minute_ago))
        mapper.get_taxonomy()
        dialog = SettingsDialog(master=tk_root, config=cfg)
        dialog.run_taxonomy_doctor()
        dialog.doctor_tree.selection_set("0")

        dialog.approve_selected_doctor_finding()

        assert mapper.get_taxonomy() == ["Medical", "Pet_Insurance"]
    dialog.destroy()


def test_settings_form_works_while_another_window_is_open(tk_root, tmp_path: Path):
    """Every ScanSort window has its own Tk root; the first one is the default."""
    cfg = AppConfig(
        watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Documents"
    )
    own_root = tk.Tk()
    try:
        dialog = SettingsDialog(master=own_root, config=cfg)
        fields = []
        pending = [dialog]
        while pending:
            widget = pending.pop()
            pending += widget.winfo_children()
            if widget.winfo_class() == "TEntry":
                fields.append(widget)
        (docs_field,) = [f for f in fields if f.get() == str(cfg.documents_root)]
        docs_field.delete(0, tk.END)
        docs_field.insert(0, "typed path")
        assert dialog.docs_var.get() == "typed path"
    finally:
        own_root.destroy()


def test_settings_memory_clear_reports_a_locked_file(
    tk_root, tmp_path: Path, monkeypatch
):
    from scansort.classification.memory import MemoryStore, memory_db_path_for

    monkeypatch.setattr("scansort.ui.settings.get_default_app_dir", lambda: tmp_path)
    store = MemoryStore(memory_db_path_for(tmp_path))
    store.index_record(
        {"sha256": "a" * 64, "status": "SUCCESS", "destination_folder": "Bills"}
    )
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    dialog = SettingsDialog(master=tk_root, config=cfg)
    with (
        patch("tkinter.messagebox.askyesno", return_value=True),
        patch.object(Path, "unlink", side_effect=PermissionError("in use")),
        patch("tkinter.messagebox.showerror") as mock_err,
    ):
        dialog._clear_memory()
    mock_err.assert_called_once()
    assert store.count() == 1
    dialog.destroy()


@pytest.fixture
def cfg(tmp_path: Path) -> AppConfig:
    inbox, docs = tmp_path / "Inbox", tmp_path / "Documents"
    inbox.mkdir()
    docs.mkdir()
    return AppConfig(watch_folder=inbox, documents_root=docs)


@pytest.fixture
def no_toasts():
    with patch("scansort.ui.settings.show_toast") as mock_toast:
        yield mock_toast


@pytest.mark.parametrize("height", [1000, 700])
def test_settings_buttons_are_visible_on_a_small_screen(tk_root, cfg, height: int):
    dialog = SettingsDialog(master=tk_root, config=cfg)
    dialog.withdraw()
    (content,) = dialog.winfo_children()
    # Lay the content out as if the window had this height, without showing it.
    content.pack_forget()
    content.pack_propagate(False)
    for widget in (content, *content.winfo_children()):
        widget.winfo_id()
    content.place(x=0, y=0, width=900, height=height)
    dialog.update()

    (button_bar,) = (
        frame
        for frame in content.winfo_children()
        if any(
            w.winfo_class() == "TButton" and w.cget("text") == "Save & Apply"
            for w in frame.winfo_children()
        )
    )
    assert button_bar.winfo_height() == button_bar.winfo_reqheight()
    assert button_bar.winfo_y() + button_bar.winfo_height() <= height
    dialog.destroy()


@pytest.mark.parametrize("window_open", [True, False])
@pytest.mark.parametrize("from_tray", [True, False])
def test_saved_settings_reach_a_running_drop_zone_batch(
    tk_root, cfg, no_toasts, from_tray: bool, window_open: bool
):
    from scansort.pipeline.coordinator import ScanSortPipeline

    pipeline = ScanSortPipeline(cfg) if from_tray else None
    dialog = SettingsDialog(master=tk_root, config=cfg, pipeline=pipeline)
    dialog._open_drop_zone()
    window = drop_zone._ACTIVE_DROP_ZONE_INSTANCE
    assert window is not None
    batch_pipeline = window.pipeline
    assert from_tray is (batch_pipeline is pipeline)
    if not window_open:
        window.destroy()

    dialog.dry_run_var.set(True)
    dialog.on_save()

    assert batch_pipeline.config.dry_run is True


def test_save_takes_back_waiting_scans_before_the_pipeline_changes(
    tk_root, tmp_path: Path, cfg, no_toasts
):
    """Otherwise the worker files them from the old drop folder as set just now."""
    from scansort.pipeline.coordinator import ScanSortPipeline
    from scansort.pipeline.watcher import DropFolderWatcher
    from scansort.ui.tray import SystemTrayApp

    new_inbox = tmp_path / "NewInbox"
    new_inbox.mkdir()
    (cfg.watch_folder / "scan.pdf").write_bytes(b"%PDF-1.4")
    pipeline = ScanSortPipeline(cfg)
    file_queue: queue.Queue = queue.Queue()
    watcher = DropFolderWatcher(watch_folder=cfg.watch_folder, file_queue=file_queue)
    watcher.rescan()
    assert file_queue.qsize() == 1
    app = SystemTrayApp(
        config=cfg, watcher=watcher, pipeline=pipeline, stop_event=threading.Event()
    )
    waiting: list[int] = []
    real_update = pipeline.update_config

    def _update(config: AppConfig) -> None:
        waiting.append(file_queue.qsize())
        real_update(config)

    dialog = SettingsDialog(
        master=tk_root,
        config=cfg,
        on_applied=app.on_settings_applied,
        pipeline=pipeline,
    )
    dialog.watch_var.set(str(new_inbox))
    with (
        patch.object(pipeline, "update_config", _update),
        patch.object(app, "_offload"),
    ):
        dialog.on_save()

    assert pipeline.config.watch_folder == new_inbox
    assert waiting == [0]  # once, because each update lists all folders


def test_settings_save_keeps_one_time_options_out_of_the_file(
    tk_root, tmp_path: Path, cfg, no_toasts
):
    """``watch --dry-run --watch-folder X`` applies to one run only."""
    save_config(cfg.model_copy(update={"ocr_enabled": True, "start_on_boot": False}))
    stored = get_default_config_path().read_text(encoding="utf-8")
    other = tmp_path / "Other"
    other.mkdir()
    session = cfg.model_copy(update={"dry_run": True, "watch_folder": other})
    applied: list[AppConfig] = []
    dialog = SettingsDialog(master=tk_root, config=session, on_applied=applied.append)

    dialog.api_key_var.set("AIzaSyNewKey")
    with patch("scansort.ui.settings.set_api_key") as mock_set:
        dialog.on_save()

    mock_set.assert_called_once_with("AIzaSyNewKey")
    assert get_default_config_path().read_text(encoding="utf-8") == stored
    # The running session goes on with what the dialog showed.
    assert (applied[0].dry_run, applied[0].watch_folder) == (True, other)


def test_settings_save_stores_only_the_changed_field(tk_root, cfg, no_toasts):
    save_config(cfg)
    dialog = SettingsDialog(master=tk_root, config=cfg)
    save_config(cfg.model_copy(update={"ocr_enabled": True}))  # `scansort config`

    dialog.dry_run_var.set(True)
    dialog.on_save()

    stored = load_config()
    assert (stored.ocr_enabled, stored.dry_run) == (True, True)


def test_settings_save_keeps_the_stored_spelling_of_a_linked_folder(
    tk_root, tmp_path: Path, cfg, no_toasts
):
    link = tmp_path / "Link"
    try:
        link.symlink_to(cfg.documents_root, target_is_directory=True)
    except OSError:
        pytest.skip("symbolic links are not permitted here")
    linked = cfg.model_copy(update={"documents_root": link})
    save_config(linked)
    dialog = SettingsDialog(master=tk_root, config=linked)

    dialog.dry_run_var.set(True)
    dialog.on_save()

    stored = load_config()
    assert (stored.documents_root, stored.dry_run) == (link, True)


def test_settings_save_hands_a_change_of_a_hidden_field_to_the_running_app(
    tk_root, cfg, no_toasts
):
    applied: list[AppConfig] = []
    dialog = SettingsDialog(master=tk_root, config=cfg, on_applied=applied.append)
    save_config(cfg.model_copy(update={"max_folder_depth": 6}))  # `scansort config`

    dialog.on_save()

    assert applied[0].max_folder_depth == 6


def test_settings_save_stores_the_autorun_state_of_the_system(tk_root, cfg, no_toasts):
    """It can differ from the file, for example after a change in Task Manager."""
    save_config(cfg.model_copy(update={"start_on_boot": True}))
    with (
        patch("scansort.ui.settings.is_autorun_enabled", return_value=False),
        patch("scansort.ui.settings.disable_autorun", return_value=True),
    ):
        dialog = SettingsDialog(
            master=tk_root, config=cfg.model_copy(update={"start_on_boot": False})
        )
        dialog.on_save()
    assert load_config().start_on_boot is False


def test_settings_autorun_failure_does_not_replace_a_damaged_file_by_defaults(
    tk_root, cfg, no_toasts
):
    session = cfg.model_copy(update={"max_folder_depth": 7})
    save_config(session)

    def _damage_the_file() -> bool:
        get_default_config_path().write_text("{", encoding="utf-8")
        return False

    with patch("scansort.ui.settings.enable_autorun", _damage_the_file):
        dialog = SettingsDialog(master=tk_root, config=session)
        dialog.autorun_var.set(True)
        dialog.on_save()

    assert load_config(strict=True).max_folder_depth == 7


def test_settings_window_that_cannot_be_built_leaves_no_root_behind(cfg, monkeypatch):
    """A leftover root would stay the default root and break all other windows."""
    roots = []
    real_init = tk.Tk.__init__

    def _init(self, *args, **kwargs) -> None:
        real_init(self, *args, **kwargs)
        roots.append(self)

    monkeypatch.setattr(tk.Tk, "__init__", _init)
    with (
        patch("scansort.ui.settings.get_api_key", side_effect=OSError("vault")),
        pytest.raises(OSError, match="vault"),
    ):
        SettingsDialog(config=cfg)

    (root,) = roots
    with pytest.raises(tk.TclError):
        root.winfo_exists()


def test_settings_autorun_failure_keeps_a_simultaneous_change(tk_root, cfg, no_toasts):
    save_config(cfg)
    lock_held = False
    saved_under_lock: list[bool] = []

    @contextlib.contextmanager
    def _lock(path):
        nonlocal lock_held
        lock_held = True
        yield
        lock_held = False

    def _save(config):
        saved_under_lock.append(lock_held)
        save_config(config)

    def _enable_while_the_cli_saves() -> bool:
        save_config(load_config().model_copy(update={"max_folder_depth": 6}))
        return False

    with (
        patch("scansort.ui.settings.interprocess_file_lock", _lock),
        patch("scansort.ui.settings.save_config", _save),
        patch("scansort.ui.settings.enable_autorun", _enable_while_the_cli_saves),
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg)
        dialog.autorun_var.set(True)
        dialog.on_save()

    stored = load_config()
    assert (stored.max_folder_depth, stored.start_on_boot) == (6, False)
    assert saved_under_lock == [True, True]


def test_settings_failed_save_does_not_store_the_environment_key(
    tk_root, cfg, monkeypatch
):
    """The key of the environment in the vault would hide later changes of it."""
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyKeyFromEnv")
    dialog = SettingsDialog(master=tk_root, config=cfg)
    dialog.api_key_var.set("AIzaSyTypedKey")
    with (
        patch("scansort.ui.settings.save_config", side_effect=OSError("disk full")),
        patch("scansort.ui.settings.set_api_key") as mock_set,
        patch("scansort.ui.settings.delete_api_key") as mock_delete,
    ):
        dialog.on_save()
    mock_set.assert_called_once_with("AIzaSyTypedKey")
    mock_delete.assert_called_once_with()
    dialog.destroy()


def test_settings_failed_save_restores_the_previous_key(tk_root, cfg):
    vault = {"key": "AIzaSyPreviousKey"}
    used: list[str] = []

    def _set_key(key: str) -> None:
        used.append(key)
        vault["key"] = key

    with (
        patch("scansort.ui.settings.get_api_key", lambda **_kwargs: vault["key"]),
        patch("scansort.ui.settings.set_api_key", _set_key),
        patch("scansort.ui.settings.save_config", side_effect=OSError("disk full")),
        patch("tkinter.messagebox.showerror") as mock_error,
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg)
        dialog.api_key_var.set("AIzaSyTypedKey")
        dialog.on_save()

    assert used == ["AIzaSyTypedKey", "AIzaSyPreviousKey"]
    assert "disk full" in mock_error.call_args.args[1]
    assert dialog.winfo_exists()  # the user can try again
    dialog.destroy()


@pytest.mark.parametrize("outcome", [{"side_effect": OSError}, {"return_value": False}])
@pytest.mark.parametrize("integration", ["autorun", "context_menu", "ocr_menu"])
def test_settings_save_tells_when_windows_refuses_an_integration(
    tk_root, cfg, no_toasts, integration: str, outcome: dict
):
    dialog = SettingsDialog(master=tk_root, config=cfg)
    getattr(dialog, f"{integration}_var").set(True)
    dialog.dry_run_var.set(True)
    with patch(f"scansort.ui.settings.enable_{integration}", **outcome):
        dialog.on_save()

    no_toasts.assert_called_once_with(
        "ScanSort Settings",
        "Settings saved, but some system integrations could not be updated.",
    )
    stored = load_config()
    assert (stored.dry_run, stored.start_on_boot) == (True, False)


def test_settings_autorun_flag_that_cannot_be_corrected_is_logged(
    tk_root, cfg, no_toasts, caplog
):
    dialog = SettingsDialog(master=tk_root, config=cfg)
    dialog.autorun_var.set(True)
    with (
        patch("scansort.ui.settings.enable_autorun", return_value=False),
        patch(
            "scansort.ui.settings.save_config", side_effect=[None, OSError("disk full")]
        ),
    ):
        dialog.on_save()
    assert "start_on_boot setting: disk full" in caplog.text
    assert "could not be updated" in no_toasts.call_args.args[1]


def test_settings_are_stored_although_the_running_app_cannot_apply_them(
    tk_root, cfg, no_toasts, caplog
):
    dialog = SettingsDialog(
        master=tk_root, config=cfg, on_applied=MagicMock(side_effect=OSError("offline"))
    )
    dialog.dry_run_var.set(True)
    dialog.on_save()
    assert load_config().dry_run is True
    assert "offline" in caplog.text
    (message,) = [call.args[1] for call in no_toasts.call_args_list]
    assert "saved" in message
    assert "Restart ScanSort" in message
    assert not dialog.winfo_exists()


def test_settings_save_renews_the_ocr_menu(tk_root, cfg, no_toasts):
    """The entry may still name the folder that ScanSort was moved from."""
    with (
        patch("scansort.ui.settings.is_ocr_menu_enabled", return_value=True),
        patch("scansort.ui.settings.enable_ocr_menu", return_value=True) as mock_enable,
    ):
        dialog = SettingsDialog(master=tk_root, config=cfg)
        dialog.on_save()
    mock_enable.assert_called_once_with()


def test_settings_doctor_ignores_an_unsaved_fallback_folder(tk_root, cfg):
    (cfg.documents_root / "_Review_Needed").mkdir()
    (cfg.documents_root / "Bills").mkdir()
    dialog = SettingsDialog(master=tk_root, config=cfg)
    dialog.fallback_var.set("..")

    with patch(
        "scansort.ui.settings.run_doctor", return_value=_doctor_report()
    ) as mock_run:
        dialog.run_taxonomy_doctor()
    assert mock_run.call_args.args[0].fallback_folder == "_Review_Needed"

    dialog.refresh_taxonomy_tree()
    shown = [dialog.tree.item(i, "text") for i in dialog.tree.get_children()]
    assert shown == ["Bills"]
    dialog.destroy()


def test_settings_doctor_rows_say_what_approve_does(tk_root, cfg):
    from scansort.classification.doctor import (
        ACTION_DELETE_EMPTY,
        ACTION_MERGE_INTO,
        KIND_GHOST_FOLDER,
        KIND_NEAR_DUPLICATE,
        SEVERITY_HIGH,
        DoctorFinding,
    )

    report = _doctor_report()
    report.findings += [
        DoctorFinding(
            kind=KIND_NEAR_DUPLICATE,
            severity=SEVERITY_HIGH,
            message="Similar folders",
            action=ACTION_MERGE_INTO,
            primary_folder="Insurance",
            target_folder="Insurances",
        ),
        DoctorFinding(
            kind=KIND_GHOST_FOLDER,
            severity=SEVERITY_HIGH,
            message="Empty folder",
            action=ACTION_DELETE_EMPTY,
            primary_folder="Old",
        ),
    ]
    dialog = SettingsDialog(master=tk_root, config=cfg)
    with patch("scansort.ui.settings.run_doctor", return_value=report):
        dialog.run_taxonomy_doctor()

    rows = [
        dialog.doctor_tree.set(i, "finding") for i in dialog.doctor_tree.get_children()
    ]
    assert rows == [
        "[create folder 'Pet_Insurance']  Recurring theme 'Pet_Insurance'",
        "Over-broad folder 'Misc'",  # advice only
        "[merge 'Insurance' into 'Insurances']  Similar folders",
        "[remove 'Old' if empty]  Empty folder",
    ]
    dialog.destroy()


def test_settings_doctor_approve_that_fails_changes_nothing(tk_root, cfg, no_toasts):
    preview = cfg.model_copy(update={"dry_run": True})
    dialog = SettingsDialog(master=tk_root, config=preview)
    with patch("scansort.ui.settings.run_doctor", return_value=_doctor_report()):
        dialog.run_taxonomy_doctor()
    dialog.doctor_tree.selection_set("0")

    with patch("tkinter.messagebox.showerror") as mock_error:
        dialog.approve_selected_doctor_finding()

    mock_error.assert_called_once()
    assert "Dry-Run" in mock_error.call_args.args[1]
    no_toasts.assert_not_called()
    assert list(cfg.documents_root.iterdir()) == []
    assert len(dialog.doctor_tree.get_children()) == 2
    dialog.destroy()


def test_settings_doctor_dismiss_without_selection_keeps_the_findings(tk_root, cfg):
    dialog = SettingsDialog(master=tk_root, config=cfg)
    with patch("scansort.ui.settings.run_doctor", return_value=_doctor_report()):
        dialog.run_taxonomy_doctor()
    with patch("tkinter.messagebox.showinfo") as mock_info:
        dialog.dismiss_selected_doctor_finding()
    mock_info.assert_called_once()
    assert mock_info.call_args.args[1] == "Select a finding to dismiss."
    assert len(dialog.doctor_tree.get_children()) == 2
    dialog.destroy()
