"""Unit tests for scansort.hasher module."""

import hashlib
import io
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from scansort.pipeline.hasher import (
    check_duplicate,
    compute_file_sha256,
    find_recorded_filing,
)


def test_compute_file_sha256(tmp_path: Path):
    test_file = tmp_path / "document.pdf"
    content = b"PDF Document binary stream contents for hashing"
    test_file.write_bytes(content)

    expected_hash = hashlib.sha256(content).hexdigest()
    actual_hash = compute_file_sha256(test_file)
    assert actual_hash == expected_hash


def test_check_duplicate_not_found(tmp_path: Path):
    history_file = tmp_path / "history.jsonl"
    history_file.write_text(
        '{"sha256": "aaaa1111", "new_filename": "doc1.pdf"}\n', encoding="utf-8"
    )

    result = check_duplicate("bbbb2222", history_file)
    assert result is None


def test_check_duplicate_found(tmp_path: Path):
    history_file = tmp_path / "history.jsonl"
    record1 = {
        "sha256": "aaaa1111",
        "new_filename": "260901_Origin_Energy.pdf",
        "status": "SUCCESS",
    }
    record2 = {
        "sha256": "cccc3333",
        "new_filename": "260902_Tax_Notice.pdf",
        "status": "SUCCESS",
    }
    history_file.write_text(
        f"{json.dumps(record1)}\n{json.dumps(record2)}\n", encoding="utf-8"
    )

    found = check_duplicate("aaaa1111", history_file)
    assert found is not None
    assert found["new_filename"] == "260901_Origin_Energy.pdf"


def test_check_duplicate_missing_history_file(tmp_path: Path):
    missing_history = tmp_path / "no_history.jsonl"
    assert check_duplicate("somehash", missing_history) is None


def test_check_duplicate_skips_empty_and_corrupt_lines(tmp_path: Path):
    history_file = tmp_path / "history.jsonl"
    content = (
        "\n\n{invalid json target_hash\n"
        + json.dumps({"sha256": "target_hash", "new_filename": "found.pdf"})
        + "\n"
    )
    history_file.write_text(content, encoding="utf-8")

    result = check_duplicate("target_hash", history_file)
    assert result is not None
    assert result["new_filename"] == "found.pdf"


def test_check_duplicate_propagates_os_error(tmp_path: Path):
    """A read failure must not be misreported as 'not a duplicate'."""
    history_file = tmp_path / "history.jsonl"
    history_file.touch()
    orig_open = open

    def guarded_open(file, *args, **kwargs):
        if str(file) == str(history_file):
            raise OSError("Read error")
        return orig_open(file, *args, **kwargs)

    with patch("builtins.open", guarded_open), pytest.raises(OSError):
        check_duplicate("somehash", history_file)


def test_check_duplicate_reports_an_app_folder_that_cannot_be_opened(tmp_path: Path):
    with (
        patch.object(Path, "stat", side_effect=PermissionError("denied")),
        pytest.raises(PermissionError),
    ):
        check_duplicate("somehash", tmp_path / "history.jsonl")


def test_check_duplicate_ignores_undone(tmp_path: Path):
    hist = tmp_path / "history.jsonl"
    h = "a" * 64
    r1 = {"sha256": h, "status": "SUCCESS"}
    r2 = {"sha256": h, "status": "UNDONE"}
    hist.write_text(f"{json.dumps(r1)}\n{json.dumps(r2)}\n")
    assert check_duplicate(h, hist) is None


def test_check_duplicate_ignores_own_routing_record(tmp_path: Path):
    hist = tmp_path / "history.jsonl"
    own = tmp_path / "review" / "scan.pdf"
    own.parent.mkdir()
    own.touch()
    h = "a" * 64
    record = {"sha256": h, "status": "SUCCESS", "destination_path": str(own)}
    hist.write_text(json.dumps(record) + "\n", encoding="utf-8")
    assert check_duplicate(h, hist) is not None
    # A review item is not a duplicate of its own routing record.
    assert check_duplicate(h, hist, ignore_path=own) is None


def test_check_duplicate_ignore_path_still_finds_other_files(tmp_path: Path):
    hist = tmp_path / "history.jsonl"
    own = tmp_path / "review" / "scan.pdf"
    other = tmp_path / "filed" / "prior.pdf"
    own.parent.mkdir()
    other.parent.mkdir()
    own.touch()
    other.touch()
    h = "a" * 64
    record = {"sha256": h, "status": "SUCCESS", "destination_path": str(other)}
    hist.write_text(json.dumps(record) + "\n", encoding="utf-8")
    assert check_duplicate(h, hist, ignore_path=own) is not None


