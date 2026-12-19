from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from rnv.gate import GateClient, _hci_dt
from rnv.models import Event, OutboxEmail
from rnv.rejseplan import RejseplanError, RejseplanQuotaError, fetch_route

from .conftest import departure, make_service
from .test_monitor import at, enable_api

ROSKILDE, KH = "8600617", "8600626"


def common() -> dict[str, Any]:
    return {
        "locL": [
            {"extId": ROSKILDE, "name": "Roskilde St.", "type": "S", "crd": {"x": 12088550, "y": 55639093}, "pCls": 173},
            {"extId": KH, "name": "København H", "type": "S", "crd": {"x": 12564590, "y": 55672680}, "pCls": 1023},
            {"extId": "8600646", "name": "Nørreport St.", "type": "S"},
        ],
        "prodL": [
            {"name": "Re 4521", "cls": 4, "prodCtx": {"catOutL": "Re", "name": "Re 4521"}},
            {"name": "IC 832", "cls": 1, "prodCtx": {"catOutL": "IC", "name": "IC 832"}},
        ],
        "himL": [{"head": "Signalfejl", "lead": "Forsinkelser ved Høje Taastrup", "act": True}],
        "remL": [
            {"type": "A", "txtN": "Cykelmedtagning gratis"},
            {"type": "R", "txtN": "Toget er aflyst"},
            {"type": "R", "code": "text.realtime.connection.irregular", "txtN": "Trip with relevant realtime information."},
        ],
    }


def jny_section(dep: str, arr: str, *, prod=0, origin=0, dest=1, dep_rt=None, arr_rt=None, **flags) -> dict[str, Any]:
    dep_stop: dict[str, Any] = {"locX": origin, "dTimeS": dep, "dPltfS": {"txt": "3", "type": "PL"}}
    arr_stop: dict[str, Any] = {"locX": dest, "aTimeS": arr, "aPltfS": {"txt": "5", "type": "PL"}}
    if dep_rt:
        dep_stop["dTimeR"] = dep_rt
        dep_stop["dPltfR"] = {"txt": "4", "type": "PL"}
    if arr_rt:
        arr_stop["aTimeR"] = arr_rt
    for key in ("dCncl", "dInR"):
        if key in flags:
            dep_stop[key] = flags.pop(key)
    for key in ("aCncl", "aOutR"):
        if key in flags:
            arr_stop[key] = flags.pop(key)
    jny = {"prodX": prod, "dirTxt": "Østerport St.", "msgL": flags.pop("msgL", []), **flags}
    return {"type": "JNY", "dep": dep_stop, "arr": arr_stop, "jny": jny}


def connection(*sections: dict[str, Any], day="20261102", **extra) -> dict[str, Any]:
    return {"date": day, "secL": list(sections), **extra}


def hci(res: dict[str, Any] | None, err: str = "OK", meth: str = "TripSearch") -> dict[str, Any]:
    result: dict[str, Any] = {"meth": meth, "err": err}
    if res is not None:
        result["res"] = res
    return {"ver": "1.96", "svcResL": [result]}


def board_jny(dep: str, *, prod=0, dep_rt=None, **flags) -> dict[str, Any]:
    """A StationBoard journey departing from Roskilde (locX 0)."""
    stop: dict[str, Any] = {"locX": 0, "dTimeS": dep, "dPltfS": {"txt": "3", "type": "PL"}}
    if dep_rt:
        stop["dTimeR"] = dep_rt
    if "dCncl" in flags:
        stop["dCncl"] = flags.pop("dCncl")
    return {"date": "20261102", "prodX": prod, "dirTxt": "Østerport St.", "stbStop": stop, **flags}


def board(*jnys: dict[str, Any]) -> dict[str, Any]:
    return hci({"common": common(), "jnyL": list(jnys)}, meth="StationBoard")


class Gate:
    """Mock transport for the gate endpoint; answers with queued responses."""

    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        answer = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer)

    def client(self) -> GateClient:
        return GateClient(transport=httpx.MockTransport(self))

    @property
    def reqs(self) -> list[dict[str, Any]]:
        return [r["svcReqL"][0]["req"] for r in self.requests]


def test_hci_times():
    assert _hci_dt("20261102", "071000") == datetime(2026, 11, 2, 7, 10)
    assert _hci_dt("20261102", "01001500") == datetime(2026, 11, 3, 0, 15)
    assert _hci_dt("20261102", "") is None
    assert _hci_dt("2026", "071000") is None


