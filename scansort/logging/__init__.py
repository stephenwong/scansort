"""Unified logging, audit tracking, and cost accounting package for ScanSort."""

import importlib

_LAZY_EXPORTS: dict[str, str] = {
    "CSV_FIELD_MAPPING": "scansort.logging.audit",
    "CSV_HEADERS": "scansort.logging.audit",
    "AuditLogger": "scansort.logging.audit",
    "sydney_now": "scansort.core.timeutil",
    "ModelPricing": "scansort.logging.cost",
    "calculate_gemini_cost": "scansort.logging.cost",
    "format_token_cost_summary": "scansort.logging.cost",
    "get_model_pricing": "scansort.logging.cost",
    "log_classification_event": "scansort.logging.gemini_logger",
    "configure_file_logging": "scansort.logging.setup",
    "release_log_file": "scansort.logging.setup",
}


def __getattr__(name: str) -> object:
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_path), name)
    globals()[name] = value
    return value


__all__ = list(_LAZY_EXPORTS)
