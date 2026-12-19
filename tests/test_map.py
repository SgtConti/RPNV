from __future__ import annotations

import json
import time
from datetime import datetime

import httpx
import pytest
from sqlalchemy import select

from rnv.models import Event, RouteSnapshot
from rnv.monitor import service_watches
from rnv.railmap import decode_polyline, distance, encode_polyline, observed_routes, simplify, slice_shape, typical_route
from rnv.rejseplan import Journey, parse_trips
from rnv.tiles import MIN_TTL_SECONDS, tile_allowed

from .conftest import admin_login, csrf, gtfs_transport, make_service

ROSKILDE, KBH, HELLERUP, KBH_METRO = "8600617", "8600626", "8600645", "8603330"
PNG = b"\x89PNG\r\n\x1a\n" + b"tile"


@pytest.fixture
def network(ctx):
    ctx.stations.transport = gtfs_transport()
    assert ctx.stations.update_if_due() == "updated"
    return ctx.stations.network()


# --- geometry


def test_polyline_round_trip_and_simplification():
    points = [(55.6, 12.0), (55.60001, 12.1), (55.65, 12.25), (-33.9, 151.2)]
    assert decode_polyline(encode_polyline(points)) == points  # precision 5: about one metre
    straight = [(55.6, 12.0 + i / 1000) for i in range(100)]
    assert simplify(straight) == [straight[0], straight[-1]]  # a straight track needs two points
    bend = [(55.6, 12.0), (55.65, 12.25), (55.6, 12.5)]
    assert simplify(bend) == bend


def test_slicing_a_shape_between_two_stations():
    shape = [(55.6, 12.0), (55.6, 12.2), (55.6, 12.4), (55.6, 12.6)]
    part = slice_shape(shape, (55.6005, 12.1), (55.6, 12.5))
    assert part[0] == pytest.approx((55.6, 12.1)) and part[-1] == pytest.approx((55.6, 12.5))
    assert part[1:-1] == [(55.6, 12.2), (55.6, 12.4)]  # follows the shape in between
    assert slice_shape(shape, (55.7, 12.1), (55.6, 12.5)) is None  # 11 km off the track
    ring = [(55.6, 12.0), (55.6, 12.2), (55.7, 12.2), (55.7, 12.0), (55.6, 12.0)]
    around = slice_shape(ring, (55.7, 12.1), (55.6, 12.1))  # past the start of the ring
    assert around[0] == pytest.approx((55.7, 12.1)) and around[-1] == pytest.approx((55.6, 12.1))
    assert (55.6, 12.0) in around


# --- network import and route search


def test_network_is_imported_with_the_station_list(ctx, network):
    assert len(network.patterns) == 2 and ctx.stations.status()["network"] == 2  # RE and S-tog; no shape = no pattern
    re = next(p for p in network.patterns if p.line == "RE")
    assert re.stops == (ROSKILDE, KBH) and len(network.shape(re.shape_id)) == 5
    assert KBH_METRO not in network.stops  # no Metro pattern in the test timetable: its stop is not kept


def test_walking_transfers_join_stations(ctx, network):
    from rnv.models import RailPattern, RailStop, RailTransfer

    with ctx.db.session() as db:
        db.add(RailStop(id=KBH_METRO, station_id=KBH_METRO, lat=55.6, lon=12.5))
        db.add(RailStop(id="8603301", station_id="8603301", lat=55.7, lon=12.6))
        db.add(RailPattern(shape_id="none", line="M1", products=1024, stops=json.dumps([KBH_METRO, "8603301"])))
        db.add_all([RailTransfer(from_stop=KBH, to_stop=KBH_METRO), RailTransfer(from_stop=KBH_METRO, to_stop=KBH)])
    ctx.stations.rail.invalidate()
    network = ctx.stations.network()
    assert network.station_group[KBH] == network.station_group[KBH_METRO]
    legs = network.route(ROSKILDE, "8603301", 0, 1)
    assert [leg.line for leg in legs] == ["RE", "M1"]  # train, a walk to the Metro, then the Metro
    drawn = network.draw(legs, ctx.stations.index())
    assert drawn["legs"][1]["approx"] is True  # no shape for that Metro line: a straight line


