"""Runtime settings, stored in the database and edited in the admin panel.

Every setting is declared once in ``DEFINITIONS``; the admin settings page is
rendered from this registry. On first start a setting can be seeded from the
environment variable ``RNV_<KEY>`` (e.g. ``RNV_API_ACCESS_ID``); after that the
admin panel is the source of truth.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import Database
from .models import Setting
from .rejseplan import DEFAULT_BASE_URL
from .stationlist import DEFAULT_GTFS_URL
from .validators import is_email

log = logging.getLogger(__name__)

STATE_PREFIX = "state:"
# Hard limits for the per-service lead time and delay threshold; the admin sets the actual limits within these.
MAX_LEAD_MINUTES = 360
MIN_DELAY_THRESHOLD = 5
MAX_DELAY_THRESHOLD = 360
MAX_DELAY_STEP = 120  # largest per-service delay update step (minutes)
# Routes are checked at the normal interval from this long before a time window, before that less often.
NEAR_WINDOW_MINUTES = 60


@dataclass(frozen=True)
class SettingDef:
    key: str
    section: str
    label: str
    kind: str = "str"  # str | text | int | bool | secret | choice | url | email | timezone
    default: Any = ""
    help: str = ""
    min: int | None = None
    max: int | None = None
    choices: tuple[tuple[str, str], ...] = ()
    required: bool = False


TEMPLATE_HELP = (
    "Text of the notifications, for every delivery channel. Placeholders: {train} {category} {direction} "
    "{origin} {destination} {route} {label} {date} {dep_planned} {dep_expected} {dep_delay} {arr_planned} "
    "{arr_expected} {arr_delay} {delay} {delay_text} {track} {status_text} {messages} {search_url} {alternatives} {serial}; "
    "summary titles also {count} (trains in the message) and {worst} (“, up to +41 min” or empty). {delay_text} says where the delay applies, e.g. “Departs on time, arrives +5 min”. "
    "{alternatives} is a link to other connections on rejseplanen.dk (or empty)."
)

SECTIONS: tuple[tuple[str, str, str], ...] = (
    ("general", "General", "Site identity, language and contact details."),
    ("registration", "Public registration", "Who may create services, and the limits that apply."),
    ("api", "Rejseplanen API", "Access to the Rejseplanen API 2.0 (labs.rejseplan.dk)."),
    (
        "polling",
        "Polling & quota",
        "How often routes are checked and how the monthly API quota is protected. "
        "Services that watch the same route share one API call per check.",
    ),
    ("notifications", "Notifications", "When users are notified, and what happens when delivery fails."),
    (
        "channels",
        "Delivery channels",
        "How users can receive their alerts. Only channels that are enabled and configured are offered "
        "on the public site.",
    ),
    (
        "map",
        "Route map",
        "A map of the route on the service form, drawn along the tracks from the station list's timetable. "
        "Map tiles are fetched by this server and cached, so visitors never contact the tile provider.",
    ),
    ("templates", "Message templates (English)", TEMPLATE_HELP),
    ("templates_da", "Message templates (Danish)", TEMPLATE_HELP),
    (
        "privacy",
        "Privacy (GDPR)",
        "Details shown in the privacy policy (/privacy) and the handling of data requests.",
    ),
    ("smtp", "Email (SMTP)", "Outgoing email for confirmations, serial numbers, alerts and data requests."),
    ("security", "Security & limits", "Admin sessions and rate limits for the public forms."),
)

LANGUAGE_CHOICES = (("da", "Dansk"), ("en", "English"))
CHANNEL_CHOICES = (
    ("email", "Email"),
    ("webpush", "Browser"),
    ("ntfy", "ntfy"),
    ("telegram", "Telegram"),
    ("pushover", "Pushover"),
    ("discord", "Discord"),
    ("gotify", "Gotify"),
)
CHANNELS = tuple(key for key, _ in CHANNEL_CHOICES)

_D = SettingDef
DEFINITIONS: tuple[SettingDef, ...] = (
    # --- general
    _D("site_name", "general", "Site name", default="RPNV – Rejseplan Notifikations Værktøj", required=True),
    _D(
        "public_base_url",
        "general",
        "Public base URL",
        "url",
        help="Public address of this site, e.g. https://rnv.example.com. Needed for links in emails and for "
        "search engines.",
    ),
    _D(
        "search_engines",
        "general",
        "Show in search engines",
        "bool",
        True,
        "Let search engines list the front page, the sign-up form and the privacy policy (needs the public base "
        "URL). All other pages are always hidden from them.",
    ),
    _D("timezone", "general", "Timezone", "timezone", default="Europe/Copenhagen", required=True),
    _D(
        "default_language",
        "general",
        "Default language",
        "choice",
        "da",
        "Used when the visitor's browser asks for neither Danish nor English.",
        choices=LANGUAGE_CHOICES,
    ),
    _D(
        "intro_text",
        "general",
        "Intro text on the front page (English)",
        "text",
        default="Get notified when your train is cancelled or delayed – by email or as a push message on your "
        "phone. Pick your stations and travel times, and RPNV keeps an eye on Rejseplanen for you.",
    ),
    _D(
        "intro_text_da",
        "general",
        "Intro text on the front page (Danish)",
        "text",
        default="Få besked, når dit tog er aflyst eller forsinket – på e-mail eller som push-besked på din "
        "telefon. Vælg dine stationer og rejsetider, så holder RPNV øje med Rejseplanen for dig.",
    ),
    _D(
        "source_url",
        "general",
        "Source code",
        "url",
        "https://github.com/SgtConti/RPNV",
        "Linked on every page. RPNV is licensed under the AGPL: if you run a modified version, link to its source "
        "code here.",
    ),
    _D("contact_email", "general", "Contact email", "email", help="Shown in the page footer (optional)."),
    _D(
        "admin_email",
        "general",
        "Admin email",
        "email",
        help="Receives alerts about API problems, quota, failing jobs and new privacy requests.",
    ),
    # --- registration
    _D(
        "registration_enabled",
        "registration",
        "Allow new services",
        "bool",
        True,
        "Allow new services to be created from the public site.",
    ),
    _D(
        "require_email_confirmation",
        "registration",
        "Require email confirmation",
        "bool",
        True,
        "New services (and changed email addresses) are only activated after the emailed code is confirmed.",
    ),
    _D(
        "require_admin_approval",
        "registration",
        "Require admin approval",
        "bool",
        False,
        "New services wait for approval in the admin panel before monitoring starts.",
    ),
    _D("max_services_per_email", "registration", "Max services per email address", "int", 5, min=1, max=1000),
    _D(
        "max_services",
        "registration",
        "Max services in total",
        "int",
        500,
        "0 = unlimited. Cancelled services are not counted.",
        min=0,
        max=100000,
    ),
    _D(
        "unverified_expiry_hours",
        "registration",
        "Delete unconfirmed services after (hours)",
        "int",
        48,
        min=1,
        max=720,
    ),
    _D(
        "default_lead_minutes",
        "registration",
        "Default lead time (minutes)",
        "int",
        60,
        "How long before the time window checks start, i.e. how early a cancellation can be reported.",
        min=0,
        max=MAX_LEAD_MINUTES,
    ),
    _D(
        "max_lead_minutes",
        "registration",
        "Max lead time (minutes)",
        "int",
        240,
        f"How early before the time window users may let checks start (at most {MAX_LEAD_MINUTES} minutes = "
        f"{MAX_LEAD_MINUTES // 60} hours). Lowering it shortens the lead time of existing services too.",
        min=0,
        max=MAX_LEAD_MINUTES,
    ),
    _D(
        "max_window_minutes",
        "registration",
        "Max length of a time window (minutes)",
        "int",
        240,
        "Long windows cost more API calls.",
        min=15,
        max=1440,
    ),
    _D(
        "min_delay_threshold",
        "registration",
        "Min delay threshold (minutes)",
        "int",
        MIN_DELAY_THRESHOLD,
        f"The smallest delay users may ask to be notified about (at least {MIN_DELAY_THRESHOLD} minutes).",
        min=MIN_DELAY_THRESHOLD,
        max=60,
    ),
    _D(
        "max_delay_threshold",
        "registration",
        "Max delay threshold (minutes)",
        "int",
        240,
        f"The largest delay threshold users may choose (at most {MAX_DELAY_THRESHOLD} minutes = "
        f"{MAX_DELAY_THRESHOLD // 60} hours). Existing services are adjusted to the min/max limits.",
        min=15,
        max=MAX_DELAY_THRESHOLD,
    ),
    _D(
        "default_delay_threshold",
        "registration",
        "Default delay threshold (minutes)",
        "int",
        MIN_DELAY_THRESHOLD,
        min=MIN_DELAY_THRESHOLD,
        max=MAX_DELAY_THRESHOLD,
    ),
    _D(
        "min_renotify_step_minutes",
        "registration",
        "Min delay update step (minutes)",
        "int",
        3,
        "The smallest update step users may choose. Realtime forecasts often move by a minute or two, so very "
        "small steps mean many messages. Raising it adjusts existing services too.",
        min=1,
        max=30,
    ),
    _D(
        # The key predates per-service steps, when this was the step for every service.
        "renotify_step_minutes",
        "registration",
        "Default delay update step (minutes)",
        "int",
        5,
        "Preselected on the service form. After a delay alert, a service is only notified again when the delay "
        f"has changed by at least its step – up or down, including “back on schedule” (at most {MAX_DELAY_STEP} "
        "minutes).",
        min=1,
        max=MAX_DELAY_STEP,
    ),
    # --- api
    _D(
        "api_access_id",
        "api",
        "Access ID",
        "secret",
        help="The accessId you received from Rejseplanen Labs.",
    ),
    _D("api_base_url", "api", "API base URL", "url", DEFAULT_BASE_URL, required=True),
    _D(
        "rejseplan_web_url",
        "api",
        "Rejseplanen website",
        "url",
        "https://www.rejseplan.dk/",
        "Base of the “Other connections” search links in notifications ({search_url} / {alternatives}). "
        "Leave empty to leave the links out.",
    ),
    _D("api_language", "api", "Response language", "choice", "da", choices=(("da", "Danish"), ("en", "English"))),
    _D("api_timeout_seconds", "api", "Request timeout (seconds)", "int", 15, min=3, max=120),
    _D(
        "api_use_direction_filter",
        "api",
        "Use direction filter for direct trains",
        "bool",
        True,
        "Ask the API only for departures that call at the destination (smaller responses). "
        "Turn off if direct trains are missed; RPNV then filters the full departure board itself.",
    ),
    _D(
        "api_trip_max_pages",
        "api",
        "Max trip searches per check",
        "int",
        3,
        "For services that allow changes. Each search returns up to 6 connections and costs one call.",
        min=1,
        max=10,
    ),
    _D(
        "api_source",
        "api",
        "Train data source",
        "choice",
        "rejseplanen",
        "Rejseplanen API needs an access ID and has a monthly quota. Transitous (transitous.org) is a free "
        "community service with Rejseplanen's timetable and realtime data; it needs a contact below and is "
        "best effort only. Connection searches (with changes) on Transitous are limited to 700 a day.",
        choices=(("rejseplanen", "Rejseplanen API"), ("transitous", "Transitous")),
    ),
    _D(
        "api_fallback",
        "api",
        "Fallback when the source is down",
        "choice",
        "",
        "Used when the source cannot be reached or answers with server errors – not for quota or access ID "
        "errors. The source is tried again after 5 minutes. The Rejseplanen website is an unofficial "
        "interface that may change without notice.",
        choices=(("", "None"), ("website", "Rejseplanen website"), ("transitous", "Transitous")),
    ),
    _D(
        "transitous_contact",
        "api",
        "Transitous contact",
        "str",
        "",
        "Required by Transitous' usage policy when it is the source or the fallback: an email address or "
        "website where the Transitous team can reach the operator of this RPNV. Sent with every request.",
    ),
    _D(
        "station_list_url",
        "api",
        "Station list (GTFS timetable)",
        "url",
        DEFAULT_GTFS_URL,
        "Station search uses a local list of all train, Metro and Letbane stations, imported from this timetable "
        "(zip) in the background – searching costs no API calls. Empty = search with the API instead, which uses "
        "the reserved calls.",
    ),
    _D(
        "station_list_refresh_days",
        "api",
        "Update the station list every (days)",
        "int",
        7,
        "The file is only downloaded again when it has changed.",
        min=1,
        max=90,
    ),
    _D(
        "station_cache_days",
        "api",
        "Cache station searches (days)",
        "int",
        30,
        "Results of station searches with the API are cached to save calls. 0 = no caching.",
        min=0,
        max=365,
    ),
    _D(
        "api_demo_mode",
        "api",
        "Demo mode (simulated data)",
        "bool",
        False,
        "Use simulated trains instead of the real API, to try RPNV before you have an access ID. "
        "Turn off for real use.",
    ),
    # --- polling
    _D("poller_enabled", "polling", "Polling enabled", "bool", True),
    _D(
        "poll_interval_seconds",
        "polling",
        "Check interval (seconds)",
        "int",
        120,
        "How often each active route is checked.",
        min=30,
        max=3600,
    ),
    _D(
        "early_poll_minutes",
        "polling",
        "Check interval long before departure (minutes)",
        "int",
        10,
        f"Used while every service of a route is more than {NEAR_WINDOW_MINUTES} minutes before its time window "
        "(lead times can be hours long). Cancellations planned hours ahead rarely change minute by minute, so this saves API "
        "calls; the normal interval applies from then on.",
        min=1,
        max=60,
    ),
    _D(
        "api_monthly_limit",
        "polling",
        "Monthly API call limit",
        "int",
        50000,
        "Non-commercial Rejseplanen access allows 50,000 calls per month.",
        min=100,
        max=100_000_000,
    ),
    _D(
        "api_reserve_calls",
        "polling",
        "Calls reserved for searches",
        "int",
        1000,
        "Polling may use the monthly limit minus this reserve; the reserve is the monthly budget for "
        "station searches with the API (only needed while there is no station list) and the admin tools "
        "(counted here too, but never blocked).",
        min=0,
        max=10_000_000,
    ),
    _D(
        "auto_throttle",
        "polling",
        "Automatic throttling",
        "bool",
        True,
        "Lengthen the check interval automatically when the forecast would exceed the monthly limit.",
    ),
    _D(
        "lookback_minutes",
        "polling",
        "Track trains after departure (minutes)",
        "int",
        120,
        "Trains are followed this long after departure so arrival delays can be reported. At least the max "
        "delay threshold is used, so very late trains are not dropped; tracking stops when they have arrived.",
        min=15,
        max=720,
    ),
    _D("retention_days", "polling", "Keep event and email log (days)", "int", 30, min=1, max=3650),
    # --- notifications
    _D(
        "disruption_trains",
        "notifications",
        "Combine when this many trains are late",
        "int",
        2,
        "When at least this many trains of one time window are late or cancelled at the same time, they are "
        "reported together in one message. After that, a new message is only sent for news about a train that "
        "has not left yet, when the longest delay has doubled, or when it is over. Set it to 50 to turn this off.",
        min=2,
        max=50,
    ),
    _D(
        "priority_cancelled",
        "notifications",
        "Priority: cancellation",
        "int",
        8,
        "0–10 as in Gotify; translated to the scales of the other push channels. 0–2 arrives without a sound.",
        min=0,
        max=10,
    ),
    _D("priority_delayed", "notifications", "Priority: delay", "int", 5, min=0, max=10),
    _D("priority_recovered", "notifications", "Priority: back on schedule", "int", 3, min=0, max=10),
    _D(
        "priority_en_route",
        "notifications",
        "Priority: train already left",
        "int",
        2,
        "For “back on schedule” and small delays once the train has left the user's station. Delays of at least "
        "the service's threshold plus its update step keep the normal priority. Set it to 10 to turn this off.",
        min=0,
        max=10,
    ),
    _D("push_timeout_seconds", "notifications", "Push timeout (seconds)", "int", 10, min=2, max=60),
    _D(
        "delivery_failure_email_threshold",
        "notifications",
        "Email owner after failed deliveries",
        "int",
        3,
        "Email the owner after this many consecutive delivery failures (0 = never).",
        min=0,
        max=1000,
    ),
    # --- channels
    _D(
        "default_channel",
        "channels",
        "Preselected channel",
        "choice",
        "email",
        "Selected by default on the public form (if it is available).",
        choices=CHANNEL_CHOICES,
    ),
    _D("channel_email_enabled", "channels", "Offer email", "bool", True, "Alerts by email (needs SMTP)."),
    _D(
        "channel_webpush_enabled",
        "channels",
        "Offer browser notifications",
        "bool",
        True,
        "Shown by the user's own browser, on a phone or computer – no app or account. Needs HTTPS and the public "
        "base URL.",
    ),
    _D(
        "channel_ntfy_enabled",
        "channels",
        "Offer ntfy",
        "bool",
        True,
        "Free push app for Android and iOS – no account needed (ntfy.sh or your own server).",
    ),
    _D("ntfy_default_url", "channels", "ntfy server", "url", "https://ntfy.sh"),
    _D(
        "ntfy_default_token",
        "channels",
        "ntfy access token",
        "secret",
        help="Optional – for a server or account that requires a login to publish.",
    ),
    _D("ntfy_allow_custom_server", "channels", "Allow own ntfy servers", "bool", True),
    _D(
        "channel_telegram_enabled",
        "channels",
        "Offer Telegram",
        "bool",
        True,
        "Needs a bot: create one with @BotFather in Telegram and paste its token below.",
    ),
    _D("telegram_bot_token", "channels", "Telegram bot token", "secret"),
    _D(
        "channel_pushover_enabled",
        "channels",
        "Offer Pushover",
        "bool",
        True,
        "Needs an application token from pushover.net; users enter their own user key.",
    ),
    _D("pushover_app_token", "channels", "Pushover application token", "secret"),
    _D(
        "channel_discord_enabled",
        "channels",
        "Offer Discord",
        "bool",
        True,
        "Users paste a webhook of their own Discord server or channel – nothing to set up here.",
    ),
    _D("channel_gotify_enabled", "channels", "Offer Gotify", "bool", True, "For users with their own Gotify server."),
    _D(
        "gotify_default_url",
        "channels",
        "Default Gotify server",
        "url",
        help="Optional server offered to everybody – users then only enter an application token. "
        "May be an internal address.",
    ),
    _D(
        "gotify_allow_custom_server",
        "channels",
        "Allow own Gotify servers",
        "bool",
        True,
        "Let users enter the URL of their own Gotify server.",
    ),
    _D(
        "allow_private_addresses",
        "channels",
        "Allow private network addresses",
        "bool",
        False,
        "Allow user-entered Gotify or ntfy URLs that point to private or local addresses. Keep this off on a "
        "public site.",
    ),
    _D("gotify_markdown", "channels", "Gotify: send messages as Markdown", "bool", False),
    # --- templates
    _D(
        'tpl_cancelled_title',
        'templates',
        'Cancellation: title',
        'str',
        '❌ Cancelled: {train} {dep_planned} {origin} → {destination}',
        required=True,
    ),
    _D(
        'tpl_cancelled_message',
        'templates',
        'Cancellation: message',
        'text',
        '{train} at {dep_planned} from {origin} (track {track}) towards {destination}: {status_text}.\nPlanned arrival {arr_planned}.{messages}{alternatives}',
        required=True,
    ),
    _D(
        'tpl_delayed_title',
        'templates',
        'Delay: title',
        'str',
        '⚠️ {delay_text}: {train} {dep_planned} {origin} → {destination}',
        required=True,
    ),
    _D(
        'tpl_delayed_message',
        'templates',
        'Delay: message',
        'text',
        'Departure {origin}: {dep_planned} → {dep_expected} (+{dep_delay} min)\nArrival {destination}: {arr_planned} → {arr_expected} (+{arr_delay} min)\nTrack: {track}{messages}{alternatives}',
        required=True,
    ),
    _D(
        'tpl_recovered_title',
        'templates',
        'Back on schedule: title',
        'str',
        '✅ Back on schedule: {train} {dep_planned} {origin} → {destination}',
        required=True,
    ),
    _D(
        'tpl_recovered_message',
        'templates',
        'Back on schedule: message',
        'text',
        'Now expected to depart {dep_expected} and arrive {arr_expected}.{messages}',
        required=True,
    ),
    _D(
        'tpl_summary_title',
        'templates',
        'Summary: title',
        'str',
        '⚠️ {count} trains affected{worst}: {route}',
        required=True,
    ),
    _D(
        'tpl_summary_recovered_title',
        'templates',
        'Summary, all back on schedule: title',
        'str',
        '✅ Back on schedule: {route}',
        required=True,
    ),
    # --- Danish templates
    _D(
        'tpl_cancelled_title_da',
        'templates_da',
        'Aflysning: titel',
        'str',
        '❌ Aflyst: {train} {dep_planned} {origin} → {destination}',
        required=True,
    ),
    _D(
        'tpl_cancelled_message_da',
        'templates_da',
        'Aflysning: besked',
        'text',
        '{train} kl. {dep_planned} fra {origin} (spor {track}) mod {destination}: {status_text}.\nPlanlagt ankomst {arr_planned}.{messages}{alternatives}',
        required=True,
    ),
    _D(
        'tpl_delayed_title_da',
        'templates_da',
        'Forsinkelse: titel',
        'str',
        '⚠️ {delay_text}: {train} {dep_planned} {origin} → {destination}',
        required=True,
    ),
    _D(
        'tpl_delayed_message_da',
        'templates_da',
        'Forsinkelse: besked',
        'text',
        'Afgang {origin}: {dep_planned} → {dep_expected} (+{dep_delay} min)\nAnkomst {destination}: {arr_planned} → {arr_expected} (+{arr_delay} min)\nSpor: {track}{messages}{alternatives}',
        required=True,
    ),
    _D(
        'tpl_recovered_title_da',
        'templates_da',
        'Til tiden igen: titel',
        'str',
        '✅ Til tiden igen: {train} {dep_planned} {origin} → {destination}',
        required=True,
    ),
    _D(
        'tpl_recovered_message_da',
        'templates_da',
        'Til tiden igen: besked',
        'text',
        'Forventet afgang {dep_expected} og ankomst {arr_expected}.{messages}',
        required=True,
    ),
    _D(
        'tpl_summary_title_da',
        'templates_da',
        'Opsummering: titel',
        'str',
        '⚠️ {count} tog berørt{worst}: {route}',
        required=True,
    ),
    _D(
        'tpl_summary_recovered_title_da',
        'templates_da',
        'Opsummering, alle til tiden igen: titel',
        'str',
        '✅ Til tiden igen: {route}',
        required=True,
    ),
    # --- privacy
    _D(
        "privacy_controller",
        "privacy",
        "Data controller",
        help="Name of the person or organisation responsible for the data (shown in the privacy policy). "
        "Defaults to the site name.",
    ),
    _D("privacy_address", "privacy", "Controller address", "text", help="Postal address for privacy matters."),
    _D(
        "privacy_email",
        "privacy",
        "Privacy contact email",
        "email",
        help="Shown in the privacy policy; defaults to the contact email.",
    ),
    _D(
        "privacy_hosting",
        "privacy",
        "Hosting and processors",
        "text",
        help="Where the server runs and which providers handle data on your behalf, e.g. the hosting company "
        "and country and the email provider.",
    ),
    _D("privacy_extra", "privacy", "Additional text (English)", "text"),
    _D("privacy_extra_da", "privacy", "Additional text (Danish)", "text"),
    _D(
        "privacy_updated",
        "privacy",
        "Policy last updated",
        default="2026-12-19",
        help="Shown in the policy – change it whenever the policy changes.",
    ),
    _D(
        "privacy_deadline_days",
        "privacy",
        "Answer requests within (days)",
        "int",
        30,
        "The GDPR deadline is one month.",
        min=1,
        max=90,
    ),
    _D(
        "privacy_request_retention_days",
        "privacy",
        "Keep handled requests (days)",
        "int",
        365,
        "Handled requests are kept as documentation, then deleted.",
        min=30,
        max=3650,
    ),
    # --- map
    _D(
        "map_enabled",
        "map",
        "Show the route map",
        "bool",
        True,
        "Needs the station list (Rejseplanen API → Station list): the tracks come from its timetable.",
    ),
    _D(
        "map_tile_url",
        "map",
        "Tile server",
        "url",
        "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        "URL template with {z}, {x} and {y}. OpenStreetMap's servers are free for light use under their tile "
        "usage policy – fill in the public base URL and a contact email, which are sent along. For heavier use, "
        "use a commercial provider or your own tile server.",
        required=True,
    ),
    _D("map_attribution", "map", "Map credit", default="© OpenStreetMap contributors", required=True),
    _D("map_attribution_url", "map", "Map credit link", "url", "https://www.openstreetmap.org/copyright"),
    _D(
        "map_tile_cache_mb",
        "map",
        "Tile cache size (MB)",
        "int",
        200,
        "Tiles are kept for at least 7 days; the least recently fetched are removed when the cache is full.",
        min=10,
        max=10_000,
    ),
    _D(
        "map_tiles_per_minute",
        "map",
        "Map tiles per minute (per IP)",
        "int",
        300,
        "Opening a map takes about 20–40 tiles.",
        min=30,
        max=10_000,
    ),
    # --- smtp
    _D("smtp_host", "smtp", "SMTP host"),
    _D("smtp_port", "smtp", "SMTP port", "int", 587, min=1, max=65535),
    _D(
        "smtp_security",
        "smtp",
        "Connection security",
        "choice",
        "starttls",
        choices=(("starttls", "STARTTLS (port 587)"), ("ssl", "SSL/TLS (port 465)"), ("none", "None (not recommended)")),
    ),
    _D("smtp_username", "smtp", "Username"),
    _D("smtp_password", "smtp", "Password", "secret"),
    _D("smtp_from_address", "smtp", "From address", "email"),
    _D("smtp_from_name", "smtp", "From name", default="RPNV"),
    _D("smtp_timeout_seconds", "smtp", "Timeout (seconds)", "int", 20, min=3, max=120),
    _D(
        "email_on_changes",
        "smtp",
        "Email owners about changes",
        "bool",
        True,
        "Send the owner an email when their service is changed, paused or deleted.",
    ),
    # --- security
    _D(
        "admin_session_minutes",
        "security",
        "Admin idle timeout (minutes)",
        "int",
        60,
        min=5,
        max=1440,
    ),
    _D(
        "admin_session_max_hours",
        "security",
        "Admin session max. length (hours)",
        "int",
        12,
        "After this long, an admin has to log in again even when active.",
        min=1,
        max=720,
    ),
    _D("login_attempts_per_15min", "security", "Admin login attempts per 15 min (per IP)", "int", 5, min=1, max=100),
    _D(
        "lookup_attempts_per_minute",
        "security",
        "Serial lookups per minute (per IP)",
        "int",
        10,
        min=1,
        max=1000,
    ),
    _D("creations_per_hour", "security", "New services per hour (per IP)", "int", 5, min=1, max=1000),
    _D(
        "station_searches_per_minute",
        "security",
        "Station searches per minute (per IP)",
        "int",
        30,
        min=1,
        max=1000,
    ),
    _D(
        "max_emails_per_address",
        "security",
        "Emails per address and day",
        "int",
        20,
        "Confirmations, change notices, serial reminders and test emails that one address can receive within "
        "24 hours (anybody can type in any address). Train alerts and emails to the admin are not limited.",
        min=1,
        max=1000,
    ),
)
del _D

BY_KEY: dict[str, SettingDef] = {d.key: d for d in DEFINITIONS}


class SettingError(ValueError):
    pass


KEEP = object()  # parse_input result for a secret field left blank


def parse_input(defn: SettingDef, raw: str | None, *, clear: bool = False) -> Any:
    """Validate one value submitted from the admin settings form."""
    kind = defn.kind
    if kind == "bool":
        return (raw or "").lower() in ("1", "true", "on", "yes")
    value = (raw or "").replace("\r\n", "\n").strip()
    if kind == "secret":
        if clear:
            return ""
        return value if value else KEEP
    if kind == "int":
        try:
            number = int(value)
        except ValueError:
            raise SettingError("Enter a whole number.") from None
        if defn.min is not None and number < defn.min:
            raise SettingError(f"Must be at least {defn.min}.")
        if defn.max is not None and number > defn.max:
            raise SettingError(f"Must be at most {defn.max}.")
        return number
    if defn.required and not value:
        raise SettingError("This field is required.")
    if kind == "choice":
        if value not in {key for key, _ in defn.choices}:
            raise SettingError("Choose one of the options.")
    elif kind == "url":
        if value and not re.match(r"^https?://[^\s/?#]+[^\s]*$", value):
            raise SettingError("Enter a URL starting with http:// or https://.")
    elif kind == "email":
        if value and not is_email(value):
            raise SettingError("Enter a valid email address.")
    elif kind == "timezone":
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise SettingError("Unknown timezone (use e.g. Europe/Copenhagen).") from None
    max_len = 4000 if kind == "text" else 500
    if len(value) > max_len:
        raise SettingError(f"At most {max_len} characters.")
    return value


def _coerce(defn: SettingDef, value: Any) -> Any:
    """Turn a stored/env value into the setting's type, falling back to the default."""
    try:
        if defn.kind == "bool":
            if isinstance(value, bool):
                return value
            return str(value).strip().lower() in ("1", "true", "on", "yes")
        if defn.kind == "int":
            number = int(value)
            if defn.min is not None:
                number = max(defn.min, number)
            if defn.max is not None:
                number = min(defn.max, number)
            return number
        return "" if value is None else str(value)
    except (TypeError, ValueError):
        return defn.default


