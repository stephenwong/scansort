"""Configuration management for ScanSort."""

import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from scansort.core.constants import (
    CONFIG_FILENAME,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_MAX_FOLDER_DEPTH,
    DEFAULT_OCR_LANGUAGE,
    MIRROR_HISTORY_CSV_NAME,
    REVIEW_NEEDED_DIR,
    SUPPORTED_GEMINI_MODELS,
)
from scansort.core.fs import atomic_write, relative_folder_is_safe

logger = logging.getLogger(__name__)

_OCR_LANGUAGE_RE = re.compile(r"^[a-z0-9_]+(\+[a-z0-9_]+)*$")

_COINIT_APARTMENTTHREADED = 0x2
# Ask only where the folder is: an offline folder must not change the answer.
_KF_FLAG_DONT_VERIFY = 0x4000


def normalize_ocr_language(value: Any) -> str:
    """Return a validated Tesseract language code, defaulting when empty.

    A static membership whitelist is unsafe because the set of valid codes is
    install-dependent (tessdata), so only the syntactic shape is enforced here.
    """
    if value is None or not str(value).strip():
        return DEFAULT_OCR_LANGUAGE
    clean = str(value).strip()
    if not _OCR_LANGUAGE_RE.match(clean):
        raise ValueError(
            "ocr_language must be a Tesseract code like 'eng' or 'eng+deu', "
            f"got '{clean}'"
        )
    return clean


def get_default_app_dir() -> Path:
    """Return the platform-appropriate application data directory."""
    if sys.platform == "win32":
        app_data = os.environ.get("APPDATA")
        if app_data:
            return Path(app_data) / "ScanSort"
        return Path.home() / "AppData" / "Roaming" / "ScanSort"
    return Path.home() / ".config" / "scansort"


def get_default_config_path() -> Path:
    """Return the default configuration file path."""
    return get_default_app_dir() / CONFIG_FILENAME


def _default_watch_folder() -> Path:
    return Path.home() / "Scans" / "Inbox"


def _windows_documents_folder() -> Path | None:
    """Return the Documents folder Windows reports, or None when it cannot tell.

    OneDrive folder backup, a policy, or the user may have moved it away from
    the home directory.
    """
    import ctypes
    import uuid

    documents_id = uuid.UUID("{FDD39AD0-238F-46AF-ADB4-6C85480369C7}")
    guid = (ctypes.c_ubyte * 16).from_buffer_copy(documents_id.bytes_le)
    found = ctypes.c_wchar_p()
    try:
        ole32 = ctypes.windll.ole32
        com_started = ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED) >= 0
        try:
            failed = ctypes.windll.shell32.SHGetKnownFolderPath(
                ctypes.byref(guid), _KF_FLAG_DONT_VERIFY, None, ctypes.byref(found)
            )
            folder = Path(found.value) if not failed and found.value else None
            ole32.CoTaskMemFree(found)
        finally:
            if com_started:
                ole32.CoUninitialize()
    except AttributeError, OSError:
        return None
    return folder


def _default_documents_root() -> Path:
    folder = _windows_documents_folder() if sys.platform == "win32" else None
    return folder or Path.home() / "Documents"


def resolve_folder(path: Path) -> Path:
    """Resolve *path*; a folder on an unreachable share is only made absolute."""
    try:
        return path.resolve()
    except OSError:
        return Path(os.path.abspath(path))


def expand_folder(value: Any) -> Path:
    """Expand environment variables and ``~`` in a folder setting."""
    return Path(os.path.expanduser(os.path.expandvars(str(value).strip())))


def absolute_folder(value: Any) -> Path:
    """Return the expanded folder; raise ``ValueError`` unless it is a full path."""
    folder = expand_folder(value)
    if not folder.is_absolute():
        raise ValueError(f"folder must be a full path, got '{value}'")
    return folder


def _path_has_file_ancestor(path: Path) -> bool:
    """Return True when the path itself or any existing ancestor is a regular file."""
    current = path
    while current != current.parent and not current.exists():
        current = current.parent
    return current.is_file()


