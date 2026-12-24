"""Unit tests for scansort.classification.doctor (Taxonomy Doctor)."""

import difflib
import json
import shutil
import threading
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from scansort.classification.doctor import (
    ACTION_CREATE_FOLDER,
    ACTION_DELETE_EMPTY,
    ACTION_MERGE_INTO,
    ACTION_NONE,
    KIND_GHOST_FOLDER,
    KIND_NEAR_DUPLICATE,
    KIND_OVERBROAD_FOLDER,
    KIND_REVIEW_CLUSTER,
    SEVERITY_LOW,
    SEVERITY_MEDIUM,
    DoctorFinding,
    apply_doctor_action,
    load_history_for_doctor,
    render_doctor_report,
    run_doctor,
)
from scansort.classification.memory import MemoryStore, memory_db_path_for
from scansort.core.config import AppConfig
from scansort.pipeline.review import (
    ReviewItem,
    file_reviewed_item,
    get_review_queue,
)

# A folder that a test creates is new; ghost checks have to look back from later.
NEXT_YEAR = datetime.now(UTC) + timedelta(days=365)


def _make_config(tmp_path: Path, **overrides) -> AppConfig:
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Documents"
    inbox.mkdir(exist_ok=True)
    docs.mkdir(exist_ok=True)
    return AppConfig(watch_folder=inbox, documents_root=docs, **overrides)


def _record(
    folder: str,
    *,
    status: str = "SUCCESS",
    doc_type: str = "Invoice",
    summary: str = "",
    timestamp: str = "2026-09-01T00:00:00+00:00",
    path: str = "",
) -> dict:
    return {
        "destination_folder": folder,
        "destination_path": path,
        "status": status,
        "document_type": doc_type,
        "summary": summary or f"{doc_type} for {folder}",
        "timestamp": timestamp,
    }


def _write_history(tmp_path: Path, records: list[dict]) -> Path:
    path = tmp_path / "history.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _review_item(
    tmp_path: Path,
    name: str,
    *,
    suggested: str = "",
    summary: str = "",
    doc_type: str = "Other",
) -> ReviewItem:
    file = tmp_path / name
    file.write_bytes(b"%PDF-1.4")
    return ReviewItem(
        file_path=file,
        filename=name,
        file_size_bytes=8,
        modified_time=0.0,
        summary=summary,
        suggested_folder=suggested,
        document_type=doc_type,
    )


def _proposed_folders(tmp_path: Path, cfg: AppConfig, **item) -> list[str]:
    """Folders the Doctor proposes for three review items of the same kind."""
    items = [_review_item(tmp_path, f"scan{i}.pdf", **item) for i in range(3)]
    report = run_doctor(
        cfg, history_path=_write_history(tmp_path, []), review_items=items
    )
    return [f.target_folder for f in report.findings if f.kind == KIND_REVIEW_CLUSTER]


def _merge_finding(loser: str, winner: str) -> DoctorFinding:
    return DoctorFinding(
        kind=KIND_NEAR_DUPLICATE,
        severity=SEVERITY_MEDIUM,
        message="",
        action=ACTION_MERGE_INTO,
        primary_folder=loser,
        target_folder=winner,
    )


def test_name_near_duplicates_flagged_with_winner_by_filings(tmp_path: Path):
    cfg = _make_config(tmp_path)
    docs = cfg.documents_root
    (docs / "Bill").mkdir()
    (docs / "Bills").mkdir()
    records = [_record("Bill") for _ in range(3)]
    history = _write_history(tmp_path, records)

    report = run_doctor(cfg, history_path=history, review_items=[])

    dupes = [f for f in report.findings if f.kind == KIND_NEAR_DUPLICATE]
    assert len(dupes) == 1
    finding = dupes[0]
    assert finding.action == ACTION_MERGE_INTO
    assert finding.target_folder == "Bill"
    assert finding.primary_folder == "Bills"
    assert finding.detail["name_similarity"] >= 0.85


def test_semantically_similar_folders_are_advisory_not_mergeable(tmp_path: Path):
    cfg = _make_config(tmp_path)
    docs = cfg.documents_root
    (docs / "Bills" / "Power").mkdir(parents=True)
    (docs / "Utilities" / "Electricity").mkdir(parents=True)
    records = [
        _record(
            "Bills/Power",
            summary="Electricity bill from Origin Energy",
            doc_type="Invoice",
        )
        for _ in range(3)
    ] + [
        _record(
            "Utilities/Electricity",
            summary="Electricity bill from Origin Energy",
            doc_type="Invoice",
        )
        for _ in range(3)
    ]
    history = _write_history(tmp_path, records)

    report = run_doctor(cfg, history_path=history, review_items=[])

    advisory = [f for f in report.findings if f.kind == KIND_NEAR_DUPLICATE]
    assert len(advisory) == 1
    assert advisory[0].action == ACTION_NONE
    assert advisory[0].detail["profile_similarity"] >= 0.75


def test_ghost_folders_flagged_quiet_and_never_filed(tmp_path: Path):
    cfg = _make_config(tmp_path)
    docs = cfg.documents_root
    (docs / "OldArchive").mkdir()
    (docs / "Recent").mkdir()
    (docs / "Active").mkdir()
    now = NEXT_YEAR
    records = [
        _record("Recent", timestamp=(now - timedelta(days=240)).isoformat()),
        _record("Active", timestamp=(now - timedelta(days=3)).isoformat()),
    ]
    history = _write_history(tmp_path, records)

    report = run_doctor(cfg, history_path=history, review_items=[], now=now)
    ghosts = {
        f.primary_folder: f for f in report.findings if f.kind == KIND_GHOST_FOLDER
    }

    assert set(ghosts) == {"OldArchive", "Recent"}
    assert ghosts["OldArchive"].action == ACTION_DELETE_EMPTY
    assert ghosts["Recent"].severity == SEVERITY_MEDIUM
    assert ghosts["OldArchive"].severity == SEVERITY_LOW


def test_parent_folder_is_active_when_descendant_filed(tmp_path: Path):
    cfg = _make_config(tmp_path)
    docs = cfg.documents_root
    (docs / "Finances" / "Banking").mkdir(parents=True)
    now = datetime(2026, 9, 12, tzinfo=UTC)
    history = _write_history(
        tmp_path, [_record("Finances/Banking", timestamp=now.isoformat())]
    )

    report = run_doctor(cfg, history_path=history, review_items=[], now=now)
    ghost_folders = {
        f.primary_folder for f in report.findings if f.kind == KIND_GHOST_FOLDER
    }
    assert "Finances" not in ghost_folders
    assert "Finances/Banking" not in ghost_folders


def test_overbroad_catch_all_folder_flagged(tmp_path: Path):
    cfg = _make_config(tmp_path)
    (cfg.documents_root / "Misc").mkdir()
    records = [
        _record("Misc", doc_type="Invoice"),
        _record("Misc", doc_type="Statement"),
        _record("Misc", doc_type="Receipt"),
        _record("Misc", doc_type="Letter"),
        _record("Misc", doc_type="Medical"),
    ]
    history = _write_history(tmp_path, records)

    report = run_doctor(cfg, history_path=history, review_items=[])
    overbroad = [f for f in report.findings if f.kind == KIND_OVERBROAD_FOLDER]
    assert len(overbroad) == 1
    assert overbroad[0].primary_folder == "Misc"
    assert overbroad[0].action == ACTION_NONE
    assert overbroad[0].detail["total_filings"] == 5


