"""Structured logging for Google Gemini document classification events."""

import logging
from typing import TYPE_CHECKING

from scansort.logging.cost import format_token_cost_summary
from scansort.platform.secrets import redact_secrets_from_text

if TYPE_CHECKING:
    from scansort.classification.models import DocumentClassification

logger = logging.getLogger(__name__)


def _clean_for_log(value: object, api_key: str | None = None) -> str:
    """Collapse newlines (anti log-forging) and redact any embedded secrets."""
    return redact_secrets_from_text(
        " ".join(str(value).split()), key=api_key, use_vault=False
    )


def log_classification_event(
    file_name: str,
    model: str,
    latency_seconds: float,
    classification: "DocumentClassification",
    routing_rationale: str | None = None,
    prompt_tokens: int = 0,
    candidates_tokens: int = 0,
    cached_tokens: int = 0,
    thoughts_tokens: int = 0,
    raw_response_text: str | None = None,
    api_key: str | None = None,
) -> None:
    """Emit comprehensive structured log messages for a completed Gemini classification.

    Logs high-signal classification details, folder reasoning, routing explanation,
    and token/cost accounting at INFO level, and raw response payload at DEBUG.

    Args:
        file_name: Name of the input file being classified.
        model: Model name string (e.g. 'gemini-3.5-flash-lite').
        latency_seconds: Execution duration of the Gemini API call in seconds.
        classification: The extracted DocumentClassification instance.
        routing_rationale: Explanation of the destination folder routing decision.
        prompt_tokens: Number of prompt/input tokens consumed.
        candidates_tokens: Number of output/completion tokens returned.
        cached_tokens: Number of cached prompt tokens matched.
        thoughts_tokens: Number of reasoning/thinking output tokens consumed.
        raw_response_text: Unprocessed JSON/text string returned by Gemini.
    """
    logger.info(
        "Classified '%s' in %.2fs using %s -> target='%s' "
        "(conf=%.2f, type=%s, date=%s, title='%s', orient=%d°)",
        _clean_for_log(file_name, api_key=api_key),
        latency_seconds,
        _clean_for_log(model, api_key=api_key),
        _clean_for_log(classification.target_folder, api_key=api_key),
        classification.confidence,
        _clean_for_log(classification.document_type, api_key=api_key),
        _clean_for_log(classification.document_date, api_key=api_key),
        _clean_for_log(classification.description, api_key=api_key),
        classification.orientation_correction,
    )

    reason = classification.folder_reasoning
    if reason and reason.strip():
        logger.info("Folder reason: %s", _clean_for_log(reason, api_key=api_key))

    if routing_rationale and routing_rationale.strip():
        logger.info(
            "Routing decision: %s", _clean_for_log(routing_rationale, api_key=api_key)
        )

    if prompt_tokens > 0 or candidates_tokens > 0 or thoughts_tokens > 0:
        logger.info(
            format_token_cost_summary(
                model=model,
                prompt_tokens=prompt_tokens,
                candidates_tokens=candidates_tokens,
                cached_tokens=cached_tokens,
                thoughts_tokens=thoughts_tokens,
            )
        )

    if raw_response_text:
        logger.debug(
            "Raw Gemini response: %s",
            _clean_for_log(raw_response_text, api_key=api_key),
        )
