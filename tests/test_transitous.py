from __future__ import annotations

from typing import Any

import httpx
import pytest

from rnv.models import ApiUsage
from rnv.rejseplan import RejseplanError, RejseplanQuotaError, fetch_route
from rnv.transitous import PlanBudget, TransitousClient, modes_for, product_class, station_id, stop_id, train_name

from .conftest import make_service
from .test_monitor import MONDAY, at, enable_api

ROSKILDE, KH, NORREPORT = "8600617", "8600626", "8600646"


def place(sid: str, name: str, *, arr: str | None = None, dep: str | None = None, delay: int = 0, track="3", rt_track=None, **extra) -> dict[str, Any]:
    """A MOTIS place; times are local clock times on MONDAY (CET = UTC+1), ``delay`` in minutes."""

    def utc(clock: str, plus: int = 0) -> str:
        hours, minutes = map(int, clock.split(":"))
        total = hours * 60 + minutes - 60 + plus
        return f"2026-11-02T{total // 60:02d}:{total % 60:02d}:00Z"

    out: dict[str, Any] = {"name": name, "stopId": stop_id(sid), "lat": 55.6, "lon": 12.1, "scheduledTrack": track, "track": rt_track or track}
    if arr:
        out.update(scheduledArrival=utc(arr), arrival=utc(arr, delay))
    if dep:
        out.update(scheduledDeparture=utc(dep), departure=utc(dep, delay))
    out.update(extra)
    return out


def stoptime(short: str, number: str, dep: str, arr: str, *, mode="REGIONAL_RAIL", delay=0, realtime=True, dest=KH, **extra) -> dict[str, Any]:
    return {
        "mode": mode,
        "realTime": realtime,
        "headsign": "Østerport St.",
        "routeShortName": short,
        "tripShortName": number,
        "displayName": f"{short} {int(number)}" if number.isdigit() else short,
        "tripId": f"trip-{number}",
        "routeId": f"dk-rejseplanen_{short}",
        "cancelled": False,
        "tripCancelled": False,
        "place": place(ROSKILDE, "Roskilde St.", dep=dep, delay=delay),
        "nextStops": [
            place("8600624", "Høje Taastrup St.", arr=dep, dep=dep, delay=delay),
            place(dest, "København H" if dest == KH else "Nørreport St.", arr=arr, delay=delay, track="5"),
        ],
        **extra,
    }


class Api:
    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    def client(self, budget: PlanBudget | None = None) -> TransitousClient:
        return TransitousClient("ops@example.com", budget=budget, transport=httpx.MockTransport(self))

    def params(self, index: int = 0) -> dict[str, str]:
        return dict(self.requests[index].url.params)


def direct(client: TransitousClient, products: int = 31, use_direction: bool = True):
    return fetch_route(
        client,
        origin_id=ROSKILDE,
        origin_name="Roskilde St.",
        dest_id=KH,
        dest_name="København H",
        products=products,
        mode="direct",
        max_changes=0,
        start=at("07:00"),
        end=at("08:30"),
        use_direction=use_direction,
    )[0]


def test_ids_products_and_names():
    assert stop_id(ROSKILDE) == "dk-rejseplanen_000008600617" and station_id("dk-rejseplanen_000008600617") == ROSKILDE
    assert station_id("de-DELFI_123") == ""
    assert modes_for(4) == ["REGIONAL_RAIL"] and "SUBURBAN" in modes_for(None)
    # as Rejseplanen classifies and names them (checked against rejseplan.dk on 2026-11-07)
    samples = [
        ({"mode": "LONG_DISTANCE", "routeShortName": "IC", "tripShortName": "050145"}, "IC 50145", 1),
        ({"mode": "HIGHSPEED_RAIL", "routeShortName": "ICL", "tripShortName": "000043"}, "ICL 43", 2),
        ({"mode": "REGIONAL_RAIL", "routeShortName": "RE", "tripShortName": "051522"}, "Re 51522", 4),
        ({"mode": "REGIONAL_RAIL", "routeShortName": "802", "tripShortName": "1060", "displayName": "1060"}, "Re 1060", 4),
        ({"mode": "REGIONAL_RAIL", "routeShortName": "920R", "tripShortName": "126027", "displayName": "Lokalbane 920R"}, "Lokalbane 920R", 8),
        ({"mode": "HIGHSPEED_RAIL", "routeShortName": "ECE", "tripShortName": "000395", "displayName": "ECE 395"}, "ECE 395", 8),
        ({"mode": "SUBURBAN", "routeShortName": "A", "tripShortName": "613134", "displayName": "A"}, "A", 16),
        ({"mode": "SUBWAY", "routeShortName": "M1", "tripShortName": "000694", "displayName": "M1"}, "Metro M1", 1024),
        ({"mode": "TRAM", "routeShortName": "L2", "tripShortName": "12066", "displayName": "L2"}, "Letbane L2", 2048),
        ({"mode": "BUS", "routeShortName": "150S", "tripShortName": "1"}, None, 0),
    ]
    for item, name, cls in samples:
        assert product_class(item) == cls, item
        if name:
            assert train_name(item)[0] == name
    assert train_name(samples[6][0]) == ("A", "S-Tog")


