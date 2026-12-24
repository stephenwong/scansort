"""Filing history and audit inspection CLI subcommand handler."""

import argparse
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from scansort.cli.args import CliArgs
from scansort.core.config import get_default_app_dir
from scansort.core.constants import HISTORY_JSONL_NAME, REVIEW_NEEDED_DIR
from scansort.core.fs import iter_lines_reversed


def iter_history_records(
    history_path: Path, *, reverse: bool = False
) -> Iterator[dict[str, Any]]:
    """Stream parsed dict records from *history_path* (raises ``OSError`` on failure)."""
    try:
        if not history_path.exists() or history_path.stat().st_size == 0:
            return
    except FileNotFoundError:
        return

    if reverse:
        for line in iter_lines_reversed(history_path):
            clean = line.strip()
            if not clean:
                continue
            try:
                parsed = json.loads(clean)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                yield parsed
        return

    with open(history_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            clean = line.strip()
            if not clean:
                continue
            try:
                parsed = json.loads(clean)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                yield parsed


def load_history_records(history_path: Path) -> list[dict[str, Any]] | None:
    """Load and parse JSONL records, tolerating empty files or malformed lines.

    Returns ``None`` when the file exists but cannot be read (I/O failure), so
    callers can distinguish a genuine read error from an empty history (F23).
    """
    try:
        return list(iter_history_records(history_path))
    except OSError as e:
        print(f"Error reading history file: {e}", file=sys.stderr)
        return None


def safe_str(val: Any, default: str = "") -> str:
    """Return string representation or default if val is None or empty."""
    if val is None:
        return default
    s = str(val).strip()
    return s if s else default


def _truncate_column(value: str, width: int) -> str:
    """Ellipsis-truncate *value* so it fits within *width* characters."""
    return value[: width - 3] + "..." if len(value) > width else value


def handle_history(parsed: argparse.Namespace) -> int:
    """Handle 'history' command to view, filter, or export filing records."""
    args = CliArgs.from_namespace(parsed)
    app_dir = get_default_app_dir()
    history_file = app_dir / HISTORY_JSONL_NAME

    limit = args.limit if args.limit is not None else 20
    clean_status = args.status.strip().upper() if args.status else None
    query = args.search.strip().lower() if args.search else None

    records: list[dict[str, Any]] = []
    any_records = False
    try:
        for record in iter_history_records(history_file, reverse=not args.reverse):
            any_records = True
            if clean_status and safe_str(record.get("status")).upper() != clean_status:
                continue
            if query and not (
                query in safe_str(record.get("original_filename")).lower()
                or query in safe_str(record.get("new_filename")).lower()
                or query in safe_str(record.get("summary")).lower()
                or query in safe_str(record.get("destination_folder")).lower()
            ):
                continue
            records.append(record)
            if limit is not None and limit > 0 and len(records) >= limit:
                break
    except OSError as e:
        print(f"Error reading history file: {e}", file=sys.stderr)
        return 1

    if not any_records:
        print("No filing history found.")
        return 0

    if args.json:
        print(json.dumps(records, indent=2))
        return 0

    if not records:
        print("No filing history records match the specified filter criteria.")
        return 0

    print(
        "================================ ScanSort Filing History ================================"
    )
    header = f"{'Local Time':<20} {'Status':<12} {'Original File':<22} {'Filed As / Destination':<35}"
    print(header)
    print("-" * len(header))

    for r in records:
        time_str = (
            safe_str(r.get("local_time")) or safe_str(r.get("timestamp")) or "Unknown"
        )
        if len(time_str) > 19:
            time_str = time_str[:19]
        status_str = safe_str(r.get("status"), default="UNKNOWN")
        orig = _truncate_column(
            safe_str(r.get("original_filename"), default="Unknown"), 20
        )
        dest = _truncate_column(
            safe_str(r.get("new_filename"))
            or safe_str(r.get("destination_folder"))
            or "Unknown",
            34,
        )

        row = f"{time_str:<20} {status_str:<12} {orig:<22} {dest:<35}"
        print(row)
        summary = safe_str(r.get("summary"))
        if summary and status_str != "SUCCESS":
            print(f"  └─ Note: {summary}")
        # Routing rationales live on review-routed records, which are logged as
        # SUCCESS with a ``_Review_Needed`` destination; gate on the destination
        # rather than the status so the explanation actually surfaces.
        dest_folder = safe_str(r.get("destination_folder"))
        in_review = dest_folder == REVIEW_NEEDED_DIR or dest_folder.startswith(
            f"{REVIEW_NEEDED_DIR}/"
        )
        rationale = safe_str(r.get("routing_rationale"))
        if rationale and in_review:
            print(f"  └─ Why: {_truncate_column(rationale, 100)}")

    print(
        "========================================================================================="
    )
    return 0
