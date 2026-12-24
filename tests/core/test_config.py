"""Unit tests for scansort.core.config module."""

import ctypes
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from scansort.core import config as config_module
from scansort.core.config import (
    AppConfig,
    get_default_app_dir,
    get_default_config_path,
    load_config,
    save_config,
)
from scansort.core.constants import DEFAULT_GEMINI_MODEL, DEFAULT_OCR_LANGUAGE

# The shared fixtures replace this function in every test, so keep the original.
_REAL_WINDOWS_DOCUMENTS_FOLDER = config_module._windows_documents_folder


def test_default_config():
    cfg = AppConfig()
    assert cfg.gemini_model == DEFAULT_GEMINI_MODEL
    assert cfg.fallback_folder == "_Review_Needed"
    assert cfg.start_on_boot is True
    assert cfg.max_folder_depth == 3
    assert cfg.dry_run is False
    assert cfg.mirror_log_to_documents is False
    assert cfg.watch_folder is not None
    assert cfg.documents_root is not None


def test_readme_names_the_default_folder_depth():
    readme = Path(__file__).parents[2] / "README.md"
    lines = readme.read_text(encoding="utf-8").splitlines()
    (row,) = (line for line in lines if "`--max-depth` |" in line)
    assert row.split("|")[-2].strip() == str(AppConfig().max_folder_depth)


def test_save_and_load_config(tmp_path: Path):
    cfg_file = tmp_path / "config.json"
    custom_watch = tmp_path / "IncomingScans"
    custom_docs = tmp_path / "MyDocs"

    original_cfg = AppConfig(
        watch_folder=custom_watch,
        documents_root=custom_docs,
        gemini_model="gemini-3.5-flash-lite",
        fallback_folder="Unsorted",
        start_on_boot=False,
        max_folder_depth=5,
        dry_run=True,
        mirror_log_to_documents=True,
    )

    save_config(original_cfg, cfg_file)
    assert cfg_file.exists()

    loaded_cfg = load_config(cfg_file)
    assert loaded_cfg.watch_folder == custom_watch.resolve()
    assert loaded_cfg.documents_root == custom_docs.resolve()
    assert loaded_cfg.gemini_model == "gemini-3.5-flash-lite"
    assert loaded_cfg.fallback_folder == "Unsorted"
    assert loaded_cfg.start_on_boot is False
    assert loaded_cfg.max_folder_depth == 5
    assert loaded_cfg.dry_run is True
    assert loaded_cfg.mirror_log_to_documents is True


def test_config_never_serializes_api_keys(tmp_path: Path):
    cfg_file = tmp_path / "config.json"
    cfg = AppConfig()
    save_config(cfg, cfg_file)

    content = cfg_file.read_text(encoding="utf-8")
    assert "api_key" not in content
    assert "gemini_api_key" not in content
    assert "AIza" not in content


def test_ensure_directories_creates_missing(tmp_path: Path):
    watch_dir = tmp_path / "drop"
    docs_dir = tmp_path / "docs"

    assert not watch_dir.exists()
    assert not docs_dir.exists()

    cfg = AppConfig(watch_folder=watch_dir, documents_root=docs_dir)
    cfg.ensure_directories()

    assert watch_dir.is_dir()
    assert docs_dir.is_dir()
    assert (docs_dir / "_Review_Needed").is_dir()


def test_load_nonexistent_config_returns_default(tmp_path: Path):
    missing_file = tmp_path / "does_not_exist.json"
    cfg = load_config(missing_file)
    assert cfg.gemini_model == DEFAULT_GEMINI_MODEL
    assert cfg.fallback_folder == "_Review_Needed"
    assert cfg.start_on_boot is True


def test_get_default_config_path():
    path = get_default_config_path()
    assert path.name == "config.json"
    assert "ScanSort" in str(path) or "scansort" in str(path)


