from __future__ import annotations

from datetime import datetime

import httpx
import pytest

from rnv.i18n import reason_text
from rnv.rejseplan import (
    Journey,
    RejseplanAuthError,
    RejseplanClient,
    RejseplanError,
    RejseplanQuotaError,
    fetch_route,
    parse_departure_board,
    parse_locations,
    parse_trips,
)

from .conftest import FakeApi, load_fixture

ROUTE = dict(origin_id="8600617", origin_name="Roskilde St.", dest_id="8600626", dest_name="København H")


def test_departure_board_with_passlist():
    journeys = parse_departure_board(load_fixture("departure_board.json"), **ROUTE, direction_filtered=False)
    by_name = {j.name: j for j in journeys}
    assert list(by_name) == ["Re 4521", "IC 832", "Re 4523", "Re 4525"]  # Re 5560 does not reach København H

    delayed = by_name["Re 4521"]
    assert delayed.planned_dep == datetime(2026, 11, 2, 7, 10)
    assert delayed.rt_dep == datetime(2026, 11, 2, 7, 22)
    assert (delayed.dep_delay, delayed.arr_delay) == (12, 11)
    assert delayed.planned_arr == datetime(2026, 11, 2, 7, 35)
    assert delayed.dep_track_label == "3 → 4"
    assert delayed.arr_track_label == "5 → 6"
    assert delayed.category == "Re"
    assert delayed.direction == "Østerport St."
    assert not delayed.cancelled
    # active HIM message and realtime note, but not the inactive message or attribute notes
    assert delayed.messages == ["Signalfejl ved Hedehusene: Forvent forsinkelser.", "Forsinket pga. signalfejl"]
    assert delayed.key == "Re 4521|2026-11-02T07:10"

    assert by_name["IC 832"].cancelled and by_name["IC 832"].cancel_reason == "cancelled"

    part = by_name["Re 4523"]
    assert part.cancelled and part.partially_cancelled
    assert (part.cancel_reason, part.cancel_detail) == ("skips_stop", "København H")
    assert reason_text(part.cancel_reason, part.cancel_detail) == "does not stop at København H"

    single = by_name["Re 4525"]  # Stops.Stop as a single object, zero-padded id
    assert single.planned_arr == datetime(2026, 11, 2, 8, 15)
    assert not single.cancelled and single.rt_dep is None and single.dep_delay == 0


def test_departure_board_trusts_direction_filter():
    journeys = parse_departure_board(load_fixture("departure_board.json"), **ROUTE, direction_filtered=True)
    other = next(j for j in journeys if j.name == "Re 5560")
    assert other.planned_arr is None and not other.cancelled


def test_departure_board_tolerates_single_objects_and_strings():
    data = {"Departure": {"name": "Re 1", "time": "23:50:00", "date": "2026-11-02", "rtTime": "00:05:00", "cancelled": "false"}}
    [journey] = parse_departure_board(data, **ROUTE, direction_filtered=True)
    assert journey.rt_dep == datetime(2026, 11, 3, 0, 5)  # realtime after midnight, no rtDate
    assert journey.dep_delay == 15 and not journey.cancelled


def test_trips():
    journeys = parse_trips(load_fixture("trip.json"))
    assert [j.name for j in journeys] == ["Re 4521 + S-Tog C", "Re 4527", "Re 4529 + S-Tog C"]  # alternative skipped
    first, cancelled, broken = journeys
    assert first.changes == 1 and not first.cancelled
    assert (first.planned_dep, first.rt_dep) == (datetime(2026, 11, 2, 7, 10), datetime(2026, 11, 2, 7, 16))
    assert first.planned_arr == datetime(2026, 11, 2, 7, 44) and first.arr_delay == 0
    assert first.delay_for("either") == 6 and first.delay_for("arrival") == 0
    assert first.messages == ["Sporarbejde: Sporarbejde mellem Roskilde og Høje Taastrup."]
    assert cancelled.cancelled and cancelled.cancel_reason == "cancelled"
    assert broken.cancelled and broken.cancel_reason == "broken"
    assert reason_text(broken.cancel_reason, broken.cancel_detail) == "the connection is no longer possible"


def test_locations():
    stations = parse_locations(load_fixture("location.json"))
    assert [(s.id, s.name, s.products) for s in stations] == [
        ("8600626", "København H", 3135),
        ("8600627", "Rådhuspladsen (Vesterbrogade)", 32),
        ("8600742", "København Syd St.", 20),
    ]


def test_journey_round_trip():
    journey = parse_departure_board(load_fixture("departure_board.json"), **ROUTE, direction_filtered=False)[0]
    assert Journey.from_dict(journey.to_dict()) == journey


