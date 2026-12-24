"""Shared atomic file-writing and relative-path safety utilities."""

import contextlib
import errno
import logging
import os
import shutil
import stat
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import BinaryIO

from scansort.core.constants import REVIEW_NEEDED_DIR

logger = logging.getLogger(__name__)

# Limit for a lock that another ScanSort process holds (Windows only).
LOCK_WAIT_S = 300.0

# Read once: os.umask can only be read by changing it for all threads.
_UMASK = os.umask(0)
os.umask(_UMASK)


def _copy_mode(target: Path, tmp_path: Path) -> None:
    """Give a temporary file the mode that *target* has or would get as a new file."""
    if sys.platform == "win32":
        return
    with contextlib.suppress(OSError):  # some mounts refuse chmod
        try:
            mode = stat.S_IMODE(target.stat().st_mode)
        except FileNotFoundError:
            mode = 0o666 & ~_UMASK
        tmp_path.chmod(mode)


def _sync_folder(folder: Path) -> None:
    """Make a rename in *folder* survive a power cut (POSIX only)."""
    if sys.platform == "win32":
        return
    with contextlib.suppress(OSError):  # some mounts refuse it
        fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def atomic_write(
    target: Path,
    data: str | bytes | Callable[[BinaryIO], None],
) -> None:
    """Atomically write ``data`` to ``target`` via a sibling temp file and rename.

    The temporary file is created next to ``target`` (same filesystem) and is
    always cleaned up, even when the write or rename fails. Disk buffers are
    explicitly flushed and synchronized via ``os.fsync`` before the atomic rename.
    A replaced file keeps its mode; a new one gets the usual mode of a new file. A
    symbolic link is replaced, not followed.

    Args:
        target: Destination file path. Parent directories are created as needed.
        data: Content to write; strings are UTF-8 encoded, bytes are written raw,
            or a callable accepting a binary file object for zero-copy streaming.

    Raises:
        OSError: If the directory cannot be created, the write fails, or the
            atomic replace fails.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, delete=False, suffix=".tmp"
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            if callable(data):
                data(tmp_file)
            elif isinstance(data, str):
                tmp_file.write(data.encode("utf-8"))
            else:
                tmp_file.write(data)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        _copy_mode(target, tmp_path)
        deadline = time.monotonic() + 1.0
        while True:
            try:
                tmp_path.replace(target)
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        _sync_folder(target.parent)
    finally:
        if tmp_path is not None and tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)


@contextmanager
def interprocess_file_lock(lock_path: Path) -> Iterator[None]:
    """Hold an exclusive advisory lock shared by all ScanSort processes.

    Uses ``fcntl.flock`` on POSIX and ``msvcrt.locking`` on Windows so that
    ``resolve_collision``-then-move critical sections cannot race across
    separate ``watch``/``undo`` processes writing the same destination trees.

    Args:
        lock_path: Path to the sidecar lock file (e.g. ``app_dir/operations.lock``).

    Yields:
        None once the exclusive lock is held; the lock is released on exit.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as lock_file:
        if os.fstat(lock_file.fileno()).st_size == 0:
            lock_file.write(b"\0")
            lock_file.flush()
        lock_file.seek(0)
        lock_acquired = False
        try:
            _apply_advisory_lock(lock_file.fileno(), acquire=True)
            lock_acquired = True
            yield
        finally:
            # Only unlock a region this process actually locked; on Windows an
            # unlock of an unheld region raises and masks the real error (F67).
            if lock_acquired:
                _apply_advisory_lock(lock_file.fileno(), acquire=False)


def _apply_advisory_lock(fileno: int, *, acquire: bool) -> None:
    """Lock or unlock ``fileno`` using the platform-specific advisory lock API."""
    if sys.platform == "win32":
        import msvcrt

        if not acquire:
            msvcrt.locking(fileno, msvcrt.LK_UNLCK, 1)
            return
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                msvcrt.locking(fileno, msvcrt.LK_LOCK, 1)
                return
            except OSError as e:
                # EDEADLK only means that LK_LOCK gave up after its ten attempts.
                if e.errno != errno.EDEADLK or time.monotonic() >= deadline:
                    raise
    else:
        import fcntl

        fcntl.flock(fileno, fcntl.LOCK_EX if acquire else fcntl.LOCK_UN)


