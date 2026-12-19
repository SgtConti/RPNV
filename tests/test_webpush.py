from __future__ import annotations

import json

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from sqlalchemy import select

from rnv import webpush
from rnv.db import Database
from rnv.models import PushSubscription, Service
from rnv.notify import DeliveryError, Message, UrlError
from rnv.privacy import export_data

from .conftest import admin_login, csrf, make_service
from .test_public import FORM, create, the_service

SERIAL = "7K3M-9QXT-H2PD-W4RC"
# The example of RFC 8291 (section 5 and appendix A)
P256DH = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
AUTH = "BTBZMqHH6r4Tts7J_aSIgg"
ENDPOINT = "https://93.184.216.34/wpush/v2/abc"
FIREFOX = "Mozilla/5.0 (Android 15; Mobile; rv:146.0) Gecko/146.0 Firefox/146.0"


@pytest.fixture
def https_site(ctx):
    ctx.settings.update({"public_base_url": "https://rnv.example.com"})


def stored(ctx) -> list[PushSubscription]:
    with ctx.db.session() as db:
        return list(db.scalars(select(PushSubscription).order_by(PushSubscription.id)))


def connect(client, path="/manage", **changes):
    data = {"endpoint": ENDPOINT, "p256dh": P256DH, "auth": AUTH, "from": "manage", **changes}
    return client.post("/manage/webpush", data={**data, "csrf_token": csrf(client, path)}, follow_redirects=False)


def add(ctx, svc, endpoint=ENDPOINT):
    with ctx.db.session() as db:
        assert webpush.subscribe(db, svc, endpoint, P256DH, AUTH, "Firefox, Android")


