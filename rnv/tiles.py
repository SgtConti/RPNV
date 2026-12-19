"""Map tiles, fetched by the server and cached on the data volume.

Visitors' browsers only ever talk to RNV: their IP addresses are not passed to the
tile provider. The cache follows the OpenStreetMap tile usage policy
(https://operations.osmfoundation.org/policies/tiles/): a User-Agent that names
this service with a contact, an accurate Referer, tiles kept for at least seven
days (or longer when the server says so) and revalidated with ETag/Last-Modified
afterwards, and only tiles that somebody looks at are fetched – never in bulk.
Tiles are only served for the region RNV covers, so the cache cannot be used as
a general-purpose map proxy.
"""

from __future__ import annotations

import email.utils
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from . import __version__

if TYPE_CHECKING:
    from .settings import Settings

log = logging.getLogger(__name__)

MIN_TTL_SECONDS = 7 * 86400
MAX_ZOOM = 18
OPEN_ZOOM = 6  # up to this zoom level every tile is served (few, and needed to show the overview)
# Denmark with the neighbouring regions that trains from Denmark run to (lat/lon).
REGION = (53.0, 60.5, 7.0, 19.5)
MAX_TILE_BYTES = 1024 * 1024
FAILURE_PAUSE_SECONDS = 60  # after the provider fails or refuses, serve only cached tiles for a while
_MAX_AGE = re.compile(r"max-age=(\d+)")


class TileError(Exception):
    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Tile:
    content: bytes
    content_type: str


def tile_bounds(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    """(south, north, west, east) of a slippy-map tile."""
    n = 2**z

    def lat(row: int) -> float:
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * row / n))))

    return lat(y + 1), lat(y), x / n * 360 - 180, (x + 1) / n * 360 - 180


def tile_allowed(z: int, x: int, y: int) -> bool:
    if not 0 <= z <= MAX_ZOOM or not (0 <= x < 2**z and 0 <= y < 2**z):
        return False
    if z <= OPEN_ZOOM:
        return True
    south, north, west, east = tile_bounds(z, x, y)
    return south <= REGION[1] and north >= REGION[0] and west <= REGION[3] and east >= REGION[2]


def _ttl(headers: httpx.Headers) -> int:
    match = _MAX_AGE.search(headers.get("cache-control", ""))
    seconds = int(match.group(1)) if match else 0
    if not match and headers.get("expires"):
        try:
            seconds = int(email.utils.parsedate_to_datetime(headers["expires"]).timestamp() - time.time())
        except (TypeError, ValueError):
            seconds = 0
    return max(MIN_TTL_SECONDS, seconds)


