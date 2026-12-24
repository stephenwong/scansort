"""Unit tests for scansort.gemini_client module."""

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

import httpx2
import pytest
from google.genai.errors import APIError

from scansort.classification.client import GeminiClassifier
from scansort.core.timeutil import sydney_now


def test_analyze_document_missing_api_key(minimal_pdf: Path):
    classifier = GeminiClassifier(api_key=None)
    with pytest.raises(ValueError, match="Gemini API key is not configured"):
        classifier.classify_document(minimal_pdf, taxonomy=["Utilities"])


def test_analyze_document_mock_success(minimal_pdf: Path):
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = """{
        "document_date": "260901",
        "description": "Origin Energy Electricity Bill",
        "target_folder": "Utilities/Electricity",
        "confidence": 0.95,
        "orientation_correction": 180,
        "document_type": "Invoice",
        "summary": "Electricity bill for September"
    }"""
    mock_client.models.generate_content.return_value = mock_response

    classifier = GeminiClassifier(api_key="AIzaSyDummyKey123")
    classifier._client = mock_client

    taxonomy = ["Utilities/Electricity", "Finances/Banking"]
    result = classifier.classify_document(minimal_pdf, taxonomy=taxonomy)

    assert result.document_date == "260901"
    assert result.description == "Origin_Energy_Electricity_Bill"
    assert result.target_folder == "Utilities/Electricity"
    assert result.confidence == 0.95
    assert result.orientation_correction == 180
    assert result.document_type == "Invoice"
    assert result.summary == "Electricity bill for September"


def test_analyze_document_unmatched_folder_falls_back(minimal_pdf: Path):
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = """{
        "document_date": "260901",
        "description": "Unknown Document",
        "target_folder": "NonExistent/Folder",
        "confidence": 0.85
    }"""
    mock_client.models.generate_content.return_value = mock_response

    classifier = GeminiClassifier(api_key="AIzaSyDummyKey123")
    classifier._client = mock_client

    taxonomy = ["Utilities/Electricity", "Finances/Banking"]
    result = classifier.classify_document(minimal_pdf, taxonomy=taxonomy)

    # Since 'NonExistent/Folder' is not in taxonomy, it must fallback to _Review_Needed
    assert result.target_folder == "_Review_Needed"


def test_analyze_document_blank_scan_routes_to_blank_subfolder(minimal_pdf: Path):
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = """{
        "document_date": "260901",
        "description": "Blank Page",
        "target_folder": "Utilities",
        "confidence": 0.99,
        "document_type": "Blank",
        "summary": "Empty white sheet."
    }"""
    mock_client.models.generate_content.return_value = mock_response

    classifier = GeminiClassifier(api_key="AIzaSyDummyKey123")
    classifier._client = mock_client

    taxonomy = ["Utilities"]
    result = classifier.classify_document(minimal_pdf, taxonomy=taxonomy)

    assert result.target_folder == "_Review_Needed/Blank_Scans"
    assert result.document_type == "Blank"


def test_analyze_document_api_failure_returns_graceful_fallback(minimal_pdf: Path):
    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = RuntimeError("API down")

    classifier = GeminiClassifier(api_key="AIzaSyDummyKey123")
    classifier._client = mock_client

    taxonomy = ["Utilities"]
    result = classifier.classify_document(minimal_pdf, taxonomy=taxonomy)

    assert result.target_folder == "_Review_Needed"
    assert result.confidence == 0.0
    assert "Failed" in result.description or "Error" in result.description


def test_low_confidence_forces_review_needed(tmp_path: Path):
    dummy = tmp_path / "doc.pdf"
    dummy.write_bytes(b"%PDF-1.4")
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.text = json.dumps(
        {
            "document_date": "260901",
            "description": "Bill",
            "target_folder": "Utilities",
            "confidence": 0.45,
        }
    )
    mock_client.models.generate_content.return_value = mock_resp
    cls = GeminiClassifier(api_key="AIzaSyTest")
    cls._client = mock_client
    cls._cached_key = "AIzaSyTest"
    res = cls.classify_document(dummy, taxonomy=["Utilities"])
    assert res.target_folder == "_Review_Needed"


def test_path_traversal_target_folder_blocked(tmp_path: Path):
    dummy = tmp_path / "doc.pdf"
    dummy.write_bytes(b"%PDF-1.4")
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.text = json.dumps(
        {
            "document_date": "260901",
            "description": "Escape",
            "target_folder": "../../Escaped",
            "confidence": 0.95,
        }
    )
    mock_client.models.generate_content.return_value = mock_resp
    cls = GeminiClassifier(api_key="AIzaSyTest")
    cls._client = mock_client
    cls._cached_key = "AIzaSyTest"
    res = cls.classify_document(dummy, taxonomy=["Utilities"])
    assert res.target_folder == "_Review_Needed"
    assert res.suggested_folder == ""


def test_gemini_api_error_handled(tmp_path: Path):
    dummy = tmp_path / "doc.pdf"
    dummy.write_bytes(b"%PDF-1.4")
    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = APIError(
        429, {"error": {"message": "Quota exceeded"}}
    )
    cls = GeminiClassifier(api_key="AIzaSyTest")
    cls._client = mock_client
    cls._cached_key = "AIzaSyTest"
    res = cls.classify_document(dummy, taxonomy=["Utilities"])
    assert res.target_folder == "_Review_Needed"
    assert res.confidence == 0.0


