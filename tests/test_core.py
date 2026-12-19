"""Security helpers, serials, notifications, email and settings."""

from __future__ import annotations

import json
import smtplib
from datetime import datetime, timedelta

import httpx
import pyotp
import pytest
from sqlalchemy import select

from rnv.demo import DemoClient
from rnv.models import Event, OutboxEmail
from rnv.notify import (
    DeliveryError,
    Message,
    check_server_url,
    compose,
    compose_summary,
    delay_text,
    journey_values,
    ntfy_priority,
    post_gotify,
    Target,
    pushover_priority,
    render_template,
    send_discord,
    send_ntfy,
    send_pushover,
    send_telegram,
)
from rnv.rejseplan import Journey, fetch_route
from rnv.security import RateLimiter, hash_password, ip_bucket, verify_password, verify_totp
from rnv.serials import generate_confirm_code, generate_serial, normalize_confirm_code, normalize_serial
from rnv.settings import BY_KEY, KEEP, SettingError, parse_input
from rnv.timeutil import utcnow

from .conftest import make_service

# --- security


def test_password_hashing():
    encoded = hash_password("s3cret passphrase")
    assert encoded.startswith("scrypt$") and "s3cret" not in encoded
    assert verify_password("s3cret passphrase", encoded)
    assert not verify_password("wrong", encoded)
    assert not verify_password("anything", "garbage")


def test_totp_drift_and_replay():
    secret = pyotp.random_base32()
    now = 1_800_000_000.0
    totp = pyotp.TOTP(secret)
    step = verify_totp(secret, totp.at(now), at=now)
    assert step == int(now // 30)
    assert verify_totp(secret, totp.at(now), last_step=step, at=now) is None  # replay
    assert verify_totp(secret, totp.at(now - 30), at=now) == step - 1  # one step of drift
    assert verify_totp(secret, totp.at(now - 90), at=now) is None
    assert verify_totp(secret, "12345", at=now) is None
    code = totp.at(now)
    assert verify_totp(secret, f"{code[:3]} {code[3:]}", at=now) == step


def test_rate_limiter():
    limiter = RateLimiter()
    assert all(limiter.hit("k", 3, 60) for _ in range(3))
    assert not limiter.hit("k", 3, 60)
    assert limiter.hit("other", 3, 60)
    limiter.reset("k")
    assert limiter.hit("k", 3, 60)


def test_serials():
    serials = {generate_serial() for _ in range(200)}
    assert len(serials) == 200
    serial = serials.pop()
    assert normalize_serial(serial.lower().replace("-", " ")) == serial
    assert normalize_serial("7K3M-9QXT-H2PD-W4RO") == "7K3M-9QXT-H2PD-W4R0"  # O read as zero
    assert normalize_serial("7K3M-9QXT-H2PD") is None
    assert normalize_serial("UUUU-UUUU-UUUU-UUUU") is None  # U is not in the alphabet
    code = generate_confirm_code()
    assert normalize_confirm_code(code.lower()) == code and len(code) == 11


# --- settings


def test_setting_parsing():
    assert parse_input(BY_KEY["poll_interval_seconds"], "300") == 300
    with pytest.raises(SettingError):
        parse_input(BY_KEY["poll_interval_seconds"], "5")
    assert parse_input(BY_KEY["poller_enabled"], None) is False
    assert parse_input(BY_KEY["api_access_id"], "") is KEEP
    assert parse_input(BY_KEY["api_access_id"], "", clear=True) == ""
    with pytest.raises(SettingError):
        parse_input(BY_KEY["timezone"], "Mars/Base")
    with pytest.raises(SettingError):
        parse_input(BY_KEY["admin_email"], "nope")
    with pytest.raises(SettingError):
        parse_input(BY_KEY["site_name"], "  ")


def test_settings_seed_only_once(ctx):
    assert ctx.settings.seed_from_env({"RNV_POLL_INTERVAL_SECONDS": "300", "RNV_UNKNOWN": "x"}) == ["poll_interval_seconds"]
    assert ctx.settings.load().poll_interval_seconds == 300
    ctx.settings.update({"poll_interval_seconds": 90})
    assert ctx.settings.seed_from_env({"RNV_POLL_INTERVAL_SECONDS": "300"}) == []
    assert ctx.settings.load().poll_interval_seconds == 90


# --- notifications


def test_render_template():
    assert render_template("{train} at {time} {unknown}", {"train": "IC 1", "time": "07:00"}) == "IC 1 at 07:00 {unknown}"
    assert render_template("{train.__class__}", {"train": "x"}) == "{train.__class__}"


def test_check_server_url():
    assert check_server_url("https://gotify.example.com/", allow_private=False) == "https://gotify.example.com"
    for url in ("ftp://gotify.example.com", "https://user:pw@gotify.example.com", "https://gotify.example.com/?x=1"):
        with pytest.raises(ValueError):
            check_server_url(url, allow_private=False)
    for url in ("http://127.0.0.1", "http://gotify", "http://[::1]:80", "http://169.254.169.254"):
        with pytest.raises(ValueError, match="private or local"):
            check_server_url(url, allow_private=False)
        assert check_server_url(url, allow_private=True)
    with pytest.raises(ValueError, match="could not be resolved"):
        check_server_url("https://unknown.invalid", allow_private=False)


def test_post_gotify():
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"id": 1})

    message = Message("Title", "Body", 7)
    post_gotify("https://gotify.example.com/base/", "Tok12345", message, markdown=True, transport=httpx.MockTransport(handler))
    request = requests[0]
    assert str(request.url) == "https://gotify.example.com/base/message"
    assert request.headers["X-Gotify-Key"] == "Tok12345"
    payload = httpx.Response(200, content=request.content).json()
    assert payload["title"] == "Title" and payload["priority"] == 7
    assert payload["extras"]["client::display"]["contentType"] == "text/markdown"

    post_gotify("https://gotify.example.com", "Tok12345", Message("T", "B", 5, url="https://x.example/"), transport=httpx.MockTransport(handler))
    extras = httpx.Response(200, content=requests[1].content).json()["extras"]
    assert extras == {"client::notification": {"click": {"url": "https://x.example/"}}}

    rejected = httpx.MockTransport(lambda r: httpx.Response(401))
    with pytest.raises(DeliveryError, match="rejected the application token"):
        post_gotify("https://gotify.example.com", "Tok12345", message, transport=rejected)
    with pytest.raises(DeliveryError, match="private or local"):
        post_gotify("http://10.0.0.5", "Tok12345", message)
    with pytest.raises(DeliveryError, match="No Gotify server"):
        post_gotify("", "Tok12345", message)


