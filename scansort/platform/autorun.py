"""Windows and cross-platform boot auto-start manager."""

import logging
import os
import sys
from pathlib import Path

from scansort.platform._commands import build_executable_invocation
from scansort.platform._linux import (
    remove_xdg_file,
    write_xdg_file,
    xdg_file_has_markers,
)
from scansort.platform._winreg_seam import load_winreg
from scansort.platform.context_menu import (
    enable_context_menu,
    enable_ocr_menu,
    is_context_menu_enabled,
    is_ocr_menu_enabled,
)

logger = logging.getLogger(__name__)

RUN_KEY_NAME = "ScanSort"
WIN_REG_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
WIN_APPROVED_SUBKEY = (
    r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
)

_winreg = None


def _get_winreg():
    """Retrieve the winreg module or test mock seam."""
    return load_winreg(_winreg)


def _build_autorun_command(executable_path: str | None = None) -> str:
    """Format the full command line invocation for background watch mode."""
    if (
        not executable_path
        and sys.platform == "win32"
        and not getattr(sys, "frozen", False)
    ):
        # python.exe would keep a console window open for the whole session.
        windowless = Path(sys.executable).with_name("pythonw.exe")
        if windowless.is_file():
            return f'"{windowless}" -P -m scansort watch --minimized'
    return build_executable_invocation(executable_path, "watch --minimized")


def registered_autorun_command() -> str | None:
    """Return the command that Windows is told to run at login, or None."""
    try:
        reg = _get_winreg()
        with reg.OpenKey(reg.HKEY_CURRENT_USER, WIN_REG_SUBKEY, 0, reg.KEY_READ) as key:
            value, _ = reg.QueryValueEx(key, RUN_KEY_NAME)
    except OSError, AttributeError, ImportError:
        return None
    return str(value).strip() or None


def _switched_off_in_task_manager() -> bool:
    """Return True when Windows skips the login entry at the user's request.

    Task Manager and the Startup page of the Windows settings leave the command
    in place and store the state next to it, as bytes that start with an odd
    number when the entry is switched off.
    """
    try:
        reg = _get_winreg()
        with reg.OpenKey(
            reg.HKEY_CURRENT_USER, WIN_APPROVED_SUBKEY, 0, reg.KEY_READ
        ) as key:
            state, _ = reg.QueryValueEx(key, RUN_KEY_NAME)
    except OSError, AttributeError, ImportError:
        return False
    return isinstance(state, bytes) and bool(state) and state[0] % 2 == 1


def _get_linux_autostart_path() -> Path:
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg_config) if xdg_config else Path.home() / ".config"
    return base / "autostart" / "scansort.desktop"


def is_autorun_enabled() -> bool:
    """Check whether ScanSort is set to auto-start on user login."""
    if sys.platform == "win32":
        return (
            registered_autorun_command() is not None
            and not _switched_off_in_task_manager()
        )

    if sys.platform.startswith("linux"):
        desktop_file = _get_linux_autostart_path()
        # A truncated/stale file must not report "Enabled".
        if not xdg_file_has_markers(desktop_file, "Type=Application", "Exec="):
            return False
        # GNOME and Cinnamon switch an entry off with a key of their own.
        return not any(
            xdg_file_has_markers(desktop_file, marker)
            for marker in ("Hidden=true", "X-GNOME-Autostart-enabled=false")
        )

    return False


def enable_autorun(executable_path: str | None = None) -> bool:
    """Configure ScanSort to start automatically on user login.

    Args:
        executable_path: Path to the executable. If None, the running installation
            is registered, with ``pythonw.exe`` in a Windows source install.

    Returns:
        True if successfully enabled, False otherwise.
    """
    full_cmd = _build_autorun_command(executable_path)

    if sys.platform == "win32":
        try:
            reg = _get_winreg()
            with reg.CreateKeyEx(
                reg.HKEY_CURRENT_USER, WIN_REG_SUBKEY, 0, reg.KEY_SET_VALUE
            ) as key:
                reg.SetValueEx(key, RUN_KEY_NAME, 0, reg.REG_SZ, full_cmd)
            if _switched_off_in_task_manager():
                with reg.OpenKey(
                    reg.HKEY_CURRENT_USER, WIN_APPROVED_SUBKEY, 0, reg.KEY_SET_VALUE
                ) as key:
                    reg.DeleteValue(key, RUN_KEY_NAME)
            logger.info("Enabled Windows autorun registry key for %s", full_cmd)
            return True
        except (OSError, AttributeError, ImportError) as e:
            logger.warning("Failed to enable Windows autorun registry key: %s", e)
            return False

    if sys.platform.startswith("linux"):
        # Linux autostart desktop entry
        desktop_file = _get_linux_autostart_path()
        content = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=ScanSort\n"
            f"Exec={full_cmd}\n"
            "Hidden=false\n"
            "NoDisplay=false\n"
            "X-GNOME-Autostart-enabled=true\n"
        )
        if not write_xdg_file(desktop_file, content, description="autostart file"):
            return False
        logger.info("Created Linux autostart file at %s", desktop_file)
        return True

    logger.info("Auto-start on boot is only supported on Windows and Linux.")
    return False


def disable_autorun() -> bool:
    """Disable ScanSort from starting automatically on user login."""
    if sys.platform == "win32":
        try:
            reg = _get_winreg()
            with reg.OpenKey(
                reg.HKEY_CURRENT_USER, WIN_REG_SUBKEY, 0, reg.KEY_SET_VALUE
            ) as key:
                reg.DeleteValue(key, RUN_KEY_NAME)
                logger.info("Removed Windows autorun registry key.")
                return True
        except FileNotFoundError:
            return True
        except (OSError, AttributeError, ImportError) as e:
            logger.debug("Autorun key was not present or could not be removed: %s", e)
            return False

    if sys.platform.startswith("linux"):
        desktop_file = _get_linux_autostart_path()
        if not remove_xdg_file(desktop_file, description="autostart file"):
            return False
        logger.info("Removed Linux autostart file.")
        return True

    return True


def renew_integrations() -> None:
    """Point the enabled Windows entries at the running ``ScanSort.exe``.

    The login and right-click entries hold the full path of the program. After
    its folder was moved, or a release was unpacked elsewhere, they still count
    as enabled but start a program that is old or gone.
    """
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    if (
        is_autorun_enabled()
        and registered_autorun_command() != _build_autorun_command()
    ):
        enable_autorun()
    if is_context_menu_enabled():
        enable_context_menu()
    if is_ocr_menu_enabled():
        enable_ocr_menu()
