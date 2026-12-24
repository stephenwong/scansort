"""Unit tests for scansort.platform.secrets module (Secrets Vault)."""

import logging
from unittest.mock import patch

import keyring.errors
import pytest

from scansort.platform.secrets import (
    delete_api_key,
    get_api_key,
    mask_api_key,
    redact_secrets_from_text,
    set_api_key,
)


def test_get_api_key_from_keyring(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with patch("keyring.get_password", return_value="AIzaSyKeyFromKeyring"):
        assert get_api_key() == "AIzaSyKeyFromKeyring"


def test_get_api_key_fallback_to_env(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyKeyFromEnv")
    with patch("keyring.get_password", return_value=None):
        assert get_api_key() == "AIzaSyKeyFromEnv"


def test_get_api_key_returns_none_when_missing(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with patch("keyring.get_password", return_value=None):
        assert get_api_key() is None


def test_get_api_key_strips_whitespace(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with patch("keyring.get_password", return_value="  AIzaSyWhitespaceKey  \n"):
        assert get_api_key() == "AIzaSyWhitespaceKey"


def test_set_api_key_stores_in_keyring():
    with (
        patch("keyring.set_password") as mock_set,
        patch("keyring.get_password", return_value="AIzaSyValidKey123"),
    ):
        set_api_key("AIzaSyValidKey123")
        mock_set.assert_called_once_with(
            "ScanSort", "GeminiApiKey", "AIzaSyValidKey123"
        )


def test_set_api_key_keyring_error_raises_oserror():
    with (
        patch(
            "keyring.set_password",
            side_effect=keyring.errors.KeyringError("Vault locked"),
        ),
        pytest.raises(OSError, match="Failed to store API key in OS credential vault"),
    ):
        set_api_key("AIzaSyValidKey123")


def test_set_api_key_raises_on_empty_or_whitespace():
    with pytest.raises(ValueError, match="API key cannot be empty"):
        set_api_key("")

    with pytest.raises(ValueError, match="API key cannot be empty"):
        set_api_key("   \n\t  ")


def test_delete_api_key_removes_from_keyring():
    with patch("keyring.delete_password") as mock_del:
        delete_api_key()
        mock_del.assert_called_once_with("ScanSort", "GeminiApiKey")


def test_delete_api_key_handles_nonexistent_gracefully():
    with patch(
        "keyring.delete_password", side_effect=keyring.errors.PasswordDeleteError
    ):
        delete_api_key()


def test_mask_api_key():
    assert mask_api_key(None) == "[NOT SET]"
    assert mask_api_key("") == "[NOT SET]"
    assert mask_api_key("short") == "••••••••"
    masked = mask_api_key("AIzaSyB1234567890abcdefXYZ")
    assert masked.startswith("AIza")
    assert masked.endswith("XYZ")
    assert "••••••••" in masked


def test_redact_secrets_from_text():
    raw = "An error occurred with key AIzaSyRealKey456 during call"
    redacted = redact_secrets_from_text(raw, key="AIzaSyRealKey456")
    assert "AIzaSyRealKey456" not in redacted
    assert "[REDACTED_KEY]" in redacted


def test_redact_secrets_empty():
    assert redact_secrets_from_text("") == ""


def test_redact_secrets_regex_fallback():
    dummy_key = "AIzaSy" + "X" * 33
    raw = f"Gemini key {dummy_key} was leaked"
    redacted = redact_secrets_from_text(raw, key=None)
    assert dummy_key not in redacted
    assert "[REDACTED_GEMINI_KEY]" in redacted


def test_delete_api_key_keyring_error(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with patch(
        "keyring.delete_password",
        side_effect=keyring.errors.KeyringError("Keyring locked"),
    ):
        delete_api_key()  # Should not raise exception


def test_redact_secrets_variable_length_regex():
    # Variable length keys (30+ characters after AIza)
    for length in [30, 39, 45, 50]:
        key = "AIza" + "aB9_-" * (length // 5)
        raw = f"Exception using key {key} in request"
        redacted = redact_secrets_from_text(raw, key=None)
        assert key not in redacted
        assert "[REDACTED_GEMINI_KEY]" in redacted


def test_redact_secrets_fallback_to_active_vault_key(monkeypatch):
    active_key = "custom_vault_key_not_matching_regex"
    monkeypatch.setenv("GEMINI_API_KEY", active_key)
    raw = f"Error communicating with {active_key} endpoint"
    # When key=None, it should query get_api_key() and redact the active key
    redacted = redact_secrets_from_text(raw, key=None)
    assert active_key not in redacted
    assert "[REDACTED_KEY]" in redacted


def test_set_api_key_redacts_credential_from_error():
    import keyring.errors

    secret = "AIzaSySuperSecretKey1234567890abcdef"
    with (
        patch(
            "keyring.set_password",
            side_effect=keyring.errors.KeyringError(f"rejected {secret}"),
        ),
        pytest.raises(OSError) as excinfo,
    ):
        set_api_key(secret)
    assert secret not in str(excinfo.value)
    assert "REDACTED" in str(excinfo.value)


def test_redact_secrets_use_vault_false_skips_keyring():
    """F50: notification-path redaction must not perform a blocking vault read."""
    with patch("scansort.platform.secrets.get_api_key") as mock_get:
        out = redact_secrets_from_text("failure for AIza" + "a" * 30, use_vault=False)
    mock_get.assert_not_called()
    assert "[REDACTED" in out


class _VaultError(Exception):
    """Like the ``pywintypes.error`` of a Windows vault: a plain Exception."""


def test_vault_errors_of_any_type_are_handled(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyKeyFromEnv")
    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(
            f"keyring.{name}", lambda *args: (_ for _ in ()).throw(_VaultError("1312"))
        )

    assert get_api_key() == "AIzaSyKeyFromEnv"
    with pytest.raises(OSError, match="Failed to store API key"):
        set_api_key("AIzaSyValidKey123")
    delete_api_key()  # must not raise


def test_get_api_key_names_the_reason_when_the_vault_is_locked(monkeypatch, caplog):
    locked = keyring.errors.KeyringLocked("Failed to unlock the collection!")
    with patch("keyring.get_password", side_effect=locked):
        with caplog.at_level(logging.WARNING):
            assert get_api_key() is None
        assert "Failed to unlock the collection!" in caplog.text

        caplog.clear()
        monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyKeyFromEnv")
        with caplog.at_level(logging.WARNING):
            assert get_api_key() == "AIzaSyKeyFromEnv"
        assert caplog.text == ""


def test_get_api_key_can_leave_out_the_environment(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyKeyFromEnv")
    assert get_api_key(include_env=False) is None
    with patch("keyring.get_password", return_value="AIzaSyKeyFromKeyring"):
        assert get_api_key(include_env=False) == "AIzaSyKeyFromKeyring"


def test_set_api_key_reports_a_keyring_that_stores_nothing():
    with (
        patch("keyring.set_password"),
        patch("keyring.get_password", return_value=None),
        pytest.raises(OSError, match="did not store it"),
    ):
        set_api_key("AIzaSyValidKey123")


@pytest.mark.parametrize(
    "key", ["AIzaSyFirst\nSecondHalf", "AIzaSyFirst SecondHalf", "AIzaSyK\u00e9y"]
)
def test_set_api_key_rejects_characters_that_cannot_be_sent(key):
    with (
        patch("keyring.set_password") as mock_set,
        pytest.raises(ValueError, match="invalid character") as excinfo,
    ):
        set_api_key(f"  {key}\n")
    mock_set.assert_not_called()
    assert key[:11] not in str(excinfo.value)


def test_redact_secrets_finds_a_key_with_a_line_break_in_escaped_form():
    key = "first-half-of-key\nsecond-half-of-key"
    redacted = redact_secrets_from_text(
        f"Illegal header value {key.encode()!r}", key=key
    )
    assert "first-half" not in redacted
    assert "second-half" not in redacted


@pytest.mark.parametrize("key", ["AIza" + "a" * 35, "AQ." + "a" * 50])
def test_redact_secrets_knows_both_key_formats(key):
    redacted = redact_secrets_from_text(f"invalid\\n{key}!", use_vault=False)
    assert redacted == "invalid\\n[REDACTED_GEMINI_KEY]!"


@pytest.mark.parametrize("length", [9, 12, 15])
def test_mask_api_key_shows_nothing_of_a_short_value(length):
    assert mask_api_key("abcdefghijklmnop"[:length]) == "••••••••"


def test_mask_api_key_shows_the_ends_of_a_usual_key():
    assert mask_api_key("AIza" + "x" * 31 + "WXYZ") == "AIza••••••••WXYZ"