def test_get_default_app_dir_windows(monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setenv("APPDATA", "C:\\Users\\Test\\AppData\\Roaming")

    app_dir = get_default_app_dir()
    assert "ScanSort" in str(app_dir)
    assert "AppData" in str(app_dir)


def test_load_config_corrupt_json_fallback(tmp_path: Path):
    corrupt_file = tmp_path / "corrupt_config.json"
    corrupt_file.write_text("{invalid json", encoding="utf-8")
    cfg = load_config(corrupt_file)
    assert isinstance(cfg, AppConfig)
    assert cfg.gemini_model == DEFAULT_GEMINI_MODEL


def test_load_config_non_utf8_falls_back_to_defaults(tmp_path: Path):
    """A config saved with non-UTF-8 bytes (e.g. Notepad UTF-16) must not crash."""
    undecodable = tmp_path / "undecodable_config.json"
    undecodable.write_bytes(b'{"watch_folder": "\xff\xfe bad"}')
    cfg = load_config(undecodable)
    assert isinstance(cfg, AppConfig)
    assert cfg.gemini_model == DEFAULT_GEMINI_MODEL


def test_config_gemini_model_validation():
    assert AppConfig(gemini_model="").gemini_model == DEFAULT_GEMINI_MODEL
    assert AppConfig(gemini_model="   ").gemini_model == DEFAULT_GEMINI_MODEL
    assert AppConfig(gemini_model=None).gemini_model == DEFAULT_GEMINI_MODEL
    assert (
        AppConfig(gemini_model="gemini-3.5-flash-lite").gemini_model
        == "gemini-3.5-flash-lite"
    )
    with pytest.raises(ValueError, match="gemini_model must be one of"):
        AppConfig(gemini_model="gemini-3.1-flash-lite-001")

    with pytest.raises(ValueError, match="gemini_model must be one of"):
        AppConfig(gemini_model="gemini-2.5-flash")

    with pytest.raises(ValueError, match="gemini_model must be one of"):
        AppConfig(gemini_model="unsupported-model")


def test_config_ocr_language_validation():
    assert AppConfig(ocr_language="").ocr_language == DEFAULT_OCR_LANGUAGE
    assert AppConfig(ocr_language="   ").ocr_language == DEFAULT_OCR_LANGUAGE
    assert AppConfig(ocr_language=None).ocr_language == DEFAULT_OCR_LANGUAGE
    assert AppConfig(ocr_language="eng").ocr_language == "eng"
    assert AppConfig(ocr_language=" eng+deu ").ocr_language == "eng+deu"

    with pytest.raises(ValueError, match="ocr_language must be a Tesseract code"):
        AppConfig(ocr_language="xx_YY!")

    with pytest.raises(ValueError, match="ocr_language must be a Tesseract code"):
        AppConfig(ocr_language="../evil")


def test_fallback_folder_validation():
    with pytest.raises(ValueError, match="fallback_folder cannot contain absolute"):
        AppConfig(fallback_folder="/absolute/path")

    with pytest.raises(ValueError, match="fallback_folder cannot contain absolute"):
        AppConfig(fallback_folder="../../escaped")

    with pytest.raises(ValueError, match="fallback_folder cannot be empty"):
        AppConfig(fallback_folder="   ")


def test_load_config_type_error_handling(tmp_path: Path):
    null_file = tmp_path / "null_config.json"
    null_file.write_text("null", encoding="utf-8")
    cfg = load_config(null_file)
    assert isinstance(cfg, AppConfig)

    list_file = tmp_path / "list_config.json"
    list_file.write_text("[]", encoding="utf-8")
    cfg = load_config(list_file)
    assert isinstance(cfg, AppConfig)

    bad_field_file = tmp_path / "bad_field.json"
    bad_field_file.write_text(
        '{"watch_folder": null, "documents_root": null}', encoding="utf-8"
    )
    cfg = load_config(bad_field_file)
    assert isinstance(cfg, AppConfig)


def test_fallback_folder_windows_drive_traversal_rejected():
    with pytest.raises(ValueError, match="cannot contain absolute paths"):
        AppConfig(fallback_folder="C:\\escaped")

    with pytest.raises(ValueError, match="cannot contain absolute paths"):
        AppConfig(fallback_folder="D:/Review")


def test_fallback_folder_trailing_slash_trimmed():
    cfg = AppConfig(fallback_folder="_Review_Needed/")
    assert cfg.fallback_folder == "_Review_Needed"

    cfg2 = AppConfig(fallback_folder="_Review_Needed\\")
    assert cfg2.fallback_folder == "_Review_Needed"


def test_config_rejects_identical_watch_and_docs_root(tmp_path: Path):
    folder = tmp_path / "SharedFolder"
    with pytest.raises(ValueError, match="cannot be the same directory"):
        AppConfig(watch_folder=folder, documents_root=folder)


def test_config_max_folder_depth_bounds():
    with pytest.raises(ValueError):
        AppConfig(max_folder_depth=0)

    with pytest.raises(ValueError):
        AppConfig(max_folder_depth=-1)

    with pytest.raises(ValueError):
        AppConfig(max_folder_depth=11)

    assert AppConfig(max_folder_depth=1).max_folder_depth == 1
    assert AppConfig(max_folder_depth=10).max_folder_depth == 10


def test_load_config_utf8_bom(tmp_path: Path):
    cfg_file = tmp_path / "config_bom.json"
    content = '{\n  "fallback_folder": "_BOM_Review"\n}'
    cfg_file.write_bytes(b"\xef\xbb\xbf" + content.encode("utf-8"))
    cfg = load_config(cfg_file)
    assert cfg.fallback_folder == "_BOM_Review"


def test_config_rejects_regular_file(tmp_path: Path):
    dummy_file = tmp_path / "file.txt"
    dummy_file.write_text("not a directory")

    with pytest.raises(ValueError, match="watch_folder cannot be a regular file"):
        AppConfig(watch_folder=dummy_file, documents_root=tmp_path / "docs")

    with pytest.raises(ValueError, match="documents_root cannot be a regular file"):
        AppConfig(watch_folder=tmp_path / "watch", documents_root=dummy_file)


def test_config_rejects_path_under_regular_file(tmp_path: Path):
    blocker = tmp_path / "blocker.txt"
    blocker.write_text("a file, not a directory")
    broken_path = blocker / "Inbox"

    with pytest.raises(ValueError, match="watch_folder cannot be a regular file"):
        AppConfig(watch_folder=broken_path, documents_root=tmp_path / "docs")

    with pytest.raises(ValueError, match="documents_root cannot be a regular file"):
        AppConfig(watch_folder=tmp_path / "watch", documents_root=broken_path)


def test_config_rejects_nested_watch_folder(tmp_path: Path):
    docs_root = tmp_path / "Documents"
    nested_watch = docs_root / "Scans" / "Inbox"

    with pytest.raises(ValueError, match="cannot be the same directory or contain"):
        AppConfig(watch_folder=nested_watch, documents_root=docs_root)

    # And containment in the opposite direction is rejected too.
    with pytest.raises(ValueError, match="cannot be the same directory or contain"):
        AppConfig(watch_folder=docs_root, documents_root=nested_watch)


def test_load_config_semantic_invalid_raises(tmp_path: Path, caplog):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "documents_root": str(tmp_path / "Docs"),
                "watch_folder": str(tmp_path / "Inbox"),
                "max_folder_depth": 99,
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="max_folder_depth"):
        load_config(cfg_file, strict=True)
    # Strict callers report the error themselves; others may only skip a value.
    assert "max_folder_depth" not in caplog.text
    with pytest.raises(ValueError, match="max_folder_depth"):
        load_config(cfg_file)
    assert "max_folder_depth" in caplog.text

    # Unreadable / undecodable files still fall back to defaults.
    cfg_file.write_text("{broken", encoding="utf-8")
    assert isinstance(load_config(cfg_file), AppConfig)


