"""Public pages: create, look up and manage services; privacy requests."""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING, Any
from xml.sax.saxutils import escape, quoteattr

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from ..events import log_event
from ..i18n import (
    CHANNEL_HINTS,
    CHANNEL_NAMES,
    LANG_CODES,
    LANG_COOKIE,
    LANGUAGES,
    STATUS_LABELS,
    THEME_COOKIE,
    THEMES,
    WEEKDAYS,
    Translator,
)
from ..models import Event, JourneyState, PushSubscription, Service
from ..monitor import next_window, service_watches, snapshot_rows, tracking_minutes
from ..notify import DeliveryError, Target, UrlError, test_message
from ..privacy import VERIFY_HOURS, find_unverified, new_request
from ..rejseplan import PRODUCT_CLASSES, RejseplanError, RejseplanQuotaError
from ..security import token_hash
from ..serials import generate_confirm_code, generate_serial, normalize_confirm_code, normalize_serial
from ..settings import Settings
from ..tiles import TileError
from ..stations import search_stations
from ..transitous import SOURCES_URL
from ..telegram import link_is_valid, new_link_code
from ..timeutil import local_now, utcnow
from ..validators import is_email, normalize_email
from ..webpush import MAX_BROWSERS, browser_label, check_subscription, forget_browsers, subscribe, subscriptions, vapid_public_key
from .common import (
    STATIC_DIR,
    csrf_protect,
    flash,
    form_data,
    get_ctx,
    indexed_pages,
    is_cross_site,
    language_urls,
    license_text,
    rate_limit,
    redirect,
    render,
    request_lang,
    safe_next,
    set_preference_cookie,
    translator,
)
from .maps import map_available, route_json, route_map_data
from .forms import (
    DELAY_BASES,
    ROUTE_FIELDS,
    apply_values,
    default_values,
    describe_changes,
    offered_channels,
    parse_service_form,
    service_values,
)
from .sessions import ROTATE_KEY

if TYPE_CHECKING:
    from ..context import AppContext

router = APIRouter(dependencies=[Depends(csrf_protect)])

READ = ["GET", "HEAD"]  # link checkers and preview bots ask with HEAD first
PRIVACY_KINDS = ("access", "deletion")
# Services whose owner has confirmed the address (or none was needed) and that are not blocked by the admin.
CONFIRMED_STATUSES = ("active", "paused", "pending")
MAX_PAUSE_DAYS = 366


def form_options(s: Settings, existing: Service | None = None, ctx: AppContext | None = None) -> dict[str, Any]:
    return {
        "route_map": route_map_data(ctx, s, existing) if ctx is not None else None,
        "product_classes": PRODUCT_CLASSES,
        "weekday_names": WEEKDAYS,
        "delay_bases": DELAY_BASES,
        "status_labels": STATUS_LABELS,
        "channels": offered_channels(s, existing),
        "channel_names": CHANNEL_NAMES,
        "channel_hints": CHANNEL_HINTS,
        "form_languages": LANGUAGES,
    }


def unique_serial(db: Session) -> str:
    while True:
        serial = generate_serial()
        if db.scalar(select(Service.id).where(Service.serial == serial)) is None:
            return serial


def new_confirm_code(svc: Service, s: Settings) -> str:
    code = generate_confirm_code()
    svc.confirm_code_hash = token_hash(code)
    svc.confirm_expires_at = utcnow() + timedelta(hours=s.unverified_expiry_hours)
    return code


def managed_service(request: Request, db: Session) -> Service | None:
    serial = request.session.get("manage_serial")
    if not serial:
        return None
    svc = db.scalar(select(Service).where(Service.serial == serial))
    if svc is None:
        request.session.pop("manage_serial", None)
    return svc


def _remember(request: Request, svc: Service) -> None:
    if request.session.get("manage_serial") != svc.serial:
        request.session[ROTATE_KEY] = True  # new session id whenever access is granted
    request.session["manage_serial"] = svc.serial


def telegram_link(request: Request, svc: Service) -> str | None:
    if svc.channel != "telegram" or svc.telegram_chat_id or not link_is_valid(svc):
        return None
    return get_ctx(request).telegram.link_url(svc.telegram_link_code or "")


def webpush_context(request: Request, db: Session, svc: Service) -> dict[str, Any]:
    """For ``public/_webpush.html``."""
    if svc.channel != "webpush":
        return {"browsers": []}
    return {"browsers": subscriptions(db, svc.id), "webpush_key": vapid_public_key(get_ctx(request).vapid_key)}


# --- basics


@router.api_route("/healthz", methods=READ, include_in_schema=False)
def healthz(request: Request):
    if get_ctx(request).poller.stalled():
        return JSONResponse({"status": "unhealthy", "poller": "stalled"}, status_code=503)
    return {"status": "ok"}