def test_station_search():
    gate = Gate(hci({"match": {"locL": common()["locL"][:2] + [{"extId": "1", "name": "Vej 1", "type": "A"}]}}, meth="LocMatch"))
    with gate.client() as client:
        stations = client.search_stations("Ros", 5)
    assert [s.id for s in stations] == [ROSKILDE, KH]
    assert stations[0].lat == pytest.approx(55.639093) and stations[0].products == 173
    request = gate.requests[0]
    assert request["auth"] == {"type": "AID", "aid": "nextgen"} and request["lang"] == "dan"
    assert request["svcReqL"][0]["req"]["input"]["loc"]["name"] == "Ros"


def test_direct_trains_with_realtime_and_cancellations():
    cons = [
        connection(jny_section("071000", "073500", dep_rt="071700", arr_rt="074200", msgL=[{"type": "HIM", "himX": 0}])),
        connection(jny_section("073000", "075500", isCncl=True, msgL=[{"type": "REM", "remX": 1}, {"type": "REM", "remX": 2}])),
        connection(jny_section("075000", "081500", prod=1, aOutR=False)),
        connection(jny_section("080000", "083000", dest=2), {"type": "WALK", "dep": {"locX": 2}, "arr": {"locX": 1}}),
    ]
    on_board = board(
        board_jny("071000", dep_rt="071700"),
        board_jny("073000", isCncl=True),
        board_jny("074000", dep_rt="074500"),  # left out by the trip search: no arrival time
        board_jny("075000", prod=1),
    )
    gate = Gate(on_board, hci({"common": common(), "outConL": cons}))
    with gate.client() as client:
        journeys, _ = fetch_route(
            client,
            origin_id=ROSKILDE,
            origin_name="Roskilde St.",
            dest_id=KH,
            dest_name="København H",
            products=31,
            mode="direct",
            max_changes=0,
            start=at("07:00"),
            end=at("09:00"),
        )
    assert [r["svcReqL"][0]["meth"] for r in gate.requests] == ["StationBoard", "TripSearch"]
    board_req, req = gate.reqs
    assert board_req["stbLoc"] == {"lid": f"A=1@L={ROSKILDE}@"} and board_req["dirLoc"] == {"lid": f"A=1@L={KH}@"}
    assert board_req["dur"] == 121 and board_req["jnyFltrL"][0]["value"] == "31"
    assert req["maxChg"] == 0 and req["outDate"] == "20261102" and req["outTime"] == "070000"
    assert req["depLocL"] == [{"lid": f"A=1@L={ROSKILDE}@"}] and req["jnyFltrL"][0]["value"] == "31"
    assert [j.key for j in journeys] == [
        "Re 4521|2026-11-02T07:10",
        "Re 4521|2026-11-02T07:30",
        "Re 4521|2026-11-02T07:40",
        "IC 832|2026-11-02T07:50",
    ]
    delayed, cancelled, board_only, skips = journeys
    assert board_only.dep_delay == 5 and board_only.planned_arr is None
    assert delayed.dep_delay == 7 and delayed.arr_delay == 7 and delayed.dep_track_label == "3 → 4"
    assert delayed.messages == ["Signalfejl: Forsinkelser ved Høje Taastrup"] and delayed.category == "Re"
    assert cancelled.cancelled and cancelled.messages == ["Toget er aflyst"]
    assert skips.cancelled and skips.cancel_reason == "skips_stop" and skips.cancel_detail == "København H"


def test_direct_trains_page_until_the_window_is_covered():
    first = hci({"common": common(), "outConL": [connection(jny_section("071000", "073500"))], "outCtxScrF": "next"})
    second = hci({"common": common(), "outConL": [connection(jny_section("071000", "073500")), connection(jny_section("093000", "095500"))], "outCtxScrF": "more"})
    gate = Gate(board(), first, second)
    with gate.client() as client:
        result = client.departure_board(ROSKILDE, at("07:00"), 120, None, KH)
    assert [d["time"] for d in result["Departure"]] == ["07:10:00", "09:30:00"]
    assert [r.get("ctxScr") for r in gate.reqs[1:]] == [None, "next"]
    with gate.client() as client, pytest.raises(RejseplanError):
        client.departure_board(ROSKILDE, at("07:00"), 60, None, None)


def test_connections_with_changes():
    con = connection(
        jny_section("071000", "073500"),
        {"type": "TRSF", "dep": {"locX": 1, "dTimeS": "073500"}, "arr": {"locX": 1, "aTimeS": "074000"}},
        jny_section("074500", "075000", prod=1, origin=1, dest=2, isRchbl=False),
    )
    gate = Gate(hci({"common": common(), "outConL": [con], "outCtxScrF": "ctx"}))
    with gate.client() as client:
        data = client.trip(ROSKILDE, "8600646", at("07:00"), 31, 2)
    assert data["scrF"] == "ctx" and gate.reqs[0]["maxChg"] == 2
    journeys, _ = fetch_route(
        Gate(hci({"common": common(), "outConL": [con]})).client(),
        origin_id=ROSKILDE,
        origin_name="Roskilde St.",
        dest_id="8600646",
        dest_name="Nørreport St.",
        products=0,
        mode="trip",
        max_changes=2,
        start=at("07:00"),
        end=at("08:00"),
    )
    (trip,) = journeys
    assert trip.name == "Re 4521 + IC 832" and trip.changes == 1
    assert trip.legs == [[ROSKILDE, KH, "Re 4521"], [KH, "8600646", "IC 832"]]
    assert trip.cancelled and trip.cancel_reason == "broken"


