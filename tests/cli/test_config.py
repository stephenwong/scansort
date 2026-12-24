"""Unit tests for scansort.cli.config module."""

import json
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scansort import __version__
from scansort.cli.config import _load_config_or_exit, report_outcome
from scansort.cli.root import main_cli
from scansort.core.config import AppConfig
from scansort.core.constants import DEFAULT_GEMINI_MODEL


def test_cli_config_show(capsys):
    with (
        patch(
            "scansort.cli.config.get_api_key",
            return_value="AIzaSyTest1234567890",
        ),
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
    ):
        exit_code = main_cli(["config", "--show"])
        assert exit_code == 0
        captured = capsys.readouterr()
        assert f"Version:           {__version__}" in captured.out
        assert "AIza" in captured.out
        assert "••••••••" in captured.out
        assert "1234567890" not in captured.out


def test_cli_config_set_key():
    with patch("scansort.cli.config.set_api_key") as mock_set:
        exit_code = main_cli(["config", "--set-key", "AIzaSyNewKey12345"])
        assert exit_code == 0
        mock_set.assert_called_once_with("AIzaSyNewKey12345")


def test_cli_config_set_key_error(capsys):
    with patch(
        "scansort.cli.config.set_api_key",
        side_effect=ValueError("Secret key error AIzaSySecret123"),
    ):
        exit_code = main_cli(["config", "--set-key", "AIzaSySecret123"])
        assert exit_code == 1
        captured = capsys.readouterr()
        assert "Error saving Gemini API key" in captured.err
        assert "AIzaSySecret123" not in captured.err