@router.api_route("/robots.txt", methods=READ, include_in_schema=False)
def robots(request: Request) -> Response:
    s = get_ctx(request).settings.load()
    hidden = ("/m/", "/confirm/", "/privacy/verify/", "/admin", "/api/", "/tiles/", "/set-language/", "/set-theme/")
    lines = ["User-agent: *", *(f"Disallow: {path}" for path in hidden)]
    if indexed_pages(s):
        lines += ["", f"Sitemap: {s.public_url('/sitemap.xml')}"]
    return Response("\n".join(lines) + "\n", media_type="text/plain")


@router.api_route("/sitemap.xml", methods=READ, include_in_schema=False)
def sitemap(request: Request) -> Response:
    s = get_ctx(request).settings.load()
    pages = indexed_pages(s)
    if not pages:
        raise HTTPException(status_code=404)
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:xhtml="http://www.w3.org/1999/xhtml">',
    ]
    for path in pages:
        urls = language_urls(s, path)
        links = [
            f'<xhtml:link rel="alternate" hreflang="{code}" href={quoteattr(url)}/>'
            for code, url in [*urls.items(), ("x-default", urls[s.default_language])]
        ]
        lines += [f"<url><loc>{escape(url)}</loc>{''.join(links)}</url>" for url in urls.values()]
    lines.append("</urlset>")
    return Response("\n".join(lines) + "\n", media_type="application/xml")


LLMS_PAGES = {
    "/": ("Home", "what RPNV does, with questions and answers"),
    "/new": ("Create an alert", "choose two stations, the days and a time window, and how to be notified"),
    "/privacy": ("Privacy", "what is stored, for how long, and how to get a copy or have it deleted"),
}


@router.api_route("/llms.txt", methods=READ, include_in_schema=False)
def llms_txt(request: Request) -> Response:
    """A short Markdown summary of the site for AI assistants (llmstxt.org), from the home page's own texts."""
    s = get_ctx(request).settings.load()
    pages = indexed_pages(s)
    if not pages:
        raise HTTPException(status_code=404)
    t = Translator("en")  # one language; the pages themselves are in Danish and English
    channels = ", ".join(t(CHANNEL_NAMES[channel]) for channel in s.available_channels)
    sources = t("Train data: Rejseplanen.")
    if s.uses_transitous:
        sources += f" {t('Realtime data also via')} Transitous ({SOURCES_URL})."
    lines = [
        f"# {s.site_name}",
        "",
        f"> {t('Free email or push alerts when your train is delayed or cancelled – InterCity, regional and S-trains and the Metro all over Denmark.')}",
        "",
        "You choose a route between two stations, the weekdays and a time window. RPNV watches the realtime"
        " data and sends a message when a train on that route is cancelled or late. The site is in Danish"
        " (the plain addresses) and English (?lang=en).",
        "",
        *([f"Alerts by: {channels}.", ""] if channels else []),
        sources,
        "",
        *(f"- **{question}** {answer}" for question, answer in home_faq(t)),
        "",
        "## Pages",
        "",
        *(f"- [{LLMS_PAGES[path][0]}]({language_urls(s, path)['en']}): {LLMS_PAGES[path][1]}" for path in pages),
    ]
    return Response("\n".join(lines) + "\n", media_type="text/plain", headers={"Cache-Control": "public, max-age=86400"})


@router.api_route("/ads.txt", methods=READ, include_in_schema=False)
def ads_txt() -> Response:
    """No ads: the IAB placeholder record says that no ad system may sell space on this site."""
    body = "# No advertising on this site.\nplaceholder.example.com, placeholder, DIRECT, placeholder\n"
    return Response(body, media_type="text/plain", headers={"Cache-Control": "public, max-age=86400"})


ICON_MAX_AGE = "public, max-age=604800"


@router.api_route("/favicon.ico", methods=READ, include_in_schema=False)
def favicon() -> FileResponse:
    """Browsers and search engines ask for these at the root, whatever the page links."""
    return FileResponse(STATIC_DIR / "favicon.ico", media_type="image/x-icon", headers={"Cache-Control": ICON_MAX_AGE})


@router.api_route("/apple-touch-icon.png", methods=READ, include_in_schema=False)
def apple_touch_icon() -> FileResponse:
    return FileResponse(STATIC_DIR / "apple-touch-icon.png", media_type="image/png", headers={"Cache-Control": ICON_MAX_AGE})


