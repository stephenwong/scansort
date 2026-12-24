"""Process waiting, detached child launching, and self-update orchestration."""

import contextlib
import ctypes
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from scansort.core.config import get_default_app_dir
from scansort.core.constants import (
    INSTANCE_LOCK_FILENAME,
    UPDATE_LOCK_FILENAME,
    UPDATE_STATE_FILENAME,
)
from scansort.core.fs import interprocess_file_lock
from scansort.platform.instance_guard import instance_guard
from scansort.updater.installer import (
    EXECUTABLE_NAME,
    UpdateError,
    cleanup_stale_updates,
    helper_dir_for,
    replace_install_dir,
    require_exe,
)
from scansort.updater.state import record_applied_update

logger = logging.getLogger(__name__)

DETACHED_PROCESS = 0x00000008
CREATE_NO_WINDOW = 0x08000000
WAIT_POLL_INTERVAL = 0.25


def _wait_posix_process(pid: int, timeout: float) -> bool:
    """Poll a PID with ``os.kill(pid, 0)`` until it disappears or times out.

    ``os.kill`` is only a valid liveness probe on POSIX; the Windows build uses
    ``_wait_windows_process`` instead (on Windows ``os.kill`` maps to console
    events or TerminateProcess and can never probe existence).
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            pass  # e.g. permission denied: the process still exists
        if time.monotonic() >= deadline:
            return False
        time.sleep(WAIT_POLL_INTERVAL)


def _wait_windows_process(pid: int, timeout: float) -> bool:
    """Wait on a native process handle for termination.

    The handle is opened with SYNCHRONIZE so PID recycling cannot make the wait
    target a different process. If OpenProcess fails with ERROR_ACCESS_DENIED
    (common when a process is in the middle of terminating), it polls until
    the process handle can be opened or until ERROR_INVALID_PARAMETER indicates
    the PID is no longer in the process table.
    """
    process_query_limited = 0x1000
    synchronize = 0x00100000
    wait_object_0 = 0
    wait_timeout = 0x00000102
    error_invalid_parameter = 87

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)

    deadline = time.monotonic() + timeout
    while True:
        handle = kernel32.OpenProcess(process_query_limited | synchronize, False, pid)
        if handle:
            try:
                remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
                result = kernel32.WaitForSingleObject(handle, remaining_ms)
            finally:
                kernel32.CloseHandle(handle)
            if result == wait_object_0:
                return True
            if result == wait_timeout:
                return False
            # WAIT_FAILED (or any unexpected code) is a transient API failure,
            # not proof the process is still running; keep polling to the
            # deadline rather than reporting a spurious timeout (F58).
            if time.monotonic() >= deadline:
                return False
            time.sleep(WAIT_POLL_INTERVAL)
            continue

        err = ctypes.get_last_error()
        if err == error_invalid_parameter:
            # ERROR_INVALID_PARAMETER (87): the PID does not exist.
            return True
        # Any other error (including ACCESS_DENIED): keep polling until the
        # deadline; a transient failure is not proof the process exited.
        if time.monotonic() >= deadline:
            return False
        time.sleep(WAIT_POLL_INTERVAL)


def wait_for_process_exit(pid: int, timeout: float = 60.0, impl=None) -> bool:
    """Return True when the process exits within ``timeout`` seconds.

    ``impl`` is an optional waiter override used by tests; it defaults to the
    native waiter for the current platform.
    """
    if impl is None:
        if sys.platform == "win32":
            impl = _wait_windows_process
        else:
            impl = _wait_posix_process
    return bool(impl(pid, timeout))


def _popen_detached(argv: list[str], cwd: Path | str | None = None) -> None:
    """Launch a console-less detached child, raising UpdateError on failure."""
    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    try:
        subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **kwargs,
        )
    except OSError as e:
        raise UpdateError(f"Could not launch helper process: {e}") from e


def spawn_update_helper(
    install_dir: Path, staged_dir: Path, version: str, parent_pid: int
) -> None:
    """Spawn the staged build as the detached ``--self-update`` helper.

    To avoid Windows file locking (`WinError 5` / `WinError 32`) on the staged
    directory during the atomic swap, the staged tree is copied to an isolated
    helper directory (`<install_dir>.helper-<version>`). The helper runs from
    this copy so ``staged_dir`` has no open file or DLL handles and can be
    renamed cleanly into ``install_dir``.

    The old process must exit right after this returns so the helper can take
    over the instance lock and swap the install directory.

    Raises:
        UpdateError: If the staged executable is missing or cannot be launched.
    """
    install_dir = Path(install_dir)
    staged_dir = Path(staged_dir)
    require_exe(staged_dir, "Staged update does not contain ScanSort.exe.")

    helper_dir = helper_dir_for(install_dir, version)
    if helper_dir.exists():
        shutil.rmtree(helper_dir, ignore_errors=True)
    try:
        shutil.copytree(staged_dir, helper_dir)
    except OSError as e:
        raise UpdateError(f"Could not prepare self-update helper directory: {e}") from e

    require_exe(helper_dir, "Prepared helper directory does not contain ScanSort.exe.")
    helper_exe = helper_dir / EXECUTABLE_NAME

    logger.info(
        "Spawning self-update helper (PID: %d, version: %s)...", parent_pid, version
    )
    _popen_detached(
        [
            str(helper_exe),
            "--self-update",
            str(parent_pid),
            str(install_dir),
            str(staged_dir),
            version,
        ],
        cwd=Path(install_dir).parent,
    )


def launch_installed_app(install_dir: Path, args: list[str] | None = None) -> None:
    """Relaunch the freshly installed executable in background watch mode."""
    require_exe(Path(install_dir), "Installed ScanSort.exe not found.")
    executable = Path(install_dir) / EXECUTABLE_NAME
    argv = [str(executable), *(args if args is not None else ["watch", "--minimized"])]
    _popen_detached(argv)


def perform_self_update(
    pid: int,
    install_dir: Path | str,
    staged_dir: Path | str,
    version: str,
    *,
    app_dir: Path | None = None,
    relaunch: bool = True,
) -> int:
    """Wait for the old process, swap the install, and relaunch the new build.

    Returns a process exit code: 0 on success, 1 on any failure (the previous
    install is preserved or restored in every failure path).
    """
    install_dir = Path(install_dir)
    staged_dir = Path(staged_dir)
    logger.info(
        "Self-update helper launched for version %s (waiting for parent PID %d)...",
        version,
        pid,
    )
    # Ensure this helper process's current working directory is outside both
    # install_dir and staged_dir, so Windows does not lock either directory.
    with contextlib.suppress(OSError):
        os.chdir(install_dir.parent)

    try:
        if sys.platform != "win32" or not getattr(sys, "frozen", False):
            raise UpdateError(
                "The --self-update helper requires a frozen Windows build."
            )
        require_exe(staged_dir, "Staged update does not contain ScanSort.exe.")
        require_exe(install_dir, "Installed ScanSort.exe not found.")

        app_dir = Path(app_dir) if app_dir is not None else get_default_app_dir()
        app_dir.mkdir(parents=True, exist_ok=True)

        if not wait_for_process_exit(pid):
            raise UpdateError(
                "Timed out waiting for the previous ScanSort instance to exit."
            )
        with (
            interprocess_file_lock(app_dir / UPDATE_LOCK_FILENAME),
            instance_guard(app_dir / INSTANCE_LOCK_FILENAME) as acquired,
        ):
            if not acquired:
                raise UpdateError(
                    "Another ScanSort instance is running; "
                    "the update will apply on a later start."
                )
            logger.info(
                "Acquired instance and update locks. Swapping installation %s with staged %s...",
                install_dir,
                staged_dir,
            )
            replace_install_dir(install_dir, staged_dir)

        try:
            record_applied_update(app_dir / UPDATE_STATE_FILENAME, version)
        except (UpdateError, OSError) as e:
            logger.warning(
                "Update installed successfully, but failed to record applied version: %s",
                e,
            )
        cleanup_stale_updates(install_dir)
        logger.info(
            "Update to version %s installed successfully. Relaunching application...",
            version,
        )
        if relaunch:
            try:
                launch_installed_app(install_dir)
            except UpdateError as e:
                logger.warning(
                    "Update installed successfully, but relaunch failed: %s", e
                )
        return 0
    except (UpdateError, OSError) as e:
        logger.error("Update installation failed: %s", e)
        return 1


__all__ = [
    "CREATE_NO_WINDOW",
    "DETACHED_PROCESS",
    "WAIT_POLL_INTERVAL",
    "launch_installed_app",
    "perform_self_update",
    "spawn_update_helper",
    "wait_for_process_exit",
]
