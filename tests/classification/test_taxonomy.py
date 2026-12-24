"""Unit tests for scansort.folder_mapper module."""

import json
import os
import stat
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scansort.classification.taxonomy import (
    FolderMapper,
    folder_is_discoverable,
    format_taxonomy_for_prompt,
    scan_documents_folders,
)


def test_scan_folders_empty_directory(tmp_path: Path):
    docs_dir = tmp_path / "Documents"
    docs_dir.mkdir()
    folders = scan_documents_folders(docs_dir)
    assert folders == []


def test_scan_folders_discovers_nested_hierarchy(tmp_path: Path):
    docs_dir = tmp_path / "Documents"
    (docs_dir / "Finances" / "Banking" / "ANZ").mkdir(parents=True)
    (docs_dir / "Finances" / "Taxes").mkdir(parents=True)
    (docs_dir / "Health" / "Dental").mkdir(parents=True)
    (docs_dir / "Utilities").mkdir(parents=True)

    folders = scan_documents_folders(docs_dir, max_depth=3)
    assert "Finances" in folders
    assert "Finances/Banking" in folders
    assert "Finances/Banking/ANZ" in folders
    assert "Finances/Taxes" in folders
    assert "Health/Dental" in folders
    assert "Utilities" in folders


def test_scan_folders_filters_noise_and_dotfolders(tmp_path: Path):
    docs_dir = tmp_path / "Documents"
    (docs_dir / "Finances" / "Invoices").mkdir(parents=True)
    (docs_dir / "My Games" / "Saves").mkdir(parents=True)
    (docs_dir / "Zoom" / "2026-01-01").mkdir(parents=True)
    (docs_dir / ".git" / "refs").mkdir(parents=True)
    (docs_dir / ".vscode").mkdir(parents=True)
    (docs_dir / "Custom Office Templates").mkdir(parents=True)

    folders = scan_documents_folders(docs_dir)
    assert "Finances/Invoices" in folders
    assert "Finances" in folders

    for folder in folders:
        assert not folder.startswith(".")
        assert "My Games" not in folder
        assert "Zoom" not in folder
        assert "Custom Office Templates" not in folder


def test_scan_folders_respects_max_depth(tmp_path: Path):
    docs_dir = tmp_path / "Documents"
    (docs_dir / "L1" / "L2" / "L3" / "L4").mkdir(parents=True)

    folders_d2 = scan_documents_folders(docs_dir, max_depth=2)
    assert "L1" in folders_d2
    assert "L1/L2" in folders_d2
    assert "L1/L2/L3" not in folders_d2

    folders_d3 = scan_documents_folders(docs_dir, max_depth=3)
    assert "L1/L2/L3" in folders_d3
    assert "L1/L2/L3/L4" not in folders_d3


def test_scan_folders_ignores_fallback_review_folder(tmp_path: Path):
    docs_dir = tmp_path / "Documents"
    (docs_dir / "Receipts").mkdir(parents=True)
    (docs_dir / "_Review_Needed" / "Duplicates").mkdir(parents=True)

    folders = scan_documents_folders(docs_dir, fallback_folder="_Review_Needed")
    assert "Receipts" in folders
    for f in folders:
        assert not f.startswith("_Review_Needed")


def test_format_taxonomy_for_prompt():
    folders = ["Finances/Banking/ANZ", "Health/Dental", "Utilities/Electricity"]
    hints = {
        "Health/Dental": ["dentist", "bupa"],
        "Utilities/Electricity": ["energy", "origin"],
    }
    prompt_str = format_taxonomy_for_prompt(folders, hints)
    assert "Finances/Banking/ANZ" in prompt_str
    assert "Health/Dental (Hints: dentist, bupa)" in prompt_str
    assert "Utilities/Electricity (Hints: energy, origin)" in prompt_str


def test_folder_mapper_class_caching(tmp_path: Path):
    docs_dir = tmp_path / "Documents"
    cache_file = tmp_path / "folder_map.json"
    (docs_dir / "Work" / "Contracts").mkdir(parents=True)

    mapper = FolderMapper(docs_root=docs_dir, cache_path=cache_file)
    discovered = mapper.refresh()
    assert "Work/Contracts" in discovered
    assert cache_file.exists()

    # Load from cache
    saved_data = json.loads(cache_file.read_text(encoding="utf-8"))
    assert "Work/Contracts" in saved_data["folders"]


