"""Unit tests for filing lifecycle toast message builders."""

from pathlib import Path
from unittest.mock import patch

from scansort.platform.notifications import (
    MAX_REASON_CHARS,
    file_filed_message,
    filing_failed_message,
    folder_unavailable_message,
    notify_file_filed,
    notify_filing_failed,
    notify_scan_stranded,
    ocr_failed_message,
    ocr_skipped_message,
    scan_stranded_message,
    set_aside_text,
)


def test_file_filed_message_exact_wording():
    title, body = file_filed_message(
        "260901_Origin_Energy.pdf", "Utilities/Electricity"
    )
    assert title == "ScanSort"
    assert body == "260901_Origin_Energy.pdf → Utilities/Electricity"


def test_file_filed_message_with_detail():
    title, body = file_filed_message(
        "260901_Origin_Energy.pdf",
        "Utilities/Electricity",
        "matched 2 past filing(s)",
    )
    assert title == "ScanSort"
    assert body == (
        "260901_Origin_Energy.pdf → Utilities/Electricity\nmatched 2 past filing(s)"
    )
    # Empty detail leaves the two-arg wording byte-identical.
    assert file_filed_message("a.pdf", "Bills", None)[1] == "a.pdf → Bills"
    assert file_filed_message("a.pdf", "Bills", "   ")[1] == "a.pdf → Bills"


def test_filing_failed_message_exact_wording_with_reason():
    title, body = filing_failed_message(
        "scan001.pdf", "_Review_Needed", "Gemini rate limit exceeded (429)"
    )
    assert title == "ScanSort"
    assert body == (
        "Filing failed: scan001.pdf → _Review_Needed\n"
        "Reason: Gemini rate limit exceeded (429)"
    )


def test_filing_failed_message_omits_reason_line_when_empty():
    _, body = filing_failed_message("scan001.pdf", "_Review_Needed", None)
    assert body == "Filing failed: scan001.pdf → _Review_Needed"
    _, body = filing_failed_message("scan001.pdf", "_Review_Needed", "   ")
    assert body == "Filing failed: scan001.pdf → _Review_Needed"
    _, body = filing_failed_message("scan001.pdf", "_Review_Needed", "")
    assert body == "Filing failed: scan001.pdf → _Review_Needed"


def test_filing_failed_message_collapses_whitespace_and_redacts_secrets():
    secret = f"AIza{'X' * 34}"
    _, body = filing_failed_message(
        "scan001.pdf",
        "_Review_Needed",
        f"Connection  reset\n{secret} token leaked",
    )
    assert secret not in body
    assert "\n\n" not in body


def test_filing_failed_message_redacts_a_key_in_the_current_format():
    secret = "AQ." + "a" * 50
    _, body = filing_failed_message(
        "scan.pdf", "_Review_Needed", f"API key not valid: {secret}"
    )
    assert "aaaa" not in body
    assert "[REDACTED_GEMINI_KEY]" in body


def test_filing_failed_message_truncates_long_reasons():
    _, body = filing_failed_message(
        "scan001.pdf", "_Review_Needed", "x" * (MAX_REASON_CHARS * 2)
    )
    assert (
        body
        == f"Filing failed: scan001.pdf → _Review_Needed\nReason: {'x' * MAX_REASON_CHARS}…"
    )


def test_filing_failed_message_truncates_on_word_boundary():
    words = " ".join(["overlongword"] * 60)
    _, body = filing_failed_message("scan001.pdf", "_Review_Needed", words)
    reason = body.split("Reason: ", 1)[1]
    assert reason.endswith("…")
    assert len(reason) <= MAX_REASON_CHARS + 1


def test_scan_stranded_message_exact_wording():
    title, body = scan_stranded_message("scan001.pdf", "_Review_Needed")
    assert title == "ScanSort"
    assert body == (
        "Attention needed: scan001.pdf could not be processed or moved to _Review_Needed.\n"
        "The file is still in its original folder."
    )