def test_route_search_follows_the_tracks_and_changes(ctx, network):
    names = ctx.stations.index()
    direct = typical_route(network, names, ROSKILDE, KBH, 0, 0)
    (leg,) = direct["routes"][0]["legs"]
    assert direct["kind"] == "typical" and leg["line"] == "RE" and not leg["approx"]
    assert leg["from"] == "Roskilde St." and leg["to"] == "København H"
    assert [55.65, 12.25] in leg["points"]  # the bend in the track, not a straight line

    assert typical_route(network, names, ROSKILDE, HELLERUP, 0, 0)["kind"] == "straight"  # no direct train
    changes = typical_route(network, names, ROSKILDE, HELLERUP, 0, 1)
    assert [(leg["line"], leg["to"]) for leg in changes["routes"][0]["legs"]] == [("RE", "København H"), ("A", "Hellerup St.")]
    only_stog = typical_route(network, names, ROSKILDE, HELLERUP, 16, 1)  # S-tog only: falls back to any train
    assert len(only_stog["routes"][0]["legs"]) == 2


def test_connections_remember_their_legs(ctx, network):
    with open("tests/fixtures/trip.json") as f:
        journeys = parse_trips(json.load(f))
    assert journeys[0].legs[0][:2] == ["8600617", "8600030"]  # Roskilde -> Høje Taastrup
    assert journeys[0].legs[-1][0] == "8600030"
    # Høje Taastrup is not in the test timetable, so there is nothing to draw it with.
    assert observed_routes(network, ctx.stations.index(), journeys) is None


def test_route_api(client, ctx):
    assert client.get(f"/api/route?origin={ROSKILDE}&dest={KBH}").status_code == 404  # no network yet
    ctx.stations.transport = gtfs_transport()
    ctx.stations.update_if_due()
    data = client.get(f"/api/route?origin={ROSKILDE}&dest={HELLERUP}&mode=changes&max_changes=2&products=31").json()
    assert data["kind"] == "typical" and len(data["routes"][0]["legs"]) == 2
    assert client.get("/api/route?origin=../etc&dest=1").json() == {"routes": []}
    cross = client.get(f"/api/route?origin={ROSKILDE}&dest={KBH}", headers={"Sec-Fetch-Site": "cross-site"})
    assert cross.status_code == 404
    ctx.settings.update({"map_enabled": False})
    assert client.get(f"/api/route?origin={ROSKILDE}&dest={KBH}").status_code == 404


def test_forms_show_the_map_only_with_a_network(client, ctx):
    assert "data-route-map" not in client.get("/new").text
    ctx.stations.transport = gtfs_transport()
    ctx.stations.update_if_due()
    page = client.get("/new").text
    assert "data-route-map" in page and '"tiles": "/tiles/{z}/{x}/{y}.png"' in page


def test_manage_page_draws_the_connections_rejseplanen_returned(client, ctx, network):
    svc = make_service(ctx, mode="changes", max_changes=1, origin_id=ROSKILDE, dest_id=HELLERUP, dest_name="Hellerup St.")
    journey = Journey(key="k", name="RE + A", planned_dep=datetime(2026, 11, 2, 7, 10),
                      legs=[[ROSKILDE, KBH, "RE 1"], [KBH, HELLERUP, "A"]])
    with ctx.db.session() as db:
        db.merge(RouteSnapshot(group_key=service_watches(svc)[0].group_key, journeys=json.dumps([journey.to_dict()])))
    client.get(f"/m/{svc.serial}")
    page = client.get("/manage").text
    config = json.loads(page.split("data-route-config>")[1].split("</script>")[0])
    assert config["saved"]["origin"] == ROSKILDE and config["observed"]["kind"] == "observed"
    assert [leg["line"] for leg in config["observed"]["routes"][0]["legs"]] == ["RE 1", "A"]


# --- tiles