def test_config_assignment_validation(tmp_path: Path):
    cfg = AppConfig(watch_folder=tmp_path / "watch", documents_root=tmp_path / "docs")

    # Assignment validation should catch invalid values
    with pytest.raises(ValueError):
        cfg.max_folder_depth = 99


def test_config_auto_update_defaults():
    cfg = AppConfig()
    assert cfg.auto_update is True
    assert cfg.update_check_interval_days == 0


def test_config_update_interval_bounds():
    with pytest.raises(ValueError):
        AppConfig(update_check_interval_days=-1)
    with pytest.raises(ValueError):
        AppConfig(update_check_interval_days=61)
    assert AppConfig(update_check_interval_days=0).update_check_interval_days == 0
    assert AppConfig(update_check_interval_days=30).update_check_interval_days == 30
    assert AppConfig(auto_update=False).auto_update is False


def test_config_auto_update_fields_round_trip(tmp_path: Path):
    cfg_file = tmp_path / "config.json"
    watch_dir = tmp_path / "watch"
    docs_dir = tmp_path / "docs"
    original = AppConfig(
        watch_folder=watch_dir,
        documents_root=docs_dir,
        auto_update=False,
        update_check_interval_days=7,
    )
    save_config(original, cfg_file)
    loaded = load_config(cfg_file)
    assert loaded.auto_update is False
    assert loaded.update_check_interval_days == 7


