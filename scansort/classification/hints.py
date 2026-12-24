"""User keyword hint manager to steer Gemini classification for personal folder taxonomies."""

import json
import logging
from pathlib import Path
from typing import Any

from scansort.core.config import get_default_app_dir
from scansort.core.constants import HINTS_FILENAME
from scansort.core.fs import (
    atomic_write,
    folder_key,
    interprocess_file_lock,
    normalize_relative_folder,
)

logger = logging.getLogger(__name__)


def normalize_folder_key(folder: str) -> str:
    """Normalize folder path by converting backslashes and stripping whitespace/slashes."""
    return normalize_relative_folder(folder)


def get_default_hints_path() -> Path:
    """Return the default path to folder_hints.json."""
    return get_default_app_dir() / HINTS_FILENAME


def _normalize_keywords(keywords) -> list[str]:
    """Return cleaned, lowercased keyword strings from an iterable."""
    return [kw.strip().lower() for kw in keywords if isinstance(kw, str) and kw.strip()]


def _entry_keywords(entry: Any) -> list[str]:
    """Return the keywords of one entry in the file: a string or a list of them."""
    entry = [entry] if isinstance(entry, str) else entry
    return _normalize_keywords(entry) if isinstance(entry, list) else []


_HINTS_CACHE: dict[str, tuple[tuple[int, int, int], dict[str, list[str]]]] = {}


def load_folder_hints(hints_path: Path | None = None) -> dict[str, list[str]]:
    """Load user keyword hints mapping folder paths to relevant search terms.

    Args:
        hints_path: Optional custom path to folder_hints.json.

    Returns:
        Dictionary mapping normalized folder paths (forward slashes) to lists of keyword strings.
    """
    path = hints_path or get_default_hints_path()
    try:
        st = path.stat()
    except OSError:
        _HINTS_CACHE.pop(str(path), None)
        return {}

    sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    cached = _HINTS_CACHE.get(str(path))
    if cached is not None and cached[0] == sig:
        return {k: list(v) for k, v in cached[1].items()}

    try:
        content = path.read_text(encoding="utf-8-sig")
        data = json.loads(content)
        if not isinstance(data, dict):
            logger.warning("Invalid folder_hints.json format, expected dictionary.")
            return {}

        normalized: dict[str, list[str]] = {}
        for folder, entry in data.items():
            norm_folder = normalize_folder_key(folder)
            clean_keywords = _entry_keywords(entry)
            if norm_folder and clean_keywords:
                # The file can hold two spellings of one folder.
                known = normalized.setdefault(norm_folder, [])
                known.extend(kw for kw in clean_keywords if kw not in known)

        if len(_HINTS_CACHE) >= 8:
            _HINTS_CACHE.clear()
        _HINTS_CACHE[str(path)] = (sig, normalized)
        logger.debug("Loaded %d folder hint mappings from %s", len(normalized), path)
        return {k: list(v) for k, v in normalized.items()}
    except (json.JSONDecodeError, OSError, ValueError) as e:
        logger.warning("Failed to load folder hints from %s: %s", path, e)
        return {}


def _read_stored_hints(path: Path) -> dict[str, Any]:
    """Return the JSON object in the hints file as it is; empty if there is no file.

    Raises:
        OSError: If the file cannot be read or does not hold a JSON object.
    """
    try:
        stored = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except ValueError as e:
        raise OSError(f"Hints file {path} is not valid JSON ({e})") from e
    if not isinstance(stored, dict):
        raise OSError(f"Hints file {path} is not a JSON object")
    return stored


def save_folder_hints(
    hints: dict[str, list[str]], hints_path: Path | None = None
) -> None:
    """Atomically write user keyword hints to folder_hints.json.

    Args:
        hints: Dictionary mapping normalized relative folder paths to keyword strings.
        hints_path: Optional custom path to folder_hints.json.
    """
    path = hints_path or get_default_hints_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(hints, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    atomic_write(path.resolve() if path.is_symlink() else path, serialized)
    _HINTS_CACHE.pop(str(path), None)
    logger.debug("Saved %d folder hint mappings to %s", len(hints), path)


def move_folder_hints(old: str, new: str, hints_path: Path | None = None) -> None:
    """Give the keywords of the folder *old* to *new* and drop the entry of *old*.

    Every other entry is written back unchanged, also one that
    :func:`load_folder_hints` skips.

    Raises:
        OSError: If the file is damaged, unreadable, or cannot be written.
    """
    path = hints_path or get_default_hints_path()
    if not path.exists():
        return

    lock_path = path.parent / (path.name + ".lock")
    with interprocess_file_lock(lock_path):
        raw = _read_stored_hints(path)
        old_names = [name for name in raw if folder_key(name) == folder_key(old)]
        moved = [kw for name in old_names for kw in _entry_keywords(raw.pop(name))]
        if not moved:
            return
        target = next(
            (name for name in raw if folder_key(name) == folder_key(new)),
            normalize_folder_key(new),
        )
        raw[target] = list(dict.fromkeys(_entry_keywords(raw.get(target)) + moved))
        save_folder_hints(raw, path)


def add_folder_hint(
    folder: str,
    keywords: list[str] | str,
    hints_path: Path | None = None,
) -> dict[str, list[str]]:
    """Add one or more keyword hints for a target folder and persist to disk.

    Only the entry of this folder changes; all others are written back as they are.

    Args:
        folder: Target destination folder path.
        keywords: Keyword string or list of keyword strings to associate.
        hints_path: Optional custom path to folder_hints.json.

    Returns:
        Updated dictionary of all folder hint mappings.

    Raises:
        OSError: If the file cannot be read, parsed, or written. A damaged file
            is left alone, so that the user can repair it.
    """
    path = hints_path or get_default_hints_path()
    norm_folder = normalize_folder_key(folder)
    if not norm_folder:
        return load_folder_hints(path)

    kw_list = [keywords] if isinstance(keywords, str) else list(keywords)
    clean_kws = _normalize_keywords(kw_list)
    lock_path = path.parent / (path.name + ".lock")
    with interprocess_file_lock(lock_path):
        raw = _read_stored_hints(path)
        name = norm_folder
        if name not in raw:
            # Keep one entry per folder, however its name was typed.
            key = folder_key(norm_folder)
            name = next((k for k in raw if folder_key(k) == key), norm_folder)
        known = _entry_keywords(raw.get(name))
        new = [kw for kw in dict.fromkeys(clean_kws) if kw not in known]
        if new:
            raw[name] = known + new
            save_folder_hints(raw, path)
        return load_folder_hints(path)
