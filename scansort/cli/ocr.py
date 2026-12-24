"""OCR backfill CLI subcommand handler."""

import argparse
import logging
from pathlib import Path

from scansort.cli.args import CliArgs
from scansort.cli.config import _load_config_or_exit, report_outcome
from scansort.core.config import (
    get_default_app_dir,
    normalize_ocr_language,
    resolve_folder,
)
from scansort.document.ocr import (
    OcrUnavailableError,
    has_ocr_support,
    installed_ocr_languages,
)
from scansort.pipeline.ocr_backfill import OcrBackfillResult, run_ocr_backfill

logger = logging.getLogger(__name__)


def _validate_targets(targets: list[Path]) -> str | None:
    """Return an error message when any explicit target is missing or not a PDF."""
    for target in targets:
        resolved = resolve_folder(target)
        if not resolved.exists():
            return f"Error: path not found: {target}"
        if resolved.is_file() and resolved.suffix.lower() != ".pdf":
            return f"Error: not a PDF file: {target}"
    return None


def _summary(result: OcrBackfillResult, dry_run: bool) -> str:
    """Return the closing line of a run."""
    if dry_run:
        start = f"Dry run: {len(result.candidates)} PDF(s) need OCR"
    else:
        start = f"Backfill complete: {len(result.processed)} made searchable"
    parts = [
        start,
        f"{len(result.failed)} failed",
        f"{result.skipped} already searchable",
    ]
    if result.signed:
        parts.append(f"{result.signed} digitally signed and left unchanged")
    if result.unlocked:
        parts.append(f"copy and print restrictions removed from {result.unlocked}")
    return ", ".join(parts) + "."


def handle_ocr_backfill(parsed: argparse.Namespace) -> int:
    """Handle 'ocr-backfill' to retrofit searchable text layers into filed PDFs."""
    args = CliArgs.from_namespace(parsed)
    cfg = _load_config_or_exit()
    if cfg is None:
        return 1

    dry_run = bool(args.dry_run) or cfg.dry_run
    if not dry_run and not has_ocr_support():
        report_outcome(
            "Error: OCR requires the tesseract binary, which was not found. "
            "Use the official ScanSort build or install tesseract.",
            error=True,
        )
        return 1

    targets = [Path(target) for target in args.targets]
    error = _validate_targets(targets)
    if error is None and not targets and not cfg.documents_root.is_dir():
        error = f"Error: documents folder not found: {cfg.documents_root}"
    if error is not None:
        report_outcome(error, error=True)
        return 1

    language = args.language
    if language:
        try:
            language = normalize_ocr_language(language)
        except ValueError as exc:
            report_outcome(f"Error: {exc}", error=True)
            return 1

    try:
        wanted = language or cfg.ocr_language
        if not dry_run and not installed_ocr_languages(wanted):
            report_outcome(
                f"Error: Tesseract has no language data for '{wanted}'. "
                "Install it or choose another language with --language.",
                error=True,
            )
            return 1
        result = run_ocr_backfill(
            cfg,
            get_default_app_dir(),
            targets=targets,
            dry_run=dry_run,
            limit=args.limit,
            language=language,
            progress=print,
        )
    except (OSError, ValueError, OcrUnavailableError) as exc:
        report_outcome(f"Error: OCR backfill failed: {exc}", error=True)
        return 1

    summary = _summary(result, dry_run)
    if not dry_run and (result.failed or result.in_review):
        print(summary)  # each of these files has shown its own notification
    else:
        report_outcome(summary)
    return 1 if result.failed else 0
