"""Unit tests for scansort.dispatcher module."""

from pathlib import Path
from unittest.mock import patch

import pytest

from scansort.classification.models import DocumentClassification
from scansort.core.config import AppConfig
from scansort.pipeline.dispatcher import (
    dispatch_file,
    filing_outcome,
    resolve_destination_dir,
    resolve_duplicates_dir,
)


def test_resolve_destination_dir_valid_and_review_fallback(tmp_path: Path):
    docs_root = tmp_path / "Documents"
    docs_root.mkdir()

    assert (
        resolve_destination_dir(docs_root, "Utilities/Electricity")
        == (docs_root / "Utilities" / "Electricity").resolve()
    )

    review_dir = (docs_root / "_Review_Needed").resolve()
    for empty_target in ["", "/", "\\", ".", "///"]:
        assert resolve_destination_dir(docs_root, empty_target) == review_dir


def test_resolve_destination_dir_blocks_unsafe_targets(tmp_path: Path):
    docs_root = tmp_path / "Documents"
    docs_root.mkdir()

    for traversal in ["../../Escaped", "Sub/../../Escaped", "C:\\Drive", ".."]:
        dest = resolve_destination_dir(docs_root, traversal)
        assert dest == (docs_root / "_Review_Needed").resolve()
        assert dest.is_relative_to(docs_root.resolve())