def test_overbroad_not_flagged_when_dominant_type(tmp_path: Path):
    cfg = _make_config(tmp_path)
    (cfg.documents_root / "Misc").mkdir()
    records = [
        _record("Misc", doc_type="Invoice"),
        _record("Misc", doc_type="Invoice"),
        _record("Misc", doc_type="Invoice"),
        _record("Misc", doc_type="Invoice"),
        _record("Misc", doc_type="Receipt"),
    ]
    history = _write_history(tmp_path, records)

    report = run_doctor(cfg, history_path=history, review_items=[])
    assert not [f for f in report.findings if f.kind == KIND_OVERBROAD_FOLDER]


def test_review_cluster_from_suggested_folder_proposes_creation(tmp_path: Path):
    cfg = _make_config(tmp_path)
    items = [
        _review_item(tmp_path, f"pet{i}.pdf", suggested="Finances/Insurance/Pet")
        for i in range(3)
    ]

    report = run_doctor(
        cfg, history_path=_write_history(tmp_path, []), review_items=items
    )
    clusters = [f for f in report.findings if f.kind == KIND_REVIEW_CLUSTER]

    assert len(clusters) == 1
    assert clusters[0].action == ACTION_CREATE_FOLDER
    assert clusters[0].target_folder == "Finances/Insurance/Pet"
    assert clusters[0].detail["review_count"] == 3


def test_review_cluster_from_unsuggested_summaries_derives_name(tmp_path: Path):
    cfg = _make_config(tmp_path)
    items = [
        _review_item(tmp_path, f"pet{i}.pdf", summary="Pet insurance premium renewal")
        for i in range(3)
    ]

    report = run_doctor(
        cfg, history_path=_write_history(tmp_path, []), review_items=items
    )
    clusters = [f for f in report.findings if f.kind == KIND_REVIEW_CLUSTER]

    assert len(clusters) == 1
    assert clusters[0].target_folder == "Pet_Insurance"
    assert clusters[0].keywords


def test_review_cluster_below_min_size_not_proposed(tmp_path: Path):
    cfg = _make_config(tmp_path)
    items = [
        _review_item(tmp_path, f"pet{i}.pdf", suggested="Finances/Insurance/Pet")
        for i in range(2)
    ]

    report = run_doctor(
        cfg, history_path=_write_history(tmp_path, []), review_items=items
    )
    assert not [f for f in report.findings if f.kind == KIND_REVIEW_CLUSTER]


def test_review_cluster_for_existing_folder_not_proposed(tmp_path: Path):
    cfg = _make_config(tmp_path)
    (cfg.documents_root / "Finances" / "Insurance" / "Pet").mkdir(parents=True)
    items = [
        _review_item(tmp_path, f"pet{i}.pdf", suggested="Finances/Insurance/Pet")
        for i in range(3)
    ]

    report = run_doctor(
        cfg, history_path=_write_history(tmp_path, []), review_items=items
    )
    assert not [f for f in report.findings if f.kind == KIND_REVIEW_CLUSTER]


def test_review_cluster_ignores_review_folder_subtree_suggestions(tmp_path: Path):
    cfg = _make_config(tmp_path)
    items = [
        _review_item(tmp_path, f"x{i}.pdf", suggested="_Review_Needed/Model_Invented")
        for i in range(3)
    ]

    report = run_doctor(
        cfg, history_path=_write_history(tmp_path, []), review_items=items
    )
    assert not [f for f in report.findings if f.kind == KIND_REVIEW_CLUSTER]


def test_review_cluster_respects_custom_fallback_folder_subtree(tmp_path: Path):
    cfg = _make_config(tmp_path, fallback_folder="_NeedsReview")
    items = [
        _review_item(tmp_path, f"y{i}.pdf", suggested="_NeedsReview/Model")
        for i in range(3)
    ]

    report = run_doctor(
        cfg, history_path=_write_history(tmp_path, []), review_items=items
    )
    assert not [f for f in report.findings if f.kind == KIND_REVIEW_CLUSTER]


def test_run_doctor_report_has_severity_counts_and_serializes(tmp_path: Path):
    cfg = _make_config(tmp_path)
    (cfg.documents_root / "Ghost").mkdir()
    (cfg.documents_root / "Misc").mkdir()
    records = [
        _record("Misc", doc_type=t, timestamp=NEXT_YEAR.isoformat())
        for t in ("Invoice", "Statement", "Receipt", "Letter", "Medical")
    ]
    history = _write_history(tmp_path, records)

    report = run_doctor(cfg, history_path=history, review_items=[], now=NEXT_YEAR)
    payload = report.as_dict()

    assert payload["history_record_count"] == len(records)
    # Ghost (never filed) and over-broad Misc both carry LOW severity.
    assert payload["counts_by_severity"] == {"HIGH": 0, "MEDIUM": 0, "LOW": 2}
    assert {f["kind"] for f in payload["findings"]} == {
        KIND_GHOST_FOLDER,
        KIND_OVERBROAD_FOLDER,
    }
    actionable = report.actionable
    assert [f.primary_folder for f in actionable] == ["Ghost"]


def test_render_doctor_report_empty_and_actionable(tmp_path: Path):
    cfg = _make_config(tmp_path)
    clean = run_doctor(cfg, history_path=_write_history(tmp_path, []), review_items=[])
    assert "no folder-health issues" in render_doctor_report(clean)[0]
    assert clean.actionable == []

    finding = DoctorFinding(
        kind=KIND_NEAR_DUPLICATE,
        severity=SEVERITY_MEDIUM,
        message="dupe",
        action=ACTION_MERGE_INTO,
        primary_folder="Bills",
        target_folder="Bill",
    )
    from scansort.classification.doctor import DoctorReport

    lines = render_doctor_report(DoctorReport(folders=[], findings=[finding]))
    assert any("merge 'Bills' into 'Bill'" in line for line in lines)


def test_load_history_for_doctor_skips_malformed_and_missing(tmp_path: Path):
    missing = tmp_path / "nope.jsonl"
    assert load_history_for_doctor(missing) == []

    path = tmp_path / "history.jsonl"
    path.write_text(
        json.dumps({"status": "SUCCESS"}) + "\nnot-json\n\n",
        encoding="utf-8",
    )
    assert load_history_for_doctor(path) == [{"status": "SUCCESS"}]


@pytest.fixture
def doctor_app_dir(tmp_path: Path):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    with patch(
        "scansort.classification.doctor.get_default_app_dir", return_value=app_dir
    ):
        yield app_dir


