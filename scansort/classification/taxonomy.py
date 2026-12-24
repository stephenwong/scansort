"""Folder mapping and taxonomy discovery engine for scanning pre-existing Documents directories."""

import json
import logging
import os
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any

from scansort.classification.hints import load_folder_hints
from scansort.core.config import get_default_app_dir
from scansort.core.constants import (
    DEFAULT_IGNORED_FOLDERS,
    DEFAULT_MAX_FOLDER_DEPTH,
    FOLDER_MAP_FILENAME,
    REVIEW_NEEDED_DIR,
)
from scansort.core.fs import atomic_write, folder_key, normalize_relative_folder

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_IGNORED_FOLDERS",
    "FolderMapper",
    "build_taxonomy_tree",
    "find_existing_folder",
    "folder_is_discoverable",
    "format_taxonomy_for_prompt",
    "render_taxonomy_tree",
    "run_rescan",
    "scan_documents_folders",
]


TAXONOMY_CACHE_MAX_AGE_SECONDS: float = 3600.0

FILE_ATTRIBUTE_HIDDEN: int = 0x2


def _is_hidden_directory(path: Path) -> bool:
    """Return True on Windows when the directory carries the hidden attribute."""
    if sys.platform != "win32":
        return False
    try:
        attrs = getattr(os.stat(path, follow_symlinks=False), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attrs & FILE_ATTRIBUTE_HIDDEN)


def scan_documents_folders(
    docs_root: Path,
    max_depth: int = DEFAULT_MAX_FOLDER_DEPTH,
    fallback_folder: str = REVIEW_NEEDED_DIR,
    ignored_folders: set[str] | None = None,
    unreadable: list[str] | None = None,
) -> list[str]:
    """Scan documents root directory recursively and return valid relative subfolder paths.

    Args:
        docs_root: Absolute path to Documents root.
        max_depth: Maximum directory recursion depth.
        fallback_folder: Name of the review/fallback folder to ignore from target list.
        ignored_folders: Set of folder names in lowercase to exclude directly
            below the documents root (folders that programs create there).
        unreadable: Optional list that collects every folder that could not be
            listed, so that the caller knows that the result is incomplete.

    Returns:
        Sorted list of relative POSIX folder paths (e.g. 'Finances/Banking/ANZ').
    """
    if not docs_root.is_dir():
        if unreadable is not None:
            unreadable.append(str(docs_root))
        return []

    ignored = (
        ignored_folders if ignored_folders is not None else DEFAULT_IGNORED_FOLDERS
    )
    fallback_key = folder_key(fallback_folder)
    discovered: list[str] = []

    def _walk(current: Path, current_depth: int) -> None:
        if current_depth > max_depth:
            return

        try:
            entries = list(current.iterdir())
        except OSError as e:
            logger.debug("Skipping inaccessible directory %s: %s", current, e)
            if unreadable is not None:
                unreadable.append(str(current))
            return

        subdirs: list[Path] = []
        for p in entries:
            try:
                # The type comes from the listing itself: no query per file, which
                # is slow on a network drive, and no hidden error.
                if p.info.is_dir():
                    if p.is_symlink() or p.is_junction():
                        # A link resolving outside documents_root would be
                        # advertised but always rejected by the dispatcher,
                        # silently mis-routing every matching document.
                        logger.debug("Skipping linked taxonomy entry %s.", p)
                        continue
                    if _is_hidden_directory(p):
                        logger.debug("Skipping hidden taxonomy entry %s.", p)
                        continue
                    subdirs.append(p)
            except OSError as e:
                logger.debug("Skipping inaccessible entry %s: %s", p, e)
                if unreadable is not None:
                    unreadable.append(str(p))

        for subdir in sorted(subdirs):
            name = subdir.name
            rel_path = subdir.relative_to(docs_root).as_posix()

            # Skip dotfolders, fallback folder (case-insensitive), and noise folders
            if (
                name.startswith(".")
                or folder_key(rel_path) == fallback_key
                or (current_depth == 1 and name.lower() in ignored)
            ):
                continue

            discovered.append(rel_path)

            _walk(subdir, current_depth + 1)

    _walk(docs_root, 1)
    return sorted(discovered)


def find_existing_folder(
    folder: str, docs_root: Path, max_depth: int, fallback_folder: str
) -> str:
    """Return *folder* spelled like the folders that exist on disk.

    An exact name wins over a look-alike, also one with a blank at its start or
    end; pass the text as it was typed or stored. Next comes the name without stray
    blanks and slashes. For a new folder only its existing parents are replaced, so
    that it does not get a second parent that looks the same.
    """
    existing = scan_documents_folders(docs_root, max_depth, fallback_folder)
    parts = folder.replace("\\", "/").strip("/").split("/")
    for depth in range(len(parts), 0, -1):
        head = "/".join(parts[:depth])
        key = folder_key(head)
        matches = [name for name in existing if folder_key(name) == key]
        if matches:
            exact = (n for n in (head, normalize_relative_folder(head)) if n in matches)
            name = next(exact, matches[0])
            below = normalize_relative_folder("/".join(parts[depth:]))
            return f"{name}/{below}" if below else name
    return normalize_relative_folder(folder)