def test_gemini_malformed_json_and_non_dict(tmp_path: Path):
    dummy = tmp_path / "doc.pdf"
    dummy.write_bytes(b"%PDF-1.4")
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.text = "{malformed json"
    mock_client.models.generate_content.return_value = mock_resp
    cls = GeminiClassifier(api_key="AIzaSyTest")
    cls._client = mock_client
    cls._cached_key = "AIzaSyTest"
    res = cls.classify_document(dummy, taxonomy=["Utilities"])
    assert res.target_folder == "_Review_Needed"

    # Non-dict JSON list
    mock_resp.text = '["item1", "item2"]'
    res2 = cls.classify_document(dummy, taxonomy=["Utilities"])
    assert res2.target_folder == "_Review_Needed"


def test_gemini_non_orthogonal_rotation(tmp_path: Path):
    dummy = tmp_path / "doc.pdf"
    dummy.write_bytes(b"%PDF-1.4")
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.text = json.dumps(
        {
            "document_date": "260901",
            "description": "Doc",
            "target_folder": "Utilities",
            "confidence": 0.9,
            "orientation_correction": 45,
        }
    )
    mock_client.models.generate_content.return_value = mock_resp
    cls = GeminiClassifier(api_key="AIzaSyTest")
    cls._client = mock_client
    cls._cached_key = "AIzaSyTest"
    res = cls.classify_document(dummy, taxonomy=["Utilities"])
    assert res.orientation_correction == 0


def test_malformed_confidence_and_orientation(tmp_path: Path):
    dummy = tmp_path / "doc.pdf"
    dummy.write_bytes(b"%PDF-1.4")
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.text = json.dumps(
        {
            "document_date": "260901",
            "description": "Doc",
            "target_folder": "Utilities",
            "confidence": "not_a_float",
            "orientation_correction": "not_an_int",
        }
    )
    mock_client.models.generate_content.return_value = mock_resp
    cls = GeminiClassifier(api_key="AIzaSyTest")
    cls._client = mock_client
    cls._cached_key = "AIzaSyTest"
    res = cls.classify_document(dummy, taxonomy=["Utilities"])
    assert res.confidence == 0.0
    assert res.orientation_correction == 0
    # Because confidence is 0.0, it should be routed to _Review_Needed
    assert res.target_folder == "_Review_Needed"


def test_client_caching_and_key_rotation(monkeypatch):
    cls = GeminiClassifier()
    with (
        patch("scansort.classification.client.get_api_key", return_value="Key1"),
        patch("scansort.classification.client.genai.Client") as mock_client_cls,
    ):
        c1 = cls._get_client()
        assert cls.api_key is None
        assert cls._cached_key == "Key1"
        c2 = cls._get_client()
        assert c1 == c2
        assert mock_client_cls.call_count == 1

    # Key rotated in vault without manual cls.api_key reset
    with (
        patch("scansort.classification.client.get_api_key", return_value="Key2"),
        patch("scansort.classification.client.genai.Client") as mock_client_cls2,
    ):
        c3 = cls._get_client()
        assert cls.api_key is None
        assert cls._cached_key == "Key2"
        assert c3 != c1
        assert mock_client_cls2.call_count == 1


def test_analyze_document_safety_block_value_error_handled(minimal_pdf: Path):
    mock_client = MagicMock()
    mock_response = MagicMock()
    type(mock_response).text = PropertyMock(
        side_effect=ValueError("Response content was blocked by safety filters.")
    )
    mock_client.models.generate_content.return_value = mock_response

    classifier = GeminiClassifier(api_key="AIzaSyDummyKey123")
    classifier._client = mock_client
    classifier._cached_key = "AIzaSyDummyKey123"

    result = classifier.classify_document(minimal_pdf, taxonomy=["Utilities"])
    assert result.target_folder == "_Review_Needed"
    assert result.confidence == 0.0


def test_missing_confidence_defaults_to_zero(minimal_pdf: Path):
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = json.dumps(
        {
            "document_date": "260901",
            "description": "Electric Bill",
            "target_folder": "Utilities/Electricity",
            # confidence omitted entirely
        }
    )
    mock_client.models.generate_content.return_value = mock_response

    classifier = GeminiClassifier(api_key="AIzaSyDummyKey123")
    classifier._client = mock_client
    classifier._cached_key = "AIzaSyDummyKey123"

    result = classifier.classify_document(
        minimal_pdf, taxonomy=["Utilities/Electricity"]
    )
    assert result.confidence == 0.0
    # Because confidence < 0.70, it must route to _Review_Needed
    assert result.target_folder == "_Review_Needed"


def test_windows_backslashes_in_target_folder_normalized(minimal_pdf: Path):
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = json.dumps(
        {
            "document_date": "260901",
            "description": "Electric Bill",
            "target_folder": "Utilities\\Electricity",
            "confidence": 0.95,
        }
    )
    mock_client.models.generate_content.return_value = mock_response

    classifier = GeminiClassifier(api_key="AIzaSyDummyKey123")
    classifier._client = mock_client
    classifier._cached_key = "AIzaSyDummyKey123"

    result = classifier.classify_document(
        minimal_pdf, taxonomy=["Utilities/Electricity"]
    )
    assert result.target_folder == "Utilities/Electricity"
    assert result.confidence == 0.95