def test_apply_create_folder_and_hint(tmp_path: Path, doctor_app_dir: Path):
    cfg = _make_config(tmp_path)
    hints = tmp_path / "folder_hints.json"
    finding = DoctorFinding(
        kind=KIND_REVIEW_CLUSTER,
        severity=SEVERITY_MEDIUM,
        message="",
        action=ACTION_CREATE_FOLDER,
        target_folder="Finances/Insurance/Pet",
        keywords=["pet", "insurance"],
    )

    message = apply_doctor_action(finding, cfg, hints_path=hints)

    assert (cfg.documents_root / "Finances" / "Insurance" / "Pet").is_dir()
    assert "Created" in message
    assert json.loads(hints.read_text(encoding="utf-8")) == {
        "Finances/Insurance/Pet": ["pet", "insurance"]
    }


@pytest.mark.parametrize(
    ("parent", "suggested"),
    [
        ("Gebu\u0308hren", "Geb\u00fchren/Strom"),
        ("\u00a0Finances", "Finances/Strom"),
        ("Finances", "finances/Strom"),
    ],
)
def test_apply_create_folder_uses_the_existing_parent(
    tmp_path: Path, doctor_app_dir: Path, parent: str, suggested: str
):
    """A second parent that looks the same could only be cleaned up by hand."""
    cfg = _make_config(tmp_path)
    (cfg.documents_root / parent / "Tax").mkdir(parents=True)
    items = [
        _review_item(
            tmp_path, f"{i}.pdf", suggested=suggested, summary="Electricity bill"
        )
        for i in range(3)
    ]
    report = run_doctor(
        cfg, history_path=_write_history(tmp_path, []), review_items=items
    )
    (finding,) = [f for f in report.findings if f.kind == KIND_REVIEW_CLUSTER]

    apply_doctor_action(finding, cfg)

    assert [path.name for path in cfg.documents_root.iterdir()] == [parent]
    assert (cfg.documents_root / parent / "Strom").is_dir()


def test_apply_create_folder_idempotent(tmp_path: Path, doctor_app_dir: Path):
    cfg = _make_config(tmp_path)
    (cfg.documents_root / "Existing").mkdir()
    finding = DoctorFinding(
        kind=KIND_REVIEW_CLUSTER,
        severity=SEVERITY_MEDIUM,
        message="",
        action=ACTION_CREATE_FOLDER,
        target_folder="Existing",
    )
    assert "Created" in apply_doctor_action(finding, cfg)
    # A second run against the now-existing folder must also succeed.
    assert "Created" in apply_doctor_action(finding, cfg)
    assert (cfg.documents_root / "Existing").is_dir()