def folder_is_discoverable(folder: str, max_depth: int) -> bool:
    """Return True when the folder scan would list *folder* if it existed."""
    parts = [part for part in normalize_relative_folder(folder).split("/") if part]
    return (
        0 < len(parts) <= max_depth
        and not any(part.startswith(".") for part in parts)
        and parts[0].lower() not in DEFAULT_IGNORED_FOLDERS
    )


def build_taxonomy_tree(folders: list[str]) -> dict[str, dict]:
    """Build a nested dictionary tree from a list of POSIX folder paths."""
    tree: dict[str, dict] = {}
    for folder in sorted(folders):
        parts = [p for p in folder.split("/") if p]
        curr = tree
        for part in parts:
            if part not in curr:
                curr[part] = {}
            curr = curr[part]
    return tree


def render_taxonomy_tree(folders: list[str]) -> list[str]:
    """Render a list of folder paths as an indented visual box-drawing tree."""
    tree = build_taxonomy_tree(folders)
    lines: list[str] = []

    def _render(node: dict[str, dict], prefix: str = "") -> None:
        keys = list(node.keys())
        for idx, key in enumerate(keys):
            is_last = idx == len(keys) - 1
            connector = "└── " if is_last else "├── "
            lines.append(f"{prefix}{connector}{key}")
            child_prefix = f"{prefix}{'    ' if is_last else '│   '}"
            _render(node[key], child_prefix)

    _render(tree)
    return lines


def format_taxonomy_for_prompt(
    folders: list[str], hints: dict[str, list[str]] | None = None
) -> str:
    """Format discovered folders and keyword hints into an optimized prompt block for Gemini.

    Args:
        folders: List of relative folder paths.
        hints: Optional dictionary mapping folder paths to keyword hints.

    Returns:
        Formatted multi-line string for prompt injection.
    """
    if not folders:
        return "No pre-existing folders detected."

    active_hints: dict[str, list[str]] = {}
    for name, words in (hints or {}).items():
        merged = active_hints.setdefault(folder_key(name), [])
        merged.extend(word for word in words if word not in merged)
    lines = ["AVAILABLE DESTINATION FOLDERS:"]
    for folder in sorted(folders):
        folder_hints = active_hints.get(folder_key(folder))
        hints_suffix = f" (Hints: {', '.join(folder_hints)})" if folder_hints else ""
        depth = folder.count("/")
        if depth == 0:
            lines.append(f"- {folder}{hints_suffix}")
        else:
            indent = "  " * depth
            lines.append(f"{indent}└── {folder}{hints_suffix}")

    return "\n".join(lines)


def run_rescan(cfg, mapper_cls=None) -> list[str]:
    """Discover and refresh folder taxonomy for configured documents root."""
    cls = mapper_cls if mapper_cls is not None else FolderMapper
    mapper = cls(
        docs_root=cfg.documents_root,
        max_depth=cfg.max_folder_depth,
        fallback_folder=cfg.fallback_folder,
    )
    return mapper.refresh()