def test_ntfy_and_pushover_payloads(ctx):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"status": 1})

    transport = httpx.MockTransport(handler)
    ctx.settings.update({"pushover_app_token": "a" * 30})
    s = ctx.settings.load()
    target = Target(
        service_id=1, serial="X", channel="ntfy", lang="en", email="", label="", ntfy_topic="rnv-abcdef", pushover_user="u" * 30
    )
    message = Message("Title", "Body", 8, url="https://www.rejseplan.dk/?S=A&Z=B")
    send_ntfy(target, message, s, transport=transport)
    payload = httpx.Response(200, content=requests[0].content).json()
    assert str(requests[0].url) == "https://ntfy.sh/" and payload["topic"] == "rnv-abcdef"
    assert payload["priority"] == 4 and payload["click"] == message.url
    send_pushover(target, message, s, transport=transport)
    form = dict(item.split("=", 1) for item in requests[1].content.decode().split("&"))
    assert form["priority"] == "1" and form["url"].startswith("https%3A%2F%2Fwww.rejseplan.dk")


def test_send_discord(ctx):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(204)

    s = ctx.settings.load()
    webhook = "https://discord.com/api/webhooks/123456789012/" + "A" * 68
    target = Target(service_id=1, serial="X", channel="discord", lang="en", email="", label="", discord_webhook=webhook)
    send_discord(target, Message("❌ Cancelled", "@everyone IC 832", 8, url="https://www.rejseplan.dk/?S=A"), s, transport=httpx.MockTransport(handler))
    payload = httpx.Response(200, content=requests[0].content).json()
    assert str(requests[0].url) == webhook and payload["allowed_mentions"] == {"parse": []}
    assert payload["embeds"][0] == {
        "title": "❌ Cancelled", "description": "@everyone IC 832", "color": 0xD83C3E, "url": "https://www.rejseplan.dk/?S=A"
    }
    gone = httpx.MockTransport(lambda r: httpx.Response(404))
    with pytest.raises(DeliveryError, match="may have been deleted"):
        send_discord(target, Message("T", "B", 5), s, transport=gone)
    for url in ("https://evil.example.com/api/webhooks/123456789012/" + "A" * 68, "http://10.0.0.1/", ""):
        with pytest.raises(DeliveryError, match="No valid Discord webhook"):
            send_discord(Target(None, "X", "discord", "en", "", "", discord_webhook=url), Message("T", "B", 5), s, transport=gone)