def test_notify_file_filed_dispatches_built_message():
    folder_path = Path("/docs/Bills")
    with patch(
        "scansort.platform.notifications.show_toast", return_value=True
    ) as mock_toast:
        assert notify_file_filed("doc.pdf", "Bills", folder_path=folder_path) is True
    mock_toast.assert_called_once_with(
        "ScanSort", "doc.pdf → Bills", folder_path=folder_path, log_path=None
    )


def test_notify_filing_failed_dispatches_built_message():
    folder_path = Path("/docs/_Review_Needed")
    log_path = Path("/appdata/scansort.log")
    with patch(
        "scansort.platform.notifications.show_toast", return_value=False
    ) as mock_toast:
        assert (
            notify_filing_failed(
                "a.pdf",
                "_Review_Needed",
                "boom",
                folder_path=folder_path,
                log_path=log_path,
            )
            is False
        )
    mock_toast.assert_called_once_with(
        "ScanSort",
        "Filing failed: a.pdf → _Review_Needed\nReason: boom",
        folder_path=folder_path,
        log_path=log_path,
    )


def test_notify_scan_stranded_dispatches_built_message():
    folder_path = Path("/inbox")
    log_path = Path("/appdata/scansort.log")
    with patch(
        "scansort.platform.notifications.show_toast", return_value=True
    ) as mock_toast:
        assert (
            notify_scan_stranded(
                "a.pdf",
                "_Review_Needed",
                folder_path=folder_path,
                log_path=log_path,
            )
            is True
        )
    mock_toast.assert_called_once_with(
        "ScanSort",
        "Attention needed: a.pdf could not be processed or moved to _Review_Needed.\n"
        "The file is still in its original folder.",
        folder_path=folder_path,
        log_path=log_path,
    )


def test_clean_reason_skips_vault_lookup():
    """F50: building a failure reason must not hit the OS credential vault."""
    from scansort.platform.notifications import _clean_reason

    with patch(
        "scansort.platform.notifications.redact_secrets_from_text"
    ) as mock_redact:
        mock_redact.return_value = "clean"
        _clean_reason("Failed: network error")
    assert mock_redact.call_args.kwargs.get("use_vault") is False


def test_memory_learned_message_exact_wording():
    from scansort.platform.notifications import memory_learned_message

    title, body = memory_learned_message(412)
    assert title == "ScanSort"
    assert body == (
        "Learned from 412 past filings to improve sorting. "
        "Short summaries of similar filings go to Gemini with new scans."
    )


def test_folder_unavailable_message_exact_wording():
    reason = "[Errno 2] No such file\nor directory: 'Z:/Scans'"
    assert folder_unavailable_message(reason, waiting=True) == (
        "ScanSort",
        "A folder is not available. Waiting for it.\n"
        "Reason: [Errno 2] No such file or directory: 'Z:/Scans'",
    )
    assert folder_unavailable_message("Share is offline", waiting=False) == (
        "ScanSort",
        "A folder is not available. ScanSort was not started.\n"
        "Reason: Share is offline",
    )


def test_ocr_messages_exact_wording():
    assert ocr_failed_message("NDA.pdf", "PDF NDA.pdf is\npassword protected.") == (
        "ScanSort",
        "Could not make NDA.pdf searchable. The file was not moved.\n"
        "Reason: PDF NDA.pdf is password protected.",
    )
    assert ocr_skipped_message("scan.pdf", "_Review_Needed") == (
        "ScanSort",
        "Skipped: scan.pdf is waiting in _Review_Needed. "
        "File it first with 'scansort review'.",
    )


def test_messages_omit_the_reason_line_of_an_error_without_text():
    _, body = folder_unavailable_message("", waiting=True)
    assert body == "A folder is not available. Waiting for it."
    _, body = ocr_failed_message("a.pdf", " ")
    assert body == "Could not make a.pdf searchable. The file was not moved."


def test_set_aside_text_names_only_what_was_not_filed():
    assert set_aside_text({"filed": 3}) == ""
    assert set_aside_text({"filed": 3, "duplicate": 2, "review": 1, "dry run": 4}) == (
        " 1 sent to review. 2 set aside as duplicate. 4 simulated, not moved."
    )