class FolderMapper:
    """Manages folder taxonomy discovery, caching, and prompt generation."""

    def __init__(
        self,
        docs_root: Path,
        cache_path: Path | None = None,
        hints_path: Path | None = None,
        max_depth: int = DEFAULT_MAX_FOLDER_DEPTH,
        fallback_folder: str = REVIEW_NEEDED_DIR,
    ) -> None:
        self.docs_root = docs_root
        self.cache_path = cache_path or (get_default_app_dir() / FOLDER_MAP_FILENAME)
        self.hints_path = hints_path
        self.max_depth = max_depth
        self.fallback_folder = fallback_folder
        # The worker reads the list while the tray or Settings refresh it.
        self._lock = threading.RLock()
        self._cached_folders: list[str] | None = None
        self._cache_mtime: float | None = None
        self._rescan_due = False

    def reconfigure(
        self, docs_root: Path, max_depth: int, fallback_folder: str
    ) -> list[str]:
        """Take over new settings and scan with them in one step."""
        with self._lock:
            self.docs_root = docs_root
            self.max_depth = max_depth
            self.fallback_folder = fallback_folder
            return self.refresh()

    def refresh(self) -> list[str]:
        """Scan documents root and write results to the cache file.

        A list with unreadable folders is returned but never cached, so that the
        next :meth:`get_taxonomy` scans again. It also does so after a failed write,
        because the file then still holds the older list.
        """
        with self._lock:
            unreadable: list[str] = []
            folders = scan_documents_folders(
                docs_root=self.docs_root,
                max_depth=self.max_depth,
                fallback_folder=self.fallback_folder,
                unreadable=unreadable,
            )
            self._rescan_due = bool(unreadable)
            if unreadable:
                logger.warning(
                    "Folder list is incomplete and will be read again at the next"
                    " scan. Not readable: %s",
                    ", ".join(unreadable[:5]),
                )
                self._cached_folders = None
                self._cache_mtime = None
                return folders

            self._cached_folders = folders
            cache_data = {
                "documents_root": str(self.docs_root),
                "max_depth": self.max_depth,
                "fallback_folder": self.fallback_folder,
                "folders": folders,
            }
            try:
                atomic_write(self.cache_path, json.dumps(cache_data, indent=2))
                if self.cache_path.exists():
                    self._cache_mtime = self.cache_path.stat().st_mtime
            except (OSError, ValueError) as e:
                self._rescan_due = True
                logger.warning(
                    "Failed to write folder cache to %s: %s", self.cache_path, e
                )

            logger.info(
                "Discovered %d destination folders in taxonomy under %s",
                len(folders),
                self.docs_root,
            )
            return list(folders)

    def _is_memory_cache_valid(self) -> bool:
        """Check if in-memory cache is present and matches the disk file modification time."""
        if self._cached_folders is None:
            return False
        try:
            if self.cache_path.exists():
                current_mtime = self.cache_path.stat().st_mtime
                if self._cache_mtime is not None and current_mtime != self._cache_mtime:
                    self._cached_folders = None
                    return False
        except OSError:
            pass
        return self._cached_folders is not None

    def _cache_is_fresh(self) -> bool:
        """Return True when the cached taxonomy is younger than the TTL.

        A time far in the future comes from a clock that was wrong; it must not
        keep the list fresh until that time is reached.
        """
        if self._cache_mtime is None:
            return False
        return abs(time.time() - self._cache_mtime) <= TAXONOMY_CACHE_MAX_AGE_SECONDS

    def _load_from_disk_cache(self) -> list[str] | None:
        """Load taxonomy from the disk cache file if it was made with the current settings."""
        if not self.cache_path.exists():
            return None
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                cached_root = data.get("documents_root")
                if (
                    isinstance(cached_root, str)
                    and cached_root
                    and Path(cached_root).resolve() == self.docs_root.resolve()
                    and data.get("max_depth") == self.max_depth
                    and data.get("fallback_folder") == self.fallback_folder
                ):
                    folders = data.get("folders", [])
                    if isinstance(folders, list):
                        self._cached_folders = [str(f) for f in folders]
                        self._cache_mtime = self.cache_path.stat().st_mtime
                        return self._prune_discoverable(self._cached_folders)
        except OSError, ValueError, TypeError:
            pass
        return None

    def _entry_is_discoverable(self, entry: Path) -> bool:
        """Mirror the live-scan predicates for a cached taxonomy entry in one stat."""
        try:
            st = os.lstat(entry)
        except OSError:
            return False
        if not stat.S_ISDIR(st.st_mode):
            return False
        if sys.platform == "win32":
            attrs = getattr(st, "st_file_attributes", 0)
            if attrs & FILE_ATTRIBUTE_HIDDEN:
                return False
            # 0x400 = FILE_ATTRIBUTE_REPARSE_POINT. Junctions have it, but ordinary
            # OneDrive folders can have it too, and the live scan lists those.
            if attrs & 0x400 and entry.is_junction():
                return False
        return True

    def _prune_discoverable(self, folders: list[Any]) -> list[str]:
        """Drop cached entries that no longer exist or became symlinks/hidden.

        Everything below a dropped folder goes too, as a fresh scan never enters it.
        """
        kept: list[str] = []
        dropped: tuple[str, ...] = ()
        for folder in sorted(str(f) for f in folders):
            if folder.startswith(dropped):
                continue
            if self._entry_is_discoverable(self.docs_root / folder):
                kept.append(folder)
            else:
                dropped += (f"{folder}/",)
        return kept

    def get_taxonomy(self) -> list[str]:
        """Return the current taxonomy, re-scanning when the cache is stale.

        Newly created or renamed folders are picked up automatically once the
        cached scan is older than the TTL, and stale entries whose directories
        no longer exist are pruned on load.
        """
        with self._lock:
            if not self._rescan_due:
                if self._is_memory_cache_valid() and self._cache_is_fresh():
                    cached = self._cached_folders
                    if cached is not None:
                        # A folder deleted after the last scan must not be
                        # advertised (and re-created by the dispatcher) within the
                        # TTL window. The full list stays cached: the folder may
                        # only be out of reach for a moment.
                        return self._prune_discoverable(cached)
                disk_folders = self._load_from_disk_cache()
                if disk_folders is not None and self._cache_is_fresh():
                    return disk_folders
            return self.refresh()

    def get_prompt_string(self) -> str:
        """Return the taxonomy formatted for the Gemini prompt."""
        folders = self.get_taxonomy()
        hints = load_folder_hints(self.hints_path)
        return format_taxonomy_for_prompt(folders, hints)
