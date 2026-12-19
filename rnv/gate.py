"""Fallback client for the Rejseplanen website's backend.

The website (``www.rejseplan.dk/web/``) is a HAFAS web app that talks to a
HAFAS "HCI" JSON endpoint (``/gate``) with a public client ID from its config
file. RNV only uses it while the official API is unreachable (see the poller).

Responses are converted into the shapes of the official API 2.0, so the normal
parsers in :mod:`rnv.rejseplan` handle them. Direct trains come from the departure
board (towards the destination) plus a trip search without changes, which adds the
arrival at the destination (the web board has no stop lists); this always needs the
destination.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from . import __version__
from .rejseplan import RejseplanError, Station

log = logging.getLogger(__name__)

DEFAULT_GATE_URL = "https://www.rejseplan.dk/gate"
GATE_AID = "nextgen"  # public client ID from https://www.rejseplan.dk/web/config/webapp.config.json
GATE_VERSION = "1.96"
MAX_BOARD_PAGES = 5  # trip searches per departure board (6 connections each)

_LANGS = {"da": "dan", "en": "eng"}
_NO_RESULT_CODES = frozenset({"H890", "H891", "H9220", "NO_MATCH", "SVC_NO_RESULT", "SVC_NO_MATCH"})


def _hci_dt(base: str | None, clock: str | None) -> datetime | None:
    """``base`` is ``YYYYMMDD``; ``clock`` is ``HHMMSS`` or ``DDHHMMSS`` (days after ``base``)."""
    if not base or not clock or not clock.isdigit() or len(clock) not in (6, 8):
        return None
    try:
        day = date(int(base[:4]), int(base[4:6]), int(base[6:8]))
    except ValueError:
        return None
    days = int(clock[:-6] or 0)
    hours, minutes, seconds = int(clock[-6:-4]), int(clock[-4:-2]), int(clock[-2:])
    return datetime(day.year, day.month, day.day) + timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)


def _rest_date(value: datetime | None) -> str | None:
    return f"{value:%Y-%m-%d}" if value else None


def _rest_time(value: datetime | None) -> str | None:
    return f"{value:%H:%M:%S}" if value else None


def _platform(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("txt") or "").strip()
    return str(value or "").strip()


def _lid(station_id: str) -> dict[str, str]:
    return {"lid": f"A=1@L={station_id}@"}


class _Common:
    """Lookup tables of an HCI result (``res.common``)."""

    def __init__(self, common: dict[str, Any] | None) -> None:
        common = common or {}
        self.locs: list[dict[str, Any]] = common.get("locL") or []
        self.prods: list[dict[str, Any]] = common.get("prodL") or []
        self.hims: list[dict[str, Any]] = common.get("himL") or []
        self.rems: list[dict[str, Any]] = common.get("remL") or []

    @staticmethod
    def _at(items: list[dict[str, Any]], index: Any) -> dict[str, Any]:
        return items[index] if isinstance(index, int) and 0 <= index < len(items) else {}

    def loc(self, index: Any) -> dict[str, Any]:
        return self._at(self.locs, index)

    def product(self, index: Any) -> dict[str, Any]:
        prod = self._at(self.prods, index)
        ctx = prod.get("prodCtx") or {}
        return {
            "name": str(prod.get("name") or ctx.get("name") or "").strip(),
            "catOutL": str(ctx.get("catOutL") or ctx.get("catOut") or "").strip(),
            "cls": prod.get("cls", 0),
        }

    def messages(self, holder: dict[str, Any]) -> dict[str, Any]:
        """``Messages`` (HIM) and ``Notes`` in the API's shape."""
        messages: list[dict[str, Any]] = []
        notes: list[dict[str, Any]] = []
        for ref in holder.get("msgL") or []:
            if not isinstance(ref, dict):
                continue
            if ref.get("type") == "HIM":
                him = self._at(self.hims, ref.get("himX"))
                if him:
                    messages.append({"head": him.get("head", ""), "lead": him.get("lead") or him.get("text", ""), "act": him.get("act", True)})
            elif ref.get("type") == "REM":
                rem = self._at(self.rems, ref.get("remX"))
                if rem and not str(rem.get("code") or "").startswith("text."):  # "text.*": generic UI labels
                    notes.append({"type": rem.get("type", ""), "value": rem.get("txtN") or rem.get("txtS") or ""})
        out: dict[str, Any] = {}
        if messages:
            out["Messages"] = {"Message": messages}
        if notes:
            out["Notes"] = {"Note": notes}
        return out