def tile_server(log: list, status: int = 200, headers: dict | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        log.append(request)
        if status != 200:
            return httpx.Response(status)
        if request.headers.get("if-none-match") == '"t1"':
            return httpx.Response(304, headers={"Cache-Control": "max-age=60"})
        return httpx.Response(200, content=PNG, headers={"Content-Type": "image/png", "ETag": '"t1"', **(headers or {})})

    return httpx.MockTransport(handler)


def test_tiles_are_fetched_once_and_cached(client, ctx):
    ctx.settings.update({"public_base_url": "https://rnv.example.com", "contact_email": "info@example.com"})
    requests: list = []
    ctx.tiles.transport = tile_server(requests)
    first = client.get("/tiles/10/547/320.png")  # Copenhagen
    assert first.status_code == 200 and first.content == PNG and first.headers["content-type"] == "image/png"
    assert first.headers["cache-control"] == "public, max-age=86400"
    assert client.get("/tiles/10/547/320.png").content == PNG
    assert len(requests) == 1  # the second request came from the cache
    sent = requests[0]
    assert str(sent.url) == "https://tile.openstreetmap.org/10/547/320.png"
    assert "RNV/" in sent.headers["user-agent"] and "info@example.com" in sent.headers["user-agent"]
    assert sent.headers["referer"] == "https://rnv.example.com/"
    assert "cookie" not in sent.headers and "x-forwarded-for" not in sent.headers  # nothing about the visitor


def test_expired_tiles_are_revalidated_and_kept_at_least_a_week(client, ctx, monkeypatch):
    requests: list = []
    ctx.tiles.transport = tile_server(requests, headers={"Cache-Control": "max-age=60"})
    client.get("/tiles/10/547/320.png")
    meta = json.loads(next(ctx.tiles.directory.rglob("*.json")).read_text())
    assert meta["expires"] - time.time() > MIN_TTL_SECONDS - 60  # max-age=60 is raised to seven days
    real_time = time.time
    monkeypatch.setattr("rnv.tiles.time.time", lambda: real_time() + MIN_TTL_SECONDS + 10)
    assert client.get("/tiles/10/547/320.png").content == PNG
    assert requests[-1].headers["if-none-match"] == '"t1"'  # answered 304: the cached tile is served


def test_tiles_outside_the_region_and_failures(client, ctx):
    assert tile_allowed(5, 16, 9) and tile_allowed(10, 547, 320)
    assert not tile_allowed(10, 0, 0) and not tile_allowed(19, 0, 0) and not tile_allowed(3, 8, 0)
    requests: list = []
    ctx.tiles.transport = tile_server(requests)
    assert client.get("/tiles/10/0/0.png").status_code == 404 and not requests  # the Pacific: never fetched
    assert client.get("/tiles/10/547/320.png", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 404

    client.get("/tiles/10/547/320.png")
    ctx.tiles.transport = tile_server(requests, status=429)
    for path in ctx.tiles.directory.rglob("*.json"):
        meta = json.loads(path.read_text())
        meta["expires"] = 0
        path.write_text(json.dumps(meta))
    stale = client.get("/tiles/10/547/320.png")
    assert stale.status_code == 200 and stale.content == PNG  # stale is better than nothing
    assert client.get("/tiles/10/548/320.png").status_code == 503  # paused after the refusal, nothing cached
    ctx.settings.update({"map_enabled": False})
    assert client.get("/tiles/10/547/320.png").status_code == 404


def test_tile_cache_is_pruned_and_cleared(client, ctx):
    ctx.tiles.transport = tile_server([])
    for x in (547, 548, 549):
        client.get(f"/tiles/10/{x}/320.png")
    assert ctx.tiles.size()[0] == 3
    assert ctx.tiles.prune(len(PNG) * 2) == 1 and ctx.tiles.size()[0] == 2
    admin_login(client)
    client.post("/admin/settings/clear-tiles", data={"csrf_token": csrf(client, "/admin/settings")})
    assert ctx.tiles.size() == (0, 0)
    with ctx.db.session() as db:
        assert db.scalar(select(Event.message).where(Event.message == "Map tile cache cleared"))


def test_tile_url_must_have_placeholders(client, ctx):
    admin_login(client)
    data = {
        "csrf_token": csrf(client, "/admin/settings"),
        "section": "map",
        "map_enabled": "1",
        "map_tile_url": "https://tiles.example.com/map.png",
        "map_attribution": "© Example",
        "map_attribution_url": "",
        "map_tile_cache_mb": "200",
        "map_tiles_per_minute": "300",
    }
    bad = client.post("/admin/settings", data=data)
    assert bad.status_code == 400 and "{z}, {x} and {y}" in bad.text
    ctx.tiles.transport = tile_server([])
    client.get("/tiles/10/547/320.png")
    good = client.post(
        "/admin/settings", data={**data, "map_tile_url": "https://tiles.example.com/{z}/{x}/{y}.png"}, follow_redirects=False
    )
    assert good.status_code == 303 and ctx.tiles.size()[0] == 0  # another provider: its tiles replace the old ones


def test_distance_is_roughly_right():
    assert 30_000 < distance((55.639089, 12.088547), (55.673059, 12.565558)) < 30_400  # Roskilde – København H