def test_compute_file_sha256_invalid_chunk_size(tmp_path: Path):
    test_file = tmp_path / "doc.pdf"
    test_file.write_bytes(b"content")

    with pytest.raises(ValueError, match="chunk_size must be greater than 0"):
        compute_file_sha256(test_file, chunk_size=0)

    with pytest.raises(ValueError, match="chunk_size must be greater than 0"):
        compute_file_sha256(test_file, chunk_size=-1024)


def test_check_duplicate_read_error_is_not_misread_as_no_duplicate(tmp_path: Path):
    hist = tmp_path / "history.jsonl"
    h = "a" * 64
    hist.write_text(json.dumps({"sha256": h, "status": "SUCCESS"}) + "\n")

    class FaultyFile(io.BytesIO):
        def read(self, *args):
            raise OSError("I/O device detached mid-read")

    orig_open = open

    def guarded_open(file, *args, **kwargs):
        if str(file) == str(hist):
            return FaultyFile()
        return orig_open(file, *args, **kwargs)

    with patch("builtins.open", guarded_open), pytest.raises(OSError):
        check_duplicate(h, hist)


def test_check_duplicate_sees_a_row_that_was_half_written_at_the_last_check(
    tmp_path: Path,
):
    hist = tmp_path / "history.jsonl"
    first, second = "a" * 64, "b" * 64
    row = json.dumps({"sha256": second, "status": "SUCCESS"})
    hist.write_text(
        json.dumps({"sha256": first, "status": "SUCCESS"}) + "\n" + row[:40]
    )
    assert check_duplicate(second, hist) is None

    with open(hist, "a", encoding="utf-8") as f:
        f.write(row[40:] + "\n")

    assert check_duplicate(second, hist)["sha256"] == second
    assert check_duplicate(first, hist)["sha256"] == first


def test_check_duplicate_incremental_cache_handles_append_and_truncation(
    tmp_path: Path,
):
    """Tail cache reads only appended bytes and rebuilds cleanly on truncation."""
    from scansort.pipeline.hasher import _clear_duplicate_cache

    _clear_duplicate_cache()
    hist = tmp_path / "history.jsonl"
    hist.write_text(
        json.dumps({"sha256": "h1", "status": "SUCCESS", "destination": "/a.pdf"})
        + "\n",
        encoding="utf-8",
    )
    assert check_duplicate("h1", hist)["destination"] == "/a.pdf"
    assert check_duplicate("h2", hist) is None

    # Append second record and mark first UNDONE
    with open(hist, "a", encoding="utf-8") as f:
        f.write(
            json.dumps({"sha256": "h1", "status": "UNDONE", "destination": "/a.pdf"})
            + "\n"
        )
        f.write(
            json.dumps({"sha256": "h2", "status": "SUCCESS", "destination": "/b.pdf"})
            + "\n"
        )

    assert check_duplicate("h1", hist) is None
    assert check_duplicate("h2", hist)["destination"] == "/b.pdf"

    # Truncate/rewrite file smaller than prior size -> cache must rebuild
    hist.write_text(
        json.dumps({"sha256": "h3", "status": "SUCCESS", "destination": "/c.pdf"})
        + "\n",
        encoding="utf-8",
    )
    assert check_duplicate("h2", hist) is None
    assert check_duplicate("h3", hist)["destination"] == "/c.pdf"


def _write_rows(hist: Path, *rows: dict) -> None:
    hist.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_check_duplicate_does_not_count_a_parked_extra_copy(tmp_path: Path):
    hist = tmp_path / "history.jsonl"
    waiting = tmp_path / "review" / "scan.pdf"
    h = "a" * 64
    _write_rows(
        hist,
        {"sha256": h, "status": "SUCCESS", "destination_path": str(waiting)},
        {
            "sha256": h,
            "status": "DUPLICATE",
            "destination_path": str(tmp_path / "Duplicates" / "again.pdf"),
        },
    )
    assert check_duplicate(h, hist)["status"] == "SUCCESS"
    assert check_duplicate(h, hist, ignore_path=waiting) is None


def test_check_duplicate_does_not_count_a_dismissed_scan(tmp_path: Path):
    hist = tmp_path / "history.jsonl"
    h = "a" * 64
    _write_rows(
        hist, {"sha256": h, "status": "SUCCESS"}, {"sha256": h, "status": "DISMISSED"}
    )
    assert check_duplicate(h, hist) is None


@pytest.mark.parametrize(("deleted", "is_duplicate"), [("copy", True), ("own", False)])
def test_check_duplicate_keeps_the_filing_when_an_extra_copy_is_dismissed(
    tmp_path: Path, deleted: str, is_duplicate: bool
):
    hist = tmp_path / "history.jsonl"
    filed = tmp_path / "own.pdf"
    h = "a" * 64
    _write_rows(
        hist,
        {"sha256": h, "status": "SUCCESS", "destination_path": str(filed)},
        {
            "sha256": h,
            "status": "DISMISSED",
            "original_path": str(tmp_path / f"{deleted}.pdf"),
            "destination_path": "",
        },
    )
    assert (check_duplicate(h, hist) is not None) is is_duplicate


