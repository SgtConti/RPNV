from __future__ import annotations

import re
from xml.etree import ElementTree

from fastapi.testclient import TestClient
from sqlalchemy import select

from rnv.models import Event, OutboxEmail, Service

from .conftest import csrf, make_service

FORM = {
    "label": "Morning commute",
    "email": "Rider@Example.com",
    "origin_name": "Roskilde St.",
    "origin_id": "8600617",
    "dest_name": "København H",
    "dest_id": "8600626",
    "mode": "direct",
    "products": ["1", "2", "4", "8", "16"],
    "days": ["0", "1", "2", "3", "4"],
    "window_start": "07:00",
    "window_end": "08:30",
    "lead_minutes": "60",
    "delay_threshold": "5",
    "delay_basis": "either",
    "notify_cancellations": "1",
    "notify_delays": "1",
    "notify_recovery": "1",
    "channel": "gotify",
    "gotify_server": "custom",
    "gotify_url": "https://gotify.example.com/",
    "gotify_token": "AbCdEf123456789",
}


def create(client, **changes):
    data = {**FORM, **changes, "csrf_token": csrf(client, "/new")}
    return client.post("/new", data=data, follow_redirects=False)


def outbox(ctx, kind=None):
    with ctx.db.session() as db:
        statement = select(OutboxEmail).order_by(OutboxEmail.id)
        if kind:
            statement = statement.where(OutboxEmail.kind == kind)
        return list(db.scalars(statement))


def the_service(ctx) -> Service:
    with ctx.db.session() as db:
        return db.scalar(select(Service))


def test_pages_render(client):
    for path in ("/", "/new", "/forgot", "/robots.txt", "/healthz"):
        assert client.get(path).status_code == 200, path
    assert client.get("/does-not-exist").status_code == 404
    assert client.get("/manage", follow_redirects=False).headers["location"] == "/#manage"


def test_security_headers_and_cookies(client, ctx):
    from rnv.models import WebSession

    response = client.get("/new")
    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    cookie = response.headers["set-cookie"]
    assert cookie.startswith("rnv_csrf=") and "HttpOnly" in cookie and "samesite=lax" in cookie.lower()
    client.get("/")
    with ctx.db.session() as db:
        assert db.scalar(select(WebSession)) is None  # anonymous visitors cost no session rows


def test_create_confirm_and_manage(client, ctx):
    response = create(client)
    assert response.status_code == 303 and response.headers["location"] == "/created"
    svc = the_service(ctx)
    assert svc.status == "unverified"
    assert re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{4}(-[0-9A-HJKMNP-TV-Z]{4}){3}", svc.serial)
    assert svc.email == "rider@example.com" and svc.gotify_url == "https://gotify.example.com"
    assert svc.days == 0b0011111 and svc.products == 31

    page = client.get("/created")
    assert svc.serial in page.text and "confirmation code" in page.text

    [email] = outbox(ctx, "created")
    assert email.to_addr == "rider@example.com" and svc.serial in email.body
    code = re.search(r"Confirmation code: (\S+)", email.body).group(1)

    response = client.post("/manage/confirm", data={"csrf_token": csrf(client, "/manage"), "code": code.lower()}, follow_redirects=False)
    assert response.headers["location"] == "/manage"
    assert the_service(ctx).status == "active"
    assert "monitoring is active" in client.get("/manage").text


def test_confirmation_link_flow(client, ctx):
    create(client)
    code = re.search(r"Confirmation code: (\S+)", outbox(ctx, "created")[0].body).group(1)
    page = client.get(f"/confirm/{code}")
    assert page.status_code == 200 and "Confirm your email address" in page.text
    client.post("/confirm", data={"csrf_token": csrf(client, f"/confirm/{code}"), "code": code})
    assert the_service(ctx).status == "active"
    assert client.get("/confirm/AAAAA-BBBBB").status_code == 404


def test_create_without_confirmation_or_with_approval(client, ctx):
    ctx.settings.update({"require_email_confirmation": False, "require_admin_approval": True})
    create(client)
    assert the_service(ctx).status == "pending"
    assert "review" in outbox(ctx, "created")[0].body


def test_create_resolves_station_names_without_ids(client, ctx, api):
    response = create(client, origin_id="", dest_id="", origin_name="roskilde st.", dest_name="København H")
    assert response.status_code == 303
    svc = the_service(ctx)
    assert (svc.origin_id, svc.origin_name, svc.dest_id) == ("8600617", "Roskilde St.", "8600626")


def test_create_validation_errors(client, ctx):
    response = create(
        client,
        email="not-an-email",
        window_start="08:00",
        window_end="08:00",
        gotify_token="",
        days=[],
        dest_id="8600617",
        dest_name="Roskilde St.",
    )
    assert response.status_code == 400
    for message in (
        "Enter a valid email address.",
        "The start and end time must differ.",
        "Enter the application token",
        "Choose at least one weekday.",
        "The destination must differ",
    ):
        assert message in response.text
    assert the_service(ctx) is None


