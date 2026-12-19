from __future__ import annotations

import copy
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pyotp
import pytest
from fastapi.testclient import TestClient

from rnv.app import create_app
from rnv.config import BootConfig
from rnv.models import Service
from rnv.notify import DeliveryError, Message, Target
from rnv.rejseplan import Station

FIXTURES = Path(__file__).parent / "fixtures"
ADMIN_PASSWORD = "correct horse battery staple"
CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


def load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text())


class GotifyRecorder:
    """Replaces the Gotify sender; records messages or fails on demand."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.error: str | None = None

    def __call__(self, target: Target, message: Message, s: Any) -> None:
        if self.error:
            raise DeliveryError(self.error)
        default = target.gotify_use_default and bool(s.gotify_default_url)
        self.sent.append(
            {
                "url": s.gotify_default_url if default else target.gotify_url,
                "token": target.gotify_token,
                "message": message,
                "allow_private": default or bool(s.allow_private_addresses),
                "target": target,
            }
        )

    @property
    def titles(self) -> list[str]:
        return [item["message"].title for item in self.sent]


class FakeApi:
    """Stands in for RejseplanClient; responses are HAFAS-shaped dicts."""

    def __init__(self) -> None:
        self.board: dict[str, Any] | None = {"Departure": []}
        self.trips: list[dict[str, Any]] = []
        self.stations: list[Station] = [
            Station("8600617", "Roskilde St.", 31),
            Station("8600626", "København H", 31),
            Station("8600742", "København Syd St.", 16),
        ]
        self.calls: list[tuple[Any, ...]] = []
        self.error: Exception | None = None

    def __enter__(self) -> FakeApi:
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def close(self) -> None:
        pass

    def search_stations(self, query: str, max_results: int = 10) -> list[Station]:
        self.calls.append(("stations", query))
        if self.error:
            raise self.error
        return [s for s in self.stations if query.casefold() in s.name.casefold()][:max_results]

    def departure_board(self, station_id, start, duration_minutes, products, direction):
        self.calls.append(("board", station_id, start, duration_minutes, products, direction))
        if self.error:
            raise self.error
        return copy.deepcopy(self.board)

    def trip(self, origin_id, dest_id, start, products, max_changes, context=None):
        self.calls.append(("trip", origin_id, dest_id, start, products, max_changes, context))
        if self.error:
            raise self.error
        index = 0 if context is None else int(context)
        return copy.deepcopy(self.trips[index]) if index < len(self.trips) else {}

    @property
    def board_calls(self) -> list[tuple[Any, ...]]:
        return [call for call in self.calls if call[0] == "board"]


def departure(
    name: str,
    dep: str,
    arr: str,
    *,
    day: str = "2026-11-02",
    delay: int | None = None,
    cancelled: bool = False,
    origin: str = "8600617",
    dest: str = "8600626",
    cls: int | None = None,
) -> dict[str, Any]:
    """A departureBoard entry with passlist; ``delay`` adds realtime data, ``cls`` the product class."""
    entry: dict[str, Any] = {
        "name": name,
        "stop": "Roskilde St.",
        "stopExtId": origin,
        "time": f"{dep}:00",
        "date": day,
        "track": "3",
        "direction": "Østerport St.",
        "ProductAtStop": {"name": name, "catOutL": name.split()[0]},
        "Stops": {
            "Stop": [
                {"name": "Roskilde St.", "extId": origin, "depTime": f"{dep}:00", "depDate": day},
                {"name": "København H", "extId": dest, "arrTime": f"{arr}:00", "arrDate": day},
            ]
        },
    }
    if cls is not None:
        entry["ProductAtStop"]["cls"] = str(cls)
    if cancelled:
        entry["cancelled"] = True
    if delay is not None:
        rt_dep = (datetime.fromisoformat(f"{day}T{dep}") + _minutes(delay)).strftime("%H:%M:%S")
        rt_arr = (datetime.fromisoformat(f"{day}T{arr}") + _minutes(delay)).strftime("%H:%M:%S")
        entry.update(rtTime=rt_dep, rtDate=day)
        entry["Stops"]["Stop"][0].update(rtDepTime=rt_dep, rtDepDate=day)
        entry["Stops"]["Stop"][1].update(rtArrTime=rt_arr, rtArrDate=day)
    return entry


def _minutes(value: int):
    from datetime import timedelta

    return timedelta(minutes=value)


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    """Resolve host names without network access (used by the Gotify URL check)."""
    import ipaddress
    import socket

    hosts = {"gotify.example.com": "93.184.216.34", "gotify": "172.18.0.5"}

    def getaddrinfo(host, port, *args, **kwargs):
        try:
            address = str(ipaddress.ip_address(host))
        except ValueError:
            if host not in hosts:
                raise socket.gaierror(socket.EAI_NONAME, "Name or service not known") from None
            address = hosts[host]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr("rnv.notify.socket.getaddrinfo", getaddrinfo)


@pytest.fixture
def boot(tmp_path: Path) -> BootConfig:
    return BootConfig(
        data_dir=tmp_path,
        initial_admin_password=ADMIN_PASSWORD,
        host="127.0.0.1",
        port=8000,
        log_level="info",
        access_log=False,
        forwarded_allow_ips="127.0.0.1",
    )


@pytest.fixture
def api() -> FakeApi:
    return FakeApi()


@pytest.fixture
def gotify() -> GotifyRecorder:
    return GotifyRecorder()


@pytest.fixture
def app(boot, api, gotify):
    application = create_app(
        boot, start_background=False, client_factory=lambda s: api, senders={"gotify": gotify}, environ={}
    )
    yield application
    application.state.ctx.db.dispose()


@pytest.fixture
def ctx(app):
    return app.state.ctx


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        test_client.cookies.set("rnv_lang", "en")  # the site default is Danish
        yield test_client


def csrf(client: TestClient, path: str = "/") -> str:
    response = client.get(path)
    match = CSRF_RE.search(response.text)
    assert match, f"no CSRF token on {path} (status {response.status_code})"
    return match.group(1)


def admin_login(client: TestClient, secret: str | None = None) -> str:
    """Log in as admin, enrolling TOTP on first use. Returns the TOTP secret."""
    token = csrf(client, "/admin/login")
    response = client.post("/admin/login", data={"csrf_token": token, "password": ADMIN_PASSWORD}, follow_redirects=False)
    assert response.status_code == 303, response.text
    if response.headers["location"] == "/admin/enroll":
        page = client.get("/admin/enroll")
        secret = re.search(r'class="secret">([A-Z2-7 ]+)<', page.text).group(1).replace(" ", "")
        code = pyotp.TOTP(secret).now()
        response = client.post("/admin/enroll", data={"csrf_token": token, "code": code}, follow_redirects=False)
    else:
        assert secret, "TOTP already enrolled – pass the secret"
        # the enrolment code consumed the current step, so use the next one
        code = pyotp.TOTP(secret).at(time.time() + 30)
        response = client.post("/admin/totp", data={"csrf_token": token, "code": code}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/admin/", response.text
    return secret


def make_service(ctx, **overrides: Any) -> Service:
    values: dict[str, Any] = dict(
        serial="AAAA-BBBB-CCCC-DDDD",
        status="active",
        email="user@example.com",
        origin_id="8600617",
        origin_name="Roskilde St.",
        dest_id="8600626",
        dest_name="København H",
        window_start="07:00",
        window_end="08:00",
        days=0b1111111,
        lead_minutes=60,
        delay_threshold=5,
        channel="gotify",
        gotify_url="https://gotify.example.com",
        gotify_token="AppToken123",
    )
    values.update(overrides)
    with ctx.db.session() as db:
        svc = Service(**values)
        db.add(svc)
    return svc


def gtfs_zip() -> bytes:
    """A tiny GTFS timetable: regional trains, an S-tog, the Metro, the Letbane (two stops per direction) and a bus."""
    import io
    import zipfile

    stop_times = [
        ("re1", "000008600617"), ("re1", "000008600626"), ("re2", "000008600617"), ("re2", "000008600626"),
        ("re3", "000008600626"), ("stog", "000008600626"), ("stog", "000008600645"), ("metro", "000008603330"),
        ("tram1", "000000751401"), ("tram2", "000000751402"), ("tram3", "000000751402"), ("bus", "000461011300"),
        ("bus", "000008600617"),
    ]
    tables = {
        "routes.txt": "route_id,agency_id,route_short_name,route_long_name,route_type\n"
        "re,1,RE,,2\nstog,1,A,,109\nm1,1,M1,,1\nl,1,L,,0\nbus,2,5C,,3\n",
        "trips.txt": "route_id,service_id,trip_id,shape_id\nre,1,re1,s_re\nre,1,re2,s_re\nre,1,re3,s_re\n"
        "stog,1,stog,s_a\nm1,1,metro,\nl,1,tram1,\nl,1,tram2,\nl,1,tram3,\nbus,1,bus,s_bus\n",
        # Roskilde -> København H bends north on the way; the S-tog runs north from København H to Hellerup.
        "shapes.txt": "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\n"
        "s_re,55.6,12.0,1\ns_re,55.6,12.1,2\ns_re,55.65,12.25,3\ns_re,55.6,12.4,4\ns_re,55.6,12.5,5\n"
        "s_a,55.6,12.5,1\ns_a,55.65,12.5,2\ns_a,55.7,12.5,3\ns_bus,55.3,10.3,1\ns_bus,55.6,12.0,2\n",
        "transfers.txt": "from_stop_id,to_stop_id,transfer_type,min_transfer_time\n"
        "000008600626,000008603330,2,240\n",
        "stop_times.txt": "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
        + "".join(f"{trip},07:00:00,07:00:00,{stop},{n}\n" for n, (trip, stop) in enumerate(stop_times)),
        "stops.txt": "﻿stop_id,stop_code,stop_name,stop_lat,stop_lon,location_type,parent_station\n"
        "000008600617,,Roskilde St.,55.6,12.0,0,\n000008600626,,København H,55.6,12.5,0,\n"
        "000008600645,,Hellerup St.,55.7,12.5,0,\n000008603330,,København H (Metro),55.6,12.5,0,\n"
        "000000751401,,Dokk1 (Letbane),56.1,10.2,0,\n000000751402,,Dokk1 (Letbane),56.1,10.2,0,\n"
        "000461011300,,Dyrupgårds Alle,55.3,10.3,0,\n",
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in tables.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def gtfs_transport(requests: list | None = None, status: int = 200) -> Any:
    """Serves ``gtfs_zip()`` with an ETag and answers 304 to a matching If-None-Match."""
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        if status != 200:
            return httpx.Response(status)
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, content=gtfs_zip(), headers={"ETag": '"v1"', "Last-Modified": "Mon, 19 Oct 2026 11:58:04 GMT"})

    return httpx.MockTransport(handler)
