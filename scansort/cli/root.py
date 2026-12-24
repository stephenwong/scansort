"""Main CLI router, logging initialization, and parent console attachment."""

import importlib
import logging
import traceback
from collections.abc import Callable

from scansort.cli.args import CliArgs
from scansort.cli.parser import build_parser
from scansort.logging import configure_file_logging
from scansort.platform.console import attach_parent_console

logger = logging.getLogger(__name__)

# Backward compatibility alias
_attach_parent_console = attach_parent_console

_LAZY_HANDLERS: dict[str, tuple[str, str]] = {
    "handle_watch": ("scansort.cli.watch", "handle_watch"),
    "handle_file": ("scansort.cli.file_cmd", "handle_file"),
    "handle_config": ("scansort.cli.config", "handle_config"),
    "handle_undo": ("scansort.cli.undo", "handle_undo"),
    "handle_ocr_backfill": ("scansort.cli.ocr", "handle_ocr_backfill"),
    "handle_review": ("scansort.cli.review", "handle_review"),
    "handle_rescan": ("scansort.cli.rescan", "handle_rescan"),
    "handle_check_update": ("scansort.cli.update", "handle_check_update"),
    "handle_self_update": ("scansort.cli.update", "handle_self_update"),
    "handle_logs": ("scansort.cli.logs", "handle_logs"),
    "handle_history": ("scansort.cli.history", "handle_history"),
    "handle_stats": ("scansort.cli.stats", "handle_stats"),
    "handle_memory": ("scansort.cli.memory", "handle_memory"),
    "handle_help": ("scansort.cli.help", "handle_help"),
    "handle_completion": ("scansort.cli.completion", "handle_completion"),
}

_COMMAND_TO_HANDLER: dict[str, str] = {
    "watch": "handle_watch",
    "file": "handle_file",
    "config": "handle_config",
    "undo": "handle_undo",
    "ocr-backfill": "handle_ocr_backfill",
    "review": "handle_review",
    "rescan": "handle_rescan",
    "check-update": "handle_check_update",
    "logs": "handle_logs",
    "history": "handle_history",
    "stats": "handle_stats",
    "memory": "handle_memory",
    "completion": "handle_completion",
}


def __getattr__(name: str) -> object:
    spec = _LAZY_HANDLERS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_path, attr = spec
    fn = getattr(importlib.import_module(module_path), attr)
    globals()[name] = fn
    return fn


def _resolve_handler(name: str) -> Callable:
    existing = globals().get(name)
    if existing is not None:
        return existing  # type: ignore[return-value]
    return __getattr__(name)  # type: ignore[return-value]


def main_cli(args: list[str] | None = None) -> int:
    """Main CLI execution router."""
    attach_parent_console()
    parser = build_parser()
    parsed = parser.parse_args(args)
    cli_args = CliArgs.from_namespace(parsed)
    log_level = logging.DEBUG if cli_args.verbose else logging.INFO
    configure_file_logging(level=log_level)

    command = "self-update" if cli_args.self_update else cli_args.command or "watch"
    try:
        if cli_args.self_update:
            return _resolve_handler("handle_self_update")(cli_args.self_update)

        if command == "help":
            return _resolve_handler("handle_help")(parsed, parser=parser)

        handler_name = _COMMAND_TO_HANDLER.get(command, "handle_watch")
        return _resolve_handler(handler_name)(parsed)
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        raise  # The reader of the output, such as ``head``, has closed it: no defect.
    except Exception:
        from scansort.platform.secrets import redact_secrets_from_text

        logger.error(
            "Unhandled error in '%s': %s",
            command,
            redact_secrets_from_text(traceback.format_exc()),
        )
        raise
