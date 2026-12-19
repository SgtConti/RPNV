"""Client for Transitous (https://transitous.org), a community-run MOTIS 2 journey planner.

For Denmark Transitous uses Rejseplanen's GTFS timetable plus a realtime feed
(SIRI-ET converted from Rejseplanen's event queue). Its stop ids are the GTFS
stop ids with a feed prefix (``dk-rejseplanen_000008600617`` = RNV's ``8600617``).

Responses are converted into the shapes of the Rejseplanen API 2.0, so the
normal parsers in :mod:`rnv.rejseplan` handle them.

Usage policy (https://transitous.org/api/): open-source, non-commercial use; a
User-Agent with a contact; a visible link to https://transitous.org/sources/;
more than 720 ``/plan`` requests a day counts as heavy use. Direct trains
therefore use the cheaper ``/stoptimes``, and ``/plan`` has a daily budget.
"""

from __future__ import annotations

import logging
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from . import __version__
from .rejseplan import ALL_PRODUCTS, RejseplanError, RejseplanQuotaError, Station

log = logging.getLogger(__name__)

DEFAULT_TRANSITOUS_URL = "https://api.transitous.org/api/"
SOURCES_URL = "https://transitous.org/sources/"
STOP_PREFIX = "dk-rejseplanen_"
PLAN_DAILY_LIMIT = 700  # below the 720 /plan requests a day that Transitous counts as heavy use
PLAN_SEARCH_WINDOW = 7200  # seconds of departures per connection search

# RNV product classes -> MOTIS transit modes to ask for
_MODES: tuple[tuple[int, tuple[str, ...]], ...] = (
    (1 | 2 | 8, ("HIGHSPEED_RAIL", "LONG_DISTANCE", "NIGHT_RAIL")),
    (4 | 8, ("REGIONAL_RAIL",)),
    (16, ("SUBURBAN",)),
    (1024, ("SUBWAY",)),
    (2048, ("TRAM",)),
)
_RAIL_MODES = frozenset({"HIGHSPEED_RAIL", "LONG_DISTANCE", "NIGHT_RAIL", "REGIONAL_RAIL", "REGIONAL_FAST_RAIL", "RAIL"})
DANISH_ROUTE_PREFIX = "dk-rejseplanen_"  # other feeds (e.g. de-DELFI, no-Entur) repeat cross-border trains
# what a stop served by a mode may offer (station search)
_STATION_PRODUCTS = {"HIGHSPEED_RAIL": 2 | 8, "LONG_DISTANCE": 1 | 8, "NIGHT_RAIL": 8, "REGIONAL_RAIL": 4 | 8, "RAIL": 8, "SUBURBAN": 16, "SUBWAY": 1024, "METRO": 1024, "TRAM": 2048}


def stop_id(station_id: str) -> str:
    return f"{STOP_PREFIX}{station_id.zfill(12)}" if station_id.isdigit() else station_id


def station_id(stop: str | None) -> str:
    stop = str(stop or "")
    return stop[len(STOP_PREFIX) :].lstrip("0") if stop.startswith(STOP_PREFIX) else ""


_ext_id = station_id


def modes_for(products: int | None) -> list[str]:
    products = products or ALL_PRODUCTS
    modes: list[str] = []
    for bit, names in _MODES:
        if products & bit:
            modes.extend(m for m in names if m not in modes)
    return modes


def _is_regional(short: str) -> bool:
    # Rejseplanen counts DSB's and Arriva's regional trains and the Øresund trains (numeric
    # GTFS lines such as "802") as "Re"; local railways ("920R" …) are "other trains".
    return short.upper() in ("RE", "RA") or short.isdigit()


def product_class(item: dict[str, Any]) -> int:
    """RNV product class of a MOTIS stop time or leg, as Rejseplanen assigns it (0 = not a train, Metro or Letbane)."""
    short = str(item.get("routeShortName") or "").strip()
    mode = str(item.get("mode") or "")
    if mode == "SUBURBAN":
        return 16
    if mode in ("SUBWAY", "METRO"):
        return 1024
    if mode == "TRAM":
        return 2048
    if mode not in _RAIL_MODES:
        return 0
    if short.upper() == "IC":
        return 1
    if short.upper() == "ICL":
        return 2
    return 4 if _is_regional(short) else 8  # 8: local railways, international trains