def test_old_default_templates_are_upgraded(ctx):
    from rnv.models import Setting
    from rnv.settings import STALE_DEFAULTS

    old = STALE_DEFAULTS["tpl_delayed_message"][0]
    with ctx.db.session() as db:
        db.merge(Setting(key="tpl_delayed_message", value=json.dumps(old)))
    ctx.settings.migrate()
    assert ctx.settings.load().tpl_delayed_message.endswith("{messages}{alternatives}")


@pytest.mark.parametrize(("saved", "expected"), [(3, 2), (5, 5)])
def test_summary_threshold_becomes_the_disruption_threshold(ctx, saved, expected):
    from rnv.models import Setting

    with ctx.db.session() as db:
        db.merge(Setting(key="batch_threshold", value=json.dumps(saved)))
        db.merge(Setting(key="tpl_summary_title_da", value=json.dumps("⚠️ {count} tog berørt: {route}")))
    ctx.settings.migrate()
    s = ctx.settings.load()
    assert s.disruption_trains == expected  # the old default (more than 3 in one check) is not kept
    assert s.tpl_summary_title_da == "⚠️ {count} tog berørt{worst}: {route}"
    with ctx.db.session() as db:
        assert db.get(Setting, "batch_threshold") is None


def test_saved_old_short_name_defaults_become_rpnv(ctx):
    ctx.settings.update({
        "site_name": "RNV – Rejseplan Notifikations Værktøj",
        "smtp_from_name": "RNV",
        "intro_text_da": "Få besked, når dit tog er aflyst eller forsinket – på e-mail eller som push-besked på din "
        "telefon. Vælg dine stationer og rejsetider, så holder RNV øje med Rejseplanen for dig.",
    })
    ctx.settings.update({"intro_text": "My own intro – RNV"})  # customised text is kept
    ctx.settings.migrate()
    s = ctx.settings.load()
    assert s.site_name == "RPNV – Rejseplan Notifikations Værktøj"
    assert s.smtp_from_name == "RPNV"
    assert "holder RPNV øje" in s.intro_text_da
    assert s.intro_text == "My own intro – RNV"


def test_priority_mapping():
    assert [ntfy_priority(p) for p in (0, 2, 5, 8, 10)] == [1, 2, 3, 4, 5]
    assert [pushover_priority(p) for p in (0, 2, 3, 5, 8)] == [-1, -1, 0, 0, 1]


def test_delay_text_says_where_the_delay_applies():
    def text(dep, arr, lang="en", en_route=False):
        planned_dep, planned_arr = datetime(2026, 11, 2, 7, 10), datetime(2026, 11, 2, 7, 35)
        journey = Journey(
            key="k", name="IC 1", planned_dep=planned_dep, planned_arr=planned_arr,
            rt_dep=None if dep is None else planned_dep + timedelta(minutes=dep),
            rt_arr=None if arr is None else planned_arr + timedelta(minutes=arr),
        )
        return delay_text(journey, max(dep or 0, arr or 0), lang, en_route=en_route)

    assert text(7, 7) == "+7 min"
    assert text(0, 5) == text(-1, 5) == "Departs on time, arrives +5 min"
    assert text(6, 0) == "Departs +6 min, arrives on time"
    assert text(2, 7, "da") == "Afgår +2, ankommer +7 min"
    assert text(6, None) == "Departs +6 min" and text(None, 6) == "Arrives +6 min"  # no claims about the unknown end
    assert text(0, 5, "da", en_route=True) == "Undervejs, ankommer 07:40 (+5 min)"
    assert text(6, 0, en_route=True) == "En route, arrives 07:35 (on time)"
    assert text(6, None, en_route=True) == "+6 min"


