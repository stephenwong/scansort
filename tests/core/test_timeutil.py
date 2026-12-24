"""Unit tests for scansort.core.timeutil module."""

import pytest

from scansort.core.timeutil import format_sydney_minute


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        ("2026-12-14T21:05:00+00:00", "2026-12-15 08:05"),
        ("2026-12-14T21:05:00", "2026-12-14 21:05"),
        ("not a time", "not a time"),
        (None, ""),
        # A damaged value whose Sydney time lies outside the calendar.
        ("9999-12-31T23:59:59+00:00", "9999-12-31 23:59"),
    ],
)
def test_format_sydney_minute(stored: str | None, shown: str):
    assert format_sydney_minute(stored) == shown