class Settings:
    """Read-only snapshot of all settings with attribute access."""

    def __init__(self, values: dict[str, Any]) -> None:
        self._values = values

    def __getattr__(self, name: str) -> Any:
        try:
            return self._values[name]
        except KeyError:
            raise AttributeError(name) from None

    def as_dict(self) -> dict[str, Any]:
        return dict(self._values)

    @property
    def smtp_configured(self) -> bool:
        return bool(self.smtp_host and self.smtp_from_address)

    @property
    def api_configured(self) -> bool:
        if self.api_demo_mode:
            return True
        if self.api_source == "transitous":
            return bool(self.transitous_contact.strip())
        return bool(self.api_access_id)

    @property
    def uses_transitous(self) -> bool:
        return not self.api_demo_mode and "transitous" in (self.api_source, self.api_fallback)

    @property
    def available_channels(self) -> list[str]:
        """Channels that are enabled and configured, in display order."""
        ready = {
            "email": self.channel_email_enabled and self.smtp_configured,
            "webpush": self.channel_webpush_enabled and self.secure_site,
            "ntfy": self.channel_ntfy_enabled and bool(self.ntfy_default_url or self.ntfy_allow_custom_server),
            "telegram": self.channel_telegram_enabled and bool(self.telegram_bot_token),
            "pushover": self.channel_pushover_enabled and bool(self.pushover_app_token),
            "discord": self.channel_discord_enabled,
            "gotify": self.channel_gotify_enabled and bool(self.gotify_default_url or self.gotify_allow_custom_server),
        }
        return [channel for channel in CHANNELS if ready[channel]]

    @property
    def secure_site(self) -> bool:
        """Browsers only allow notifications over HTTPS, and on the computer itself for development."""
        return bool(re.match(r"https://|http://(localhost|127\.0\.0\.1)(:|/|$)", self.public_base_url))

    @property
    def short_name(self) -> str:
        """The brand in page titles: "RPNV" of "RPNV – Rejseplan Notifikations Værktøj" (search results cut long titles)."""
        for dash in (" – ", " — ", " - "):
            if dash in self.site_name:
                return self.site_name.split(dash, 1)[0].strip() or self.site_name
        return self.site_name

    @property
    def privacy_contact(self) -> str:
        return self.privacy_email or self.contact_email

    def public_url(self, path: str) -> str | None:
        base = self.public_base_url.rstrip("/")
        return f"{base}{path}" if base else None

    def clamp_lead(self, minutes: int) -> int:
        return max(0, min(minutes, self.max_lead_minutes))

    def clamp_threshold(self, minutes: int) -> int:
        return max(self.min_delay_threshold, min(minutes, self.max_delay_threshold))

    @property
    def max_delay_step(self) -> int:
        return MAX_DELAY_STEP

    def clamp_step(self, minutes: int) -> int:
        return max(self.min_renotify_step_minutes, min(minutes, MAX_DELAY_STEP))


