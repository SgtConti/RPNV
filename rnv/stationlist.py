"""Local list of stations, imported from Rejseplanen's GTFS timetable.

Station search on the public site uses this list, so typing a station name costs
no API calls – and nobody can use up the monthly quota by searching. The timetable
(a zip file of CSV tables) is downloaded in the background, by default once a week
and only when it has changed. Every stop served by trains, the Metro or the Letbane
is kept. GTFS stop ids are the API's station ids with leading zeros
(``000008600626`` = ``8600626``).
"""

from __future__ import annotations

import csv
import io
import logging
import re
import tempfile
import threading
import unicodedata
import zipfile
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import delete, func, select

from . import __version__
from .events import log_event
from .models import StationEntry
from .railmap import NetworkData, RailMap, RailNetwork, parse_network, store_network
from .rejseplan import TRAIN_PRODUCTS
from .timeutil import utcnow

if TYPE_CHECKING:
    from .context import AppContext

log = logging.getLogger(__name__)

DEFAULT_GTFS_URL = "https://www.rejseplanen.info/labs/GTFS.zip"
STATE_KEY = "station_list"
CHECK_SECONDS = 3600
RETRY_AFTER = timedelta(hours=1)  # after a failed download or import
MAX_DOWNLOAD_BYTES = 500 * 1024 * 1024
MAX_TABLE_BYTES = 4 * 1024 * 1024 * 1024  # uncompressed; stop_times.txt is about 250 MB
MAX_RESULTS = 12
_STATION_ID = re.compile(r"^[0-9A-Za-z_.:-]{1,64}$")
_ALIASES = {"kbh": "kobenhavn"}


class StationListError(Exception):
    pass


def route_products(route_type: str) -> int:
    """RNV product classes for a GTFS route type (basic or extended); 0 for buses, ferries etc."""
    try:
        code = int(route_type)
    except ValueError:
        return 0
    if code == 109:
        return 16  # suburban railway: S-tog
    if code == 2 or 100 <= code <= 117:
        return TRAIN_PRODUCTS & ~16
    if code == 1 or 400 <= code <= 405:
        return 1024  # Metro
    if code == 0 or 900 <= code <= 906:
        return 2048  # Letbane
    return 0


# --- import


@dataclass(frozen=True)
class StationRecord:
    id: str
    name: str
    products: int
    weight: int  # scheduled stops in the timetable: busy stations are suggested first


def _rows(archive: zipfile.ZipFile, name: str, columns: Sequence[str]) -> Iterator[list[str]]:
    # Some feeds keep their tables in a folder inside the zip file.
    info = next((item for item in archive.infolist() if item.filename.rsplit("/", 1)[-1] == name), None)
    if info is None:
        raise StationListError(f"The timetable has no {name}.")
    if info.file_size > MAX_TABLE_BYTES:
        raise StationListError(f"{name} in the timetable is too large.")
    with archive.open(info) as raw:
        reader = csv.reader(io.TextIOWrapper(raw, encoding="utf-8-sig", newline=""))
        header = [column.strip() for column in next(reader, [])]
        try:
            indexes = [header.index(column) for column in columns]
        except ValueError:
            raise StationListError(f"{name} lacks one of the columns {', '.join(columns)}.") from None
        width = max(indexes) + 1
        for row in reader:
            if len(row) >= width:
                yield [row[i] for i in indexes]


def parse_gtfs(path: Path) -> list[StationRecord]:
    """Stations served by trains, the Metro or the Letbane, one per name."""
    with zipfile.ZipFile(path) as archive:
        routes: dict[str, int] = {}
        for route_id, route_type in _rows(archive, "routes.txt", ("route_id", "route_type")):
            products = route_products(route_type)
            if products:
                routes[route_id] = products
        trips: dict[str, int] = {}
        for trip_id, route_id in _rows(archive, "trips.txt", ("trip_id", "route_id")):
            if route_id in routes:
                trips[trip_id] = routes[route_id]
        served: dict[str, list[int]] = {}  # stop_id -> [products, weight]
        for trip_id, stop_id in _rows(archive, "stop_times.txt", ("trip_id", "stop_id")):
            products = trips.get(trip_id)
            if products:
                entry = served.setdefault(stop_id, [0, 0])
                entry[0] |= products
                entry[1] += 1
        by_name: dict[str, StationRecord] = {}
        for stop_id, stop_name in _rows(archive, "stops.txt", ("stop_id", "stop_name")):
            entry = served.get(stop_id)
            station_id = stop_id.strip().lstrip("0")
            name = " ".join(stop_name.split())[:120]
            if entry is None or not name or not _STATION_ID.match(station_id):
                continue
            products, weight = entry
            other = by_name.get(name)
            if other is not None:  # e.g. one stop per direction: keep the busier id
                station_id = station_id if weight > other.weight else other.id
                products, weight = products | other.products, weight + other.weight
            by_name[name] = StationRecord(station_id, name, products, weight)
    return sorted(by_name.values(), key=lambda record: record.name)


