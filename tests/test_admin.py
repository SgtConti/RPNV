from __future__ import annotations

import re
import time

import pyotp
from fastapi.testclient import TestClient
from sqlalchemy import select

from rnv.models import AdminAccount, Event, OutboxEmail, Service

from .conftest import ADMIN_PASSWORD, admin_login, csrf, gtfs_transport, make_service


def test_admin_pages_require_login(client):
    for path in ("/admin/", "/admin/services", "/admin/settings", "/admin/security", "/admin/console"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/admin/login", path
    assert client.get("/admin/totp", follow_redirects=False).headers["location"] == "/admin/login"
    assert client.get("/admin/enroll", follow_redirects=False).headers["location"] == "/admin/login"


def test_wrong_password(client, ctx):
    token = csrf(client, "/admin/login")
    response = client.post("/admin/login", data={"csrf_token": token, "password": "nope"})
    assert "Wrong password." in response.text
    with ctx.db.session() as db:
        assert db.scalar(select(Event).where(Event.category == "security")).level == "warning"


def test_enrollment_then_totp_login(app, client, ctx):
    secret = admin_login(client)
    assert client.get("/admin/").status_code == 200
    with ctx.db.session() as db:
        assert db.get(AdminAccount, 1).totp_secret == secret

    token = csrf(client, "/admin/")
    client.post("/admin/logout", data={"csrf_token": token})
    assert client.get("/admin/", follow_redirects=False).status_code == 303

    with TestClient(app) as other:
        admin_login(other, secret)
        assert other.get("/admin/services").status_code == 200


def test_totp_rejects_wrong_and_replayed_codes(app, client, ctx):
    secret = admin_login(client)
    with TestClient(app) as other:
        token = csrf(other, "/admin/login")
        other.post("/admin/login", data={"csrf_token": token, "password": ADMIN_PASSWORD})
        assert "Wrong or expired code" in other.post("/admin/totp", data={"csrf_token": token, "code": "000000"}).text
        with ctx.db.session() as db:  # the code used during enrolment (now() may already be the next one)
            replay = pyotp.TOTP(secret).generate_otp(db.get(AdminAccount, 1).totp_last_step)
        assert "Wrong or expired code" in other.post("/admin/totp", data={"csrf_token": token, "code": replay}).text
        for _ in range(3):
            other.post("/admin/totp", data={"csrf_token": token, "code": "111111"})
        # after five failures the half-finished login is discarded
        assert other.get("/admin/totp", follow_redirects=False).headers["location"] == "/admin/login"


def test_login_rate_limit(client, ctx):
    token = csrf(client, "/admin/login")
    for _ in range(5):
        client.post("/admin/login", data={"csrf_token": token, "password": "wrong"})
    assert client.post("/admin/login", data={"csrf_token": token, "password": ADMIN_PASSWORD}).status_code == 429


def test_idle_timeout(client, ctx, monkeypatch):
    admin_login(client)
    later = time.time() + 61 * 60
    monkeypatch.setattr("rnv.web.admin.time.time", lambda: later)
    assert client.get("/admin/", follow_redirects=False).headers["location"] == "/admin/login"


def test_dashboard_and_lists(client, ctx):
    admin_login(client)
    make_service(ctx, status="pending")
    page = client.get("/admin/")
    assert page.status_code == 200 and "Setup" in page.text and "No Rejseplanen access ID" in page.text
    services = client.get("/admin/services?status=pending")
    assert "AAAA-BBBB-CCCC-DDDD" in services.text
    assert "AAAA-BBBB-CCCC-DDDD" in client.get("/admin/services?q=aaaabbbbccccdddd").text
    assert "AAAA-BBBB-CCCC-DDDD" not in client.get("/admin/services?q=nothing-matches").text
    for path in ("/admin/events", "/admin/emails", "/admin/security", "/admin/console", "/admin/settings"):
        assert client.get(path).status_code == 200, path


def test_service_actions(client, ctx, gotify):
    admin_login(client)
    svc = make_service(ctx, status="pending")
    url = f"/admin/services/{svc.id}"
    assert client.get(url).status_code == 200
    token = csrf(client, url)

    def act(action, **extra):
        return client.post(f"{url}/action", data={"csrf_token": token, "action": action, "notify_user": "1", **extra})

    act("activate")
    act("suspend", reason="Too many requests")
    with ctx.db.session() as db:
        current = db.get(Service, svc.id)
        assert current.status == "suspended" and current.status_reason == "Too many requests"
    act("test")
    assert gotify.sent and gotify.sent[0]["token"] == "AppToken123"
    act("regenerate")
    with ctx.db.session() as db:
        new_serial = db.get(Service, svc.id).serial
    assert new_serial != "AAAA-BBBB-CCCC-DDDD"
    act("cancel")
    act("delete")  # not confirmed
    with ctx.db.session() as db:
        assert db.get(Service, svc.id).status == "cancelled"
    act("delete", confirm="1")
    with ctx.db.session() as db:
        assert db.get(Service, svc.id) is None
        kinds = [(e.kind, e.subject) for e in db.scalars(select(OutboxEmail).order_by(OutboxEmail.id))]
    assert [k for k, _ in kinds] == ["status", "status", "serial_changed", "status", "status"]
    assert "is now active" in kinds[0][1] and "was suspended" in kinds[1][1] and "was deleted" in kinds[-1][1]


def test_dry_run(client, ctx, api):
    from .conftest import departure

    admin_login(client)
    svc = make_service(ctx)
    api.board = {"Departure": [departure("Re 4521", "07:10", "07:35", delay=8)]}
    url = f"/admin/services/{svc.id}"
    page = client.post(f"{url}/action", data={"csrf_token": csrf(client, url), "action": "check"})
    assert page.status_code == 200 and "Dry run" in page.text
    assert len(api.board_calls) == 1


def test_admin_edit_service(client, ctx):
    from .test_public import FORM

    admin_login(client)
    svc = make_service(ctx)
    url = f"/admin/services/{svc.id}"
    data = {**FORM, "gotify_token": "", "admin_note": "VIP", "csrf_token": csrf(client, url)}
    assert client.post(url, data=data, follow_redirects=False).status_code == 303
    with ctx.db.session() as db:
        current = db.get(Service, svc.id)
        assert current.email == "rider@example.com" and current.admin_note == "VIP"
        assert current.window_end == "08:30" and current.gotify_token == "AppToken123"


def test_settings_save_and_validation(client, ctx):
    admin_login(client)
    token = csrf(client, "/admin/settings")
    api_fields = {
        "csrf_token": token,
        "section": "api",
        "api_access_id": "MY-ACCESS-ID",
        "api_base_url": "https://www.rejseplan.dk/api/",
        "api_language": "en",
        "api_timeout_seconds": "20",
        "api_use_direction_filter": "1",
        "api_trip_max_pages": "3",
        "api_source": "rejseplanen",
        "api_fallback": "",
        "transitous_contact": "",
        "station_list_url": "https://www.rejseplanen.info/labs/GTFS.zip",
        "station_list_refresh_days": "7",
        "station_cache_days": "30",
    }
    response = client.post("/admin/settings", data=api_fields, follow_redirects=False)
    assert response.status_code == 303
    s = ctx.settings.load()
    assert s.api_access_id == "MY-ACCESS-ID" and s.api_language == "en" and s.api_timeout_seconds == 20
    assert s.api_demo_mode is False

    page = client.get("/admin/settings")
    assert "MY-ACCESS-ID" not in page.text  # secrets are never sent back

    client.post("/admin/settings", data={**api_fields, "api_access_id": "", "api_timeout_seconds": "25"})
    assert ctx.settings.load().api_access_id == "MY-ACCESS-ID"  # blank keeps the secret
    client.post("/admin/settings", data={**api_fields, "api_access_id": "", "api_access_id__clear": "1"})
    assert ctx.settings.load().api_access_id == ""

    bad = client.post("/admin/settings", data={**api_fields, "api_timeout_seconds": "1", "api_base_url": "ftp://x"})
    assert bad.status_code == 400 and "Must be at least 3." in bad.text and "http://" in bad.text


def test_settings_cross_field_validation(client, ctx):
    admin_login(client)
    data = {
        "csrf_token": csrf(client, "/admin/settings"),
        "section": "polling",
        "poller_enabled": "1",
        "poll_interval_seconds": "120",
        "api_monthly_limit": "1000",
        "api_reserve_calls": "1000",
        "auto_throttle": "1",
        "lookback_minutes": "120",
        "retention_days": "30",
    }
    response = client.post("/admin/settings", data=data)
    assert response.status_code == 400 and "lower than the monthly limit" in response.text


def test_test_buttons(client, ctx, gotify, api):
    admin_login(client)
    token = csrf(client, "/admin/settings")
    page = client.post("/admin/settings/test-email", data={"csrf_token": token, "to": "a@example.com"})
    assert "SMTP is not configured" in page.text
    data = {"csrf_token": token, "channel": "gotify", "server": "https://gotify.example.com", "recipient": "Tok12345"}
    page = client.post("/admin/settings/test-channel", data=data)
    assert "gotify test message sent." in page.text
    assert gotify.sent[0]["url"] == "https://gotify.example.com" and gotify.sent[0]["token"] == "Tok12345"
    page = client.post("/admin/settings/test-api", data={"csrf_token": token})
    assert "The API answered: 2 stations" in page.text


def test_password_change_logs_out_other_sessions(app, client, ctx):
    secret = admin_login(client)
    with TestClient(app) as other:
        admin_login(other, secret)
        token = csrf(client, "/admin/security")
        response = client.post(
            "/admin/security/password",
            data={"csrf_token": token, "current": ADMIN_PASSWORD, "new": "a much longer password", "confirm": "a much longer password"},
        )
        assert "Password changed" in response.text
        assert client.get("/admin/").status_code == 200  # this session stays
        assert other.get("/admin/", follow_redirects=False).status_code == 303


def test_totp_reset(client, ctx):
    secret = admin_login(client)
    token = csrf(client, "/admin/security")
    code = pyotp.TOTP(secret).at(time.time() + 30)
    response = client.post("/admin/security/totp-reset", data={"csrf_token": token, "current": ADMIN_PASSWORD, "code": code}, follow_redirects=False)
    assert response.headers["location"] == "/admin/login"
    with ctx.db.session() as db:
        assert db.get(AdminAccount, 1).totp_secret is None


def test_poller_toggle_and_console(client, ctx, api):
    admin_login(client)
    token = csrf(client, "/admin/")
    client.post("/admin/poller/toggle", data={"csrf_token": token})
    assert ctx.settings.load().poller_enabled is False
    page = client.post("/admin/console", data={"csrf_token": token, "action": "stations", "q": "Roskilde"})
    assert "8600617" in page.text
    page = client.post(
        "/admin/console",
        data={"csrf_token": token, "action": "route", "origin_id": "8600617", "dest_id": "8600626", "date": "2026-11-02",
              "time": "07:00", "duration": "60", "mode": "direct", "max_changes": "0", "products": ["4"]},
    )
    assert page.status_code == 200 and "Parsed journeys (0)" in page.text
    assert api.board_calls[-1][4] == 4


def test_initial_password_file(tmp_path):
    from rnv.app import create_app
    from rnv.config import BootConfig

    boot = BootConfig(tmp_path, None, "127.0.0.1", 8000, "info", False, "127.0.0.1")
    application = create_app(boot, start_background=False, environ={"RNV_API_DEMO_MODE": "true"})
    password = (tmp_path / "initial-admin-password.txt").read_text().strip()
    assert len(password) >= 20 and (tmp_path / "initial-admin-password.txt").stat().st_mode & 0o777 == 0o600
    assert application.state.ctx.settings.load().api_demo_mode is True  # seeded from the environment
    with TestClient(application) as client:
        token = csrf(client, "/admin/login")
        response = client.post("/admin/login", data={"csrf_token": token, "password": password}, follow_redirects=False)
        assert response.headers["location"] == "/admin/enroll"
    assert re.match(r"^[\w-]+$", password)


def test_untrusted_proxy_hint(app, client, ctx):
    admin_login(client)
    # A client on the internet sending the header itself must not be suggested as a proxy to trust.
    TestClient(app, client=("93.184.216.34", 4000)).get("/api/stations?q=Ro", headers={"X-Forwarded-For": "1.2.3.4"})
    assert ctx.untrusted_proxy == ""
    # A reverse proxy on the Docker network that is not trusted yet
    TestClient(app, client=("172.18.0.3", 4000)).get("/api/stations?q=Ro", headers={"X-Forwarded-For": "203.0.113.7"})
    assert ctx.untrusted_proxy == "172.18.0.3"
    assert "FORWARDED_ALLOW_IPS=172.18.0.3" in client.get("/admin/").text


def test_wrong_totp_code_alerts_admin(app, client, ctx):
    ctx.settings.update({"admin_email": "admin@example.com"})
    secret = admin_login(client)
    with TestClient(app) as other:
        token = csrf(other, "/admin/login")
        other.post("/admin/login", data={"csrf_token": token, "password": ADMIN_PASSWORD})
        other.post("/admin/totp", data={"csrf_token": token, "code": "000000"})
        other.post("/admin/totp", data={"csrf_token": token, "code": "000001"})
    with ctx.db.session() as db:
        alerts = list(db.scalars(select(OutboxEmail).where(OutboxEmail.kind == "admin_alert")))
    assert len(alerts) == 1 and "wrong authenticator code" in alerts[0].body
    assert secret


def test_email_retry(client, ctx):
    admin_login(client)
    with ctx.db.session() as db:
        db.add(OutboxEmail(kind="test", to_addr="a@example.com", subject="S", body="B", status="failed", attempts=5))
    page = client.post("/admin/emails/retry", data={"csrf_token": csrf(client, "/admin/emails")})
    assert "1 email(s) queued again." in page.text
    with ctx.db.session() as db:
        email = db.scalar(select(OutboxEmail))
        assert email.status == "pending" and email.attempts == 0


def test_short_admin_password_from_the_environment_is_ignored(tmp_path, caplog):
    from rnv.app import create_app
    from rnv.config import BootConfig

    create_app(BootConfig(tmp_path, "short", "127.0.0.1", 8000, "info", False, "127.0.0.1"), start_background=False, environ={})
    assert "fewer than 12 characters" in caplog.text
    assert len((tmp_path / "initial-admin-password.txt").read_text().strip()) >= 20


def test_known_browsers_are_not_locked_out(app, client, ctx):
    admin_login(client)  # this browser gets a device cookie
    for _ in range(200):
        ctx.limiter.hit("admin-login:all", 200, 3600)  # somebody has filled the global limit
    with TestClient(app) as stranger:
        token = csrf(stranger, "/admin/login")
        assert stranger.post("/admin/login", data={"csrf_token": token, "password": ADMIN_PASSWORD}).status_code == 429
    client.post("/admin/logout", data={"csrf_token": csrf(client, "/admin/")})
    token = csrf(client, "/admin/login")
    response = client.post("/admin/login", data={"csrf_token": token, "password": ADMIN_PASSWORD}, follow_redirects=False)
    assert response.headers["location"] == "/admin/totp"


def test_log_out_everywhere_forgets_known_browsers(client, ctx):
    admin_login(client)
    with ctx.db.session() as db:
        assert len(ctx.settings.get_state(db, "admin_devices")) == 1
    client.post("/admin/security/logout-all", data={"csrf_token": csrf(client, "/admin/security")})
    with ctx.db.session() as db:
        assert ctx.settings.get_state(db, "admin_devices") == []


def test_admin_sessions_have_a_maximum_length(client, ctx, monkeypatch):
    ctx.settings.update({"admin_session_minutes": 1440, "admin_session_max_hours": 2})
    admin_login(client)
    start = time.time()
    for hours in (1, 1.9):
        monkeypatch.setattr("rnv.web.admin.time.time", lambda: start + hours * 3600)
        assert client.get("/admin/", follow_redirects=False).status_code == 200  # active, never idle
    monkeypatch.setattr("rnv.web.admin.time.time", lambda: start + 2.1 * 3600)
    assert client.get("/admin/", follow_redirects=False).headers["location"] == "/admin/login"


def test_station_list_button_and_dashboard_hint(client, ctx):
    admin_login(client)
    assert "station list has not been imported yet" in client.get("/admin/").text
    ctx.stations.transport = gtfs_transport()
    page = client.post("/admin/settings/update-stations", data={"csrf_token": csrf(client, "/admin/settings")})
    assert "Station list updated: 5 stations." in page.text and "<strong>5 stations</strong>" in page.text
    assert "station list has not been imported yet" not in client.get("/admin/").text


def test_registration_limits_are_validated_and_applied_to_services(client, ctx):
    admin_login(client)
    make_service(ctx, lead_minutes=200, delay_threshold=30)
    data = {
        "csrf_token": csrf(client, "/admin/settings"),
        "section": "registration",
        "registration_enabled": "1",
        "require_email_confirmation": "1",
        "max_services_per_email": "5",
        "max_services": "500",
        "unverified_expiry_hours": "48",
        "default_lead_minutes": "60",
        "max_lead_minutes": "120",
        "max_window_minutes": "240",
        "min_delay_threshold": "10",
        "max_delay_threshold": "20",
        "default_delay_threshold": "10",
        "min_renotify_step_minutes": "8",
        "renotify_step_minutes": "10",
    }
    assert client.post("/admin/settings", data={**data, "max_lead_minutes": "361"}).status_code == 400
    assert client.post("/admin/settings", data={**data, "min_delay_threshold": "4"}).status_code == 400
    bad = client.post("/admin/settings", data={**data, "default_delay_threshold": "25"})
    assert bad.status_code == 400 and "between the min and max" in bad.text
    bad = client.post("/admin/settings", data={**data, "renotify_step_minutes": "7"})
    assert bad.status_code == 400 and "smaller than the min delay update step" in bad.text
    page = client.post("/admin/settings", data=data)
    assert page.status_code == 200 and "1 existing service(s) were adjusted" in page.text
    with ctx.db.session() as db:
        svc = db.scalar(select(Service))
    assert (svc.lead_minutes, svc.delay_threshold, svc.delay_step) == (120, 20, 8)