@pytest.mark.parametrize(
    ("recorded_name", "still_there", "is_duplicate"),
    [("scan.pdf", False, False), ("scan.pdf", True, True), ("other.pdf", False, True)],
)
def test_check_duplicate_recognises_the_own_row_after_a_move_by_hand(
    tmp_path: Path, recorded_name: str, still_there: bool, is_duplicate: bool
):
    hist = tmp_path / "history.jsonl"
    recorded = tmp_path / "Finances" / recorded_name
    recorded.parent.mkdir()
    if still_there:
        recorded.touch()
    h = "a" * 64
    _write_rows(
        hist, {"sha256": h, "status": "SUCCESS", "destination_path": str(recorded)}
    )

    found = check_duplicate(h, hist, ignore_path=tmp_path / "review" / "scan.pdf")

    assert (found is not None) is is_duplicate


def test_check_duplicate_survives_a_byte_that_is_not_utf8(tmp_path: Path):
    hist = tmp_path / "history.jsonl"
    h = "a" * 64
    hist.write_bytes(
        json.dumps({"sha256": h, "status": "SUCCESS"}).encode()
        + b'\n{"sha256": "\xe9", "status": "SUCCESS"\n'
    )
    assert check_duplicate(h, hist)["sha256"] == h
    assert check_duplicate("b" * 64, hist) is None


def test_check_duplicate_skips_lines_that_are_no_record(tmp_path: Path):
    hist = tmp_path / "history.jsonl"
    h = "a" * 64
    row = json.dumps({"sha256": h, "status": "SUCCESS"})
    hist.write_text(f'["{h}"]\n"{h}"\nnull\n{row}\n', encoding="utf-8")
    assert check_duplicate(h, hist) == {"sha256": h, "status": "SUCCESS"}


@pytest.mark.parametrize(("folder", "is_duplicate"), [("Bills", True), ("", False)])
def test_check_duplicate_counts_a_backfilled_file_only_inside_documents(
    tmp_path: Path, folder: str, is_duplicate: bool
):
    """``scansort ocr-backfill`` can also rewrite a file that was never filed."""
    hist = tmp_path / "history.jsonl"
    pdf = tmp_path / "bill.pdf"
    pdf.write_bytes(b"%PDF-1.4 with a text layer")
    h = compute_file_sha256(pdf)
    _write_rows(
        hist,
        {
            "sha256": h,
            "status": "OCR_BACKFILLED",
            "destination_folder": folder,
            "destination_path": str(pdf),
        },
    )
    assert (check_duplicate(h, hist) is not None) is is_duplicate


@pytest.mark.parametrize(
    ("status", "source", "is_filed"),
    [
        ("SUCCESS", "scan.pdf", True),
        ("COLLISION_RENAMED", "scan.pdf", True),
        ("UNDONE", "scan.pdf", False),
        ("SUCCESS", "other.pdf", False),
        ("SUCCESS", "", False),
    ],
)
def test_find_recorded_filing_needs_the_newest_row_of_this_scan(
    tmp_path: Path, status: str, source: str, is_filed: bool
):
    hist = tmp_path / "history.jsonl"
    scan, first, second = (tmp_path / n for n in ("scan.pdf", "1.pdf", "2.pdf"))
    h = "a" * 64
    _write_rows(
        hist,
        {
            "sha256": h,
            "status": "SUCCESS",
            "original_path": str(scan),
            "destination_path": str(first),
        },
        {
            "sha256": h,
            "status": status,
            "original_path": str(tmp_path / source) if source else "",
            "destination_path": str(second),
        },
    )
    assert find_recorded_filing(h, hist, scan) == (second if is_filed else None)
    assert find_recorded_filing("b" * 64, hist, scan) is None


@pytest.mark.parametrize(
    ("undone", "still_filed"),
    [
        (["Insurance"], "Review"),
        (["Insurance", "Review"], None),
        (["Review"], "Insurance"),
    ],
)
def test_check_duplicate_undo_cancels_only_the_filing_it_took_back(
    tmp_path: Path, undone: list[str], still_filed: str | None
):
    hist = tmp_path / "history.jsonl"
    h = "a" * 64
    paths = {f: str(tmp_path / f / "scan.pdf") for f in ("Review", "Insurance")}
    _write_rows(
        hist,
        {"sha256": h, "status": "SUCCESS", "destination_path": paths["Review"]},
        {"sha256": h, "status": "REVIEWED", "destination_path": paths["Insurance"]},
        *(
            {"sha256": h, "status": "UNDONE", "destination_path": paths[f]}
            for f in undone
        ),
    )
    found = check_duplicate(h, hist)
    assert (found and found["destination_path"]) == paths.get(still_filed)