def download(
    url: str, target: Path, state: dict[str, Any], transport: httpx.BaseTransport | None = None
) -> dict[str, str] | None:
    """Fetch the timetable into ``target``; None if it is unchanged since the last import."""
    headers = {"User-Agent": f"RNV/{__version__}"}
    if state.get("source") == url and state.get("count"):
        if state.get("etag"):
            headers["If-None-Match"] = state["etag"]
        if state.get("last_modified"):
            headers["If-Modified-Since"] = state["last_modified"]
    timeout = httpx.Timeout(30, read=120)
    with httpx.Client(timeout=timeout, follow_redirects=True, transport=transport, headers=headers) as client:
        with client.stream("GET", url) as response:
            if response.status_code == 304:
                return None
            if response.status_code != 200:
                raise StationListError(f"The server answered with HTTP {response.status_code}.")
            size = 0
            with target.open("wb") as file:
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > MAX_DOWNLOAD_BYTES:
                        raise StationListError("The timetable file is too large.")
                    file.write(chunk)
            return {"etag": response.headers.get("etag", ""), "last_modified": response.headers.get("last-modified", "")}


# --- search


def fold(text: str) -> str:
    """A plain form for matching: "Køge", "koege" and "Koge" are equal, as are "Århus" and "Aarhus"."""
    text = text.casefold().replace("æ", "ae").replace("ø", "o").replace("å", "a")
    text = "".join(ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch))
    text = text.replace("aa", "a").replace("oe", "o")
    return " ".join(_ALIASES.get(word, word) for word in re.findall(r"[a-z0-9]+", text))


@dataclass(frozen=True)
class _Entry:
    id: str
    name: str
    products: int
    weight: int
    folded: str
    words: tuple[str, ...]

    def result(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "products": self.products}


class StationIndex:
    """The station list in memory (a few hundred entries), searched like the API's location search."""

    def __init__(self, rows: Iterable[StationEntry | StationRecord]) -> None:
        self.entries = [
            _Entry(row.id, row.name, row.products, row.weight, folded, tuple(folded.split()))
            for row in rows
            if (folded := fold(row.name))
        ]
        self._by_id = {entry.id: entry for entry in self.entries}

    def get(self, station_id: str) -> dict[str, Any] | None:
        entry = self._by_id.get(station_id)
        return entry.result() if entry else None

    def search(self, query: str, limit: int = MAX_RESULTS) -> list[dict[str, Any]]:
        wanted = fold(query)
        if len(wanted) < 2:
            return []
        tokens = wanted.split()
        ranked = []
        for entry in self.entries:
            if entry.folded == wanted:
                rank = 0
            elif entry.folded.startswith(wanted):
                rank = 1
            elif all(any(word.startswith(token) for word in entry.words) for token in tokens):
                rank = 2
            elif wanted in entry.folded:
                rank = 3
            else:
                continue
            # trains before Metro/Letbane, then the plainest name ("Køge St." before "Køge Nord St."), then the busiest
            ranked.append((rank, not entry.products & TRAIN_PRODUCTS, len(entry.words), -entry.weight, entry.name, entry))
        ranked.sort(key=lambda item: item[:5])
        return [item[-1].result() for item in ranked[:limit]]

    def resolve(self, name: str) -> dict[str, Any] | None:
        """The station a typed name means: an exact match, or the only search result."""
        wanted = fold(name)
        exact = [entry for entry in self.entries if entry.folded == wanted]
        if len(exact) == 1:
            return exact[0].result()
        results = self.search(name, 2)
        return results[0] if len(results) == 1 and not exact else None


# --- background updates