def test_create_rejects_private_gotify_server(client, ctx):
    response = create(client, gotify_url="http://127.0.0.1:8080")
    assert response.status_code == 400 and "private or local network" in response.text
    ctx.settings.update({"allow_private_addresses": True})
    assert create(client, gotify_url="http://127.0.0.1:8080").status_code == 303


def test_discord_channel(client, ctx):
    webhook = "https://discord.com/api/webhooks/123456789012/" + "x" * 68
    response = create(client, channel="discord", discord_webhook="https://example.com/hook")
    assert response.status_code == 400 and "does not look like a Discord webhook" in response.text
    assert create(client, channel="discord", discord_webhook=webhook).status_code == 303
    svc = the_service(ctx)
    assert svc.channel == "discord" and svc.discord_webhook == webhook
    assert svc.gotify_url == "" and svc.gotify_token == ""  # unused channel credentials are not stored


def test_discord_webhook_kept_when_editing(client, ctx):
    webhook = "https://discord.com/api/webhooks/123456789012/" + "x" * 68
    make_service(ctx, serial="7K3M-9QXT-H2PD-W4RC", channel="discord", discord_webhook=webhook, gotify_url="", gotify_token="")
    client.get("/m/7K3M-9QXT-H2PD-W4RC")
    page = client.get("/manage")
    assert page.status_code == 200 and webhook not in page.text and "…xxxx" in page.text
    data = {**FORM, "email": "user@example.com", "channel": "discord", "discord_webhook": "", "csrf_token": csrf(client, "/manage")}
    assert client.post("/manage", data=data, follow_redirects=False).status_code == 303
    assert the_service(ctx).discord_webhook == webhook


def test_default_gotify_server(client, ctx):
    ctx.settings.update({"gotify_default_url": "http://gotify:80", "gotify_allow_custom_server": False})
    assert create(client, gotify_server="", gotify_url="").status_code == 303
    svc = the_service(ctx)
    assert svc.gotify_use_default and svc.gotify_url == ""


def test_window_length_limit(client, ctx):
    ctx.settings.update({"max_window_minutes": 60})
    response = create(client, window_start="07:00", window_end="08:30")
    assert response.status_code == 400 and "at most 60 minutes" in response.text


def test_limits_per_email(client, ctx):
    ctx.settings.update({"max_services_per_email": 1})
    assert create(client).status_code == 303
    response = create(client)
    assert response.status_code == 400 and "already has 1 services" in response.text


def test_honeypot_and_registration_switch(client, ctx):
    assert create(client, website="http://spam.example").status_code == 400
    ctx.settings.update({"registration_enabled": False})
    assert "Registration is closed" in client.get("/new").text
    response = client.post("/new", data={**FORM, "csrf_token": csrf(client, "/")})
    assert "Registration is closed" in response.text and the_service(ctx) is None


def test_csrf_is_required(client):
    assert client.post("/lookup", data={"serial": "AAAA-BBBB-CCCC-DDDD"}).status_code == 403
    client.get("/")
    assert client.post("/lookup", data={"serial": "x", "csrf_token": "wrong"}).status_code == 403


def test_lookup_normalizes_and_rate_limits(client, ctx):
    make_service(ctx, serial="7K3M-9QXT-H2PD-W4RC")
    token = csrf(client)
    response = client.post("/lookup", data={"csrf_token": token, "serial": " 7k3m 9qxt h2pd w4rc "}, follow_redirects=False)
    assert response.headers["location"] == "/manage"
    assert "7K3M-9QXT-H2PD-W4RC" in client.get("/manage").text

    for _ in range(9):
        client.post("/lookup", data={"csrf_token": token, "serial": "0000-0000-0000-0000"})
    assert client.post("/lookup", data={"csrf_token": token, "serial": "0000-0000-0000-0000"}).status_code == 429


def test_manage_link_and_edit(client, ctx):
    make_service(ctx, serial="7K3M-9QXT-H2PD-W4RC")
    client.get("/m/7K3M-9QXT-H2PD-W4RC")
    page = client.get("/manage")
    assert page.status_code == 200 and "Roskilde St. → København H" in page.text
    data = {
        **FORM,
        "email": "user@example.com",
        "window_start": "06:30",
        "gotify_token": "",
        "csrf_token": csrf(client, "/manage"),
    }
    response = client.post("/manage", data=data, follow_redirects=False)
    assert response.status_code == 303
    svc = the_service(ctx)
    assert svc.window_start == "06:30" and svc.gotify_token == "AppToken123"  # token kept
    assert svc.label == "Morning commute"
    [email] = outbox(ctx, "updated")
    assert "time window" in email.body