def test_load_config_rejects_invalid_update_interval(tmp_path: Path):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "watch_folder": str(tmp_path / "Watch"),
                "documents_root": str(tmp_path / "Docs"),
                "update_check_interval_days": -1,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="update_check_interval_days"):
        load_config(cfg_file)


def test_config_backward_compatible_without_update_fields(tmp_path: Path):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "watch_folder": str(tmp_path / "Watch"),
                "documents_root": str(tmp_path / "Docs"),
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.auto_update is True
    assert cfg.update_check_interval_days == 0


def test_version_single_source_of_truth():
    import scansort
    import scansort.core

    assert scansort.__version__ is not None
    assert scansort.core.__version__ == scansort.__version__


def test_load_config_warns_on_unknown_keys(tmp_path, caplog):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({"watch_fodler": str(tmp_path / "W")}), encoding="utf-8"
    )
    with caplog.at_level(logging.WARNING):
        load_config(cfg_file)
    assert "watch_fodler" in caplog.text


def test_load_config_model_validator_error_names_fields(tmp_path):
    same = str(tmp_path / "Docs")
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({"watch_folder": same, "documents_root": same}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match=r"watch_folder.*documents_root"):
        load_config(cfg_file)


def test_tests_run_in_a_temporary_home(tmp_path_factory):
    base = tmp_path_factory.getbasetemp()
    assert get_default_app_dir().is_relative_to(base)
    assert AppConfig().documents_root.is_relative_to(base)
    assert AppConfig().watch_folder.is_relative_to(base)


def _report_documents_folder(monkeypatch, folder: Path | None, *, result: int = 0):
    """Simulate Windows, whose shell reports *folder* as the Documents folder."""

    def get_known_folder_path(folder_id, flags, token, out_ref):
        # FOLDERID_Documents as Windows stores it, and KF_FLAG_DONT_VERIFY.
        assert bytes(folder_id._obj).hex() == "d09ad3fd8f23af46adb46c85480369c7"
        assert flags == 0x4000
        out_ref._obj.value = str(folder) if folder else None
        return result

    ole32 = SimpleNamespace(
        CoInitializeEx=lambda *args: 0,
        CoUninitialize=lambda: None,
        CoTaskMemFree=lambda pointer: None,
    )
    shell32 = SimpleNamespace(SHGetKnownFolderPath=get_known_folder_path)
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(
        ctypes, "windll", SimpleNamespace(ole32=ole32, shell32=shell32), raising=False
    )
    monkeypatch.setattr(
        config_module, "_windows_documents_folder", _REAL_WINDOWS_DOCUMENTS_FOLDER
    )


def test_default_documents_root_follows_the_windows_setting(
    tmp_path: Path, monkeypatch
):
    onedrive = tmp_path / "OneDrive" / "Documents"
    _report_documents_folder(monkeypatch, onedrive)
    assert AppConfig().documents_root == onedrive