def test_scan_nonexistent_directory(tmp_path: Path):
    missing_dir = tmp_path / "missing_dir"
    assert scan_documents_folders(missing_dir) == []


def test_scan_handles_permission_error(tmp_path: Path):
    docs_dir = tmp_path / "Docs"
    (docs_dir / "Allowed").mkdir(parents=True)
    with patch.object(Path, "iterdir", side_effect=PermissionError("Denied")):
        assert scan_documents_folders(docs_dir) == []


def test_format_taxonomy_empty():
    assert format_taxonomy_for_prompt([]) == "No pre-existing folders detected."


def test_folder_mapper_load_from_cache_and_prompt_string(tmp_path: Path):
    docs_dir = tmp_path / "Docs"
    (docs_dir / "Finances").mkdir(parents=True)
    cache_file = tmp_path / "cache.json"

    mapper = FolderMapper(docs_root=docs_dir, cache_path=cache_file)
    assert mapper.get_prompt_string() is not None

    # Test loading from cache on new instance
    mapper2 = FolderMapper(docs_root=docs_dir, cache_path=cache_file)
    assert "Finances" in mapper2.get_taxonomy()
    # Call again to test if _cached_folders already populated
    assert "Finances" in mapper2.get_taxonomy()


def test_folder_mapper_cache_write_error(tmp_path: Path):
    docs_dir = tmp_path / "Docs"
    docs_dir.mkdir()
    cache_file = tmp_path / "cache.json"
    mapper = FolderMapper(docs_root=docs_dir, cache_path=cache_file)
    with patch.object(Path, "replace", side_effect=OSError("Read-only filesystem")):
        # Should not raise exception
        folders = mapper.refresh()
        assert folders == []


def test_scan_folders_case_insensitive_fallback(tmp_path: Path):
    docs_dir = tmp_path / "Documents"
    (docs_dir / "Receipts").mkdir(parents=True)
    (docs_dir / "_review_needed").mkdir(parents=True)

    folders = scan_documents_folders(docs_dir, fallback_folder="_Review_Needed")
    assert "Receipts" in folders
    assert "_review_needed" not in folders


def test_format_taxonomy_case_insensitive_hints():
    folders = ["Health/Dental"]
    hints = {"health/dental": ["teeth", "dentist"]}
    prompt = format_taxonomy_for_prompt(folders, hints)
    assert "Health/Dental (Hints: teeth, dentist)" in prompt


def test_cache_invalidation_on_docs_root_change(tmp_path: Path):
    dir_a = tmp_path / "DocsA"
    dir_b = tmp_path / "DocsB"
    (dir_a / "FolderA").mkdir(parents=True)
    (dir_b / "FolderB").mkdir(parents=True)
    cache_file = tmp_path / "cache.json"

    mapper_a = FolderMapper(docs_root=dir_a, cache_path=cache_file)
    mapper_a.refresh()

    mapper_b = FolderMapper(docs_root=dir_b, cache_path=cache_file)
    tax_b = mapper_b.get_taxonomy()
    assert "FolderB" in tax_b
    assert "FolderA" not in tax_b


def test_cache_corrupt_format_list_handling(tmp_path: Path):
    docs_dir = tmp_path / "Docs"
    (docs_dir / "Bills").mkdir(parents=True)
    cache_file = tmp_path / "cache.json"
    cache_file.write_text('["not", "a", "dict"]', encoding="utf-8")

    mapper = FolderMapper(docs_root=docs_dir, cache_path=cache_file)
    tax = mapper.get_taxonomy()
    assert "Bills" in tax


def test_empty_taxonomy_memory_caching(tmp_path: Path):
    docs_dir = tmp_path / "EmptyDocs"
    docs_dir.mkdir()
    mapper = FolderMapper(docs_root=docs_dir, cache_path=tmp_path / "cache.json")
    assert mapper.get_taxonomy() == []
    # Verify second call returns the cached empty list
    assert mapper._cached_folders == []
    assert mapper.get_taxonomy() == []


def test_scan_folders_trailing_slash_fallback(tmp_path: Path):
    docs_dir = tmp_path / "Documents"
    (docs_dir / "Bills").mkdir(parents=True)
    (docs_dir / "_Review_Needed" / "Duplicates").mkdir(parents=True)

    folders = scan_documents_folders(docs_dir, fallback_folder="_Review_Needed/")
    assert "Bills" in folders
    for f in folders:
        assert not f.startswith("_Review_Needed")