def train_name(item: dict[str, Any]) -> tuple[str, str]:
    """(name, category) as Rejseplanen writes them, e.g. ("Re 51522", "Re"), ("A", "S-Tog"),
    ("Letbane L2", "Letbane"), ("Lokalbane 920R", "Lokalbane"), ("Re 1060", "Re") for an Øresund train."""
    short = str(item.get("routeShortName") or "").strip()
    number = str(item.get("tripShortName") or "").strip()
    display = str(item.get("displayName") or "").strip()
    mode = str(item.get("mode") or "")
    line = short or display
    if mode == "SUBURBAN":
        return line or "S-Tog", "S-Tog"
    if mode in ("SUBWAY", "METRO"):
        return f"Metro {line}".strip(), "Metro"
    if mode == "TRAM":
        return f"Letbane {line}".strip(), "Letbane"
    if display.startswith("Lokalbane"):
        return display, "Lokalbane"
    category = "Re" if _is_regional(short) else short
    if number.isdigit() and category:
        return f"{category} {int(number)}", category
    return display or category or "Train", category


class PlanBudget:
    """Counts ``/plan`` requests per day (shared by all clients of one process)."""

    def __init__(self, limit: int = PLAN_DAILY_LIMIT) -> None:
        self.limit = limit
        self._day: date | None = None
        self._count = 0
        self._lock = threading.Lock()

    def take(self) -> bool:
        today = datetime.now(timezone.utc).date()
        with self._lock:
            if today != self._day:
                self._day, self._count = today, 0
            if self._count >= self.limit:
                return False
            self._count += 1
            return True

    @property
    def used(self) -> int:
        return self._count if self._day == datetime.now(timezone.utc).date() else 0


