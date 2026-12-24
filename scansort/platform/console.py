"""Console attachment utilities for windowed (GUI-subsystem) builds on Windows."""

import contextlib
import ctypes
import os
import sys

ATTACH_PARENT_PROCESS = -1
STD_OUTPUT_HANDLE = -11
STD_ERROR_HANDLE = -12

__all__ = [
    "ATTACH_PARENT_PROCESS",
    "STD_ERROR_HANDLE",
    "STD_OUTPUT_HANDLE",
    "attach_parent_console",
    "detach_parent_console",
]

# Names of the standard streams that attach_parent_console() has bound.
_console_streams: list[str] = []


def attach_parent_console() -> None:
    """Bind stdout/stderr to the parent console in frozen windowed builds.

    The packaged ``ScanSort.exe`` is a GUI-subsystem build (``console=False``)
    whose standard streams are ``None``, so CLI output such as
    ``config --show`` would otherwise be invisible. When the exe is launched
    from an interactive cmd/PowerShell window, attach to that window's console
    and re-point the standard streams at it (encoded for the console's output
    code page). When launched by double-click or auto-start there is no console
    to attach to: the call fails silently and output stays discarded, exactly
    as before, so the background tray watcher never flashes a terminal. A stream
    that is redirected to a file or pipe already exists and stays as it is.
    """
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    try:
        # Probe inside the guard: a closed/invalid stdout raises here and must
        # be swallowed like every other attachment failure.
        if sys.stdout is not None and sys.stdout.isatty():
            return

        import msvcrt

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetStdHandle.restype = ctypes.c_void_p
        kernel32.GetStdHandle.argtypes = [ctypes.c_uint]
        if not kernel32.AttachConsole(ATTACH_PARENT_PROCESS):
            return
        output_cp = kernel32.GetConsoleOutputCP()
        encoding = f"cp{output_cp}" if output_cp else "utf-8"
        for name, std_handle in (
            ("stdout", STD_OUTPUT_HANDLE),
            ("stderr", STD_ERROR_HANDLE),
        ):
            if getattr(sys, name) is not None:
                continue
            handle = kernel32.GetStdHandle(std_handle)
            if not handle or handle == ctypes.c_void_p(-1).value:
                continue
            fd = msvcrt.open_osfhandle(handle, os.O_WRONLY)
            try:
                setattr(sys, name, os.fdopen(fd, "w", encoding=encoding, buffering=1))
                _console_streams.append(name)
            except LookupError, OSError, ValueError:
                os.close(fd)
                continue
    except AttributeError, ImportError, LookupError, OSError, ValueError:
        return


def detach_parent_console() -> None:
    """Leave the parent console, so that closing its window does not end the app.

    Only the streams that ``attach_parent_console()`` has bound are closed;
    output that is redirected to a file goes on. They are closed first, so that
    a log handler that still holds one never writes to a console that is gone.
    """
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    while _console_streams:
        name = _console_streams.pop()
        with contextlib.suppress(AttributeError, OSError, ValueError):
            getattr(sys, name).close()
        setattr(sys, name, None)
    with contextlib.suppress(AttributeError, OSError):
        ctypes.WinDLL("kernel32", use_last_error=True).FreeConsole()