def test_scan_folders_inaccessible_sibling_does_not_drop_others(tmp_path: Path):
    docs_dir = tmp_path / "Documents"
    good1 = docs_dir / "Alpha"
    bad = docs_dir / "Restricted"
    good2 = docs_dir / "Beta"
    good1.mkdir(parents=True)
    bad.mkdir(parents=True)
    good2.mkdir(parents=True)

    orig_is_symlink = Path.is_symlink

    def mock_is_symlink(self):
        if self.name == "Restricted":
            raise PermissionError("Access Denied")
        return orig_is_symlink(self)

    with patch.object(Path, "is_symlink", side_effect=mock_is_symlink, autospec=True):
        folders = scan_documents_folders(docs_dir)
        assert "Alpha" in folders
        assert "Beta" in folders
        assert "Restricted" not in folders


def test_folder_mapper_external_cache_mtime_update_reloads(tmp_path: Path):
    docs_dir = tmp_path / "Documents"
    (docs_dir / "Alpha").mkdir(parents=True)
    cache_file = tmp_path / "folder_map.json"

    mapper = FolderMapper(docs_root=docs_dir, cache_path=cache_file)
    assert mapper.get_taxonomy() == ["Alpha"]

    # External modification (simulating another process running rescan)
    (docs_dir / "Beta").mkdir()
    new_data = {
        "documents_root": str(docs_dir),
        "max_depth": 3,
        "fallback_folder": "_Review_Needed",
        "folders": ["Alpha", "Beta"],
    }
    cache_file.write_text(json.dumps(new_data), encoding="utf-8")
    mtime = cache_file.stat().st_mtime + 5.0
    os.utime(cache_file, (mtime, mtime))

    assert mapper.get_taxonomy() == ["Alpha", "Beta"]


def test_format_taxonomy_unnormalized_backslashes_in_hints():
    folders = ["Tax/2026"]
    hints = {"Tax\\2026": ["ato"]}
    prompt = format_taxonomy_for_prompt(folders, hints)
    assert "Tax/2026 (Hints: ato)" in prompt


def test_folder_mapper_docs_root_resolved_cache_hit(tmp_path: Path):
    docs_dir = tmp_path / "Documents"
    (docs_dir / "Folder").mkdir(parents=True)
    cache_file = tmp_path / "cache.json"

    new_data = {
        "documents_root": str(docs_dir) + "/.",
        "max_depth": 3,
        "fallback_folder": "_Review_Needed",
        "folders": ["Folder"],
    }
    cache_file.write_text(json.dumps(new_data), encoding="utf-8")

    mapper = FolderMapper(docs_root=docs_dir, cache_path=cache_file)
    assert mapper.get_taxonomy() == ["Folder"]
    assert mapper._cached_folders == ["Folder"]


def test_cache_invalid_json_fallback(tmp_path: Path):
    docs_dir = tmp_path / "Docs"
    (docs_dir / "Bills").mkdir(parents=True)
    cache_file = tmp_path / "cache.json"
    cache_file.write_text("{bad json syntax", encoding="utf-8")

    mapper = FolderMapper(docs_root=docs_dir, cache_path=cache_file)
    tax = mapper.get_taxonomy()
    assert "Bills" in tax


def test_cache_mtime_stat_oserror(tmp_path: Path):
    docs_dir = tmp_path / "Docs"
    (docs_dir / "Alpha").mkdir(parents=True)
    cache_file = tmp_path / "cache.json"

    mapper = FolderMapper(docs_root=docs_dir, cache_path=cache_file)
    assert mapper.get_taxonomy() == ["Alpha"]

    # When cache_file.stat raises OSError
    with patch.object(Path, "stat", autospec=True) as mock_stat:

        def side_effect(self, *args, **kwargs):
            if str(self) == str(cache_file):
                raise OSError("Disk error")
            return os.stat(self, *args, **kwargs)

        mock_stat.side_effect = side_effect
        # Should cleanly return in-memory cached folders without crashing
        assert mapper.get_taxonomy() == ["Alpha"]