def _classify_text(text: str, taxonomy=None, api_key="AIzaSyTest"):
    """Drive classify_document with a canned raw response text."""
    import tempfile
    from pathlib import Path

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp.write(b"%PDF-1.4")
        dummy = Path(tmp.name)
    try:
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.text = text
        mock_client.models.generate_content.return_value = mock_resp
        cls = GeminiClassifier(api_key=api_key)
        cls._client = mock_client
        cls._cached_key = api_key
        return cls.classify_document(dummy, taxonomy=taxonomy or ["Utilities"])
    finally:
        dummy.unlink(missing_ok=True)


def test_model_invented_review_subfolder_rerouted():
    """Only the exact _Review_Needed literal may bypass the taxonomy gate."""
    res = _classify_text(
        json.dumps(
            {
                "document_date": "260901",
                "description": "Insured",
                "target_folder": "_Review_Needed/Home_Insurance",
                "confidence": 0.95,
            }
        )
    )
    assert res.target_folder == "_Review_Needed"

    res_lookalike = _classify_text(
        json.dumps(
            {
                "document_date": "260901",
                "description": "Insured",
                "target_folder": "_Review_NeededX",
                "confidence": 0.95,
            }
        )
    )
    assert res_lookalike.target_folder == "_Review_Needed"

    # A genuine low-confidence result still routes to the exact review folder.
    res_low = _classify_text(
        json.dumps(
            {
                "document_date": "260901",
                "description": "Insured",
                "target_folder": "Utilities",
                "confidence": 0.4,
            }
        )
    )
    assert res_low.target_folder == "_Review_Needed"


def test_malformed_confidence_string_keeps_description():
    res = _classify_text(
        json.dumps(
            {
                "document_date": "260901",
                "description": "Real Bill",
                "target_folder": "Utilities",
                "confidence": "not_a_float",
            }
        )
    )
    assert res.confidence == 0.0
    assert res.description == "Real_Bill"
    assert res.target_folder == "_Review_Needed"


def test_container_confidence_does_not_escape():
    res = _classify_text(
        json.dumps(
            {
                "document_date": "260901",
                "description": "Real Bill",
                "target_folder": "Utilities",
                "confidence": {"nested": 0.9},
            }
        )
    )
    assert res.confidence == 0.0
    assert res.target_folder == "_Review_Needed"


def test_nan_confidence_routed_to_review():
    # json.loads accepts a non-standard NaN literal; it must not bypass the gate.
    res = _classify_text(
        '{"document_date":"260901","description":"Doc",'
        '"target_folder":"Utilities","confidence":NaN}'
    )
    assert res.confidence == 0.0
    assert res.target_folder == "_Review_Needed"


def test_classify_document_with_usage_metadata_and_reasoning(minimal_pdf: Path, caplog):
    caplog.set_level("INFO")
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = json.dumps(
        {
            "document_date": "260906",
            "description": "Council Rates Notice",
            "target_folder": "Finances/Rates",
            "confidence": 0.96,
            "orientation_correction": 0,
            "document_type": "Invoice",
            "summary": "Annual council rates notice.",
            "folder_reasoning": "Council rates notice matches municipal finances.",
        }
    )
    usage = MagicMock()
    usage.prompt_token_count = 1200
    usage.candidates_token_count = 80
    mock_response.usage_metadata = usage

    mock_client.models.generate_content.return_value = mock_response

    classifier = GeminiClassifier(
        api_key="AIzaSyDummyKey123", model="gemini-3.1-flash-lite"
    )
    classifier._client = mock_client

    taxonomy = ["Finances/Rates", "Utilities/Electricity"]
    res = classifier.classify_document(minimal_pdf, taxonomy=taxonomy)

    assert res.target_folder == "Finances/Rates"
    assert res.folder_reasoning == "Council rates notice matches municipal finances."
    assert (
        "Matched discovered taxonomy folder 'Finances/Rates'" in res.routing_rationale
    )
    assert res.prompt_tokens == 1200
    assert res.candidates_tokens == 80
    assert res.estimated_cost_usd > 0.0

    log_text = caplog.text
    assert "Classified 'minimal.pdf'" in log_text
    assert "Folder reason: Council rates notice matches municipal finances." in log_text
    assert "Tokens: 1,200 in / 80 out" in log_text
    assert "Cost: $" in log_text


