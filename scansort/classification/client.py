"""Multimodal document classification and OCR client powered by Google Gemini."""

import json
import logging
import math
import re
import threading
import time
from pathlib import Path

import httpx2
from google import genai
from google.genai import types
from google.genai.errors import APIError

from scansort.classification.memory import (
    MemoryExample,
    format_examples_for_prompt,
)
from scansort.classification.models import (
    DocumentClassification,
    GeminiClassificationResponse,
    sanitize_date,
    sanitize_description,
)
from scansort.classification.taxonomy import format_taxonomy_for_prompt
from scansort.core.constants import (
    BLANK_SCANS_DIR,
    DEFAULT_GEMINI_MODEL,
    MAX_CONFIDENCE_THRESHOLD,
    MAX_DESCRIPTION_LENGTH,
    MIN_CONFIDENCE_THRESHOLD,
    REVIEW_NEEDED_DIR,
)
from scansort.core.fs import (
    folder_key,
    normalize_relative_folder,
    relative_folder_is_safe,
)
from scansort.document.preview import prepare_pdf_for_classification
from scansort.logging.cost import calculate_gemini_cost
from scansort.logging.gemini_logger import log_classification_event
from scansort.platform.secrets import (
    get_api_key,
    redact_secrets_from_text,
    validate_api_key,
)

logger = logging.getLogger(__name__)

#: Characters that XML 1.0 (and so XMP metadata) or UTF-8 cannot carry.
_UNSAFE_TEXT_RE = re.compile(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _format_thresholds_for_prompt(
    folder_thresholds: dict[str, float] | None,
) -> str:
    """Render calibrated per-folder confidence bars as a prompt block."""
    entries: list[tuple[str, float]] = []
    for folder, threshold in (folder_thresholds or {}).items():
        try:
            value = float(threshold)
        except TypeError, ValueError:
            continue
        name = " ".join(str(folder or "").split())
        if not name or not math.isfinite(value):
            continue
        entries.append((name, value))
    if not entries:
        return ""
    entries.sort(key=lambda item: item[0].lower())
    lines = "\n".join(f"- '{name}' requires >= {value:.2f}" for name, value in entries)
    return (
        "CALIBRATED CONFIDENCE (these folders had past mis-filings; only choose"
        f" one when confidence meets its higher bar, else choose '{REVIEW_NEEDED_DIR}'):\n"
        + lines
    )


def _effective_threshold(
    folder: str, folder_thresholds: dict[str, float] | None
) -> float:
    """Return the enforced confidence bar for *folder* (global minimum floor)."""
    if not folder_thresholds:
        return MIN_CONFIDENCE_THRESHOLD
    want = folder_key(folder)
    for name, threshold in folder_thresholds.items():
        try:
            value = float(threshold)
        except TypeError, ValueError:
            continue
        if not math.isfinite(value):
            # A non-finite bar would make every `conf < effective` comparison
            # false (fail open); ignore it and fall back to the global floor.
            continue
        if folder_key(str(name)) == want:
            return min(max(value, MIN_CONFIDENCE_THRESHOLD), MAX_CONFIDENCE_THRESHOLD)
    return MIN_CONFIDENCE_THRESHOLD


def _extract_usage(response) -> tuple[int, int, int, int]:
    """Return ``(prompt_tokens, candidates_tokens, cached_tokens, thoughts_tokens)``."""
    usage = getattr(response, "usage_metadata", None)
    if usage is None:
        return 0, 0, 0, 0
    prompt = getattr(usage, "prompt_token_count", 0)
    candidates = getattr(usage, "candidates_token_count", 0)
    cached = getattr(usage, "cached_content_token_count", 0)
    thoughts = getattr(usage, "thoughts_token_count", 0)
    return (
        prompt if isinstance(prompt, int) else 0,
        candidates if isinstance(candidates, int) else 0,
        cached if isinstance(cached, int) else 0,
        thoughts if isinstance(thoughts, int) else 0,
    )


def _require_usable_reply(response) -> dict:
    """Return the parsed reply, or raise ``ValueError`` naming why there is none.

    Gemini also answers with HTTP 200 when it blocked the content or ran into the
    token limit; the text is then missing or cut off.
    """
    try:
        data = json.loads(response.text or "")
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict) and data:
        return data
    feedback = getattr(response, "prompt_feedback", None)
    candidates = getattr(response, "candidates", None)
    candidate = candidates[0] if isinstance(candidates, list) and candidates else None
    reasons = [
        getattr(reason, "value", reason)
        for reason in (
            getattr(feedback, "block_reason", None),
            getattr(candidate, "finish_reason", None),
        )
        if isinstance(reason, str)
    ]
    raise ValueError(
        f"Gemini sent no usable answer ({', '.join(reasons) or 'no reason given'})"
    )


