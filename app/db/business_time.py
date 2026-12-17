"""Helpers for deriving reporting dates from timezone-aware timestamps."""

from datetime import date, datetime
from zoneinfo import ZoneInfo


def business_date(value: datetime, timezone_name: str = "Asia/Bahrain") -> date:
    """Return the local business date for an aware timestamp."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("A timezone-aware timestamp is required")
    return value.astimezone(ZoneInfo(timezone_name)).date()