def test_routing_rationale_variations():
    # 1. Blank scan
    blank_res = _classify_text(
        json.dumps(
            {
                "document_date": "260901",
                "description": "Blank Page",
                "target_folder": "Utilities",
                "confidence": 0.95,
                "document_type": "Blank",
            }
        ),
        taxonomy=["Utilities"],
    )
    assert blank_res.target_folder == "_Review_Needed/Blank_Scans"
    assert "Blank scan detected" in blank_res.routing_rationale

    # 2. Low confidence
    low_conf_res = _classify_text(
        json.dumps(
            {
                "document_date": "260901",
                "description": "Doc",
                "target_folder": "Utilities",
                "confidence": 0.50,
            }
        ),
        taxonomy=["Utilities"],
    )
    assert low_conf_res.target_folder == "_Review_Needed"
    assert "below 0.70 threshold" in low_conf_res.routing_rationale

    # 3. Unsafe folder
    unsafe_res = _classify_text(
        json.dumps(
            {
                "document_date": "260901",
                "description": "Doc",
                "target_folder": "../Escape",
                "confidence": 0.95,
            }
        ),
        taxonomy=["Utilities"],
    )
    assert unsafe_res.target_folder == "_Review_Needed"
    assert "Unsafe target folder" in unsafe_res.routing_rationale


def test_classify_document_config_thinking_level_minimal(minimal_pdf: Path):
    """Verify Gemini 3.x GenerateContentConfig uses thinking_level='minimal' and omits thinking_budget."""
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = json.dumps(
        {
            "document_date": "260901",
            "description": "Electricity_Bill",
            "target_folder": "Utilities",
            "confidence": 0.95,
        }
    )
    mock_client.models.generate_content.return_value = mock_response

    classifier = GeminiClassifier(
        api_key="AIzaSyDummyKey123", model="gemini-3.5-flash-lite"
    )
    classifier._client = mock_client

    classifier.classify_document(minimal_pdf, taxonomy=["Utilities"])

    mock_client.models.generate_content.assert_called_once()
    _, kwargs = mock_client.models.generate_content.call_args
    config = kwargs["config"]
    assert config is not None
    assert config.thinking_config is not None
    assert config.thinking_config.thinking_level in ("minimal", "MINIMAL")
    assert config.thinking_config.thinking_budget is None


def test_classify_document_config_disables_automatic_function_calling(
    minimal_pdf: Path,
):
    """Verify Gemini GenerateContentConfig explicitly disables automatic function calling (AFC)."""
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = json.dumps(
        {
            "document_date": "260901",
            "description": "Electricity_Bill",
            "target_folder": "Utilities",
            "confidence": 0.95,
        }
    )
    mock_client.models.generate_content.return_value = mock_response

    classifier = GeminiClassifier(api_key="AIzaSyDummyKey123")
    classifier._client = mock_client

    classifier.classify_document(minimal_pdf, taxonomy=["Utilities"])

    mock_client.models.generate_content.assert_called_once()
    _, kwargs = mock_client.models.generate_content.call_args
    config = kwargs["config"]
    assert config is not None
    assert config.automatic_function_calling is not None
    assert config.automatic_function_calling.disable is True


def test_build_system_instruction_event_recognition_and_date_cross_referencing():
    """Verify system instruction contains event recognition and date cross-referencing directives."""
    classifier = GeminiClassifier(api_key="AIzaSyDummyKey123")
    instruction = classifier._build_system_instruction(
        taxonomy=["2026 Sydney Marathon", "Utilities/Electricity"]
    )

    assert "Event & Trip Folders:" in instruction
    assert "Date & Context Cross-Referencing:" in instruction
    assert "cross-reference the document's dates" in instruction
    assert "2026 Sydney Marathon" in instruction
    assert "hotel" in instruction.lower() or "lodging" in instruction.lower()
    assert "high confidence" in instruction.lower()


def test_classify_document_event_date_cross_reference_response(minimal_pdf: Path):
    """Verify document classified with event and date cross-referencing routes correctly."""
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = json.dumps(
        {
            "document_date": "260829",
            "description": "Good_Life_Suites_Tax_Invoice",
            "target_folder": "2026 Sydney Marathon",
            "confidence": 0.92,
            "orientation_correction": 0,
            "document_type": "Invoice",
            "summary": "Hotel invoice for Sydney stay during the 2026 Sydney Marathon.",
            "folder_reasoning": "Stay dates (260829) in Sydney match 2026 Sydney Marathon event timeframe.",
        }
    )
    mock_client.models.generate_content.return_value = mock_response

    classifier = GeminiClassifier(api_key="AIzaSyDummyKey123")
    classifier._client = mock_client

    taxonomy = ["2026 Sydney Marathon", "Utilities/Electricity"]
    res = classifier.classify_document(minimal_pdf, taxonomy=taxonomy)

    assert res.target_folder == "2026 Sydney Marathon"
    assert res.confidence == 0.92
    assert res.document_date == "260829"
    assert res.description == "Good_Life_Suites_Tax_Invoice"
    assert "2026 Sydney Marathon" in res.folder_reasoning
    assert (
        "Matched discovered taxonomy folder '2026 Sydney Marathon'"
        in res.routing_rationale
    )


def test_classification_preserves_suggested_folder_on_fallback(minimal_pdf: Path):
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = json.dumps(
        {
            "document_date": "260815",
            "description": "Drummoyne_Dental_Clinic",
            "target_folder": "Health/Dental",
            "confidence": 0.58,
            "document_type": "Invoice",
            "summary": "Dental consultation invoice",
        }
    )
    mock_client.models.generate_content.return_value = mock_response

    classifier = GeminiClassifier(api_key="AIzaSyDummyKey123")
    classifier._client = mock_client

    taxonomy = ["Health", "Utilities"]
    res = classifier.classify_document(minimal_pdf, taxonomy=taxonomy)

    assert res.target_folder == "_Review_Needed"
    assert res.suggested_folder == "Health/Dental"
    assert res.confidence == 0.58


