"""Configuration viewing and modification CLI subcommand handler."""

import argparse
import contextlib
import logging
import sys
from pathlib import Path
from typing import Any

from scansort import __version__
from scansort.cli.args import CliArgs
from scansort.core.config import (
    AppConfig,
    expand_folder,
    get_default_app_dir,
    get_default_config_path,
    load_config,
    resolve_folder,
    save_config,
)
from scansort.core.constants import OPERATIONS_LOCK_FILENAME
from scansort.core.fs import interprocess_file_lock
from scansort.platform.autorun import (
    disable_autorun,
    enable_autorun,
    is_autorun_enabled,
)
from scansort.platform.context_menu import (
    disable_context_menu,
    disable_ocr_menu,
    enable_context_menu,
    enable_ocr_menu,
    is_context_menu_enabled,
    is_ocr_menu_enabled,
)
from scansort.platform.secrets import (
    get_api_key,
    mask_api_key,
    redact_secrets_from_text,
    set_api_key,
)
from scansort.platform.toasts import show_toast

logger = logging.getLogger(__name__)

_TRUTHY_TOKENS = frozenset({"true", "1", "yes", "enable", "enabled"})
_FALSY_TOKENS = frozenset({"false", "0", "no", "disable", "disabled"})

_RESTART_HINT = "If ScanSort is running, restart it to apply the change."

# Flags that mutate persisted state; combining them with --set/--get is rejected
# rather than silently applying only one.
_MUTATION_FLAGS = (
    "set_key",
    "watch_folder",
    "documents_folder",
    "gemini_model",
    "fallback_folder",
    "max_depth",
    "mirror_csv",
    "auto_update",
    "update_check_interval",
    "dry_run",
    "autostart",
    "context_menu",
    "ocr",
    "ocr_menu",
    "rag_memory",
)


def _has_other_mutations(args: CliArgs, exclude: str | None = None) -> bool:
    """Return True when a mutation flag other than ``exclude`` is present."""
    return any(
        attr != exclude and getattr(args, attr, None) is not None
        for attr in _MUTATION_FLAGS
    )


def _try_save_config(cfg: AppConfig) -> bool:
    """Persist configuration, printing user-friendly error on failure."""
    try:
        save_config(cfg)
        return True
    except OSError as e:
        print(f"Error saving configuration: {e}", file=sys.stderr)
        return False


def report_outcome(message: str, *, error: bool = False) -> None:
    """Print *message*; without a console also log it and show it as a toast.

    The packaged app has no output streams when it is started from Explorer, so
    a printed message alone would reach nobody.
    """
    print(message, file=sys.stderr if error else sys.stdout)
    if sys.stdout is None:
        message = redact_secrets_from_text(message)
        logger.log(logging.ERROR if error else logging.INFO, "%s", message)
        show_toast("ScanSort", message)


def _load_config_or_exit(requested: dict[str, Any] | None = None) -> AppConfig | None:
    """Load configuration, reporting a diagnostic and returning None on failure.

    When the stored settings are invalid, the *requested* values are tried in
    their place, so that a command can replace the value that is wrong.
    """
    try:
        return load_config(strict=True)
    except ValueError as e:
        error = e
    if requested:
        try:
            return load_config(strict=True, overrides=requested)
        except ValueError as e:
            error = e
    # Nobody sees what the start at login prints on Linux.
    logger.info("Configuration error: %s", redact_secrets_from_text(str(error)))
    report_outcome(f"Configuration error: {error}", error=True)
    return None


def _with_overrides(cfg: AppConfig, **overrides: Any) -> AppConfig | None:
    """Return *cfg* with *overrides* applied and re-validated, or None on failure."""
    try:
        return AppConfig(**{**cfg.model_dump(), **overrides})
    except ValueError as e:
        report_outcome(f"Configuration error: {e}", error=True)
        return None


def _convert_set_value(field_name: str, raw_val: str) -> Any:
    """Convert the text given with ``--set`` to the type of the field.

    Raises:
        ValueError: With a message for the user, if the text does not fit.
    """
    field_type = AppConfig.model_fields[field_name].annotation
    if field_type is bool:
        token = raw_val.lower()
        if token in _TRUTHY_TOKENS:
            return True
        if token in _FALSY_TOKENS:
            return False
        raise ValueError(f"Invalid boolean value for {field_name}: {raw_val}")
    if field_type is int:
        try:
            return int(raw_val)
        except ValueError as e:
            raise ValueError(
                f"Invalid integer value for {field_name}: {raw_val}"
            ) from e
    if field_type is Path:
        if not raw_val:
            raise ValueError(f"Error: {field_name} must not be empty.")
        return resolve_folder(expand_folder(raw_val))
    return raw_val


