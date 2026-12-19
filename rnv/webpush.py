"""Browser notifications (Web Push).

A browser that subscribes gets an address (endpoint) at its own push service – Google, Mozilla, Apple or
Microsoft – and a key pair. RNV encrypts every message for that browser (RFC 8291, ``aes128gcm``), signs the
request with this site's VAPID key (RFC 8292) and posts it to the endpoint. The push service can neither read
the message nor accept one from anybody else. ``static/sw.js`` shows it in the browser.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import struct
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from .models import PushSubscription, Service
from .notify import (
    SILENT_PRIORITY,
    BlockedAddress,
    DeliveryError,
    Message,
    UrlError,
    http_client,
    public_addresses,
    user_server,
)

if TYPE_CHECKING:
    from .context import AppContext
    from .settings import Settings

VAPID_STATE = "vapid_private_key"
MAX_BROWSERS = 10  # per service
MAX_ENDPOINT = 1000
RECORD_SIZE = 4096  # push services accept at most 4096 bytes: header, message, padding byte and tag
MAX_PAYLOAD = RECORD_SIZE - (16 + 4 + 1 + 65) - 1 - 16
TTL_SECONDS = 4 * 3600  # how long the push service keeps a message for a browser that is offline
TOKEN_SECONDS = 12 * 3600  # VAPID tokens may be valid for 24 hours at most
_CURVE = ec.SECP256R1()


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64url(text: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]*", text):
        raise ValueError("not base64url")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except binascii.Error as exc:
        raise ValueError("not base64url") from exc


def _point(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


# --- this site's key (VAPID)


def ensure_vapid_key(ctx: AppContext) -> str:
    """This site's private key, created on the first start. Browsers subscribe to its public key, so a new
    key would silently end every existing subscription: it stays in the database and its backups."""
    with ctx.db.session() as db:
        encoded = ctx.settings.get_state(db, VAPID_STATE)
        if not encoded:
            secret = ec.generate_private_key(_CURVE).private_numbers().private_value
            encoded = b64url(secret.to_bytes(32, "big"))
            ctx.settings.set_state(db, VAPID_STATE, encoded)
    return encoded


def _private_key(encoded: str) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int.from_bytes(unb64url(encoded), "big"), _CURVE)


def vapid_public_key(encoded: str) -> str:
    """The ``applicationServerKey`` that browsers subscribe with."""
    return b64url(_point(_private_key(encoded).public_key()))


def vapid_header(endpoint: str, encoded: str, subject: str, now: float | None = None) -> str:
    """The Authorization header: a short-lived token for this push service, signed with the site's key."""
    parts = urlsplit(endpoint)
    claims: dict[str, Any] = {
        "aud": f"{parts.scheme}://{parts.netloc}",
        "exp": int(time.time() if now is None else now) + TOKEN_SECONDS,
    }
    if subject:
        claims["sub"] = subject
    unsigned = ".".join(
        b64url(json.dumps(part, separators=(",", ":")).encode()) for part in ({"typ": "JWT", "alg": "ES256"}, claims)
    )
    key = _private_key(encoded)
    r, s = decode_dss_signature(key.sign(unsigned.encode(), ec.ECDSA(hashes.SHA256())))
    signature = b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={unsigned}.{signature}, k={b64url(_point(key.public_key()))}"


def vapid_subject(s: Settings) -> str:
    """Whom push services can contact about this site's messages: its address, else the contact email."""
    if s.public_base_url.startswith("https://"):
        return s.public_base_url
    return f"mailto:{s.contact_email}" if s.contact_email else ""


# --- messages