def test_folder_mapper_ttl_picks_up_new_folders(tmp_path: Path, monkeypatch):
    docs_root = tmp_path / "Documents"
    (docs_root / "Alpha").mkdir(parents=True)
    mapper = FolderMapper(
        docs_root=docs_root,
        cache_path=tmp_path / "folder_map.json",
    )
    mapper.refresh()
    assert mapper.get_taxonomy() == ["Alpha"]

    # A folder created after the cached scan must be picked up once stale.
    (docs_root / "Beta").mkdir()
    monkeypatch.setattr(
        "scansort.classification.taxonomy.TAXONOMY_CACHE_MAX_AGE_SECONDS", 0.0
    )
    taxonomy = mapper.get_taxonomy()
    assert "Beta" in taxonomy
    assert "Alpha" in taxonomy


def test_folder_mapper_ttl_drops_deleted_folders(tmp_path: Path, monkeypatch):
    docs_root = tmp_path / "Documents"
    (docs_root / "Gamma").mkdir(parents=True)
    mapper = FolderMapper(
        docs_root=docs_root,
        cache_path=tmp_path / "folder_map.json",
    )
    mapper.refresh()
    assert mapper.get_taxonomy() == ["Gamma"]

    import shutil

    shutil.rmtree(docs_root / "Gamma")
    monkeypatch.setattr(
        "scansort.classification.taxonomy.TAXONOMY_CACHE_MAX_AGE_SECONDS", 0.0
    )
    assert mapper.get_taxonomy() == []


def test_folder_mapper_load_prunes_deleted_folders(tmp_path: Path):
    docs_root = tmp_path / "Documents"
    (docs_root / "Keep").mkdir(parents=True)
    (docs_root / "Ghost").mkdir(parents=True)
    cache_path = tmp_path / "folder_map.json"

    first = FolderMapper(docs_root=docs_root, cache_path=cache_path)
    first.refresh()

    import shutil

    shutil.rmtree(docs_root / "Ghost")

    second = FolderMapper(docs_root=docs_root, cache_path=cache_path)
    assert second.get_taxonomy() == ["Keep"]


def test_scan_folders_skips_symlinked_directories(tmp_path: Path):
    docs_root = tmp_path / "Documents"
    (docs_root / "Real").mkdir(parents=True)
    external = tmp_path / "ExternalData"
    (external / "SecretProject").mkdir(parents=True)
    try:
        (docs_root / "Linked").symlink_to(external, target_is_directory=True)
    except OSError, NotImplementedError:
        import pytest as _pytest

        _pytest.skip("Symlinks unavailable on this platform")

    result = scan_documents_folders(docs_root)
    assert result == ["Real"]
    assert not any("SecretProject" in folder for folder in result)


