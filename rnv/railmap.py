"""The rail network for the route map: track shapes, stop sequences and a small route search.

Everything comes from the GTFS timetable that the station list is imported from
(``stationlist.py``), so drawing a route costs no API calls:

* ``shapes.txt`` holds the track geometry of every train. Shapes are simplified to
  about 10 m and stored as encoded polylines.
* Every distinct stop sequence of trains, the Metro and the Letbane is kept as a
  *pattern* together with its shape and line name.
* A route is the pattern (or patterns, with changes) between two stations; each
  leg is drawn as the part of its shape between the two stops.

For connections with changes the route search picks the fewest changes, then the
shortest distance. That is the obvious route on the map, not necessarily the
connection Rejseplanen suggests at a given time; once a service has been checked,
the connections that Rejseplanen actually returned are drawn instead
(``observed_routes``).
"""

from __future__ import annotations

import heapq
import json
import logging
import math
import threading
import zipfile
from array import array
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .models import RailPattern, RailShape, RailStop, RailTransfer

if TYPE_CHECKING:
    from .rejseplan import Journey
    from .stationlist import StationIndex

log = logging.getLogger(__name__)

SIMPLIFY_METRES = 10
MAX_SNAP_METRES = 1500  # a stop further from its shape than this is drawn with a straight line
MAX_ROUTES = 3  # observed connections drawn at most
Point = tuple[float, float]  # (lat, lon)


# --- geometry


def distance(a: Point, b: Point) -> float:
    """Metres between two nearby points (equirectangular; plenty for Denmark)."""
    dy = (a[0] - b[0]) * 111_320
    dx = (a[1] - b[1]) * 111_320 * math.cos(math.radians((a[0] + b[0]) / 2))
    return math.hypot(dx, dy)


def encode_polyline(points: Iterable[Point]) -> str:
    """Google's encoded polyline format, precision 5."""
    out: list[str] = []
    last = (0, 0)
    for lat, lon in points:
        current = (round(lat * 1e5), round(lon * 1e5))
        for value in (current[0] - last[0], current[1] - last[1]):
            value = ~(value << 1) if value < 0 else value << 1
            while value >= 0x20:
                out.append(chr((0x20 | (value & 0x1F)) + 63))
                value >>= 5
            out.append(chr(value + 63))
        last = current
    return "".join(out)


def decode_polyline(text: str) -> list[Point]:
    points: list[Point] = []
    index = lat = lon = 0
    while index < len(text):
        deltas = []
        for _ in range(2):
            shift = result = 0
            while True:
                byte = ord(text[index]) - 63
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            deltas.append(~(result >> 1) if result & 1 else result >> 1)
        lat += deltas[0]
        lon += deltas[1]
        points.append((lat / 1e5, lon / 1e5))
    return points


def simplify(points: Sequence[Point], tolerance: float = SIMPLIFY_METRES) -> list[Point]:
    """Douglas–Peucker: drop points that lie within ``tolerance`` metres of the simplified line."""
    if len(points) < 3:
        return list(points)
    scale = math.cos(math.radians(points[0][0]))
    xy = [(lon * 111_320 * scale, lat * 111_320) for lat, lon in points]
    keep = bytearray(len(points))
    keep[0] = keep[-1] = 1
    stack = [(0, len(points) - 1)]
    while stack:
        first, last = stack.pop()
        (x1, y1), (x2, y2) = xy[first], xy[last]
        length = math.hypot(x2 - x1, y2 - y1)
        worst, worst_index = 0.0, -1
        for i in range(first + 1, last):
            x0, y0 = xy[i]
            if length:
                d = abs((x2 - x1) * (y1 - y0) - (x1 - x0) * (y2 - y1)) / length
            else:
                d = math.hypot(x0 - x1, y0 - y1)
            if d > worst:
                worst, worst_index = d, i
        if worst > tolerance:
            keep[worst_index] = 1
            stack.append((first, worst_index))
            stack.append((worst_index, last))
    return [point for point, kept in zip(points, keep, strict=True) if kept]