# Stored settings that were renamed; their values are carried over on start.
RENAMED_KEYS = {
    "gotify_timeout_seconds": "push_timeout_seconds",
    "gotify_failure_email_threshold": "delivery_failure_email_threshold",
    "gotify_allow_private_addresses": "allow_private_addresses",
    # "more than N trains in one check" became "at least N trains late at the same time"
    "batch_threshold": "disruption_trains",
}
# Values saved from an older default that has since changed; dropped so the new default applies.
STALE_DEFAULTS = {
    # defaults from before {delay_text}, which says where the delay applies
    'tpl_delayed_title': ('⚠️ +{delay} min: {train} {dep_planned} {origin} → {destination}',),
    'tpl_delayed_title_da': ('⚠️ +{delay} min: {train} {dep_planned} {origin} → {destination}',),
    # defaults from before {worst}
    'tpl_summary_title': ('⚠️ {count} trains affected: {route}',),
    'tpl_summary_title_da': ('⚠️ {count} tog berørt: {route}',),
    # the old default of batch_threshold (more than 3 in one check)
    'disruption_trains': (3,),
    # defaults from before the {alternatives} link
    'tpl_cancelled_message': ('{train} at {dep_planned} from {origin} (track {track}) towards {destination}: {status_text}.\nPlanned arrival {arr_planned}.{messages}',),
    'tpl_delayed_message': ('Departure {origin}: {dep_planned} → {dep_expected} (+{dep_delay} min)\nArrival {destination}: {arr_planned} → {arr_expected} (+{arr_delay} min)\nTrack: {track}{messages}',),
    'tpl_cancelled_message_da': ('{train} kl. {dep_planned} fra {origin} (spor {track}) mod {destination}: {status_text}.\nPlanlagt ankomst {arr_planned}.{messages}',),
    'tpl_delayed_message_da': ('Afgang {origin}: {dep_planned} → {dep_expected} (+{dep_delay} min)\nAnkomst {destination}: {arr_planned} → {arr_expected} (+{arr_delay} min)\nSpor: {track}{messages}',),
    "intro_text": (
        "Get a push notification on your phone (via Gotify) when your train is cancelled or delayed. "
        "Pick your stations and travel times – RNV keeps an eye on Rejseplanen for you.",
        # defaults from before the short name became RPNV
        "Get notified when your train is cancelled or delayed – by email or as a push message on your "
        "phone. Pick your stations and travel times, and RNV keeps an eye on Rejseplanen for you.",
    ),
    "intro_text_da": (
        "Få besked, når dit tog er aflyst eller forsinket – på e-mail eller som push-besked på din "
        "telefon. Vælg dine stationer og rejsetider, så holder RNV øje med Rejseplanen for dig.",
    ),
    "site_name": ("RNV – Rejseplan Notifikations Værktøj",),
    "smtp_from_name": ("RNV",),
    "privacy_updated": ("2026-10-30",),  # saved with the form; the policy has changed since
}