def _endpoint(stop: dict[str, Any], base: str, common: _Common, side: str) -> dict[str, Any]:
    """An API ``Origin``/``Destination`` from an HCI ``dep``/``arr`` stop (side ``d`` or ``a``)."""
    loc = common.loc(stop.get("locX"))
    planned = _hci_dt(base, stop.get(f"{side}TimeS"))
    actual = _hci_dt(base, stop.get(f"{side}TimeR"))
    out: dict[str, Any] = {
        "name": str(loc.get("name") or ""),
        "extId": str(loc.get("extId") or ""),
        "date": _rest_date(planned),
        "time": _rest_time(planned),
        "rtDate": _rest_date(actual),
        "rtTime": _rest_time(actual),
        "track": _platform(stop.get(f"{side}PltfS") or stop.get(f"{side}PlatfS")),
        "rtTrack": _platform(stop.get(f"{side}PltfR") or stop.get(f"{side}PlatfR")),
    }
    if stop.get(f"{side}Cncl") is True:
        out["cancelled"] = True
    if side == "d" and stop.get("dInR") is False:
        out["rtBoarding"] = False
    if side == "a" and stop.get("aOutR") is False:
        out["rtAlighting"] = False
    return out


def _leg(section: dict[str, Any], base: str, common: _Common) -> dict[str, Any]:
    jny = section.get("jny") or {}
    leg: dict[str, Any] = {
        "type": "JNY" if section.get("type") == "JNY" else str(section.get("type") or "WALK"),
        "Origin": _endpoint(section.get("dep") or {}, base, common, "d"),
        "Destination": _endpoint(section.get("arr") or {}, base, common, "a"),
    }
    if leg["type"] == "JNY":
        product = common.product(jny.get("prodX"))
        leg.update(name=product["name"], Product=product, direction=str(jny.get("dirTxt") or ""))
        if jny.get("isCncl") is True:
            leg["cancelled"] = True
        if jny.get("isPartCncl") is True:
            leg["partCancelled"] = True
        if jny.get("isRchbl") is False:
            leg["reachable"] = False
        leg.update(common.messages(jny))
    return leg


def convert_trips(res: dict[str, Any]) -> dict[str, Any]:
    """An HCI ``TripSearch`` result as an API ``trip`` response."""
    common = _Common(res.get("common"))
    trips: list[dict[str, Any]] = []
    for con in res.get("outConL") or []:
        if not isinstance(con, dict):
            continue
        base = str(con.get("date") or "")
        trip: dict[str, Any] = {"LegList": {"Leg": [_leg(sec, base, common) for sec in con.get("secL") or [] if isinstance(sec, dict)]}}
        if con.get("isAlt") is True:
            trip["alternative"] = True
        trip.update(common.messages(con))
        trips.append(trip)
    out: dict[str, Any] = {"Trip": trips}
    if res.get("outCtxScrF"):
        out["scrF"] = res["outCtxScrF"]
    return out


def trips_to_departures(trips: list[dict[str, Any]], origin_id: str, dest_id: str) -> list[dict[str, Any]]:
    """Direct trains from converted trips, as API ``Departure`` entries with origin/destination ``Stops``."""
    departures = []
    for trip in trips:
        legs = trip["LegList"]["Leg"]
        if len(legs) != 1 or legs[0]["type"] != "JNY" or trip.get("alternative"):
            continue
        leg = legs[0]
        origin, dest = leg["Origin"], leg["Destination"]
        if origin["extId"].lstrip("0") != origin_id.lstrip("0") or dest["extId"].lstrip("0") != dest_id.lstrip("0"):
            continue  # starts or ends at another stop (e.g. after a walk)
        origin_stop = {
            "name": origin["name"],
            "extId": origin["extId"],
            "depDate": origin["date"],
            "depTime": origin["time"],
            "rtDepDate": origin["rtDate"],
            "rtDepTime": origin["rtTime"],
            "depTrack": origin["track"],
            "rtDepTrack": origin["rtTrack"],
        }
        dest_stop = {
            "name": dest["name"],
            "extId": dest["extId"],
            "arrDate": dest["date"],
            "arrTime": dest["time"],
            "rtArrDate": dest["rtDate"],
            "rtArrTime": dest["rtTime"],
            "arrTrack": dest["track"],
            "rtArrTrack": dest["rtTrack"],
        }
        for key in ("cancelled", "rtBoarding"):
            if key in origin:
                origin_stop[key] = origin[key]
        for key in ("cancelled", "rtAlighting"):
            if key in dest:
                dest_stop[key] = dest[key]
        entry = {
            "name": leg["name"],
            "ProductAtStop": leg["Product"],
            "direction": leg["direction"],
            "stop": origin["name"],
            "stopExtId": origin["extId"],
            "date": origin["date"],
            "time": origin["time"],
            "rtDate": origin["rtDate"],
            "rtTime": origin["rtTime"],
            "track": origin["track"],
            "rtTrack": origin["rtTrack"],
            "Stops": {"Stop": [origin_stop, dest_stop]},
        }
        for key in ("cancelled", "partCancelled", "Messages", "Notes"):
            if key in leg:
                entry[key] = leg[key]
        departures.append(entry)
    return departures