def test_direct_trains_with_realtime_cancellations_and_alerts():
    skipped = stoptime("RE", "004529", "07:50", "08:15")
    skipped["nextStops"][-1]["cancelled"] = True
    api = Api(
        {
            "stopTimes": [
                stoptime("RE", "004521", "07:10", "07:35", delay=7, place=place(ROSKILDE, "Roskilde St.", dep="07:10", delay=7, rt_track="4", alerts=[{"headerText": "Signalfejl", "descriptionText": "Forsinkelser ved Høje Taastrup"}])),
                stoptime("RE", "004523", "07:30", "07:55", tripCancelled=True, cancelled=True),
                stoptime("RE", "004523", "07:30", "07:55", realtime=False),  # the same train from another feed
                skipped,
                stoptime("IC", "000832", "07:40", "08:05", mode="LONG_DISTANCE", dest=NORREPORT),  # does not call at KH
                stoptime("150S", "1", "07:20", "07:45", mode="BUS"),
                stoptime("RE", "004521", "07:10", "07:35", routeId="de-DELFI_1"),  # repeated by a foreign feed
                stoptime("RE", "004599", "08:45", "09:10"),  # after the window
            ]
        }
    )
    with api.client() as client:
        journeys = direct(client)
    params = api.params()
    assert params["stopId"] == "dk-rejseplanen_000008600617" and params["time"] == "2026-11-02T06:00:00Z"
    assert params["window"] == "5460" and params["fetchStops"] == "true" and params["realtimeMode"] == "REALTIME_ANNOTATION_ONLY"
    assert set(params["mode"].split(",")) == {"HIGHSPEED_RAIL", "LONG_DISTANCE", "NIGHT_RAIL", "REGIONAL_RAIL", "SUBURBAN"}
    assert api.requests[0].headers["user-agent"].endswith("(ops@example.com)")
    assert [j.key for j in journeys] == ["Re 4521|2026-11-02T07:10", "Re 4523|2026-11-02T07:30", "Re 4529|2026-11-02T07:50"]
    delayed, cancelled, skips = journeys
    assert delayed.dep_delay == 7 and delayed.arr_delay == 7 and delayed.planned_arr == at("07:35")
    assert delayed.dep_track_label == "3 → 4" and delayed.products == 4
    assert delayed.messages == ["Signalfejl: Forsinkelser ved Høje Taastrup"]
    assert cancelled.cancelled and cancelled.cancel_reason == "cancelled"
    assert skips.cancelled and skips.cancel_reason == "skips_stop" and skips.cancel_detail == "København H"


def test_direct_trains_without_direction_filter_use_the_stop_list():
    api = Api({"stopTimes": [stoptime("RE", "004521", "07:10", "07:35"), stoptime("IC", "000832", "07:40", "08:05", mode="LONG_DISTANCE", dest=NORREPORT)]})
    with api.client() as client:
        journeys = direct(client, products=0, use_direction=False)
    assert [j.name for j in journeys] == ["Re 4521"]


def leg(short, number, frm, to, *, mode="REGIONAL_RAIL", realtime=True, **extra) -> dict[str, Any]:
    return {"mode": mode, "tripId": f"t{number}", "routeShortName": short, "tripShortName": number, "headsign": "x", "realTime": realtime, "from": frm, "to": to, **extra}