@pytest.mark.parametrize(
    ("restored", "is_filed"), [("a.pdf", True), ("a_1.pdf", False)]
)
def test_check_duplicate_after_the_undo_of_a_review_filing(
    tmp_path: Path, restored: str, is_filed: bool
):
    """If the old name was taken, the file with that name is another document."""
    hist = tmp_path / "history.jsonl"
    h = "a" * 64
    waiting = tmp_path / "a.pdf"
    waiting.touch()
    reviewed = {
        "sha256": h,
        "original_path": str(waiting),
        "destination_path": str(tmp_path / "Bills" / "260901_Bill.pdf"),
    }
    _write_rows(
        hist,
        {"sha256": h, "status": "SUCCESS", "destination_path": str(waiting)},
        reviewed | {"status": "REVIEWED"},
        reviewed | {"status": "UNDONE", "restored_path": str(tmp_path / restored)},
    )
    found = check_duplicate(h, hist, docs_root=tmp_path)
    assert (found is not None) is is_filed


def test_check_duplicate_forgets_the_place_that_a_review_filing_has_emptied(
    tmp_path: Path,
):
    """Names in the review folder are used again and again."""
    hist = tmp_path / "history.jsonl"
    h = "a" * 64
    waiting = tmp_path / "_Review_Needed" / "260901_Scan.pdf"
    waiting.parent.mkdir()
    waiting.touch()  # another document by now
    deleted = tmp_path / "Bills" / "260901_Bill.pdf"
    _write_rows(
        hist,
        {"sha256": h, "status": "SUCCESS", "destination_path": str(waiting)},
        {
            "sha256": h,
            "status": "REVIEWED",
            "original_path": str(waiting),
            "destination_path": str(deleted),
        },
    )
    assert check_duplicate(h, hist, docs_root=tmp_path) is None


def test_check_duplicate_finds_an_older_filing_that_still_exists(tmp_path: Path):
    """The newer copy was filed anyway and deleted by hand later."""
    hist = tmp_path / "history.jsonl"
    h = "a" * 64
    kept = tmp_path / "Bills" / "260901_Bill.pdf"
    kept.parent.mkdir()
    kept.touch()
    deleted = tmp_path / "Taxes" / "260901_Second.pdf"
    _write_rows(
        hist,
        {"sha256": h, "status": "SUCCESS", "destination_path": str(kept)},
        {"sha256": h, "status": "REVIEWED", "destination_path": str(deleted)},
    )

    found = check_duplicate(h, hist, docs_root=tmp_path)
    assert found["destination_path"] == str(kept)
    kept.unlink()
    assert check_duplicate(h, hist, docs_root=tmp_path) is None


@pytest.mark.parametrize(("folder", "is_filed"), [("Duplicates", False), ("Tax", True)])
def test_check_duplicate_ignores_a_parked_copy_of_a_deleted_filing(
    tmp_path: Path, folder: str, is_filed: bool
):
    hist = tmp_path / "history.jsonl"
    h = "a" * 64
    recorded = tmp_path / "Bills" / "scan.pdf"  # deleted by hand
    other = tmp_path / folder / recorded.name
    other.parent.mkdir()
    other.touch()
    _write_rows(
        hist, {"sha256": h, "status": "SUCCESS", "destination_path": str(recorded)}
    )
    found = check_duplicate(h, hist, docs_root=tmp_path)
    assert (found is not None) is is_filed


def test_check_duplicate_reads_a_last_line_without_a_line_break(tmp_path: Path):
    hist = tmp_path / "history.jsonl"
    h = "a" * 64
    hist.write_text(json.dumps({"sha256": h, "status": "SUCCESS"}), encoding="utf-8")
    assert check_duplicate(h, hist) == {"sha256": h, "status": "SUCCESS"}


def test_find_recorded_filing_ignores_the_digest_of_the_filed_pdf(tmp_path: Path):
    """A copy of the filed PDF under the name of the scan is not that scan."""
    hist = tmp_path / "history.jsonl"
    scan, filed = tmp_path / "scan.pdf", tmp_path / "260901_Bill.pdf"
    _write_rows(
        hist,
        {
            "sha256": "a" * 64,
            "filed_sha256": "b" * 64,
            "status": "SUCCESS",
            "original_path": str(scan),
            "destination_path": str(filed),
        },
    )
    assert find_recorded_filing("a" * 64, hist, scan) == filed
    assert find_recorded_filing("b" * 64, hist, scan) is None
