"""Direct document filing CLI subcommand handler."""

import argparse
import logging
import sys
from pathlib import Path

from scansort.cli.args import CliArgs
from scansort.cli.config import (
    _load_config_or_exit,
    _with_overrides,
    report_outcome,
)
from scansort.core.constants import SUPPORTED_EXTENSIONS
from scansort.core.fs import remove_link
from scansort.pipeline.coordinator import ScanSortPipeline
from scansort.pipeline.dispatcher import filing_outcome
from scansort.platform.secrets import get_api_key, redact_secrets_from_text

logger = logging.getLogger(__name__)


def _validate_file_target(resolved: Path, display_name: str) -> str | None:
    """Return an error message when *resolved* is not a fileable document."""
    if resolved.is_dir():
        return f"Error: Expected a file but got a directory: {display_name}"
    if not resolved.is_file():
        return f"Error: File not found: {display_name}"
    if resolved.suffix.lower() not in SUPPORTED_EXTENSIONS:
        allowed = ", ".join(sorted(SUPPORTED_EXTENSIONS))
        return (
            f"Error: Unsupported file type: {resolved.suffix} for '{display_name}' "
            f"(supported: {allowed})"
        )
    return None


def handle_file(parsed: argparse.Namespace) -> int:
    """Handle 'file' command to process and file specified document(s) directly."""
    args = CliArgs.from_namespace(parsed)
    cfg = _load_config_or_exit()
    if cfg is None:
        return 1

    api_key = get_api_key()
    if not api_key or not api_key.strip():
        report_outcome(
            "Error: Gemini API key not configured. Run 'scansort config --set-key <API_KEY>' first.",
            error=True,
        )
        return 1

    dry_run = args.dry_run or cfg.dry_run
    if dry_run != cfg.dry_run:
        new_cfg = _with_overrides(cfg, dry_run=dry_run)
        if new_cfg is None:
            return 1
        cfg = new_cfg

    copy_source = args.copy
    files: list[Path] = args.files
    if not files:
        print("Error: No files specified to file.", file=sys.stderr)
        return 1

    try:
        pipeline = ScanSortPipeline(config=cfg)
    except OSError as e:
        report_outcome(f"Error preparing application directories: {e}", error=True)
        return 1
    any_failure = False

    for target_path in files:
        try:
            is_link = target_path.is_symlink()
            resolved = target_path.resolve()
            error = _validate_file_target(resolved, target_path.name)
            if error is not None:
                report_outcome(error, error=True)
                any_failure = True
                continue

            prefix = "[DRY RUN] Would file" if dry_run else "Filing"
            print(f"{prefix}: {target_path.name}...")
            # As with ``mv``, filing a link must not take away the original.
            dest = pipeline.process_file(
                resolved, preserve_source=copy_source or is_link
            )
        except Exception as e:  # noqa: BLE001 - one bad file must not stop the batch
            reason = redact_secrets_from_text(str(e))
            report_outcome(
                f"Error: Failed to file: {target_path.name}: {reason}", error=True
            )
            any_failure = True
            continue
        if dest is not None:
            if dry_run:
                report_outcome(
                    f"[DRY RUN] Simulated destination for {target_path.name}: {dest}"
                )
            else:
                outcome = filing_outcome(cfg, dest)
                if outcome == "review":
                    action_desc = "Needs review"
                elif outcome == "duplicate":
                    action_desc = "Duplicate"
                elif copy_source:
                    action_desc = "Preserved original; filed copy"
                else:
                    action_desc = "Filed"
                print(f"{action_desc}: {target_path.name} -> {dest}")
                if is_link and not copy_source:
                    remove_link(target_path)
        else:
            message = f"Error: Failed to file: {target_path.name}"
            if dry_run:
                report_outcome(message, error=True)
            else:  # the pipeline has shown a notification
                print(message, file=sys.stderr)
            any_failure = True

    return 1 if any_failure else 0
