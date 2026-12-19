"""Simulated Rejseplanen API for demo mode.

Produces HAFAS-shaped JSON so the normal parsers, the poller and the
notifications can be tried end-to-end without an access ID. Disruptions are
deterministic per train and day, and realtime information "appears" as the
departure gets closer, like with the real API.
"""

from __future__ import annotations

import zlib
from datetime import datetime, timedelta
from typing import Any

from .rejseplan import Station
from .timeutil import local_now

DEMO_STATIONS: tuple[tuple[str, str], ...] = (
    ("8600626", "København H"),
    ("8600646", "Nørreport St."),
    ("8600650", "Østerport St."),
    ("8600858", "Københavns Lufthavn St."),
    ("8600617", "Roskilde St."),
    ("8600512", "Odense St."),
    ("8600053", "Aarhus H"),
    ("8600020", "Aalborg St."),
)

_CATEGORIES = ((4, "Re", 4000), (1, "IC", 100), (16, "S-Tog", 0), (2, "ICL", 30))


def _seed(*parts: object) -> int:
    return zlib.crc32("|".join(map(str, parts)).encode())


def _name(station_id: str) -> str:
    return next((name for sid, name in DEMO_STATIONS if sid == station_id), f"Station {station_id}")


class DemoClient:
    def __init__(self, tz: str = "Europe/Copenhagen", now: datetime | None = None) -> None:
        self._tz = tz
        self._now = now

    def __enter__(self) -> DemoClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        pass

    def _current(self) -> datetime:
        return self._now or local_now(self._tz)

    def search_stations(self, query: str, max_results: int = 10) -> list[Station]:
        needle = query.casefold().strip()
        return [Station(id=sid, name=name, products=31) for sid, name in DEMO_STATIONS if needle in name.casefold()][
            :max_results
        ]

    def _trains(self, origin_id: str, dest_id: str, start: datetime, end: datetime, products: int | None):
        route = _seed(origin_id, dest_id)
        headway = (10, 15, 20, 30)[route % 4]
        travel = 12 + route % 45
        cls, category, base = next(
            (c for c in _CATEGORIES if not products or products & c[0]),
            _CATEGORIES[0],
        )
        first = start.replace(second=0, microsecond=0) - timedelta(minutes=start.minute % headway)
        now = self._current()
        departure = first
        while departure <= end:
            if departure >= start:
                number = base + (departure.hour * 60 + departure.minute) // headway
                yield self._train(departure, travel, cls, category, number, now)
            departure += timedelta(minutes=headway)

    @staticmethod
    def _train(departure: datetime, travel: int, cls: int, category: str, number: int, now: datetime) -> dict[str, Any]:
        roll = _seed(departure.date(), number) % 100
        delay, cancelled = 0, roll < 4
        if 4 <= roll < 18:
            delay = 3 + roll % 20
        until = (departure - now).total_seconds() / 60
        if until > 90:
            delay = 0  # no realtime prognosis yet
        elif until > 30:
            delay //= 2
        name = f"S-Tog {'ABCEH'[number % 5]}" if cls == 16 else f"{category} {number}"
        return {
            "name": name,
            "cls": cls,
            "category": category,
            "number": number,
            "dep": departure,
            "arr": departure + timedelta(minutes=travel),
            "delay": delay,
            "has_rt": until <= 90,
            "cancelled": cancelled,
            "track": str(1 + number % 6),
        }

    def departure_board(
        self, station_id: str, start: datetime, duration_minutes: int, products: int | None, direction: str | None
    ) -> dict[str, Any]:
        dest_id = direction or next((sid for sid, _ in DEMO_STATIONS if sid != station_id), station_id)
        end = start + timedelta(minutes=duration_minutes)
        departures = []
        for t in self._trains(station_id, dest_id, start, end, products):
            dep: dict[str, Any] = {
                "name": t["name"],
                "type": "ST",
                "stop": _name(station_id),
                "stopExtId": station_id,
                "time": f"{t['dep']:%H:%M:%S}",
                "date": f"{t['dep']:%Y-%m-%d}",
                "track": t["track"],
                "direction": _name(dest_id),
                "ProductAtStop": {"name": t["name"], "catOut": t["category"], "catOutL": t["category"], "cls": t["cls"]},
            }
            origin_stop: dict[str, Any] = {
                "name": _name(station_id),
                "extId": station_id,
                "depTime": dep["time"],
                "depDate": dep["date"],
            }
            dest_stop: dict[str, Any] = {
                "name": _name(dest_id),
                "extId": dest_id,
                "arrTime": f"{t['arr']:%H:%M:%S}",
                "arrDate": f"{t['arr']:%Y-%m-%d}",
            }
            if t["cancelled"]:
                dep["cancelled"] = True
                dep["Messages"] = {"Message": [{"head": "Aflyst", "lead": "Toget er aflyst (demo).", "act": True}]}
            elif t["has_rt"]:
                rt_dep, rt_arr = t["dep"] + timedelta(minutes=t["delay"]), t["arr"] + timedelta(minutes=t["delay"])
                dep.update(rtTime=f"{rt_dep:%H:%M:%S}", rtDate=f"{rt_dep:%Y-%m-%d}", rtTrack=t["track"])
                origin_stop.update(rtDepTime=dep["rtTime"], rtDepDate=dep["rtDate"])
                dest_stop.update(rtArrTime=f"{rt_arr:%H:%M:%S}", rtArrDate=f"{rt_arr:%Y-%m-%d}")
                if t["delay"] >= 10:
                    dep["Notes"] = {"Note": [{"type": "R", "value": "Forsinket på grund af signalfejl (demo)."}]}
            dep["Stops"] = {"Stop": [origin_stop, dest_stop]}
            departures.append(dep)
        return {"Departure": departures, "serverVersion": "demo"}

    def trip(
        self,
        origin_id: str,
        dest_id: str,
        start: datetime,
        products: int | None,
        max_changes: int | None,
        context: str | None = None,
    ) -> dict[str, Any]:
        if context:
            start = datetime.fromisoformat(context)
        trips = []
        last = start
        for t in self._trains(origin_id, dest_id, start, start + timedelta(hours=3), products):
            if len(trips) == 6:
                break
            origin: dict[str, Any] = {
                "name": _name(origin_id),
                "extId": origin_id,
                "time": f"{t['dep']:%H:%M:%S}",
                "date": f"{t['dep']:%Y-%m-%d}",
                "track": t["track"],
            }
            dest: dict[str, Any] = {
                "name": _name(dest_id),
                "extId": dest_id,
                "time": f"{t['arr']:%H:%M:%S}",
                "date": f"{t['arr']:%Y-%m-%d}",
            }
            if t["has_rt"] and not t["cancelled"]:
                rt_dep, rt_arr = t["dep"] + timedelta(minutes=t["delay"]), t["arr"] + timedelta(minutes=t["delay"])
                origin.update(rtTime=f"{rt_dep:%H:%M:%S}", rtDate=f"{rt_dep:%Y-%m-%d}")
                dest.update(rtTime=f"{rt_arr:%H:%M:%S}", rtDate=f"{rt_arr:%Y-%m-%d}")
            leg = {
                "type": "JNY",
                "name": t["name"],
                "direction": _name(dest_id),
                "Origin": origin,
                "Destination": dest,
                "Product": [{"name": t["name"], "catOutL": t["category"], "cls": t["cls"]}],
            }
            if t["cancelled"]:
                leg["cancelled"] = True
            trips.append({"LegList": {"Leg": [leg]}})
            last = t["dep"]
        return {"Trip": trips, "scrF": (last + timedelta(minutes=1)).isoformat(timespec="minutes")}