def test_low_priority_is_silent_on_telegram_and_discord(ctx):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {}})

    ctx.settings.update({"telegram_bot_token": "123:abc"})
    s = ctx.settings.load()
    webhook = "https://discord.com/api/webhooks/123456789012/" + "A" * 68
    target = Target(1, "X", "discord", "en", "", "", discord_webhook=webhook, telegram_chat_id="42")
    for send in (send_discord, send_telegram):
        for priority in (2, 5):
            send(target, Message("T", "B", priority), s, transport=httpx.MockTransport(handler))
    assert seen[0]["flags"] == 4096 and "flags" not in seen[1]
    assert [m["disable_notification"] for m in seen[2:]] == [True, False]


def test_compose_messages(ctx):
    s = ctx.settings.load()
    journey = Journey(
        key="k",
        name="IC 832",
        planned_dep=datetime(2026, 11, 2, 7, 20),
        planned_arr=datetime(2026, 11, 2, 7, 42),
        cancelled=True,
        cancel_reason="does not stop at København H",
        messages=["Signalfejl"],
        dep_track="1",
    )
    values = journey_values(journey, origin="Roskilde St.", destination="København H", label="", serial="X", delay=0)
    message = compose("cancelled", values, s)
    assert message.title == "❌ Cancelled: IC 832 07:20 Roskilde St. → København H"
    assert message.body.startswith("IC 832 at 07:20 from Roskilde St. (track 1) towards København H: does not stop at København H.")
    assert message.body.endswith("\n\nSignalfejl") and message.priority == 8 and message.url == ""
    summary = compose_summary([("cancelled", values), ("recovered", values)], route="A → B", label="Commute", s=s)
    assert summary.title == "⚠️ 2 trains affected: A → B" and summary.priority == 8
    assert summary.body.splitlines()[1] == "✅ 07:20 IC 832: back on schedule"

    values = journey_values(
        journey, origin="Roskilde St.", destination="København H", label="", serial="X", delay=0,
        search_base=s.rejseplan_web_url,
    )
    url = "https://www.rejseplan.dk/?S=Roskilde%20St.&Z=K%C3%B8benhavn%20H&date=02.11.2026&time=07%3A20&timeSel=depart"
    assert values["search_url"] == url
    message = compose("cancelled", values, s)
    assert message.url == url and message.body.endswith(f"Signalfejl\n\nOther connections: {url}")
    assert compose("recovered", values, s).url == ""
    summary = compose_summary([("recovered", values), ("delayed", values)], route="A → B", label="", s=s)
    assert summary.url == url and summary.body.endswith(f"\n\nOther connections: {url}")


# --- email


class FakeSMTP:
    sent: list = []
    fail = False

    def __init__(self, host, port, timeout=None, **kwargs):
        self.host, self.port = host, port

    def ehlo(self):
        pass

    def starttls(self, context=None):
        self.tls = True

    def login(self, user, password):
        self.user = user

    def send_message(self, message):
        if FakeSMTP.fail:
            raise smtplib.SMTPServerDisconnected("connection lost")
        FakeSMTP.sent.append(message)

    def quit(self):
        pass

    def close(self):
        pass


@pytest.fixture
def fake_smtp(monkeypatch):
    FakeSMTP.sent, FakeSMTP.fail = [], False
    monkeypatch.setattr("rnv.mailer.smtplib.SMTP", FakeSMTP)
    return FakeSMTP


def test_outbox_delivery_and_retries(ctx, fake_smtp):
    svc = make_service(ctx)
    with ctx.db.session() as db:
        ctx.mailer.enqueue(db, "created", "user@example.com", service=svc, confirm_code="ABCDE-FGHJK", confirm_url=None, manage_url=None)
    assert ctx.mailer.process_due() == 1
    with ctx.db.session() as db:
        email = db.scalar(select(OutboxEmail))
        assert email.status == "failed" and "not configured" in email.last_error

    ctx.settings.update({"smtp_host": "smtp.example.com", "smtp_from_address": "rnv@example.com", "smtp_username": "rnv"})
    with ctx.db.session() as db:
        email = db.scalar(select(OutboxEmail))
        email.status = "pending"
    ctx.mailer.process_due()
    [message] = fake_smtp.sent
    assert message["To"] == "user@example.com" and message["Subject"] == "Your train notification service Roskilde St. → København H"
    assert message["From"] == "RPNV <rnv@example.com>" and "ABCDE-FGHJK" in message.get_content()

    fake_smtp.fail = True
    with ctx.db.session() as db:
        ctx.mailer.enqueue(db, "admin_alert", "admin@example.com", subject="Test", body="Body")
    ctx.mailer.process_due()
    with ctx.db.session() as db:
        email = db.scalar(select(OutboxEmail).where(OutboxEmail.kind == "admin_alert"))
        assert email.status == "pending" and email.attempts == 1 and "connection lost" in email.last_error
        assert email.next_attempt_at > utcnow()