class SettingsStore:
    CACHE_SECONDS = 60  # also picks up changes made with ``python -m rnv set-setting``

    def __init__(self, db: Database) -> None:
        self._db = db
        self._lock = threading.Lock()
        self._cache: Settings | None = None
        self._loaded_at = 0.0

    def load(self) -> Settings:
        cached = self._cache
        if cached is not None and time.monotonic() - self._loaded_at < self.CACHE_SECONDS:
            return cached
        with self._lock:
            if self._cache is None or time.monotonic() - self._loaded_at >= self.CACHE_SECONDS:
                with self._db.session() as db:
                    rows = {row.key: row.value for row in db.scalars(select(Setting))}
                values: dict[str, Any] = {}
                for defn in DEFINITIONS:
                    raw = rows.get(defn.key)
                    if raw is None:
                        values[defn.key] = defn.default
                    else:
                        try:
                            values[defn.key] = _coerce(defn, json.loads(raw))
                        except ValueError:
                            values[defn.key] = defn.default
                self._cache = Settings(values)
                self._loaded_at = time.monotonic()
            return self._cache

    def invalidate(self) -> None:
        with self._lock:
            self._cache = None

    def update(self, changes: Mapping[str, Any]) -> None:
        with self._db.session() as db:
            for key, value in changes.items():
                if key not in BY_KEY:
                    raise KeyError(key)
                self._put(db, key, value)
        self.invalidate()

    def migrate(self) -> None:
        """Carry values over to renamed keys and drop saved copies of outdated defaults."""
        changed = False
        with self._db.session() as db:
            for old, new in RENAMED_KEYS.items():
                row = db.get(Setting, old)
                if row is None:
                    continue
                if db.get(Setting, new) is None:
                    db.add(Setting(key=new, value=row.value))
                db.delete(row)
                changed = True
            for key, stale in STALE_DEFAULTS.items():
                row = db.get(Setting, key)
                if row is not None and json.loads(row.value) in stale:
                    db.delete(row)
                    changed = True
        if changed:
            self.invalidate()

    def seed_from_env(self, environ: Mapping[str, str]) -> list[str]:
        """Store ``RNV_<KEY>`` environment values for settings that were never saved."""
        seeded = []
        with self._db.session() as db:
            existing = set(db.scalars(select(Setting.key)))
            for defn in DEFINITIONS:
                env_value = environ.get(f"RNV_{defn.key.upper()}")
                if env_value is None or defn.key in existing:
                    continue
                self._put(db, defn.key, _coerce(defn, env_value))
                seeded.append(defn.key)
        if seeded:
            self.invalidate()
            log.info("Seeded settings from environment: %s", ", ".join(seeded))
        return seeded

    # Internal state (e.g. alert throttling) lives in the same table but is never shown.
    # Pass the caller's session when inside a transaction: SQLite allows one writer.
    @staticmethod
    def get_state(db: Session, key: str, default: Any = None) -> Any:
        row = db.get(Setting, STATE_PREFIX + key)
        return default if row is None else json.loads(row.value)

    @classmethod
    def set_state(cls, db: Session, key: str, value: Any) -> None:
        cls._put(db, STATE_PREFIX + key, value)

    @staticmethod
    def _put(db: Session, key: str, value: Any) -> None:
        encoded = json.dumps(value)
        row = db.get(Setting, key)
        if row is None:
            db.add(Setting(key=key, value=encoded))
        else:
            row.value = encoded