def test_taxonomy_membership_is_case_insensitive():
    """F59: case drift on an acronym folder must not demote a correct match."""
    res = _classify_text(
        json.dumps(
            {
                "document_date": "260901",
                "description": "Bank Fee",
                "target_folder": "finances/anz_bank",
                "confidence": 0.95,
                "document_type": "Bill",
            }
        ),
        taxonomy=["Finances/ANZ_Bank"],
    )
    assert res.target_folder == "Finances/ANZ_Bank"
    assert res.suggested_folder == "Finances/ANZ_Bank"
    assert "Matched discovered taxonomy" in res.routing_rationale


def test_model_requested_review_has_accurate_rationale():
    """F61: the model's own _Review_Needed choice must not claim a taxonomy match."""
    res = _classify_text(
        json.dumps(
            {
                "document_date": "260901",
                "description": "Scanned Thing",
                "target_folder": "_Review_Needed",
                "confidence": 0.95,
                "document_type": "Other",
            }
        ),
        taxonomy=["Finances"],
    )
    assert res.target_folder == "_Review_Needed"
    assert "Model requested manual review" in res.routing_rationale


def test_classify_document_keeps_system_instruction_static_across_memory_changes(
    minimal_pdf: Path,
):
    """Implicit prefix caching requires system_instruction to stay static across scans."""
    from scansort.classification.memory import MemoryExample

    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = json.dumps(
        {
            "document_date": "260901",
            "description": "Electricity_Bill",
            "target_folder": "Utilities",
            "confidence": 0.95,
        }
    )
    mock_client.models.generate_content.return_value = mock_response

    classifier = GeminiClassifier(api_key="AIzaSyDummyKey123")
    classifier._client = mock_client

    classifier.classify_document(minimal_pdf, taxonomy=["Utilities"])
    first_instruction = mock_client.models.generate_content.call_args[1][
        "config"
    ].system_instruction

    classifier.classify_document(
        minimal_pdf,
        taxonomy=["Utilities"],
        examples=[
            MemoryExample(folder="Utilities", summary="August bill", similarity=0.92)
        ],
        folder_thresholds={"Utilities": 0.85},
    )
    second_call_kwargs = mock_client.models.generate_content.call_args[1]
    assert second_call_kwargs["config"].system_instruction == first_instruction
    contents_text = " ".join(str(c) for c in second_call_kwargs["contents"])
    assert "August bill" in contents_text
    assert "0.85" in contents_text


def test_classify_document_extracts_cached_and_thoughts_usage(
    minimal_pdf: Path, caplog
):
    import logging

    caplog.set_level(logging.INFO)
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = json.dumps(
        {
            "document_date": "260901",
            "description": "Water_Bill",
            "target_folder": "Utilities",
            "confidence": 0.95,
        }
    )
    usage = MagicMock()
    usage.prompt_token_count = 2000
    usage.candidates_token_count = 100
    usage.cached_content_token_count = 1500
    usage.thoughts_token_count = 50
    mock_response.usage_metadata = usage
    mock_client.models.generate_content.return_value = mock_response

    classifier = GeminiClassifier(
        api_key="AIzaSyDummyKey123", model="gemini-3.5-flash-lite"
    )
    classifier._client = mock_client

    res = classifier.classify_document(minimal_pdf, taxonomy=["Utilities"])
    assert res.prompt_tokens == 2000
    assert res.candidates_tokens == 100
    assert res.cached_tokens == 1500
    assert res.thoughts_tokens == 50
    # 500 uncached * 0.30/1M + 1500 cached * 0.03/1M + 150 output * 2.50/1M
    expected_cost = 0.00015 + 0.000045 + 0.000375
    assert pytest.approx(res.estimated_cost_usd, 1e-9) == expected_cost
    assert "1,500 cached" in caplog.text
    assert "+50 thoughts" in caplog.text


def test_classify_document_caps_preview_pages_sent_to_gemini(tmp_path: Path):
    import io

    import img2pdf
    from PIL import Image
    from pypdf import PdfReader

    imgs = []
    for _ in range(6):
        buf = io.BytesIO()
        Image.new("RGB", (300, 300), "white").save(buf, format="JPEG")
        imgs.append(buf.getvalue())
    six_page_pdf = tmp_path / "six_pages.pdf"
    six_page_pdf.write_bytes(img2pdf.convert(imgs))

    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = json.dumps(
        {
            "document_date": "260901",
            "description": "Long_Report",
            "target_folder": "Utilities",
            "confidence": 0.95,
        }
    )
    mock_client.models.generate_content.return_value = mock_response

    classifier = GeminiClassifier(api_key="AIzaSyDummyKey123")
    classifier._client = mock_client
    with patch("scansort.classification.client.types.Part.from_bytes") as mock_part:
        classifier.classify_document(six_page_pdf, taxonomy=["Utilities"])

    sent_bytes = mock_part.call_args.kwargs["data"]
    assert len(PdfReader(io.BytesIO(sent_bytes)).pages) == 4
    assert len(PdfReader(io.BytesIO(six_page_pdf.read_bytes())).pages) == 6