def test_email_change_needs_confirmation(client, ctx):
    make_service(ctx, serial="7K3M-9QXT-H2PD-W4RC")
    client.get("/m/7K3M-9QXT-H2PD-W4RC")
    data = {**FORM, "email": "new@example.com", "gotify_token": "", "csrf_token": csrf(client, "/manage")}
    client.post("/manage", data=data)
    svc = the_service(ctx)
    assert svc.email == "user@example.com" and svc.pending_email == "new@example.com"
    [email] = outbox(ctx, "confirm_email")
    assert email.to_addr == "new@example.com"
    code = re.search(r"Confirmation code: (\S+)", email.body).group(1)
    client.post("/manage/confirm", data={"csrf_token": csrf(client, "/manage"), "code": code})
    svc = the_service(ctx)
    assert svc.email == "new@example.com" and svc.pending_email is None and svc.status == "active"


def test_pause_until_a_day(client, ctx, api):
    from datetime import timedelta

    from rnv.timeutil import local_now

    make_service(ctx, serial="7K3M-9QXT-H2PD-W4RC")
    client.get("/m/7K3M-9QXT-H2PD-W4RC")
    token = csrf(client, "/manage")
    today = local_now(ctx.settings.load().timezone).date()
    for bad in (today.isoformat(), (today + timedelta(days=400)).isoformat(), "next week"):
        page = client.post("/manage/pause", data={"csrf_token": token, "resume_on": bad})
        assert "Choose a day after today and within a year." in page.text and the_service(ctx).status == "active", bad
    resume_on = today + timedelta(days=10)
    page = client.post("/manage/pause", data={"csrf_token": token, "resume_on": resume_on.isoformat()})
    assert f"It starts again on {resume_on:%d.%m.%Y}." in page.text
    assert f"{resume_on:%d.%m.%Y} – alerts start again that day" in page.text
    svc = the_service(ctx)
    assert (svc.status, svc.resume_on) == ("paused", resume_on)

    client.post("/manage/resume", data={"csrf_token": token})
    assert (the_service(ctx).status, the_service(ctx).resume_on) == ("active", None)
    client.post("/manage/pause", data={"csrf_token": token})  # without a day: until resumed
    assert (the_service(ctx).status, the_service(ctx).resume_on) == ("paused", None)


def test_pause_resume_test_and_delete(client, ctx, gotify):
    make_service(ctx, serial="7K3M-9QXT-H2PD-W4RC")
    client.get("/m/7K3M-9QXT-H2PD-W4RC")
    token = csrf(client, "/manage")
    client.post("/manage/pause", data={"csrf_token": token})
    assert the_service(ctx).status == "paused"
    client.post("/manage/resume", data={"csrf_token": token})
    assert the_service(ctx).status == "active"

    client.post("/manage/test", data={"csrf_token": token})
    assert gotify.sent[0]["token"] == "AppToken123" and "test notification" in gotify.sent[0]["message"].title

    gotify.error = "The Gotify server rejected the application token."
    page = client.post("/manage/test", data={"csrf_token": token})
    assert "rejected the application token" in page.text

    client.post("/manage/delete", data={"csrf_token": token})  # without confirmation tick
    assert the_service(ctx) is not None
    response = client.post("/manage/delete", data={"csrf_token": token, "confirm": "1"}, follow_redirects=False)
    assert response.headers["location"] == "/"
    assert the_service(ctx) is None
    [email] = outbox(ctx, "status")
    assert "was deleted" in email.subject
    with ctx.db.session() as db:
        assert db.scalar(select(Event).where(Event.message.like("Deleted by the owner%"))).serial == "7K3M-9QXT-H2PD-W4RC"
    assert client.get("/manage", follow_redirects=False).status_code == 303


def test_forgot_serial(client, ctx):
    make_service(ctx, serial="7K3M-9QXT-H2PD-W4RC")
    for address in ("user@example.com", "nobody@example.com"):
        response = client.post("/forgot", data={"csrf_token": csrf(client, "/forgot"), "email": address})
        assert "we have emailed" in response.text  # same answer either way
    [email] = outbox(ctx, "forgot")
    assert email.to_addr == "user@example.com" and "7K3M-9QXT-H2PD-W4RC" in email.body


def test_station_api_is_cached(client, api):
    first = client.get("/api/stations?q=køben").json()
    second = client.get("/api/stations?q=KØBEN").json()
    assert first == second
    assert [r["name"] for r in first["results"]] == ["København H", "København Syd St."]
    assert len([c for c in api.calls if c[0] == "stations"]) == 1
    assert client.get("/api/stations?q=k").json() == {"results": []}


def test_station_api_error(client, api):
    from rnv.rejseplan import RejseplanError

    api.error = RejseplanError("boom")
    response = client.get("/api/stations?q=Odense")
    assert response.status_code == 502 and response.json()["results"] == []