@router.api_route("/sw.js", methods=READ, include_in_schema=False)
def service_worker() -> FileResponse:
    """Served at the root, because a service worker is only responsible for pages below its own address."""
    return FileResponse(STATIC_DIR / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@router.api_route("/site.webmanifest", methods=READ, include_in_schema=False)
def web_manifest(request: Request) -> JSONResponse:
    """Lets phones add the site to the home screen with its name and icon."""
    s = get_ctx(request).settings.load()
    t = translator(request)
    manifest = {
        "name": s.site_name,
        "short_name": s.short_name,
        "description": t("Free email or push alerts when your train is delayed or cancelled – InterCity, regional and S-trains and the Metro all over Denmark."),
        "lang": t.lang,
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#f2f5f7",
        "theme_color": "#254441",
        "icons": [
            {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
            {"src": "/static/favicon.svg", "sizes": "any", "type": "image/svg+xml"},
        ],
    }
    return JSONResponse(manifest, media_type="application/manifest+json", headers={"Cache-Control": "public, max-age=86400"})


@router.get("/set-language/{code}")
def set_language(request: Request, code: str, next: str = "/"):
    response = redirect(safe_next(next))
    if code in LANG_CODES:
        set_preference_cookie(request, response, LANG_COOKIE, code)
    return response


@router.get("/set-theme/{mode}")
def set_theme(request: Request, mode: str, next: str = "/"):
    response = redirect(safe_next(next))
    if mode in THEMES:
        set_preference_cookie(request, response, THEME_COOKIE, mode)
    return response


def home_faq(t: Translator) -> list[tuple[str, str]]:
    """Questions and answers on the home page (also given to search engines as structured data)."""
    return [
        (
            t("Which trains are covered?"),
            t("InterCity, regional and local trains, S-trains, the Metro and light rail all over Denmark – direct trains as well as journeys with changes."),
        ),
        (
            t("When do I get a message?"),
            t("Shortly after the realtime data shows that your train is cancelled or late: from the time before departure that you choose, and until the train has arrived. Once it has left, push messages about small delays arrive without a sound."),
        ),
        (
            t("What if several trains are late at once?"),
            t("Then you get one message about all of them instead of one per train. After that you only hear more when there is news about a train that has not left yet, or when the delays get much longer."),
        ),
        (
            t("Can I get alerts for the way home too?"),
            t("Yes. A service can watch your journey out and the way back, each in its own time window – for example 7–8 in the morning and 15–17 in the afternoon."),
        ),
        (
            t("Do I need an app or an account?"),
            t("No. Email and browser notifications work without an app, and there is no account or password – only a serial number for your service."),
        ),
        (t("What does it cost?"), t("Nothing. RPNV is free, with no ads and no tracking.")),
        (
            t("Is RPNV run by DSB or Rejseplanen?"),
            t("No. RPNV is an independent service that uses train data from Rejseplanen."),
        ),
    ]


def home_structured_data(s: Settings, t: Translator, faq: list[tuple[str, str]]) -> dict[str, Any]:
    """schema.org data for search engines: the site, the free web app, and the questions and answers."""
    home = s.public_url("/") or "/"
    return {
        "@context": "https://schema.org",
        "@graph": [
            {"@type": "WebSite", "@id": f"{home}#website", "name": s.short_name, "alternateName": s.site_name, "url": home},
            {
                "@type": "WebApplication",
                "name": s.short_name,
                "url": home,
                "description": t("Free email or push alerts when your train is delayed or cancelled – InterCity, regional and S-trains and the Metro all over Denmark."),
                "applicationCategory": "TravelApplication",
                "operatingSystem": "Any",
                "inLanguage": t.lang,
                "isAccessibleForFree": True,
                "offers": {"@type": "Offer", "price": "0", "priceCurrency": "DKK"},
                "areaServed": {"@type": "Country", "name": "Denmark"},
            },
            {
                "@type": "FAQPage",
                "inLanguage": t.lang,
                "mainEntity": [
                    {"@type": "Question", "name": question, "acceptedAnswer": {"@type": "Answer", "text": answer}}
                    for question, answer in faq
                ],
            },
        ],
    }


@router.api_route("/", methods=READ)
def index(request: Request):
    s = get_ctx(request).settings.load()
    t = translator(request)
    faq = home_faq(t)
    return render(
        request,
        "public/index.html",
        {
            "managing": request.session.get("manage_serial"),
            "faq": faq,
            "structured_data": home_structured_data(s, t, faq),
        },
    )


@router.get("/api/stations")
def station_api(request: Request, q: str = ""):
    ctx = get_ctx(request)
    t = translator(request)
    if is_cross_site(request):  # only our own forms search (other sites could otherwise spend the API quota)
        return JSONResponse({"error": t("Station search is not available right now."), "results": []}, status_code=403)
    rate_limit(request, "stations", ctx.settings.load().station_searches_per_minute, 60)
    rate_limit(request, "stations-day", 1000, 86400)
    try:
        results = search_stations(ctx, q)
    except RejseplanQuotaError:
        return JSONResponse({"error": t("Station search is not available right now."), "results": []}, status_code=503)
    except RejseplanError:
        return JSONResponse({"error": t("Station search failed – please try again."), "results": []}, status_code=502)
    return {"results": [{"id": r["id"], "name": r["name"]} for r in results]}


@router.get("/api/route")
def route_api(
    request: Request, origin: str = "", dest: str = "", mode: str = "direct", max_changes: int = 1, products: int = 0
):
    """The route between two stations for the map on the form (from the timetable: no API calls)."""
    ctx = get_ctx(request)
    s = ctx.settings.load()
    if is_cross_site(request) or not map_available(ctx, s):
        return JSONResponse({"routes": []}, status_code=404)
    rate_limit(request, "route", s.station_searches_per_minute, 60)
    return route_json(ctx, origin, dest, mode, max_changes, products)


@router.get("/tiles/{z}/{x}/{y}.png", include_in_schema=False)
def map_tile(request: Request, z: int, x: int, y: int):
    ctx = get_ctx(request)
    s = ctx.settings.load()
    if is_cross_site(request) or not s.map_enabled:
        return Response(status_code=404)
    rate_limit(request, "tiles", s.map_tiles_per_minute, 60)
    try:
        tile = ctx.tiles.get(s, z, x, y)
    except TileError as exc:
        return Response(str(exc), status_code=exc.status, media_type="text/plain")
    return Response(tile.content, media_type=tile.content_type, headers={"Cache-Control": "public, max-age=86400"})


# --- create


@router.api_route("/new", methods=READ)
def new_service(request: Request):
    s = get_ctx(request).settings.load()
    if not s.registration_enabled:
        return render(request, "public/closed.html")
    values = default_values(s, request_lang(request))
    return render(request, "public/new.html", {"values": values, "errors": {}, **form_options(s, ctx=get_ctx(request))})


@router.post("/new")
def create_service(request: Request, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    s = ctx.settings.load()
    t = translator(request)
    if not s.registration_enabled:
        return render(request, "public/closed.html")
    if form.get("website"):  # honeypot field, invisible to humans
        raise HTTPException(status_code=400, detail="The form could not be processed.")
    rate_limit(request, "create", s.creations_per_hour, 3600)
    values, errors = parse_service_form(form, s, ctx, t)
    svc = None
    if not errors:
        with ctx.db.session() as db:
            active = select(func.count()).select_from(Service).where(Service.status != "cancelled")
            if s.max_services and db.scalar(active) >= s.max_services:
                errors["form"] = t("Sorry – no more services can be created at the moment.")
            elif db.scalar(active.where(Service.email == values["email"])) >= s.max_services_per_email:
                errors["email"] = t(
                    "This email address already has {count} services.", count=s.max_services_per_email
                )
            else:
                svc = Service(serial=unique_serial(db), email=values["email"], status="active")
                apply_values(svc, values)
                code = None
                if s.require_email_confirmation:
                    svc.status = "unverified"
                    code = new_confirm_code(svc, s)
                elif s.require_admin_approval:
                    svc.status = "pending"
                else:
                    svc.activated_at = utcnow()
                if svc.channel == "telegram":
                    new_link_code(svc)
                db.add(svc)
                db.flush()
                log_event(db, "service", f"Service created ({svc.route_label}, {svc.channel})", service=svc)
                ctx.mailer.enqueue(
                    db,
                    "created",
                    svc.email,
                    lang=svc.lang,
                    service=svc,
                    confirm_code=code,
                    confirm_url=s.public_url(f"/confirm/{code}") if code else None,
                    manage_url=s.public_url(f"/m/{svc.serial}"),
                    needs_approval=s.require_admin_approval,
                )
    if errors or svc is None:
        return render(request, "public/new.html", {"values": values, "errors": errors, **form_options(s, ctx=ctx)}, 400)
    _remember(request, svc)
    request.session["created_serial"] = svc.serial
    return redirect("/created")


@router.get("/created")
def created(request: Request):
    ctx = get_ctx(request)
    with ctx.db.session() as db:
        svc = managed_service(request, db)
        webpush = webpush_context(request, db, svc) if svc is not None else {}
    if svc is None or request.session.get("created_serial") != svc.serial:
        return redirect("/manage")
    context = {"svc": svc, "status_labels": STATUS_LABELS, "telegram_link": telegram_link(request, svc)}
    return render(request, "public/created.html", {**context, **webpush, "webpush_from": "created"})


# --- find a service


@router.post("/lookup")
def lookup(request: Request, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    rate_limit(request, "lookup", ctx.settings.load().lookup_attempts_per_minute, 60)
    serial = normalize_serial(str(form.get("serial") or ""))
    svc = None
    if serial:
        with ctx.db.session() as db:
            svc = db.scalar(select(Service).where(Service.serial == serial))
    if svc is None:
        flash(request, translator(request)("No service was found with that serial number."), "error")
        return redirect("/#manage")
    _remember(request, svc)
    return redirect("/manage")


@router.get("/m/{serial}")
def manage_link(request: Request, serial: str):
    ctx = get_ctx(request)
    rate_limit(request, "lookup", ctx.settings.load().lookup_attempts_per_minute, 60)
    normalized = normalize_serial(serial)
    svc = None
    if normalized:
        with ctx.db.session() as db:
            svc = db.scalar(select(Service).where(Service.serial == normalized))
    if svc is None:
        flash(request, translator(request)("No service was found with that serial number."), "error")
        return redirect("/#manage")
    _remember(request, svc)
    return redirect("/manage")


@router.get("/forgot")
def forgot(request: Request):
    return render(request, "public/forgot.html", {"sent": False})


@router.post("/forgot")
def forgot_submit(request: Request, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    t = translator(request)
    rate_limit(request, "forgot", 5, 3600)
    email = normalize_email(str(form.get("email") or ""))
    if not is_email(email):
        flash(request, t("Enter a valid email address."), "error")
        return redirect("/forgot")
    rate_limit(request, "forgot-email", 3, 86400, key=email)
    s = ctx.settings.load()
    with ctx.db.session() as db:
        services = list(db.scalars(select(Service).where(Service.email == email).order_by(Service.created_at)))
        if services:
            links = {svc.serial: s.public_url(f"/m/{svc.serial}") for svc in services}
            ctx.mailer.enqueue(
                db, "forgot", email, lang=t.lang, services=services, links=links, status_labels=STATUS_LABELS
            )
            log_event(db, "service", "Serial numbers sent by email", details={"email": email})
    return render(request, "public/forgot.html", {"sent": True})


# --- confirmation


def _find_by_code(db: Session, code: str | None) -> Service | None:
    if not code:
        return None
    return db.scalar(
        select(Service).where(Service.confirm_code_hash == token_hash(code), Service.confirm_expires_at > utcnow())
    )


@router.get("/confirm/{code}")
def confirm_page(request: Request, code: str):
    ctx = get_ctx(request)
    rate_limit(request, "confirm", 20, 3600)
    normalized = normalize_confirm_code(code)
    with ctx.db.session() as db:
        svc = _find_by_code(db, normalized)
    return render(request, "public/confirm.html", {"svc": svc, "code": normalized}, 200 if svc else 404)


@router.post("/confirm")
def confirm_submit(request: Request, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    s = ctx.settings.load()
    t = translator(request)
    rate_limit(request, "confirm", 20, 3600)
    code = normalize_confirm_code(str(form.get("code") or ""))
    with ctx.db.session() as db:
        svc = _find_by_code(db, code)
        if svc is None:
            flash(request, t("That confirmation code is invalid or has expired."), "error")
            return redirect("/manage" if request.session.get("manage_serial") else "/")
        svc.confirm_code_hash = svc.confirm_expires_at = None
        if svc.pending_email:
            old_email, svc.email, svc.pending_email = svc.email, svc.pending_email, None
            log_event(db, "service", "Email address changed", service=svc, details={"old": old_email})
            if svc.status != "unverified":
                flash(request, t("Your new email address is confirmed."), "success")
        # A confirmed new address also confirms a service that was still waiting for its first confirmation.
        if svc.status == "unverified":
            if s.require_admin_approval:
                svc.status = "pending"
                flash(
                    request,
                    t("Thank you – your email address is confirmed. An administrator will activate the service soon."),
                    "success",
                )
            else:
                svc.status, svc.activated_at = "active", utcnow()
                flash(request, t("Thank you – your email address is confirmed and monitoring is active."), "success")
            log_event(db, "service", "Email address confirmed", service=svc)
        _remember(request, svc)
    return redirect("/manage")


# --- manage


def _manage_context(db: Session, request: Request, svc: Service, values=None, errors=None) -> dict[str, Any]:
    s = get_ctx(request).settings.load()
    now = local_now(s.timezone)
    watches = []
    for watch in service_watches(svc):
        window = next_window(watch, now)
        fetched_at, rows = snapshot_rows(db, svc, watch, now, tracking_minutes(s))
        watches.append(
            {
                "watch": watch,
                "window": window,
                "checks_from": window[0] - timedelta(minutes=watch.lead) if window else None,
                "fetched_at": fetched_at,
                "rows": rows,
            }
        )
    notifications = list(
        db.scalars(
            select(Event)
            .where(Event.service_id == svc.id, Event.category == "notify", Event.level == "info")
            .order_by(Event.ts.desc())
            .limit(10)
        )
    )
    return {
        "svc": svc,
        "tomorrow": now.date() + timedelta(days=1),
        "max_pause": now.date() + timedelta(days=MAX_PAUSE_DAYS),
        "values": values or service_values(svc),
        "errors": errors or {},
        "watches": watches,
        "notifications": notifications,
        "now": now,
        "token_hint": ("…" + svc.gotify_token[-4:]) if svc.gotify_token else "",
        "ntfy_token_hint": ("…" + svc.ntfy_token[-4:]) if svc.ntfy_token else "",
        "discord_hint": ("…" + svc.discord_webhook[-4:]) if svc.discord_webhook else "",
        "telegram_link": telegram_link(request, svc),
        **webpush_context(request, db, svc),
        "webpush_from": "manage",
        **form_options(s, svc, get_ctx(request)),
    }


@router.get("/manage")
def manage(request: Request):
    ctx = get_ctx(request)
    with ctx.db.session() as db:
        svc = managed_service(request, db)
        if svc is None:
            flash(request, translator(request)("Enter your serial number to manage your service."), "info")
            return redirect("/#manage")
        context = _manage_context(db, request, svc)
    return render(request, "public/manage.html", context)


def _require_managed(request: Request, db: Session) -> Service:
    svc = managed_service(request, db)
    if svc is None:
        raise HTTPException(status_code=404, detail="Enter your serial number on the front page to manage your service.")
    return svc


@router.post("/manage")
def manage_save(request: Request, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    s = ctx.settings.load()
    t = translator(request)
    with ctx.db.session() as db:
        svc = _require_managed(request, db)
    if svc.status in ("suspended", "cancelled"):
        flash(request, t("This service can no longer be changed."), "error")
        return redirect("/manage")
    rate_limit(request, "manage", 20, 3600, key=str(svc.id))
    values, errors = parse_service_form(form, s, ctx, t, existing=svc)
    with ctx.db.session() as db:
        svc = _require_managed(request, db)
        if errors:
            return render(request, "public/manage.html", _manage_context(db, request, svc, values, errors), 400)
        # Until the address is confirmed, the only email the service may send is the confirmation itself:
        # anybody can create a service with somebody else's address.
        notify_owner = s.email_on_changes and svc.status != "unverified"
        previous_channel = svc.channel
        changed = apply_values(svc, values)
        if changed & ROUTE_FIELDS:
            db.execute(delete(JourneyState).where(JourneyState.service_id == svc.id))
        if svc.channel != previous_channel:
            svc.delivery_fail_count, svc.delivery_last_error, svc.delivery_fail_alerted = 0, "", False
            if svc.channel == "telegram":
                new_link_code(svc)
            elif previous_channel == "webpush":
                forget_browsers(db, svc)
        manage_url = s.public_url(f"/m/{svc.serial}")
        mail_t = Translator(svc.lang)
        if values["email"] != svc.email:
            if s.require_email_confirmation:
                svc.pending_email = values["email"]
                code = new_confirm_code(svc, s)
                ctx.mailer.enqueue(
                    db,
                    "confirm_email",
                    svc.pending_email,
                    lang=svc.lang,
                    service=svc,
                    confirm_code=code,
                    confirm_url=s.public_url(f"/confirm/{code}"),
                )
                flash(
                    request,
                    t(
                        "We sent a confirmation code to {email}. The address changes once it is confirmed.",
                        email=svc.pending_email,
                    ),
                    "info",
                )
            else:
                if notify_owner:
                    ctx.mailer.enqueue(
                        db, "email_changed", svc.email, lang=svc.lang, service=svc, new_email=values["email"]
                    )
                svc.email = values["email"]
                changed.add("email")
        if changed:
            summary = describe_changes(changed, mail_t) + ([mail_t("email address")] if "email" in changed else [])
            log_event(db, "service", "Service updated: " + ", ".join(describe_changes(changed)), service=svc)
            if notify_owner:
                ctx.mailer.enqueue(
                    db, "updated", svc.email, lang=svc.lang, service=svc, changes=summary, manage_url=manage_url
                )
            flash(request, t("Your changes have been saved."), "success")
        elif not svc.pending_email:
            flash(request, t("Nothing was changed."), "info")
    return redirect("/manage")


@router.post("/manage/confirm")
def manage_confirm(request: Request, form: FormData = Depends(form_data)):
    return confirm_submit(request, form)


@router.post("/manage/webpush")
def webpush_add(request: Request, form: FormData = Depends(form_data)):
    """Connect the visitor's browser to the service (the script in app.js fills in the subscription)."""
    ctx = get_ctx(request)
    t = translator(request)
    back = redirect("/created" if form.get("from") == "created" else "/manage#browsers")
    endpoint, p256dh, auth = (str(form.get(name) or "").strip() for name in ("endpoint", "p256dh", "auth"))
    with ctx.db.session() as db:
        svc = _require_managed(request, db)
    if svc.channel != "webpush" or svc.status in ("suspended", "cancelled"):
        raise HTTPException(status_code=400, detail="This action is not possible right now.")
    rate_limit(request, "webpush", 20, 3600, key=str(svc.id))
    if not endpoint:
        flash(request, t("Browser notifications need JavaScript."), "error")
        return back
    try:
        check_subscription(endpoint, p256dh, auth)
    except UrlError as exc:
        flash(request, exc.text(t.lang), "error")
        return back
    with ctx.db.session() as db:
        svc = _require_managed(request, db)
        if not subscribe(db, svc, endpoint, p256dh, auth, browser_label(request.headers.get("user-agent", ""))):
            flash(request, t("This service already has {count} browsers – remove one first.", count=MAX_BROWSERS), "error")
            return back
        svc.delivery_fail_count, svc.delivery_last_error, svc.delivery_fail_alerted = 0, "", False
        log_event(db, "service", "Browser connected", service=svc)
    flash(request, t("Notifications are on in this browser."), "success")
    return back


@router.post("/manage/webpush/remove")
def webpush_remove(request: Request, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    with ctx.db.session() as db:
        svc = _require_managed(request, db)
        number = str(form.get("id") or "")
        browser = db.get(PushSubscription, int(number)) if number.isdecimal() and len(number) < 16 else None
        if browser is not None and browser.service_id == svc.id:
            db.delete(browser)
            log_event(db, "service", "Browser removed", service=svc)
            flash(request, translator(request)("The browser no longer shows your notifications."), "success")
    return redirect("/manage#browsers")


@router.post("/manage/{action}")
def manage_action(request: Request, action: str, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    s = ctx.settings.load()
    t = translator(request)
    if action == "test":
        with ctx.db.session() as db:
            svc = _require_managed(request, db)
        if svc.status not in CONFIRMED_STATUSES:
            flash(request, t("A test notification cannot be sent for this service right now."), "error")
            return redirect("/manage")
        rate_limit(request, "test", 5, 600, key=str(svc.id))
        try:
            ctx.notifier.send(Target.of(svc), test_message(s, svc.display_name, svc.lang))
        except DeliveryError as exc:
            flash(request, t("The test notification failed: {error}", error=exc.text(t.lang)), "error")
        else:
            sent = t("A test email is on its way.") if svc.channel == "email" else t("Test notification sent – check your app.")
            flash(request, sent, "success")
        return redirect("/manage")
    with ctx.db.session() as db:
        svc = _require_managed(request, db)
        if action == "forget":
            request.session.pop("manage_serial", None)
            flash(request, t("The service is no longer remembered in this browser."), "info")
            return redirect("/")
        if action == "pause" and svc.status == "active":
            resume_on = None
            if form.get("resume_on"):
                today = local_now(s.timezone).date()
                try:
                    resume_on = date.fromisoformat(str(form.get("resume_on")))
                except ValueError:
                    resume_on = None
                if resume_on is None or not today < resume_on <= today + timedelta(days=MAX_PAUSE_DAYS):
                    flash(request, t("Choose a day after today and within a year."), "error")
                    return redirect("/manage")
            svc.status, svc.resume_on = "paused", resume_on
            if resume_on is None:
                log_event(db, "service", "Paused by the owner", service=svc)
                flash(request, t("Monitoring is paused."), "success")
            else:
                log_event(db, "service", f"Paused by the owner until {resume_on:%Y-%m-%d}", service=svc)
                flash(request, t("Monitoring is paused. It starts again on {date}.", date=f"{resume_on:%d.%m.%Y}"), "success")
        elif action == "resume" and svc.status == "paused":
            svc.status, svc.resume_on = "active", None
            log_event(db, "service", "Resumed by the owner", service=svc)
            flash(request, t("Monitoring is active again."), "success")
        elif action == "telegram" and svc.channel == "telegram":
            new_link_code(svc)
            flash(request, t("A new Telegram link has been created."), "success")
            return redirect("/manage#notifications")
        elif action == "delete":
            if not form.get("confirm"):
                flash(request, t("Tick the box to confirm that the service should be deleted."), "error")
                return redirect("/manage#delete")
            log_event(db, "service", f"Deleted by the owner ({svc.route_label})", serial=svc.serial)
            if s.email_on_changes and svc.status != "unverified":
                ctx.mailer.enqueue(
                    db,
                    "status",
                    svc.email,
                    lang=svc.lang,
                    serial=svc.serial,
                    route=svc.route_label,
                    action="deleted",
                    by_admin=False,
                )
            db.delete(svc)
            request.session.pop("manage_serial", None)
            flash(request, t("The service has been deleted."), "success")
            return redirect("/")
        elif action == "serial" and svc.status in CONFIRMED_STATUSES:
            rate_limit(request, "serial", 3, 86400, key=str(svc.id))
            old_serial, svc.serial = svc.serial, unique_serial(db)
            log_event(db, "service", "Serial number replaced by the owner", service=svc)
            ctx.mailer.enqueue(
                db,
                "serial_changed",
                svc.email,
                lang=svc.lang,
                service=svc,
                old_serial=old_serial,
                by_owner=True,
                manage_url=s.public_url(f"/m/{svc.serial}"),
            )
            _remember(request, svc)  # this browser keeps access; every other one loses it
            flash(
                request,
                t("Your service has a new serial number: {serial}. The old one no longer works.", serial=svc.serial),
                "success",
            )
        elif action == "resend" and (svc.status == "unverified" or svc.pending_email):
            rate_limit(request, "resend", 3, 3600, key=str(svc.id))
            code = new_confirm_code(svc, s)
            template = "confirm_email" if svc.pending_email else "created"
            ctx.mailer.enqueue(
                db,
                template,
                svc.pending_email or svc.email,
                lang=svc.lang,
                service=svc,
                confirm_code=code,
                confirm_url=s.public_url(f"/confirm/{code}"),
                manage_url=s.public_url(f"/m/{svc.serial}"),
                needs_approval=s.require_admin_approval,
            )
            flash(request, t("A new confirmation email is on its way."), "success")
        else:
            raise HTTPException(status_code=400, detail="This action is not possible right now.")
    return redirect("/manage")


# --- privacy


@router.api_route("/privacy", methods=READ)
def privacy(request: Request):
    return render(request, "public/privacy.html")


@router.api_route("/license", methods=READ)
def license_page(request: Request):
    """The AGPL asks for the terms and the source code to be offered to everybody who uses the site."""
    return render(request, "public/license.html", {"license_text": license_text()})


@router.get("/privacy/request")
def privacy_request_form(request: Request, type: str = "access"):
    kind = type if type in PRIVACY_KINDS else "access"
    return render(request, "public/privacy_request.html", {"kind": kind, "email": "", "message": "", "errors": {}})


@router.post("/privacy/request")
def privacy_request_submit(request: Request, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    s = ctx.settings.load()
    t = translator(request)
    if form.get("website"):
        raise HTTPException(status_code=400, detail="The form could not be processed.")
    rate_limit(request, "privacy", 5, 3600)
    kind = str(form.get("kind") or "")
    kind = kind if kind in PRIVACY_KINDS else "access"
    email = normalize_email(str(form.get("email") or ""))
    message = str(form.get("message") or "").strip()[:2000]
    if not is_email(email):
        context = {"kind": kind, "email": email, "message": message, "errors": {"email": t("Enter a valid email address.")}}
        return render(request, "public/privacy_request.html", context, 400)
    rate_limit(request, "privacy-email", 3, 86400, key=email)
    with ctx.db.session() as db:
        data_request, code = new_request(db, kind, email, message, t.lang)
        ctx.mailer.enqueue(
            db,
            "privacy_verify",
            email,
            lang=t.lang,
            kind=kind,
            code=code,
            verify_url=s.public_url(f"/privacy/verify/{code}"),
            hours=VERIFY_HOURS,
        )
        log_event(db, "privacy", f"New {kind} request #{data_request.id} (waiting for confirmation)")
    return render(request, "public/privacy_sent.html", {"kind": kind, "email": email})


@router.get("/privacy/verify/{code}")
def privacy_verify_page(request: Request, code: str):
    ctx = get_ctx(request)
    rate_limit(request, "privacy-verify", 20, 3600)
    normalized = normalize_confirm_code(code)
    with ctx.db.session() as db:
        data_request = find_unverified(db, normalized)
    status = 200 if data_request else 404
    return render(request, "public/privacy_verify.html", {"req": data_request, "code": normalized, "done": False}, status)


@router.post("/privacy/verify")
def privacy_verify_submit(request: Request, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    s = ctx.settings.load()
    rate_limit(request, "privacy-verify", 20, 3600)
    code = normalize_confirm_code(str(form.get("code") or ""))
    with ctx.db.session() as db:
        data_request = find_unverified(db, code)
        if data_request is None:
            return render(request, "public/privacy_verify.html", {"req": None, "code": code, "done": False}, 404)
        data_request.status, data_request.verified_at, data_request.verify_hash = "open", utcnow(), None
        log_event(db, "privacy", f"{data_request.kind.capitalize()} request #{data_request.id} confirmed")
        due = data_request.verified_at + timedelta(days=s.privacy_deadline_days)
        ctx.email_admin(
            db,
            f"New privacy request: {data_request.kind}",
            f"A {data_request.kind} request (#{data_request.id}) was confirmed by its sender.\n"
            f"Please answer by {due:%d.%m.%Y} in Admin → Privacy.",
        )
    return render(request, "public/privacy_verify.html", {"req": data_request, "code": code, "done": True})
