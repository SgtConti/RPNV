"""Rejseplanen API 2.0 client and response parsing.

The API is a HAFAS ReST interface. RNV only uses the JSON format (the
announced 2026-11-25 change to nested notes affects XML only) and is lenient
about response shapes: lists may arrive as single objects, booleans as strings.

Services used:
  location.name   – station search
  departureBoard  – direct trains (with ``direction`` filter and ``passlist``)
  trip            – connections with changes
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime, time, timedelta
from typing import Any, Protocol
from urllib.parse import urljoin, urlsplit

import httpx

from . import __version__

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://www.rejseplan.dk/api/"

# Product classes ("products" request bitmask / "cls" in responses)
PRODUCT_CLASSES: tuple[tuple[int, str], ...] = (
    (1, "InterCity (IC)"),
    (2, "InterCity Lyn (ICL)"),
    (4, "Regional train (Re)"),
    (8, "Other trains (local, international)"),
    (16, "S-tog"),
    (1024, "Metro"),
    (2048, "Letbane"),
)
TRAIN_PRODUCTS = 1 | 2 | 4 | 8 | 16
ALL_PRODUCTS = sum(bit for bit, _ in PRODUCT_CLASSES)

_NO_RESULT_CODES = frozenset({"SVC_NO_RESULT", "SVC_NO_MATCH"})
_AUTH_CODES = frozenset({"API_AUTH"})
_QUOTA_CODES = frozenset({"API_QUOTA", "API_TOO_MANY_REQUESTS"})
_RIDE_LEG_TYPES = frozenset({"JNY"})


class RejseplanError(Exception):
    def __init__(self, message: str, code: str = "", status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class RejseplanAuthError(RejseplanError):
    """The access ID was rejected."""


class RejseplanQuotaError(RejseplanError):
    """The API (or RNV's own monthly budget) refuses further calls."""


@dataclass
class Station:
    id: str
    name: str
    products: int = 0
    lat: float | None = None
    lon: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Journey:
    """One train (or connection) between the watched stations."""

    key: str
    name: str
    planned_dep: datetime
    category: str = ""
    direction: str = ""
    rt_dep: datetime | None = None
    planned_arr: datetime | None = None
    rt_arr: datetime | None = None
    dep_track: str = ""
    rt_dep_track: str = ""
    arr_track: str = ""
    rt_arr_track: str = ""
    cancelled: bool = False
    partially_cancelled: bool = False
    cancel_reason: str = ""  # "" | cancelled | skips_stop | leg_cancelled | broken
    cancel_detail: str = ""  # station (skips_stop) or train (leg_cancelled)
    changes: int = 0
    messages: list[str] = field(default_factory=list)
    products: int = 0  # product classes of the rides; 0 = unknown
    legs: list[list[str]] = field(default_factory=list)  # connections: [from station id, to station id, train]

    def matches_products(self, products: int) -> bool:
        """Whether the journey passes a ``products`` filter (0 = all trains)."""
        return not products or not self.products or bool(self.products & products)

    @property
    def expected_dep(self) -> datetime:
        return self.rt_dep or self.planned_dep

    @property
    def expected_arr(self) -> datetime | None:
        return self.rt_arr or self.planned_arr

    @property
    def has_realtime(self) -> bool:
        """Whether the source currently knows how the train runs; without it the delays below are 0."""
        return self.rt_dep is not None or self.rt_arr is not None

    def departed(self, now: datetime) -> bool:
        return self.expected_dep < now - timedelta(minutes=1)

    @property
    def dep_delay(self) -> int:
        return _delay_minutes(self.planned_dep, self.rt_dep)

    @property
    def arr_delay(self) -> int:
        return _delay_minutes(self.planned_arr, self.rt_arr)

    def delay_for(self, basis: str) -> int:
        if basis == "departure":
            return self.dep_delay
        if basis == "arrival" and self.planned_arr is not None:
            return self.arr_delay
        return max(self.dep_delay, self.arr_delay)

    @property
    def dep_track_label(self) -> str:
        return _track_label(self.dep_track, self.rt_dep_track)

    @property
    def arr_track_label(self) -> str:
        return _track_label(self.arr_track, self.rt_arr_track)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for name in ("planned_dep", "rt_dep", "planned_arr", "rt_arr"):
            if data[name] is not None:
                data[name] = data[name].isoformat()
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Journey:
        known = {f.name for f in fields(cls)}
        values = {k: v for k, v in data.items() if k in known}
        for name in ("planned_dep", "rt_dep", "planned_arr", "rt_arr"):
            if values.get(name):
                values[name] = datetime.fromisoformat(values[name])
        return cls(**values)


def match_key(key: str) -> str:
    """A journey key reduced to what every data source agrees on: the last word of each
    train's name (its number, or the line for S-Tog/Metro/Letbane) and the planned departure.

    Sources spell names differently ("S-Tog C" / "C", "Re 1060" / "1060"), so the poller
    uses this to recognise a train it already knows when the source changes."""
    names, sep, when = key.rpartition("|")
    if not sep:
        return key
    parts = [(name.split() or [""])[-1].upper() for name in names.split("+")]
    return "+".join(parts) + "|" + when


def _delay_minutes(planned: datetime | None, actual: datetime | None) -> int:
    if planned is None or actual is None:
        return 0
    return round((actual - planned).total_seconds() / 60)


def _track_label(planned: str, realtime: str) -> str:
    if realtime and planned and realtime != planned:
        return f"{planned} → {realtime}"
    return realtime or planned


# --- generic helpers for HAFAS JSON


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _children(obj: dict[str, Any], container: str, item: str) -> list[dict[str, Any]]:
    """``obj[container][item]`` as a list, tolerating a bare list or single object."""
    value = obj.get(container)
    if isinstance(value, dict):
        value = value.get(item)
    return [x for x in _as_list(value) if isinstance(x, dict)]


def _is_true(obj: dict[str, Any], *names: str) -> bool:
    for name in names:
        value = obj.get(name)
        if value is True or (isinstance(value, str) and value.lower() == "true"):
            return True
    return False


def _is_false(obj: dict[str, Any], name: str) -> bool:
    value = obj.get(name)
    return value is False or (isinstance(value, str) and value.lower() == "false")


def _to_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_dt(day: str | None, clock: str | None) -> datetime | None:
    if not day or not clock:
        return None
    try:
        parsed_day = date.fromisoformat(day[:10])
    except ValueError:
        match = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{2}|\d{4})", day.strip())
        if not match:
            return None
        d, m, y = (int(g) for g in match.groups())
        parsed_day = date(y + 2000 if y < 100 else y, m, d)
    match = re.match(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", clock.strip())
    if not match:
        return None
    hours, minutes, seconds = int(match[1]), int(match[2]), int(match[3] or 0)
    extra_days, hours = divmod(hours, 24)  # HAFAS may use 24:xx for after midnight
    return datetime.combine(parsed_day, time(hours, minutes, seconds)) + timedelta(days=extra_days)


def _parse_rt(planned: datetime | None, rt_day: str | None, rt_clock: str | None, planned_day: str | None) -> datetime | None:
    if not rt_clock:
        return None
    actual = _parse_dt(rt_day or planned_day, rt_clock)
    if actual is not None and planned is not None and not rt_day:
        # No realtime date given: pick the day that keeps the time close to the plan.
        if actual < planned - timedelta(hours=12):
            actual += timedelta(days=1)
        elif actual > planned + timedelta(hours=12):
            actual -= timedelta(days=1)
    return actual


def _norm_name(name: str) -> str:
    return re.sub(r"[^0-9a-zæøåäöü]", "", (name or "").casefold())


def _stop_matches(stop: dict[str, Any], station_id: str, station_name: str) -> bool:
    wanted = str(station_id or "").lstrip("0")
    if wanted:
        for key in ("extId", "mainMastExtId"):
            candidate = str(stop.get(key) or "").lstrip("0")
            if candidate and candidate == wanted:
                return True
        if f"@L={station_id}@" in str(stop.get("id") or ""):
            return True
    return bool(station_name) and _norm_name(stop.get("name", "")) == _norm_name(station_name)


def _product(obj: dict[str, Any]) -> dict[str, Any]:
    for key in ("ProductAtStop", "Product"):
        value = obj.get(key)
        if isinstance(value, list):
            value = value[0] if value else None
        if isinstance(value, dict):
            return value
    return {}


def _train_name(obj: dict[str, Any]) -> tuple[str, str]:
    product = _product(obj)
    name = str(obj.get("name") or product.get("name") or "").strip()
    category = str(product.get("catOutL") or product.get("catOut") or obj.get("category") or "").strip()
    return re.sub(r"\s+", " ", name) or category or "Train", category


def _messages(obj: dict[str, Any]) -> list[str]:
    """Disruption messages (HIM) and realtime notes attached to a departure/leg/trip."""
    texts: list[str] = []
    for message in _children(obj, "Messages", "Message"):
        if _is_false(message, "act"):
            continue
        head = str(message.get("head") or "").strip()
        lead = str(message.get("lead") or message.get("text") or "").strip()
        text = f"{head}: {lead}" if head and lead and lead != head else head or lead
        if text:
            texts.append(text[:300])
    for note in _children(obj, "Notes", "Note"):
        if str(note.get("type") or "").upper() == "R":
            value = str(note.get("value") or note.get("txtN") or "").strip()
            if value:
                texts.append(value[:300])
    return list(dict.fromkeys(texts))


def _track(obj: dict[str, Any], track_key: str, platform_key: str) -> str:
    value = obj.get(track_key)
    if not value:
        platform = obj.get(platform_key)
        if isinstance(platform, dict):
            value = platform.get("text")
    return str(value or "").strip()


# --- parsers


def parse_locations(data: dict[str, Any]) -> list[Station]:
    items = data.get("stopLocationOrCoordLocation")
    if items is None:
        location_list = data.get("LocationList") if isinstance(data.get("LocationList"), dict) else data
        items = location_list.get("StopLocation")
    stations: list[Station] = []
    for item in _as_list(items):
        if not isinstance(item, dict):
            continue
        stop = item.get("StopLocation", item if "extId" in item else None)
        if not isinstance(stop, dict):
            continue
        ext_id = str(stop.get("extId") or "").strip()
        if not ext_id:
            match = re.search(r"@L=(\d+)@", str(stop.get("id") or ""))
            ext_id = match.group(1) if match else ""
        name = str(stop.get("name") or "").strip()
        if not ext_id or not name:
            continue
        products = _to_int(stop.get("products"))
        if not products:
            for product in _as_list(stop.get("productAtStop")):
                if isinstance(product, dict):
                    products |= _to_int(product.get("cls"))
        stations.append(
            Station(id=ext_id, name=name, products=products, lat=_to_float(stop.get("lat")), lon=_to_float(stop.get("lon")))
        )
    return stations


def parse_departure_board(
    data: dict[str, Any],
    *,
    origin_id: str,
    origin_name: str,
    dest_id: str,
    dest_name: str,
    direction_filtered: bool,
) -> list[Journey]:
    """Departures from the origin that call at the destination later on.

    The passlist (``Stops``) provides the arrival time at the destination and
    stop-level cancellations. Without a direction filter, departures whose
    passlist does not contain the destination are dropped.
    """
    board = data["DepartureBoard"] if isinstance(data.get("DepartureBoard"), dict) else data
    journeys: list[Journey] = []
    for dep in _as_list(board.get("Departure")):
        if not isinstance(dep, dict):
            continue
        planned_dep = _parse_dt(dep.get("date"), dep.get("time"))
        if planned_dep is None:
            continue
        name, category = _train_name(dep)
        cancelled = _is_true(dep, "cancelled")
        reason, detail = ("cancelled" if cancelled else ""), ""
        planned_arr = rt_arr = None
        arr_track = rt_arr_track = ""
        stops = _children(dep, "Stops", "Stop")
        if stops:
            origin_idx = next((i for i, s in enumerate(stops) if _stop_matches(s, origin_id, origin_name)), None)
            later = stops[origin_idx + 1 :] if origin_idx is not None else stops
            dest_stop = next((s for s in later if _stop_matches(s, dest_id, dest_name)), None)
            if dest_stop is None and not direction_filtered:
                continue
            if dest_stop is not None:
                arr_day = dest_stop.get("arrDate") or dest_stop.get("depDate")
                planned_arr = _parse_dt(arr_day, dest_stop.get("arrTime") or dest_stop.get("depTime"))
                rt_arr = _parse_rt(
                    planned_arr,
                    dest_stop.get("rtArrDate") or dest_stop.get("rtDepDate"),
                    dest_stop.get("rtArrTime") or (None if dest_stop.get("arrTime") else dest_stop.get("rtDepTime")),
                    arr_day,
                )
                arr_track = str(dest_stop.get("arrTrack") or dest_stop.get("depTrack") or "")
                rt_arr_track = str(dest_stop.get("rtArrTrack") or dest_stop.get("rtDepTrack") or "")
                if not cancelled and (_is_true(dest_stop, "cancelled") or _is_false(dest_stop, "rtAlighting")):
                    cancelled, reason, detail = True, "skips_stop", dest_name
            if origin_idx is not None and not cancelled:
                origin_stop = stops[origin_idx]
                if _is_true(origin_stop, "cancelled") or _is_false(origin_stop, "rtBoarding"):
                    cancelled, reason, detail = True, "skips_stop", origin_name
        elif not direction_filtered:
            continue
        journeys.append(
            Journey(
                key=f"{name}|{planned_dep:%Y-%m-%dT%H:%M}",
                name=name,
                category=category,
                direction=str(dep.get("direction") or "").strip(),
                planned_dep=planned_dep,
                rt_dep=_parse_rt(planned_dep, dep.get("rtDate"), dep.get("rtTime"), dep.get("date")),
                planned_arr=planned_arr,
                rt_arr=rt_arr,
                dep_track=_track(dep, "track", "platform"),
                rt_dep_track=_track(dep, "rtTrack", "rtPlatform"),
                arr_track=arr_track,
                rt_arr_track=rt_arr_track,
                cancelled=cancelled,
                partially_cancelled=_is_true(dep, "partCancelled"),
                cancel_reason=reason,
                cancel_detail=detail,
                messages=_messages(dep),
                products=_to_int(_product(dep).get("cls")),
            )
        )
    journeys.sort(key=lambda j: j.planned_dep)
    return journeys


def parse_trips(data: dict[str, Any]) -> list[Journey]:
    """Connections from a trip search. Realtime alternatives are skipped."""
    journeys: list[Journey] = []
    for trip in _as_list(data.get("Trip")):
        if not isinstance(trip, dict) or _is_true(trip, "alternative"):
            continue
        legs = _children(trip, "LegList", "Leg")
        rides = [leg for leg in legs if str(leg.get("type") or "JNY").upper() in _RIDE_LEG_TYPES]
        if not rides:
            continue
        first_origin = rides[0].get("Origin") or {}
        last_dest = rides[-1].get("Destination") or {}
        planned_dep = _parse_dt(first_origin.get("date"), first_origin.get("time"))
        if planned_dep is None:
            continue
        planned_arr = _parse_dt(last_dest.get("date"), last_dest.get("time"))
        names = [_train_name(leg)[0] for leg in rides]
        cancelled, reason, detail = False, "", ""
        for leg, name in zip(rides, names, strict=True):
            origin, dest = leg.get("Origin") or {}, leg.get("Destination") or {}
            if (
                _is_true(leg, "cancelled")
                or _is_true(origin, "cancelled")
                or _is_true(dest, "cancelled")
                or _is_false(origin, "rtBoarding")
                or _is_false(dest, "rtAlighting")
            ):
                cancelled = True
                reason, detail = ("leg_cancelled", name) if len(rides) > 1 else ("cancelled", "")
                break
        if not cancelled and (_is_false(trip, "valid") or any(_is_false(leg, "reachable") for leg in rides)):
            cancelled, reason = True, "broken"
        messages = _messages(trip)
        products = 0
        for leg in rides:
            messages.extend(_messages(leg))
            products |= _to_int(_product(leg).get("cls"))
        journeys.append(
            Journey(
                key="+".join(names) + f"|{planned_dep:%Y-%m-%dT%H:%M}",
                name=" + ".join(names),
                category=_train_name(rides[0])[1],
                direction=str(rides[0].get("direction") or "").strip(),
                planned_dep=planned_dep,
                rt_dep=_parse_rt(planned_dep, first_origin.get("rtDate"), first_origin.get("rtTime"), first_origin.get("date")),
                planned_arr=planned_arr,
                rt_arr=_parse_rt(planned_arr, last_dest.get("rtDate"), last_dest.get("rtTime"), last_dest.get("date")),
                dep_track=_track(first_origin, "track", "platform"),
                rt_dep_track=_track(first_origin, "rtTrack", "rtPlatform"),
                arr_track=_track(last_dest, "track", "platform"),
                rt_arr_track=_track(last_dest, "rtTrack", "rtPlatform"),
                cancelled=cancelled,
                partially_cancelled=any(_is_true(leg, "partCancelled") for leg in rides),
                cancel_reason=reason,
                cancel_detail=detail,
                changes=len(rides) - 1,
                legs=[
                    [
                        str((leg.get("Origin") or {}).get("extId") or ""),
                        str((leg.get("Destination") or {}).get("extId") or ""),
                        name,
                    ]
                    for leg, name in zip(rides, names, strict=True)
                ],
                messages=list(dict.fromkeys(messages)),
                products=products,
            )
        )
    journeys.sort(key=lambda j: j.planned_dep)
    return journeys


# --- HTTP client


class ApiClient(Protocol):
    def search_stations(self, query: str, max_results: int = 10) -> list[Station]: ...

    def departure_board(
        self, station_id: str, start: datetime, duration_minutes: int, products: int | None, direction: str | None
    ) -> dict[str, Any]: ...

    def trip(
        self,
        origin_id: str,
        dest_id: str,
        start: datetime,
        products: int | None,
        max_changes: int | None,
        context: str | None = None,
    ) -> dict[str, Any]: ...

    def close(self) -> None: ...

    def __enter__(self) -> ApiClient: ...

    def __exit__(self, *exc: object) -> None: ...


class RejseplanClient:
    def __init__(
        self,
        base_url: str,
        access_id: str,
        *,
        timeout: float = 15,
        lang: str = "da",
        on_request: Callable[[bool], None] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/") + "/"
        self._access_id = access_id
        self._lang = lang
        self._on_request = on_request
        # Redirects are not followed: the access ID is part of every URL and would travel along.
        self._http = httpx.Client(
            timeout=timeout,
            follow_redirects=False,
            headers={"Accept": "application/json", "User-Agent": f"RNV/{__version__}"},
            transport=transport,
        )

    def __enter__(self) -> RejseplanClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _scrub(self, text: str) -> str:
        return text.replace(self._access_id, "***") if self._access_id else text

    def _count(self, ok: bool) -> None:
        if self._on_request is not None:
            try:
                self._on_request(ok)
            except Exception:  # usage accounting must never break a request
                log.exception("Could not record API usage")

    def request(self, service: str, params: dict[str, Any]) -> dict[str, Any]:
        query = {k: v for k, v in params.items() if v is not None and v != ""}
        query.update(accessId=self._access_id, format="json")
        if self._lang:
            query.setdefault("lang", self._lang)
        try:
            response = self._http.get(self.base_url + service, params=query)
        except httpx.HTTPError as exc:
            self._count(False)
            raise RejseplanError(self._scrub(f"Could not reach Rejseplanen ({exc.__class__.__name__}: {exc})")) from None
        if response.has_redirect_location:
            self._count(False)
            target = urlsplit(urljoin(str(response.url), response.headers["location"]))._replace(query="", fragment="")
            raise RejseplanError(
                self._scrub(
                    f"Rejseplanen redirects to {target.geturl()} – update the API base URL "
                    "(Admin → Settings → Rejseplanen API)."
                ),
                status=response.status_code,
            )
        try:
            data = response.json()
        except ValueError:
            data = None
        code = str(data.get("errorCode") or "") if isinstance(data, dict) else ""
        text = str(data.get("errorText") or "") if isinstance(data, dict) else ""
        if code in _NO_RESULT_CODES:
            self._count(True)
            return {}
        if code in _QUOTA_CODES or (response.status_code == 429 and code not in _AUTH_CODES):
            self._count(False)
            raise RejseplanQuotaError(
                self._scrub(f"Rejseplanen quota exceeded ({code or response.status_code}) {text}").strip(),
                code,
                response.status_code,
            )
        if code in _AUTH_CODES or response.status_code in (401, 403):
            self._count(False)
            raise RejseplanAuthError(
                self._scrub(f"Access denied by Rejseplanen ({code or response.status_code}) {text}").strip(),
                code,
                response.status_code,
            )
        if response.status_code >= 400 or code or not isinstance(data, dict):
            self._count(False)
            detail = text or (response.text[:200] if data is None else "")
            raise RejseplanError(
                self._scrub(f"Rejseplanen error {code or 'HTTP ' + str(response.status_code)}: {detail}".rstrip(": ")),
                code,
                response.status_code,
            )
        self._count(True)
        return data

    def search_stations(self, query: str, max_results: int = 10) -> list[Station]:
        data = self.request("location.name", {"input": query, "maxNo": max_results, "type": "S"})
        return parse_locations(data)

    def departure_board(
        self, station_id: str, start: datetime, duration_minutes: int, products: int | None, direction: str | None
    ) -> dict[str, Any]:
        return self.request(
            "departureBoard",
            {
                "id": station_id,
                "date": f"{start:%Y-%m-%d}",
                "time": f"{start:%H:%M}",
                "duration": max(1, min(int(duration_minutes), 1439)),
                "products": products,
                "direction": direction,
                "passlist": 1,
            },
        )

    def trip(
        self,
        origin_id: str,
        dest_id: str,
        start: datetime,
        products: int | None,
        max_changes: int | None,
        context: str | None = None,
    ) -> dict[str, Any]:
        return self.request(
            "trip",
            {
                "originId": origin_id,
                "destId": dest_id,
                "date": f"{start:%Y-%m-%d}",
                "time": f"{start:%H:%M}",
                "numF": 6,
                "numB": 0,
                "products": products,
                "maxChange": max_changes,
                "context": context,
            },
        )


def fetch_route(
    client: ApiClient,
    *,
    origin_id: str,
    origin_name: str,
    dest_id: str,
    dest_name: str,
    products: int,
    mode: str,
    max_changes: int,
    start: datetime,
    end: datetime,
    use_direction: bool = True,
    max_pages: int = 3,
) -> tuple[list[Journey], list[dict[str, Any]]]:
    """Journeys departing from ``start`` until ``end`` plus the raw responses."""
    raw: list[dict[str, Any]] = []
    if mode == "direct":
        duration = int((end - start).total_seconds() // 60) + 1
        data = client.departure_board(origin_id, start, duration, products or None, dest_id if use_direction else None)
        raw.append(data)
        journeys = parse_departure_board(
            data,
            origin_id=origin_id,
            origin_name=origin_name,
            dest_id=dest_id,
            dest_name=dest_name,
            direction_filtered=use_direction,
        )
        return [j for j in journeys if j.planned_dep <= end], raw

    journeys = []
    seen: set[str] = set()
    context = None
    for _ in range(max(1, max_pages)):
        data = client.trip(origin_id, dest_id, start, products or None, max_changes, context)
        raw.append(data)
        batch = parse_trips(data)
        for journey in batch:
            if journey.key not in seen and journey.planned_dep <= end:
                seen.add(journey.key)
                journeys.append(journey)
        context = data.get("scrF")
        if not context or not batch or max(j.planned_dep for j in batch) >= end:
            break
    journeys.sort(key=lambda j: j.planned_dep)
    return journeys, raw