class GeminiClassifier:
    """Client for classifying documents using Google Gemini."""

    def __init__(
        self, api_key: str | None = None, model: str = DEFAULT_GEMINI_MODEL
    ) -> None:
        self.api_key = api_key
        self.model = model
        self._client_lock = threading.Lock()
        self._client: genai.Client | None = None
        self._cached_key: str | None = api_key
        self._static_prompt_cache: (
            tuple[tuple[tuple[str, ...], tuple[tuple[str, tuple[str, ...]], ...]], str]
            | None
        ) = None

    def _get_client(self) -> genai.Client:
        active_key = self.api_key or get_api_key()
        if not active_key:
            raise ValueError(
                "Gemini API key is not configured. Please set your key via the "
                "Settings wizard, scansort config --set-key, or GEMINI_API_KEY environment variable."
            )
        validate_api_key(active_key)

        with self._client_lock:
            client = self._client
            if client is None or self._cached_key != active_key:
                client = genai.Client(
                    api_key=active_key,
                    vertexai=False,
                    http_options=types.HttpOptions(
                        timeout=300_000,
                        retry_options=types.HttpRetryOptions(
                            attempts=4, initial_delay=10
                        ),
                    ),
                )
                # The key goes last: it must never vouch for a client that was
                # built with the previous key.
                self._client = client
                self._cached_key = active_key
            return client

    def _build_dynamic_context(
        self,
        examples: list[MemoryExample] | None = None,
        folder_thresholds: dict[str, float] | None = None,
    ) -> str:
        """Build per-scan dynamic prompt context (RAG examples and calibrated bars)."""
        extras = []
        examples_block = format_examples_for_prompt(examples)
        if examples_block:
            extras.append(examples_block)
        thresholds_block = _format_thresholds_for_prompt(folder_thresholds)
        if thresholds_block:
            extras.append(thresholds_block)
        return "\n\n".join(extras)

    def _build_system_instruction(
        self,
        taxonomy: list[str],
        hints: dict[str, list[str]] | None = None,
        examples: list[MemoryExample] | None = None,
        folder_thresholds: dict[str, float] | None = None,
    ) -> str:
        """Build the structured system prompt including discovered taxonomy.

        Static instructions precede the taxonomy list so the longest possible
        prompt prefix stays invariant across scans for Gemini implicit caching.
        """
        taxonomy_block = format_taxonomy_for_prompt(taxonomy, hints)
        base = (
            "You are ScanSort, an expert document sorting assistant for personal and business records.\n"
            "Analyze the attached scanned document and classify it strictly according to the user's pre-existing folder hierarchy.\n\n"
            "CRITICAL INSTRUCTIONS:\n"
            "1. Target Folder: Choose the DEEPEST specific matching leaf folder from the list below.\n"
            f"   - If no pre-existing folder fits or confidence is below {MIN_CONFIDENCE_THRESHOLD:.2f}, choose '{REVIEW_NEEDED_DIR}'.\n"
            "   - DO NOT invent new folder names outside the provided list.\n"
            "   - Event & Trip Folders: Destination folders often represent specific events, trips, tournaments, conferences, vacations, or projects (e.g. '2026 Sydney Marathon', 'Tokyo Trip 2025', 'DEFCON 34'). These folders are intended to collect ALL related logistics and expenses: lodging/hotel invoices, flights/trains, car rentals, registration fees, tickets, and travel receipts.\n"
            f"   - Date & Context Cross-Referencing: When evaluating event folders, cross-reference the document's dates (issuance date, hotel stay check-in/out, flight dates) and location/city against the year, date range, or known schedule and location of the event. If the dates and location align with the event timeframe, assign the document to that event folder with high confidence (>= {MIN_CONFIDENCE_THRESHOLD:.2f}) instead of defaulting to '_Review_Needed'.\n"
            "2. Document Date: Identify the official issuance / billing date. Output in YYMMDD format.\n"
            "   - If no explicit date exists, output 000000.\n"
            "3. Description: Write a clear, concise title in English using Title_Case_With_Underscores.\n"
            f"   - Strip punctuation, limit to {MAX_DESCRIPTION_LENGTH} characters (e.g. 'Origin_Energy_Electricity_Bill').\n"
            "   - If the document is foreign, translate the description to English.\n"
            "4. Orientation: Check if the text is upside-down or sideways. Output orientation_correction in clockwise degrees (0, 90, 180, or 270).\n"
            "   - Give a value other than 0 only if every page shown needs the same turn; otherwise output 0.\n"
            "5. Blank Detection: If the document is an empty white sheet or blank scan, set document_type to 'Blank'.\n"
            "6. Summary: Provide a crisp 1-sentence summary of the document contents.\n"
            "7. Folder Reasoning: Briefly explain why the chosen target folder is the best match for this document, explicitly citing any date or event cross-referencing used (e.g. 'Good Life Suites hotel invoice dates match 2026 Sydney Marathon event timeframe').\n\n"
            f"{taxonomy_block}"
        )
        dynamic = self._build_dynamic_context(examples, folder_thresholds)
        if not dynamic:
            return base
        return base + "\n\n" + dynamic

    def _parse_and_route_response(
        self,
        data: dict,
        taxonomy: list[str],
        folder_thresholds: dict[str, float] | None = None,
    ) -> DocumentClassification:
        """Check the fields of Gemini's reply and route to a valid taxonomy folder."""
        data = {
            key: _UNSAFE_TEXT_RE.sub(" ", value) if isinstance(value, str) else value
            for key, value in data.items()
        }

        doc_date = sanitize_date(data.get("document_date"))
        desc = sanitize_description(data.get("description"))
        raw_target = str(data.get("target_folder", "") or "")
        target = raw_target.strip()
        try:
            conf = float(data.get("confidence", 0.0) or 0.0)
            # Not clamped: a 55 meant as 55% must not count as fully certain.
            conf = conf if 0.0 <= conf <= 1.0 else 0.0
        except TypeError, ValueError, OverflowError:
            # Malformed confidence must route to _Review_Needed, not abort or
            # bypass the threshold (NaN/Infinity comparisons are unreliable).
            conf = 0.0
        doc_type = str(data.get("document_type", "Other") or "Other")

        try:
            orient_val = int(data.get("orientation_correction", 0))
            orient = orient_val if orient_val in {0, 90, 180, 270} else 0
        except ValueError, TypeError, OverflowError:
            orient = 0

        summary = str(data.get("summary", "") or "").strip()
        folder_reasoning = str(data.get("folder_reasoning", "") or "").strip()

        routing_rationale = ""
        clean_target = target.strip()
        suggested_folder = ""
        folder_is_safe = relative_folder_is_safe(clean_target)
        if folder_is_safe:
            target = (
                raw_target
                if raw_target in taxonomy
                else normalize_relative_folder(clean_target)
            )
            if target not in taxonomy:
                # Models drift on acronym casing (F59), and a folder on disk may
                # carry an invisible blank or decomposed accents: continue with
                # the name on disk.
                key = folder_key(target)
                target = next((t for t in taxonomy if folder_key(t) == key), target)
            suggested_folder = target

        if doc_type.lower() == "blank":
            target = f"{REVIEW_NEEDED_DIR}/{BLANK_SCANS_DIR}"
            routing_rationale = (
                f"Blank scan detected -> routed to "
                f"{REVIEW_NEEDED_DIR}/{BLANK_SCANS_DIR}."
            )
        elif not folder_is_safe:
            target = REVIEW_NEEDED_DIR
            routing_rationale = f"Unsafe target folder '{clean_target}' rejected -> routed to {REVIEW_NEEDED_DIR}."
        elif conf < MIN_CONFIDENCE_THRESHOLD:
            routing_rationale = (
                f"Confidence {conf:.2f} below {MIN_CONFIDENCE_THRESHOLD:.2f} threshold "
                f"(suggested '{target}') -> routed to {REVIEW_NEEDED_DIR}."
            )
            target = REVIEW_NEEDED_DIR
        elif target == REVIEW_NEEDED_DIR:
            routing_rationale = (
                f"Model requested manual review with {conf * 100:.0f}% confidence."
            )
        elif target not in taxonomy:
            routing_rationale = f"Suggested folder '{target}' not in discovered taxonomy -> routed to {REVIEW_NEEDED_DIR}."
            target = REVIEW_NEEDED_DIR
        else:
            effective = _effective_threshold(target, folder_thresholds)
            if conf < effective:
                routing_rationale = (
                    f"Confidence {conf:.2f} below {effective:.2f} calibrated "
                    f"threshold for '{target}' (past corrections; "
                    f"suggested '{target}') -> routed to {REVIEW_NEEDED_DIR}."
                )
                target = REVIEW_NEEDED_DIR
            else:
                routing_rationale = f"Matched discovered taxonomy folder '{target}' with {conf * 100:.0f}% confidence."

        return DocumentClassification(
            document_date=doc_date,
            description=desc,
            target_folder=target,
            suggested_folder=suggested_folder,
            confidence=conf,
            orientation_correction=orient,
            document_type=doc_type,
            summary=summary,
            folder_reasoning=folder_reasoning,
            routing_rationale=routing_rationale,
        )

    def _create_fallback_classification(self, error_msg: str) -> DocumentClassification:
        """Create a safe fallback classification pointing to _Review_Needed."""
        return DocumentClassification(
            document_date=sanitize_date(None),
            description="Failed_Scan_Classification",
            classification_failed=True,
            target_folder=REVIEW_NEEDED_DIR,
            confidence=0.0,
            orientation_correction=0,
            document_type="Other",
            summary=f"Automated classification encountered error: {error_msg[:100]}",
            folder_reasoning="Classification failed due to error",
            routing_rationale=f"Classification encountered error ({error_msg[:60]}) -> routed to {REVIEW_NEEDED_DIR}.",
            prompt_tokens=0,
            candidates_tokens=0,
            estimated_cost_usd=None,
        )

    def classify_document(
        self,
        pdf_path: Path,
        taxonomy: list[str],
        hints: dict[str, list[str]] | None = None,
        examples: list[MemoryExample] | None = None,
        folder_thresholds: dict[str, float] | None = None,
    ) -> DocumentClassification:
        """Analyze a PDF document and return structured classification and metadata.

        Args:
            pdf_path: Path to the PDF document.
            taxonomy: Discovered folder taxonomy paths.
            hints: Optional dictionary mapping folder paths to keyword hints.
            examples: Optional past filings injected as few-shot examples.
            folder_thresholds: Optional per-folder confidence bars from
                correction history (enforced at routing time).

        Returns:
            Validated DocumentClassification instance.
        """
        client = self._get_client()
        # Read once: Settings can change the model while the request is running.
        model = self.model
        # Keep system_instruction strictly static across scans for implicit prefix caching;
        # per-scan RAG memory examples and calibrated thresholds travel in contents.
        prompt_key = (
            tuple(taxonomy),
            tuple(sorted((k, tuple(v)) for k, v in (hints or {}).items())),
        )
        # Read once: a parallel scan can replace the pair at any moment.
        cached_prompt = self._static_prompt_cache
        if cached_prompt is not None and cached_prompt[0] == prompt_key:
            system_instruction = cached_prompt[1]
        else:
            system_instruction = self._build_system_instruction(taxonomy, hints)
            self._static_prompt_cache = (prompt_key, system_instruction)
        dynamic_context = self._build_dynamic_context(examples, folder_thresholds)
        prompt_tokens = candidates_tokens = cached_tokens = thoughts_tokens = 0
        cost: float | None = None

        def attach_usage(result: DocumentClassification) -> DocumentClassification:
            result.gemini_model = model
            result.prompt_tokens = prompt_tokens
            result.candidates_tokens = candidates_tokens
            result.cached_tokens = cached_tokens
            result.thoughts_tokens = thoughts_tokens
            result.estimated_cost_usd = cost
            return result

        try:
            pdf_bytes = prepare_pdf_for_classification(pdf_path)
            part = types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf")
            config = types.GenerateContentConfig(
                system_instruction=system_instruction,
                response_mime_type="application/json",
                response_schema=GeminiClassificationResponse,
                thinking_config=types.ThinkingConfig(thinking_level="minimal"),
                automatic_function_calling=types.AutomaticFunctionCallingConfig(
                    disable=True
                ),
            )

            contents: list[object] = [part]
            if dynamic_context:
                contents.append(dynamic_context)
            contents.append(
                "Extract document metadata and determine the deepest destination folder."
            )

            start_time = time.monotonic()
            response = client.models.generate_content(
                model=model,
                contents=contents,
                config=config,
            )
            latency = time.monotonic() - start_time

            prompt_tokens, candidates_tokens, cached_tokens, thoughts_tokens = (
                _extract_usage(response)
            )

            cost = calculate_gemini_cost(
                model,
                prompt_tokens,
                candidates_tokens,
                cached_tokens=cached_tokens,
                thoughts_tokens=thoughts_tokens,
            )

            classification = attach_usage(
                self._parse_and_route_response(
                    _require_usable_reply(response),
                    taxonomy,
                    folder_thresholds=folder_thresholds,
                )
            )

            log_classification_event(
                file_name=pdf_path.name,
                model=model,
                latency_seconds=latency,
                classification=classification,
                routing_rationale=classification.routing_rationale,
                prompt_tokens=prompt_tokens,
                candidates_tokens=candidates_tokens,
                cached_tokens=cached_tokens,
                thoughts_tokens=thoughts_tokens,
                raw_response_text=response.text,
                api_key=self._cached_key or self.api_key,
            )

            return classification

        except (
            APIError,
            httpx2.HTTPError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as e:
            redacted_err = redact_secrets_from_text(
                str(e), self._cached_key or self.api_key
            )
            logger.warning(
                "Gemini classification failed: %s. Routing to _Review_Needed.",
                redacted_err,
            )
            return attach_usage(self._create_fallback_classification(redacted_err))
