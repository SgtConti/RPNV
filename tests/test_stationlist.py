"""The local station list: GTFS import, searching, updates and its use on the public site."""

from __future__ import annotations

from sqlalchemy import select

from rnv.models import Event, Service
from rnv.stationlist import StationIndex, fold, parse_gtfs, route_products

from .conftest import csrf, gtfs_transport, gtfs_zip
from .test_public import FORM


def write_gtfs(tmp_path):
    path = tmp_path / "gtfs.zip"
    path.write_bytes(gtfs_zip())
    return path


def test_route_types():
    assert route_products("2") == route_products("102") == 1 | 2 | 4 | 8
    assert (route_products("109"), route_products("1"), route_products("401"), route_products("0")) == (16, 1024, 1024, 2048)
    assert route_products("3") == route_products("715") == route_products("4") == route_products("x") == 0


def test_import_keeps_rail_stops_under_their_api_ids(tmp_path):
    records = {record.name: record for record in parse_gtfs(write_gtfs(tmp_path))}
    assert set(records) == {"Roskilde St.", "København H", "Hellerup St.", "København H (Metro)", "Dokk1 (Letbane)"}
    assert (records["København H"].id, records["København H"].products) == ("8600626", 15 | 16)
    assert records["København H (Metro)"].products == 1024 and records["Hellerup St."].products == 16
    assert records["Roskilde St."].weight == 2  # the bus stopping there does not count
    dokk1 = records["Dokk1 (Letbane)"]  # one stop per direction: merged, keeping the busier id
    assert (dokk1.id, dokk1.weight, dokk1.products) == ("751402", 3, 2048)


def test_folding():
    assert fold("København H") == fold("kobenhavn h") == fold("Koebenhavn  H") == fold("Kbh. H") == "kobenhavn h"
    assert fold("Århus") == fold("Aarhus") == "arhus"
    assert fold("Næstved") == "naestved" and fold("–") == ""


def test_search_and_resolve(tmp_path):
    index = StationIndex(parse_gtfs(write_gtfs(tmp_path)))
    assert [r["name"] for r in index.search("kbh")] == ["København H", "København H (Metro)"]  # trains first
    assert [r["name"] for r in index.search("københavn h")] == ["København H", "København H (Metro)"]
    assert [r["name"] for r in index.search("metro")] == ["København H (Metro)"]
    assert index.search("x") == [] and index.search("zzz") == []
    assert index.resolve("koebenhavn h")["id"] == "8600626" and index.resolve("Roskilde")["id"] == "8600617"
    assert index.resolve("København") is None  # two stations: the user has to pick one
    assert index.get("8600645")["name"] == "Hellerup St." and index.get("461011300") is None


def test_updates(ctx):
    requests = []
    ctx.stations.transport = gtfs_transport(requests)
    assert ctx.stations.index() is None  # nothing imported yet: station search uses the API
    assert ctx.stations.update_if_due() == "updated"
    status = ctx.stations.status()
    assert status["stations"] == status["count"] == 5 and status["etag"] == '"v1"' and not status["error"]
    assert ctx.stations.update_if_due() == "fresh"  # checked less than a week ago
    assert ctx.stations.update_now() == "unchanged"  # asked with If-None-Match, answered 304
    assert requests[-1].headers["if-none-match"] == '"v1"'

    ctx.stations.transport = gtfs_transport(status=500)
    assert ctx.stations.update_now() == "failed"
    status = ctx.stations.status()
    assert "HTTP 500" in status["error"] and status["stations"] == 5  # the old list stays in use
    assert ctx.stations.update_if_due() == "fresh"  # retried an hour later, not on every check
    with ctx.db.session() as db:
        messages = [event.message for event in db.scalars(select(Event).where(Event.category == "system"))]
    assert messages == ["Station list updated: 5 stations, 2 train patterns for the map", "Station list update failed: The server answered with HTTP 500."]

    ctx.settings.update({"station_list_url": ""})
    assert ctx.stations.update_if_due() == "disabled" and ctx.stations.index() is None


def test_public_search_and_forms_use_the_list(client, ctx, api):
    ctx.stations.transport = gtfs_transport()
    ctx.stations.update_if_due()
    results = client.get("/api/stations?q=kbh").json()["results"]
    assert results == [{"id": "8600626", "name": "København H"}, {"id": "8603330", "name": "København H (Metro)"}]
    # Names are taken from the list: a picked station (id) or a typed name; a made-up name is refused.
    data = {**FORM, "origin_name": "roskilde st", "origin_id": "8600617", "dest_name": "Kbh H", "dest_id": "",
            "csrf_token": csrf(client, "/new")}
    page = client.post("/new", data={**data, "origin_name": "Free money at evil.example"})
    assert page.status_code == 400 and "Pick the station from the suggestions." in page.text
    assert client.post("/new", data=data, follow_redirects=False).status_code == 303
    with ctx.db.session() as db:
        svc = db.scalar(select(Service))
    assert (svc.origin_name, svc.dest_id, svc.dest_name) == ("Roskilde St.", "8600626", "København H")
    assert not [call for call in api.calls if call[0] == "stations"]  # not a single API call