def relative_folder_is_safe(rel: str) -> bool:
    """Return True when ``rel`` is a plain relative folder path.

    Rejects leading slashes, Windows drive prefixes, and any ``..`` traversal
    segments. Empty and whitespace-only values are rejected too.

    Args:
        rel: Candidate relative folder path (forward or backslash separated).

    Returns:
        True if the value can be safely joined under a documents root.
    """
    value = str(rel).strip()
    if not value or value.startswith(("/", "\\")) or "\x00" in value:
        return False

    normalized = value.replace("\\", "/")
    if any(
        segment == ".." or segment.strip() == ".." for segment in normalized.split("/")
    ):
        return False
    return not PureWindowsPath(normalized).drive


def normalize_relative_folder(folder: str | Path) -> str:
    """Normalize a folder path to a clean, forward-slash-separated relative string without leading/trailing slashes.

    Example:
        'Finances\\\\Tax\\\\2024/' -> 'Finances/Tax/2024'
        '' or '.' -> ''
        'Vendors/Acme Inc.' -> 'Vendors/Acme Inc' (on Windows)
    """
    cleaned = str(folder).replace("\\", "/").strip()
    segments = [p.strip() for p in cleaned.split("/") if p.strip() and p.strip() != "."]
    if sys.platform == "win32":
        # Windows drops trailing periods when it creates a folder.
        segments = [p.rstrip(". ") or p for p in segments]
    return "/".join(segments)


def folder_key(folder: str | Path) -> str:
    """Return the key under which two spellings of one relative folder are equal.

    Letter case, slashes, blanks around a name and the way accents are composed
    do not matter; the folder on disk may be spelled in any of these forms.
    """
    return unicodedata.normalize("NFC", normalize_relative_folder(folder)).lower()


def is_review_folder(folder: str | Path, fallback_folder: str) -> bool:
    """Return True for the review folder, under either of its names, and all below it.

    Gemini answers with ``_Review_Needed``; the user can give the real folder
    another name with ``fallback_folder``.
    """
    key = folder_key(folder)
    roots = {folder_key(REVIEW_NEEDED_DIR), folder_key(fallback_folder)} - {""}
    return any(key == root or key.startswith(f"{root}/") for root in roots)


def resolve_collision(dest_folder: Path, filename: str) -> Path:
    """Check if the target file already exists, appending a numeric suffix if needed.

    E.g., ``240510_Invoice.pdf`` -> ``240510_Invoice_1.pdf``, ``240510_Invoice_2.pdf``, etc.

    Args:
        dest_folder: Destination directory.
        filename: Proposed base filename.

    Returns:
        Path to an available filename that does not currently exist.
    """
    candidate = dest_folder / filename
    if not candidate.exists():
        return candidate

    stem = Path(filename).stem
    suffix = Path(filename).suffix

    counter = 1
    while True:
        collision_candidate = dest_folder / f"{stem}_{counter}{suffix}"
        if not collision_candidate.exists():
            logger.info(
                "Collision detected for %s in %s; renamed to %s",
                filename,
                dest_folder,
                collision_candidate.name,
            )
            return collision_candidate
        counter += 1


