"""Small shared input validators."""

from __future__ import annotations

import re

EMAIL_RE = re.compile(r"^[^@\s<>,;\"']+@[^@\s<>,;\"']+\.[^@\s<>,;\"']+$")
HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def is_email(value: str) -> bool:
    return len(value) <= 254 and bool(EMAIL_RE.match(value))


def normalize_email(value: str | None) -> str:
    return (value or "").strip().lower()