class AppConfig(BaseModel):
    """Application configuration settings."""

    # An API key typed into the wrong field must not be quoted in an error message.
    model_config = ConfigDict(validate_assignment=True, hide_input_in_errors=True)

    watch_folder: Path = Field(default_factory=_default_watch_folder)
    documents_root: Path = Field(default_factory=_default_documents_root)
    fallback_folder: str = REVIEW_NEEDED_DIR
    gemini_model: str = DEFAULT_GEMINI_MODEL
    start_on_boot: bool = True
    max_folder_depth: int = Field(default=DEFAULT_MAX_FOLDER_DEPTH, ge=1, le=10)
    dry_run: bool = False
    mirror_log_to_documents: bool = False
    auto_update: bool = True
    update_check_interval_days: int = Field(default=0, ge=0, le=60)
    ocr_enabled: bool = False
    ocr_language: str = DEFAULT_OCR_LANGUAGE
    rag_memory_enabled: bool = True

    @field_validator("watch_folder", "documents_root", mode="before")
    @classmethod
    def validate_folder(cls, v: Any) -> Path:
        return absolute_folder(v)

    @field_validator("ocr_language", mode="before")
    @classmethod
    def validate_ocr_language(cls, v: Any) -> str:
        return normalize_ocr_language(v)

    @property
    def mirror_csv_path(self) -> Path | None:
        """Return the path to the mirror history CSV in Documents, or None if disabled."""
        if self.mirror_log_to_documents:
            return self.documents_root / MIRROR_HISTORY_CSV_NAME
        return None

    @field_validator("gemini_model", mode="before")
    @classmethod
    def validate_gemini_model(cls, v: Any) -> str:
        if v is None or not str(v).strip():
            return DEFAULT_GEMINI_MODEL
        clean = str(v).strip()
        if clean not in SUPPORTED_GEMINI_MODELS:
            raise ValueError(
                f"gemini_model must be one of {SUPPORTED_GEMINI_MODELS}, got '{clean}'"
            )
        return clean

    @field_validator("fallback_folder")
    @classmethod
    def validate_fallback_folder(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("fallback_folder cannot be empty")
        clean = v.strip()
        if not relative_folder_is_safe(clean):
            raise ValueError(
                "fallback_folder cannot contain absolute paths or '..' traversal segments"
            )
        return clean.strip("/\\")

    @model_validator(mode="after")
    def validate_distinct_roots(self) -> "AppConfig":
        watch_resolved = resolve_folder(self.watch_folder)
        docs_resolved = resolve_folder(self.documents_root)

        # Containment in either direction can create ingestion feedback loops.
        if (
            watch_resolved == docs_resolved
            or watch_resolved.is_relative_to(docs_resolved)
            or docs_resolved.is_relative_to(watch_resolved)
        ):
            raise ValueError(
                "watch_folder and documents_root cannot be the same directory "
                "or contain each other"
            )
        if _path_has_file_ancestor(self.watch_folder):
            raise ValueError(
                "watch_folder cannot be a regular file or located under one"
            )
        if _path_has_file_ancestor(self.documents_root):
            raise ValueError(
                "documents_root cannot be a regular file or located under one"
            )
        return self

    def ensure_directories(self) -> None:
        """Create watch folder, documents root, and fallback folder if they do not exist."""
        self.watch_folder.mkdir(parents=True, exist_ok=True)
        self.documents_root.mkdir(parents=True, exist_ok=True)
        (self.documents_root / self.fallback_folder).mkdir(parents=True, exist_ok=True)


def _format_validation_errors(error: ValidationError) -> str:
    """Summarize pydantic validation errors as a field list or validator messages."""
    invalid_fields = sorted(
        {str(err.get("loc", ())[0]) for err in error.errors() if err.get("loc")}
    )
    if invalid_fields:
        return ", ".join(invalid_fields)
    # Model-level (mode="after") validators have no loc, but their message names
    # the offending fields.
    return (
        "; ".join(str(err.get("msg", "invalid value")) for err in error.errors())
        or "invalid values"
    )


def _defaults_for_unusable_file(path: Path, reason: str, strict: bool) -> AppConfig:
    """Return the defaults for a damaged config file, or raise when *strict*."""
    if strict:
        raise ValueError(
            f"Config file {path} {reason}. Fix or delete the file before continuing."
        )
    logger.warning("Config file at %s %s. Using defaults.", path, reason)
    return AppConfig()


def load_config(
    config_path: Path | None = None,
    *,
    strict: bool = False,
    overrides: dict[str, Any] | None = None,
) -> AppConfig:
    """Load configuration from a JSON file, returning defaults if file doesn't exist.

    An existing file that is unreadable or structurally invalid (undecodable,
    not JSON, non-dict) falls back to defaults, unless ``strict`` is set. A file
    that parses but contains semantically invalid settings always raises
    ``ValueError`` naming the offending fields so callers can fail fast instead
    of silently discarding valid user settings.

    Args:
        config_path: Optional custom path to config.json.
        strict: Raise for a damaged file as well. Callers that save the result
            need this, or the defaults replace the user's settings. They report
            the error themselves, so it is not logged here.
        overrides: Settings that replace the stored values before validation, so
            that an invalid stored value can be corrected.

    Raises:
        ValueError: If the settings fail model validation or, with ``strict``,
            if the file cannot be read or parsed. The error blames the file,
            unless one of the *overrides* is invalid.
    """
    path = config_path or get_default_config_path()
    if not path.exists():
        if path.is_symlink():
            return _defaults_for_unusable_file(
                path, "is a link to a missing file", strict
            )
        logger.info("Config file not found at %s, using defaults.", path)
        return AppConfig(**(overrides or {}))

    try:
        content = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as e:
        return _defaults_for_unusable_file(path, f"cannot be read ({e})", strict)

    try:
        data = json.loads(content)
    except (json.JSONDecodeError, TypeError) as e:
        return _defaults_for_unusable_file(path, f"is not valid JSON ({e})", strict)
    if not isinstance(data, dict):
        return _defaults_for_unusable_file(path, "is not a JSON object", strict)

    clean_data = {k: v for k, v in data.items() if v is not None}
    clean_data.update(overrides or {})
    unknown_keys = sorted(set(clean_data) - set(AppConfig.model_fields))
    if unknown_keys:
        logger.warning(
            "Ignoring unknown config keys in %s: %s", path, ", ".join(unknown_keys)
        )
    try:
        return AppConfig(**clean_data)
    except ValidationError as e:
        # The check of the two folders against each other names no field.
        folders = ("watch_folder", "documents_root")
        invalid_fields = {
            field for error in e.errors() for field in error["loc"][:1] or folders
        }
        if invalid_fields.intersection(overrides or ()):
            raise
        details = _format_validation_errors(e)
        if not strict:
            logger.error("Config file %s has invalid settings: %s", path, details)
        raise ValueError(
            f"Config file {path} contains invalid settings ({details}). "
            "Fix or delete the file before continuing."
        ) from e


def save_config(config: AppConfig, config_path: Path | None = None) -> None:
    """Serialize configuration to a JSON file (strictly excluding secrets)."""
    path = config_path or get_default_config_path()
    atomic_write(
        path.resolve() if path.is_symlink() else path,
        json.dumps(config.model_dump(mode="json"), indent=2),
    )
    logger.info("Configuration saved to %s", path)