def _requested_fields(args: CliArgs) -> dict[str, Any]:
    """Return the settings this command changes, converted, keyed by config field.

    Raises:
        ValueError: With a message for the user, if ``--set`` cannot be applied.
    """
    if args.set:
        if len(args.set) > 1:
            raise ValueError("Error: --set can be used only once per command.")
        name, raw_val = args.set[0]
        field_name = name.strip().lower()
        if field_name not in AppConfig.model_fields:
            raise ValueError(f"Unknown configuration field: {name}")
        if _has_other_mutations(args):
            raise ValueError(
                "Error: --set cannot be combined with other mutation flags."
            )
        return {field_name: _convert_set_value(field_name, raw_val.strip())}

    folders = {
        "watch_folder": args.watch_folder,
        "documents_root": args.documents_folder,
    }
    values = {
        "gemini_model": args.gemini_model,
        "fallback_folder": args.fallback_folder,
        "max_folder_depth": args.max_depth,
        "update_check_interval_days": args.update_check_interval,
    }
    toggles = {
        "mirror_log_to_documents": args.mirror_csv,
        "auto_update": args.auto_update,
        "dry_run": args.dry_run,
        "ocr_enabled": args.ocr,
        "rag_memory_enabled": args.rag_memory,
    }
    return {
        **{
            k: resolve_folder(expand_folder(v))
            for k, v in folders.items()
            if v is not None
        },
        **{k: v for k, v in values.items() if v is not None},
        **{k: v == "enable" for k, v in toggles.items() if v},
    }


def _create_requested_folders(requested: dict[str, Any], cfg: AppConfig) -> bool:
    """Create the folders this command sets, printing the reason on failure."""
    try:
        if "watch_folder" in requested:
            cfg.watch_folder.mkdir(parents=True, exist_ok=True)
        if "documents_root" in requested or "fallback_folder" in requested:
            review_folder = cfg.documents_root / cfg.fallback_folder
            review_folder.mkdir(parents=True, exist_ok=True)
        return True
    except OSError as e:
        print(f"Error preparing directories: {e}", file=sys.stderr)
        return False


def _set_autostart(enable: bool) -> bool:
    """Create or remove the login entry, printing an error on failure."""
    if (enable_autorun if enable else disable_autorun)():
        return True
    action = "enable" if enable else "disable"
    print(f"Error: Failed to {action} auto-start on boot.", file=sys.stderr)
    return False


def _handle_get(args: CliArgs, cfg: AppConfig) -> int | None:
    """Handle the ``--get`` query; returns None when it was not requested."""
    if not args.get:
        return None
    if _has_other_mutations(args) or args.set is not None:
        print(
            "Error: --get cannot be combined with mutation flags.",
            file=sys.stderr,
        )
        return 1
    field_query = args.get.strip().lower()
    if field_query in ("gemini_key", "api_key", "gemini_api_key"):
        api_key = get_api_key()
        print(mask_api_key(api_key))
        return 0
    if field_query == "start_on_boot":
        print(is_autorun_enabled())
        return 0
    if field_query in AppConfig.model_fields:
        print(getattr(cfg, field_query))
        return 0
    print(f"Unknown configuration field: {args.get}", file=sys.stderr)
    return 1


def _handle_set(args: CliArgs, cfg: AppConfig, requested: dict[str, Any]) -> int | None:
    """Handle the ``--set FIELD VALUE`` mutation; returns None when not requested."""
    if not args.set:
        return None
    new_cfg = _with_overrides(cfg, **requested)
    if new_cfg is None or not _create_requested_folders(requested, new_cfg):
        return 1
    if "start_on_boot" in requested and not _set_autostart(new_cfg.start_on_boot):
        return 1
    if not _try_save_config(new_cfg):
        return 1
    for field_name in requested:
        print(f"Updated {field_name} to: {getattr(new_cfg, field_name)}")
    print(_RESTART_HINT)
    return 0