def move_into(
    source: Path,
    folder: Path,
    name: str,
    *,
    keep_source: bool = False,
    staged: bool = False,
) -> Path:
    """Move ``source`` to a free name in ``folder``: complete or not at all.

    ``keep_source`` copies instead. ``staged`` marks a private copy in the app
    folder: a leftover there does not turn a finished move into a failure.
    """
    size = source.stat().st_size
    folder.mkdir(parents=True, exist_ok=True)
    dest = _reserve_name(folder, name)
    try:
        if keep_source:
            _copy_complete(source, dest)
        else:
            try:
                os.replace(source, dest)
            except OSError:  # another drive, or the file is in use
                _copy_complete(source, dest)
                remove_file(source)
    except BaseException as e:  # Ctrl+C must not leave the empty file either
        gone = not source.exists()
        if (
            isinstance(e, OSError)
            and (staged or gone)
            and dest.exists()
            and dest.stat().st_size == size
        ):
            logger.warning("Moved %s, but the clean-up failed: %s", source.name, e)
            return dest
        with contextlib.suppress(OSError):
            # Never delete what may be the only copy; an empty file is our own.
            if not gone or dest.stat().st_size == 0:
                remove_file(dest)
        raise
    return dest


def _reserve_name(folder: Path, name: str) -> Path:
    """Create an empty file under the first free name, so nobody else can take it."""
    stem, suffix, n = Path(name).stem, Path(name).suffix, 0
    while True:
        candidate = folder / (f"{stem}_{n}{suffix}" if n else name)
        try:
            candidate.touch(exist_ok=False)
            return candidate
        except FileExistsError:
            n += 1


def _copy_complete(source: Path, dest: Path) -> None:
    with open(source, "rb") as src:
        atomic_write(dest, lambda out: shutil.copyfileobj(src, out))
    st = source.stat()
    with contextlib.suppress(OSError):
        os.utime(dest, ns=(st.st_atime_ns, st.st_mtime_ns))


def remove_file(path: Path) -> None:
    """Delete a file, on Windows also a write-protected one."""
    try:
        path.unlink()
    except PermissionError:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & stat.S_IWRITE:  # the folder or another program refuses it
            raise
        path.chmod(mode | stat.S_IWRITE)
        try:
            path.unlink()
        except OSError:
            with contextlib.suppress(OSError):
                path.chmod(mode)
            raise


def remove_link(link: Path) -> None:
    """Remove a symbolic link after its document was filed; the document stays."""
    try:
        # Another program may have put a real file there since the filing began.
        if link.is_symlink():
            link.unlink()
    except OSError as e:
        logger.warning("Could not remove the link %s: %s", link, e)


def open_in_file_manager(path: Path) -> bool:
    """Open a file or directory in the system file manager (Explorer, xdg-open, Finder).

    Returns:
        True if successfully launched, False otherwise.
    """
    if not path.exists():
        logger.warning("Cannot open nonexistent path in file manager: %s", path)
        return False
    try:
        if sys.platform == "win32":
            os.startfile(str(path))  # type: ignore[attr-defined]
            return True
        import subprocess

        command = (
            ["open", str(path)] if sys.platform == "darwin" else ["xdg-open", str(path)]
        )
        subprocess.Popen(command)
        return True
    except OSError as e:
        logger.warning("Failed to open %s in file manager: %s", path, e)
        return False


def iter_lines_reversed(path: Path, chunk_size: int = 65536) -> Iterator[str]:
    """Yield lines from ``path`` from last to first without loading the file."""
    try:
        with open(path, "rb") as f:
            if not hasattr(f, "seek"):
                lines = list(f)
                for raw in reversed(lines):
                    if isinstance(raw, bytes):
                        yield raw.rstrip(b"\r\n").decode("utf-8", errors="replace")
                    else:
                        yield str(raw).rstrip("\r\n")
                return
            f.seek(0, os.SEEK_END)
            pos = f.tell()
            if pos == 0:
                return
            buffer = b""
            at_eof = True
            while pos > 0:
                read_size = min(chunk_size, pos)
                pos -= read_size
                f.seek(pos)
                data = f.read(read_size) + buffer
                parts = data.split(b"\n")
                buffer = parts[0]
                end_idx = len(parts) - 1 if at_eof and parts[-1] == b"" else len(parts)
                at_eof = False
                for raw in reversed(parts[1:end_idx]):
                    yield raw.rstrip(b"\r").decode("utf-8", errors="replace")
            if buffer:
                yield buffer.rstrip(b"\r").decode("utf-8", errors="replace")
    except FileNotFoundError:
        return