def test_all_email_templates_render(ctx):
    svc = make_service(ctx, return_enabled=True, return_start="16:00", return_end="17:00")
    common = {"service": svc, "manage_url": "https://rnv.example.com/m/X"}
    samples = {
        "created": dict(common, confirm_code="ABCDE-FGHJK", confirm_url="https://rnv.example.com/confirm/ABCDE-FGHJK", needs_approval=False),
        "confirm_email": dict(common, confirm_code="ABCDE-FGHJK", confirm_url=None),
        "email_changed": dict(common, new_email="new@example.com"),
        "updated": dict(common, changes=["time window"], by_admin=False),
        "status": dict(serial=svc.serial, route=svc.route_label, action="suspended", by_admin=True, reason="Spam", manage_url=None),
        "forgot": dict(services=[svc], links={svc.serial: None}, status_labels={"active": "Active"}),
        "delivery_failing": dict(common, error="boom"),
        "notification": dict(title="❌ Cancelled", body="IC 832", serial=svc.serial, manage_url="https://rnv.example.com/m/X"),
        "privacy_verify": dict(kind="deletion", code="ABCDEF", verify_url="https://rnv.example.com/privacy/verify/X", hours=24),
        "privacy_export": dict(reply="Attached."),
        "privacy_deleted": dict(counts={"services": 2}, reply=""),
        "privacy_completed": dict(kind="export", reply=""),
        "privacy_rejected": dict(kind="deletion", reply="Not verified."),
        "admin_alert": dict(subject="Quota", body="Used up"),
        "serial_changed": dict(common, old_serial="OLD"),
    }
    for lang in ("en", "da"):
        for template, context in samples.items():
            subject, body = ctx.mailer.render(template, lang, **context)
            assert subject and body.strip(), template
            assert "{{" not in body and "{%" not in body, template
            assert svc.serial not in subject, template  # subjects show up in lock screens and mail logs
    subject, body = ctx.mailer.render("status", **samples["status"])
    assert subject == "Your train notification service Roskilde St. → København H was suspended"
    assert "Message from the administrator: Spam" in body
    _, by_admin = ctx.mailer.render("serial_changed", **samples["serial_changed"])
    _, by_owner = ctx.mailer.render("serial_changed", **samples["serial_changed"], by_owner=True)
    assert "the administrator has replaced" in by_admin and "as requested" in by_owner


# --- demo mode


def test_demo_client_produces_parsable_data():
    now = datetime(2026, 11, 2, 6, 30)
    client = DemoClient(now=now)
    assert [s.name for s in client.search_stations("køb")] == ["København H", "Københavns Lufthavn St."]
    journeys, _ = fetch_route(
        client, origin_id="8600617", origin_name="Roskilde St.", dest_id="8600626", dest_name="København H",
        products=31, mode="direct", max_changes=0, start=datetime(2026, 11, 2, 7), end=datetime(2026, 11, 2, 9),
    )
    assert journeys and all(j.planned_arr for j in journeys)
    trips, _ = fetch_route(
        client, origin_id="8600617", origin_name="Roskilde St.", dest_id="8600626", dest_name="København H",
        products=31, mode="changes", max_changes=1, start=datetime(2026, 11, 2, 7), end=datetime(2026, 11, 2, 9),
    )
    assert [j.planned_dep for j in trips] == [j.planned_dep for j in journeys]


