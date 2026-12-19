"""Parsing and validation of the service form (shared by public and admin pages)."""

from __future__ import annotations

import re
import secrets
from typing import TYPE_CHECKING, Any

from starlette.datastructures import FormData

from ..i18n import LANG_CODES, Translator
from ..notify import DISCORD_WEBHOOK_RE, UrlError, check_server_url
from ..rejseplan import ALL_PRODUCTS, TRAIN_PRODUCTS, RejseplanError
from ..settings import Settings
from ..stationlist import fold
from ..stations import lookup_station, resolve_station
from ..timeutil import WEEKDAYS_MASK, minutes_of, parse_hhmm
from ..validators import HHMM_RE, is_email, normalize_email

if TYPE_CHECKING:
    from ..context import AppContext
    from ..models import Service

DELAY_BASES = (
    ("either", "Departure or arrival"),
    ("departure", "Departure only"),
    ("arrival", "Arrival only"),
)
EDITABLE_FIELDS = (
    "label",
    "lang",
    "origin_id",
    "origin_name",
    "dest_id",
    "dest_name",
    "mode",
    "max_changes",
    "products",
    "days",
    "window_start",
    "window_end",
    "return_enabled",
    "return_start",
    "return_end",
    "lead_minutes",
    "delay_threshold",
    "delay_step",
    "delay_basis",
    "notify_cancellations",
    "notify_delays",
    "notify_recovery",
    "channel",
    "gotify_use_default",
    "gotify_url",
    "ntfy_use_default",
    "ntfy_url",
    "ntfy_topic",
    "pushover_user",
)
SECRET_FIELDS = ("gotify_token", "ntfy_token", "discord_webhook")  # left empty when editing = keep
# Changing these invalidates what was observed/notified so far.
ROUTE_FIELDS = frozenset(
    {"origin_id", "dest_id", "mode", "max_changes", "products", "window_start", "window_end", "return_enabled",
     "return_start", "return_end", "delay_threshold", "delay_basis"}
)
# Credentials of channels that are not in use are removed (data minimisation).
CHANNEL_FIELDS = {
    "gotify": {"gotify_use_default": False, "gotify_url": "", "gotify_token": ""},
    "ntfy": {"ntfy_use_default": True, "ntfy_url": "", "ntfy_topic": "", "ntfy_token": ""},
    "telegram": {"telegram_chat_id": "", "telegram_link_code": None, "telegram_link_expires_at": None},
    "pushover": {"pushover_user": ""},
    "discord": {"discord_webhook": ""},
}
_STATION_ID_RE = re.compile(r"^[0-9A-Za-z_.:-]{1,64}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._\-]{5,200}$")
_TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
_PUSHOVER_RE = re.compile(r"^[A-Za-z0-9]{30}$")


def suggest_ntfy_topic() -> str:
    """A hard-to-guess topic: on public ntfy servers the topic name is the only protection."""
    return f"rnv-{secrets.token_hex(6)}"


def offered_channels(s: Settings, existing: Service | None = None) -> list[str]:
    channels = s.available_channels
    if existing is not None and existing.channel not in channels:
        channels = [*channels, existing.channel]  # keep showing a channel the admin has switched off
    return channels


def default_values(s: Settings, lang: str) -> dict[str, Any]:
    channels = s.available_channels
    channel = s.default_channel if s.default_channel in channels else (channels[0] if channels else "email")
    return {
        "label": "",
        "email": "",
        "lang": lang,
        "origin_id": "",
        "origin_name": "",
        "dest_id": "",
        "dest_name": "",
        "mode": "direct",
        "max_changes": 1,
        "products": TRAIN_PRODUCTS,
        "days": WEEKDAYS_MASK,
        "window_start": "07:00",
        "window_end": "09:00",
        "return_enabled": False,
        "return_start": "15:30",
        "return_end": "17:30",
        "lead_minutes": s.clamp_lead(s.default_lead_minutes),
        "delay_threshold": s.clamp_threshold(s.default_delay_threshold),
        "delay_step": s.clamp_step(s.renotify_step_minutes),
        "delay_basis": "either",
        "notify_cancellations": True,
        "notify_delays": True,
        "notify_recovery": True,
        "channel": channel,
        "gotify_use_default": bool(s.gotify_default_url),
        "gotify_url": "",
        "gotify_token": "",
        "ntfy_use_default": True,
        "ntfy_url": "",
        "ntfy_topic": suggest_ntfy_topic(),
        "ntfy_token": "",
        "pushover_user": "",
        "discord_webhook": "",
    }