def board_departures(res: dict[str, Any]) -> list[dict[str, Any]]:
    """An HCI ``StationBoard`` result as API ``Departure`` entries (stop list: the origin only)."""
    common = _Common(res.get("common"))
    departures = []
    for jny in res.get("jnyL") or []:
        if not isinstance(jny, dict):
            continue
        base = str(jny.get("date") or "")
        origin = _endpoint(jny.get("stbStop") or {}, base, common, "d")
        if not origin["date"] or not origin["time"]:
            continue
        product = common.product(jny.get("prodX"))
        origin_stop = {
            "name": origin["name"],
            "extId": origin["extId"],
            "depDate": origin["date"],
            "depTime": origin["time"],
            "rtDepDate": origin["rtDate"],
            "rtDepTime": origin["rtTime"],
            "depTrack": origin["track"],
            "rtDepTrack": origin["rtTrack"],
        }
        for key in ("cancelled", "rtBoarding"):
            if key in origin:
                origin_stop[key] = origin[key]
        entry: dict[str, Any] = {
            "name": product["name"],
            "ProductAtStop": product,
            "direction": str(jny.get("dirTxt") or ""),
            "stop": origin["name"],
            "stopExtId": origin["extId"],
            "date": origin["date"],
            "time": origin["time"],
            "rtDate": origin["rtDate"],
            "rtTime": origin["rtTime"],
            "track": origin["track"],
            "rtTrack": origin["rtTrack"],
            "Stops": {"Stop": [origin_stop]},
            **common.messages(jny),
        }
        if jny.get("isCncl") is True:
            entry["cancelled"] = True
        if jny.get("isPartCncl") is True:
            entry["partCancelled"] = True
        departures.append(entry)
    return departures