def test_live_status_on_manage_page(client, ctx, api):
    from datetime import datetime, timedelta

    from rnv.timeutil import local_now

    from .conftest import departure

    now = local_now("Europe/Copenhagen")
    start = (now + timedelta(minutes=30)).replace(second=0, microsecond=0)
    if start.date() != now.date() or start.hour >= 23:
        return  # too close to midnight for a same-day window
    window_start, window_end = start.strftime("%H:%M"), (start + timedelta(minutes=30)).strftime("%H:%M")
    make_service(ctx, serial="7K3M-9QXT-H2PD-W4RC", window_start=window_start, window_end=window_end)
    ctx.settings.update({"api_access_id": "test"})
    dep = start + timedelta(minutes=5)
    api.board = {"Departure": [departure("Re 4521", dep.strftime("%H:%M"), (dep + timedelta(minutes=25)).strftime("%H:%M"), day=f"{dep:%Y-%m-%d}", delay=9)]}
    ctx.poller.tick(force=True)
    client.get("/m/7K3M-9QXT-H2PD-W4RC")
    page = client.get("/manage").text
    assert "Re 4521" in page and "+9 min" in page
    assert isinstance(datetime.now(), datetime)


def test_session_id_rotates_when_a_service_is_unlocked(client, ctx):
    make_service(ctx, serial="7K3M-9QXT-H2PD-W4RC")
    make_service(ctx, serial="ZZZZ-ZZZZ-ZZZZ-ZZZZ", email="other@example.com")
    token = csrf(client)
    assert client.cookies.get("rnv_session") is None
    client.post("/lookup", data={"csrf_token": token, "serial": "7K3M-9QXT-H2PD-W4RC"})
    first = client.cookies.get("rnv_session")
    client.post("/lookup", data={"csrf_token": token, "serial": "ZZZZ-ZZZZ-ZZZZ-ZZZZ"})
    second = client.cookies.get("rnv_session")
    assert first and second and first != second
    assert "ZZZZ-ZZZZ-ZZZZ-ZZZZ" in client.get("/manage").text


def test_station_search_has_its_own_budget(client, ctx, api):
    from rnv.models import ApiUsage
    from rnv.timeutil import local_now

    ctx.settings.update({"api_reserve_calls": 10})
    with ctx.db.session() as db:
        db.add(ApiUsage(day=local_now("Europe/Copenhagen").date(), calls=40, other=10))
    response = client.get("/api/stations?q=Roskilde")
    assert response.status_code == 503 and "not available" in response.json()["error"]
    # polling still has budget: 30 polling calls of 49,990
    with ctx.db.session() as db:
        assert ctx.usage.month(db) == (30, 10)


def test_resend_confirmation(client, ctx):
    create(client)
    token = csrf(client, "/manage")
    client.post("/manage/resend", data={"csrf_token": token})
    codes = [re.search(r"Confirmation code: (\S+)", e.body).group(1) for e in outbox(ctx, "created")]
    assert len(codes) == 2 and codes[0] != codes[1]
    # only the newest code is valid
    client.post("/manage/confirm", data={"csrf_token": token, "code": codes[0]})
    assert the_service(ctx).status == "unverified"
    client.post("/manage/confirm", data={"csrf_token": token, "code": codes[1]})
    assert the_service(ctx).status == "active"


def test_header_assets_flags_and_theme_toggle(client):
    from rnv.web.common import asset_version

    page = client.get("/").text
    assert f"/static/style.css?v={asset_version()}" in page and f"/static/app.js?v={asset_version()}" in page
    assert '<img src="/static/flags/da.svg' in page and 'alt="English"' in page
    assert client.get("/static/flags/da.svg").status_code == 200 and client.get("/static/flags/en.svg").status_code == 200
    assert 'href="/set-theme/dark?' in page  # "auto" without JavaScript: offer dark
    client.get("/set-theme/dark?next=/")
    page = client.get("/").text
    assert 'data-theme="dark"' in page and 'href="/set-theme/light?' in page


# --- protection against misuse


def enable_smtp(ctx):
    ctx.settings.update({"smtp_host": "smtp.example.com", "smtp_from_address": "rnv@example.com"})


def test_unconfirmed_services_send_nothing_but_the_confirmation(client, ctx):
    """Anybody can enter somebody else's address: until it is confirmed, only the confirmation goes there."""
    enable_smtp(ctx)
    create(client, email="victim@example.org", channel="email")
    token = csrf(client, "/manage")
    for start in ("06:00", "06:10", "06:20"):
        data = {**FORM, "email": "victim@example.org", "channel": "email", "window_start": start, "csrf_token": token}
        assert client.post("/manage", data=data, follow_redirects=False).status_code == 303
    assert the_service(ctx).window_start == "06:20"
    assert "cannot be sent" in client.post("/manage/test", data={"csrf_token": token}).text
    client.post("/manage/delete", data={"csrf_token": token, "confirm": "1"})
    assert [email.kind for email in outbox(ctx)] == ["created"]


