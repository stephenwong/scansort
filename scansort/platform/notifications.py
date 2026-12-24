"""User-facing toast messages for document filing lifecycle events.

Message builders are kept separate from the best-effort display call so the
exact wording can be unit-tested and reused by any caller; the ``notify_*``
wrappers degrade silently off Windows or when toasts are unavailable.
"""

import logging
from collections.abc import Mapping
from pathlib import Path

from scansort.platform.secrets import redact_secrets_from_text
from scansort.platform.toasts import show_toast

logger = logging.getLogger(__name__)

MAX_REASON_CHARS = 140
NOTIFICATION_TITLE = "ScanSort"
MISSING_KEY_TEXT = (
    "No Gemini API key is set. Add one in Settings. No document was moved."
)


def _clean_reason(reason: str) -> str:
    """Collapse whitespace, redact secrets, and truncate an error reason.

    Redaction deliberately skips the OS vault lookup: this runs on the filing
    path and a regex already covers the shapes of Gemini API keys, so a hung
    Credential Manager must not stall notification building (F50).
    """
    text = " ".join(reason.split())
    text = redact_secrets_from_text(text, use_vault=False)
    if len(text) > MAX_REASON_CHARS:
        cutoff = text[:MAX_REASON_CHARS].rfind(" ")
        end = cutoff if cutoff > MAX_REASON_CHARS // 2 else MAX_REASON_CHARS
        text = text[:end].rstrip() + "…"
    return text


def _reason_line(reason: str | None) -> str:
    """Return the last line of a message, or nothing when *reason* has no text."""
    cleaned = _clean_reason(reason or "")
    return f"\nReason: {cleaned}" if cleaned else ""


def file_filed_message(
    filed_name: str, folder: str, detail: str | None = None
) -> tuple[str, str]:
    """Return (title, body) announcing a successfully filed document."""
    body = f"{filed_name} → {folder}"
    if detail:
        cleaned = " ".join(str(detail).split())
        if cleaned:
            body = f"{body}\n{cleaned}"
    return (NOTIFICATION_TITLE, body)


def filing_failed_message(
    source_name: str, folder: str, reason: str | None = None
) -> tuple[str, str]:
    """Return (title, body) announcing a scan routed to the review folder."""
    return (
        NOTIFICATION_TITLE,
        f"Filing failed: {source_name} → {folder}{_reason_line(reason)}",
    )


def scan_stranded_message(source_name: str, folder: str) -> tuple[str, str]:
    """Return (title, body) announcing a scan that could not be routed."""
    return (
        NOTIFICATION_TITLE,
        f"Attention needed: {source_name} could not be processed or moved to {folder}.\n"
        "The file is still in its original folder.",
    )


def folder_unavailable_message(reason: str, waiting: bool) -> tuple[str, str]:
    """Return (title, body) announcing at start that a folder cannot be prepared."""
    next_step = "Waiting for it." if waiting else "ScanSort was not started."
    return (
        NOTIFICATION_TITLE,
        f"A folder is not available. {next_step}{_reason_line(reason)}",
    )


def ocr_failed_message(source_name: str, reason: str) -> tuple[str, str]:
    """Return (title, body) announcing a PDF that stays without a text layer."""
    return (
        NOTIFICATION_TITLE,
        f"Could not make {source_name} searchable. The file was not moved."
        f"{_reason_line(reason)}",
    )


def ocr_skipped_message(source_name: str, folder: str) -> tuple[str, str]:
    """Return (title, body) announcing a PDF that still waits for its review."""
    return (
        NOTIFICATION_TITLE,
        f"Skipped: {source_name} is waiting in {folder}. "
        "File it first with 'scansort review'.",
    )


def memory_learned_message(count: int) -> tuple[str, str]:
    """Return (title, body) announcing the first filing-memory backfill."""
    return (
        NOTIFICATION_TITLE,
        f"Learned from {int(count)} past filings to improve sorting. "
        "Short summaries of similar filings go to Gemini with new scans.",
    )


def set_aside_text(outcomes: Mapping[str, int]) -> str:
    """Name the documents of a batch that were not filed, one sentence each.

    Args:
        outcomes: Number of documents for each result of ``filing_outcome``.
    """
    return "".join(
        f" {outcomes[outcome]} {label}."
        for outcome, label in (
            ("review", "sent to review"),
            ("duplicate", "set aside as duplicate"),
            ("dry run", "simulated, not moved"),
        )
        if outcomes.get(outcome)
    )


def notify_file_filed(
    filed_name: str,
    folder: str,
    folder_path: Path | str | None = None,
    log_path: Path | str | None = None,
    detail: str | None = None,
) -> bool:
    """Toast that a document was filed into ``folder`` (best effort)."""
    title, body = file_filed_message(filed_name, folder, detail)
    return show_toast(title, body, folder_path=folder_path, log_path=log_path)


def notify_filing_failed(
    source_name: str,
    folder: str,
    reason: str | None = None,
    folder_path: Path | str | None = None,
    log_path: Path | str | None = None,
) -> bool:
    """Toast that a document failed and was routed to ``folder`` (best effort)."""
    title, body = filing_failed_message(source_name, folder, reason)
    return show_toast(title, body, folder_path=folder_path, log_path=log_path)


def notify_scan_stranded(
    source_name: str,
    folder: str,
    folder_path: Path | str | None = None,
    log_path: Path | str | None = None,
) -> bool:
    """Toast that a document needs attention; *folder_path* is where it was left."""
    title, body = scan_stranded_message(source_name, folder)
    return show_toast(title, body, folder_path=folder_path, log_path=log_path)


def notify_folder_unavailable(reason: str, waiting: bool) -> bool:
    """Toast that the drop folder or Documents is missing at start (best effort)."""
    title, body = folder_unavailable_message(reason, waiting)
    return show_toast(title, body)


def notify_ocr_failed(
    source_name: str,
    reason: str,
    folder_path: Path | str | None = None,
    log_path: Path | str | None = None,
) -> bool:
    """Toast that a PDF could not be made searchable and stays where it is."""
    title, body = ocr_failed_message(source_name, reason)
    return show_toast(title, body, folder_path=folder_path, log_path=log_path)


def notify_ocr_skipped(
    source_name: str,
    folder: str,
    folder_path: Path | str | None = None,
    log_path: Path | str | None = None,
) -> bool:
    """Toast that a PDF in the review ``folder`` was not made searchable."""
    title, body = ocr_skipped_message(source_name, folder)
    return show_toast(title, body, folder_path=folder_path, log_path=log_path)


def notify_memory_learned(
    count: int,
    folder_path: Path | str | None = None,
    log_path: Path | str | None = None,
) -> bool:
    """Toast that filing memory learned from history (best effort)."""
    title, body = memory_learned_message(count)
    return show_toast(title, body, folder_path=folder_path, log_path=log_path)
