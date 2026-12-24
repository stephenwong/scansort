"""Unit tests for scansort.folder_hints module."""

import json
from pathlib import Path

import pytest

from scansort.classification.hints import get_default_hints_path, load_folder_hints


def test_get_default_hints_path():
    path = get_default_hints_path()
    assert path.name == "folder_hints.json"


def test_load_folder_hints_nonexistent_returns_empty(tmp_path: Path):
    hints_file = tmp_path / "hints.json"
    assert load_folder_hints(hints_file) == {}


def test_load_folder_hints_valid(tmp_path: Path):
    hints_file = tmp_path / "folder_hints.json"
    data = {
        "Health/Dental": ["dentist", "teeth", "bupa"],
        "Utilities\\Electricity": ["energy", "origin"],
    }
    hints_file.write_text(json.dumps(data), encoding="utf-8")

    hints = load_folder_hints(hints_file)
    assert "Health/Dental" in hints
    assert hints["Health/Dental"] == ["dentist", "teeth", "bupa"]
    # Verify path normalization (backslashes converted to forward slashes)
    assert "Utilities/Electricity" in hints
    assert hints["Utilities/Electricity"] == ["energy", "origin"]


def test_load_folder_hints_invalid_format(tmp_path: Path):
    invalid_file = tmp_path / "hints.json"
    invalid_file.write_text('["not", "a", "dict"]', encoding="utf-8")
    assert load_folder_hints(invalid_file) == {}


def test_load_folder_hints_corrupt(tmp_path: Path):
    corrupt_file = tmp_path / "corrupt_hints.json"
    corrupt_file.write_text("{bad json", encoding="utf-8")
    assert load_folder_hints(corrupt_file) == {}


def test_folder_hints_ignores_none_and_non_strings(tmp_path: Path):
    hints_file = tmp_path / "hints_with_null.json"
    data = {"Finances": ["tax", None, 123, "invoice"]}
    hints_file.write_text(json.dumps(data), encoding="utf-8")
    hints = load_folder_hints(hints_file)
    assert hints["Finances"] == ["tax", "invoice"]
    assert "none" not in hints["Finances"]
    assert "123" not in hints["Finances"]


def test_load_folder_hints_utf8_bom(tmp_path: Path):
    hints_file = tmp_path / "hints_bom.json"
    data = '{"Tax/2026": ["ato", "return"]}'
    hints_file.write_bytes(b"\xef\xbb\xbf" + data.encode("utf-8"))
    hints = load_folder_hints(hints_file)
    assert "Tax/2026" in hints
    assert hints["Tax/2026"] == ["ato", "return"]


def test_save_folder_hints_writes_atomically_and_sorted(tmp_path: Path):
    from scansort.classification.hints import save_folder_hints

    hints_file = tmp_path / "folder_hints.json"
    hints = {
        "Utilities/Power": ["electricity", "origin"],
        "Health/Dental": ["dentist", "teeth"],
    }
    save_folder_hints(hints, hints_path=hints_file)

    assert hints_file.exists()
    content = hints_file.read_text(encoding="utf-8-sig")
    loaded = json.loads(content)
    assert loaded == hints
    # Ensure keys are sorted deterministically
    keys = list(loaded.keys())
    assert keys == ["Health/Dental", "Utilities/Power"]


def test_add_folder_hint_creates_and_updates_mappings(tmp_path: Path):
    from scansort.classification.hints import add_folder_hint

    hints_file = tmp_path / "folder_hints.json"

    # Add single keyword to new folder
    res = add_folder_hint("Health\\Dental", "Dentist", hints_path=hints_file)
    assert "Health/Dental" in res
    assert res["Health/Dental"] == ["dentist"]

    # Add multiple keywords including duplicates and uppercase
    res = add_folder_hint(
        "Health/Dental",
        ["teeth", "DENTIST", "Bupa Dental", "  "],
        hints_path=hints_file,
    )
    assert res["Health/Dental"] == ["dentist", "teeth", "bupa dental"]

    # Re-adding identical keywords is a no-op (file mtime unchanged)
    mtime_before = hints_file.stat().st_mtime_ns
    res_noop = add_folder_hint(
        "Health/Dental",
        ["teeth", "dentist"],
        hints_path=hints_file,
    )
    assert res_noop == res
    assert hints_file.stat().st_mtime_ns == mtime_before

    # Verify on-disk persistence
    disk_hints = load_folder_hints(hints_file)
    assert disk_hints == res


def test_load_folder_hints_caches_until_file_changes(tmp_path: Path, monkeypatch):
    from scansort.classification.hints import add_folder_hint

    hints_file = tmp_path / "folder_hints.json"
    hints_file.write_text('{"Utilities": ["power"]}\n', encoding="utf-8")

    read_calls = 0
    orig_read_text = Path.read_text

    def _spy_read(self, *args, **kwargs):
        nonlocal read_calls
        if self == hints_file:
            read_calls += 1
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _spy_read)
    assert load_folder_hints(hints_file) == {"Utilities": ["power"]}
    assert load_folder_hints(hints_file) == {"Utilities": ["power"]}
    assert read_calls == 1

    add_folder_hint("Utilities", ["water"], hints_path=hints_file)
    assert load_folder_hints(hints_file) == {"Utilities": ["power", "water"]}


