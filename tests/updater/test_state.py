"""Unit tests for update state persistence and check interval tracking."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from scansort import __version__
from scansort.updater.state import (
    applied_version,
    clear_applied_notification,
    load_state,
    record_applied_update,
    record_update_check,
    update_is_due,
)


def test_load_state_handles_missing_corrupt_and_non_dict(tmp_path: Path):
    state_path = tmp_path / "update_state.json"
    assert load_state(state_path) == {}
    state_path.write_text("{not json", encoding="utf-8")
    assert load_state(state_path) == {}
    state_path.write_text("[1, 2]", encoding="utf-8")
    assert load_state(state_path) == {}


def test_load_state_non_utf8_counts_as_malformed(tmp_path: Path):
    """Corrupt/UTF-16 state bytes must count as malformed, not crash watch startup."""
    state_path = tmp_path / "update_state.json"
    state_path.write_bytes(b"\xff\xfe{\x00")
    assert load_state(state_path) == {}
    assert update_is_due(state_path, interval_days=1) is True


def test_record_update_check_and_due_calculation(tmp_path: Path):
    state_path = tmp_path / "update_state.json"
    assert update_is_due(state_path, interval_days=1) is True

    when = datetime.now(UTC) - timedelta(days=5)
    record_update_check(state_path, when=when)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["checked_at"] == when.isoformat()
    assert update_is_due(state_path, interval_days=1) is True
    assert update_is_due(state_path, interval_days=10) is False


def test_update_is_due_treats_bad_or_naive_timestamps_as_due(tmp_path: Path):
    state_path = tmp_path / "update_state.json"
    state_path.write_text(json.dumps({"checked_at": "not-a-date"}), encoding="utf-8")
    assert update_is_due(state_path, 1) is True
    state_path.write_text(
        json.dumps({"checked_at": "2026-09-01T10:00:00"}), encoding="utf-8"
    )
    assert update_is_due(state_path, 1) is True
    state_path.write_text(json.dumps({"checked_at": 12345}), encoding="utf-8")
    assert update_is_due(state_path, 1) is True


def test_update_is_due_after_a_check_made_with_a_fast_clock(tmp_path: Path):
    state_path = tmp_path / "update_state.json"
    record_update_check(state_path, when=datetime.now(UTC) + timedelta(days=60))
    assert update_is_due(state_path, 7) is True


def test_update_is_due_zero_or_negative_always_true(tmp_path: Path):
    state_file = tmp_path / "update_state.json"
    record_update_check(state_file)
    assert update_is_due(state_file, 0) is True
    assert update_is_due(state_file, -1) is True


def test_record_applied_update_and_notification_cycle(tmp_path: Path):
    state_path = tmp_path / "update_state.json"
    when = datetime.now(UTC)
    record_applied_update(state_path, __version__, when=when)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["applied_version"] == __version__
    assert state["just_installed"] is True
    assert state["applied_at"] == when.isoformat()
    assert applied_version(state_path) == __version__

    clear_applied_notification(state_path)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state.get("just_installed") is False
    assert applied_version(state_path) == __version__


def test_applied_version_missing_returns_none(tmp_path: Path):
    assert applied_version(tmp_path / "missing.json") is None


def test_state_writes_tolerate_os_errors(tmp_path: Path, monkeypatch):
    state_path = tmp_path / "update_state.json"
    initial_content = json.dumps({"just_installed": True})
    state_path.write_text(initial_content, encoding="utf-8")
    mock_atomic = MagicMock(side_effect=OSError("disk full"))
    monkeypatch.setattr("scansort.updater.state.atomic_write", mock_atomic)

    record_update_check(state_path)
    record_applied_update(state_path, __version__)
    clear_applied_notification(state_path)

    assert mock_atomic.call_count == 3
    # Existing state on disk remains untouched
    assert state_path.read_text(encoding="utf-8") == initial_content


@pytest.mark.parametrize(
    ("days_ago", "attempted", "applied", "expected"),
    [
        (0, "9.0.0", None, True),
        (6, "9.0.0", "8.0.0", True),
        (8, "9.0.0", None, False),
        # The clock was ahead during the attempt.
        (-60, "9.0.0", None, False),
        (0, "9.0.0", "9.0.0", False),
        (0, "8.0.0", None, False),
    ],
)
def test_recently_failed_holds_an_unsuccessful_version_back_for_a_week(
    tmp_path: Path, days_ago: int, attempted: str, applied: str | None, expected: bool
):
    from scansort.updater.state import recently_failed, record_update_attempt

    state_path = tmp_path / "update_state.json"
    if applied is not None:
        record_applied_update(state_path, applied)
    when = datetime.now(UTC) - timedelta(days=days_ago)
    record_update_attempt(state_path, attempted, when=when)

    assert recently_failed(state_path, "9.0.0") is expected


@pytest.mark.parametrize("attempted_at", [None, 5, "yesterday", "2026-09-01T10:00:00"])
def test_recently_failed_ignores_unusable_attempt_times(tmp_path: Path, attempted_at):
    from scansort.updater.state import recently_failed

    state_path = tmp_path / "update_state.json"
    state = {"attempted_version": "9.0.0", "attempted_at": attempted_at}
    state_path.write_text(json.dumps(state), encoding="utf-8")

    assert recently_failed(state_path, "9.0.0") is False