def test_classify_document_catches_httpx2_error_and_redacts_secret(tmp_path: Path):
    import httpx2

    pdf_path = tmp_path / "doc.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n%%EOF\n")

    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = httpx2.ConnectError(
        "network timeout key=AIzaSySecretKey1234567890"
    )

    classifier = GeminiClassifier(api_key="AIzaSySecretKey1234567890")
    classifier._client = mock_client

    res = classifier.classify_document(pdf_path, taxonomy=["Utilities"])
    assert res.target_folder == "_Review_Needed"
    assert res.confidence == 0.0
    assert "AIzaSySecretKey1234567890" not in res.routing_rationale


def test_system_instruction_asks_for_a_turn_only_if_all_pages_need_it():
    """The answer is applied to every page, so a mixed scan must not be turned."""
    classifier = GeminiClassifier(api_key="AIzaSyDummyKey123")
    instruction = classifier._build_system_instruction(taxonomy=["Utilities"])

    assert (
        "other than 0 only if every page shown needs the same turn; otherwise output 0"
        in instruction
    )


def test_unsure_suggestion_names_the_folder_as_it_is_spelled_on_disk():
    """Review offers this name, so it must not create a second folder."""
    result = _classify_text(
        json.dumps(
            {
                "document_date": "260901",
                "description": "Notice",
                "target_folder": "finances/ato",
                "confidence": 0.4,
            }
        ),
        taxonomy=["Finances/ATO"],
    )
    assert result.target_folder == "_Review_Needed"
    assert result.suggested_folder == "Finances/ATO"
    assert "suggested 'Finances/ATO'" in result.routing_rationale


# --- replies that cannot be used as they are ---


def _reply(**fields) -> str:
    """Return a complete Gemini reply as JSON text, with *fields* replaced."""
    return json.dumps(
        {
            "document_date": "260901",
            "description": "Bank Statement",
            "target_folder": "Finances/Banking",
            "confidence": 0.95,
            "orientation_correction": 0,
            "document_type": "Statement",
            "summary": "Statement for August",
        }
        | fields
    )


@pytest.mark.parametrize(
    ("text", "finish_reason"),
    [("", "RECITATION"), (_reply()[:60], "MAX_TOKENS"), ("{}", "SAFETY")],
)
def test_reply_without_usable_answer_is_a_failure_with_its_usage(
    minimal_pdf: Path, text: str, finish_reason: str
):
    client = MagicMock()
    client.models.generate_content.return_value = SimpleNamespace(
        text=text,
        prompt_feedback=None,
        candidates=[SimpleNamespace(finish_reason=finish_reason)],
        usage_metadata=SimpleNamespace(
            prompt_token_count=1850, candidates_token_count=120
        ),
    )
    classifier = GeminiClassifier(api_key="dummy", model="gemini-3.5-flash-lite")
    classifier._client = client

    result = classifier.classify_document(minimal_pdf, taxonomy=["Finances/Banking"])

    assert result.classification_failed is True
    assert result.target_folder == "_Review_Needed"
    assert finish_reason in result.summary
    # Google charges for this call too, so its usage must reach the history.
    assert (result.prompt_tokens, result.candidates_tokens) == (1850, 120)
    assert result.estimated_cost_usd > 0
    assert result.gemini_model == "gemini-3.5-flash-lite"


def test_blocked_prompt_names_the_block_reason(minimal_pdf: Path):
    client = MagicMock()
    client.models.generate_content.return_value = SimpleNamespace(
        text=None,
        prompt_feedback=SimpleNamespace(block_reason="PROHIBITED_CONTENT"),
        candidates=None,
        usage_metadata=None,
    )
    classifier = GeminiClassifier(api_key="dummy")
    classifier._client = client

    result = classifier.classify_document(minimal_pdf, taxonomy=["Utilities"])

    assert result.classification_failed is True
    assert "PROHIBITED_CONTENT" in result.summary


@pytest.mark.parametrize("confidence", [95, 55, 1.05, -1, 10**400])
def test_confidence_outside_the_range_keeps_the_other_fields(confidence):
    result = _classify_text(
        _reply(confidence=confidence), taxonomy=["Finances/Banking"]
    )
    assert result.description == "Bank_Statement"
    assert result.document_date == "260901"
    assert result.suggested_folder == "Finances/Banking"
    assert result.confidence == 0.0
    assert result.target_folder == "_Review_Needed"
    assert result.classification_failed is False


def test_infinite_orientation_keeps_the_other_fields():
    result = _classify_text(
        _reply(orientation_correction=float("inf")), taxonomy=["Finances/Banking"]
    )
    assert result.orientation_correction == 0
    assert result.description == "Bank_Statement"
    assert result.document_date == "260901"
    assert result.target_folder == "Finances/Banking"


