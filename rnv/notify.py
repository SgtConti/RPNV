"""Notification texts and delivery: email, ntfy, Telegram, Pushover, Discord and Gotify (browsers: ``webpush.py``)."""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode, urlsplit

import httpcore
import httpx

from . import __version__
from .i18n import Translator, reason_text, translate
from .rejseplan import Journey

if TYPE_CHECKING:
    from .context import AppContext
    from .models import Service
    from .settings import Settings

USER_AGENT = f"RNV/{__version__}"
TELEGRAM_API = "https://api.telegram.org"
PUSHOVER_API = "https://api.pushover.net/1/messages.json"
DISCORD_WEBHOOK_RE = re.compile(r"^https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/api/webhooks/\d{5,30}/[A-Za-z0-9_-]{20,100}$")


class LocalizedError(Exception):
    """An error whose message can be shown to users in their language."""

    def __init__(self, template: str, **params: Any) -> None:
        super().__init__(template.format(**params) if params else template)
        self.template = template
        self.params = params

    def text(self, lang: str) -> str:
        return translate(lang, self.template, **self.params)


class DeliveryError(LocalizedError):
    pass


class UrlError(LocalizedError, ValueError):
    pass


class BlockedAddress(Exception):
    """Raised while connecting when a user-supplied server resolves to a non-public address."""

    def __init__(self, error: UrlError) -> None:
        super().__init__(str(error))
        self.error = error


@dataclass(frozen=True)
class Message:
    title: str
    body: str
    priority: int  # 0–10, the Gotify scale
    url: str = ""  # opened when the notification is tapped (where the channel supports it)
    test: bool = False  # a test notification (counts towards the daily email limit)


@dataclass(frozen=True)
class Target:
    """How to reach a service's owner, detached from the database session."""

    service_id: int | None
    serial: str
    channel: str
    lang: str
    email: str
    label: str
    gotify_use_default: bool = False
    gotify_url: str = ""
    gotify_token: str = ""
    ntfy_use_default: bool = True
    ntfy_url: str = ""
    ntfy_topic: str = ""
    ntfy_token: str = ""
    telegram_chat_id: str = ""
    pushover_user: str = ""
    discord_webhook: str = ""

    @classmethod
    def of(cls, svc: Service) -> Target:
        return cls(
            service_id=svc.id,
            serial=svc.serial,
            channel=svc.channel,
            lang=svc.lang,
            email=svc.email,
            label=svc.display_name,
            gotify_use_default=svc.gotify_use_default,
            gotify_url=svc.gotify_url,
            gotify_token=svc.gotify_token,
            ntfy_use_default=svc.ntfy_use_default,
            ntfy_url=svc.ntfy_url,
            ntfy_topic=svc.ntfy_topic,
            ntfy_token=svc.ntfy_token,
            telegram_chat_id=svc.telegram_chat_id,
            pushover_user=svc.pushover_user,
            discord_webhook=svc.discord_webhook,
        )


Sender = Callable[[Target, Message, "Settings"], None]


def check_server_url(url: str, *, allow_private: bool) -> str:
    """Validate a user-supplied server URL (Gotify, ntfy); returns it without trailing slash.

    Unless ``allow_private`` is set, the host must resolve to public addresses
    only, so the public form cannot be used to reach internal services.
    """
    url = (url or "").strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise UrlError("Enter the server address, starting with https:// or http://.")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise UrlError("The server address must not contain credentials, ?query or #fragment parts.")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise UrlError("The server address contains an invalid port.") from None
    if not allow_private:
        public_addresses(parts.hostname, port)
    return url.rstrip("/")


def public_addresses(host: str, port: int) -> list[str]:
    """The addresses of ``host``; raises UrlError unless all of them are public."""
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        raise UrlError("The host name “{host}” could not be resolved.", host=host) from None
    addresses: list[str] = []
    for info in infos:
        address = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        if not address.is_global:
            raise UrlError("Servers on private or local network addresses are not allowed here.")
        if str(address) not in addresses:
            addresses.append(str(address))
    return addresses