def _apply_mutations(
    args: CliArgs, cfg: AppConfig, requested: dict[str, Any]
) -> tuple[AppConfig, int | None]:
    """Apply set-key, direct-field, and platform-toggle mutations.

    Returns ``(cfg, exit_code)``; a non-None ``exit_code`` means the caller must
    return it immediately.
    """
    if args.watch_folder or args.documents_folder:
        new_watch = requested.get("watch_folder", cfg.watch_folder)
        new_docs = requested.get("documents_root", cfg.documents_root)

        if args.watch_folder and new_watch.is_file():
            print(
                f"Error: Watch folder cannot be a regular file: {new_watch}",
                file=sys.stderr,
            )
            return cfg, 1
        if args.documents_folder and new_docs.is_file():
            print(
                f"Error: Documents folder cannot be a regular file: {new_docs}",
                file=sys.stderr,
            )
            return cfg, 1
        if resolve_folder(new_watch) == resolve_folder(new_docs):
            print(
                "Error: Watch folder and documents root cannot be the same directory.",
                file=sys.stderr,
            )
            return cfg, 1

    if requested:
        new_cfg = _with_overrides(cfg, **requested)
        if new_cfg is None or not _create_requested_folders(requested, new_cfg):
            return cfg, 1
        cfg = new_cfg
        if not _try_save_config(cfg):
            return cfg, 1

        if args.watch_folder:
            print(f"Updated watch folder to: {cfg.watch_folder}")
        if args.documents_folder:
            print(f"Updated documents folder to: {cfg.documents_root}")
        if args.gemini_model:
            print(f"Updated Gemini model to: {cfg.gemini_model}")
        if args.fallback_folder is not None:
            print(f"Updated fallback folder to: {cfg.fallback_folder}")
        if args.max_depth is not None:
            print(f"Updated max folder depth to: {cfg.max_folder_depth}")
        if args.mirror_csv:
            print(f"Mirror history CSV to Documents: {cfg.mirror_log_to_documents}")
        if args.auto_update:
            print(f"Auto-update: {cfg.auto_update}")
        if args.update_check_interval is not None:
            print(f"Update check interval: {cfg.update_check_interval_days} day(s)")
        if args.dry_run:
            print(f"Dry run mode: {cfg.dry_run}")
        if args.ocr:
            print(f"OCR text layer: {cfg.ocr_enabled}")
        if args.rag_memory:
            print(f"RAG memory: {cfg.rag_memory_enabled}")
        print(_RESTART_HINT)

    if args.autostart:
        enable = args.autostart == "enable"
        if not _set_autostart(enable):
            return cfg, 1
        cfg.start_on_boot = enable
        if not _try_save_config(cfg):
            return cfg, 1
        print(f"Auto-start on boot: {'ENABLED' if enable else 'DISABLED'}")

    if args.context_menu:
        enable = args.context_menu == "enable"
        action_fn = enable_context_menu if enable else disable_context_menu
        action_name = "enable" if enable else "disable"
        status_str = "ENABLED" if enable else "DISABLED"

        if not action_fn():
            print(
                f"Error: Failed to {action_name} Windows Explorer context menu.",
                file=sys.stderr,
            )
            return cfg, 1
        print(f"Windows Explorer context menu: {status_str}")

    if args.ocr_menu:
        enable = args.ocr_menu == "enable"
        ocr_action_fn = enable_ocr_menu if enable else disable_ocr_menu
        ocr_action_name = "enable" if enable else "disable"
        ocr_status_str = "ENABLED" if enable else "DISABLED"

        if not ocr_action_fn():
            print(
                f"Error: Failed to {ocr_action_name} 'Make searchable' context menu.",
                file=sys.stderr,
            )
            return cfg, 1
        print(f"'Make searchable' context menu: {ocr_status_str}")

    # The irreversible vault write comes last: a failed sibling flag must never
    # leave a key persisted while the command reports failure (F18).
    if args.set_key is not None:
        try:
            set_api_key(args.set_key)
            print("Successfully saved Gemini API key to secure OS credential vault.")
        except (ValueError, OSError) as e:
            redacted = redact_secrets_from_text(str(e), args.set_key)
            print(f"Error saving Gemini API key: {redacted}", file=sys.stderr)
            return cfg, 1

    return cfg, None