@pytest.mark.parametrize(
    ("folder", "suggested"),
    [("", ""), ("../x", ""), ("Finances/Banking", "Finances/Banking")],
)
def test_blank_page_goes_to_blank_scans_whatever_folder_is_named(folder, suggested):
    result = _classify_text(
        _reply(document_type="Blank", target_folder=folder),
        taxonomy=["Finances/Banking"],
    )
    assert result.target_folder == "_Review_Needed/Blank_Scans"
    assert result.suggested_folder == suggested


def test_undated_document_is_filed_under_the_current_date():
    classifier = GeminiClassifier(api_key="dummy")
    rules = classifier._build_system_instruction(["Utilities"])
    assert "output 000000" in rules
    # The model does not know the date, and the instruction must stay static.
    assert "today's date" not in rules

    before = sydney_now()
    result = _classify_text(_reply(document_date="000000"))
    assert result.document_date in {
        before.strftime("%y%m%d"),
        sydney_now().strftime("%y%m%d"),
    }


@pytest.mark.parametrize(
    ("on_disk", "answer"),
    [
        ("\u00a0Tax", "\u00a0Tax"),
        ("\u00a0Tax", "Tax"),
        ("Fu\u0308hrerschein", "F\u00fchrerschein"),
        ("F\u00fchrerschein", "Fu\u0308hrerschein"),
    ],
)
def test_folder_is_matched_under_its_name_on_disk(on_disk: str, answer: str):
    result = _classify_text(
        _reply(target_folder=answer), taxonomy=["Utilities", on_disk]
    )
    assert result.target_folder == on_disk
    assert result.suggested_folder == on_disk


def test_exact_folder_name_wins_over_its_look_alike():
    result = _classify_text(
        _reply(target_folder="\u00a0Tax"), taxonomy=["Tax", "\u00a0Tax"]
    )
    assert result.target_folder == "\u00a0Tax"


def test_parallel_scan_does_not_swap_the_instruction(minimal_pdf: Path):
    """Another scan can replace the kept instruction between two reads."""
    classifier = GeminiClassifier(api_key="dummy")
    classifier._client = client = MagicMock()
    client.models.generate_content.return_value = MagicMock(text=_reply())
    own = ((("Finances/Banking",), ()), "own folders")
    other = ((("Old/Folder",), ()), "folders of the other scan")

    with patch.object(
        GeminiClassifier,
        "_static_prompt_cache",
        PropertyMock(side_effect=[own, other, other]),
        create=True,
    ):
        classifier.classify_document(minimal_pdf, taxonomy=["Finances/Banking"])

    config = client.models.generate_content.call_args.kwargs["config"]
    assert config.system_instruction == "own folders"


def test_calibrated_bar_applies_to_every_spelling_of_the_folder(minimal_pdf: Path):
    client = MagicMock()
    client.models.generate_content.return_value = MagicMock(
        text=_reply(target_folder="F\u00fchrerschein", confidence=0.80)
    )
    classifier = GeminiClassifier(api_key="dummy")
    classifier._client = client

    result = classifier.classify_document(
        minimal_pdf,
        taxonomy=["Fu\u0308hrerschein"],
        folder_thresholds={"f\u00fchrerschein": 0.90},
    )

    assert result.target_folder == "_Review_Needed"
    assert result.suggested_folder == "Fu\u0308hrerschein"


# --- the call itself ---


def test_logged_latency_covers_only_the_gemini_call(minimal_pdf: Path, monkeypatch):
    clock = [100.0]

    def prepare(_path):
        clock[0] += 5.0
        return b"%PDF-1.4"

    def generate_content(**_kwargs):
        clock[0] += 1.0
        return MagicMock(text=_reply())

    classifier = GeminiClassifier(api_key="dummy")
    classifier._client = SimpleNamespace(
        models=SimpleNamespace(generate_content=generate_content)
    )
    monkeypatch.setattr(
        "scansort.classification.client.time",
        SimpleNamespace(monotonic=lambda: clock[0]),
    )
    with (
        patch(
            "scansort.classification.client.prepare_pdf_for_classification",
            side_effect=prepare,
        ),
        patch("scansort.classification.client.log_classification_event") as log_event,
    ):
        classifier.classify_document(minimal_pdf, taxonomy=["Finances/Banking"])

    assert log_event.call_args.kwargs["latency_seconds"] == pytest.approx(1.0)


def test_log_names_the_model_that_was_asked_and_hides_the_key(
    minimal_pdf: Path, caplog
):
    key = "a-key-without-the-usual-form"

    def generate_content(**_kwargs):
        # The user picks another model in Settings while the request is running.
        classifier.model = "gemini-3.5-flash-lite"
        return MagicMock(text=_reply(folder_reasoning=f"The page shows {key}."))

    classifier = GeminiClassifier(api_key=key, model="gemini-3.1-flash-lite")
    classifier._client = SimpleNamespace(
        models=SimpleNamespace(generate_content=generate_content)
    )
    with caplog.at_level("DEBUG", logger="scansort"):
        classifier.classify_document(minimal_pdf, taxonomy=["Finances/Banking"])

    assert "using gemini-3.1-flash-lite" in caplog.text
    assert "gemini-3.5-flash-lite" not in caplog.text
    assert "Folder reason: The page shows" in caplog.text
    assert key not in caplog.text