def test_station_names_come_from_search_results(client, ctx):
    client.get("/api/stations?q=Roskilde")  # what the autocomplete does; the results are cached
    response = create(client, origin_name="roskilde  st")  # Roskilde's id, the name in another spelling
    assert response.status_code == 303 and the_service(ctx).origin_name == "Roskilde St."
    for station_id, name in (("8600617", "Call +45 12345678 for your refund"), ("9999999", "Free money at evil.example")):
        page = create(client, origin_id=station_id, origin_name=name)
        assert page.status_code == 400 and "Pick the station from the suggestions." in page.text


def test_typed_station_wins_over_a_stale_hidden_id(client, ctx):
    """Without JavaScript the hidden id still holds the old station when another name is typed."""
    make_service(ctx, serial="7K3M-9QXT-H2PD-W4RC")
    client.get("/m/7K3M-9QXT-H2PD-W4RC")
    data = {**FORM, "email": "user@example.com", "dest_name": "København Syd St.", "dest_id": "8600626",
            "gotify_token": "", "csrf_token": csrf(client, "/manage")}
    client.post("/manage", data=data)
    svc = the_service(ctx)
    assert (svc.dest_id, svc.dest_name) == ("8600742", "København Syd St.")


def test_manage_saves_are_rate_limited(client, ctx):
    make_service(ctx, serial="7K3M-9QXT-H2PD-W4RC")
    client.get("/m/7K3M-9QXT-H2PD-W4RC")
    data = {**FORM, "email": "user@example.com", "gotify_token": "", "csrf_token": csrf(client, "/manage")}
    codes = [client.post("/manage", data=data, follow_redirects=False).status_code for _ in range(21)]
    assert codes == [303] * 20 + [429]


def test_test_notifications_need_a_confirmed_unblocked_service(client, ctx, gotify):
    make_service(ctx, serial="7K3M-9QXT-H2PD-W4RC", status="suspended")
    client.get("/m/7K3M-9QXT-H2PD-W4RC")
    page = client.post("/manage/test", data={"csrf_token": csrf(client, "/manage")})
    assert "cannot be sent" in page.text and "Send test notification" not in page.text and gotify.sent == []

    enable_smtp(ctx)
    make_service(ctx, serial="EEEE-EEEE-EEEE-EEEE", status="paused", channel="email", gotify_url="", gotify_token="")
    client.get("/m/EEEE-EEEE-EEEE-EEEE")
    client.post("/manage/test", data={"csrf_token": csrf(client, "/manage")})
    [email] = outbox(ctx)
    assert email.kind == "test"  # counts towards the daily limit per address


def test_saved_gotify_token_is_not_sent_to_a_new_server(client, ctx):
    make_service(ctx, serial="7K3M-9QXT-H2PD-W4RC", gotify_token="OwnersSecretToken")
    client.get("/m/7K3M-9QXT-H2PD-W4RC")
    token = csrf(client, "/manage")
    data = {**FORM, "email": "user@example.com", "gotify_url": "https://93.184.216.35", "gotify_token": "", "csrf_token": token}
    page = client.post("/manage", data=data)
    assert page.status_code == 400 and "only sent to the server it was entered for" in page.text
    assert the_service(ctx).gotify_url == "https://gotify.example.com"
    client.post("/manage", data={**data, "gotify_token": "NewToken12345"})
    svc = the_service(ctx)
    assert (svc.gotify_url, svc.gotify_token) == ("https://93.184.216.35", "NewToken12345")


def test_saved_ntfy_token_is_dropped_when_the_server_changes(client, ctx):
    make_service(
        ctx, serial="7K3M-9QXT-H2PD-W4RC", channel="ntfy", gotify_url="", gotify_token="", ntfy_use_default=False,
        ntfy_url="https://93.184.216.36", ntfy_topic="rnv-abcdef123456", ntfy_token="tk_secret12345",
    )
    client.get("/m/7K3M-9QXT-H2PD-W4RC")
    data = {**FORM, "email": "user@example.com", "channel": "ntfy", "ntfy_server": "custom", "ntfy_topic": "rnv-abcdef123456",
            "ntfy_token": "", "csrf_token": csrf(client, "/manage")}
    client.post("/manage", data={**data, "ntfy_url": "https://93.184.216.36/"})
    assert the_service(ctx).ntfy_token == "tk_secret12345"  # same server: kept
    client.post("/manage", data={**data, "ntfy_url": "https://93.184.216.37"})
    svc = the_service(ctx)
    assert svc.ntfy_url == "https://93.184.216.37" and svc.ntfy_token == ""


