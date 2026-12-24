"""Platform and operating system integration (Windows Registry, toasts, credentials, locks, console)."""

import importlib

# At once, because the submodule of the same name would hide a lazy export.
from scansort.platform.instance_guard import instance_guard

_LAZY_EXPORTS: dict[str, str] = {
    "disable_autorun": "scansort.platform.autorun",
    "enable_autorun": "scansort.platform.autorun",
    "is_autorun_enabled": "scansort.platform.autorun",
    "renew_integrations": "scansort.platform.autorun",
    "disable_context_menu": "scansort.platform.context_menu",
    "enable_context_menu": "scansort.platform.context_menu",
    "is_context_menu_enabled": "scansort.platform.context_menu",
    "disable_ocr_menu": "scansort.platform.context_menu",
    "enable_ocr_menu": "scansort.platform.context_menu",
    "is_ocr_menu_enabled": "scansort.platform.context_menu",
    "attach_parent_console": "scansort.platform.console",
    "detach_parent_console": "scansort.platform.console",
    "delete_api_key": "scansort.platform.secrets",
    "get_api_key": "scansort.platform.secrets",
    "mask_api_key": "scansort.platform.secrets",
    "redact_secrets_from_text": "scansort.platform.secrets",
    "set_api_key": "scansort.platform.secrets",
    "show_toast": "scansort.platform.toasts",
    "file_filed_message": "scansort.platform.notifications",
    "filing_failed_message": "scansort.platform.notifications",
    "notify_file_filed": "scansort.platform.notifications",
    "notify_filing_failed": "scansort.platform.notifications",
    "notify_scan_stranded": "scansort.platform.notifications",
    "scan_stranded_message": "scansort.platform.notifications",
}


def __getattr__(name: str) -> object:
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_path), name)
    globals()[name] = value
    return value


__all__ = ["instance_guard", *_LAZY_EXPORTS]
