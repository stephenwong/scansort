"""Secrets Vault for ScanSort using OS-level encrypted storage (Windows Credential Manager / keyring)."""

import logging
import os
import re

import keyring
import keyring.errors

logger = logging.getLogger(__name__)

SERVICE_NAME: str = "ScanSort"
KEY_NAME: str = "GeminiApiKey"

# Regex pattern matching Google / Gemini API keys: the older ones start with AIza, the
# ones created since May 2026 with AQ. (their length is not documented). No word
# boundary: in an escaped text the key can follow the "n" of a line break.
_GEMINI_KEY_REGEX: re.Pattern = re.compile(
    r"AIza[0-9A-Za-z_-]{30,}|AQ\.[0-9A-Za-z_-]{20,}"
)


def get_api_key(*, include_env: bool = True) -> str | None:
    """Retrieve the Gemini API key from keyring, falling back to GEMINI_API_KEY environment variable.

    Args:
        include_env: Pass False to learn only what the vault itself holds.

    Returns:
        The stripped API key string if found, otherwise None.
    """
    vault_error: Exception | None = None
    try:
        key = keyring.get_password(SERVICE_NAME, KEY_NAME)
        if key and key.strip():
            return key.strip()
    except Exception as e:  # noqa: BLE001 - each keyring backend raises its own types
        vault_error = e

    if include_env:
        env_key = os.environ.get("GEMINI_API_KEY")
        if env_key and env_key.strip():
            return env_key.strip()

    if vault_error is not None:
        logger.warning("Could not read the API key from the vault: %s", vault_error)
    return None


def validate_api_key(key: str) -> None:
    """Reject a key that cannot be sent, because errors would quote it readably.

    Raises:
        ValueError: Unless *key* consists of printable ASCII without spaces.
    """
    if not (key.isascii() and key.isprintable()) or " " in key:
        raise ValueError(
            "The API key contains a space, a line break or another invalid character."
        )


def set_api_key(key: str) -> None:
    """Store the Gemini API key securely in the OS credential vault.

    Args:
        key: The non-empty API key string.

    Raises:
        ValueError: If key is empty or contains spaces or line breaks.
        OSError: If storing the key in the OS credential vault fails.
    """
    if not key or not key.strip():
        raise ValueError("API key cannot be empty.")

    cleaned_key = key.strip()
    validate_api_key(cleaned_key)
    try:
        keyring.set_password(SERVICE_NAME, KEY_NAME, cleaned_key)
        # A keyring that is switched off accepts the key without storing it.
        if keyring.get_password(SERVICE_NAME, KEY_NAME) != cleaned_key:
            raise OSError("the active keyring backend did not store it")
    except Exception as e:  # each keyring backend raises its own types
        safe_error = redact_secrets_from_text(str(e), cleaned_key)
        logger.error("Failed to store API key in OS credential vault: %s", safe_error)
        raise OSError(
            f"Failed to store API key in OS credential vault: {safe_error}"
        ) from e


def delete_api_key() -> None:
    """Remove the stored Gemini API key from the OS credential vault."""
    try:
        keyring.delete_password(SERVICE_NAME, KEY_NAME)
    except keyring.errors.PasswordDeleteError:
        logger.debug("Password was already absent from vault.")
    except Exception as e:  # noqa: BLE001 - each keyring backend raises its own types
        logger.warning("Could not delete password from keyring: %s", e)


def mask_api_key(key: str | None) -> str:
    """Mask an API key for safe UI display and terminal logging.

    Example:
        'AIzaSyD-1234567890abcdef7890' -> 'AIza••••••••7890'

    Args:
        key: The key string to mask.

    Returns:
        Masked representation of the key.
    """
    if not key or not key.strip():
        return "[NOT SET]"

    cleaned = key.strip()
    if len(cleaned) < 16:  # too short to show eight characters of it
        return "••••••••"

    prefix = cleaned[:4]
    suffix = cleaned[-4:]
    return f"{prefix}••••••••{suffix}"


def redact_secrets_from_text(
    text: str, key: str | None = None, *, use_vault: bool = True
) -> str:
    """Sanitize logs, console messages, or exceptions by redacting any occurrences of the API key.

    Args:
        text: The message or stack trace to redact.
        key: Optional known active key to redact explicitly.
        use_vault: When True and *key* is None, query the OS vault for the active
            key. Pass False on latency-sensitive paths (e.g. toast builds) to
            avoid a blocking credential-manager IPC; the regex for ``AIza…``
            and ``AQ.…`` keys still catches pattern-shaped keys.

    Returns:
        Redacted text with keys replaced by redaction placeholders.
    """
    if not text:
        return ""

    redacted = text

    # Redact explicit key or fallback to vault/env key
    if key is not None:
        active_key = key
    elif use_vault:
        active_key = get_api_key()
    else:
        active_key = None
    if active_key and active_key.strip():
        plain = active_key.strip()
        # The HTTP library quotes a key with a line break in its escaped form.
        escaped = plain.encode("unicode_escape").decode("ascii")
        for form in (plain, escaped):
            redacted = redacted.replace(form, "[REDACTED_KEY]")

    # Redact any string matching Gemini API key pattern
    redacted = _GEMINI_KEY_REGEX.sub("[REDACTED_GEMINI_KEY]", redacted)

    return redacted
