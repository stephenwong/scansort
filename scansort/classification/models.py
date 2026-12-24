"""Domain models and text-sanitization rules for document classification."""

import calendar
import re
import unicodedata

from pydantic import BaseModel, ConfigDict, Field, field_validator

from scansort.core.constants import DEFAULT_DESCRIPTION, MAX_DESCRIPTION_LENGTH
from scansort.core.timeutil import sydney_now

#: Control characters, characters that Windows forbids in file names, and
#: punctuation, including typographic dashes, quotes and bullets.
_INVALID_CHARS_REGEX: re.Pattern = re.compile(
    r'[\x00-\x1f\x7f-\x9f<>:"/\\|?*,\.;!\'#\$%&\(\)\[\]\{\}=+'
    r"\u2010-\u2015\u2018-\u201f\u2022\u2212]"
)
_APOSTROPHES_REGEX: re.Pattern = re.compile(r"['\u2018\u2019\u02bc]")


def _strip_format_characters(value: str) -> str:
    """Remove Unicode format characters (BOM, zero-width, bidi) from a string."""
    return "".join(ch for ch in value if unicodedata.category(ch) != "Cf")


def sanitize_description(desc: object, max_length: int = MAX_DESCRIPTION_LENGTH) -> str:
    """Sanitize and format a title into clean Title_Case_With_Underscores for Windows filenames.

    Args:
        desc: Raw description value or string.
        max_length: Maximum character length cap.

    Returns:
        Clean Title_Case_With_Underscores string.
    """
    if desc is None:
        return DEFAULT_DESCRIPTION
    desc_str = unicodedata.normalize("NFKC", str(desc))
    if not desc_str or not desc_str.strip():
        return DEFAULT_DESCRIPTION

    # Close up possessives ("Driver's" -> "Drivers") instead of splitting them
    cleaned = _APOSTROPHES_REGEX.sub("", desc_str)
    # Replace invalid Windows chars and punctuation with spaces
    cleaned = _INVALID_CHARS_REGEX.sub(" ", cleaned)
    # Replace dashes and underscores with spaces to split words cleanly
    cleaned = cleaned.replace("-", " ").replace("_", " ")
    cleaned = _strip_format_characters(cleaned)

    words = [w.capitalize() for w in cleaned.split() if w]
    if not words:
        return DEFAULT_DESCRIPTION

    joined = "_".join(words)
    if len(joined) > max_length:
        # Prefer whole-word truncation: drop trailing words until the title fits.
        # Track the joined length arithmetically so this stays O(n) instead of
        # re-joining the full word list on every pop (quadratic on long input).
        joined_len = len(joined)
        while len(words) > 1 and joined_len > max_length:
            joined_len -= len(words[-1]) + 1  # +1 for the removed separator
            words.pop()
        joined = "_".join(words)
        if len(joined) > max_length:
            # A single over-long word cannot be split; cut at the cap.
            joined = joined[:max_length].rstrip("_")

    return joined or DEFAULT_DESCRIPTION


def sanitize_date(date_str: object) -> str:
    """Validate or convert a date string into YYMMDD format, falling back to today's date.

    Args:
        date_str: Input date value or string (e.g. '260901', '2026-09-01', 20260901).

    Returns:
        6-digit YYMMDD date string.
    """
    if date_str is not None:
        clean = unicodedata.normalize("NFKC", str(date_str)).strip()
        clean = clean.replace("-", "").replace("/", "")
        result = _valid_yymmdd(clean)
        if result is not None:
            return result

    return sydney_now().strftime("%y%m%d")


def _valid_yymmdd(clean: str) -> str | None:
    """Return the YYMMDD form for a 6- or 8-digit real date, or None if invalid."""
    if not clean.isdecimal():
        return None
    # Digits of every script count, but file names carry ASCII digits only.
    clean = "".join(str(int(digit)) for digit in clean)
    if len(clean) == 6 and _is_valid_calendar_date(
        int(clean[0:2]), int(clean[2:4]), int(clean[4:6])
    ):
        return clean
    if len(clean) == 8 and _is_valid_calendar_date(
        int(clean[0:4]), int(clean[4:6]), int(clean[6:8])
    ):
        # YYYYMMDD -> YYMMDD
        return clean[2:]
    return None


