"""Core configuration, filesystem, timezone, and domain constants."""

import importlib

from scansort import __version__

_LAZY_EXPORTS: dict[str, str] = {
    "AppConfig": "scansort.core.config",
    "get_default_app_dir": "scansort.core.config",
    "get_default_config_path": "scansort.core.config",
    "load_config": "scansort.core.config",
    "save_config": "scansort.core.config",
    "CONFIG_FILENAME": "scansort.core.constants",
    "DEFAULT_AUTHOR": "scansort.core.constants",
    "DEFAULT_CREATOR": "scansort.core.constants",
    "DEFAULT_DESCRIPTION": "scansort.core.constants",
    "DEFAULT_DPI": "scansort.core.constants",
    "DEFAULT_GEMINI_MODEL": "scansort.core.constants",
    "DEFAULT_IGNORED_FOLDERS": "scansort.core.constants",
    "DEFAULT_MAX_FOLDER_DEPTH": "scansort.core.constants",
    "DUPLICATES_DIR": "scansort.core.constants",
    "FOLDER_MAP_FILENAME": "scansort.core.constants",
    "HINTS_FILENAME": "scansort.core.constants",
    "HISTORY_CSV_NAME": "scansort.core.constants",
    "HISTORY_JSONL_NAME": "scansort.core.constants",
    "IGNORED_PREFIXES": "scansort.core.constants",
    "INSTANCE_LOCK_FILENAME": "scansort.core.constants",
    "LOG_FILENAME": "scansort.core.constants",
    "MAX_DESCRIPTION_LENGTH": "scansort.core.constants",
    "MIN_CONFIDENCE_THRESHOLD": "scansort.core.constants",
    "MIRROR_HISTORY_CSV_NAME": "scansort.core.constants",
    "OPERATIONS_LOCK_FILENAME": "scansort.core.constants",
    "REVERSIBLE_STATUSES": "scansort.core.constants",
    "REVIEW_NEEDED_DIR": "scansort.core.constants",
    "STATUS_COLLISION_RENAMED": "scansort.core.constants",
    "STATUS_DUPLICATE": "scansort.core.constants",
    "STATUS_FAILED": "scansort.core.constants",
    "STATUS_SUCCESS": "scansort.core.constants",
    "STATUS_UNDONE": "scansort.core.constants",
    "SUPPORTED_EXTENSIONS": "scansort.core.constants",
    "SUPPORTED_GEMINI_MODELS": "scansort.core.constants",
    "TEMPORARY_EXTENSIONS": "scansort.core.constants",
    "UNDONE_PREFIX": "scansort.core.constants",
    "UPDATE_LOCK_FILENAME": "scansort.core.constants",
    "UPDATE_STATE_FILENAME": "scansort.core.constants",
    "atomic_write": "scansort.core.fs",
    "interprocess_file_lock": "scansort.core.fs",
    "normalize_relative_folder": "scansort.core.fs",
    "open_in_file_manager": "scansort.core.fs",
    "relative_folder_is_safe": "scansort.core.fs",
    "resolve_collision": "scansort.core.fs",
    "SYDNEY_TZ": "scansort.core.timeutil",
    "sydney_now": "scansort.core.timeutil",
}


def __getattr__(name: str) -> object:
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_path), name)
    globals()[name] = value
    return value


__all__ = ["__version__", *_LAZY_EXPORTS]