def test_default_documents_root_when_windows_cannot_tell(monkeypatch):
    _report_documents_folder(monkeypatch, None, result=1)
    assert AppConfig().documents_root == Path.home() / "Documents"

    def fail(*args):
        raise OSError("access violation")

    monkeypatch.setattr(ctypes.windll.shell32, "SHGetKnownFolderPath", fail)
    assert AppConfig().documents_root == Path.home() / "Documents"


def _write_config(path: Path, **settings: object) -> Path:
    path.write_text(json.dumps(settings), encoding="utf-8")
    return path


def test_load_config_accepts_an_unreachable_share(tmp_path: Path, monkeypatch):
    """Windows raises OSError for a share it cannot connect to (WinError 1231)."""
    share = tmp_path / "nas" / "docs"
    cfg_file = _write_config(
        tmp_path / "config.json",
        watch_folder=str(tmp_path / "Inbox"),
        documents_root=str(share),
        max_folder_depth=5,
    )
    real_resolve = Path.resolve

    def resolve(self, strict=False):
        if self == share:
            raise OSError(1231, "The network location cannot be reached")
        return real_resolve(self, strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    cfg = load_config(cfg_file)
    assert cfg.documents_root == share
    assert cfg.max_folder_depth == 5


def test_config_expands_home_and_variables_in_folders(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SCANS", str(tmp_path / "Scans"))
    cfg = AppConfig(watch_folder="$SCANS/Inbox", documents_root="~/Docs")
    assert cfg.watch_folder == tmp_path / "Scans" / "Inbox"
    assert cfg.documents_root == Path.home() / "Docs"


@pytest.mark.parametrize("folder", ["", "   ", "Docs", "%NO_SUCH_VARIABLE%/Docs"])
@pytest.mark.parametrize("field", ["watch_folder", "documents_root"])
def test_config_rejects_folders_without_a_full_path(tmp_path: Path, field, folder):
    """A relative folder would depend on where the app is started."""
    with pytest.raises(ValueError, match="folder must be a full path"):
        AppConfig(**{field: folder})
    cfg_file = _write_config(tmp_path / "config.json", **{field: folder})
    with pytest.raises(ValueError, match=field):
        load_config(cfg_file)


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b'{"max_folder_depth": 5,}', "is not valid JSON"),
        (b"[]", "is not a JSON object"),
        (b'{"watch_folder": "\xff\xfe"}', "cannot be read"),
    ],
)
def test_load_config_strict_raises_for_a_damaged_file(tmp_path: Path, content, reason):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_bytes(content)
    with pytest.raises(ValueError, match=reason):
        load_config(cfg_file, strict=True)
    assert load_config(tmp_path / "missing.json", strict=True) == AppConfig()


def test_load_config_overrides_replace_stored_values_before_validation(tmp_path: Path):
    cfg_file = _write_config(
        tmp_path / "config.json", gemini_model="gemini-2.5-flash", max_folder_depth=5
    )
    cfg = load_config(cfg_file, overrides={"gemini_model": DEFAULT_GEMINI_MODEL})
    assert cfg.gemini_model == DEFAULT_GEMINI_MODEL
    assert cfg.max_folder_depth == 5
    with pytest.raises(ValueError, match="Config file .*gemini_model"):
        load_config(cfg_file, overrides={"max_folder_depth": 4})


def test_load_config_strict_refuses_a_link_to_a_missing_file(tmp_path: Path):
    """The folder behind the link may only be out of reach at the moment."""
    link = tmp_path / "config.json"
    try:
        link.symlink_to(tmp_path / "Sync" / "config.json")
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment")

    with pytest.raises(ValueError, match="is a link to a missing file"):
        load_config(link, strict=True)
    assert load_config(link) == AppConfig()


def test_save_config_keeps_a_linked_settings_file(tmp_path: Path):
    """The settings file can be a link into a synchronised folder."""
    shared = tmp_path / "Sync" / "config.json"
    shared.parent.mkdir()
    shared.write_text("{}", encoding="utf-8")
    link = tmp_path / "config.json"
    try:
        link.symlink_to(shared)
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment")

    save_config(AppConfig(fallback_folder="Pending"), link)

    assert link.is_symlink()
    assert load_config(shared).fallback_folder == "Pending"