def push_service(*statuses: int):
    """Answers with these statuses in turn and records the requests."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(statuses[(len(requests) - 1) % len(statuses)])

    return requests, httpx.MockTransport(handler)


# --- encryption and signature


def test_encryption_matches_the_example_of_the_standard():
    body = webpush.encrypt(
        b"When I grow up, I want to be a watermelon",
        P256DH,
        AUTH,
        salt=webpush.unb64url("DGv6ra1nlYgDCS1FRnbzlw"),
        sender=webpush._private_key("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"),
    )
    assert webpush.b64url(body) == (
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95b"
        "Qpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"
    )


def test_vapid_token_is_signed_for_this_push_service(ctx):
    header = webpush.vapid_header("https://push.example.net/send/1?x=2", ctx.vapid_key, "https://rnv.example.com", now=1000)
    token, key = header.removeprefix("vapid t=").split(", k=")
    assert key == webpush.vapid_public_key(ctx.vapid_key)
    unsigned, signature = token.rsplit(".", 1)
    raw = webpush.unb64url(signature)
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), webpush.unb64url(key))
    public.verify(der, unsigned.encode(), ec.ECDSA(hashes.SHA256()))  # raises when the signature is wrong
    head, claims = (json.loads(webpush.unb64url(part)) for part in unsigned.split("."))
    assert head == {"typ": "JWT", "alg": "ES256"}
    assert claims == {"aud": "https://push.example.net", "exp": 1000 + 12 * 3600, "sub": "https://rnv.example.com"}


def test_the_site_key_survives_a_restart(ctx):
    assert webpush.ensure_vapid_key(ctx) == ctx.vapid_key
    assert len(webpush.unb64url(webpush.vapid_public_key(ctx.vapid_key))) == 65


def test_long_messages_fit_into_one_push_message():
    data = webpush.payload(Message("⚠️ " + "æ" * 300, "Ø\n" * 5000, 5, url="https://www.rejseplan.dk/?" + "x" * 3000), "da")
    assert len(data) <= webpush.MAX_PAYLOAD and json.loads(data)["body"].startswith("Ø\nØ")
    assert len(webpush.encrypt(b"x" * webpush.MAX_PAYLOAD, P256DH, AUTH)) == 4096
    short = json.loads(webpush.payload(Message("T", "B", 2, url="https://x.example/"), "en"))
    assert short == {"title": "T", "body": "B", "url": "https://x.example/", "silent": True, "lang": "en"}


# --- delivery


def test_sends_to_every_browser(ctx, https_site):
    svc = make_service(ctx, channel="webpush")
    add(ctx, svc)
    add(ctx, svc, ENDPOINT + "2")
    requests, transport = push_service(201)
    webpush.send(ctx, svc.id, "en", Message("T", "B", 5), transport)
    assert [str(r.url) for r in requests] == [ENDPOINT, ENDPOINT + "2"]
    headers = requests[0].headers
    assert headers["content-encoding"] == "aes128gcm" and headers["urgency"] == "high" and int(headers["ttl"]) > 0
    assert b"B" != requests[0].content and b'"title"' not in requests[0].content
    webpush.send(ctx, svc.id, "en", Message("T", "B", 2), transport)
    assert requests[-1].headers["urgency"] == "normal"


def test_ended_subscriptions_are_removed(ctx, https_site):
    svc = make_service(ctx, channel="webpush")
    other = make_service(ctx, channel="webpush", serial="ZZZZ-ZZZZ-ZZZZ-ZZZZ")
    add(ctx, svc)
    add(ctx, svc, ENDPOINT + "2")
    add(ctx, other)  # the same browser
    webpush.send(ctx, svc.id, "en", Message("T", "B", 5), push_service(410, 201)[1])  # one of two is enough
    assert [(sub.service_id, sub.endpoint) for sub in stored(ctx)] == [(svc.id, ENDPOINT + "2")]
    with pytest.raises(DeliveryError, match="No browser is connected"):
        webpush.send(ctx, svc.id, "en", Message("T", "B", 5), push_service(404)[1])
    assert stored(ctx) == []
    with pytest.raises(DeliveryError, match="No browser is connected"):
        ctx.notifier.send(webpush_target(svc), Message("T", "B", 5))


def webpush_target(svc):
    from rnv.notify import Target

    return Target.of(svc)


@pytest.mark.parametrize(("status", "text"), [(429, "limiting the number"), (403, "HTTP 403"), (500, "HTTP 500")])
def test_other_errors_keep_the_subscription(ctx, https_site, status, text):
    svc = make_service(ctx, channel="webpush")
    add(ctx, svc)
    with pytest.raises(DeliveryError, match=text):
        webpush.send(ctx, svc.id, "en", Message("T", "B", 5), push_service(status)[1])
    assert len(stored(ctx)) == 1


def test_endpoints_cannot_reach_internal_addresses(ctx, https_site):
    for endpoint in (
        "http://93.184.216.34/x", "https://127.0.0.1/x", "https://10.0.0.5/x", "https://gotify/x", "https://[::1]/x",
        "https://user:pw@93.184.216.34/x", "https://93.184.216.34:8443/x", "https:///x", "ftp://93.184.216.34/x", "",
        "https://93.184.216.34/" + "x" * 1000, "https://93.184.216.34/\nx",
    ):
        with pytest.raises(UrlError):
            webpush.check_subscription(endpoint, P256DH, AUTH)
    for keys in (("", AUTH), (P256DH[:-4], AUTH), (P256DH[:-4] + "AAAA", AUTH), (P256DH, ""), (P256DH, "AAAA"), (P256DH, "ø")):
        with pytest.raises(UrlError):
            webpush.check_subscription(ENDPOINT, *keys)
    webpush.check_subscription(ENDPOINT + "?token=BQYAAA%3d%3d", P256DH, AUTH)  # as Microsoft's look
    # checked again when connecting (the address may have changed since)
    svc = make_service(ctx, channel="webpush")
    add(ctx, svc, "https://gotify/x")
    with pytest.raises(DeliveryError, match="private or local"):
        webpush.send(ctx, svc.id, "en", Message("T", "B", 5))


# --- pages


def test_offered_over_https_only(client, ctx):
    option = 'name="channel" value="webpush"'
    for url, offered in (
        ("", False), ("http://rnv.example.com", False), ("http://localhost.example.com", False),
        ("http://localhost:8000", True), ("https://rnv.example.com", True),
    ):
        ctx.settings.update({"public_base_url": url})
        assert (option in client.get("/new").text) is offered, url
    ctx.settings.update({"channel_webpush_enabled": False})
    assert option not in client.get("/new").text
    assert create(client, channel="webpush").status_code == 400


def test_connect_after_creating(client, ctx, https_site):
    assert create(client, channel="webpush").headers["location"] == "/created"
    svc = the_service(ctx)
    assert svc.channel == "webpush" and svc.gotify_token == ""
    page = client.get("/created").text
    assert f'data-webpush="{webpush.vapid_public_key(ctx.vapid_key)}"' in page and "No browser is connected yet" in page
    client.headers["user-agent"] = FIREFOX
    assert connect(client, "/created", **{"from": "created"}).headers["location"] == "/created"
    page = client.get("/created").text
    assert "Notifications are on in this browser." in page and "Firefox, Android" in page
    assert ENDPOINT not in page  # whoever has the address can disturb the browser
    assert connect(client).headers["location"] == "/manage#browsers"  # again: no second entry
    assert [(sub.endpoint, sub.p256dh, sub.auth) for sub in stored(ctx)] == [(ENDPOINT, P256DH, AUTH)]


def test_manage_browsers(client, ctx, https_site, monkeypatch):
    svc = make_service(ctx, serial=SERIAL, channel="webpush")
    other = make_service(ctx, channel="webpush", serial="ZZZZ-ZZZZ-ZZZZ-ZZZZ")
    add(ctx, other, ENDPOINT + "other")
    client.get(f"/m/{SERIAL}")
    assert "not connected yet" in client.get("/manage").text
    connect(client, endpoint="")
    assert "need JavaScript" in client.get("/manage").text
    connect(client, endpoint="https://127.0.0.1/x")
    assert "private or local network" in client.get("/manage").text
    monkeypatch.setattr(webpush, "MAX_BROWSERS", 1)
    connect(client)
    connect(client, endpoint=ENDPOINT + "2")
    assert "already has" in client.get("/manage").text
    foreign, mine = stored(ctx)
    assert (foreign.service_id, mine.service_id) == (other.id, svc.id)
    for number in (foreign.id, "x", "", "9" * 40, mine.id):  # only one's own
        client.post("/manage/webpush/remove", data={"id": number, "csrf_token": csrf(client, "/manage")})
    assert [sub.id for sub in stored(ctx)] == [foreign.id]


def test_only_for_services_with_this_channel(client, ctx, https_site):
    make_service(ctx, serial=SERIAL)
    client.get(f"/m/{SERIAL}")
    assert "data-webpush=" not in client.get("/manage").text
    assert connect(client).status_code == 400
    with ctx.db.session() as db:
        svc = db.scalar(select(Service))
        svc.channel, svc.status = "webpush", "suspended"
    assert connect(client).status_code == 400 and stored(ctx) == []


def test_subscriptions_go_with_the_channel_and_the_service(client, ctx, https_site):
    svc = make_service(ctx, serial=SERIAL, channel="webpush")
    add(ctx, svc)
    client.get(f"/m/{SERIAL}")
    data = {**FORM, "email": "user@example.com", "channel": "webpush", "csrf_token": csrf(client, "/manage")}
    client.post("/manage", data={**data, "label": "Renamed"})
    assert len(stored(ctx)) == 1
    client.post("/manage", data=data | {"channel": "gotify"})
    assert the_service(ctx).channel == "gotify" and stored(ctx) == []
    with ctx.db.session() as db:
        db.get(Service, svc.id).channel = "webpush"
    add(ctx, svc)
    with ctx.db.session() as db:
        browsers = export_data(db, "user@example.com")["services"][0]["delivery"]["browsers"]
    assert [(b["name"], b["endpoint"]) for b in browsers] == [("Firefox, Android", ENDPOINT)]
    client.post("/manage/delete", data={"confirm": "1", "csrf_token": csrf(client, "/manage")})
    assert the_service(ctx) is None and stored(ctx) == []


def test_admin_sees_and_tests_the_browsers(client, ctx, https_site):
    svc = make_service(ctx, channel="webpush")
    admin_login(client)
    page = f"/admin/services/{svc.id}"
    assert "no browser connected" in client.get(page).text
    response = client.post(f"{page}/action", data={"action": "test", "csrf_token": csrf(client, page)})
    assert "No browser is connected" in response.text
    add(ctx, svc)
    assert "Firefox, Android" in client.get(page).text
    client.post(page, data={**FORM, "email": "user@example.com", "csrf_token": csrf(client, page)})
    assert the_service(ctx).channel == "gotify" and stored(ctx) == []


def test_service_worker_is_served_at_the_root(client):
    response = client.get("/sw.js")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/javascript")
    assert response.headers["cache-control"] == "no-cache" and "showNotification" in response.text


def test_existing_databases_get_the_table(boot, ctx):
    with ctx.db.session() as db:
        db.execute(PushSubscription.__table__.delete())
    PushSubscription.__table__.drop(ctx.db.engine)
    database = Database(boot.database_url)
    database.create_all()
    with database.session() as db:
        assert db.scalars(select(PushSubscription)).all() == []
    database.dispose()


@pytest.mark.parametrize(("agent", "label"), [
    (FIREFOX, "Firefox, Android"),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36 Edg/143.0.0.0", "Edge, Windows"),
    ("Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Mobile Safari/537.36", "Chrome, Android"),
    ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.1 Mobile/15E148 Safari/604.1", "Safari, iPhone"),
    ("Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0", "Firefox, Linux"),
    ("curl/8", ""), ("", ""),
])
def test_browser_label(agent, label):
    assert webpush.browser_label(agent) == label
