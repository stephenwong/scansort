"""Unit tests for scansort.platform.autorun module."""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scansort.platform.autorun import (
    RUN_KEY_NAME,
    WIN_APPROVED_SUBKEY,
    WIN_REG_SUBKEY,
    _get_linux_autostart_path,
    disable_autorun,
    enable_autorun,
    is_autorun_enabled,
    registered_autorun_command,
    renew_integrations,
)


def test_autorun_non_windows(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("sys.platform", "linux")
    autostart_dir = tmp_path / ".config" / "autostart"
    desktop_file = autostart_dir / "scansort.desktop"

    with patch(
        "scansort.platform.autorun._get_linux_autostart_path", return_value=desktop_file
    ):
        assert is_autorun_enabled() is False

        assert enable_autorun(executable_path="/usr/bin/scansort") is True
        assert desktop_file.exists()
        assert is_autorun_enabled() is True

        assert disable_autorun() is True
        assert not desktop_file.exists()
        assert is_autorun_enabled() is False


def test_autorun_windows(monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")

    mock_winreg = MagicMock()
    mock_key = MagicMock()
    # winreg keys return themselves as context managers; mirror that here.
    mock_winreg.OpenKey.return_value.__enter__.return_value = mock_key
    mock_winreg.CreateKeyEx.return_value.__enter__.return_value = mock_key
    mock_winreg.QueryValueEx.return_value = (
        '"C:\\Programs\\ScanSort.exe" watch --minimized',
        1,
    )

    with (
        patch.dict("sys.modules", {"winreg": mock_winreg}),
        patch("scansort.platform.autorun._winreg", mock_winreg, create=True),
    ):
        # Test enabled check reads the stored command
        enabled = is_autorun_enabled()
        assert enabled is True

        # Test enable writes the exact value name/type/command
        assert enable_autorun("C:\\Programs\\ScanSort.exe") is True
        mock_winreg.SetValueEx.assert_called_once_with(
            mock_key,
            "ScanSort",
            0,
            mock_winreg.REG_SZ,
            '"C:\\Programs\\ScanSort.exe" watch --minimized',
        )

        # Test disable removes the exact value name
        assert disable_autorun() is True
        mock_winreg.DeleteValue.assert_called_once_with(mock_key, "ScanSort")


def test_autorun_windows_empty_stored_value_not_enabled(monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")

    mock_winreg = MagicMock()
    mock_key = MagicMock()
    mock_winreg.OpenKey.return_value = mock_key
    mock_winreg.QueryValueEx.return_value = ("", 1)

    with (
        patch.dict("sys.modules", {"winreg": mock_winreg}),
        patch("scansort.platform.autorun._winreg", mock_winreg, create=True),
    ):
        assert is_autorun_enabled() is False


def test_autorun_linux_truncated_desktop_not_enabled(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("sys.platform", "linux")
    desktop_file = tmp_path / "autostart" / "scansort.desktop"
    desktop_file.parent.mkdir(parents=True)
    desktop_file.write_text("")  # truncated / foreign leftover

    with patch(
        "scansort.platform.autorun._get_linux_autostart_path", return_value=desktop_file
    ):
        assert is_autorun_enabled() is False


def test_autorun_linux_enable_failure_leaves_no_corrupt_file(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr("sys.platform", "linux")
    desktop_file = tmp_path / "autostart" / "scansort.desktop"

    with (
        patch(
            "scansort.platform.autorun._get_linux_autostart_path",
            return_value=desktop_file,
        ),
        patch(
            "scansort.platform._linux.atomic_write", side_effect=OSError("Disk full")
        ) as mock_atomic,
    ):
        assert enable_autorun() is False
        mock_atomic.assert_called_once()
    assert not desktop_file.exists()


def test_autorun_windows_exceptions(monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")

    mock_winreg = MagicMock()
    mock_winreg.OpenKey.side_effect = OSError("Access denied")
    mock_winreg.SetValueEx.side_effect = OSError("Write failed")
    mock_winreg.DeleteValue.side_effect = OSError("Delete failed")

    with (
        patch.dict("sys.modules", {"winreg": mock_winreg}),
        patch("scansort.platform.autorun._winreg", mock_winreg, create=True),
    ):
        assert is_autorun_enabled() is False
        assert enable_autorun("C:\\app.exe") is False
        assert disable_autorun() is False


def test_autorun_linux_os_errors(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("sys.platform", "linux")
    desktop_file = tmp_path / "autostart" / "app.desktop"

    with patch(
        "scansort.platform.autorun._get_linux_autostart_path", return_value=desktop_file
    ):
        with patch(
            "scansort.platform._linux.atomic_write",
            side_effect=OSError("Permission denied"),
        ):
            assert enable_autorun() is False

        desktop_file.parent.mkdir(parents=True, exist_ok=True)
        desktop_file.touch()
        with patch.object(Path, "unlink", side_effect=OSError("Cannot delete")):
            assert disable_autorun() is False


def test_autorun_windows_file_not_found_returns_true(monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    mock_winreg = MagicMock()
    mock_winreg.DeleteValue.side_effect = FileNotFoundError("Value not found")

    with (
        patch.dict("sys.modules", {"winreg": mock_winreg}),
        patch("scansort.platform.autorun._winreg", mock_winreg, create=True),
    ):
        assert disable_autorun() is True


def test_autorun_command_formatting(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("sys.platform", "linux")
    desktop_file = tmp_path / "autostart" / "app.desktop"

    with patch(
        "scansort.platform.autorun._get_linux_autostart_path", return_value=desktop_file
    ):
        enable_autorun(executable_path="/opt/my path/scansort")
        content = desktop_file.read_text(encoding="utf-8")
        assert 'Exec="/opt/my path/scansort" watch --minimized' in content


def test_autorun_macos_unsupported(monkeypatch):
    monkeypatch.setattr("sys.platform", "darwin")

    assert is_autorun_enabled() is False
    assert enable_autorun() is False
    assert disable_autorun() is True


def test_linux_autostart_path_respects_xdg_config_home(tmp_path: Path, monkeypatch):
    custom_xdg = tmp_path / "custom_xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(custom_xdg))
    monkeypatch.setattr("sys.platform", "linux")

    path = _get_linux_autostart_path()
    assert path == custom_xdg / "autostart" / "scansort.desktop"


def test_autorun_windows_import_error(monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")

    with (
        patch.dict("sys.modules", {"winreg": None}),
        patch("scansort.platform.autorun._winreg", None),
    ):
        assert is_autorun_enabled() is False
        assert enable_autorun("C:\\app.exe") is False
        assert disable_autorun() is False


def test_autorun_lazy_imports_winreg_when_no_seam(monkeypatch):
    """The shared seam imports the real winreg module when none is injected."""
    import scansort.platform.autorun as autorun

    fake_winreg = MagicMock()
    with (
        patch.dict("sys.modules", {"winreg": fake_winreg}),
        patch("scansort.platform.autorun._winreg", None),
    ):
        assert autorun._get_winreg() is fake_winreg


def test_autorun_frozen_executable(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr("sys.frozen", True, raising=False)
    desktop_file = tmp_path / "autostart" / "app.desktop"

    with patch(
        "scansort.platform.autorun._get_linux_autostart_path", return_value=desktop_file
    ):
        enable_autorun()
        content = desktop_file.read_text(encoding="utf-8")
        assert f'Exec="{sys.executable}" watch --minimized' in content


def test_autorun_linux_disable_missing_file(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("sys.platform", "linux")
    desktop_file = tmp_path / "autostart" / "nonexistent.desktop"

    with patch(
        "scansort.platform.autorun._get_linux_autostart_path", return_value=desktop_file
    ):
        assert disable_autorun() is True


def test_autorun_windows_creates_a_missing_run_key(fake_registry):
    assert enable_autorun("C:\\ScanSort.exe") is True
    assert is_autorun_enabled() is True
    assert registered_autorun_command() == '"C:\\ScanSort.exe" watch --minimized'


def test_autorun_windows_follows_the_switch_in_task_manager(fake_registry):
    enable_autorun("C:\\ScanSort.exe")
    states = fake_registry.keys.setdefault(WIN_APPROVED_SUBKEY, {})
    states[RUN_KEY_NAME] = bytes([2] + [0] * 11)
    assert is_autorun_enabled() is True

    states[RUN_KEY_NAME] = bytes([3] + [0] * 11)
    assert is_autorun_enabled() is False

    # Enabling it in ScanSort has to undo the switch, or Windows starts nothing.
    assert enable_autorun("C:\\ScanSort.exe") is True
    assert RUN_KEY_NAME not in states
    assert is_autorun_enabled() is True


@pytest.mark.parametrize(
    ("installed", "expected"),
    [
        (("python.exe", "pythonw.exe"), "pythonw.exe"),
        (("python.exe",), "python.exe"),
    ],
)
def test_autorun_windows_source_install_opens_no_console_window(
    tmp_path: Path, monkeypatch, fake_registry, installed, expected
):
    for name in installed:
        (tmp_path / name).touch()
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python.exe"))

    assert enable_autorun() is True
    command = fake_registry.keys[WIN_REG_SUBKEY][RUN_KEY_NAME]
    assert command == f'"{tmp_path / expected}" -P -m scansort watch --minimized'


@pytest.mark.parametrize(
    ("on", "off"),
    [
        ("Hidden=false", "Hidden=true"),
        ("X-GNOME-Autostart-enabled=true", "X-GNOME-Autostart-enabled=false"),
    ],
)
def test_autorun_linux_entry_switched_off_by_the_desktop_is_not_enabled(
    monkeypatch, on, off
):
    monkeypatch.setattr("sys.platform", "linux")
    assert enable_autorun("/usr/bin/scansort") is True
    assert is_autorun_enabled() is True

    desktop_file = _get_linux_autostart_path()
    content = desktop_file.read_text(encoding="utf-8")
    assert on in content
    desktop_file.write_text(content.replace(on, off), encoding="utf-8")
    assert is_autorun_enabled() is False

    assert enable_autorun("/usr/bin/scansort") is True
    assert is_autorun_enabled() is True


def test_renewal_leaves_an_entry_alone_that_task_manager_switched_off(
    monkeypatch, fake_registry
):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    old_command = '"C:\\Old\\ScanSort.exe" watch --minimized'
    states = {RUN_KEY_NAME: bytes([3] + [0] * 11)}
    fake_registry.keys[WIN_REG_SUBKEY] = {RUN_KEY_NAME: old_command}
    fake_registry.keys[WIN_APPROVED_SUBKEY] = states

    renew_integrations()

    assert fake_registry.written == []
    assert RUN_KEY_NAME in states