def _client(handler, usage=None) -> RejseplanClient:
    return RejseplanClient(
        "https://api.test/api/", "SECRET-KEY", transport=httpx.MockTransport(handler), on_request=usage
    )


def test_client_request_parameters_and_usage():
    seen = []
    usage = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=load_fixture("location.json"))

    with _client(handler, usage.append) as client:
        stations = client.search_stations("København")
    assert len(stations) == 3 and usage == [True]
    params = seen[0].url.params
    assert seen[0].url.path == "/api/location.name"
    assert params["accessId"] == "SECRET-KEY" and params["format"] == "json" and params["input"] == "København"
    assert params["type"] == "S" and params["lang"] == "da"


def test_client_departure_board_parameters():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"Departure": []})

    with _client(handler) as client:
        client.departure_board("8600617", datetime(2026, 11, 2, 6, 5), 5000, 31, "8600626")
    params = seen[0].url.params
    assert (params["id"], params["date"], params["time"]) == ("8600617", "2026-11-02", "06:05")
    assert params["duration"] == "1439" and params["products"] == "31"
    assert params["direction"] == "8600626" and params["passlist"] == "1"


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (401, {"errorCode": "API_AUTH", "errorText": "access denied"}, RejseplanAuthError),
        (403, {"errorCode": "API_QUOTA", "errorText": "quota exceeded"}, RejseplanQuotaError),
        (403, {}, RejseplanAuthError),
        (200, {"errorCode": "API_QUOTA", "errorText": "quota exceeded"}, RejseplanQuotaError),
        (429, {}, RejseplanQuotaError),
        (400, {"errorCode": "SVC_LOC", "errorText": "location missing"}, RejseplanError),
        (500, None, RejseplanError),
    ],
)
def test_client_errors(status, body, error):
    usage = []

    def handler(request):
        if body is None:
            return httpx.Response(status, text="Internal error")
        return httpx.Response(status, json=body)

    with _client(handler, usage.append) as client, pytest.raises(error) as info:
        client.request("trip", {})
    assert "SECRET-KEY" not in str(info.value)
    assert usage == [False]


def test_client_no_result_is_empty():
    with _client(lambda r: httpx.Response(400, json={"errorCode": "SVC_NO_RESULT"})) as client:
        assert client.request("departureBoard", {}) == {}


def test_client_network_error_hides_access_id():
    def handler(request):
        raise httpx.ConnectError(f"cannot connect to {request.url}")

    with _client(handler) as client, pytest.raises(RejseplanError) as info:
        client.request("trip", {})
    assert "SECRET-KEY" not in str(info.value)
    assert "Could not reach Rejseplanen" in str(info.value)


def test_client_does_not_follow_redirects_with_the_access_id():
    seen = []

    def handler(request):
        seen.append(request)
        location = "https://www.rejseplan.dk/api/location.name?accessId=SECRET-KEY&input=x"
        return httpx.Response(301, headers={"location": location})

    with _client(handler) as client, pytest.raises(RejseplanError) as info:
        client.search_stations("x")
    assert len(seen) == 1  # the redirect was not followed
    assert "redirects to https://www.rejseplan.dk/api/location.name" in str(info.value)
    assert "SECRET-KEY" not in str(info.value) and "update the API base URL" in str(info.value)

def test_fetch_route_direct_uses_board():
    api = FakeApi()
    api.board = load_fixture("departure_board.json")
    journeys, raw = fetch_route(
        api, **ROUTE, products=31, mode="direct", max_changes=0,
        start=datetime(2026, 11, 2, 7, 0), end=datetime(2026, 11, 2, 7, 45), use_direction=True,
    )
    assert [j.name for j in journeys] == ["Re 4521", "IC 832", "Re 4523"]  # later trains are outside the span
    assert api.calls[0][1:] == ("8600617", datetime(2026, 11, 2, 7, 0), 46, 31, "8600626")
    assert len(raw) == 1


def test_fetch_route_trip_paging():
    api = FakeApi()
    page = load_fixture("trip.json")
    page1 = dict(page, scrF="1")
    page2 = {"Trip": [], "scrF": "2"}
    api.trips = [page1, page2]
    journeys, raw = fetch_route(
        api, **ROUTE, products=31, mode="changes", max_changes=2,
        start=datetime(2026, 11, 2, 7, 0), end=datetime(2026, 11, 2, 9, 0), max_pages=5,
    )
    assert len(journeys) == 3 and len(raw) == 2  # stops when a page is empty
    assert [call[-1] for call in api.calls] == [None, "1"]
    assert api.calls[0][5] == 2