def test_usage_tracking_separates_polling_and_other_calls(ctx):
    ctx.usage.record(True)
    ctx.usage.record(False)
    ctx.usage.record(True, polling=False)
    with ctx.db.session() as db:
        assert ctx.usage.month(db) == (2, 1)
        assert ctx.usage.day(db, ctx.usage.today()) == (3, 1)


def test_missing_columns_are_added(tmp_path):
    import sqlite3

    from rnv.db import Database

    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as conn:  # an api_usage table from before the "other" column existed
        conn.execute("CREATE TABLE api_usage (day DATE PRIMARY KEY, calls INTEGER NOT NULL, errors INTEGER NOT NULL)")
        conn.execute("INSERT INTO api_usage VALUES ('2026-11-02', 7, 1)")
    db = Database(f"sqlite:///{path}")
    db.create_all()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT calls, errors, other FROM api_usage").fetchone() == (7, 1, 0)
    db.dispose()


def test_existing_services_keep_the_former_global_update_step(tmp_path):
    import sqlite3

    from rnv.db import Database
    from rnv.models import Service

    path = tmp_path / "old.sqlite3"
    db = Database(f"sqlite:///{path}")
    db.create_all()
    with db.session() as session:
        session.add(
            Service(serial="AAAA-BBBB-CCCC-DDDD", email="user@example.com", origin_id="8600617", origin_name="Roskilde St.",
                    dest_id="8600626", dest_name="København H", window_start="07:00", window_end="08:00")
        )
    db.dispose()
    with sqlite3.connect(path) as conn:  # from before services had their own step; the admin's step was 10
        conn.execute("ALTER TABLE services DROP COLUMN delay_step")
        conn.execute("INSERT INTO settings (key, value, updated_at) VALUES ('renotify_step_minutes', '10', '2026-10-29')")
    db = Database(f"sqlite:///{path}")
    db.create_all()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT delay_step FROM services").fetchall() == [(10,)]
    db.dispose()


# --- security review fixes


@pytest.fixture
def http_server():
    """A local HTTP server recording (path, Gotify token, Host header) of every POST."""
    import http.server
    import threading

    hits: list[tuple[str, str | None, str | None]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append((self.path, self.headers.get("X-Gotify-Key"), self.headers.get("Host")))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], hits
    server.shutdown()


def test_dns_rebinding_cannot_reach_internal_servers(http_server, monkeypatch):
    """The host name is public for the URL check and 127.0.0.1 a moment later (DNS TTL 0)."""
    import socket

    port, hits = http_server
    answers = iter(["93.184.216.34"])

    def rebinding(host, port_, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (next(answers, "127.0.0.1"), port_))]

    monkeypatch.setattr(socket, "getaddrinfo", rebinding)
    with pytest.raises(DeliveryError, match="private or local"):
        post_gotify(f"http://rebind.example.net:{port}", "SECRET", Message("T", "B", 5))
    assert hits == []


def test_user_servers_are_reached_at_the_checked_address(http_server, monkeypatch):
    port, hits = http_server
    monkeypatch.setattr("rnv.notify.public_addresses", lambda host, port: ["127.0.0.1"])  # pretend it is public
    post_gotify(f"http://gotify.example.com:{port}/base", "Tok12345", Message("T", "B", 5))
    assert hits == [("/base/message", "Tok12345", f"gotify.example.com:{port}")]


def test_daily_email_limit_per_address(ctx):
    ctx.settings.update({"max_emails_per_address": 3})
    svc = make_service(ctx)
    with ctx.db.session() as db:
        queued = [ctx.mailer.enqueue(db, "updated", "a@example.com", service=svc, changes=["days"]) for _ in range(5)]
        assert ctx.mailer.enqueue(db, "notification", "a@example.com", title="T", body="B", serial=svc.serial)
        assert ctx.mailer.enqueue(db, "updated", "b@example.com", service=svc, changes=["days"])
    assert queued == [True, True, True, False, False]  # train alerts and other addresses are not affected
    with ctx.db.session() as db:
        [event] = db.scalars(select(Event).where(Event.category == "email"))
    assert "limit reached" in event.message and "a@example.com" in event.details and "a@example.com" not in event.message