class GateClient:
    """Implements :class:`rnv.rejseplan.ApiClient` on top of the website's backend."""

    def __init__(
        self,
        url: str = DEFAULT_GATE_URL,
        *,
        timeout: float = 15,
        lang: str = "da",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.url = url
        self._lang = _LANGS.get(lang, "dan")
        self._http = httpx.Client(
            timeout=timeout,
            follow_redirects=False,
            headers={"Accept": "application/json", "User-Agent": f"RNV/{__version__} (website fallback)"},
            transport=transport,
        )

    def __enter__(self) -> GateClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def request(self, method: str, req: dict[str, Any]) -> dict[str, Any]:
        """One HCI service call; returns its ``res`` (empty when there is no result)."""
        body = {
            "ver": GATE_VERSION,
            "lang": self._lang,
            "auth": {"type": "AID", "aid": GATE_AID},
            "client": {"id": "DK", "type": "WEB", "name": "webapp"},
            "formatted": False,
            "svcReqL": [{"meth": method, "req": req}],
        }
        try:
            response = self._http.post(self.url, json=body)
        except httpx.HTTPError as exc:
            raise RejseplanError(f"Could not reach the Rejseplanen website ({exc.__class__.__name__}: {exc})") from None
        if response.status_code >= 300:
            raise RejseplanError(f"Rejseplanen website error HTTP {response.status_code}", status=response.status_code)
        try:
            data = response.json()
        except ValueError:
            raise RejseplanError("Rejseplanen website returned an invalid response", status=response.status_code) from None
        if not isinstance(data, dict):
            raise RejseplanError("Rejseplanen website returned an invalid response", status=response.status_code)
        results = data.get("svcResL")
        result = results[0] if isinstance(results, list) and results and isinstance(results[0], dict) else {}
        code = str(result.get("err") or data.get("err") or "")
        if code in _NO_RESULT_CODES:
            return {}
        if code != "OK" or not isinstance(result.get("res"), dict):
            text = str(result.get("errTxt") or data.get("errTxt") or "")
            raise RejseplanError(f"Rejseplanen website error {code or 'unknown'}: {text}".rstrip(": "), code)
        return result["res"]

    def search_stations(self, query: str, max_results: int = 10) -> list[Station]:
        res = self.request("LocMatch", {"input": {"field": "S", "loc": {"name": query, "type": "S"}, "maxLoc": max_results}})
        stations = []
        for loc in (res.get("match") or {}).get("locL") or []:
            ext_id, name = str(loc.get("extId") or ""), str(loc.get("name") or "")
            if not ext_id or not name or loc.get("type") != "S":
                continue
            crd = loc.get("crd") or {}
            lat = crd["y"] / 1e6 if isinstance(crd.get("y"), int) else None
            lon = crd["x"] / 1e6 if isinstance(crd.get("x"), int) else None
            stations.append(Station(id=ext_id, name=name, products=int(loc.get("pCls") or 0), lat=lat, lon=lon))
        return stations

    def _trip_search(
        self,
        origin_id: str,
        dest_id: str,
        start: datetime,
        products: int | None,
        max_changes: int | None,
        context: str | None,
    ) -> dict[str, Any]:
        req: dict[str, Any] = {
            "depLocL": [_lid(origin_id)],
            "arrLocL": [_lid(dest_id)],
            "outDate": f"{start:%Y%m%d}",
            "outTime": f"{start:%H%M%S}",
            "outFrwd": True,
            "numF": 6,
            "getPasslist": False,
            "getPolyline": False,
        }
        if max_changes is not None:
            req["maxChg"] = max_changes
        if products:
            req["jnyFltrL"] = [{"type": "PROD", "mode": "INC", "value": str(products)}]
        if context:
            req["ctxScr"] = context
        return convert_trips(self.request("TripSearch", req))

    def trip(
        self,
        origin_id: str,
        dest_id: str,
        start: datetime,
        products: int | None,
        max_changes: int | None,
        context: str | None = None,
    ) -> dict[str, Any]:
        return self._trip_search(origin_id, dest_id, start, products, max_changes, context)

    def departure_board(
        self, station_id: str, start: datetime, duration_minutes: int, products: int | None, direction: str | None
    ) -> dict[str, Any]:
        """Direct trains from ``station_id`` towards ``direction`` departing within ``duration_minutes``.

        The departure board (filtered to trains calling at ``direction``) lists every train; the
        trip search adds the arrival at the destination. The trip search leaves out a train when a
        later one arrives earlier, so such trains come without arrival time (departure delays and
        cancellations are still seen)."""
        if not direction:
            raise RejseplanError("The website fallback needs the destination for direct trains.")
        end = start + timedelta(minutes=duration_minutes)
        req: dict[str, Any] = {
            "type": "DEP",
            "date": f"{start:%Y%m%d}",
            "time": f"{start:%H%M%S}",
            "dur": max(1, min(int(duration_minutes), 1439)),
            "stbLoc": _lid(station_id),
            "dirLoc": _lid(direction),
            "maxJny": 200,
        }
        if products:
            req["jnyFltrL"] = [{"type": "PROD", "mode": "INC", "value": str(products)}]
        board = board_departures(self.request("StationBoard", req))

        with_arrival: dict[tuple[str, str], dict[str, Any]] = {}
        context = None
        for _ in range(MAX_BOARD_PAGES):
            data = self._trip_search(station_id, direction, start, products, 0, context)
            trips = data.get("Trip") or []
            for entry in trips_to_departures(trips, station_id, direction):
                with_arrival.setdefault((entry["name"], f"{entry['date']}T{entry['time']}"), entry)
            context = data.get("scrF")
            last = max(
                (
                    datetime.fromisoformat(f"{leg['Origin']['date']}T{leg['Origin']['time']}")
                    for trip in trips
                    for leg in trip["LegList"]["Leg"][:1]
                    if leg["Origin"]["date"] and leg["Origin"]["time"]
                ),
                default=None,
            )
            if not context or last is None or last >= end:
                break

        merged = dict(with_arrival)
        for entry in board:
            merged.setdefault((entry["name"], f"{entry['date']}T{entry['time']}"), entry)
        return {"Departure": sorted(merged.values(), key=lambda e: (e["date"], e["time"]))}
