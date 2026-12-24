"""Unit tests for structured Gemini event logging (scansort.logging.gemini_logger)."""

import logging

from scansort.classification.models import DocumentClassification
from scansort.logging.gemini_logger import log_classification_event


def test_log_classification_event(caplog):
    caplog.set_level(logging.DEBUG)
    classification = DocumentClassification(
        document_date="260906",
        description="Origin_Energy_Bill",
        target_folder="Utilities/Electricity",
        confidence=0.92,
        orientation_correction=0,
        document_type="Invoice",
        summary="Quarterly electricity statement.",
        folder_reasoning="Electricity bill from Origin matches Utilities/Electricity.",
    )

    log_classification_event(
        file_name="scan_001.pdf",
        model="gemini-3.1-flash-lite",
        latency_seconds=1.24,
        classification=classification,
        routing_rationale="Matched discovered taxonomy folder 'Utilities/Electricity' with 92% confidence.",
        prompt_tokens=1500,
        candidates_tokens=100,
        raw_response_text='{"document_date": "260906"}',
    )

    logs = caplog.text
    assert "Classified 'scan_001.pdf' in 1.24s using gemini-3.1-flash-lite" in logs
    assert "target='Utilities/Electricity'" in logs
    assert "conf=0.92" in logs
    assert "Folder reason: Electricity bill from Origin" in logs
    assert "Routing decision: Matched discovered taxonomy folder" in logs
    assert "Tokens: 1,500 in / 100 out" in logs
    assert 'Raw Gemini response: {"document_date": "260906"}' in logs


def test_log_classification_event_redacts_secrets(caplog):
    import logging as _logging

    from scansort.classification.models import DocumentClassification
    from scansort.logging.gemini_logger import log_classification_event

    secret = "AIzaSySuperSecretKey1234567890abcdef"
    classification = DocumentClassification(
        document_date="260901",
        description="Doc",
        target_folder="Utilities",
        confidence=0.9,
    )
    classification.folder_reasoning = f"matched an invoice containing {secret}"

    with caplog.at_level(_logging.INFO):
        log_classification_event(
            file_name="scan.pdf",
            model="gemini-3.1-flash-lite",
            latency_seconds=1.0,
            classification=classification,
            routing_rationale=f"route due to {secret}",
            prompt_tokens=1,
            candidates_tokens=1,
            raw_response_text=f"{{'key': '{secret}'}}",
        )

    assert secret not in caplog.text
    assert "REDACTED" in caplog.text


def test_log_classification_event_collapses_newlines(caplog):
    import logging as _logging

    from scansort.classification.models import DocumentClassification
    from scansort.logging.gemini_logger import log_classification_event

    secret = "AIzaSySuperSecretKey1234567890abcdef"
    classification = DocumentClassification(
        document_date="260901",
        description="Doc",
        target_folder="Utilities",
        confidence=0.9,
        document_type=f"Bill\n2026-09-12 ERROR scansort: FORGED {secret}",
    )

    with caplog.at_level(_logging.INFO):
        log_classification_event(
            file_name="scan.pdf",
            model="gemini-3.1-flash-lite",
            latency_seconds=1.0,
            classification=classification,
            routing_rationale="ok\n2026-09-12 ERROR scansort: FORGED",
        )

    assert "ok\n" not in caplog.text
    assert all("\n" not in record.getMessage() for record in caplog.records)
    assert secret not in caplog.text


def test_log_classification_event_never_queries_keyring_vault(caplog, monkeypatch):
    def _fail_vault():
        raise AssertionError("logging must not query the OS keyring vault")

    monkeypatch.setattr("scansort.platform.secrets.get_api_key", _fail_vault)

    secret = "AIzaSyVaultAvoidanceKey1234567890abcd"
    classification = DocumentClassification(
        document_date="260901",
        description="Doc",
        target_folder="Utilities",
        confidence=0.9,
        folder_reasoning=f"reason mentioning {secret}",
    )

    with caplog.at_level(logging.DEBUG):
        log_classification_event(
            file_name="scan.pdf",
            model="gemini-3.5-flash-lite",
            latency_seconds=0.5,
            classification=classification,
            routing_rationale=f"routed despite {secret}",
            raw_response_text=f'{{"debug": "{secret}"}}',
        )

    assert secret not in caplog.text
    assert "[REDACTED_GEMINI_KEY]" in caplog.text


def test_log_classification_event_redacts_the_key_in_use(caplog):
    """Only its value can identify a key that lacks the usual prefix."""
    secret = "0123456789-proxy-key-abcdef"
    classification = DocumentClassification(
        document_date="260901",
        description="Doc",
        target_folder="Utilities",
        confidence=0.9,
        folder_reasoning=f"reason mentioning {secret}",
    )

    with caplog.at_level(logging.DEBUG):
        log_classification_event(
            file_name=f"scan {secret}.pdf",
            model="gemini-3.5-flash-lite",
            latency_seconds=0.5,
            classification=classification,
            routing_rationale=f"routed despite {secret}",
            raw_response_text=f'{{"debug": "{secret}"}}',
            api_key=secret,
        )

    assert len(caplog.records) == 4
    assert secret not in caplog.text