def test_connections_with_changes():
    itinerary = {
        "legs": [
            leg("RE", "004521", place(ROSKILDE, "Roskilde St.", dep="07:10", delay=3), place(KH, "København H", arr="07:35", delay=3)),
            {"mode": "WALK", "from": place(KH, "København H", dep="07:35"), "to": place(KH, "København H", arr="07:40")},
            leg("A", "613134", place(KH, "København H", dep="07:45"), place(NORREPORT, "Nørreport St.", arr="07:48"), mode="SUBURBAN", cancelled=True),
        ]
    }
    api = Api({"itineraries": [itinerary], "nextPageCursor": "cursor-2"})
    budget = PlanBudget(limit=1)
    with api.client(budget) as client:
        data = client.trip(ROSKILDE, NORREPORT, at("07:00"), 31, 2)
        assert data["scrF"] == "cursor-2"
        with pytest.raises(RejseplanQuotaError, match="700|daily limit"):
            client.trip(ROSKILDE, NORREPORT, at("07:00"), 31, 2)
    params = api.params()
    assert params["fromPlace"] == stop_id(ROSKILDE) and params["toPlace"] == stop_id(NORREPORT)
    assert params["maxTransfers"] == "2" and params["searchWindow"] == "7200" and "pageCursor" not in params
    assert len(api.requests) == 1 and budget.used == 1

    with Api({"itineraries": [itinerary]}).client() as client:
        journeys, _ = fetch_route(
            client,
            origin_id=ROSKILDE,
            origin_name="Roskilde St.",
            dest_id=NORREPORT,
            dest_name="Nørreport St.",
            products=0,
            mode="trip",
            max_changes=2,
            start=at("07:00"),
            end=at("08:00"),
        )
    (trip,) = journeys
    assert trip.name == "Re 4521 + A" and trip.changes == 1 and trip.dep_delay == 3
    assert trip.cancelled and trip.cancel_reason == "leg_cancelled" and trip.cancel_detail == "A"
    assert trip.legs == [[ROSKILDE, KH, "Re 4521"], [KH, NORREPORT, "A"]]


def test_station_search():
    api = Api(
        [
            {"id": stop_id(ROSKILDE), "name": "Roskilde St.", "lat": 55.6, "lon": 12.08, "modes": ["REGIONAL_RAIL", "BUS"]},
            {"id": stop_id("8650617"), "name": "Roskilde St. (togbus)", "lat": 55.6, "lon": 12.08, "modes": ["BUS"]},
            {"id": "de-DELFI_1", "name": "Roskilde (DE)", "lat": 0, "lon": 0},
        ]
    )
    with api.client() as client:
        stations = client.search_stations("Roskilde")
    assert [(s.id, s.products) for s in stations] == [(ROSKILDE, 4 | 8)]
    assert api.params()["type"] == "STOP"


def test_errors():
    with Api(httpx.Response(500, json={"error": "internal"})).client() as client, pytest.raises(RejseplanError, match="HTTP 500: internal"):
        client.departure_board(ROSKILDE, at("07:00"), 60, None, KH)
    with Api(httpx.Response(429)).client() as client, pytest.raises(RejseplanQuotaError):
        client.departure_board(ROSKILDE, at("07:00"), 60, None, KH)
    with pytest.raises(RejseplanError, match="contact"):
        TransitousClient(" ")


# --- as data source / fallback


def test_transitous_as_source(ctx, api, client):
    ctx.settings.update({"api_source": "transitous"})
    s = ctx.settings.load()
    assert not s.api_configured  # no contact yet
    ctx.settings.update({"transitous_contact": "ops@example.com"})
    s = ctx.settings.load()
    assert s.api_configured and s.uses_transitous

    factory, ctx.client_factory = ctx.client_factory, None
    made = ctx.make_client(s)
    assert isinstance(made, TransitousClient)
    made.close()
    ctx.client_factory = factory

    # the Rejseplanen quota guard does not apply to Transitous
    make_service(ctx)
    with ctx.db.session() as db:
        db.add(ApiUsage(day=MONDAY, calls=50_000))
    assert ctx.poller.tick(at("06:50"), force=True)["polled"] == 1

    page = client.get("/privacy")
    assert 'href="https://transitous.org/sources/"' in page.text


def test_transitous_fallback(ctx):
    enable_api(ctx, api_fallback="transitous")
    with pytest.raises(RejseplanError, match="contact"):
        ctx.make_fallback(ctx.settings.load())
    ctx.settings.update({"transitous_contact": "ops@example.com"})
    fallback = ctx.make_fallback(ctx.settings.load())
    assert isinstance(fallback, TransitousClient)
    fallback.close()