def test_apply_rejects_traversal_and_escaping_targets(
    tmp_path: Path, doctor_app_dir: Path
):
    cfg = _make_config(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()

    for target in ("../outside", "C:/Windows", "/abs"):
        finding = DoctorFinding(
            kind=KIND_REVIEW_CLUSTER,
            severity=SEVERITY_MEDIUM,
            message="",
            action=ACTION_CREATE_FOLDER,
            target_folder=target,
        )
        with pytest.raises(ValueError):
            apply_doctor_action(finding, cfg)


def test_apply_rejects_symlinked_target(tmp_path: Path, doctor_app_dir: Path):
    cfg = _make_config(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = cfg.documents_root / "link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment")

    finding = DoctorFinding(
        kind=KIND_REVIEW_CLUSTER,
        severity=SEVERITY_MEDIUM,
        message="",
        action=ACTION_CREATE_FOLDER,
        target_folder="link",
    )
    with pytest.raises(ValueError):
        apply_doctor_action(finding, cfg)


def test_apply_create_rejects_review_folder_subtree(
    tmp_path: Path, doctor_app_dir: Path
):
    cfg = _make_config(tmp_path)
    finding = DoctorFinding(
        kind=KIND_REVIEW_CLUSTER,
        severity=SEVERITY_MEDIUM,
        message="",
        action=ACTION_CREATE_FOLDER,
        target_folder="_Review_Needed/Model_Invented",
    )
    with pytest.raises(ValueError, match="inside the review folder"):
        apply_doctor_action(finding, cfg)
    assert not (cfg.documents_root / "_Review_Needed" / "Model_Invented").exists()


def test_apply_merge_moves_files_resolves_collisions_and_audits(
    tmp_path: Path, doctor_app_dir: Path
):
    cfg = _make_config(tmp_path)
    loser = cfg.documents_root / "Bills"
    winner = cfg.documents_root / "Bill"
    loser.mkdir()
    winner.mkdir()
    (loser / "a.pdf").write_bytes(b"a")
    (loser / "b.pdf").write_bytes(b"b")
    (winner / "a.pdf").write_bytes(b"existing")
    history = tmp_path / "history.jsonl"

    finding = DoctorFinding(
        kind=KIND_NEAR_DUPLICATE,
        severity=SEVERITY_MEDIUM,
        message="",
        action=ACTION_MERGE_INTO,
        primary_folder="Bills",
        target_folder="Bill",
    )
    message = apply_doctor_action(finding, cfg, history_path=history)

    assert "Merged 2 file(s)" in message
    assert not loser.exists()
    assert (winner / "a.pdf").read_bytes() == b"existing"
    assert (winner / "a_1.pdf").read_bytes() == b"a"
    assert (winner / "b.pdf").read_bytes() == b"b"
    statuses = [
        json.loads(line)["status"]
        for line in history.read_text(encoding="utf-8").splitlines()
    ]
    assert statuses == ["DOCTOR_MERGED", "DOCTOR_MERGED"]


def test_apply_merge_uses_the_name_on_disk(tmp_path: Path, doctor_app_dir: Path):
    """A folder may start with an invisible blank and have a twin without it."""
    cfg = _make_config(tmp_path)
    loser = cfg.documents_root / "\u00a0Tax"
    winner = cfg.documents_root / "Tax"
    loser.mkdir()
    winner.mkdir()
    (loser / "a.pdf").write_bytes(b"a")

    finding = DoctorFinding(
        kind=KIND_NEAR_DUPLICATE,
        severity=SEVERITY_MEDIUM,
        message="",
        action=ACTION_MERGE_INTO,
        primary_folder="\u00a0Tax",
        target_folder="Tax",
    )
    apply_doctor_action(finding, cfg, history_path=tmp_path / "history.jsonl")

    assert [path.name for path in winner.iterdir()] == ["a.pdf"]
    assert not loser.exists()


def test_apply_merge_moves_a_link_to_a_file_next_to_it(
    tmp_path: Path, doctor_app_dir: Path
):
    cfg = _make_config(tmp_path)
    loser = cfg.documents_root / "Bill"
    winner = cfg.documents_root / "Bills"
    loser.mkdir()
    (loser / "a.pdf").write_bytes(b"a")
    try:
        (loser / "latest.pdf").symlink_to("a.pdf")
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment")

    finding = _merge_finding("Bill", "Bills")
    apply_doctor_action(finding, cfg, history_path=tmp_path / "history.jsonl")

    assert not loser.exists()
    assert (winner / "latest.pdf").is_symlink()
    assert (winner / "latest.pdf").read_bytes() == b"a"


def test_apply_merge_refuses_subfolders(tmp_path: Path, doctor_app_dir: Path):
    cfg = _make_config(tmp_path)
    loser = cfg.documents_root / "Bills"
    winner = cfg.documents_root / "Bill"
    (loser / "2026").mkdir(parents=True)
    winner.mkdir()
    finding = DoctorFinding(
        action=ACTION_MERGE_INTO,
        kind=KIND_NEAR_DUPLICATE,
        severity=SEVERITY_MEDIUM,
        message="",
        primary_folder="Bills",
        target_folder="Bill",
    )
    with pytest.raises(ValueError, match="non-file entries"):
        apply_doctor_action(finding, cfg)


def test_apply_merge_refuses_missing_source(tmp_path: Path, doctor_app_dir: Path):
    cfg = _make_config(tmp_path)
    (cfg.documents_root / "Bill").mkdir()
    finding = DoctorFinding(
        action=ACTION_MERGE_INTO,
        kind=KIND_NEAR_DUPLICATE,
        severity=SEVERITY_MEDIUM,
        message="",
        primary_folder="Bills",
        target_folder="Bill",
    )
    with pytest.raises(ValueError, match="no longer exists"):
        apply_doctor_action(finding, cfg)


def test_apply_delete_empty_removes_and_refuses_nonempty(
    tmp_path: Path, doctor_app_dir: Path
):
    cfg = _make_config(tmp_path)
    empty = cfg.documents_root / "Empty"
    full = cfg.documents_root / "Full"
    empty.mkdir()
    full.mkdir()
    (full / "keep.pdf").write_bytes(b"x")

    empty_finding = DoctorFinding(
        action=ACTION_DELETE_EMPTY,
        kind=KIND_GHOST_FOLDER,
        severity=SEVERITY_LOW,
        message="",
        primary_folder="Empty",
    )
    assert "Removed empty folder" in apply_doctor_action(empty_finding, cfg)
    assert not empty.exists()

    full_finding = DoctorFinding(
        action=ACTION_DELETE_EMPTY,
        kind=KIND_GHOST_FOLDER,
        severity=SEVERITY_LOW,
        message="",
        primary_folder="Full",
    )
    with pytest.raises(ValueError, match="not empty"):
        apply_doctor_action(full_finding, cfg)
    assert full.exists()

    missing_finding = DoctorFinding(
        action=ACTION_DELETE_EMPTY,
        kind=KIND_GHOST_FOLDER,
        severity=SEVERITY_LOW,
        message="",
        primary_folder="Gone",
    )
    assert "no longer exists" in apply_doctor_action(missing_finding, cfg)


def test_apply_advisory_and_unknown_actions_raise(tmp_path: Path, doctor_app_dir: Path):
    cfg = _make_config(tmp_path)
    advisory = DoctorFinding(
        action=ACTION_NONE,
        kind=KIND_OVERBROAD_FOLDER,
        severity=SEVERITY_LOW,
        message="",
    )
    with pytest.raises(ValueError, match="advisory"):
        apply_doctor_action(advisory, cfg)

    unknown = DoctorFinding(action="BOGUS", kind="X", severity=SEVERITY_LOW, message="")
    with pytest.raises(ValueError, match="Unsupported"):
        apply_doctor_action(unknown, cfg)


def test_run_doctor_discovers_review_queue_when_not_supplied(tmp_path: Path):
    cfg = _make_config(tmp_path)
    with patch(
        "scansort.pipeline.review.get_review_queue", return_value=[]
    ) as mock_queue:
        report = run_doctor(cfg, history_path=_write_history(tmp_path, []))
    mock_queue.assert_called_once()
    assert report.review_item_count == 0


def test_load_history_for_doctor_reports_an_unreadable_history(tmp_path: Path):
    """Without a history every folder would look like one that was never used."""
    path = tmp_path / "history.jsonl"
    path.write_text("{}\n", encoding="utf-8")
    with (
        patch("builtins.open", side_effect=OSError("locked")),
        pytest.raises(OSError, match="locked"),
    ):
        load_history_for_doctor(path)


def test_load_history_for_doctor_survives_a_damaged_byte(tmp_path: Path):
    path = tmp_path / "history.jsonl"
    path.write_bytes(b'{"status": "SUC\xffCESS"}\n{"status": "SUCCESS"}\n')
    assert load_history_for_doctor(path)[-1] == {"status": "SUCCESS"}


def test_doctor_action_changes_nothing_in_dry_run_mode(tmp_path: Path):
    docs = tmp_path / "Documents"
    docs.mkdir()
    cfg = AppConfig(watch_folder=tmp_path / "Inbox", documents_root=docs, dry_run=True)
    finding = DoctorFinding(
        kind=KIND_REVIEW_CLUSTER,
        severity="MEDIUM",
        message="Create it",
        action=ACTION_CREATE_FOLDER,
        target_folder="Insurance",
        folders=["Insurance"],
    )
    with pytest.raises(ValueError, match="Dry-Run Mode is on"):
        apply_doctor_action(finding, cfg)
    assert list(docs.iterdir()) == []


def test_tfidf_handles_empty_documents_and_cosine_swap():
    from scansort.classification.doctor import _TfidfIndex

    index = _TfidfIndex(["", "alpha beta gamma", "alpha delta"])
    assert index.similarity(0, 0) == 0.0
    assert index.similarity(0, 1) == 0.0
    assert index.similarity(1, 1) == pytest.approx(1.0)
    # Left vector longer than right exercises the swap branch.
    assert _TfidfIndex.cosine({"a": 1.0, "b": 1.0, "c": 1.0}, {"a": 1.0}) == 1.0


def test_name_similarity_empty_inputs():
    from scansort.classification.doctor import _name_similarity

    assert _name_similarity("", "Bills") == 0.0


def test_parse_timestamp_fallbacks():
    from scansort.classification.doctor import _parse_timestamp

    assert _parse_timestamp({"timestamp": "garbage"}) is None
    assert _parse_timestamp({}) is None
    assert _parse_timestamp({"local_time": "2026-09-01 10:00:00"}) == datetime(
        2026, 9, 1, 10, 0, 0, tzinfo=UTC
    )
    assert _parse_timestamp({"local_time": "garbage"}) is None


def test_pick_merge_target_prefers_folder_with_more_filings():
    from scansort.classification.doctor import _pick_merge_target

    # "Bills" has more filings, so it wins and "Bill" is the folder to merge away.
    loser, winner = _pick_merge_target("Bill", "Bills", Counter({"Bills": 4}))
    assert winner == "Bills"
    assert loser == "Bill"


def test_render_doctor_report_action_lines():
    from scansort.classification.doctor import (
        ACTION_DELETE_EMPTY,
        DoctorReport,
    )

    findings = [
        DoctorFinding(
            kind=KIND_REVIEW_CLUSTER,
            severity=SEVERITY_MEDIUM,
            message="create",
            action=ACTION_CREATE_FOLDER,
            target_folder="Pet_Insurance",
        ),
        DoctorFinding(
            kind=KIND_GHOST_FOLDER,
            severity=SEVERITY_LOW,
            message="ghost",
            action=ACTION_DELETE_EMPTY,
            primary_folder="Old",
        ),
    ]
    lines = render_doctor_report(DoctorReport(folders=[], findings=findings))
    assert any("create folder 'Pet_Insurance'" in line for line in lines)
    assert any("remove 'Old' if empty" in line for line in lines)


def test_apply_create_rejects_dot_folder(tmp_path: Path, doctor_app_dir: Path):
    cfg = _make_config(tmp_path)
    finding = DoctorFinding(
        action=ACTION_CREATE_FOLDER,
        kind=KIND_REVIEW_CLUSTER,
        severity=SEVERITY_MEDIUM,
        message="",
        target_folder=".",
    )
    with pytest.raises(ValueError, match="not a safe relative folder"):
        apply_doctor_action(finding, cfg)


def test_apply_merge_rejects_identical_folders(tmp_path: Path, doctor_app_dir: Path):
    cfg = _make_config(tmp_path)
    finding = DoctorFinding(
        action=ACTION_MERGE_INTO,
        kind=KIND_NEAR_DUPLICATE,
        severity=SEVERITY_MEDIUM,
        message="",
        primary_folder="Bills",
        target_folder="Bills",
    )
    with pytest.raises(ValueError, match="two distinct"):
        apply_doctor_action(finding, cfg)


def test_apply_merge_refuses_non_file_entries(tmp_path: Path, doctor_app_dir: Path):
    cfg = _make_config(tmp_path)
    loser = cfg.documents_root / "Bills"
    winner = cfg.documents_root / "Bill"
    loser.mkdir()
    winner.mkdir()
    try:
        (loser / "broken").symlink_to(loser / "does-not-exist")
    except OSError:
        pytest.skip("Symlink creation not permitted in this environment")

    finding = DoctorFinding(
        action=ACTION_MERGE_INTO,
        kind=KIND_NEAR_DUPLICATE,
        severity=SEVERITY_MEDIUM,
        message="",
        primary_folder="Bills",
        target_folder="Bill",
    )
    with pytest.raises(ValueError, match="non-file entries"):
        apply_doctor_action(finding, cfg)


def test_apply_merge_move_failure_cleans_partial_destination(
    tmp_path: Path, doctor_app_dir: Path
):
    cfg = _make_config(tmp_path)
    loser = cfg.documents_root / "Bills"
    winner = cfg.documents_root / "Bill"
    loser.mkdir()
    winner.mkdir()
    (loser / "a.pdf").write_bytes(b"a")

    finding = DoctorFinding(
        action=ACTION_MERGE_INTO,
        kind=KIND_NEAR_DUPLICATE,
        severity=SEVERITY_MEDIUM,
        message="",
        primary_folder="Bills",
        target_folder="Bill",
    )

    def _leave_partial_then_fail(_src, dst):
        Path(dst).write_bytes(b"partial")
        raise OSError("busy")

    with (
        patch("scansort.core.fs.os.replace", side_effect=OSError(18, "other drive")),
        patch("scansort.core.fs._copy_complete", side_effect=_leave_partial_then_fail),
        pytest.raises(OSError, match="busy"),
    ):
        apply_doctor_action(finding, cfg)
    # The half-written destination is cleaned up and the source is retained.
    assert not (winner / "a.pdf").exists()
    assert (loser / "a.pdf").read_bytes() == b"a"


def test_apply_merge_partial_failure_audits_completed_moves(
    tmp_path: Path, doctor_app_dir: Path
):
    cfg = _make_config(tmp_path)
    loser = cfg.documents_root / "Bills"
    winner = cfg.documents_root / "Bill"
    loser.mkdir()
    winner.mkdir()
    (loser / "a.pdf").write_bytes(b"a")
    (loser / "b.pdf").write_bytes(b"b")
    history = tmp_path / "history.jsonl"

    finding = DoctorFinding(
        action=ACTION_MERGE_INTO,
        kind=KIND_NEAR_DUPLICATE,
        severity=SEVERITY_MEDIUM,
        message="",
        primary_folder="Bills",
        target_folder="Bill",
    )

    real_move = shutil.move
    calls = {"n": 0}

    def _fail_second(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("second failed")
        real_move(src, dst)

    with (
        patch("scansort.core.fs.os.replace", side_effect=OSError(18, "other drive")),
        patch("scansort.core.fs._copy_complete", side_effect=_fail_second),
        pytest.raises(
            OSError,
            match="Moved 1 of 2 .* from 'Bills' into 'Bill', .* 'b.pdf': second failed",
        ),
    ):
        apply_doctor_action(finding, cfg, history_path=history)

    # The first move is durable and must be recorded even though the second failed.
    assert (winner / "a.pdf").read_bytes() == b"a"
    records = [
        json.loads(line) for line in history.read_text(encoding="utf-8").splitlines()
    ]
    assert [r["status"] for r in records] == ["DOCTOR_MERGED"]
    assert records[0]["new_filename"] == "a.pdf"


@pytest.mark.parametrize("filed", [["b.pdf"], []])
def test_waiting_suggestions_follow_an_applied_merge(
    tmp_path: Path, doctor_app_dir: Path, filed: list[str]
):
    cfg = _make_config(tmp_path)
    docs = cfg.documents_root
    for folder in ("Bill", "Bills", "_Review_Needed"):
        (docs / folder).mkdir()
    for name in filed:
        (docs / "Bill" / name).write_bytes(b"%PDF-1.4")
    rows = []
    for i in range(3):
        waiting = docs / "_Review_Needed" / f"scan{i}.pdf"
        waiting.write_bytes(b"%PDF-1.4")
        rows.append(
            {
                "status": "SUCCESS",
                "destination_folder": "_Review_Needed",
                "destination_path": str(waiting),
                "new_filename": waiting.name,
                "suggested_folder": "Bill",
            }
        )
    history = tmp_path / "history.jsonl"
    history.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    apply_doctor_action(
        DoctorFinding(
            kind=KIND_NEAR_DUPLICATE,
            severity=SEVERITY_MEDIUM,
            message="",
            action=ACTION_MERGE_INTO,
            primary_folder="Bill",
            target_folder="Bills",
        ),
        cfg,
        history_path=history,
    )

    waiting_items = get_review_queue(docs, history_path=history)
    assert [i.suggested_folder for i in waiting_items] == ["Bills"] * 3
    report = run_doctor(cfg, history_path=history)
    assert all(f.action != ACTION_CREATE_FOLDER for f in report.findings)

    # A folder with the old name that the user creates again is a real choice.
    (docs / "Bill").mkdir()
    waiting_items = get_review_queue(docs, history_path=history)
    assert [i.suggested_folder for i in waiting_items] == ["Bill"] * 3


@pytest.mark.parametrize(
    "folders",
    [
        ("Taxes/2025", "Taxes/2026"),
        ("Finances/Banking/ANZ", "Finances/Banking/NAB"),
        ("Banking/ANZ/Statements", "Banking/NAB/Statements"),
        ("Insurance/Car", "Insurance/Car/Claims"),
        ("税金/2024", "医療/2024"),
        ("Налоги 2024", "Медицина 2024"),
        ("Finances/Personal/税金", "Finances/Personal/医療"),
        ("Müller", "Möller"),
    ],
)
def test_distinct_folders_are_not_near_duplicates(
    tmp_path: Path, folders: tuple[str, str]
):
    cfg = _make_config(tmp_path)
    for folder in folders:
        (cfg.documents_root / folder).mkdir(parents=True, exist_ok=True)

    report = run_doctor(cfg, history_path=_write_history(tmp_path, []), review_items=[])

    assert [f.message for f in report.findings if f.kind == KIND_NEAR_DUPLICATE] == []


@pytest.mark.parametrize(
    "folders",
    [
        ("Finances/Bill", "Finances/Bills"),
        ("Finances/Pet Insurance", "Finances/Pet_Insurance"),
        ("請求書", "請求書類"),
    ],
)
def test_similar_names_below_the_same_parent_are_mergeable(
    tmp_path: Path, folders: tuple[str, str]
):
    cfg = _make_config(tmp_path)
    for folder in folders:
        (cfg.documents_root / folder).mkdir(parents=True)

    report = run_doctor(cfg, history_path=_write_history(tmp_path, []), review_items=[])

    merges = [f for f in report.findings if f.action == ACTION_MERGE_INTO]
    assert [set(f.folders) for f in merges] == [set(folders)]


def test_near_duplicate_search_rarely_needs_the_full_comparison(tmp_path: Path):
    """The expensive ``ratio`` must not run for each of the n * n / 2 pairs."""
    cfg = _make_config(tmp_path)
    vendors = ("Origin", "Sydney", "Qantas", "Allianz", "Westpac", "Bupa")
    topics = ("Energy", "Water", "Health", "Travel", "Bank", "Home", "Car", "Legal")
    folders = [f"{vendor} {topic}" for vendor in vendors for topic in topics]
    folders += ["Bill", "Bills"]
    for folder in folders:
        (cfg.documents_root / folder).mkdir()
    pairs = len(folders) * (len(folders) - 1) // 2

    real_ratio = difflib.SequenceMatcher.ratio
    with patch.object(
        difflib.SequenceMatcher, "ratio", autospec=True, side_effect=real_ratio
    ) as ratio:
        report = run_doctor(
            cfg, history_path=_write_history(tmp_path, []), review_items=[]
        )

    dupes = [f.folders for f in report.findings if f.kind == KIND_NEAR_DUPLICATE]
    assert dupes == [["Bill", "Bills"]]
    assert ratio.call_count < pairs / 2


@pytest.mark.parametrize("pair", [("Bill", "Bills"), ("Bills", "Bill")])
def test_pick_merge_target_tie_keeps_the_name_that_sorts_first(pair: tuple[str, str]):
    from scansort.classification.doctor import _pick_merge_target

    assert _pick_merge_target(*pair, Counter()) == ("Bills", "Bill")


@pytest.mark.parametrize(
    ("filled", "empty"), [("Receipt", "Receipts"), ("Receipts", "Receipt")]
)
def test_merge_keeps_the_folder_filled_by_hand(tmp_path: Path, filled: str, empty: str):
    """Without filings on record the empty folder must not replace the full one."""
    cfg = _make_config(tmp_path)
    (cfg.documents_root / empty).mkdir()
    (cfg.documents_root / filled).mkdir()
    (cfg.documents_root / filled / "a.pdf").write_bytes(b"x")

    report = run_doctor(cfg, history_path=_write_history(tmp_path, []), review_items=[])

    merge = next(f for f in report.findings if f.action == ACTION_MERGE_INTO)
    assert (merge.primary_folder, merge.target_folder) == (empty, filled)


def test_folder_without_filings_is_a_ghost_only_when_it_is_old(tmp_path: Path):
    cfg = _make_config(tmp_path)
    folder = cfg.documents_root / "Pets"
    folder.mkdir()
    history = _write_history(tmp_path, [])

    def ghost_actions(now: datetime | None = None) -> list[str]:
        report = run_doctor(cfg, history_path=history, review_items=[], now=now)
        return [f.action for f in report.findings if f.kind == KIND_GHOST_FOLDER]

    assert ghost_actions() == []
    assert ghost_actions(NEXT_YEAR) == [ACTION_DELETE_EMPTY]
    # Removing a folder that holds a file is always refused, so do not offer it.
    (folder / "a.pdf").write_bytes(b"x")
    assert ghost_actions(NEXT_YEAR) == [ACTION_NONE]


def test_quiet_ghost_folder_with_files_is_not_offered_for_removal(tmp_path: Path):
    cfg = _make_config(tmp_path)
    (cfg.documents_root / "Pets").mkdir()
    (cfg.documents_root / "Pets" / "a.pdf").write_bytes(b"x")
    history = _write_history(tmp_path, [_record("Pets")])

    report = run_doctor(cfg, history_path=history, review_items=[], now=NEXT_YEAR)

    (ghost,) = [f for f in report.findings if f.kind == KIND_GHOST_FOLDER]
    assert "no filings in" in ghost.message
    assert ghost.action == ACTION_NONE


def test_folder_is_no_ghost_after_recent_documents_were_merged_into_it(
    tmp_path: Path, doctor_app_dir: Path
):
    cfg = _make_config(tmp_path)
    now = datetime.now(UTC)
    (cfg.documents_root / "Bills").mkdir()
    (cfg.documents_root / "Bill").mkdir()
    recent = cfg.documents_root / "Bill" / "new.pdf"
    recent.write_bytes(b"x")
    records = [
        _record("Bills", timestamp=(now - timedelta(days=400)).isoformat())
        for _ in range(2)
    ]
    records.append(_record("Bill", timestamp=now.isoformat(), path=str(recent)))
    history = _write_history(tmp_path, records)

    before = run_doctor(cfg, history_path=history, review_items=[])
    merge = next(f for f in before.findings if f.action == ACTION_MERGE_INTO)
    assert merge.target_folder == "Bills"
    apply_doctor_action(merge, cfg, history_path=history)
    after = run_doctor(cfg, history_path=history, review_items=[])

    assert [f.message for f in after.findings] == []


def test_undone_filings_do_not_count(tmp_path: Path):
    cfg = _make_config(tmp_path)
    (cfg.documents_root / "Receipt").mkdir()
    (cfg.documents_root / "Receipts").mkdir()
    recent = NEXT_YEAR.isoformat()
    records = []
    for i in range(3):
        path = f"/docs/Receipt/{i}.pdf"
        records.append(_record("Receipt", timestamp=recent, path=path))
        records.append(_record("Receipt", status="UNDONE", timestamp=recent, path=path))
    records.append(_record("Receipts", timestamp=recent, path="/docs/Receipts/a.pdf"))
    history = _write_history(tmp_path, records)

    report = run_doctor(cfg, history_path=history, review_items=[], now=NEXT_YEAR)

    merge = next(f for f in report.findings if f.action == ACTION_MERGE_INTO)
    assert (merge.primary_folder, merge.target_folder) == ("Receipt", "Receipts")
    ghosts = [f.primary_folder for f in report.findings if f.kind == KIND_GHOST_FOLDER]
    assert ghosts == ["Receipt"]


def test_document_filed_again_after_an_undo_counts(tmp_path: Path):
    cfg = _make_config(tmp_path)
    (cfg.documents_root / "Receipt").mkdir()
    (cfg.documents_root / "Receipts").mkdir()
    path = "/docs/Receipts/a.pdf"
    records = [
        _record("Receipts", path=path),
        _record("Receipts", status="UNDONE", path=path),
        _record("Receipts", path=path),
    ]
    history = _write_history(tmp_path, records)

    report = run_doctor(cfg, history_path=history, review_items=[])

    merge = next(f for f in report.findings if f.action == ACTION_MERGE_INTO)
    assert merge.target_folder == "Receipts"


def test_history_folder_in_other_letter_case_counts_for_the_folder_on_disk(
    tmp_path: Path,
):
    cfg = _make_config(tmp_path)
    (cfg.documents_root / "Finances" / "Receipt").mkdir(parents=True)
    (cfg.documents_root / "Finances" / "Receipts").mkdir()
    recent = NEXT_YEAR.isoformat()
    records = [
        _record("finances/receipts", status="REVIEWED", timestamp=recent)
        for _ in range(3)
    ]
    records.append(_record("Finances/Receipt", timestamp=recent))
    history = _write_history(tmp_path, records)

    report = run_doctor(cfg, history_path=history, review_items=[], now=NEXT_YEAR)

    assert not [f for f in report.findings if f.kind == KIND_GHOST_FOLDER]
    merge = next(f for f in report.findings if f.action == ACTION_MERGE_INTO)
    assert merge.target_folder == "Finances/Receipts"


def test_filings_count_for_a_folder_with_an_invisible_blank_in_its_name(
    tmp_path: Path,
):
    """History holds the name without the blank, the disk holds it with the blank."""
    cfg = _make_config(tmp_path)
    (cfg.documents_root / "\u00a0Receipts").mkdir()
    (cfg.documents_root / "Receipt").mkdir()
    recent = NEXT_YEAR.isoformat()
    records = [
        _record(f, timestamp=recent) for f in ("Receipts", "Receipts", "Receipt")
    ]
    history = _write_history(tmp_path, records)

    report = run_doctor(cfg, history_path=history, review_items=[], now=NEXT_YEAR)

    (finding,) = report.findings
    assert (finding.action, finding.target_folder) == (
        ACTION_MERGE_INTO,
        "\u00a0Receipts",
    )


@pytest.mark.parametrize("recorded", ["\u00a0Tax", "\u00a0Tax/2025"])
def test_filings_count_for_the_exact_name_and_not_for_its_look_alike(
    tmp_path: Path, recorded: str
):
    cfg = _make_config(tmp_path)
    (cfg.documents_root / "\u00a0Tax").mkdir()
    (cfg.documents_root / "\u00a0Tax" / "a.pdf").write_bytes(b"x")
    (cfg.documents_root / "Tax").mkdir()
    history = _write_history(
        tmp_path, [_record(recorded, timestamp=NEXT_YEAR.isoformat())]
    )

    report = run_doctor(cfg, history_path=history, review_items=[], now=NEXT_YEAR)

    merge = next(f for f in report.findings if f.action == ACTION_MERGE_INTO)
    assert merge.target_folder == "\u00a0Tax"
    ghosts = [f.primary_folder for f in report.findings if f.kind == KIND_GHOST_FOLDER]
    assert ghosts == ["Tax"]


def test_review_cluster_keeps_accented_letters(tmp_path: Path):
    cfg = _make_config(tmp_path)
    items = [
        _review_item(tmp_path, f"scan{i}.pdf", summary="Müller Bäckerei Rechnung")
        for i in range(3)
    ]

    report = run_doctor(
        cfg, history_path=_write_history(tmp_path, []), review_items=items
    )

    (cluster,) = [f for f in report.findings if f.kind == KIND_REVIEW_CLUSTER]
    assert cluster.target_folder == "Müller_Bäckerei"
    assert {"müller", "bäckerei"} <= set(cluster.keywords)


def test_unrelated_summaries_in_another_script_are_no_theme(tmp_path: Path):
    cfg = _make_config(tmp_path)
    summaries = ("Счёт за электричество", "Ремонт машины", "Оплата детского сада")
    items = [
        _review_item(tmp_path, f"scan{i}.pdf", summary=summary, doc_type="Invoice")
        for i, summary in enumerate(summaries)
    ]

    report = run_doctor(
        cfg, history_path=_write_history(tmp_path, []), review_items=items
    )

    assert not [f for f in report.findings if f.kind == KIND_REVIEW_CLUSTER]


@pytest.mark.parametrize(
    "suggested",
    [
        "Finances/Pet Insurance",
        "Finances/Pet_Insurance",
        "finances/pet-insurance",
    ],
)
def test_no_proposal_when_the_suggested_folder_exists(tmp_path: Path, suggested: str):
    """Neither the suggestion nor a name made up from the summaries is needed."""
    cfg = _make_config(tmp_path)
    (cfg.documents_root / "Finances" / "Pet Insurance").mkdir(parents=True)

    proposed = _proposed_folders(
        tmp_path, cfg, suggested=suggested, summary="Pet insurance premium renewal"
    )

    assert proposed == []


def test_suggestions_that_differ_only_in_the_separator_are_one_theme(tmp_path: Path):
    cfg = _make_config(tmp_path)
    items = [
        _review_item(tmp_path, f"scan{i}.pdf", suggested=suggested)
        for i, suggested in enumerate(("Pet_Food", "Pet Food", "pet-food"))
    ]

    report = run_doctor(
        cfg, history_path=_write_history(tmp_path, []), review_items=items
    )

    (cluster,) = [f for f in report.findings if f.kind == KIND_REVIEW_CLUSTER]
    assert cluster.target_folder == "Pet_Food"


@pytest.mark.parametrize(
    ("suggested", "expected"),
    [
        ("Adobe/Invoices", []),
        ("Finances/Insurance/Pet/Claims", []),
        ("Finances/.Private", []),
        ("Subscriptions/Netflix", ["Subscriptions/Netflix"]),
    ],
)
def test_only_folders_that_the_scan_lists_are_proposed(
    tmp_path: Path, suggested: str, expected: list[str]
):
    cfg = _make_config(tmp_path, max_folder_depth=3)

    proposed = _proposed_folders(
        tmp_path, cfg, suggested=suggested, summary="Monthly invoice"
    )

    assert proposed == expected


@pytest.mark.parametrize(
    "item",
    [
        {"summary": "Failed processing; routed to review folder."},
        {"summary": "Automated classification encountered error: 503 UNAVAILABLE"},
        {"summary": "OCR backfill failed; routed to review folder (encrypted)."},
        {"summary": "Blank scan detected locally before classification."},
        {"summary": "An empty white page", "doc_type": "Blank"},
    ],
)
def test_status_texts_and_blank_pages_are_no_theme(tmp_path: Path, item: dict):
    cfg = _make_config(tmp_path)

    assert _proposed_folders(tmp_path, cfg, **item) == []


@pytest.mark.parametrize("folder", ["_Review_Needed", "_Review_Needed/Blank_Scans"])
def test_default_review_folder_is_never_created_with_a_custom_one(
    tmp_path: Path, doctor_app_dir: Path, folder: str
):
    cfg = _make_config(tmp_path, fallback_folder="To Review")
    finding = DoctorFinding(
        kind=KIND_REVIEW_CLUSTER,
        severity=SEVERITY_MEDIUM,
        message="",
        action=ACTION_CREATE_FOLDER,
        target_folder=folder,
    )

    assert _proposed_folders(tmp_path, cfg, suggested=folder) == []
    with pytest.raises(ValueError, match="inside the review folder"):
        apply_doctor_action(finding, cfg)


@pytest.mark.parametrize(
    ("fallback_folder", "item"),
    [
        ("Manual_Review", {"summary": "Manual review checklist"}),
        ("Manual Review", {"summary": "Manual review checklist"}),
        ("Manual Review", {"summary": "Bill", "suggested": "Manual_Review"}),
        ("To Review", {"summary": "Review needed checklist"}),
    ],
)
def test_no_second_review_folder_is_proposed(
    tmp_path: Path, fallback_folder: str, item: dict
):
    cfg = _make_config(tmp_path, fallback_folder=fallback_folder)
    assert _proposed_folders(tmp_path, cfg, **item) == []


def test_apply_create_folder_reports_unsaved_hints(
    tmp_path: Path, doctor_app_dir: Path
):
    cfg = _make_config(tmp_path)
    finding = DoctorFinding(
        kind=KIND_REVIEW_CLUSTER,
        severity=SEVERITY_MEDIUM,
        message="",
        action=ACTION_CREATE_FOLDER,
        target_folder="Pets",
        keywords=["pet"],
    )
    with patch(
        "scansort.classification.doctor.add_folder_hint",
        side_effect=PermissionError("read-only"),
    ):
        message = apply_doctor_action(finding, cfg)

    assert (cfg.documents_root / "Pets").is_dir()
    assert "Created destination folder 'Pets'" in message
    assert "hints could not be saved" in message


def test_apply_merge_reports_moved_files_when_the_folder_stays(
    tmp_path: Path, doctor_app_dir: Path
):
    cfg = _make_config(tmp_path)
    (cfg.documents_root / "Bills").mkdir()
    (cfg.documents_root / "Bills" / "a.pdf").write_bytes(b"a")

    with (
        patch("pathlib.Path.rmdir", side_effect=PermissionError("in use")),
        pytest.raises(OSError, match="Moved all 1 .* could not remove 'Bills': in use"),
    ):
        apply_doctor_action(_merge_finding("Bills", "Bill"), cfg)

    assert (cfg.documents_root / "Bill" / "a.pdf").read_bytes() == b"a"


def test_apply_merge_carries_over_hints_and_examples(
    tmp_path: Path, doctor_app_dir: Path
):
    cfg = _make_config(tmp_path)
    (cfg.documents_root / "Receipt").mkdir()
    (cfg.documents_root / "Receipts").mkdir()
    hints = doctor_app_dir / "folder_hints.json"
    hints.write_text(
        json.dumps({"receipt": ["Coles"], "Receipts": ["aldi"], "Other": "no list"}),
        encoding="utf-8",
    )
    store = MemoryStore(memory_db_path_for(doctor_app_dir))
    for i, folder in enumerate(("receipt", "Receipt", "Other")):
        store.index_record(
            {
                "sha256": f"{i:064x}",
                "destination_folder": folder,
                "summary": f"Docket {i}",
                "status": "SUCCESS",
            }
        )

    apply_doctor_action(_merge_finding("Receipt", "Receipts"), cfg)

    assert json.loads(hints.read_text(encoding="utf-8")) == {
        "Receipts": ["aldi", "coles"],
        "Other": "no list",
    }
    folders = [row["folder"] for row in store.list_examples()]
    assert folders == ["Other", "Receipts", "Receipts"]


def test_apply_merge_succeeds_with_a_damaged_hints_file(
    tmp_path: Path, doctor_app_dir: Path
):
    cfg = _make_config(tmp_path)
    (cfg.documents_root / "Receipt").mkdir()
    hints = doctor_app_dir / "folder_hints.json"
    hints.write_text('{"Receipt": ["coles"],}', encoding="utf-8")

    message = apply_doctor_action(_merge_finding("Receipt", "Receipts"), cfg)

    assert "Merged 0 file(s)" in message
    assert not (cfg.documents_root / "Receipt").exists()
    assert hints.read_text(encoding="utf-8") == '{"Receipt": ["coles"],}'


def test_hints_of_an_approval_and_a_review_filing_are_both_kept(
    tmp_path: Path, doctor_app_dir: Path, minimal_pdf_bytes: bytes
):
    from scansort.classification import hints as hints_module

    cfg = _make_config(tmp_path)
    hints = doctor_app_dir / "folder_hints.json"
    scan = cfg.documents_root / "_Review_Needed" / "scan.pdf"
    scan.parent.mkdir()
    scan.write_bytes(minimal_pdf_bytes)
    item = ReviewItem(
        file_path=scan, filename=scan.name, file_size_bytes=1, modified_time=0.0
    )
    finding = DoctorFinding(
        kind=KIND_REVIEW_CLUSTER,
        severity=SEVERITY_MEDIUM,
        message="",
        action=ACTION_CREATE_FOLDER,
        target_folder="Pets",
        keywords=["pet"],
    )
    approval_writes = threading.Event()
    filing_saves_hint = threading.Event()
    go_on = threading.Event()

    def _slow_approval_write(path, data):
        if threading.current_thread() is approval:
            approval_writes.set()
            go_on.wait(10)
        real_write(path, data)

    def _announced_add(*args, **kwargs):
        filing_saves_hint.set()
        return hints_module.add_folder_hint(*args, **kwargs)

    approval = threading.Thread(
        target=apply_doctor_action, args=(finding, cfg), kwargs={"hints_path": hints}
    )
    filing = threading.Thread(
        target=file_reviewed_item,
        args=(item, "Dental", "260815", "Dental_Bill", cfg),
        kwargs={
            "keyword_hint": "dentist",
            "hints_path": hints,
            "history_jsonl": doctor_app_dir / "history.jsonl",
            "history_csv": doctor_app_dir / "history.csv",
            "lock_path": doctor_app_dir / "operations.lock",
        },
    )
    real_write = hints_module.atomic_write
    with (
        patch.object(hints_module, "atomic_write", _slow_approval_write),
        patch("scansort.pipeline.review.add_folder_hint", _announced_add),
    ):
        approval.start()
        assert approval_writes.wait(10)
        filing.start()
        filing_saves_hint.wait(10)
        filing.join(0.3)  # without a lock the filing saves its hint now
        go_on.set()
        approval.join(10)
        filing.join(10)

    assert json.loads(hints.read_text(encoding="utf-8")) == {
        "Dental": ["dentist"],
        "Pets": ["pet"],
    }
