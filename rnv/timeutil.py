"""Time helpers.

Rejseplanen reports local (Danish) wall-clock times, so all schedule logic works
with naive datetimes in the configured local timezone. Timestamps stored in the
database (``created_at`` and friends) are naive UTC.
"""

from __future__ import annotations

from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TIMEZONE = "Europe/Copenhagen"
WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
WEEKDAYS_MASK = 0b0011111
WEEKEND_MASK = 0b1100000
ALL_DAYS_MASK = 0b1111111


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_TIMEZONE)


def local_now(tz: str) -> datetime:
    return datetime.now(zone(tz)).replace(tzinfo=None)


def utc_to_local(value: datetime | None, tz: str) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc).astimezone(zone(tz)).replace(tzinfo=None)


def parse_hhmm(value: str | None) -> time | None:
    try:
        hours, minutes = (value or "").strip().split(":")
        return time(int(hours), int(minutes))
    except ValueError:
        return None


def minutes_of(value: time) -> int:
    return value.hour * 60 + value.minute


def days_label(mask: int) -> str:
    if mask & ALL_DAYS_MASK == ALL_DAYS_MASK:
        return "Every day"
    if mask == WEEKDAYS_MASK:
        return "Mon–Fri"
    if mask == WEEKEND_MASK:
        return "Sat–Sun"
    return ", ".join(name for i, name in enumerate(WEEKDAY_NAMES) if mask >> i & 1) or "—"