def test_owner_can_replace_the_serial(app, client, ctx):
    make_service(ctx, serial="7K3M-9QXT-H2PD-W4RC")
    other = TestClient(app)
    other.get("/m/7K3M-9QXT-H2PD-W4RC")
    client.get("/m/7K3M-9QXT-H2PD-W4RC")
    token = csrf(client, "/manage")
    page = client.post("/manage/serial", data={"csrf_token": token})
    svc = the_service(ctx)
    assert svc.serial != "7K3M-9QXT-H2PD-W4RC" and f"new serial number: {svc.serial}" in page.text
    [email] = outbox(ctx, "serial_changed")
    assert svc.serial in email.body and "as requested" in email.body
    assert other.get("/manage", follow_redirects=False).status_code == 303  # other browsers lose access
    assert client.get("/m/7K3M-9QXT-H2PD-W4RC", follow_redirects=False).headers["location"] == "/#manage"
    assert client.get("/manage").status_code == 200  # this one keeps it
    client.post("/manage/serial", data={"csrf_token": token})
    client.post("/manage/serial", data={"csrf_token": token})
    assert client.post("/manage/serial", data={"csrf_token": token}).status_code == 429


def test_unconfirmed_service_cannot_replace_its_serial(client, ctx):
    create(client)
    assert client.post("/manage/serial", data={"csrf_token": csrf(client, "/manage")}).status_code == 400


def test_confirming_a_new_address_also_confirms_the_service(client, ctx):
    create(client)
    token = csrf(client, "/manage")
    client.post("/manage", data={**FORM, "email": "fixed@example.com", "gotify_token": "", "csrf_token": token})
    [email] = outbox(ctx, "confirm_email")
    code = re.search(r"Confirmation code: (\S+)", email.body).group(1)
    page = client.post("/manage/confirm", data={"csrf_token": token, "code": code})
    svc = the_service(ctx)
    assert (svc.email, svc.pending_email, svc.status) == ("fixed@example.com", None, "active")
    assert "monitoring is active" in page.text


def test_forms_are_small_and_uploads_are_refused(client, monkeypatch):
    import starlette.formparsers

    def no_temp_files(*args, **kwargs):
        raise AssertionError("an upload was written to a temporary file")

    monkeypatch.setattr(starlette.formparsers, "SpooledTemporaryFile", no_temp_files)
    token = csrf(client)
    upload = client.post("/lookup", data={"csrf_token": token}, files={"blob": ("x.bin", b"0" * 4096)})
    assert upload.status_code == 413
    body = b"csrf_token=" + token.encode() + b"&serial=" + b"x" * (300 * 1024)
    large = client.post("/lookup", content=body, headers={"content-type": "application/x-www-form-urlencoded"})
    assert large.status_code == 413
    field = client.post("/lookup", data={"csrf_token": token, "serial": "x" * (70 * 1024)})
    assert field.status_code == 400


