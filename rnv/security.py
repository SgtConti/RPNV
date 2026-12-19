"""Password hashing, TOTP, token hashing and rate limiting."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import re
import secrets
import threading
import time
from collections import OrderedDict, deque

import pyotp

# scrypt parameters (~64 MiB, well under a second on a small server)
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**16, 8, 1
_SCRYPT_MAXMEM = 128 * 1024 * 1024
# scrypt releases the GIL, so parallel logins would each claim 64 MiB at once; two at a time is plenty.
_SCRYPT_SLOTS = threading.BoundedSemaphore(2)

MIN_PASSWORD_LENGTH = 12


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    with _SCRYPT_SLOTS:
        return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=_SCRYPT_MAXMEM, dklen=dklen)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P, 32)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, n, r, p, salt, digest = encoded.split("$")
        if algorithm != "scrypt":
            return False
        expected = base64.b64decode(digest)
        actual = _scrypt(password, base64.b64decode(salt), int(n), int(r), int(p), len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def generate_password() -> str:
    return secrets.token_urlsafe(18)


def token_hash(token: str) -> str:
    """Hash for random tokens stored server-side (session ids, confirmation codes)."""
    return hashlib.sha256(token.encode()).hexdigest()


# --- TOTP (RFC 6238, 30 s steps, 6 digits)


def new_totp_secret() -> str:
    return pyotp.random_base32()


def totp_uri(secret: str, account: str, issuer: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=account, issuer_name=issuer)


def verify_totp(secret: str, code: str, last_step: int = 0, at: float | None = None) -> int | None:
    """Check a code, allowing one step of clock drift.

    Returns the matched time step, or None. Steps at or before ``last_step`` are
    rejected so a code cannot be replayed.
    """
    code = re.sub(r"\s+", "", code or "")
    if not re.fullmatch(r"\d{6}", code):
        return None
    totp = pyotp.TOTP(secret)
    current = int((time.time() if at is None else at) // totp.interval)
    for step in (current - 1, current, current + 1):
        if step > last_step and hmac.compare_digest(totp.generate_otp(step), code):
            return step
    return None


# --- rate limiting


def ip_bucket(host: str) -> str:
    """Rate-limit key for a client address.

    IPv6 users typically control a whole /64 and can pick a new address for every
    request, so all addresses of a /64 count as one client.
    """
    try:
        address = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return host
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Network((address, 64), strict=False))
    return str(address)


class RateLimiter:
    """In-memory sliding-window limiter (the app runs as a single process).

    At most ``max_keys`` keys are tracked, so a flood of new client addresses
    cannot exhaust memory; beyond that the least recently used keys are dropped.
    """

    def __init__(self, max_keys: int = 50_000) -> None:
        self._hits: OrderedDict[str, tuple[float, deque[float]]] = OrderedDict()
        self._max_keys = max_keys
        self._lock = threading.Lock()
        self._calls = 0

    def hit(self, key: str, limit: int, window_seconds: float) -> bool:
        """Record an attempt. Returns False when the limit is already reached."""
        now = time.monotonic()
        with self._lock:
            self._calls += 1
            if self._calls % 1000 == 0:
                self._cleanup(now)
            entry = self._hits.get(key)
            hits = entry[1] if entry is not None else deque()
            self._hits[key] = (window_seconds, hits)
            self._hits.move_to_end(key)
            while hits and hits[0] <= now - window_seconds:
                hits.popleft()
            if len(hits) >= limit:
                return False
            hits.append(now)
            if len(self._hits) > self._max_keys:
                self._hits.popitem(last=False)
            return True

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)

    def _cleanup(self, now: float) -> None:
        expired = [key for key, (window, hits) in self._hits.items() if not hits or hits[-1] <= now - window]
        for key in expired:
            del self._hits[key]
