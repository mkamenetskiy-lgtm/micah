"""Time helpers. House rule: store UTC ISO-8601 everywhere; convert at
display only."""

from datetime import datetime, timezone


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    """The canonical timestamp format for every stored row and log line."""
    return utc_now().isoformat(timespec="seconds")


def parse_iso(ts: str) -> datetime:
    """Parse a stored ISO-8601 timestamp back to an aware datetime."""
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        # Stored timestamps are always UTC; tolerate a missing offset.
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def to_local_display(ts: str) -> str:
    """Convert a stored UTC timestamp to the machine's local time, for
    display surfaces only. Never store the result."""
    return parse_iso(ts).astimezone().strftime("%Y-%m-%d %H:%M %Z")