class _PublicOnlyBackend(httpcore.SyncBackend):
    """Opens connections only to public addresses, checking the address that is actually used.

    Checking a host name first and letting httpx resolve it again for the connection
    would allow DNS rebinding: a name that is public for the check and 127.0.0.1 a
    moment later.
    """

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        try:
            addresses = public_addresses(host, port)
        except UrlError as exc:
            raise BlockedAddress(exc) from None
        error: Exception = httpcore.ConnectError(f"No address for {host}")
        for address in addresses:
            try:
                return super().connect_tcp(address, port, timeout, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc
        raise error


class _PublicOnlyTransport(httpx.HTTPTransport):
    def __init__(self) -> None:
        super().__init__()
        # httpx has no option for the network backend, so its connection pool is replaced
        # (tests/test_core.py checks that this keeps working with new httpx versions).
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(), network_backend=_PublicOnlyBackend()
        )


def http_client(timeout: float, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    return httpx.Client(
        timeout=timeout, transport=transport, follow_redirects=False, headers={"User-Agent": USER_AGENT}
    )


def user_server(allow_private: bool, transport: httpx.BaseTransport | None) -> httpx.BaseTransport | None:
    """Transport for a server URL entered by a user: public addresses only, unless private ones are allowed."""
    return transport if transport is not None or allow_private else _PublicOnlyTransport()


SILENT_PRIORITY = 2  # up to here a message arrives without a sound on every push channel


def ntfy_priority(priority: int) -> int:
    """Gotify scale 0–10 → ntfy 1–5."""
    return 1 if priority <= 1 else 2 if priority <= 3 else 3 if priority <= 6 else 4 if priority <= 8 else 5


def pushover_priority(priority: int) -> int:
    """Gotify scale 0–10 → Pushover -1…1 (emergency priority 2 is never used)."""
    return -1 if priority <= SILENT_PRIORITY else 0 if priority <= 6 else 1


# --- Gotify


def post_gotify(
    url: str,
    token: str,
    message: Message,
    *,
    timeout: float = 10,
    markdown: bool = False,
    allow_private: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> None:
    if not url or not token:
        raise DeliveryError("No Gotify server or application token is configured for this service.")
    try:
        base = check_server_url(url, allow_private=allow_private)
    except UrlError as exc:
        raise DeliveryError(exc.template, **exc.params) from None
    payload: dict[str, Any] = {"title": message.title[:250], "message": message.body[:5000], "priority": message.priority}
    extras: dict[str, Any] = {}
    if markdown:
        extras["client::display"] = {"contentType": "text/markdown"}
    if message.url:
        extras["client::notification"] = {"click": {"url": message.url}}
    if extras:
        payload["extras"] = extras
    try:
        with http_client(timeout, user_server(allow_private, transport)) as client:
            response = client.post(f"{base}/message", json=payload, headers={"X-Gotify-Key": token})
    except BlockedAddress as exc:
        raise DeliveryError(exc.error.template, **exc.error.params) from None
    except httpx.HTTPError as exc:
        raise DeliveryError("Could not reach the {service} server ({error}).", service="Gotify", error=exc.__class__.__name__) from None
    if response.status_code in (401, 403):
        raise DeliveryError("The Gotify server rejected the application token.")
    if response.status_code >= 300:
        raise DeliveryError("The {service} server answered with HTTP {status}.", service="Gotify", status=response.status_code)


def send_gotify(target: Target, message: Message, s: Settings, transport: httpx.BaseTransport | None = None) -> None:
    if target.gotify_use_default and s.gotify_default_url:
        url, allow_private = s.gotify_default_url, True  # configured by the admin, so trusted
    else:
        url, allow_private = target.gotify_url, bool(s.allow_private_addresses)
    post_gotify(
        url,
        target.gotify_token,
        message,
        timeout=s.push_timeout_seconds,
        markdown=s.gotify_markdown,
        allow_private=allow_private,
        transport=transport,
    )


# --- ntfy


def send_ntfy(target: Target, message: Message, s: Settings, transport: httpx.BaseTransport | None = None) -> None:
    if target.ntfy_use_default:
        url, allow_private, token = s.ntfy_default_url, True, target.ntfy_token or s.ntfy_default_token
    else:
        url, allow_private, token = target.ntfy_url, bool(s.allow_private_addresses), target.ntfy_token
    if not url or not target.ntfy_topic:
        raise DeliveryError("No ntfy server or topic is configured for this service.")
    try:
        base = check_server_url(url, allow_private=allow_private)
    except UrlError as exc:
        raise DeliveryError(exc.template, **exc.params) from None
    payload = {
        "topic": target.ntfy_topic,
        "title": message.title[:250],
        "message": message.body[:4000],
        "priority": ntfy_priority(message.priority),
    }
    if message.url:
        payload["click"] = message.url
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        with http_client(s.push_timeout_seconds, user_server(allow_private, transport)) as client:
            response = client.post(f"{base}/", json=payload, headers=headers)
    except BlockedAddress as exc:
        raise DeliveryError(exc.error.template, **exc.error.params) from None
    except httpx.HTTPError as exc:
        raise DeliveryError("Could not reach the {service} server ({error}).", service="ntfy", error=exc.__class__.__name__) from None
    if response.status_code in (401, 403):
        raise DeliveryError("The ntfy server refused the message – the topic may need an access token.")
    if response.status_code == 429:
        raise DeliveryError("The ntfy server is limiting the number of messages – please try again later.")
    if response.status_code >= 300:
        raise DeliveryError("The {service} server answered with HTTP {status}.", service="ntfy", status=response.status_code)


# --- Telegram


class TelegramError(Exception):
    def __init__(self, message: str, code: int = 0) -> None:
        super().__init__(message)
        self.code = code


class TelegramBot:
    """Minimal Telegram Bot API client (the token is part of every URL and never logged)."""

    def __init__(self, token: str, *, timeout: float = 15, transport: httpx.BaseTransport | None = None) -> None:
        self._token = token
        self._timeout = timeout
        self._transport = transport

    def call(self, method: str, *, wait: float = 0, **params: Any) -> Any:
        """``wait``: extra HTTP timeout for long polling."""
        try:
            with http_client(self._timeout + wait, self._transport) as client:
                response = client.post(f"{TELEGRAM_API}/bot{self._token}/{method}", json=params)
        except httpx.HTTPError as exc:
            raise TelegramError(f"Could not reach Telegram ({exc.__class__.__name__}).") from None
        try:
            data = response.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict) or not data.get("ok"):
            description = data.get("description") if isinstance(data, dict) else None
            code = data.get("error_code") if isinstance(data, dict) else None
            text = str(description or f"HTTP {response.status_code}").replace(self._token, "***")
            raise TelegramError(text, int(code or response.status_code))
        return data.get("result")

    def get_me(self) -> dict[str, Any]:
        return self.call("getMe")

    def send_message(self, chat_id: str, text: str, *, silent: bool = False) -> None:
        self.call(
            "sendMessage", chat_id=chat_id, text=text[:4096], disable_web_page_preview=True, disable_notification=silent
        )

    def get_updates(self, offset: int, timeout: int = 25) -> list[dict[str, Any]]:
        return self.call("getUpdates", wait=timeout, timeout=timeout, offset=offset, allowed_updates=["message"]) or []


def send_telegram(target: Target, message: Message, s: Settings, transport: httpx.BaseTransport | None = None) -> None:
    if not s.telegram_bot_token:
        raise DeliveryError("Telegram is not configured on this site.")
    if not target.telegram_chat_id:
        raise DeliveryError("Telegram is not connected yet – open the connect link on your service page.")
    bot = TelegramBot(s.telegram_bot_token, timeout=s.push_timeout_seconds, transport=transport)
    try:
        bot.send_message(target.telegram_chat_id, f"{message.title}\n\n{message.body}", silent=message.priority <= SILENT_PRIORITY)
    except TelegramError as exc:
        if exc.code == 403:
            raise DeliveryError("Telegram refused the message – the bot was blocked or the chat was closed.") from None
        raise DeliveryError("Telegram reported an error: {error}", error=str(exc)) from None


# --- Pushover


def send_pushover(target: Target, message: Message, s: Settings, transport: httpx.BaseTransport | None = None) -> None:
    if not s.pushover_app_token:
        raise DeliveryError("Pushover is not configured on this site.")
    data = {
        "token": s.pushover_app_token,
        "user": target.pushover_user,
        "title": message.title[:250],
        "message": message.body[:1024],
        "priority": pushover_priority(message.priority),
    }
    if message.url:
        data.update(url=message.url[:512], url_title=translate(target.lang, "Other connections"))
    try:
        with http_client(s.push_timeout_seconds, transport) as client:
            response = client.post(PUSHOVER_API, data=data)
    except httpx.HTTPError as exc:
        raise DeliveryError("Could not reach the {service} server ({error}).", service="Pushover", error=exc.__class__.__name__) from None
    if response.status_code == 200:
        return
    try:
        errors = response.json().get("errors") or []
    except (ValueError, AttributeError):
        errors = []
    if 400 <= response.status_code < 500:
        detail = "; ".join(str(e) for e in errors) or f"HTTP {response.status_code}"
        raise DeliveryError("Pushover rejected the message: {error}", error=detail)
    raise DeliveryError("The {service} server answered with HTTP {status}.", service="Pushover", status=response.status_code)


# --- Discord


def discord_color(priority: int) -> int:
    return 0xD83C3E if priority >= 8 else 0xE8A317 if priority >= 4 else 0x2E9E5B


def send_discord(target: Target, message: Message, s: Settings, transport: httpx.BaseTransport | None = None) -> None:
    # Only discord.com webhook URLs are accepted, so this cannot reach other hosts.
    if not DISCORD_WEBHOOK_RE.match(target.discord_webhook):
        raise DeliveryError("No valid Discord webhook is configured for this service.")
    embed: dict[str, Any] = {
        "title": message.title[:256],
        "description": message.body[:4096],
        "color": discord_color(message.priority),
    }
    if message.url:
        embed["url"] = message.url
    payload: dict[str, Any] = {"username": s.site_name[:80], "embeds": [embed], "allowed_mentions": {"parse": []}}
    if message.priority <= SILENT_PRIORITY:
        payload["flags"] = 1 << 12  # SUPPRESS_NOTIFICATIONS
    try:
        with http_client(s.push_timeout_seconds, transport) as client:
            response = client.post(target.discord_webhook, json=payload)
    except httpx.HTTPError as exc:
        raise DeliveryError("Could not reach the {service} server ({error}).", service="Discord", error=exc.__class__.__name__) from None
    if response.status_code in (401, 403, 404):
        raise DeliveryError("Discord rejected the webhook – it may have been deleted. Create a new one and save it on your service page.")
    if response.status_code == 429:
        raise DeliveryError("Discord is limiting the number of messages – please try again later.")
    if response.status_code >= 300:
        raise DeliveryError("The {service} server answered with HTTP {status}.", service="Discord", status=response.status_code)


# --- dispatch


class Notifier:
    """Sends a message over a target's channel. Senders can be replaced (tests)."""

    def __init__(self, ctx: AppContext, senders: Mapping[str, Sender] | None = None) -> None:
        self.ctx = ctx
        self.senders: dict[str, Sender] = {
            "email": self._send_email,
            "webpush": self._send_webpush,
            "ntfy": send_ntfy,
            "telegram": send_telegram,
            "pushover": send_pushover,
            "discord": send_discord,
            "gotify": send_gotify,
        }
        self.senders.update(senders or {})

    def send(self, target: Target, message: Message) -> None:
        sender = self.senders.get(target.channel)
        if sender is None:
            raise DeliveryError("Unknown delivery channel “{channel}”.", channel=target.channel)
        sender(target, message, self.ctx.settings.load())

    def _send_webpush(self, target: Target, message: Message, s: Settings) -> None:
        from . import webpush  # imports this module

        webpush.send(self.ctx, target.service_id, target.lang, message)

    def _send_email(self, target: Target, message: Message, s: Settings) -> None:
        if not s.smtp_configured:
            raise DeliveryError("Email is not configured on this site.")
        with self.ctx.db.session() as db:
            self.ctx.mailer.enqueue(
                db,
                "notification",
                target.email,
                kind="test" if message.test else None,
                lang=target.lang,
                service_id=target.service_id,
                title=message.title,
                body=message.body,
                serial=target.serial,
                manage_url=s.public_url(f"/m/{target.serial}"),
            )


# --- texts

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def render_template(template: str, values: dict[str, Any]) -> str:
    """Replace ``{name}`` placeholders; unknown names are left untouched."""
    return _PLACEHOLDER.sub(lambda m: str(values[m[1]]) if m[1] in values else m[0], template)


def _hhmm(value: datetime | None) -> str:
    return f"{value:%H:%M}" if value else "?"


def search_url(base: str, origin: str, destination: str, when: datetime) -> str:
    """A prefilled journey search on the Rejseplanen website ("intelligent link"); "" without a base URL."""
    if not base:
        return ""
    params = {
        "S": origin,
        "Z": destination,
        "date": f"{when:%d.%m.%Y}",
        "time": f"{when:%H:%M}",
        "timeSel": "depart",
    }
    return f"{base}?{urlencode(params, quote_via=quote)}"


def alternatives_line(url: str, lang: str) -> str:
    return ("\n\n" + translate(lang, "Other connections: {url}", url=url)) if url else ""


def delay_text(journey: Journey, delay: int, lang: str, *, en_route: bool) -> str:
    """The delay for a title, saying where it applies: somebody who reads "+5 min" may come 5 minutes
    later for a train that leaves on time and only arrives late."""
    t = Translator(lang)
    dep = max(0, journey.dep_delay) if journey.rt_dep else None
    arr = max(0, journey.arr_delay) if journey.rt_arr and journey.planned_arr else None
    if en_route:
        if arr is None:
            return f"+{delay} min"
        when = _hhmm(journey.expected_arr)
        if not arr:
            return t("En route, arrives {time} (on time)", time=when)
        return t("En route, arrives {time} (+{delay} min)", time=when, delay=arr)
    if dep is None:
        return t("Arrives +{delay} min", delay=arr) if arr is not None else f"+{delay} min"
    if arr is None:
        return t("Departs +{delay} min", delay=delay)
    if dep == arr:
        return f"+{delay} min"
    if not dep:
        return t("Departs on time, arrives +{delay} min", delay=arr)
    if not arr:
        return t("Departs +{delay} min, arrives on time", delay=dep)
    return t("Departs +{dep}, arrives +{arr} min", dep=dep, arr=arr)


def journey_values(
    journey: Journey,
    *,
    origin: str,
    destination: str,
    label: str,
    serial: str,
    delay: int,
    lang: str = "en",
    search_base: str = "",
    en_route: bool = False,
) -> dict[str, Any]:
    route = f"{origin} → {destination}"
    url = search_url(search_base, origin, destination, journey.planned_dep)
    return {
        "train": journey.name,
        "category": journey.category,
        "direction": journey.direction or destination,
        "origin": origin,
        "destination": destination,
        "route": route,
        "label": label or route,
        "date": f"{journey.planned_dep:%d.%m.%Y}",
        "dep_planned": _hhmm(journey.planned_dep),
        "dep_expected": _hhmm(journey.expected_dep),
        "dep_delay": max(0, journey.dep_delay),
        "arr_planned": _hhmm(journey.planned_arr),
        "arr_expected": _hhmm(journey.expected_arr),
        "arr_delay": max(0, journey.arr_delay),
        "delay": max(0, delay),
        "delay_text": delay_text(journey, max(0, delay), lang, en_route=en_route),
        "track": journey.dep_track_label or "?",
        "status_text": reason_text(journey.cancel_reason, journey.cancel_detail, lang),
        "messages": ("\n\n" + "\n".join(journey.messages)) if journey.messages else "",
        "search_url": url,
        "alternatives": alternatives_line(url, lang),
        "serial": serial,
        "en_route": en_route,  # for summary lines
    }


def _template(s: Settings, name: str, lang: str) -> str:
    return getattr(s, f"tpl_{name}_da" if lang == "da" else f"tpl_{name}")


def _priority(kind: str, s: Settings, quiet: bool = False) -> int:
    priority = {
        "cancelled": s.priority_cancelled,
        "delayed": s.priority_delayed,
        "recovered": s.priority_recovered,
    }.get(kind, s.priority_delayed)
    return min(priority, s.priority_en_route) if quiet else priority


def compose(kind: str, values: dict[str, Any], s: Settings, lang: str = "en", *, quiet: bool = False) -> Message:
    title = render_template(_template(s, f"{kind}_title", lang), values)
    body = render_template(_template(s, f"{kind}_message", lang), values)
    url = values.get("search_url", "") if kind != "recovered" else ""
    return Message(title=title, body=body, priority=_priority(kind, s, quiet), url=url)


def summary_line(kind: str, values: dict[str, Any], lang: str = "en") -> str:
    t = Translator(lang)
    head = f"{values['dep_planned']} {values['train']}"
    if kind == "cancelled":
        return f"❌ {head}: {values['status_text']}"
    if kind == "delayed":
        if values.get("en_route"):  # the departure is history: say when it arrives (as in single alerts)
            return f"⚠️ {head}: {values['delay_text']}"
        detail = t(
            "+{delay} min (dep. {dep}, arr. {arr})",
            delay=values["delay"],
            dep=values["dep_expected"],
            arr=values["arr_expected"],
        )
        return f"⚠️ {head}: {detail}"
    return f"✅ {head}: " + t("back on schedule")


def compose_summary(
    items: list[tuple[str, dict[str, Any]]],
    *,
    route: str,
    label: str,
    s: Settings,
    lang: str = "en",
    quiet: bool = False,
) -> Message:
    """One message about several trains (a single one gets its usual message)."""
    if len(items) == 1:
        return compose(*items[0], s, lang, quiet=quiet)
    affected = [item for kind, item in items if kind != "recovered"]
    worst = max((item["delay"] for kind, item in items if kind == "delayed"), default=0)
    values = {
        "count": len(items),
        "worst": translate(lang, ", up to +{delay} min", delay=worst) if worst else "",
        "route": route,
        "label": label or route,
    }
    title = render_template(_template(s, "summary_title" if affected else "summary_recovered_title", lang), values)
    body = "\n".join(summary_line(kind, item, lang) for kind, item in items)
    # one search link, from the first disrupted train on
    url = next((item.get("search_url", "") for item in affected), "")
    body += alternatives_line(url, lang)
    return Message(title=title, body=body, priority=max(_priority(kind, s, quiet) for kind, _ in items), url=url)


def test_message(s: Settings, label: str, lang: str = "en") -> Message:
    t = Translator(lang)
    return Message(
        title="🔔 " + t("{site}: test notification", site=s.site_name),
        body=t(
            "Notifications for “{label}” are working. You will be notified about cancellations and delays here.",
            label=label,
        ),
        priority=s.priority_delayed,
        test=True,
    )