def test_add_folder_hint_reuses_the_entry_in_another_letter_case(tmp_path: Path):
    from scansort.classification.hints import add_folder_hint

    hints_file = tmp_path / "folder_hints.json"
    hints_file.write_text('{"Finances/ATO": ["payg"]}', encoding="utf-8")

    updated = add_folder_hint("finances/ato", "tax return", hints_file)

    assert updated == {"Finances/ATO": ["payg", "tax return"]}
    assert load_folder_hints(hints_file) == updated


def test_move_folder_hints_keeps_every_other_entry(tmp_path: Path):
    from scansort.classification.hints import move_folder_hints

    hints_file = tmp_path / "folder_hints.json"
    data = {"Bill": "Origin", "bills": "agl", "Health": "bupa", "Notes": None}
    hints_file.write_text(json.dumps(data), encoding="utf-8")

    move_folder_hints("Bill", "Bills", hints_file)

    assert json.loads(hints_file.read_text(encoding="utf-8")) == {
        "bills": ["agl", "origin"],
        "Health": "bupa",
        "Notes": None,
    }


def test_move_folder_hints_without_keywords_writes_nothing(tmp_path: Path):
    from scansort.classification.hints import move_folder_hints

    hints_file = tmp_path / "folder_hints.json"
    move_folder_hints("Bill", "Bills", hints_file)
    assert list(tmp_path.iterdir()) == []

    hints_file.write_text('{"Health": ["bupa"]}', encoding="utf-8")
    move_folder_hints("Bill", "Bills", hints_file)
    assert hints_file.read_text(encoding="utf-8") == '{"Health": ["bupa"]}'


@pytest.mark.parametrize("content", ['{"Utilities": ["agl"],}', '["Utilities"]'])
def test_add_folder_hint_leaves_a_damaged_file_alone(tmp_path: Path, content):
    from scansort.classification.hints import add_folder_hint

    hints_file = tmp_path / "folder_hints.json"
    hints_file.write_text(content, encoding="utf-8")
    with pytest.raises(OSError, match="is not"):
        add_folder_hint("Taxes/2026", "ato", hints_path=hints_file)
    assert hints_file.read_text(encoding="utf-8") == content


def test_add_folder_hint_keeps_every_other_entry(tmp_path: Path):
    from scansort.classification.hints import add_folder_hint

    hints_file = tmp_path / "folder_hints.json"
    stored = {
        "Medical/Dental": "Bupa",
        "Car": [],
        "_note": 5,
        "_comment": "Keep: One Entry per Folder",
        "Utilities\\Power": ["AGL", 5, None],
    }
    hints_file.write_text(json.dumps(stored), encoding="utf-8")

    result = add_folder_hint("Taxes/2026", "ato", hints_path=hints_file)
    assert json.loads(hints_file.read_text(encoding="utf-8")) == {
        **stored,
        "Taxes/2026": ["ato"],
    }
    assert result == load_folder_hints(hints_file)
    assert result["Medical/Dental"] == ["bupa"]

    add_folder_hint("Medical/Dental", "dentist", hints_path=hints_file)
    assert load_folder_hints(hints_file)["Medical/Dental"] == ["bupa", "dentist"]


@pytest.mark.parametrize("twin", ["Finances\\Tax", "Finances/Tax/", " Finances / Tax"])
def test_two_spellings_of_one_folder_are_joined_and_survive_a_save(
    tmp_path: Path, twin: str
):
    from scansort.classification.hints import add_folder_hint

    def loaded() -> dict[str, set[str]]:
        return {k: set(v) for k, v in load_folder_hints(hints_file).items()}

    hints_file = tmp_path / "folder_hints.json"
    stored = {twin: ["ato", "payg"], "Finances/Tax": ["payg", "refund"]}
    hints_file.write_text(json.dumps(stored), encoding="utf-8")
    assert loaded() == {"Finances/Tax": {"ato", "payg", "refund"}}

    add_folder_hint("Health", "dentist", hints_file)

    assert loaded() == {
        "Finances/Tax": {"ato", "payg", "refund"},
        "Health": {"dentist"},
    }


def test_add_folder_hint_prefers_the_exact_name_over_a_look_alike(tmp_path: Path):
    from scansort.classification.hints import add_folder_hint

    hints_file = tmp_path / "folder_hints.json"
    hints_file.write_text('{"ATO": ["payg"], "ato": ["tax"]}', encoding="utf-8")

    add_folder_hint("ato", "refund", hints_file)

    assert load_folder_hints(hints_file) == {"ATO": ["payg"], "ato": ["tax", "refund"]}


def test_save_folder_hints_keeps_a_linked_hints_file(tmp_path: Path):
    from scansort.classification.hints import save_folder_hints

    shared = tmp_path / "Sync" / "folder_hints.json"
    shared.parent.mkdir()
    shared.write_text("{}", encoding="utf-8")
    link = tmp_path / "folder_hints.json"
    try:
        link.symlink_to(shared)
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment")

    save_folder_hints({"Health": ["dentist"]}, link)

    assert link.is_symlink()
    assert load_folder_hints(shared) == {"Health": ["dentist"]}