def _project(p: Point, a: Point, b: Point) -> tuple[float, Point]:
    """Position (0–1) and point of ``p`` projected onto the segment a–b."""
    scale = math.cos(math.radians(p[0]))
    ax, ay, bx, by = a[1] * scale, a[0], b[1] * scale, b[0]
    px, py = p[1] * scale, p[0]
    dx, dy = bx - ax, by - ay
    length = dx * dx + dy * dy
    t = 0.0 if not length else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length))
    return t, (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


def _snap(shape: Sequence[Point], p: Point, start: tuple[int, float] = (0, 0.0)) -> tuple[float, int, float, Point]:
    """The nearest point to ``p`` on the shape at or after ``start`` (segment, position):
    (distance, segment, position, point)."""
    best: tuple[float, int, float, Point] = (math.inf, 0, 0.0, shape[0])
    for i in range(start[0], len(shape) - 1):
        a, b = shape[i], shape[i + 1]
        t, q = _project(p, a, b)
        if i == start[0] and t < start[1]:  # not backwards on the segment we start on
            t = start[1]
            q = (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
        d = distance(p, q)
        if d < best[0]:
            best = (d, i, t, q)
    return best


def slice_shape(shape: Sequence[Point], a: Point, b: Point) -> list[Point] | None:
    """The part of the shape between the points nearest to ``a`` and ``b`` (in travel direction).

    None if either stop is not near the shape. Ring lines (the shape ends where it starts) wrap around."""
    if len(shape) < 2:
        return None
    da, ia, ta, pa = _snap(shape, a)
    if da > MAX_SNAP_METRES:
        return None
    db, ib, tb, pb = _snap(shape, b, (ia, ta))
    if db <= MAX_SNAP_METRES:
        return [pa, *shape[ia + 1 : ib + 1], pb]
    if distance(shape[0], shape[-1]) < MAX_SNAP_METRES:  # a ring: continue from its start
        db, ib, tb, pb = _snap(shape, b)
        if db <= MAX_SNAP_METRES:
            return [pa, *shape[ia + 1 :], *shape[1 : ib + 1], pb]
    return None


# --- import from the GTFS timetable


@dataclass
class NetworkData:
    stops: list[tuple[str, str, float, float]] = field(default_factory=list)  # id, station id, lat, lon
    patterns: list[tuple[str, str, int, list[str]]] = field(default_factory=list)  # shape, line, products, stops
    shapes: dict[str, str] = field(default_factory=dict)  # shape id -> encoded polyline
    transfers: list[tuple[str, str]] = field(default_factory=list)


def parse_network(path: Path, station_by_name: dict[str, str]) -> NetworkData:
    """Read the rail network from a GTFS zip. ``station_by_name`` maps station names to station-list ids.

    Raises ``StationListError`` (from ``stationlist``) for a malformed file; a timetable without
    ``shapes.txt`` gives an empty network (the map is then not shown)."""
    from .stationlist import StationListError, _rows, route_products

    data = NetworkData()
    with zipfile.ZipFile(path) as archive:
        names = {item.filename.rsplit("/", 1)[-1] for item in archive.infolist()}
        if "shapes.txt" not in names:
            return data
        routes: dict[str, tuple[int, str]] = {}
        for route_id, route_type, short_name in _rows(
            archive, "routes.txt", ("route_id", "route_type", "route_short_name")
        ):
            products = route_products(route_type)
            if products:
                routes[route_id] = (products, short_name.strip()[:40])
        trips: dict[str, tuple[str, str]] = {}  # trip -> (route, shape)
        for trip_id, route_id, shape_id in _rows(archive, "trips.txt", ("trip_id", "route_id", "shape_id")):
            if route_id in routes and shape_id:
                trips[trip_id] = (route_id, shape_id)
        # Stop sequences, compactly: one array per trip of (stop_sequence << 20 | stop number).
        stop_numbers: dict[str, int] = {}
        sequences: dict[str, array] = {}
        for trip_id, stop_id, sequence in _rows(archive, "stop_times.txt", ("trip_id", "stop_id", "stop_sequence")):
            if trip_id not in trips:
                continue
            number = stop_numbers.setdefault(stop_id, len(stop_numbers))
            try:
                value = int(sequence) << 20 | number
            except ValueError:
                continue
            sequences.setdefault(trip_id, array("q")).append(value)
        if len(stop_numbers) >= 1 << 20:
            raise StationListError("The timetable has too many stops.")
        stop_ids = [""] * len(stop_numbers)
        for stop_id, number in stop_numbers.items():
            stop_ids[number] = stop_id
        patterns: dict[tuple[str, tuple[int, ...]], tuple[int, str]] = {}
        for trip_id, values in sequences.items():
            route_id, shape_id = trips[trip_id]
            stops = tuple(value & 0xFFFFF for value in sorted(values))
            if len(stops) >= 2:
                patterns.setdefault((shape_id, stops), routes[route_id])
        del sequences

        def clean(stop_id: str) -> str:
            return stop_id.strip().lstrip("0")

        used = {stop_ids[n] for _, stops in patterns for n in stops}
        stops_by_id: dict[str, tuple[str, float, float]] = {}
        for stop_id, stop_name, lat, lon in _rows(archive, "stops.txt", ("stop_id", "stop_name", "stop_lat", "stop_lon")):
            if stop_id not in used:
                continue
            station_id = station_by_name.get(" ".join(stop_name.split())[:120])
            try:
                point = (float(lat), float(lon))
            except ValueError:
                continue
            if station_id and -90 <= point[0] <= 90 and -180 <= point[1] <= 180:
                stops_by_id[stop_id] = (station_id, *point)
        data.stops = [(clean(stop_id), *values) for stop_id, values in stops_by_id.items()]

        shape_ids = set()
        for (shape_id, stops), (products, line) in patterns.items():
            ids = [stop_ids[n] for n in stops]
            if all(stop_id in stops_by_id for stop_id in ids):
                data.patterns.append((shape_id, line, products, [clean(stop_id) for stop_id in ids]))
                shape_ids.add(shape_id)

        points: dict[str, array] = {}
        for shape_id, lat, lon, sequence in _rows(
            archive, "shapes.txt", ("shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence")
        ):
            if shape_id in shape_ids:
                try:
                    points.setdefault(shape_id, array("d")).extend((float(sequence), float(lat), float(lon)))
                except ValueError:
                    continue
        for shape_id, values in points.items():
            rows = sorted(zip(values[0::3], values[1::3], values[2::3], strict=True))
            data.shapes[shape_id] = encode_polyline(simplify([(lat, lon) for _, lat, lon in rows]))
        data.patterns = [p for p in data.patterns if p[0] in data.shapes]

        if "transfers.txt" in names:
            pairs = set()
            for from_stop, to_stop in _rows(archive, "transfers.txt", ("from_stop_id", "to_stop_id")):
                if from_stop != to_stop and from_stop in stops_by_id and to_stop in stops_by_id:
                    a, b = clean(from_stop), clean(to_stop)
                    pairs.add((a, b))
                    pairs.add((b, a))
            data.transfers = sorted(pairs)
    return data


def store_network(db: Session, data: NetworkData) -> None:
    for table in (RailStop, RailPattern, RailShape, RailTransfer):
        db.execute(delete(table))
    db.add_all(RailStop(id=i, station_id=s, lat=lat, lon=lon) for i, s, lat, lon in data.stops)
    db.add_all(
        RailPattern(shape_id=shape, line=line, products=products, stops=json.dumps(stops))
        for shape, line, products, stops in data.patterns
    )
    db.add_all(RailShape(id=shape, points=points) for shape, points in data.shapes.items())
    db.add_all(RailTransfer(from_stop=a, to_stop=b) for a, b in data.transfers)


# --- route search


@dataclass(frozen=True)
class _Pattern:
    shape_id: str
    line: str
    products: int
    stops: tuple[str, ...]
    groups: tuple[str, ...]
    km: tuple[float, ...]  # cumulative straight-line distance between consecutive stops


@dataclass(frozen=True)
class Leg:
    pattern: int  # index into RailNetwork.patterns, or -1 for a straight line
    from_stop: str
    to_stop: str
    line: str = ""


class RailNetwork:
    """The imported network in memory (a few hundred patterns), with shapes loaded on demand."""

    def __init__(self, db: Session) -> None:
        self.stops: dict[str, tuple[str, float, float]] = {
            row.id: (row.station_id, row.lat, row.lon) for row in db.scalars(select(RailStop))
        }
        parent: dict[str, str] = {}

        def find(x: str) -> str:
            while parent.get(x, x) != x:
                parent[x] = parent.get(parent[x], parent[x])
                x = parent[x]
            return x

        for row in db.scalars(select(RailTransfer)):
            a, b = self.stops.get(row.from_stop), self.stops.get(row.to_stop)
            if a and b:
                parent[find(a[0])] = find(b[0])
        # Stops are grouped by station (same name) and by walking transfers.
        self.group = {stop_id: find(station_id) for stop_id, (station_id, _, _) in self.stops.items()}
        self.station_group = {station_id: find(station_id) for station_id, _, _ in self.stops.values()}
        self.patterns: list[_Pattern] = []
        self.by_group: dict[str, list[tuple[int, int]]] = {}
        for row in db.scalars(select(RailPattern).order_by(RailPattern.id)):
            stops = tuple(s for s in json.loads(row.stops) if s in self.stops)
            if len(stops) < 2:
                continue
            km = [0.0]
            for a, b in zip(stops, stops[1:]):
                km.append(km[-1] + distance(self.point(a), self.point(b)) / 1000)
            index = len(self.patterns)
            groups = tuple(self.group[s] for s in stops)
            self.patterns.append(_Pattern(row.shape_id, row.line, row.products, stops, groups, tuple(km)))
            for position, group in enumerate(groups):
                self.by_group.setdefault(group, []).append((index, position))
        self._shapes: dict[str, list[Point]] = {}
        self._lock = threading.Lock()
        self._engine = db.get_bind()

    @property
    def empty(self) -> bool:
        return not self.patterns

    def point(self, stop_id: str) -> Point:
        _, lat, lon = self.stops[stop_id]
        return lat, lon

    def station_point(self, station_id: str) -> Point | None:
        stop = self.stops.get(station_id)
        if stop is not None:
            return stop[1], stop[2]
        for _, lat, lon in (s for s in self.stops.values() if s[0] == station_id):
            return lat, lon
        return None

    def shape(self, shape_id: str) -> list[Point]:
        with self._lock:
            cached = self._shapes.get(shape_id)
        if cached is not None:
            return cached
        with Session(self._engine) as db:
            row = db.get(RailShape, shape_id)
            points = decode_polyline(row.points) if row else []
        with self._lock:
            self._shapes[shape_id] = points
        return points

    # searching ---------------------------------------------------------------

    def route(self, origin: str, dest: str, products: int = 0, max_changes: int = 0) -> list[Leg] | None:
        """Fewest changes, then the shortest distance, using trains of ``products`` (0 = any)."""
        start, goal = self.station_group.get(origin), self.station_group.get(dest)
        if start is None or goal is None or start == goal:
            return None
        best: dict[str, tuple[int, float]] = {start: (-1, 0.0)}
        heap: list[tuple[int, float, int, str, tuple[Leg, ...]]] = [(-1, 0.0, 0, start, ())]
        counter = 0
        while heap:
            changes, km, _, group, legs = heapq.heappop(heap)
            if group == goal:
                return list(legs)
            if (changes, km) > best.get(group, (changes, km)):
                continue
            for index, position in self.by_group.get(group, ()):
                pattern = self.patterns[index]
                if products and pattern.products and not pattern.products & products:
                    continue
                if legs and legs[-1].pattern == index:
                    continue
                next_changes = changes + 1
                if next_changes > max_changes:
                    continue
                for k in range(position + 1, len(pattern.stops)):
                    target = pattern.groups[k]
                    if target == group:
                        continue
                    next_km = km + pattern.km[k] - pattern.km[position]
                    if (next_changes, next_km) < best.get(target, (math.inf, math.inf)):
                        best[target] = (next_changes, next_km)
                        counter += 1
                        leg = Leg(index, pattern.stops[position], pattern.stops[k], pattern.line)
                        heapq.heappush(heap, (next_changes, next_km, counter, target, (*legs, leg)))
        return None

    def leg_between(self, from_stop: str, to_stop: str, line: str = "") -> Leg:
        """The pattern that runs from one stop to another (shortest stretch), else a straight line."""
        a = self.group.get(from_stop) or self.station_group.get(from_stop)
        b = self.group.get(to_stop) or self.station_group.get(to_stop)
        best: tuple[float, Leg] | None = None
        if a and b:
            for index, i in self.by_group.get(a, ()):
                pattern = self.patterns[index]
                for k in range(i + 1, len(pattern.stops)):
                    if pattern.groups[k] == b:
                        km = pattern.km[k] - pattern.km[i]
                        if best is None or km < best[0]:
                            best = (km, Leg(index, pattern.stops[i], pattern.stops[k], line or pattern.line))
                        break
        return best[1] if best else Leg(-1, from_stop, to_stop, line)

    # drawing ----------------------------------------------------------------

    def _stop_point(self, stop_id: str) -> Point | None:
        if stop_id in self.stops:
            return self.point(stop_id)
        return self.station_point(stop_id)

    def draw(self, legs: Sequence[Leg], names: StationIndex | None) -> dict[str, Any] | None:
        """JSON for the map: one polyline per leg (following the track where possible)."""
        drawn = []
        for leg in legs:
            a, b = self._stop_point(leg.from_stop), self._stop_point(leg.to_stop)
            if a is None or b is None:
                return None
            points = None
            if leg.pattern >= 0:
                points = slice_shape(self.shape(self.patterns[leg.pattern].shape_id), a, b)
            drawn.append(
                {
                    "line": leg.line,
                    "from": _name(names, self, leg.from_stop),
                    "to": _name(names, self, leg.to_stop),
                    "points": [[round(lat, 5), round(lon, 5)] for lat, lon in (points or [a, b])],
                    "approx": points is None,
                }
            )
        return {"legs": drawn}


def _name(names: StationIndex | None, network: RailNetwork, stop_id: str) -> str:
    station_id = network.stops[stop_id][0] if stop_id in network.stops else stop_id
    entry = names.get(station_id) if names else None
    return entry["name"] if entry else ""


def typical_route(
    network: RailNetwork, names: StationIndex | None, origin: str, dest: str, products: int, max_changes: int
) -> dict[str, Any] | None:
    legs = network.route(origin, dest, products, max_changes)
    if legs is None and products:
        legs = network.route(origin, dest, 0, max_changes)  # e.g. train types the timetable classifies otherwise
    if legs is None:
        a, b = network.station_point(origin), network.station_point(dest)
        if a is None or b is None:
            return None
        legs = [Leg(-1, origin, dest)]
        kind = "straight"
    else:
        kind = "typical"
    drawn = network.draw(legs, names)
    return {"kind": kind, "routes": [drawn]} if drawn else None


def observed_routes(network: RailNetwork, names: StationIndex | None, journeys: Iterable[Journey]) -> dict[str, Any] | None:
    """The distinct connections Rejseplanen returned for a service, most frequent first."""
    counts: Counter[tuple[tuple[str, str, str], ...]] = Counter()
    for journey in journeys:
        if journey.legs:
            counts[tuple((str(o), str(d), str(line)) for o, d, line in journey.legs)] += 1
    routes = []
    for legs, _ in counts.most_common(MAX_ROUTES):
        drawn = network.draw([network.leg_between(o, d, line) for o, d, line in legs], names)
        if drawn:
            routes.append(drawn)
    return {"kind": "observed", "routes": routes} if routes else None


class RailMap:
    """Holds the network in memory and rebuilds it after an import."""

    def __init__(self, db_factory) -> None:
        self._db_factory = db_factory
        self._network: RailNetwork | None = None
        self._lock = threading.Lock()

    def network(self) -> RailNetwork:
        with self._lock:
            if self._network is None:
                with self._db_factory() as db:
                    self._network = RailNetwork(db)
            return self._network

    def invalidate(self) -> None:
        with self._lock:
            self._network = None