def test_resolve_destination_dir_symlink_to_root_falls_back(tmp_path: Path):
    docs_root = tmp_path / "Documents"
    docs_root.mkdir()
    link = docs_root / "loop"
    try:
        link.symlink_to(docs_root, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment")

    # A target that resolves to the documents root itself must route to Review_Needed
    assert (
        resolve_destination_dir(docs_root, "loop")
        == (docs_root / "_Review_Needed").resolve()
    )


def test_resolve_duplicates_dir_default_and_custom_fallback(tmp_path: Path):
    docs_root = tmp_path / "Documents"
    docs_root.mkdir()

    default_dup_dir = (docs_root / "_Review_Needed" / "Duplicates").resolve()
    assert resolve_duplicates_dir(docs_root, "") == default_dup_dir
    assert resolve_duplicates_dir(docs_root, ".") == default_dup_dir
    assert resolve_duplicates_dir(docs_root, "///") == default_dup_dir

    assert (
        resolve_duplicates_dir(docs_root, "Taxes")
        == (docs_root / "Taxes" / "Duplicates").resolve()
    )
    assert (
        resolve_duplicates_dir(docs_root, "Taxes/2026")
        == (docs_root / "Taxes" / "2026" / "Duplicates").resolve()
    )


def test_resolve_duplicates_dir_unsafe_fallback_uses_review(tmp_path: Path):
    docs_root = tmp_path / "Documents"
    docs_root.mkdir()

    for fallback in ["../../Escaped_Fallback", "C:\\Escaped"]:
        dup_dir = resolve_duplicates_dir(docs_root, fallback)
        assert dup_dir == (docs_root / "_Review_Needed" / "Duplicates").resolve()
        assert dup_dir.is_relative_to(docs_root.resolve())


def test_resolve_duplicates_dir_symlink_escape_falls_back(tmp_path: Path):
    docs_root = tmp_path / "Documents"
    docs_root.mkdir()
    link = docs_root / "escape"
    try:
        link.symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment")

    # A fallback that resolves outside docs_root must route to Review_Needed
    dup_dir = resolve_duplicates_dir(docs_root, "escape")
    assert dup_dir == (docs_root / "_Review_Needed" / "Duplicates").resolve()
    assert dup_dir.is_relative_to(docs_root.resolve())


def test_resolve_destination_dir_review_symlink_escape_raises(tmp_path: Path):
    docs_root = tmp_path / "Documents"
    docs_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    review = docs_root / "_Review_Needed"
    try:
        review.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment")

    # Even the fallback must never resolve outside documents_root.
    with pytest.raises(ValueError, match="documents root"):
        resolve_destination_dir(docs_root, "")
    with pytest.raises(ValueError, match="documents root"):
        resolve_destination_dir(docs_root, "../Escaped")

    # The other folders stay usable.
    expected = docs_root.resolve() / "Utilities"
    assert resolve_destination_dir(docs_root, "Utilities") == expected


def test_resolve_duplicates_dir_duplicates_symlink_escape_raises(tmp_path: Path):
    docs_root = tmp_path / "Documents"
    docs_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (docs_root / "_Review_Needed").mkdir()
    dup = docs_root / "_Review_Needed" / "Duplicates"
    try:
        dup.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment")

    # A symlinked Duplicates child must not redirect duplicates outside the root.
    with pytest.raises(ValueError, match="documents root"):
        resolve_duplicates_dir(docs_root, "")


def test_dispatch_file_atomic_move(tmp_path: Path):
    source_dir = tmp_path / "Inbox"
    source_dir.mkdir()
    docs_root = tmp_path / "Documents"
    docs_root.mkdir()

    source_file = source_dir / "scan001.pdf"
    source_file.write_bytes(b"%PDF-1.4 test data")

    meta = DocumentClassification(
        document_date="260901",
        description="Origin_Energy_Bill",
        target_folder="Utilities/Electricity",
        confidence=0.95,
        summary="Electricity bill",
    )

    final_path = dispatch_file(
        source_path=source_file,
        docs_root=docs_root,
        classification=meta,
    )

    assert not source_file.exists()
    assert final_path.exists()
    assert (
        final_path
        == docs_root / "Utilities" / "Electricity" / "260901_Origin_Energy_Bill.pdf"
    )
    assert final_path.read_bytes() == b"%PDF-1.4 test data"


@pytest.mark.parametrize("empty_target", ["", "/", "\\", ".", "///"])
def test_dispatch_empty_or_root_target_routes_to_review(
    tmp_path: Path, empty_target: str
):
    docs_root = tmp_path / "Documents"
    docs_root.mkdir()
    src = tmp_path / "scan.pdf"
    src.write_bytes(b"%PDF-1.4")

    meta = DocumentClassification(
        document_date="260901",
        description="Doc",
        target_folder=empty_target,
    )
    dest = dispatch_file(src, docs_root, meta)
    assert "_Review_Needed" in str(dest)
    assert dest.resolve().is_relative_to(docs_root.resolve())


def test_dispatch_blocks_path_traversal(tmp_path: Path):
    docs_root = tmp_path / "Documents"
    docs_root.mkdir()
    src = tmp_path / "scan.pdf"
    src.write_bytes(b"%PDF-1.4")
    meta = DocumentClassification(
        document_date="260901",
        description="Escape",
        target_folder="_Review_Needed/../../Escaped",
    )
    dest = dispatch_file(src, docs_root, meta)
    assert dest.resolve().is_relative_to(docs_root.resolve())
    assert "_Review_Needed" in str(dest)


def test_dispatch_file_move_os_error_cleans_up_destination(tmp_path: Path):
    docs_root = tmp_path / "Documents"
    docs_root.mkdir()
    src = tmp_path / "scan.pdf"
    src.write_bytes(b"%PDF-1.4")
    meta = DocumentClassification(
        document_date="260901",
        description="Doc",
        target_folder="_Review_Needed",
    )

    def fake_move_fail(src_path, dst_path):
        Path(dst_path).write_bytes(b"partial-data")
        raise OSError("Cross-device link failure")

    with (
        patch("scansort.core.fs.os.replace", side_effect=OSError(18, "other drive")),
        patch("scansort.core.fs._copy_complete", side_effect=fake_move_fail),
        pytest.raises(OSError, match="Cross-device"),
    ):
        dispatch_file(src, docs_root, meta)

    target_file = docs_root / "_Review_Needed" / "260901_Doc.pdf"
    assert not target_file.exists()


def test_dispatch_file_cleanup_failure_does_not_mask_move_error(tmp_path: Path):
    """F72: a failing cleanup unlink must not replace the original move error."""
    docs_root = tmp_path / "Documents"
    docs_root.mkdir()
    src = tmp_path / "scan.pdf"
    src.write_bytes(b"%PDF-1.4")
    meta = DocumentClassification(
        document_date="260901",
        description="Doc",
        target_folder="_Review_Needed",
    )

    def fake_move_fail(*_args, **_kwargs):
        raise OSError("Cross-device link failure")

    def fake_unlink(_self, missing_ok=False):  # noqa: ARG001
        raise PermissionError("locked by antivirus")

    with (
        patch("scansort.core.fs.os.replace", side_effect=OSError(18, "other drive")),
        patch("scansort.core.fs._copy_complete", side_effect=fake_move_fail),
        patch.object(Path, "unlink", fake_unlink),
        pytest.raises(OSError, match="Cross-device"),
    ):
        dispatch_file(src, docs_root, meta)


def test_dispatch_file_without_lock_logs_contract(tmp_path: Path, caplog):
    """F71: calling without a lock logs that the caller must already hold it."""
    import logging

    docs_root = tmp_path / "Documents"
    docs_root.mkdir()
    src = tmp_path / "scan.pdf"
    src.write_bytes(b"%PDF-1.4")
    meta = DocumentClassification(
        document_date="260901",
        description="Doc",
        target_folder="_Review_Needed",
    )

    with caplog.at_level(logging.DEBUG, logger="scansort.pipeline.dispatcher"):
        dispatch_file(src, docs_root, meta, lock_path=None)

    assert any("caller must hold" in record.message for record in caplog.records)


@pytest.mark.parametrize(
    ("folder", "dry_run", "expected"),
    [
        ("Finances", False, "filed"),
        ("To Review", False, "review"),
        ("To Review/Blank_Scans", False, "review"),
        ("To Review/Duplicates", False, "duplicate"),
        ("Finances", True, "dry run"),
    ],
)
def test_filing_outcome_names_what_happened(
    tmp_path: Path, folder: str, dry_run: bool, expected: str
):
    config = AppConfig(
        documents_root=tmp_path / "Documents",
        watch_folder=tmp_path / "Scans",
        fallback_folder="To Review",
        dry_run=dry_run,
    )
    dest = config.documents_root / folder / "260901_Bill.pdf"
    assert filing_outcome(config, dest) == expected


@pytest.mark.parametrize(
    ("linked", "folder", "expected"),
    [
        ("_Review_Needed", "Finances", "filed"),
        ("_Review_Needed/Duplicates", "Finances", "filed"),
        ("_Review_Needed/Duplicates", "_Review_Needed", "review"),
    ],
)
def test_filing_outcome_when_a_review_folder_leads_out_of_documents(
    tmp_path: Path, linked: str, folder: str, expected: str
):
    config = AppConfig(
        documents_root=tmp_path / "Documents", watch_folder=tmp_path / "Scans"
    )
    outside = tmp_path / "Outside"
    outside.mkdir()
    link = config.documents_root / linked
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment")

    dest = config.documents_root / folder / "260901_Bill.pdf"
    assert filing_outcome(config, dest) == expected