def service_values(svc: Service) -> dict[str, Any]:
    values = {name: getattr(svc, name) for name in EDITABLE_FIELDS}
    values["email"] = svc.email
    for name in SECRET_FIELDS:
        values[name] = ""
    if not values["ntfy_topic"]:
        values["ntfy_topic"] = suggest_ntfy_topic()  # offered in case the owner switches to ntfy
    return values


def _int(form: FormData, name: str, default: int) -> int | None:
    raw = str(form.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return None


def _window(
    form: FormData, values: dict[str, Any], errors: dict[str, str], prefix: str, s: Settings, t: Translator, check: bool
) -> None:
    start_raw = str(form.get(f"{prefix}_start") or "").strip()
    end_raw = str(form.get(f"{prefix}_end") or "").strip()
    start = parse_hhmm(start_raw) if HHMM_RE.match(start_raw) else None
    end = parse_hhmm(end_raw) if HHMM_RE.match(end_raw) else None
    values[f"{prefix}_start"] = f"{start:%H:%M}" if start else ("" if not check else start_raw)
    values[f"{prefix}_end"] = f"{end:%H:%M}" if end else ("" if not check else end_raw)
    if not check:
        return
    if start is None or end is None:
        errors[prefix] = t("Enter both times as HH:MM.")
        return
    length = (minutes_of(end) - minutes_of(start)) % 1440  # an end before the start is after midnight
    if length == 0:
        errors[prefix] = t("The start and end time must differ.")
    elif length > s.max_window_minutes:
        errors[prefix] = t("A time window can be at most {minutes} minutes long.", minutes=s.max_window_minutes)


def _station(
    form: FormData,
    values: dict[str, Any],
    errors: dict[str, str],
    prefix: str,
    ctx: AppContext,
    t: Translator,
    existing: Service | None,
) -> None:
    name = " ".join(str(form.get(f"{prefix}_name") or "").split())[:120]
    station_id = str(form.get(f"{prefix}_id") or "").strip()[:64]
    values[f"{prefix}_name"], values[f"{prefix}_id"] = name, station_id
    if not name:
        errors[prefix] = t("Choose the departure station.") if prefix == "origin" else t("Choose the destination.")
        return
    if station_id and _STATION_ID_RE.match(station_id):
        # The name always comes from the station list (or the API's results), never from the form. A name
        # that does not belong to the id was typed over a picked station (e.g. without JavaScript): look it up.
        known = lookup_station(ctx, station_id)
        if known is not None and fold(known["name"]) == fold(name):
            values[f"{prefix}_name"] = known["name"]
            return
        before = (getattr(existing, f"{prefix}_id"), getattr(existing, f"{prefix}_name")) if existing else None
        if before == (station_id, name):
            return  # unchanged
    elif existing is not None and name == getattr(existing, f"{prefix}_name"):
        values[f"{prefix}_id"] = getattr(existing, f"{prefix}_id")
        return
    try:
        match = resolve_station(ctx, name)  # no suggestion was picked (e.g. JavaScript disabled)
    except RejseplanError:
        errors[prefix] = t("Station search is unavailable right now – please try again later.")
        return
    if match is None:
        errors[prefix] = t("Pick the station from the suggestions.")
        return
    values[f"{prefix}_id"], values[f"{prefix}_name"] = match["id"], match["name"]


def _server_url(value: str, errors: dict[str, str], key: str, s: Settings, t: Translator) -> str:
    try:
        return check_server_url(value, allow_private=s.allow_private_addresses)
    except UrlError as exc:
        errors[key] = exc.text(t.lang)
        return value


def _gotify(form, values, errors, s: Settings, t: Translator, existing, check: bool) -> None:
    use_default = bool(s.gotify_default_url) and (
        form.get("gotify_server") == "default" or not s.gotify_allow_custom_server
    )
    values["gotify_use_default"] = use_default
    values["gotify_url"] = "" if use_default else str(form.get("gotify_url") or "").strip()[:300]
    token = str(form.get("gotify_token") or "").strip()
    values["gotify_token"] = token
    if not check:
        return
    if not use_default:
        if not s.gotify_allow_custom_server:
            errors["gotify_url"] = t("No Gotify server is available – please contact the administrator.")
        else:
            values["gotify_url"] = _server_url(values["gotify_url"], errors, "gotify_url", s, t)
    if token:
        if not _TOKEN_RE.match(token):
            errors["gotify_token"] = t("That does not look like a Gotify application token.")
    elif existing is None or existing.channel != "gotify" or not existing.gotify_token:
        errors["gotify_token"] = t("Enter the application token from your Gotify server.")
    elif (existing.gotify_use_default, existing.gotify_url) != (values["gotify_use_default"], values["gotify_url"]):
        # Otherwise anybody with the serial could point the service at their own server and collect the token.
        errors["gotify_token"] = t(
            "A saved token is only sent to the server it was entered for – enter it again when you change the server."
        )


def _ntfy(form, values, errors, s: Settings, t: Translator, existing, check: bool) -> None:
    use_default = bool(s.ntfy_default_url) and (
        form.get("ntfy_server") != "custom" or not s.ntfy_allow_custom_server
    )
    values["ntfy_use_default"] = use_default
    values["ntfy_url"] = "" if use_default else str(form.get("ntfy_url") or "").strip()[:300]
    values["ntfy_topic"] = str(form.get("ntfy_topic") or "").strip()[:64]
    values["ntfy_token"] = str(form.get("ntfy_token") or "").strip()[:200]
    if not check:
        return
    if not use_default:
        if not s.ntfy_allow_custom_server:
            errors["ntfy_url"] = t("Only this site's ntfy server can be used.")
        else:
            values["ntfy_url"] = _server_url(values["ntfy_url"], errors, "ntfy_url", s, t)
    if not _TOPIC_RE.match(values["ntfy_topic"]):
        errors["ntfy_topic"] = t("Use 6–64 letters, digits, - or _ for the topic.")
    if values["ntfy_token"]:
        if not _TOKEN_RE.match(values["ntfy_token"]):
            errors["ntfy_token"] = t("That does not look like an ntfy access token.")
    elif (
        existing is not None
        and existing.channel == "ntfy"
        and existing.ntfy_token
        and (existing.ntfy_use_default, existing.ntfy_url) != (values["ntfy_use_default"], values["ntfy_url"])
    ):
        values["clear_secrets"] = {"ntfy_token"}  # the token is optional: drop it instead of sending it elsewhere


def _discord(form, values, errors, t: Translator, existing, check: bool) -> None:
    values["discord_webhook"] = webhook = str(form.get("discord_webhook") or "").strip()[:200]
    if not check:
        return
    if webhook:
        if not DISCORD_WEBHOOK_RE.match(webhook):
            errors["discord_webhook"] = t("That does not look like a Discord webhook URL (https://discord.com/api/webhooks/…).")
    elif existing is None or existing.channel != "discord" or not existing.discord_webhook:
        errors["discord_webhook"] = t("Paste the webhook URL from your Discord channel settings.")


def _pushover(form, values, errors, t: Translator, check: bool) -> None:
    values["pushover_user"] = str(form.get("pushover_user") or "").strip()[:40]
    if check and not _PUSHOVER_RE.match(values["pushover_user"]):
        errors["pushover_user"] = t("Enter your Pushover user key (30 letters and digits).")


def parse_service_form(
    form: FormData, s: Settings, ctx: AppContext, t: Translator, *, existing: Service | None = None
) -> tuple[dict[str, Any], dict[str, str]]:
    """Returns (values, errors). ``values`` is safe to re-display when there are errors."""
    values: dict[str, Any] = {}
    errors: dict[str, str] = {}

    values["label"] = " ".join(str(form.get("label") or "").split())[:60]
    values["email"] = normalize_email(str(form.get("email") or ""))
    if not is_email(values["email"]):
        errors["email"] = t("Enter a valid email address.")
    lang = str(form.get("lang") or "")
    values["lang"] = lang if lang in LANG_CODES else t.lang

    _station(form, values, errors, "origin", ctx, t, existing)
    _station(form, values, errors, "dest", ctx, t, existing)
    if "origin" not in errors and "dest" not in errors and values["origin_id"] == values["dest_id"]:
        errors["dest"] = t("The destination must differ from the departure station.")

    values["mode"] = "changes" if form.get("mode") == "changes" else "direct"
    max_changes = _int(form, "max_changes", 1)
    values["max_changes"] = max_changes if max_changes in (1, 2, 3) else 1
    if values["mode"] == "changes" and max_changes not in (1, 2, 3):
        errors["max_changes"] = t("Choose between 1 and 3 changes.")

    products = 0
    for raw in form.getlist("products"):
        try:
            products |= int(raw)
        except ValueError:
            continue
    values["products"] = products & ALL_PRODUCTS
    if not values["products"]:
        errors["products"] = t("Choose at least one kind of train.")

    days = 0
    for raw in form.getlist("days"):
        if str(raw).isdigit() and 0 <= int(raw) <= 6:
            days |= 1 << int(raw)
    values["days"] = days
    if not days:
        errors["days"] = t("Choose at least one weekday.")

    _window(form, values, errors, "window", s, t, check=True)
    values["return_enabled"] = bool(form.get("return_enabled"))
    _window(form, values, errors, "return", s, t, check=values["return_enabled"])

    default_lead = s.clamp_lead(s.default_lead_minutes)
    lead = _int(form, "lead_minutes", default_lead)
    values["lead_minutes"] = lead if lead is not None else default_lead
    if lead is None or not 0 <= lead <= s.max_lead_minutes:
        errors["lead_minutes"] = t("Enter 0–{maximum} minutes.", maximum=s.max_lead_minutes)

    default_threshold = s.clamp_threshold(s.default_delay_threshold)
    threshold = _int(form, "delay_threshold", default_threshold)
    values["delay_threshold"] = threshold if threshold is not None else default_threshold
    if threshold is None or not s.min_delay_threshold <= threshold <= s.max_delay_threshold:
        errors["delay_threshold"] = t(
            "Enter {minimum}–{maximum} minutes.", minimum=s.min_delay_threshold, maximum=s.max_delay_threshold
        )

    # A form without the field (e.g. opened before it existed) keeps the service's own step.
    default_step = existing.delay_step if existing is not None else s.clamp_step(s.renotify_step_minutes)
    step = _int(form, "delay_step", default_step)
    values["delay_step"] = step if step is not None else default_step
    if step is None or not s.min_renotify_step_minutes <= step <= s.max_delay_step:
        errors["delay_step"] = t(
            "Enter {minimum}–{maximum} minutes.", minimum=s.min_renotify_step_minutes, maximum=s.max_delay_step
        )

    basis = str(form.get("delay_basis") or "")
    values["delay_basis"] = basis if basis in {key for key, _ in DELAY_BASES} else "either"
    for flag in ("notify_cancellations", "notify_delays", "notify_recovery"):
        values[flag] = bool(form.get(flag))
    if not (values["notify_cancellations"] or values["notify_delays"]):
        errors["notify"] = t("Choose cancellations, delays or both.")

    offered = offered_channels(s, existing)
    channel = str(form.get("channel") or "")
    if channel not in offered:
        errors["channel"] = (
            t("Choose how you want to be notified.")
            if offered
            else t("No notification channel is available right now – please contact the administrator.")
        )
        channel = offered[0] if offered else "email"
    values["channel"] = channel
    _gotify(form, values, errors, s, t, existing, check=channel == "gotify")
    _ntfy(form, values, errors, s, t, existing, check=channel == "ntfy")
    _pushover(form, values, errors, t, check=channel == "pushover")
    _discord(form, values, errors, t, existing, check=channel == "discord")
    return values, errors


def apply_values(svc: Service, values: dict[str, Any]) -> set[str]:
    """Copy validated values onto a service; returns the names of changed fields."""
    changed = set()
    for name in EDITABLE_FIELDS:
        if name in values and getattr(svc, name) != values[name]:
            setattr(svc, name, values[name])
            changed.add(name)
    for name in SECRET_FIELDS:
        if values.get(name) and values[name] != getattr(svc, name):
            setattr(svc, name, values[name])
            changed.add(name)
    for name in values.get("clear_secrets", ()):
        if getattr(svc, name):
            setattr(svc, name, "")
            changed.add(name)
    for channel, fields in CHANNEL_FIELDS.items():
        if channel != svc.channel:
            for name, empty in fields.items():
                setattr(svc, name, empty)
    return changed


FIELD_LABELS = {
    "label": "name",
    "lang": "language",
    "origin_id": "departure station",
    "dest_id": "destination",
    "mode": "connection type",
    "max_changes": "number of changes",
    "products": "train types",
    "days": "days",
    "window_start": "time window",
    "window_end": "time window",
    "return_enabled": "return journey",
    "return_start": "return time window",
    "return_end": "return time window",
    "lead_minutes": "lead time",
    "delay_threshold": "delay threshold",
    "delay_step": "delay updates",
    "delay_basis": "delay measurement",
    "notify_cancellations": "alert types",
    "notify_delays": "alert types",
    "notify_recovery": "alert types",
    "channel": "notification channel",
    "gotify_use_default": "Gotify server",
    "gotify_url": "Gotify server",
    "gotify_token": "Gotify token",
    "ntfy_use_default": "ntfy server",
    "ntfy_url": "ntfy server",
    "ntfy_topic": "ntfy topic",
    "ntfy_token": "ntfy token",
    "pushover_user": "Pushover user key",
    "discord_webhook": "Discord webhook",
}


def describe_changes(changed: set[str], t: Translator | None = None) -> list[str]:
    t = t or Translator("en")
    return sorted({t(FIELD_LABELS[name]) for name in changed if name in FIELD_LABELS})
