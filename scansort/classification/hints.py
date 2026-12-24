"""User keyword hint manager to steer Gemini classification for personal folder taxonomies."""

import json
import logging
from pathlib import Path

from scansort.core.config import get_default_app_dir
from scansort.core.constants import HINTS_FILENAME
from scansort.core.fs import (
    atomic_write,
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
        for folder, keywords in data.items():
            norm_folder = normalize_folder_key(folder)
            if not norm_folder:
                continue
            if isinstance(keywords, list):
                clean_keywords = _normalize_keywords(keywords)
                if clean_keywords:
                    normalized[norm_folder] = clean_keywords

        if len(_HINTS_CACHE) >= 8:
            _HINTS_CACHE.clear()
        _HINTS_CACHE[str(path)] = (sig, normalized)
        logger.debug("Loaded %d folder hint mappings from %s", len(normalized), path)
        return {k: list(v) for k, v in normalized.items()}
    except (json.JSONDecodeError, OSError, ValueError) as e:
        logger.warning("Failed to load folder hints from %s: %s", path, e)
        return {}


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
    atomic_write(path, serialized)
    _HINTS_CACHE.pop(str(path), None)
    logger.debug("Saved %d folder hint mappings to %s", len(hints), path)


def add_folder_hint(
    folder: str,
    keywords: list[str] | str,
    hints_path: Path | None = None,
) -> dict[str, list[str]]:
    """Add one or more keyword hints for a target folder and persist to disk.

    Args:
        folder: Target destination folder path.
        keywords: Keyword string or list of keyword strings to associate.
        hints_path: Optional custom path to folder_hints.json.

    Returns:
        Updated dictionary of all folder hint mappings.
    """
    path = hints_path or get_default_hints_path()
    norm_folder = normalize_folder_key(folder)
    if not norm_folder:
        return load_folder_hints(path)

    kw_list = [keywords] if isinstance(keywords, str) else list(keywords)
    clean_kws = _normalize_keywords(kw_list)
    lock_path = path.parent / (path.name + ".lock")
    with interprocess_file_lock(lock_path):
        current = load_folder_hints(path)
        existing_kws = current.get(norm_folder, [])
        updated_kws = list(existing_kws)
        for clean_kw in clean_kws:
            if clean_kw not in updated_kws:
                updated_kws.append(clean_kw)

        if updated_kws != existing_kws:
            current[norm_folder] = updated_kws
            save_folder_hints(current, path)

    return current
