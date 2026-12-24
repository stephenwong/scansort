"""Unit tests for scansort.hasher module."""

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from scansort.pipeline.hasher import check_duplicate, compute_file_sha256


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


def test_check_duplicate_mid_stream_os_error_returns_none(tmp_path: Path):
    hist = tmp_path / "history.jsonl"
    h = "a" * 64
    r1 = {"sha256": h, "status": "SUCCESS"}
    hist.write_text(f"{json.dumps(r1)}\n")

    class FaultyFile:
        def __init__(self):
            self.lines = [json.dumps(r1) + "\n"]
            self.iterated = 0

        def __iter__(self):
            return self

        def __next__(self):
            if self.iterated == 0:
                self.iterated += 1
                return self.lines[0]
            raise OSError("I/O device detached mid-read")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    orig_open = open

    def guarded_open(file, *args, **kwargs):
        if str(file) == str(hist):
            return FaultyFile()
        return orig_open(file, *args, **kwargs)

    with patch("builtins.open", guarded_open), pytest.raises(OSError):
        # Mid-stream error must surface, not be misread as "no duplicate".
        check_duplicate(h, hist)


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