def _is_valid_calendar_date(year: int, month: int, day: int) -> bool:
    """Return True for a real calendar date (month 1-12, day within month)."""
    if not (1 <= month <= 12) or day < 1:
        return False
    # Two-digit years map to 2000-2099 (matching strptime %y for 00-68; the
    # leap-day difference for 69-99 is bounded to years not divisible by 4).
    full_year = 2000 + year if year < 100 else year
    return day <= calendar.monthrange(full_year, month)[1]


class _ClassificationFields(BaseModel):
    """Fields shared by the Gemini API schema and the ScanSort domain model."""

    document_date: str = Field(pattern=r"^\d{6}$", description="Date in YYMMDD format")
    description: str = Field(
        max_length=MAX_DESCRIPTION_LENGTH,
        description="Concise description in Title_Case_With_Underscores (English)",
    )
    target_folder: str = Field(
        description="Matching relative folder from taxonomy, or _Review_Needed"
    )
    confidence: float = Field(
        default=0.0, ge=0.0, le=1.0, description="Confidence score from 0.0 to 1.0"
    )
    orientation_correction: int = Field(
        default=0, description="Degrees to rotate clockwise (0, 90, 180, 270)"
    )
    document_type: str = Field(
        default="Other",
        description="Type: Invoice, Statement, Receipt, Letter, Medical, Blank, Other",
    )
    summary: str = Field(default="", description="1-sentence summary of the document")
    folder_reasoning: str = Field(
        default="",
        description="Crisp 1-sentence explanation of why the target folder was chosen",
    )

    @field_validator("description")
    @classmethod
    def validate_description_clean(cls, v: str) -> str:
        """Enforce the filename-safe contract at the type boundary."""
        if _INVALID_CHARS_REGEX.search(v) or _strip_format_characters(v) != v:
            raise ValueError(
                "description must not contain illegal filename characters "
                "or Unicode format characters"
            )
        return v


class GeminiClassificationResponse(_ClassificationFields):
    """Structured classification output generated by the Gemini API.

    Passed verbatim as ``response_schema``; it deliberately exposes only the
    model-visible fields and never the pipeline telemetry carried by
    :class:`DocumentClassification`.
    """

    model_config = ConfigDict(extra="ignore")

    # Not in the docstring, which is sent to Gemini: fields without a default are
    # required in the schema. A missing confidence would send a correct answer to
    # review, and a missing orientation would leave the page as it was scanned.
    confidence: float = Field(
        ge=0.0, le=1.0, description="Confidence score from 0.0 to 1.0"
    )
    orientation_correction: int = Field(
        description="Degrees to rotate clockwise (0, 90, 180, 270)"
    )


class DocumentClassification(_ClassificationFields):
    """Domain classification model used by ScanSort pipeline and audit logger."""

    model_config = ConfigDict(extra="allow")

    suggested_folder: str = Field(
        default="",
        description="Original folder suggested by classifier before review gating",
    )
    routing_rationale: str = Field(
        default="",
        description="Explanation of the destination folder routing decision",
    )
    prompt_tokens: int = Field(
        default=0, ge=0, description="Prompt token count from Gemini API"
    )
    candidates_tokens: int = Field(
        default=0, ge=0, description="Candidates token count from Gemini API"
    )
    cached_tokens: int = Field(
        default=0, ge=0, description="Cached prompt token count from Gemini API"
    )
    thoughts_tokens: int = Field(
        default=0, ge=0, description="Thinking token count from Gemini API"
    )
    gemini_model: str = Field(
        default="", description="Model that was asked; empty for a local decision"
    )
    classification_failed: bool = Field(
        default=False, description="True when no usable answer came from Gemini"
    )
    estimated_cost_usd: str | float | None = Field(
        default=None, description="Formatted estimated USD cost string or float"
    )

    @property
    def total_tokens(self) -> int:
        """Sum of prompt, candidate, and thinking tokens consumed."""
        return self.prompt_tokens + self.candidates_tokens + self.thoughts_tokens

    @field_validator("document_date")
    @classmethod
    def validate_document_date(cls, v: str) -> str:
        if not _is_valid_calendar_date(int(v[0:2]), int(v[2:4]), int(v[4:6])):
            raise ValueError("document_date must be a real calendar date in YYMMDD")
        return v

    @property
    def target_filename(self) -> str:
        """Standardized YYMMDD_<Description>.pdf filename."""
        return f"{self.document_date}_{self.description}.pdf"
