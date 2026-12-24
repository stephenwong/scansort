"""File-lock polling, open-writer detection, and growth tracker."""

import errno
import logging
import os
import signal
import stat
import sys
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# Some network mounts always report a writer on Linux, so a file without a write for
# this long counts as closed there.
OPEN_FILE_MAX_AGE_S = 60.0


def _has_writer_windows(path: Path) -> bool:
    """Return True when *path* cannot be opened without letting others write to it."""
    import ctypes

    generic_read, open_existing = 0x80000000, 3
    file_share_read, file_share_delete = 0x1, 0x4
    error_sharing_violation = 32
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = (
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    )
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    handle = kernel32.CreateFileW(
        str(path),
        generic_read,
        file_share_read | file_share_delete,
        None,
        open_existing,
        0,
        None,
    )
    if handle in (None, ctypes.c_void_p(-1).value):
        return ctypes.get_last_error() == error_sharing_violation
    kernel32.CloseHandle(handle)
    return False


def _has_writer_linux(fd: int) -> bool:
    """Return True when a read lease is refused because the file is open for writing."""
    import fcntl

    try:
        # The kernel tells the holder of a lease about a new writer. SIGIO, the
        # default, would end the process; SIGURG is ignored unless handled.
        fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
    except OSError as e:  # another error: the mount or the owner allows no lease
        return e.errno == errno.EAGAIN
    return False


def is_file_locked(path: Path) -> bool:
    """Check whether another program locks a file or still has it open for writing.

    A program that simply writes, such as a scanner driver that adds pages, takes no
    lock; on Windows and Linux it is noticed by its open handle.

    Args:
        path: Path to the target file.

    Returns:
        True if locked, open for writing, or inaccessible, False if available.
    """
    try:
        if sys.platform == "win32" and _has_writer_windows(path):
            return True
        with open(path, "rb") as f:
            if sys.platform == "win32":
                import msvcrt

                size = os.fstat(f.fileno()).st_size
                if size > 0:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                # Shared: NFSv4 refuses an exclusive lock on a file opened for reading.
                fcntl.flock(f.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                age = time.time() - os.fstat(f.fileno()).st_mtime
                if (
                    sys.platform == "linux"
                    and age < OPEN_FILE_MAX_AGE_S
                    and _has_writer_linux(f.fileno())
                ):
                    return True
        return False
    except OSError:
        return True


def lacks_read_permission(path: Path) -> bool:
    """Return True when this account may not read *path*, so that waiting is no help."""
    try:
        with open(path, "rb"):
            return False
    except PermissionError:
        # Windows refuses a file that another program has open in the same way.
        return sys.platform != "win32" or not _has_writer_windows(path)
    except OSError:
        return False


def wait_for_file_stability(
    path: Path,
    timeout: float = 30.0,
    poll_interval: float = 0.5,
    stable_count: int = 2,
) -> bool:
    """Poll a file until it stops changing, is not empty, and its writer has closed it.

    Args:
        path: Path to the scanned file.
        timeout: Maximum time to wait in seconds.
        poll_interval: Delay between consecutive checks.
        stable_count: Number of consecutive checks required that find the same size
            and modification time.

    Returns:
        True if file stabilized and is readable, False on timeout or missing file.
    """
    start_time = time.monotonic()
    consecutive_stable = 0
    last_size = -1
    last_seen = None

    while (time.monotonic() - start_time) < timeout:
        try:
            st = path.stat()
        except FileNotFoundError:
            # Windows raises this for an unreachable folder or server too. Only a file
            # that is missing from an existing folder has vanished: fail fast then.
            if path.parent.exists() and not path.exists():
                logger.debug("File %s vanished during stabilization.", path.name)
                return False
            logger.debug("Folder of %s cannot be reached; retrying.", path.name)
            time.sleep(poll_interval)
            continue
        except OSError:
            # Transient error (e.g. AV/SMB lock): retry within the timeout window.
            logger.debug("Transient stat error for %s; retrying.", path.name)
            time.sleep(poll_interval)
            continue

        current_size = st.st_size

        # Inode / File Mode sanity check
        if stat.S_ISDIR(st.st_mode):
            return False

        seen = (st.st_size, st.st_mtime_ns)
        if current_size > 0 and seen == last_seen:
            consecutive_stable += 1
        else:
            consecutive_stable = 0
            last_size, last_seen = current_size, seen

        # If nothing has changed for the required checks AND the file is closed
        if consecutive_stable >= stable_count and not is_file_locked(path):
            logger.debug(
                "File %s stabilized at %d bytes (%.2fs)",
                path.name,
                current_size,
                time.monotonic() - start_time,
            )
            return True

        time.sleep(poll_interval)

    # The writer may have closed the file during the last pause.
    if consecutive_stable >= stable_count and not is_file_locked(path):
        return True

    logger.warning(
        "File %s did not stabilize within %.1fs timeout (final size: %d bytes)",
        path.name,
        timeout,
        last_size,
    )
    return False