def test_rate_limiter_windows_and_size(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("rnv.security.time.monotonic", lambda: now[0])
    limiter = RateLimiter(max_keys=3)
    assert limiter.hit("k", 1, 10) and not limiter.hit("k", 1, 10)
    now[0] += 11
    assert limiter.hit("k", 1, 10)  # the window has passed
    for key in ("a", "b", "c"):
        assert limiter.hit(key, 1, 60)
    assert limiter.hit("k", 1, 10)  # "k" was the least recently used key and has been forgotten
    assert not limiter.hit("c", 1, 60)


def test_ipv6_clients_are_limited_per_64():
    assert ip_bucket("203.0.113.9") == "203.0.113.9"
    assert ip_bucket("2001:db8:1:2::1") == ip_bucket("2001:db8:1:2:ffff::9") == "2001:db8:1:2::/64"
    assert ip_bucket("2001:db8:1:3::1") != ip_bucket("2001:db8:1:2::1")
    assert ip_bucket("::ffff:203.0.113.9") == "203.0.113.9"
    assert ip_bucket("testclient") == "testclient"


def test_password_hashes_run_two_at_a_time(monkeypatch):
    import hashlib
    import threading
    import time

    active, peak, lock = [0], [0], threading.Lock()
    real = hashlib.scrypt

    def slow_scrypt(password, *, salt, n, r, p, maxmem, dklen):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        return real(password, salt=salt, n=2, r=1, p=1, dklen=dklen)

    monkeypatch.setattr(hashlib, "scrypt", slow_scrypt)
    threads = [threading.Thread(target=hash_password, args=("long passphrase",)) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert peak[0] == 2


def test_logs_do_not_contain_serials_or_codes(ctx, caplog):
    import logging

    from rnv.__main__ import _MaskSecrets
    from rnv.events import log_event

    caplog.set_level(logging.INFO, logger="rnv.events")
    svc = make_service(ctx)
    with ctx.db.session() as db:
        log_event(db, "service", "Something happened", service=svc)
    assert "AAAA-…" in caplog.text and svc.serial not in caplog.text
    with ctx.db.session() as db:
        assert db.scalar(select(Event)).serial == svc.serial  # the admin's event log keeps it

    for path, masked in (("/m/7K3M-9QXT-H2PD-W4RC", "/m/***"), ("/confirm/ABCDE-FGHJK", "/confirm/***"),
                         ("/privacy/verify/ABCDE-FGHJK", "/privacy/verify/***")):
        record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s "%s %s"', ("1.2.3.4", "GET", path), None)
        _MaskSecrets().filter(record)
        assert record.args[2] == masked


def test_backups_are_private(tmp_path, monkeypatch):
    from rnv.__main__ import backup
    from rnv.db import Database

    monkeypatch.setenv("RNV_DATA_DIR", str(tmp_path))
    Database(f"sqlite:///{tmp_path / 'rnv.sqlite3'}").create_all()
    target = tmp_path / "backup.sqlite3"
    backup(str(target))
    assert target.stat().st_mode & 0o777 == 0o600 and target.stat().st_size > 0
    with pytest.raises(SystemExit, match="already exists"):
        backup(str(target))


def test_reset_admin_reads_the_password_instead_of_taking_it_as_argument(tmp_path, monkeypatch, capsys):
    import io

    from rnv.__main__ import main
    from rnv.db import Database
    from rnv.models import AdminAccount
    from rnv.settings import SettingsStore

    monkeypatch.setenv("RNV_DATA_DIR", str(tmp_path))
    db = Database(f"sqlite:///{tmp_path / 'rnv.sqlite3'}")
    db.create_all()
    with db.session() as session:
        SettingsStore.set_state(session, "admin_devices", ["somebrowser"])
    monkeypatch.setattr("sys.stdin", io.StringIO("a new long passphrase\n"))  # piped, e.g. from a password manager
    main(["reset-admin", "--password"])
    out = capsys.readouterr()
    assert "Admin password reset." in out.out and "a new long passphrase" not in out.out + out.err
    with db.session() as session:
        assert verify_password("a new long passphrase", session.get(AdminAccount, 1).password_hash)
        assert SettingsStore.get_state(session, "admin_devices") == []  # browsers have to log in again
    main(["reset-admin", "--password", "typed on the command line"])
    assert "shell history" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    with pytest.raises(SystemExit, match="at least 12"):
        main(["reset-admin", "--password"])