def test_cli_config_autostart_failure():
    with (
        patch("scansort.cli.config.enable_autorun", return_value=False),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        exit_code = main_cli(["config", "--autostart", "enable"])
        assert exit_code == 1
        assert not mock_save.called

    with (
        patch("scansort.cli.config.disable_autorun", return_value=False),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        exit_code = main_cli(["config", "--autostart", "disable"])
        assert exit_code == 1
        assert not mock_save.called


def test_cli_config_update_folders(tmp_path: Path):
    new_watch = tmp_path / "NewInbox"
    new_docs = tmp_path / "NewDocs"

    with patch("scansort.cli.config.save_config") as mock_save:
        assert main_cli(["config", "--watch-folder", str(new_watch)]) == 0
        assert mock_save.call_count == 1
        assert mock_save.call_args[0][0].watch_folder == new_watch.resolve()

        assert main_cli(["config", "--documents-folder", str(new_docs)]) == 0
        assert mock_save.call_count == 2
        assert mock_save.call_args[0][0].documents_root == new_docs.resolve()


def test_cli_config_swap_folders(tmp_path: Path):
    folder_a = tmp_path / "FolderA"
    folder_b = tmp_path / "FolderB"
    initial_cfg = AppConfig(watch_folder=folder_a, documents_root=folder_b)

    with (
        patch("scansort.cli.config.load_config", return_value=initial_cfg),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        # Swapping watch_folder and documents_root in a single CLI command
        exit_code = main_cli(
            [
                "config",
                "--watch-folder",
                str(folder_b),
                "--documents-folder",
                str(folder_a),
            ]
        )
        assert exit_code == 0
        assert mock_save.called
        saved_cfg = mock_save.call_args[0][0]
        assert saved_cfg.watch_folder == folder_b.resolve()
        assert saved_cfg.documents_root == folder_a.resolve()


@pytest.mark.parametrize(
    "action, func_name",
    [
        ("enable", "enable_autorun"),
        ("disable", "disable_autorun"),
    ],
)
def test_cli_config_autostart_toggle(action: str, func_name: str):
    with (
        patch(f"scansort.cli.config.{func_name}", return_value=True) as mock_func,
        patch("scansort.cli.config.save_config"),
    ):
        assert main_cli(["config", "--autostart", action]) == 0
        mock_func.assert_called_once()


def test_cli_config_rejects_regular_files(tmp_path: Path, capsys):
    reg_file = tmp_path / "regular_file.txt"
    reg_file.touch()

    exit_code = main_cli(["config", "--watch-folder", str(reg_file)])
    assert exit_code == 1
    assert "cannot be a regular file" in capsys.readouterr().err

    exit_code = main_cli(["config", "--documents-folder", str(reg_file)])
    assert exit_code == 1
    assert "cannot be a regular file" in capsys.readouterr().err


@pytest.mark.parametrize(
    "flag, other_folder_attr",
    [
        ("--watch-folder", "documents_root"),
        ("--documents-folder", "watch_folder"),
    ],
)
def test_cli_config_rejects_identical_folders(
    tmp_path: Path, capsys, flag: str, other_folder_attr: str
):
    shared = tmp_path / "Shared"
    shared.mkdir()
    kwargs = {
        other_folder_attr: shared,
        (
            "watch_folder"
            if other_folder_attr == "documents_root"
            else "documents_root"
        ): tmp_path / "Other",
    }
    cfg = AppConfig(**kwargs)

    with patch("scansort.cli.config.load_config", return_value=cfg):
        exit_code = main_cli(["config", flag, str(shared)])
        assert exit_code == 1
        assert "cannot be the same directory" in capsys.readouterr().err


def test_cli_config_documents_folder_save_error(tmp_path: Path, capsys):
    folder = tmp_path / "ValidDocs"
    folder.mkdir()

    with patch(
        "scansort.cli.config.save_config",
        side_effect=OSError("Permission denied"),
    ):
        exit_code = main_cli(["config", "--documents-folder", str(folder)])
        assert exit_code == 1
        assert "Error saving configuration" in capsys.readouterr().err


def test_cli_config_autostart_save_error(capsys):
    with (
        patch("scansort.cli.config.enable_autorun", return_value=True),
        patch(
            "scansort.cli.config.save_config",
            side_effect=OSError("Read-only config"),
        ),
    ):
        exit_code = main_cli(["config", "--autostart", "enable"])
        assert exit_code == 1
        assert "Error saving configuration" in capsys.readouterr().err

    with (
        patch("scansort.cli.config.disable_autorun", return_value=True),
        patch(
            "scansort.cli.config.save_config",
            side_effect=OSError("Read-only config"),
        ),
    ):
        exit_code = main_cli(["config", "--autostart", "disable"])
        assert exit_code == 1
        assert "Error saving configuration" in capsys.readouterr().err


def test_cli_config_refuses_semantically_invalid_config_file(tmp_path: Path, capsys):
    """A parseable-but-invalid config must never be reset or persisted."""
    with (
        patch(
            "scansort.cli.config.load_config",
            side_effect=ValueError("bad field"),
        ),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        assert main_cli(["config", "--watch-folder", str(tmp_path / "NewInbox")]) == 1
        assert not mock_save.called
        captured = capsys.readouterr()
        assert "Configuration error" in captured.err


def test_cli_config_nested_watch_folder_rejected(tmp_path: Path, capsys):
    docs_root = tmp_path / "Documents"
    docs_root.mkdir(parents=True)
    initial_cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=docs_root)

    with (
        patch("scansort.cli.config.load_config", return_value=initial_cfg),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        nested = docs_root / "NestedInbox"
        exit_code = main_cli(["config", "--watch-folder", str(nested)])
        assert exit_code == 1
        assert not mock_save.called
        captured = capsys.readouterr()
        assert "Configuration error" in captured.err


def test_cli_config_path(capsys, tmp_path: Path):
    expected_path = tmp_path / "config.json"
    with patch(
        "scansort.cli.config.get_default_config_path", return_value=expected_path
    ):
        exit_code = main_cli(["config", "--path"])
        assert exit_code == 0
        captured = capsys.readouterr()
        assert str(expected_path) in captured.out


def test_cli_config_get(capsys):
    cfg = AppConfig(gemini_model="gemini-3.5-flash-lite", max_folder_depth=4)
    with patch("scansort.cli.config.load_config", return_value=cfg):
        assert main_cli(["config", "--get", "gemini_model"]) == 0
        assert "gemini-3.5-flash-lite" in capsys.readouterr().out

        assert main_cli(["config", "--get", "max_folder_depth"]) == 0
        assert "4" in capsys.readouterr().out


def test_cli_config_get_api_key(capsys):
    with (
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
        patch("scansort.cli.config.get_api_key", return_value="AIzaSyTest1234567890"),
    ):
        assert main_cli(["config", "--get", "gemini_key"]) == 0
        out = capsys.readouterr().out
        assert "AIza" in out
        assert "••••••••" in out
        assert "1234567890" not in out


def test_cli_config_get_unknown_key(capsys):
    with patch("scansort.cli.config.load_config", return_value=AppConfig()):
        assert main_cli(["config", "--get", "unknown_field"]) == 1
        assert "Unknown configuration field" in capsys.readouterr().err


def test_cli_config_set_generic(capsys):
    cfg = AppConfig()
    with (
        patch("scansort.cli.config.load_config", return_value=cfg),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        assert (
            main_cli(["config", "--set", "gemini_model", "gemini-3.5-flash-lite"]) == 0
        )
        assert mock_save.called
        saved_cfg = mock_save.call_args[0][0]
        assert saved_cfg.gemini_model == "gemini-3.5-flash-lite"


def test_cli_config_set_unknown_key(capsys):
    with patch("scansort.cli.config.load_config", return_value=AppConfig()):
        assert main_cli(["config", "--set", "not_a_field", "value"]) == 1
        assert "Unknown configuration field" in capsys.readouterr().err


def test_cli_config_direct_flags(tmp_path: Path, capsys):
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=tmp_path / "Docs")
    with (
        patch("scansort.cli.config.load_config", return_value=cfg),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        exit_code = main_cli(
            [
                "config",
                "--gemini-model",
                "gemini-3.5-flash-lite",
                "--fallback-folder",
                "_Custom_Review",
                "--max-depth",
                "5",
                "--mirror-csv",
                "enable",
                "--auto-update",
                "disable",
                "--update-check-interval",
                "7",
                "--dry-run",
                "enable",
            ]
        )
        assert exit_code == 0
        assert mock_save.called
        saved = mock_save.call_args[0][0]
        assert saved.gemini_model == "gemini-3.5-flash-lite"
        assert saved.fallback_folder == "_Custom_Review"
        assert saved.max_folder_depth == 5
        assert saved.mirror_log_to_documents is True
        assert saved.auto_update is False
        assert saved.update_check_interval_days == 7
        assert saved.dry_run is True


def test_cli_config_show_json(capsys):
    with (
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
        patch("scansort.cli.config.get_api_key", return_value="AIzaSySecretKey0000"),
        patch("scansort.cli.config.is_autorun_enabled", return_value=True),
    ):
        assert main_cli(["config", "--show", "--json"]) == 0
        captured = capsys.readouterr()
        data = json.loads(captured.out)
        assert data["gemini_model"] == "gemini-3.5-flash-lite"
        assert data["start_on_boot"] is True
        assert "AIza" in data["gemini_api_key"]
        assert "SecretKey" not in data["gemini_api_key"]


def test_cli_config_change_with_json_prints_only_json(capsys):
    with (
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
        patch("scansort.cli.config.save_config"),
    ):
        assert main_cli(["config", "--max-depth", "4", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["max_folder_depth"] == 4
    assert "Updated max folder depth to: 4" in captured.err


def test_cli_config_set_type_variants(tmp_path: Path, capsys):
    cfg = AppConfig()
    with (
        patch("scansort.cli.config.load_config", return_value=cfg),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        # Boolean
        assert main_cli(["config", "--set", "dry_run", "true"]) == 0
        assert mock_save.call_args[0][0].dry_run is True

        # Int
        assert main_cli(["config", "--set", "max_folder_depth", "5"]) == 0
        assert mock_save.call_args[0][0].max_folder_depth == 5

        # Path
        target_dir = tmp_path / "Target"
        assert main_cli(["config", "--set", "watch_folder", str(target_dir)]) == 0
        assert mock_save.call_args[0][0].watch_folder == target_dir.resolve()

        # Invalid int
        assert main_cli(["config", "--set", "max_folder_depth", "not_an_int"]) == 1
        assert "Invalid integer value" in capsys.readouterr().err

        # Validation error
        assert main_cli(["config", "--set", "gemini_model", "invalid_model"]) == 1
        assert "Configuration error" in capsys.readouterr().err


def test_cli_config_set_save_failure(capsys):
    cfg = AppConfig()
    with (
        patch("scansort.cli.config.load_config", return_value=cfg),
        patch("scansort.cli.config.save_config", side_effect=OSError("Disk full")),
    ):
        assert (
            main_cli(["config", "--set", "gemini_model", "gemini-3.5-flash-lite"]) == 1
        )
        assert "Error saving configuration" in capsys.readouterr().err


def test_cli_config_context_menu_toggle(capsys):
    with patch("scansort.cli.config.enable_context_menu", return_value=True) as mock_en:
        assert main_cli(["config", "--context-menu", "enable"]) == 0
        assert mock_en.called
        assert "Windows Explorer context menu: ENABLED" in capsys.readouterr().out

    with patch(
        "scansort.cli.config.disable_context_menu", return_value=True
    ) as mock_dis:
        assert main_cli(["config", "--context-menu", "disable"]) == 0
        assert mock_dis.called
        assert "Windows Explorer context menu: DISABLED" in capsys.readouterr().out


def test_cli_config_context_menu_failure(capsys):
    with patch("scansort.cli.config.enable_context_menu", return_value=False):
        assert main_cli(["config", "--context-menu", "enable"]) == 1
        assert (
            "Failed to enable Windows Explorer context menu" in capsys.readouterr().err
        )


def test_cli_config_show_context_menu(capsys):
    with (
        patch("scansort.cli.config.get_api_key", return_value="AIzaSyTest1234567890"),
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
        patch("scansort.cli.config.is_context_menu_enabled", return_value=True),
    ):
        assert main_cli(["config", "--show"]) == 0
        assert "Context Menu:      Enabled" in capsys.readouterr().out

        assert main_cli(["config", "--json"]) == 0
        assert '"context_menu": true' in capsys.readouterr().out


def test_cli_config_ocr_toggle(capsys):
    with (
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        assert main_cli(["config", "--ocr", "enable"]) == 0
        assert mock_save.called
        saved = mock_save.call_args.args[0]
        assert saved.ocr_enabled is True
        assert "OCR text layer: True" in capsys.readouterr().out

    with (
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        assert main_cli(["config", "--ocr", "disable"]) == 0
        assert mock_save.call_args.args[0].ocr_enabled is False


def test_cli_config_ocr_menu_toggle(capsys):
    with patch("scansort.cli.config.enable_ocr_menu", return_value=True) as mock_en:
        assert main_cli(["config", "--ocr-menu", "enable"]) == 0
        assert mock_en.called
        assert "'Make searchable' context menu: ENABLED" in capsys.readouterr().out

    with patch("scansort.cli.config.disable_ocr_menu", return_value=True) as mock_dis:
        assert main_cli(["config", "--ocr-menu", "disable"]) == 0
        assert mock_dis.called
        assert "'Make searchable' context menu: DISABLED" in capsys.readouterr().out


def test_cli_config_ocr_menu_failure(capsys):
    with patch("scansort.cli.config.enable_ocr_menu", return_value=False):
        assert main_cli(["config", "--ocr-menu", "enable"]) == 1
        assert (
            "Failed to enable 'Make searchable' context menu" in capsys.readouterr().err
        )


def test_cli_config_show_ocr_fields(capsys):
    with (
        patch("scansort.cli.config.get_api_key", return_value="AIzaSyTest1234567890"),
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
        patch("scansort.cli.config.is_ocr_menu_enabled", return_value=True),
    ):
        assert main_cli(["config", "--show"]) == 0
        out = capsys.readouterr().out
        assert "OCR Menu:          Enabled" in out
        assert "OCR Text Layer:    Disabled" in out

        assert main_cli(["config", "--json"]) == 0
        assert '"ocr_menu": true' in capsys.readouterr().out


def test_cli_config_get_rejects_pydantic_method_attribute(capsys):
    with patch("scansort.cli.config.load_config", return_value=AppConfig()):
        assert main_cli(["config", "--get", "model_dump"]) == 1
        assert "Unknown configuration field" in capsys.readouterr().err


def test_cli_config_set_rejects_pydantic_method_attribute(capsys):
    with (
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        assert main_cli(["config", "--set", "model_dump", "x"]) == 1
        assert not mock_save.called
        assert "Unknown configuration field" in capsys.readouterr().err


def test_cli_config_set_mixed_with_set_key_errors(capsys):
    with (
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
        patch("scansort.cli.config.save_config") as mock_save,
        patch("scansort.cli.config.set_api_key") as mock_key,
    ):
        code = main_cli(
            ["config", "--set", "dry_run", "true", "--set-key", "AIzaSySecret123"]
        )
    assert code == 1
    assert not mock_save.called
    assert not mock_key.called
    assert "cannot be combined" in capsys.readouterr().err


def test_cli_config_get_combined_with_set_is_rejected(capsys):
    """--get + --set must be rejected, not silently drop the mutation."""
    with (
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        code = main_cli(["config", "--get", "ocr_language", "--set", "dry_run", "true"])
    assert code == 1
    assert not mock_save.called
    assert "cannot be combined" in capsys.readouterr().err


def test_cli_config_get_alone_still_works(capsys):
    with patch("scansort.cli.config.load_config", return_value=AppConfig()):
        assert main_cli(["config", "--get", "ocr_language"]) == 0
    assert "eng" in capsys.readouterr().out


def test_cli_config_set_invalid_boolean_errors(capsys):
    with (
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        assert main_cli(["config", "--set", "dry_run", "flase"]) == 1
    assert not mock_save.called
    assert "Invalid boolean value" in capsys.readouterr().err


def test_cli_config_set_key_empty_is_rejected(capsys):
    with (
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
        patch("scansort.cli.config.set_api_key") as mock_key,
    ):
        mock_key.side_effect = ValueError("API key cannot be empty.")
        assert main_cli(["config", "--set-key", ""]) == 1
    assert mock_key.called
    assert "Error saving Gemini API key" in capsys.readouterr().err


def test_cli_config_set_key_not_persisted_when_sibling_invalid():
    """F18: an invalid sibling flag must not leave an API key in the vault."""
    cfg = AppConfig()
    with (
        patch("scansort.cli.config.load_config", return_value=cfg),
        patch("scansort.cli.config.set_api_key") as mock_set,
    ):
        code = main_cli(
            [
                "config",
                "--set-key",
                "AIzaSyCombo123",
                "--documents-folder",
                str(cfg.watch_folder),
            ]
        )
    assert code == 1
    mock_set.assert_not_called()


def test_cli_config_mutations_serialized_under_lock():
    """F19: the load-modify-save span must hold the cross-process lock."""
    import contextlib

    entered: list[Path] = []

    @contextlib.contextmanager
    def _spy_lock(path):
        entered.append(path)
        yield

    cfg = AppConfig()
    with (
        patch("scansort.cli.config.load_config", return_value=cfg),
        patch("scansort.cli.config.save_config"),
        patch("scansort.cli.config.interprocess_file_lock", _spy_lock),
    ):
        assert main_cli(["config", "--gemini-model", "gemini-3.5-flash-lite"]) == 0
    assert entered


def test_cli_config_rag_memory_toggle(capsys):
    with (
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        assert main_cli(["config", "--rag-memory", "disable"]) == 0
        assert mock_save.call_args.args[0].rag_memory_enabled is False
        assert "RAG memory: False" in capsys.readouterr().out

    with (
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        assert main_cli(["config", "--rag-memory", "enable"]) == 0
        assert mock_save.call_args.args[0].rag_memory_enabled is True


def test_cli_config_rag_memory_combined_with_get_set_rejected(capsys):
    """--rag-memory + --get/--set must be rejected, not silently drop one."""
    with (
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        assert main_cli(["config", "--get", "dry_run", "--rag-memory", "enable"]) == 1
    assert not mock_save.called
    assert "cannot be combined" in capsys.readouterr().err

    with (
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        assert (
            main_cli(["config", "--set", "dry_run", "true", "--rag-memory", "disable"])
            == 1
        )
    assert not mock_save.called
    assert "cannot be combined" in capsys.readouterr().err


def test_cli_config_show_rag_memory_field(capsys):
    with (
        patch("scansort.cli.config.get_api_key", return_value="AIzaSyTest1234567890"),
        patch("scansort.cli.config.load_config", return_value=AppConfig()),
    ):
        assert main_cli(["config", "--show"]) == 0
        assert "RAG Memory:" in capsys.readouterr().out

        assert main_cli(["config", "--json"]) == 0
        assert '"rag_memory_enabled": true' in capsys.readouterr().out


def test_report_outcome_prints_when_there_is_a_console(capsys, monkeypatch):
    toast = MagicMock()
    monkeypatch.setattr("scansort.cli.config.show_toast", toast)
    report_outcome("Done")
    report_outcome("It failed", error=True)
    out, err = capsys.readouterr()
    assert (out, err) == ("Done\n", "It failed\n")
    toast.assert_not_called()


def test_report_outcome_reaches_the_user_without_a_console(monkeypatch, caplog):
    toast = MagicMock()
    monkeypatch.setattr("scansort.cli.config.show_toast", toast)
    monkeypatch.setattr("sys.stdout", None)
    monkeypatch.setattr("sys.stderr", None)
    report_outcome("It failed", error=True)
    toast.assert_called_once_with("ScanSort", "It failed")
    assert "It failed" in caplog.text


def test_config_error_reaches_the_user_without_a_console(monkeypatch):
    toast = MagicMock()
    monkeypatch.setattr("scansort.cli.config.show_toast", toast)
    monkeypatch.setattr(
        "scansort.cli.config.load_config",
        MagicMock(side_effect=ValueError("bad depth")),
    )
    monkeypatch.setattr("sys.stdout", None)
    monkeypatch.setattr("sys.stderr", None)
    assert _load_config_or_exit() is None
    toast.assert_called_once_with("ScanSort", "Configuration error: bad depth")


def _store_config(app_dir: Path, **settings: object) -> Path:
    cfg_file = app_dir / "config.json"
    cfg_file.write_text(json.dumps(settings), encoding="utf-8")
    return cfg_file


def _refuse_resolve(monkeypatch, *shares: Path) -> None:
    """Raise what Windows reports for a share that it cannot reach."""
    real_resolve = Path.resolve

    def resolve(self, strict=False):
        if self in shares:
            raise OSError(1231, "The network location cannot be reached")
        return real_resolve(self, strict)

    monkeypatch.setattr(Path, "resolve", resolve)


def test_cli_config_replaces_an_unreachable_share(
    mock_app_dir: Path, tmp_path: Path, monkeypatch
):
    share = tmp_path / "nas" / "docs"
    cfg_file = _store_config(
        mock_app_dir, watch_folder=str(tmp_path / "Inbox"), documents_root=str(share)
    )
    _refuse_resolve(monkeypatch, share)
    local = tmp_path / "Docs"
    assert main_cli(["config", "--documents-folder", str(local)]) == 0
    assert json.loads(cfg_file.read_text())["documents_root"] == str(local)


@pytest.mark.parametrize(
    "args",
    [
        ["--documents-folder", "~/Docs"],
        ["--documents-folder", "$DOCS_HOME/Docs"],
        ["--set", "documents_root", "~/Docs"],
    ],
)
def test_cli_config_expands_the_documents_folder(
    mock_app_dir: Path, monkeypatch, tmp_path: Path, args
):
    monkeypatch.setenv("DOCS_HOME", str(Path.home()))
    monkeypatch.chdir(tmp_path)
    assert main_cli(["config", *args]) == 0
    saved = json.loads((mock_app_dir / "config.json").read_text())
    assert saved["documents_root"] == str(Path.home() / "Docs")
    assert not (tmp_path / "~").exists()


@pytest.mark.parametrize(
    "args", [["--max-depth", "4"], ["--set", "max_folder_depth", "4"], ["--show"]]
)
def test_cli_config_leaves_a_damaged_file_alone(mock_app_dir: Path, capsys, args):
    cfg_file = mock_app_dir / "config.json"
    damaged = b'{"dry_run": true,}'
    cfg_file.write_bytes(damaged)
    assert main_cli(["config", *args]) == 1
    assert "is not valid JSON" in capsys.readouterr().err
    assert cfg_file.read_bytes() == damaged


def test_cli_config_replaces_an_invalid_stored_value(
    mock_app_dir: Path, tmp_path: Path, capsys, caplog
):
    folders = {
        "watch_folder": str(tmp_path / "Inbox"),
        "documents_root": str(tmp_path / "Docs"),
    }
    cfg_file = _store_config(mock_app_dir, gemini_model="gemini-2.5-flash", **folders)
    before = cfg_file.read_bytes()

    assert main_cli(["config", "--max-depth", "4"]) == 1
    assert "gemini_model" in capsys.readouterr().err
    assert cfg_file.read_bytes() == before

    assert main_cli(["config", "--gemini-model", "gemini-3.5-flash-lite"]) == 0
    saved = json.loads(cfg_file.read_text())
    assert saved["gemini_model"] == "gemini-3.5-flash-lite"
    assert {name: saved[name] for name in folders} == folders
    # The printed message is enough, and a successful repair needs none at all.
    assert "invalid settings" not in caplog.text


def test_cli_config_blames_the_requested_value_and_not_the_file(
    mock_app_dir: Path, capsys
):
    _store_config(mock_app_dir, gemini_model="gemini-2.5-flash")
    assert main_cli(["config", "--set", "gemini_model", "bogus"]) == 1
    message = capsys.readouterr().err
    assert "gemini-3.5-flash-lite" in message
    assert "got 'bogus'" in message
    assert "delete the file" not in message


def test_cli_config_blames_the_requested_folder_and_not_the_file(
    mock_app_dir: Path, tmp_path: Path, capsys
):
    """The check of the two folders against each other names no field."""
    docs = tmp_path / "Docs"
    _store_config(mock_app_dir, gemini_model="old-model", documents_root=str(docs))
    change = ["--gemini-model", DEFAULT_GEMINI_MODEL, "--watch-folder"]
    assert main_cli(["config", *change, str(docs / "Inbox")]) == 1
    message = capsys.readouterr().err
    assert "cannot be the same directory" in message
    assert "delete the file" not in message


def test_configuration_errors_are_kept_in_the_log_file(mock_app_dir: Path, caplog):
    """Nobody sees what the start at login prints on Linux."""
    _store_config(mock_app_dir, gemini_model="old-model")
    with caplog.at_level(logging.INFO):
        assert main_cli(["watch", "--minimized"]) == 1
    (record,) = (r for r in caplog.records if "invalid settings" in r.getMessage())
    # A warning would appear on the console beside the printed message.
    assert record.levelno == logging.INFO


def test_cli_config_autostart_replaces_an_invalid_stored_value(mock_app_dir: Path):
    cfg_file = _store_config(mock_app_dir, start_on_boot="maybe", max_folder_depth=5)
    before = cfg_file.read_bytes()
    with patch("scansort.cli.config.disable_autorun", return_value=False):
        assert main_cli(["config", "--autostart", "disable"]) == 1
    assert cfg_file.read_bytes() == before

    with patch("scansort.cli.config.disable_autorun", return_value=True):
        assert main_cli(["config", "--autostart", "disable"]) == 0
    saved = json.loads(cfg_file.read_text())
    assert saved["start_on_boot"] is False
    assert saved["max_folder_depth"] == 5


@pytest.mark.parametrize("args", [[], ["--show"], ["--json"], ["--get", "dry_run"]])
def test_cli_config_shows_settings_while_the_lock_is_held(mock_app_dir, capsys, args):
    with patch(
        "scansort.cli.config.interprocess_file_lock",
        side_effect=OSError("Resource deadlock avoided"),
    ):
        assert main_cli(["config", *args]) == 0
    assert capsys.readouterr().out


def test_cli_config_reports_a_change_that_cannot_be_locked(mock_app_dir, capsys):
    with (
        patch(
            "scansort.cli.config.interprocess_file_lock",
            side_effect=OSError("Resource deadlock avoided"),
        ),
        patch("scansort.cli.config.save_config") as mock_save,
    ):
        assert main_cli(["config", "--ocr", "enable"]) == 1
    mock_save.assert_not_called()
    assert "Could not lock the settings, nothing was changed" in capsys.readouterr().err


@pytest.mark.parametrize(
    "args",
    [
        ["--watch-folder", "NoDrive"],
        ["--documents-folder", "NoDrive"],
        ["--fallback-folder", "NoDrive"],
        ["--set", "watch_folder", "NoDrive"],
        ["--set", "documents_root", "NoDrive"],
        ["--set", "fallback_folder", "NoDrive"],
    ],
)
def test_cli_config_rejects_a_folder_that_cannot_be_created(
    tmp_path: Path, monkeypatch, capsys, args
):
    monkeypatch.chdir(tmp_path)
    real_mkdir = Path.mkdir

    def mkdir(self, *mkdir_args, **kwargs):
        if "NoDrive" in self.parts:
            raise OSError("The system cannot find the path specified")
        real_mkdir(self, *mkdir_args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    with patch("scansort.cli.config.save_config") as mock_save:
        assert main_cli(["config", *args]) == 1
    mock_save.assert_not_called()
    assert "cannot find the path specified" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (
            ["--path", "--max-depth", "5", "--set-key", "AIzaSySecret123"],
            "--path cannot be combined",
        ),
        (["--path", "--get", "dry_run"], "--path cannot be combined"),
        (["--fallback-folder", ""], "fallback_folder cannot be empty"),
        (
            ["--set", "dry_run", "true", "--set", "max_folder_depth", "5"],
            "--set can be used only once",
        ),
    ],
)
def test_cli_config_never_drops_a_change_silently(capsys, args, message):
    with (
        patch("scansort.cli.config.save_config") as mock_save,
        patch("scansort.cli.config.set_api_key") as mock_key,
    ):
        assert main_cli(["config", *args]) == 1
    mock_save.assert_not_called()
    mock_key.assert_not_called()
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("field", ["watch_folder", "documents_root"])
def test_cli_config_set_rejects_a_blank_folder(capsys, field):
    with patch("scansort.cli.config.save_config") as mock_save:
        assert main_cli(["config", "--set", field, " "]) == 1
    mock_save.assert_not_called()
    assert f"{field} must not be empty" in capsys.readouterr().err


def test_cli_config_show_lists_folder_depth_and_csv_mirror(capsys):
    cfg = AppConfig(max_folder_depth=7, mirror_log_to_documents=True)
    with patch("scansort.cli.config.load_config", return_value=cfg):
        assert main_cli(["config", "--show"]) == 0
    out = capsys.readouterr().out
    assert "Max Folder Depth:  7" in out
    assert "Mirror CSV:        Enabled" in out


@pytest.mark.parametrize(
    ("value", "function"), [("true", "enable_autorun"), ("false", "disable_autorun")]
)
def test_cli_config_set_start_on_boot_changes_the_login_entry(
    mock_app_dir: Path, capsys, value, function
):
    cfg_file = mock_app_dir / "config.json"
    with patch(f"scansort.cli.config.{function}", return_value=False):
        assert main_cli(["config", "--set", "start_on_boot", value]) == 1
    assert "auto-start on boot" in capsys.readouterr().err
    assert not cfg_file.exists()

    with patch(f"scansort.cli.config.{function}", return_value=True) as mock_toggle:
        assert main_cli(["config", "--set", "start_on_boot", value]) == 0
    mock_toggle.assert_called_once_with()
    assert json.loads(cfg_file.read_text())["start_on_boot"] is (value == "true")


@pytest.mark.parametrize("enabled", [True, False])
def test_cli_config_get_start_on_boot_reports_the_login_entry(capsys, enabled):
    with patch("scansort.cli.config.is_autorun_enabled", return_value=enabled):
        assert main_cli(["config", "--get", "start_on_boot"]) == 0
    assert capsys.readouterr().out.strip() == str(enabled)


@pytest.mark.parametrize(
    "args",
    [["--dry-run", "enable"], ["--set", "gemini_model", "gemini-3.5-flash-lite"]],
)
def test_cli_config_change_asks_for_a_restart(mock_app_dir: Path, capsys, args):
    """A running ScanSort has read its settings at the start."""
    assert main_cli(["config", *args]) == 0
    assert "If ScanSort is running, restart it" in capsys.readouterr().out


@pytest.mark.parametrize("stored_model", ["old-model", None])
@pytest.mark.parametrize("console", [True, False])
@pytest.mark.parametrize(
    "key", ["AIzaSy" + "k" * 33, "AQ.Ab8RN6" + "".join(map(str, range(10, 32)))]
)
def test_a_key_typed_into_the_wrong_field_is_not_logged(
    mock_app_dir: Path, monkeypatch, caplog, key: str, console: bool, stored_model
):
    if stored_model:
        cfg_file = mock_app_dir / "config.json"
        cfg_file.write_text(json.dumps({"gemini_model": stored_model}))
    if not console:
        monkeypatch.setattr("sys.stdout", None)
    with (
        caplog.at_level(logging.INFO),
        patch("scansort.cli.config.show_toast") as toast,
    ):
        assert main_cli(["config", "--set", "gemini_model", key]) == 1
    # Its end: pydantic shortens a long value in the middle, which hides its pattern.
    assert key[-10:] not in caplog.text + str(toast.call_args_list)