def test_scan_folders_skips_windows_hidden_attribute(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    docs_root = tmp_path / "Documents"
    (docs_root / "Private").mkdir(parents=True)
    (docs_root / "Visible").mkdir(parents=True)

    import os as _os
    import types

    import scansort.classification.taxonomy as folder_mapper

    def fake_stat(path, *args, **kwargs):
        if str(path).endswith("Private"):
            fake = MagicMock()
            fake.st_file_attributes = 0x2  # FILE_ATTRIBUTE_HIDDEN
            return fake
        return _os.stat(path, *args, **kwargs)

    # Swap only folder_mapper's own os binding so pathlib internals stay real.
    monkeypatch.setattr(folder_mapper, "os", types.SimpleNamespace(stat=fake_stat))

    result = scan_documents_folders(docs_root)
    assert result == ["Visible"]

    monkeypatch.setattr("sys.platform", "linux")
    assert scan_documents_folders(docs_root) == ["Private", "Visible"]


def test_build_taxonomy_tree():
    from scansort.classification.taxonomy import build_taxonomy_tree

    folders = [
        "Finances",
        "Finances/Banking",
        "Finances/Banking/ANZ",
        "Finances/Taxes",
        "Personal/Health",
    ]
    tree = build_taxonomy_tree(folders)
    assert tree == {
        "Finances": {
            "Banking": {
                "ANZ": {},
            },
            "Taxes": {},
        },
        "Personal": {
            "Health": {},
        },
    }


def test_render_taxonomy_tree():
    from scansort.classification.taxonomy import render_taxonomy_tree

    folders = [
        "Finances/Banking/ANZ",
        "Finances/Taxes",
        "Personal/Health",
    ]
    lines = render_taxonomy_tree(folders)
    assert len(lines) == 6
    assert lines[0] == "├── Finances"
    assert lines[1] == "│   ├── Banking"
    assert lines[2] == "│   │   └── ANZ"
    assert lines[3] == "│   └── Taxes"
    assert lines[4] == "└── Personal"
    assert lines[5] == "    └── Health"
    # Empty case
    assert render_taxonomy_tree([]) == []


def test_run_rescan(tmp_path: Path):
    from scansort.classification.taxonomy import run_rescan
    from scansort.core.config import AppConfig

    docs = tmp_path / "Documents"
    (docs / "Receipts" / "2026").mkdir(parents=True)
    cfg = AppConfig(documents_root=docs)
    discovered = run_rescan(cfg)
    assert "Receipts" in discovered
    assert "Receipts/2026" in discovered


def test_folder_mapper_memory_cache_drops_deleted_folders(tmp_path: Path):
    """Invariant G: deleted folders must never be advertised within the TTL."""
    docs_root = tmp_path / "Documents"
    (docs_root / "Keep").mkdir(parents=True)
    (docs_root / "Ghost").mkdir(parents=True)
    mapper = FolderMapper(docs_root=docs_root, cache_path=tmp_path / "folder_map.json")
    mapper.refresh()
    assert mapper.get_taxonomy() == ["Ghost", "Keep"]

    import shutil

    shutil.rmtree(docs_root / "Ghost")
    # Memory fast path (no TTL expiry) must still prune.
    assert mapper.get_taxonomy() == ["Keep"]


def test_get_taxonomy_survives_concurrent_cache_invalidation(tmp_path: Path):
    """A concurrent nulling of _cached_folders must not raise TypeError."""
    docs_root = tmp_path / "Documents"
    (docs_root / "Alpha").mkdir(parents=True)
    mapper = FolderMapper(docs_root=docs_root, cache_path=tmp_path / "folder_map.json")
    mapper.refresh()

    original_valid = mapper._is_memory_cache_valid

    def racy_valid():
        result = original_valid()
        mapper._cached_folders = None  # another thread invalidates mid-read
        return result

    mapper._is_memory_cache_valid = racy_valid
    assert mapper.get_taxonomy() == ["Alpha"]


def test_folder_mapper_cache_rejects_symlinked_entries(tmp_path: Path):
    """Cached entries replaced by symlinks must not be re-advertised."""
    docs_root = tmp_path / "Documents"
    (docs_root / "Real").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    cache_path = tmp_path / "folder_map.json"
    cache_path.write_text(
        json.dumps(
            {
                "documents_root": str(docs_root),
                "max_depth": 3,
                "fallback_folder": "_Review_Needed",
                "folders": ["Real", "Linked"],
            }
        ),
        encoding="utf-8",
    )
    try:
        (docs_root / "Linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment")

    mapper = FolderMapper(docs_root=docs_root, cache_path=cache_path)
    assert mapper.get_taxonomy() == ["Real"]


def test_folder_mapper_cache_survives_non_string_documents_root(tmp_path: Path):
    """A corrupted cache with a non-string documents_root must fall back to rescan."""
    docs_root = tmp_path / "Documents"
    (docs_root / "Alpha").mkdir(parents=True)
    cache_path = tmp_path / "folder_map.json"
    cache_path.write_text(
        json.dumps({"documents_root": 123, "folders": ["Alpha"]}),
        encoding="utf-8",
    )

    mapper = FolderMapper(docs_root=docs_root, cache_path=cache_path)
    assert mapper.get_taxonomy() == ["Alpha"]


def test_format_taxonomy_joins_hints_of_one_folder_in_two_letter_cases():
    """Hint files that were split by an older version are read as one entry."""
    hints = {"Finances/ATO": ["payg", "tax return"], "finances/ato": ["payg", "notice"]}
    prompt = format_taxonomy_for_prompt(["Finances/ATO"], hints)
    assert "Finances/ATO (Hints: payg, tax return, notice)" in prompt


def test_find_existing_folder_prefers_the_exact_name(tmp_path: Path):
    from scansort.classification.taxonomy import find_existing_folder

    for name in ("ATO", "ato", "Medical"):
        (tmp_path / name).mkdir(exist_ok=True)
    if len(list(tmp_path.iterdir())) < 3:
        pytest.skip("the file system does not distinguish letter case")

    assert find_existing_folder("ato", tmp_path, 3, "_Review_Needed") == "ato"
    assert find_existing_folder("ato ", tmp_path, 3, "_Review_Needed") == "ato"
    assert find_existing_folder("medical", tmp_path, 3, "_Review_Needed") == "Medical"
    assert find_existing_folder("New", tmp_path, 3, "_Review_Needed") == "New"


@pytest.mark.parametrize("typed", ["Caf\u00e9 ", "./Caf\u00e9", "Caf\u00e9/."])
def test_find_existing_folder_prefers_the_cleaned_name_over_a_look_alike(
    tmp_path: Path, typed: str
):
    from scansort.classification.taxonomy import find_existing_folder

    (tmp_path / "Cafe\u0301").mkdir()  # sorts first
    (tmp_path / "Caf\u00e9").mkdir()

    assert find_existing_folder(typed, tmp_path, 3, "_Review_Needed") == "Caf\u00e9"


# --- which folders the scan lists ---


def test_scan_folders_ignores_program_folders_only_directly_below_the_root(
    tmp_path: Path,
):
    docs = tmp_path / "Documents"
    for folder in ("Subscriptions/Adobe", "Work/Expenses/Zoom", "Zoom/2026-01-01"):
        (docs / folder).mkdir(parents=True)

    assert scan_documents_folders(docs) == [
        "Subscriptions",
        "Subscriptions/Adobe",
        "Work",
        "Work/Expenses",
        "Work/Expenses/Zoom",
    ]


def test_scan_folders_makes_no_query_per_file(tmp_path: Path):
    """One query per file blocks the window for minutes on a network drive."""
    docs = tmp_path / "Documents"
    (docs / "Bills" / "Water").mkdir(parents=True)
    for index in range(50):
        (docs / f"{index}.pdf").touch()
        (docs / "Bills" / f"{index}.pdf").touch()

    queried: list[str] = []
    real_stat = Path.stat
    real_isdir = os.path.isdir

    def spy_stat(self, **kwargs):
        queried.append(self.name)
        return real_stat(self, **kwargs)

    def spy_isdir(path):
        queried.append(os.path.basename(path))
        return real_isdir(path)

    with (
        patch.object(Path, "stat", spy_stat),
        patch("os.path.isdir", side_effect=spy_isdir),
    ):
        assert scan_documents_folders(docs) == ["Bills", "Bills/Water"]

    assert [name for name in queried if name.endswith(".pdf")] == []


def test_find_existing_folder_returns_the_name_on_disk(tmp_path: Path):
    from scansort.classification.taxonomy import find_existing_folder

    docs = tmp_path / "Documents"
    (docs / "\u00a0Tax").mkdir(parents=True)
    (docs / "Fu\u0308hrerschein").mkdir()

    def find(folder: str) -> str:
        return find_existing_folder(folder, docs, 3, "_Review_Needed")

    assert find("Tax") == "\u00a0Tax"
    assert find("f\u00fchrerschein") == "Fu\u0308hrerschein"
    assert find("New/Folder") == "New/Folder"

    # A new folder goes into the existing parent, not into a look-alike of it.
    assert find("F\u00fchrerschein/2026/May") == "Fu\u0308hrerschein/2026/May"
    assert find("New/F\u00fchrerschein") == "New/F\u00fchrerschein"

    (docs / "Tax").mkdir()
    assert find("Tax") == "Tax"  # an exact match wins over its look-alike
    assert find("Tax/2026") == "Tax/2026"
    assert find("\u00a0Tax") == "\u00a0Tax"
    assert find("\u00a0Tax/") == "\u00a0Tax"
    assert find("\u00a0Tax/ 2026 ") == "\u00a0Tax/2026"
    assert find(" Tax \\2026/") == "Tax/2026"


@pytest.mark.parametrize(
    ("folder", "expected"),
    [
        ("Finances", True),
        ("Finances\\Banking/ANZ", True),
        ("Finances/Banking/ANZ/2026", False),
        ("Subscriptions/Adobe", True),
        ("Adobe", False),
        ("Work/.git", False),
        ("", False),
    ],
)
def test_folder_is_discoverable_agrees_with_the_scan(
    tmp_path: Path, folder: str, expected: bool
):
    assert folder_is_discoverable(folder, max_depth=3) is expected
    if folder:
        name = folder.replace("\\", "/")
        (tmp_path / name).mkdir(parents=True)
        assert (name in scan_documents_folders(tmp_path, max_depth=3)) is expected


def test_format_taxonomy_joins_hints_of_every_spelling():
    prompt = format_taxonomy_for_prompt(
        ["Fu\u0308hrerschein"],
        {"F\u00fchrerschein": ["licence"], "fu\u0308hrerschein": ["driver", "licence"]},
    )
    assert "Fu\u0308hrerschein (Hints: licence, driver)" in prompt


# --- when the cached list may be used ---


@pytest.mark.parametrize(
    "settings", [{"max_depth": 4}, {"fallback_folder": "Finances/Banking/ANZ"}]
)
def test_cached_list_of_other_settings_is_not_used(tmp_path: Path, settings: dict):
    docs = tmp_path / "Documents"
    (docs / "Finances" / "Banking" / "ANZ" / "2026").mkdir(parents=True)
    cache = tmp_path / "folder_map.json"
    FolderMapper(docs, cache_path=cache, max_depth=3).refresh()

    restarted = FolderMapper(docs, cache_path=cache, **settings)
    assert restarted.get_taxonomy() == scan_documents_folders(docs, **settings)


def test_list_from_a_clock_that_was_ahead_is_read_again(tmp_path: Path):
    docs = tmp_path / "Documents"
    (docs / "Alpha").mkdir(parents=True)
    cache = tmp_path / "folder_map.json"
    mapper = FolderMapper(docs, cache_path=cache)
    mapper.refresh()
    ahead = cache.stat().st_mtime + 8 * 3600
    os.utime(cache, (ahead, ahead))
    (docs / "Beta").mkdir()

    assert FolderMapper(docs, cache_path=cache).get_taxonomy() == ["Alpha", "Beta"]
    os.utime(cache, (ahead, ahead))
    (docs / "Gamma").mkdir()
    assert mapper.get_taxonomy() == ["Alpha", "Beta", "Gamma"]


def test_list_survives_a_short_outage_of_the_documents_drive(tmp_path: Path):
    docs = tmp_path / "Documents"
    (docs / "Finances" / "Banking").mkdir(parents=True)
    cache = tmp_path / "folder_map.json"
    mapper = FolderMapper(docs, cache_path=cache)
    full = ["Finances", "Finances/Banking"]
    assert mapper.get_taxonomy() == full

    docs.rename(tmp_path / "unplugged")
    assert mapper.get_taxonomy() == []
    (tmp_path / "unplugged").rename(docs)
    assert mapper.get_taxonomy() == full

    docs.rename(tmp_path / "unplugged")
    assert mapper.refresh() == []
    assert json.loads(cache.read_text(encoding="utf-8"))["folders"] == full
    (tmp_path / "unplugged").rename(docs)
    assert mapper.get_taxonomy() == full


def test_list_from_the_cache_file_survives_a_short_outage(tmp_path: Path):
    docs = tmp_path / "Documents"
    (docs / "Finances" / "Banking").mkdir(parents=True)
    cache = tmp_path / "folder_map.json"
    full = FolderMapper(docs, cache_path=cache).refresh()

    docs.rename(tmp_path / "unplugged")
    restarted = FolderMapper(docs, cache_path=cache)
    assert restarted.get_taxonomy() == []
    (tmp_path / "unplugged").rename(docs)
    assert restarted.get_taxonomy() == full


def test_older_cache_file_is_not_used_after_a_failed_write(tmp_path: Path):
    docs = tmp_path / "Documents"
    (docs / "Alpha").mkdir(parents=True)
    cache = tmp_path / "folder_map.json"
    FolderMapper(docs, cache_path=cache).refresh()
    (docs / "Beta").mkdir()

    restarted = FolderMapper(docs, cache_path=cache)
    with patch(
        "scansort.classification.taxonomy.atomic_write",
        side_effect=PermissionError("in use"),
    ):
        assert restarted.refresh() == ["Alpha", "Beta"]
    assert restarted.get_taxonomy() == ["Alpha", "Beta"]


def test_list_with_an_unreadable_folder_is_not_kept(tmp_path: Path):
    docs = tmp_path / "Documents"
    (docs / "Finances" / "Banking").mkdir(parents=True)
    mapper = FolderMapper(docs, cache_path=tmp_path / "folder_map.json")
    mapper.refresh()
    (docs / "Finances" / "Tax").mkdir()

    real_iterdir = Path.iterdir

    def locked(self):
        if self.name == "Finances":
            raise PermissionError("used by another program")
        return real_iterdir(self)

    with patch.object(Path, "iterdir", locked):
        assert mapper.refresh() == ["Finances"]
    # Neither the short list nor the older one from the file may be used now.
    assert mapper.get_taxonomy() == ["Finances", "Finances/Banking", "Finances/Tax"]


@pytest.mark.parametrize("change", ["linked", "hidden"])
def test_folders_below_a_linked_or_hidden_parent_are_dropped(
    tmp_path: Path, monkeypatch, change: str
):
    docs = tmp_path / "Documents"
    (docs / "Finances" / "Banking").mkdir(parents=True)
    (docs / "Work").mkdir()
    mapper = FolderMapper(docs, cache_path=tmp_path / "folder_map.json")
    assert mapper.refresh() == ["Finances", "Finances/Banking", "Work"]

    if change == "linked":
        (docs / "Finances").rename(tmp_path / "elsewhere")
        try:
            (docs / "Finances").symlink_to(
                tmp_path / "elsewhere", target_is_directory=True
            )
        except OSError:
            pytest.skip("Symlink creation not permitted in this environment")
    else:
        real_is_discoverable = mapper._entry_is_discoverable
        monkeypatch.setattr(
            mapper,
            "_entry_is_discoverable",
            lambda entry: entry.name != "Finances" and real_is_discoverable(entry),
        )

    assert mapper.get_taxonomy() == ["Work"]


@pytest.mark.parametrize("junction", [False, True])
def test_only_junctions_among_the_reparse_points_are_dropped(
    tmp_path: Path, monkeypatch, junction: bool
):
    """An ordinary OneDrive folder is a reparse point too, but no link."""
    docs = tmp_path / "Documents"
    (docs / "Finances").mkdir(parents=True)
    mapper = FolderMapper(docs, cache_path=tmp_path / "folder_map.json")
    mapper.refresh()

    entry = MagicMock(st_mode=stat.S_IFDIR | 0o755, st_file_attributes=0x410)
    monkeypatch.setattr("scansort.classification.taxonomy.sys.platform", "win32")
    monkeypatch.setattr("scansort.classification.taxonomy.os.lstat", lambda _p: entry)
    monkeypatch.setattr(Path, "is_junction", lambda _self: junction)
    kept = mapper._prune_discoverable(["Finances"])
    monkeypatch.undo()

    assert kept == ([] if junction else ["Finances"])


@pytest.mark.parametrize("change", ["refresh", "reconfigure"])
def test_rescan_waits_for_a_read_and_is_not_undone(tmp_path: Path, change: str):
    """The worker reads the list while the user adds a folder and rescans."""
    old_docs = tmp_path / "Old"
    new_docs = tmp_path / "New"
    (old_docs / "Alpha").mkdir(parents=True)
    (new_docs / "Beta").mkdir(parents=True)
    mapper = FolderMapper(old_docs, cache_path=tmp_path / "folder_map.json")
    mapper.refresh()

    reading, go_on = threading.Event(), threading.Event()
    real_is_discoverable = mapper._entry_is_discoverable

    def slow_is_discoverable(entry):
        if threading.current_thread() is worker:
            reading.set()
            go_on.wait(5)
        return real_is_discoverable(entry)

    mapper._entry_is_discoverable = slow_is_discoverable
    worker = threading.Thread(target=mapper.get_taxonomy)
    worker.start()
    assert reading.wait(5)
    (old_docs / "Gamma").mkdir()
    if change == "refresh":
        rescan = threading.Thread(target=mapper.refresh)
        expected = ["Alpha", "Gamma"]
    else:
        settings = (new_docs, 3, "_Review_Needed")
        rescan = threading.Thread(target=mapper.reconfigure, args=settings)
        expected = ["Beta"]
    rescan.start()
    rescan.join(0.2)
    waited = rescan.is_alive()
    go_on.set()
    worker.join(5)
    rescan.join(5)

    assert waited
    assert mapper.get_taxonomy() == expected