def test_requests_from_other_sites_are_refused(client, ctx):
    make_service(ctx, serial="7K3M-9QXT-H2PD-W4RC")
    data = {"csrf_token": csrf(client), "serial": "7K3M-9QXT-H2PD-W4RC"}
    for site in ("cross-site", "same-site"):  # same-site: a sibling subdomain, which could also set cookies
        assert client.post("/lookup", data=data, headers={"Sec-Fetch-Site": site}).status_code == 403
    response = client.post("/lookup", data=data, headers={"Sec-Fetch-Site": "same-origin"}, follow_redirects=False)
    assert response.headers["location"] == "/manage"
    assert client.get("/api/stations?q=Roskilde", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get("/api/stations?q=Roskilde", headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200


def test_https_uses_host_prefixed_cookies_and_hsts(app):
    with TestClient(app, base_url="https://testserver") as secure:
        page = secure.get("/new")
        assert page.headers["strict-transport-security"] == "max-age=31536000"
        cookie = page.headers["set-cookie"]
        assert cookie.startswith("__Host-rnv_csrf=") and "secure" in cookie.lower() and "Path=/" in cookie
        response = secure.post("/lookup", data={"csrf_token": csrf(secure), "serial": "x"}, follow_redirects=False)
        assert response.status_code == 303
    with TestClient(app) as plain:
        assert "strict-transport-security" not in plain.get("/").headers


def test_station_api_fallback_is_capped_per_hour(client, ctx, api):
    ctx.settings.update({"api_reserve_calls": 200})  # 5 % per hour = 10 searches with the API
    codes = [client.get(f"/api/stations?q=Station {n}").status_code for n in range(11)]
    assert codes == [200] * 10 + [503]
    assert client.get("/api/stations?q=Station 3").status_code == 200  # cached answers still work


def test_healthz_reports_a_stalled_poller(client, ctx):
    from datetime import timedelta

    from rnv.timeutil import utcnow

    assert client.get("/healthz").json() == {"status": "ok"}
    ctx.poller.status.running, ctx.poller.status.heartbeat = True, utcnow() - timedelta(minutes=20)
    response = client.get("/healthz")
    assert response.status_code == 503 and response.json()["poller"] == "stalled"
    ctx.poller.status.heartbeat = utcnow()
    assert client.get("/healthz").status_code == 200
    ctx.poller.status.running = False


def test_robots_hide_secret_links(client):
    robots = client.get("/robots.txt").text
    assert all(path in robots for path in ("/m/", "/confirm/", "/privacy/verify/", "/admin"))


def test_search_engines_see_only_the_public_pages(client, ctx):
    client.cookies.clear()  # crawlers send no language cookie
    assert 'content="noindex"' in client.get("/").text  # no public address yet
    assert client.get("/sitemap.xml").status_code == 404 and "Sitemap:" not in client.get("/robots.txt").text

    ctx.settings.update({"public_base_url": "https://rpnv.example"})
    assert "Sitemap: https://rpnv.example/sitemap.xml" in client.get("/robots.txt").text
    response = client.get("/sitemap.xml")
    assert response.headers["content-type"].startswith("application/xml")
    ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    urls = [loc.text for loc in ElementTree.fromstring(response.content).iter(f"{ns}loc")]
    assert urls == [f"https://rpnv.example{path}{query}" for path in ("/", "/new", "/privacy") for query in ("", "?lang=en")]
    for url in urls:
        page = client.get(url.removeprefix("https://rpnv.example"), headers={"accept-language": "da"}).text
        assert "noindex" not in page and f'<link rel="canonical" href="{url}">' in page, url
    for path in ("/forgot", "/privacy/request", "/admin/login", "/does-not-exist"):
        assert 'content="noindex"' in client.get(path).text, path
    for path in ("/", "/new", "/privacy", "/sitemap.xml", "/robots.txt", "/healthz"):
        assert client.head(path).status_code == 200, path

    ctx.settings.update({"registration_enabled": False})
    assert "/new" not in client.get("/sitemap.xml").text and 'content="noindex"' in client.get("/new").text
    ctx.settings.update({"search_engines": False})
    assert client.get("/sitemap.xml").status_code == 404 and 'content="noindex"' in client.get("/").text


def test_llms_txt_and_ads_txt(client, ctx):
    ads = client.get("/ads.txt")
    assert ads.status_code == 200 and ads.headers["content-type"].startswith("text/plain")
    assert ads.text.splitlines()[-1] == "placeholder.example.com, placeholder, DIRECT, placeholder"  # IAB: no sellers
    assert client.get("/llms.txt").status_code == 404  # no public address yet

    ctx.settings.update({"public_base_url": "https://rpnv.example", "api_source": "transitous"})
    response = client.get("/llms.txt", headers={"accept-language": "da"})
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/plain")
    text = response.text
    assert text.startswith("# RPNV") and "\n> Free email or push alerts when your train is delayed" in text
    assert "- **Which trains are covered?** InterCity" in text  # the home page's questions, in English
    assert "https://transitous.org/sources/" in text
    for path in ("/", "/new", "/privacy"):
        assert f"](https://rpnv.example{path}?lang=en): " in text, path

    ctx.settings.update({"registration_enabled": False})
    assert "/new?" not in client.get("/llms.txt").text
    ctx.settings.update({"search_engines": False})
    assert client.get("/llms.txt").status_code == 404
    assert client.head("/ads.txt").status_code == 200


def test_home_page_tells_search_engines_what_it_offers(client, ctx):
    import html
    import json

    ctx.settings.update({"public_base_url": "https://rpnv.example"})
    client.cookies.clear()
    for lang, title, heading in (
        ("da", "Gratis besked om forsinkede og aflyste tog – RPNV", "Besked, når dit tog er forsinket eller aflyst"),
        ("en", "Free alerts for delayed and cancelled trains – RPNV", "Alerts when your train is delayed or cancelled"),
    ):
        page = client.get("/" if lang == "da" else "/?lang=en", headers={"accept-language": "da"}).text
        assert f"<title>{title}</title>" in page and f"<h1>{heading}</h1>" in page
        description = html.unescape(re.search(r'<meta name="description" content="([^"]*)"', page)[1])
        assert len(description) <= 155  # longer ones are cut off in search results
        data = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', page, re.S)[1])
        types = {item["@type"]: item for item in data["@graph"]}
        assert types["WebApplication"]["offers"]["price"] == "0" and types["WebApplication"]["inLanguage"] == lang
        questions = [html.unescape(q) for q in re.findall(r"<h3>(.*?)</h3>", page)]
        assert [item["name"] for item in types["FAQPage"]["mainEntity"]] == questions  # the same as shown
        assert len(questions) == 7
    for path in ("/new", "/privacy"):
        assert re.search(r"<title>[^<]{,60}</title>", client.get(path).text), path


def test_icons_and_manifest(client):
    for path, kind in (("/favicon.ico", "image/x-icon"), ("/apple-touch-icon.png", "image/png")):
        response = client.get(path)
        assert response.status_code == 200 and response.headers["content-type"] == kind
        assert "max-age=604800" in response.headers["cache-control"]
    manifest = client.get("/site.webmanifest")
    assert manifest.headers["content-type"].startswith("application/manifest+json")
    assert manifest.json()["short_name"] == "RPNV"
    for icon in manifest.json()["icons"]:
        assert client.get(icon["src"]).status_code == 200, icon
    page = client.get("/").text
    assert '<link rel="manifest" href="/site.webmanifest">' in page and '<meta name="theme-color"' in page


def test_static_files_are_compressed_and_versioned_ones_kept(client):
    response = client.get("/static/style.css", headers={"accept-encoding": "gzip"})
    assert response.headers["content-encoding"] == "gzip" and response.headers["cache-control"] == "public, max-age=86400"
    again = client.get("/static/style.css", headers={"accept-encoding": "gzip", "if-none-match": response.headers["etag"]})
    assert again.status_code == 304
    response = client.get("/static/app.js?v=abc", headers={"accept-encoding": "gzip"})
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert "content-encoding" not in client.get("/static/icon-192.png", headers={"accept-encoding": "gzip"}).headers
    assert "content-encoding" not in client.get("/", headers={"accept-encoding": "gzip"}).headers  # pages hold the CSRF token


def test_lang_parameter_does_not_trap_the_language_switcher(client):
    client.cookies.clear()
    page = client.get("/?lang=en", headers={"accept-language": "da"})
    assert '<html lang="en"' in page.text and "rnv_lang" not in page.headers.get("set-cookie", "")
    assert 'href="/set-language/da?next=/"' in page.text
    assert '<html lang="da"' in client.get("/?lang=xx", headers={"accept-language": "da"}).text


def test_lead_time_and_delay_threshold_limits(client, ctx):
    for field, value in (("lead_minutes", "241"), ("delay_threshold", "4"), ("delay_threshold", "241")):
        response = create(client, **{field: value})
        assert response.status_code == 400, (field, value)
    assert "Enter 0–240 minutes." in create(client, lead_minutes="241").text
    assert "Enter 5–240 minutes." in create(client, delay_threshold="4").text
    ctx.settings.update({"max_lead_minutes": 360, "max_delay_threshold": 360, "creations_per_hour": 100})
    assert create(client, lead_minutes="360", delay_threshold="360").status_code == 303


def test_delay_update_step(client, ctx):
    ctx.settings.update({"creations_per_hour": 100})
    page = client.get("/new")
    assert 'name="delay_step" min="3" max="120" value="5"' in page.text  # the admin's default and limits
    for value in ("2", "121", "x"):
        response = create(client, delay_step=value)
        assert response.status_code == 400 and "Enter 3–120 minutes." in response.text, value
    assert create(client).status_code == 303
    assert the_service(ctx).delay_step == 5  # a form without the field: the default
    with ctx.db.session() as db:
        db.query(Service).delete()
    assert create(client, delay_step="10").status_code == 303
    assert the_service(ctx).delay_step == 10


def test_manage_delay_update_step(client, ctx):
    make_service(ctx, serial="7K3M-9QXT-H2PD-W4RC", delay_step=10)
    client.get("/m/7K3M-9QXT-H2PD-W4RC")
    page = client.get("/manage")
    assert "delays of 5+ min, updates on changes of 10+ min" in page.text
    data = {**FORM, "email": "user@example.com", "gotify_token": "", "csrf_token": csrf(client, "/manage")}
    client.post("/manage", data={**data, "label": "Renamed"})  # a form from before the field existed
    assert the_service(ctx).delay_step == 10
    client.post("/manage", data={**data, "delay_step": "15"})
    assert the_service(ctx).delay_step == 15
    assert "delay updates" in outbox(ctx, "updated")[-1].body
    client.cookies.set("rnv_lang", "da")
    assert "opdateringer ved ændringer på 15+ min" in client.get("/manage").text


def test_time_windows_may_pass_midnight(client, ctx):
    ctx.settings.update({"creations_per_hour": 100})
    assert "at most 240 minutes" in create(client, window_start="22:00", window_end="03:00").text
    assert create(client, window_start="23:30", window_end="00:30").status_code == 303
    svc = the_service(ctx)
    assert (svc.window_start, svc.window_end) == ("23:30", "00:30")


def test_source_code_and_license(client, ctx):
    page = client.get("/")
    assert 'href="https://github.com/SgtConti/RPNV"' in page.text and 'href="/license"' in page.text
    terms = client.get("/license")
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in terms.text and "13. Remote Network Interaction" in terms.text
    client.cookies.set("rnv_lang", "da")
    assert "Kun den engelske licenstekst" in client.get("/license").text
    ctx.settings.update({"source_url": "https://git.example.com/my-rnv"})
    assert 'href="https://git.example.com/my-rnv"' in client.get("/license").text


def test_saved_old_policy_date_is_replaced(ctx):
    ctx.settings.update({"privacy_updated": "2026-10-30"})
    ctx.settings.migrate()
    assert ctx.settings.load().privacy_updated == "2026-12-19"