def test_errors():
    with Gate(hci(None, err="H890")).client() as client:
        assert client.trip(ROSKILDE, KH, at("07:00"), None, 0) == {"Trip": []}
    with Gate(hci(None, err="PARSE")).client() as client, pytest.raises(RejseplanError, match="PARSE"):
        client.trip(ROSKILDE, KH, at("07:00"), None, 0)
    with Gate(httpx.Response(503, text="down")).client() as client, pytest.raises(RejseplanError, match="503"):
        client.trip(ROSKILDE, KH, at("07:00"), None, 0)
    with Gate(httpx.Response(200, text="<html>")).client() as client, pytest.raises(RejseplanError, match="invalid"):
        client.trip(ROSKILDE, KH, at("07:00"), None, 0)


# --- poller integration


@pytest.fixture
def fallback(ctx):
    gate = Gate(hci({"common": common(), "outConL": [connection(jny_section("071000", "073500", dep_rt="071700", arr_rt="074200"))]}))
    ctx.fallback_factory = lambda s: gate.client()
    return gate


def test_poller_uses_fallback_during_outage_and_returns_to_the_api(ctx, api, gotify, fallback, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("rnv.monitor.clock.monotonic", lambda: clock[0])
    enable_api(ctx, admin_email="admin@example.com", api_fallback="website")
    make_service(ctx)
    api.error = RejseplanError("Could not reach Rejseplanen (ConnectTimeout: timed out)")

    report = ctx.poller.tick(at("06:50"), force=True)
    assert report["polled"] == 1 and report["sent"] == 1
    assert gotify.titles[0].startswith("⚠️ +7 min: Re 4521 07:10")
    assert [r["svcReqL"][0]["meth"] for r in fallback.requests] == ["StationBoard", "TripSearch"]  # via the website
    assert ctx.poller.status.fallback_since is not None
    assert len(api.board_calls) == 1

    clock[0] += 60  # within the retry period: the API is not tried
    ctx.poller.tick(at("06:51"), force=True)
    assert len(api.board_calls) == 1 and len(fallback.requests) == 4
    assert len(gotify.sent) == 1  # same delay – no repeat

    clock[0] += 300
    api.error = None
    api.board = {"Departure": [departure("Re 4521", "07:10", "07:35", delay=7)]}
    ctx.poller.tick(at("06:57"), force=True)
    assert len(api.board_calls) == 2 and len(fallback.requests) == 4
    assert ctx.poller.status.fallback_since is None and len(gotify.sent) == 1
    with ctx.db.session() as db:
        alerts = list(db.scalars(select(OutboxEmail).where(OutboxEmail.kind == "admin_alert")))
        assert [a.subject for a in alerts] == ["[RPNV] Rejseplanen API unavailable – using the fallback (Rejseplanen website)"]
        messages = [e.message for e in db.scalars(select(Event).where(Event.category == "api"))]
        assert any("works again" in m for m in messages)


def test_fallback_is_not_used_for_quota_errors(ctx, api, fallback):
    enable_api(ctx)
    make_service(ctx)
    api.error = RejseplanQuotaError("Rejseplanen quota exceeded (API_QUOTA)", "API_QUOTA", 429)
    report = ctx.poller.tick(at("06:50"), force=True)
    assert report["polled"] == 0 and not fallback.requests


def test_fallback_errors_are_reported(ctx, api, monkeypatch):
    gate = Gate(httpx.Response(502))
    ctx.fallback_factory = lambda s: gate.client()
    enable_api(ctx, api_fallback="website")
    make_service(ctx)
    api.error = RejseplanError("Rejseplanen error HTTP 500")
    report = ctx.poller.tick(at("06:50"), force=True)
    assert report["polled"] == 0 and gate.requests
    assert ctx.poller.status.last_error.startswith("Fallback (Rejseplanen website): Rejseplanen website error HTTP 502")
    assert ctx.poller.status.fallback_since is None


def test_fallback_settings(ctx):
    s = ctx.settings.load()
    assert s.api_fallback == "" and ctx.make_fallback(s) is None
    ctx.settings.update({"api_fallback": "website"})
    client = ctx.make_fallback(ctx.settings.load())
    assert isinstance(client, GateClient)
    client.close()
