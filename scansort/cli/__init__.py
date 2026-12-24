"""CLI argument parsing and subcommand handlers (lazily loaded)."""

import importlib

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "main_cli": ("scansort.cli.root", "main_cli"),
    "_attach_parent_console": ("scansort.cli.root", "_attach_parent_console"),
    "build_parser": ("scansort.cli.parser", "build_parser"),
    "handle_watch": ("scansort.cli.watch", "handle_watch"),
    "handle_file": ("scansort.cli.file_cmd", "handle_file"),
    "handle_config": ("scansort.cli.config", "handle_config"),
    "handle_undo": ("scansort.cli.undo", "handle_undo"),
    "handle_review": ("scansort.cli.review", "handle_review"),
    "handle_rescan": ("scansort.cli.rescan", "handle_rescan"),
    "handle_ocr_backfill": ("scansort.cli.ocr", "handle_ocr_backfill"),
    "handle_check_update": ("scansort.cli.update", "handle_check_update"),
    "handle_self_update": ("scansort.cli.update", "handle_self_update"),
    "handle_logs": ("scansort.cli.logs", "handle_logs"),
    "handle_history": ("scansort.cli.history", "handle_history"),
    "handle_stats": ("scansort.cli.stats", "handle_stats"),
    "handle_memory": ("scansort.cli.memory", "handle_memory"),
    "handle_help": ("scansort.cli.help", "handle_help"),
    "handle_completion": ("scansort.cli.completion", "handle_completion"),
}


def __getattr__(name: str) -> object:
    spec = _LAZY_EXPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_path, attr = spec
    value = getattr(importlib.import_module(module_path), attr)
    globals()[name] = value
    return value


__all__ = list(_LAZY_EXPORTS)
