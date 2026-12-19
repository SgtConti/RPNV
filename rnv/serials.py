"""Service serial numbers and confirmation codes.

A serial number is the bearer secret that grants access to a service in the
public interface, so it is random (80 bits) rather than sequential. Crockford
base32 avoids ambiguous characters; when parsing, O/I/L are read as 0/1/1.
"""

from __future__ import annotations

import secrets

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_LOOKALIKES = str.maketrans({"O": "0", "I": "1", "L": "1"})


def _random_code(length: int) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def _group(raw: str, size: int) -> str:
    return "-".join(raw[i : i + size] for i in range(0, len(raw), size))


def _normalize(value: str | None, length: int) -> str | None:
    raw = "".join(ch for ch in (value or "").upper() if ch.isalnum()).translate(_LOOKALIKES)
    if len(raw) != length or any(ch not in ALPHABET for ch in raw):
        return None
    return raw


def generate_serial() -> str:
    """E.g. ``7K3M-9QXT-H2PD-W4RC``."""
    return _group(_random_code(16), 4)


def normalize_serial(value: str | None) -> str | None:
    raw = _normalize(value, 16)
    return _group(raw, 4) if raw else None


def generate_confirm_code() -> str:
    """E.g. ``K3M9Q-XTH2P`` – short enough to type, used together with rate limits."""
    return _group(_random_code(10), 5)


def normalize_confirm_code(value: str | None) -> str | None:
    raw = _normalize(value, 10)
    return _group(raw, 5) if raw else None