def _hkdf(secret: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(secret)


def encrypt(
    plaintext: bytes,
    p256dh: str,
    auth: str,
    *,
    salt: bytes | None = None,
    sender: ec.EllipticCurvePrivateKey | None = None,
) -> bytes:
    """The request body for one browser (RFC 8291). ``salt`` and ``sender`` are only given by the tests."""
    receiver_point = unb64url(p256dh)
    receiver = ec.EllipticCurvePublicKey.from_encoded_point(_CURVE, receiver_point)
    salt = salt or os.urandom(16)
    sender = sender or ec.generate_private_key(_CURVE)
    sender_point = _point(sender.public_key())
    shared = sender.exchange(ec.ECDH(), receiver)
    secret = _hkdf(shared, unb64url(auth), b"WebPush: info\x00" + receiver_point + sender_point, 32)
    key = _hkdf(secret, salt, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(secret, salt, b"Content-Encoding: nonce\x00", 12)
    header = salt + struct.pack("!IB", RECORD_SIZE, len(sender_point)) + sender_point
    return header + AESGCM(key).encrypt(nonce, plaintext + b"\x02", None)  # 0x02: the last (only) record


def payload(message: Message, lang: str) -> bytes:
    """What ``sw.js`` receives; a long text is cut so that it fits into one push message."""
    body = message.body
    while True:
        data = json.dumps(
            {
                "title": message.title[:250],
                "body": body,
                "url": message.url[:1000],  # opened by a tap; without one the service page
                "silent": message.priority <= SILENT_PRIORITY,
                "lang": lang,
            },
            ensure_ascii=False,
        ).encode()
        excess = len(data) - MAX_PAYLOAD
        if excess <= 0 or not body:
            return data
        body = body[: -max(1, excess // 4)]


class SubscriptionGone(Exception):
    """The browser has ended the subscription: notifications were switched off or its data was deleted."""


def post(
    subscription: PushSubscription,
    data: bytes,
    vapid_key: str,
    s: Settings,
    *,
    urgent: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> None:
    headers = {
        "Authorization": vapid_header(subscription.endpoint, vapid_key, vapid_subject(s)),
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "TTL": str(TTL_SECONDS),
        "Urgency": "high" if urgent else "normal",
    }
    service = "push"
    try:
        # The endpoint comes from the visitor's browser, so it is treated like any other address a user enters.
        with http_client(s.push_timeout_seconds, user_server(False, transport)) as client:
            response = client.post(
                subscription.endpoint, content=encrypt(data, subscription.p256dh, subscription.auth), headers=headers
            )
    except BlockedAddress as exc:
        raise DeliveryError(exc.error.template, **exc.error.params) from None
    except httpx.HTTPError as exc:
        raise DeliveryError(
            "Could not reach the {service} server ({error}).", service=service, error=exc.__class__.__name__
        ) from None
    if response.status_code in (404, 410):
        raise SubscriptionGone
    if response.status_code == 429:
        raise DeliveryError("The browser's push service is limiting the number of messages – please try again later.")
    if response.status_code >= 300:
        raise DeliveryError(
            "The {service} server answered with HTTP {status}.", service=service, status=response.status_code
        )


# --- subscriptions


def check_subscription(endpoint: str, p256dh: str, auth: str) -> None:
    """Refuse anything that is not a usable subscription; raises UrlError."""
    invalid = UrlError("This browser sent an invalid subscription – please try again.")
    try:
        parts = urlsplit(endpoint)
        port = parts.port
        if len(unb64url(auth)) != 16:
            raise invalid
        ec.EllipticCurvePublicKey.from_encoded_point(_CURVE, unb64url(p256dh))
    except ValueError:  # UrlError is one, too
        raise invalid from None
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or port not in (None, 443):
        raise invalid
    if len(endpoint) > MAX_ENDPOINT or not endpoint.isascii() or not endpoint.isprintable():
        raise invalid
    public_addresses(parts.hostname, 443)


def browser_label(user_agent: str) -> str:
    """"Firefox, Android" – lets owners tell their browsers apart; nothing else of the header is kept."""
    browsers = (
        ("Edg", "Edge"), ("OPR/", "Opera"), ("SamsungBrowser", "Samsung Internet"), ("Firefox", "Firefox"),
        ("FxiOS", "Firefox"), ("CriOS", "Chrome"), ("Chrome", "Chrome"), ("Safari", "Safari"),
    )
    systems = (
        ("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"),
        ("CrOS", "ChromeOS"), ("Mac OS", "Mac"), ("Linux", "Linux"),
    )
    found = [next((name for mark, name in names if mark in user_agent), "") for names in (browsers, systems)]
    return ", ".join(filter(None, found))


def subscriptions(db: Session, service_id: int | None) -> list[PushSubscription]:
    return list(
        db.scalars(
            select(PushSubscription).where(PushSubscription.service_id == service_id).order_by(PushSubscription.id)
        )
    )


def subscribe(db: Session, svc: Service, endpoint: str, p256dh: str, auth: str, label: str) -> bool:
    """Add a browser to a service, or renew its keys. Returns False when the service has too many."""
    known = db.scalar(
        select(PushSubscription).where(PushSubscription.service_id == svc.id, PushSubscription.endpoint == endpoint)
    )
    if known is None:
        count = select(func.count()).select_from(PushSubscription).where(PushSubscription.service_id == svc.id)
        if db.scalar(count) >= MAX_BROWSERS:
            return False
        db.add(PushSubscription(service_id=svc.id, endpoint=endpoint, p256dh=p256dh, auth=auth, label=label))
    else:
        known.p256dh, known.auth, known.label = p256dh, auth, label
    return True


def forget_browsers(db: Session, svc: Service) -> None:
    """For services that have switched to another channel (data minimisation)."""
    db.execute(delete(PushSubscription).where(PushSubscription.service_id == svc.id))


def send(
    ctx: AppContext, service_id: int | None, lang: str, message: Message, transport: httpx.BaseTransport | None = None
) -> None:
    """Send to every browser of a service. It counts as delivered when at least one push service took it."""
    s = ctx.settings.load()
    with ctx.db.session() as db:
        targets = subscriptions(db, service_id)
    data = payload(message, lang)
    delivered, gone, error = 0, [], None
    for subscription in targets:
        try:
            post(subscription, data, ctx.vapid_key, s, urgent=message.priority > 3, transport=transport)
            delivered += 1
        except SubscriptionGone:
            gone.append(subscription.endpoint)
        except DeliveryError as exc:
            error = exc
    if gone:  # for every service that this browser was subscribed to
        with ctx.db.session() as db:
            db.execute(delete(PushSubscription).where(PushSubscription.endpoint.in_(gone)))
    if not delivered:
        raise error or DeliveryError(
            "No browser is connected – open your service page in the browser that should show the notifications "
            "and turn them on there."
        )