class TransitousClient:
    """Implements :class:`rnv.rejseplan.ApiClient` on top of the Transitous API."""

    def __init__(
        self,
        contact: str,
        *,
        base_url: str = DEFAULT_TRANSITOUS_URL,
        tz: str = "Europe/Copenhagen",
        timeout: float = 15,
        lang: str = "da",
        budget: PlanBudget | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not contact.strip():
            raise RejseplanError("Transitous needs a contact (Admin → Settings → Rejseplanen API → Transitous contact).")
        self.base_url = base_url.rstrip("/") + "/"
        self._tz = ZoneInfo(tz)
        self._lang = lang
        self._budget = budget
        self._http = httpx.Client(
            timeout=timeout,
            follow_redirects=False,
            headers={"Accept": "application/json", "User-Agent": f"RNV/{__version__} ({contact.strip()})"},
            transport=transport,
        )

    def __enter__(self) -> TransitousClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    # --- helpers

    def _utc(self, local: datetime) -> str:
        aware = local.replace(tzinfo=self._tz) if local.tzinfo is None else local
        return aware.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _local(self, value: Any) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(self._tz).replace(tzinfo=None)

    def _times(self, place: dict[str, Any], kind: str, realtime: bool) -> tuple[datetime | None, datetime | None]:
        """(planned, realtime) of ``kind`` "arrival"/"departure" at a place."""
        planned = self._local(place.get("scheduled" + kind.capitalize()) or place.get(kind))
        actual = self._local(place.get(kind)) if realtime else None
        return planned, actual

    def request(self, path: str, params: dict[str, Any]) -> Any:
        query = {k: v for k, v in params.items() if v is not None and v != ""}
        try:
            response = self._http.get(self.base_url + path, params=query)
        except httpx.HTTPError as exc:
            raise RejseplanError(f"Could not reach Transitous ({exc.__class__.__name__}: {exc})") from None
        if response.status_code == 429:
            raise RejseplanQuotaError("Transitous rate limit reached (HTTP 429)", status=429)
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code >= 300 or data is None:
            detail = str(data.get("error") or "") if isinstance(data, dict) else ""
            raise RejseplanError(f"Transitous error HTTP {response.status_code}: {detail}".rstrip(": "), status=response.status_code)
        return data

    @staticmethod
    def _alerts(*holders: dict[str, Any]) -> dict[str, Any]:
        messages = []
        for holder in holders:
            for alert in holder.get("alerts") or []:
                if isinstance(alert, dict) and (alert.get("headerText") or alert.get("descriptionText")):
                    messages.append({"head": alert.get("headerText") or "", "lead": alert.get("descriptionText") or ""})
        return {"Messages": {"Message": messages}} if messages else {}

    def _stop(self, place: dict[str, Any], realtime: bool) -> dict[str, Any]:
        """An API passlist ``Stop``."""
        arr, rt_arr = self._times(place, "arrival", realtime)
        dep, rt_dep = self._times(place, "departure", realtime)
        stop: dict[str, Any] = {"name": place.get("name") or "", "extId": _ext_id(place.get("stopId"))}
        if arr:
            stop.update(arrDate=f"{arr:%Y-%m-%d}", arrTime=f"{arr:%H:%M:%S}", arrTrack=place.get("scheduledTrack") or "")
        if dep:
            stop.update(depDate=f"{dep:%Y-%m-%d}", depTime=f"{dep:%H:%M:%S}", depTrack=place.get("scheduledTrack") or "")
        if rt_arr:
            stop.update(rtArrDate=f"{rt_arr:%Y-%m-%d}", rtArrTime=f"{rt_arr:%H:%M:%S}")
        if rt_dep:
            stop.update(rtDepDate=f"{rt_dep:%Y-%m-%d}", rtDepTime=f"{rt_dep:%H:%M:%S}")
        if realtime and place.get("track") and place.get("track") != place.get("scheduledTrack"):
            if arr:
                stop["rtArrTrack"] = place["track"]
            if dep:
                stop["rtDepTrack"] = place["track"]
        if place.get("cancelled") is True:
            stop["cancelled"] = True
        return stop

    def _endpoint(self, place: dict[str, Any], kind: str, realtime: bool) -> dict[str, Any]:
        """An API trip ``Origin`` (kind "departure") or ``Destination`` (kind "arrival")."""
        planned, actual = self._times(place, kind, realtime)
        out: dict[str, Any] = {
            "name": place.get("name") or "",
            "extId": _ext_id(place.get("stopId")),
            "date": f"{planned:%Y-%m-%d}" if planned else None,
            "time": f"{planned:%H:%M:%S}" if planned else None,
            "rtDate": f"{actual:%Y-%m-%d}" if actual else None,
            "rtTime": f"{actual:%H:%M:%S}" if actual else None,
            "track": place.get("scheduledTrack") or place.get("track") or "",
            "rtTrack": (place.get("track") or "") if realtime and place.get("track") != place.get("scheduledTrack") else "",
        }
        if place.get("cancelled") is True:
            out["cancelled"] = True
        return out

    # --- ApiClient

    def search_stations(self, query: str, max_results: int = 10) -> list[Station]:
        data = self.request("v1/geocode", {"text": query, "type": "STOP", "language": self._lang})
        stations = []
        for match in data if isinstance(data, list) else []:
            ext_id = _ext_id(match.get("id"))
            if not ext_id or not match.get("name"):
                continue
            products = 0
            for mode in match.get("modes") or []:
                products |= _STATION_PRODUCTS.get(mode, 0)
            if match.get("modes") and not products:
                continue  # bus or ferry only – like the API search, which RNV filters by product
            stations.append(Station(id=ext_id, name=match["name"], products=products, lat=match.get("lat"), lon=match.get("lon")))
            if len(stations) >= max_results:
                break
        return stations

    def departure_board(
        self, station_id: str, start: datetime, duration_minutes: int, products: int | None, direction: str | None
    ) -> dict[str, Any]:
        """Departures within ``duration_minutes`` with their following stops (the passlist)."""
        data = self.request(
            "v6/stoptimes",
            {
                "stopId": stop_id(station_id),
                "time": self._utc(start),
                "window": max(60, int(duration_minutes) * 60),
                "n": 1,  # with a window, the larger of the two wins
                "mode": ",".join(modes_for(products)),
                "fetchStops": "true",
                "withAlerts": "true",
                "realtimeMode": "REALTIME_ANNOTATION_ONLY",  # window and order by planned time
                "language": self._lang,
            },
        )
        end = start + timedelta(minutes=duration_minutes)
        best: dict[tuple[str, datetime], tuple[bool, dict[str, Any]]] = {}
        for item in data.get("stopTimes") or []:
            if not isinstance(item, dict):
                continue
            route = str(item.get("routeId") or "")
            if route and not route.startswith(DANISH_ROUTE_PREFIX):
                continue  # the same train from a neighbouring country's feed
            cls = product_class(item)
            if not cls or (products and not cls & products):
                continue
            realtime = item.get("realTime") is True
            place = item.get("place") or {}
            planned, actual = self._times(place, "departure", realtime)
            if planned is None or not start <= planned <= end:
                continue
            stops = [self._stop(place, realtime)] + [self._stop(p, realtime) for p in item.get("nextStops") or [] if isinstance(p, dict)]
            if direction and not any(s["extId"] == direction.lstrip("0") for s in stops[1:]):
                continue
            if item.get("cancelled") is True and item.get("tripCancelled") is not True:
                stops[0]["cancelled"] = True
            name, category = train_name(item)
            entry: dict[str, Any] = {
                "name": name,
                "ProductAtStop": {"name": name, "catOutL": category, "cls": cls},
                "direction": item.get("headsign") or "",
                "stop": place.get("name") or "",
                "stopExtId": _ext_id(place.get("stopId")),
                "date": f"{planned:%Y-%m-%d}",
                "time": f"{planned:%H:%M:%S}",
                "rtDate": f"{actual:%Y-%m-%d}" if actual else None,
                "rtTime": f"{actual:%H:%M:%S}" if actual else None,
                "track": place.get("scheduledTrack") or place.get("track") or "",
                "rtTrack": (place.get("track") or "") if realtime and place.get("track") != place.get("scheduledTrack") else "",
                "Stops": {"Stop": stops},
                **self._alerts(place),
            }
            if item.get("tripCancelled") is True:
                entry["cancelled"] = True
            key = (name, planned)  # the same train may come from several feeds; prefer realtime
            if key not in best or (realtime and not best[key][0]):
                best[key] = (realtime, entry)
        departures = sorted((entry for _, entry in best.values()), key=lambda e: (e["date"], e["time"]))
        return {"Departure": departures}

    def trip(
        self,
        origin_id: str,
        dest_id: str,
        start: datetime,
        products: int | None,
        max_changes: int | None,
        context: str | None = None,
    ) -> dict[str, Any]:
        if self._budget is not None and not self._budget.take():
            raise RejseplanQuotaError(
                f"Transitous: the daily limit of {self._budget.limit} connection searches is reached "
                "(their usage policy). Direct-train services are not affected."
            )
        data = self.request(
            "v6/plan",
            {
                "fromPlace": stop_id(origin_id),
                "toPlace": stop_id(dest_id),
                "time": self._utc(start),
                "maxTransfers": max_changes,
                "transitModes": ",".join(modes_for(products)),
                "searchWindow": PLAN_SEARCH_WINDOW,
                "detailedTransfers": "false",
                "pageCursor": context,
                "language": self._lang,
            },
        )
        trips = []
        for itinerary in data.get("itineraries") or []:
            legs = []
            for leg in itinerary.get("legs") or []:
                if not isinstance(leg, dict):
                    continue
                realtime = leg.get("realTime") is True
                out: dict[str, Any] = {
                    "type": "JNY" if leg.get("tripId") else "WALK",
                    "Origin": self._endpoint(leg.get("from") or {}, "departure", realtime),
                    "Destination": self._endpoint(leg.get("to") or {}, "arrival", realtime),
                }
                if out["type"] == "JNY":
                    name, category = train_name(leg)
                    out.update(name=name, Product={"name": name, "catOutL": category, "cls": product_class(leg)}, direction=leg.get("headsign") or "")
                    if leg.get("cancelled") is True:
                        out["cancelled"] = True
                    out.update(self._alerts(leg))
                legs.append(out)
            if legs:
                trips.append({"LegList": {"Leg": legs}})
        result: dict[str, Any] = {"Trip": trips}
        if data.get("nextPageCursor"):
            result["scrF"] = data["nextPageCursor"]
        return result