def _config_display_payload(cfg: AppConfig) -> dict[str, object]:
    """Return the canonical configuration display mapping (JSON and text panels)."""
    return {
        "version": __version__,
        "config_file": str(get_default_config_path()),
        "watch_folder": str(cfg.watch_folder),
        "documents_root": str(cfg.documents_root),
        "fallback_folder": cfg.fallback_folder,
        "gemini_model": cfg.gemini_model,
        "start_on_boot": is_autorun_enabled(),
        "context_menu": is_context_menu_enabled(),
        "ocr_menu": is_ocr_menu_enabled(),
        "dry_run": cfg.dry_run,
        "max_folder_depth": cfg.max_folder_depth,
        "mirror_log_to_documents": cfg.mirror_log_to_documents,
        "auto_update": cfg.auto_update,
        "update_check_interval_days": cfg.update_check_interval_days,
        "ocr_enabled": cfg.ocr_enabled,
        "ocr_language": cfg.ocr_language,
        "rag_memory_enabled": cfg.rag_memory_enabled,
        "gemini_api_key": mask_api_key(get_api_key()),
    }


def _show_config(args: CliArgs, cfg: AppConfig) -> None:
    """Render the full configuration as JSON or a human-readable panel."""
    payload = _config_display_payload(cfg)

    if args.json:
        import json

        print(json.dumps(payload, indent=2))
        return

    autorun_status = "Enabled" if payload["start_on_boot"] else "Disabled"
    context_menu_status = "Enabled" if payload["context_menu"] else "Disabled"
    ocr_menu_status = "Enabled" if payload["ocr_menu"] else "Disabled"
    auto_update = "Enabled" if payload["auto_update"] else "Disabled"

    print("================ ScanSort Configuration ================")
    print(f"Version:           {payload['version']}")
    print(f"Config File:       {payload['config_file']}")
    print(f"Watch Folder:      {payload['watch_folder']}")
    print(f"Documents Root:    {payload['documents_root']}")
    print(f"Fallback Folder:   {payload['fallback_folder']}")
    print(f"Gemini Model:      {payload['gemini_model']}")
    print(f"Start on Boot:     {autorun_status}")
    print(f"Context Menu:      {context_menu_status}")
    print(f"OCR Menu:          {ocr_menu_status}")
    print(f"OCR Text Layer:    {'Enabled' if payload['ocr_enabled'] else 'Disabled'}")
    print(f"OCR Language:      {payload['ocr_language']}")
    print(
        f"RAG Memory:        {'Enabled' if payload['rag_memory_enabled'] else 'Disabled'}"
    )
    print(f"Max Folder Depth:  {payload['max_folder_depth']}")
    print(
        f"Mirror CSV:        {'Enabled' if payload['mirror_log_to_documents'] else 'Disabled'}"
    )
    print(f"Dry Run Mode:      {payload['dry_run']}")
    print(f"Auto Update:       {auto_update}")
    print(f"Update Check:      every {payload['update_check_interval_days']} day(s)")
    print(f"Gemini API Key:    {payload['gemini_api_key']}")
    print("=========================================================")


def handle_config(parsed: argparse.Namespace) -> int:
    """Handle 'config' command to view or modify settings."""
    args = CliArgs.from_namespace(parsed)
    changes_settings = args.set is not None or _has_other_mutations(args)
    if args.path:
        if args.get or changes_settings:
            print(
                "Error: --path cannot be combined with --get or a change.",
                file=sys.stderr,
            )
            return 1
        print(get_default_config_path())
        return 0

    if args.get or not changes_settings:
        cfg = _load_config_or_exit()
        if cfg is None:
            return 1
        get_code = _handle_get(args, cfg)
        if get_code is not None:
            return get_code
        _show_config(args, cfg)
        return 0

    try:
        requested = _requested_fields(args)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1

    # Serialize the whole load-modify-save span so concurrent writers (CLI and
    # the tray Settings dialog) cannot silently drop each other's changes (F19).
    op_lock = get_default_app_dir() / OPERATIONS_LOCK_FILENAME
    with contextlib.ExitStack() as lock:
        try:
            lock.enter_context(interprocess_file_lock(op_lock))
        except OSError as e:
            print(
                f"Could not lock the settings, nothing was changed: {e}",
                file=sys.stderr,
            )
            return 1
        # ``--autostart`` is applied after the other settings, but it may already
        # replace an invalid stored value here.
        replacements = dict(requested)
        if args.autostart:
            replacements["start_on_boot"] = args.autostart == "enable"
        cfg = _load_config_or_exit(replacements)
        if cfg is None:
            return 1

        set_code = _handle_set(args, cfg, requested)
        if set_code is not None:
            return set_code

        # With --json only the resulting settings belong on stdout.
        with contextlib.redirect_stdout(sys.stderr if args.json else sys.stdout):
            cfg, mutation_code = _apply_mutations(args, cfg, requested)
        if mutation_code is not None:
            return mutation_code

        if args.show or args.json:
            _show_config(args, cfg)

    return 0
