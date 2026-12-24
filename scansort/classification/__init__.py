"""Document classification, Gemini multimodal API client, taxonomy mapping, and hints."""

import importlib

_LAZY_EXPORTS: dict[str, str] = {
    "GeminiClassifier": "scansort.classification.client",
    "DocumentClassification": "scansort.classification.models",
    "GeminiClassificationResponse": "scansort.classification.models",
    "sanitize_date": "scansort.classification.models",
    "sanitize_description": "scansort.classification.models",
    "FolderMapper": "scansort.classification.taxonomy",
    "format_taxonomy_for_prompt": "scansort.classification.taxonomy",
    "scan_documents_folders": "scansort.classification.taxonomy",
    "DEFAULT_IGNORED_FOLDERS": "scansort.classification.taxonomy",
    "load_folder_hints": "scansort.classification.hints",
    "save_folder_hints": "scansort.classification.hints",
    "add_folder_hint": "scansort.classification.hints",
    "normalize_folder_key": "scansort.classification.hints",
    "get_default_hints_path": "scansort.classification.hints",
    "MemoryExample": "scansort.classification.memory",
    "MemoryStore": "scansort.classification.memory",
    "build_retrieval_query": "scansort.classification.memory",
    "compute_folder_thresholds": "scansort.classification.memory",
    "format_examples_for_prompt": "scansort.classification.memory",
    "memory_db_path_for": "scansort.classification.memory",
    "memory_lock_path_for": "scansort.classification.memory",
    "memory_summary": "scansort.classification.memory",
    "propose_hint_keywords": "scansort.classification.memory",
    "rebuild_memory": "scansort.classification.memory",
    "DoctorFinding": "scansort.classification.doctor",
    "DoctorReport": "scansort.classification.doctor",
    "run_doctor": "scansort.classification.doctor",
    "render_doctor_report": "scansort.classification.doctor",
    "apply_doctor_action": "scansort.classification.doctor",
}


def __getattr__(name: str) -> object:
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_path), name)
    globals()[name] = value
    return value


__all__ = list(_LAZY_EXPORTS)