def test_key_with_a_line_break_is_refused_before_it_is_sent(
    minimal_pdf: Path, monkeypatch
):
    """The HTTP library would quote it in an error that redaction cannot match."""
    monkeypatch.setenv("GEMINI_API_KEY", "first-half\nsecond-half")
    with (
        patch("scansort.classification.client.genai.Client") as build,
        pytest.raises(ValueError, match="invalid character") as excinfo,
    ):
        GeminiClassifier().classify_document(minimal_pdf, taxonomy=["Utilities"])
    build.assert_not_called()
    assert "half" not in str(excinfo.value)


def test_failed_client_after_a_key_change_is_built_again():
    classifier = GeminiClassifier()
    with (
        patch("scansort.classification.client.get_api_key") as get_key,
        patch("scansort.classification.client.genai.Client") as build,
    ):
        build.side_effect = lambda **kwargs: SimpleNamespace(key=kwargs["api_key"])
        get_key.return_value = "old"
        assert classifier._get_client().key == "old"

        get_key.return_value = "new"
        build.side_effect = OSError("certificate file is locked")
        with pytest.raises(OSError, match="certificate"):
            classifier._get_client()
        build.side_effect = lambda **kwargs: SimpleNamespace(key=kwargs["api_key"])
        assert classifier._get_client().key == "new"


def test_parallel_scans_after_a_key_change_never_get_the_old_client():
    classifier = GeminiClassifier()
    building = threading.Event()

    def build(**kwargs):
        if kwargs["api_key"] == "new":
            building.set()
            time.sleep(0.1)  # let the second scan ask while the client is built
        return SimpleNamespace(key=kwargs["api_key"])

    with (
        patch("scansort.classification.client.get_api_key") as get_key,
        patch("scansort.classification.client.genai.Client", side_effect=build),
    ):
        get_key.return_value = "old"
        classifier._get_client()
        get_key.return_value = "new"
        first = threading.Thread(target=classifier._get_client)
        first.start()
        assert building.wait(5)
        assert classifier._get_client().key == "new"
        first.join(5)


@pytest.fixture
def gemini_replies(monkeypatch):
    """Answer the real client from a list of HTTP replies; nothing is sent."""
    for name in (
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_GENAI_USE_ENTERPRISE",
        "GOOGLE_GEMINI_BASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    replies: list = []
    requests: list[httpx2.Request] = []

    def handle_request(_transport, request):
        requests.append(request)
        reply = replies[min(len(requests), len(replies)) - 1]
        if isinstance(reply, Exception):
            raise reply
        return httpx2.Response(reply[0], json=reply[1])

    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", handle_request)
    monkeypatch.setattr("tenacity.nap.time.sleep", lambda _seconds: None)
    return SimpleNamespace(replies=replies, requests=requests)


_GOOD_HTTP_REPLY = (
    200,
    {"candidates": [{"content": {"role": "model", "parts": [{"text": _reply()}]}}]},
)


@pytest.mark.parametrize("status", [429, 503])
def test_refused_request_is_sent_again(minimal_pdf: Path, gemini_replies, status: int):
    gemini_replies.replies += [
        (status, {"error": {"code": status, "message": "Try again later"}}),
        _GOOD_HTTP_REPLY,
    ]
    result = GeminiClassifier(api_key="dummy").classify_document(
        minimal_pdf, taxonomy=["Finances/Banking"]
    )
    assert result.target_folder == "Finances/Banking"
    assert len(gemini_replies.requests) == 2


def test_request_carries_no_remark_about_the_routing(minimal_pdf: Path, gemini_replies):
    """The docstring of the reply model is sent as the description of the schema."""
    gemini_replies.replies.append(_GOOD_HTTP_REPLY)
    GeminiClassifier(api_key="dummy").classify_document(
        minimal_pdf, taxonomy=["Finances/Banking"]
    )
    body = json.loads(gemini_replies.requests[0].content)
    assert "review" not in body["generationConfig"]["responseSchema"]["description"]


def test_unanswered_request_ends_and_fails(minimal_pdf: Path, gemini_replies):
    gemini_replies.replies.append(httpx2.ReadTimeout("timed out"))
    result = GeminiClassifier(api_key="dummy").classify_document(
        minimal_pdf, taxonomy=["Finances/Banking"]
    )
    assert result.classification_failed is True
    assert result.target_folder == "_Review_Needed"
    limit = gemini_replies.requests[0].extensions["timeout"]["read"]
    assert limit is not None and 0 < limit <= 600


@pytest.mark.parametrize(
    ("name", "value"),
    [("GOOGLE_GENAI_USE_VERTEXAI", "true"), ("GOOGLE_GENAI_USE_ENTERPRISE", "1")],
)
def test_vertex_environment_does_not_redirect_the_request(
    minimal_pdf: Path, gemini_replies, monkeypatch, name: str, value: str
):
    monkeypatch.setenv(name, value)
    gemini_replies.replies.append(_GOOD_HTTP_REPLY)
    result = GeminiClassifier(api_key="dummy").classify_document(
        minimal_pdf, taxonomy=["Finances/Banking"]
    )
    assert result.target_folder == "Finances/Banking"
    (request,) = gemini_replies.requests
    assert request.url.host == "generativelanguage.googleapis.com"