class TileCache:
    def __init__(self, directory: Path, transport: httpx.BaseTransport | None = None) -> None:
        self.directory = directory
        self.transport = transport
        self._locks: dict[tuple[int, int, int], threading.Lock] = {}
        self._locks_lock = threading.Lock()
        self._paused_until = 0.0

    def _paths(self, z: int, x: int, y: int) -> tuple[Path, Path]:
        base = self.directory / str(z) / str(x)
        return base / f"{y}.tile", base / f"{y}.json"

    def _lock(self, key: tuple[int, int, int]) -> threading.Lock:
        with self._locks_lock:
            if len(self._locks) > 1000:
                self._locks = {k: v for k, v in self._locks.items() if v.locked()}
            return self._locks.setdefault(key, threading.Lock())

    @staticmethod
    def _headers(s: Settings) -> dict[str, str]:
        site = s.public_base_url.rstrip("/")
        contact = "; ".join(part for part in (site, s.contact_email or s.admin_email) if part)
        headers = {"User-Agent": f"RNV/{__version__} (train disruption alerts{'; ' + contact if contact else ''})"}
        if site:
            headers["Referer"] = site + "/"
        return headers

    def get(self, s: Settings, z: int, x: int, y: int) -> Tile:
        if not tile_allowed(z, x, y):
            raise TileError("This tile is outside the map area.", 404)
        tile_path, meta_path = self._paths(z, x, y)
        with self._lock((z, x, y)):
            meta = self._read_meta(meta_path)
            cached = tile_path.read_bytes() if meta is not None and tile_path.exists() else None
            if cached is not None and meta["expires"] > time.time():
                return Tile(cached, meta["type"])
            if time.monotonic() < self._paused_until:
                if cached is not None:
                    return Tile(cached, meta["type"])
                raise TileError("The map server is not available right now.", 503)
            try:
                return self._fetch(s, z, x, y, meta if cached is not None else None, cached)
            except TileError:
                if cached is not None:  # a stale tile is better than none
                    return Tile(cached, meta["type"])
                raise

    def _fetch(self, s: Settings, z: int, x: int, y: int, meta: dict | None, cached: bytes | None) -> Tile:
        url = s.map_tile_url.replace("{z}", str(z)).replace("{x}", str(x)).replace("{y}", str(y))
        headers = self._headers(s)
        if meta is not None:
            if meta.get("etag"):
                headers["If-None-Match"] = meta["etag"]
            if meta.get("last_modified"):
                headers["If-Modified-Since"] = meta["last_modified"]
        try:
            with httpx.Client(timeout=10, transport=self.transport, headers=headers, follow_redirects=False) as client:
                with client.stream("GET", url) as response:
                    if response.status_code == 304 and cached is not None and meta is not None:
                        meta["expires"] = time.time() + _ttl(response.headers)
                        self._write(z, x, y, None, meta)
                        return Tile(cached, meta["type"])
                    if response.status_code != 200:
                        if response.status_code in (403, 418, 429) or response.status_code >= 500:
                            self._paused_until = time.monotonic() + FAILURE_PAUSE_SECONDS
                        raise TileError(f"The map server answered with HTTP {response.status_code}.")
                    content_type = response.headers.get("content-type", "").split(";")[0].strip()
                    if content_type not in ("image/png", "image/jpeg", "image/webp"):
                        raise TileError("The map server did not send an image.")
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body += chunk
                        if len(body) > MAX_TILE_BYTES:
                            raise TileError("The map tile is too large.")
                    meta = {
                        "type": content_type,
                        "etag": response.headers.get("etag", ""),
                        "last_modified": response.headers.get("last-modified", ""),
                        "expires": time.time() + _ttl(response.headers),
                    }
        except httpx.HTTPError as exc:
            self._paused_until = time.monotonic() + FAILURE_PAUSE_SECONDS
            raise TileError(f"The map server could not be reached ({exc.__class__.__name__}).") from None
        self._write(z, x, y, bytes(body), meta)
        return Tile(bytes(body), content_type)

    @staticmethod
    def _read_meta(path: Path) -> dict | None:
        try:
            meta = json.loads(path.read_text())
            return meta if isinstance(meta, dict) and "expires" in meta and "type" in meta else None
        except (OSError, ValueError):
            return None

    def _write(self, z: int, x: int, y: int, content: bytes | None, meta: dict) -> None:
        tile_path, meta_path = self._paths(z, x, y)
        try:
            tile_path.parent.mkdir(parents=True, exist_ok=True)
            for path, data in ((tile_path, content), (meta_path, json.dumps(meta).encode())):
                if data is None:
                    continue
                fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
                with os.fdopen(fd, "wb") as file:
                    file.write(data)
                os.replace(tmp, path)
        except OSError as exc:  # a full or read-only disk: serve the tile anyway
            log.warning("Could not cache map tile %s/%s/%s: %s", z, x, y, exc)

    def size(self) -> tuple[int, int]:
        """(tiles, bytes) in the cache."""
        count = total = 0
        for path in self.directory.rglob("*.tile"):
            try:
                total += path.stat().st_size
                count += 1
            except OSError:
                continue
        return count, total

    def prune(self, max_bytes: int) -> int:
        """Delete the least recently fetched tiles until the cache fits; returns the number deleted."""
        files = []
        total = 0
        for path in self.directory.rglob("*.tile"):
            try:
                stat = path.stat()
            except OSError:
                continue
            files.append((stat.st_mtime, stat.st_size, path))
            total += stat.st_size
        deleted = 0
        for _, size, path in sorted(files):
            if total <= max_bytes:
                break
            for victim in (path, path.with_suffix(".json")):
                try:
                    victim.unlink()
                except OSError:
                    pass
            total -= size
            deleted += 1
        return deleted

    def clear(self) -> None:
        for path in list(self.directory.rglob("*")):
            if path.is_file():
                try:
                    path.unlink()
                except OSError:
                    pass