class StationList:
    """Keeps the station list up to date and serves searches from it."""

    def __init__(self, ctx: AppContext, transport: httpx.BaseTransport | None = None) -> None:
        self.ctx = ctx
        self.transport = transport
        self._index: StationIndex | None = None
        self._index_lock = threading.Lock()
        self._update_lock = threading.Lock()
        self._force = False
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.rail = RailMap(ctx.db.session)

    def network(self) -> RailNetwork | None:
        """The rail network for the route map, or None when none has been imported."""
        if not self.ctx.settings.load().station_list_url:
            return None
        network = self.rail.network()
        return None if network.empty else network

    def index(self) -> StationIndex | None:
        """The imported list, or None when there is none (station search then uses the API)."""
        if not self.ctx.settings.load().station_list_url:
            return None
        with self._index_lock:
            if self._index is None:
                with self.ctx.db.session() as db:
                    self._index = StationIndex(db.scalars(select(StationEntry)))
            index = self._index
        return index if index.entries else None

    def status(self) -> dict[str, Any]:
        with self.ctx.db.session() as db:
            state = dict(self.ctx.settings.get_state(db, STATE_KEY, {}))
            state["stations"] = db.scalar(select(func.count()).select_from(StationEntry)) or 0
        return state

    # thread control ---------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="rnv-stations", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=5)  # a download may still be running; the thread is a daemon
            self._thread = None

    def update_now(self) -> str:
        """Admin "update now": in the background when the worker runs, otherwise right away."""
        if self._thread is not None:
            self._force = True
            self._wake.set()
            return "started"
        return self.update_if_due(force=True)

    def _run(self) -> None:
        self._stop.wait(20)  # let the web server start first
        while not self._stop.is_set():
            force, self._force = self._force, False
            try:
                self.update_if_due(force=force)
            except Exception:
                log.exception("Station list update failed")
            self._wake.wait(CHECK_SECONDS)
            self._wake.clear()

    # updating ---------------------------------------------------------------

    def update_if_due(self, *, force: bool = False) -> str:
        """Returns "disabled", "fresh", "unchanged", "updated" or "failed"."""
        s = self.ctx.settings.load()
        url = s.station_list_url
        if not url:
            return "disabled"
        with self._update_lock:
            with self.ctx.db.session() as db:
                state = dict(self.ctx.settings.get_state(db, STATE_KEY, {}))
                if db.scalar(select(StationEntry.id).limit(1)) is None:
                    state["count"] = 0  # nothing imported (any more): download unconditionally
                elif "network" not in state:
                    state["count"] = 0  # imported by a version without the route map: once more
            if not force and not self._due(state, url, timedelta(days=s.station_list_refresh_days)):
                return "fresh"
            return self._update(url, state)

    @staticmethod
    def _due(state: dict[str, Any], url: str, refresh: timedelta) -> bool:
        now = utcnow()
        attempt = state.get("attempt")
        if attempt and now - datetime.fromisoformat(attempt) < RETRY_AFTER:
            return False
        checked = state.get("checked")
        current = state.get("source") == url and state.get("count")
        return not (current and checked and now - datetime.fromisoformat(checked) < refresh)

    def _update(self, url: str, state: dict[str, Any]) -> str:
        now = utcnow().isoformat(timespec="seconds")
        state["attempt"] = now
        result = "failed"
        # On the data volume: the container's /tmp is small and the timetable is ~60 MB.
        with tempfile.TemporaryDirectory(dir=self.ctx.boot.data_dir, prefix="gtfs-") as tmp:
            path = Path(tmp) / "timetable.zip"
            try:
                headers = download(url, path, state, self.transport)
                if headers is None:
                    state.update(checked=now, error="")
                    result = "unchanged"
                else:
                    records = parse_gtfs(path)
                    if not records:
                        raise StationListError("The timetable contains no train stations.")
                    try:
                        network = parse_network(path, {r.name: r.id for r in records})
                        state["network_error"] = ""
                    except Exception as exc:  # the station list is still useful without the map
                        log.exception("Reading the rail network failed")
                        network = NetworkData()
                        state["network_error"] = f"{exc.__class__.__name__}: {exc}"
                    self._replace(records, network)
                    state.update(
                        headers, source=url, count=len(records), network=len(network.patterns), updated=now,
                        checked=now, error="",
                    )
                    result = "updated"
            except Exception as exc:  # network, disk or a malformed file: keep the current list
                state["error"] = str(exc) if isinstance(exc, StationListError) else f"{exc.__class__.__name__}: {exc}"
        with self.ctx.db.session() as db:
            self.ctx.settings.set_state(db, STATE_KEY, state)
            if result == "updated":
                log_event(
                    db,
                    "system",
                    f"Station list updated: {state['count']} stations, {state['network']} train patterns for the map",
                )
            elif result == "failed":
                log_event(db, "system", f"Station list update failed: {state['error']}", level="warning")
        return result

    def _replace(self, records: list[StationRecord], network: NetworkData) -> None:
        with self.ctx.db.session() as db:
            db.execute(delete(StationEntry))
            db.add_all(StationEntry(id=r.id, name=r.name, products=r.products, weight=r.weight) for r in records)
            store_network(db, network)
        with self._index_lock:
            self._index = None
        self.rail.invalidate()
