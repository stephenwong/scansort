"""Undo CLI subcommand handler."""

import argparse
import sys

from scansort.cli.args import CliArgs
from scansort.cli.config import _load_config_or_exit
from scansort.core.config import get_default_app_dir
from scansort.core.constants import HISTORY_JSONL_NAME
from scansort.pipeline.undo import dry_run_message, run_undo, undo_last_move


def handle_undo(parsed: argparse.Namespace) -> int:
    """Handle 'undo' command to reverse the most recent file move."""
    args = CliArgs.from_namespace(parsed)
    cfg = _load_config_or_exit()
    if cfg is None:
        return 1
    app_dir = get_default_app_dir()
    if args.dry_run or cfg.dry_run:
        try:
            print(dry_run_message(app_dir / HISTORY_JSONL_NAME))
        except OSError as e:
            print(f"Error reading history file: {e}", file=sys.stderr)
            return 1
        return 0
    result = run_undo(cfg, undo_fn=undo_last_move, app_dir=app_dir)
    if result.success or result.no_action:
        print(result.message)
        return 0
    print(result.message, file=sys.stderr)
    return 1
