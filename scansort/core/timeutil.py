"""Fixed timezone helpers: ScanSort always operates on Australia/Sydney time."""

from datetime import UTC, datetime, tzinfo
from zoneinfo import ZoneInfo

SYDNEY_TZ: tzinfo = ZoneInfo("Australia/Sydney")


def sydney_now() -> datetime:
    """Return the current wall-clock time in Australia/Sydney (aware)."""
    return datetime.now(UTC).astimezone(SYDNEY_TZ)


def format_sydney_minute(timestamp: str | None) -> str:
    """Return a stored ISO time as ``YYYY-MM-DD HH:MM`` in Sydney time.

    A value without an offset is only shortened: nothing says which time zone it
    was written in.
    """
    text = str(timestamp or "")
    try:
        moment = datetime.fromisoformat(text)
        if moment.tzinfo is not None:
            return moment.astimezone(SYDNEY_TZ).strftime("%Y-%m-%d %H:%M")
    except OverflowError, ValueError:  # a damaged value
        pass
    return text[:16].replace("T", " ")
