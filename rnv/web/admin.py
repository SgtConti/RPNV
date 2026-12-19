"""Admin interface, protected by password + TOTP."""

from __future__ import annotations

import json
import secrets
import time
from datetime import date, datetime, timedelta
from typing import Any

import segno
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from fastapi.responses import RedirectResponse, Response

from ..events import log_event
from ..i18n import STATUS_LABELS, Translator
from ..models import (
    DATA_REQUEST_STATUSES,
    SERVICE_STATUSES,
    AdminAccount,
    DataRequest,
    Event,
    JourneyState,
    OutboxEmail,
    Service,
)
from ..monitor import dry_run, effective_interval, enforce_service_limits, forecast_calls
from ..notify import DeliveryError, Target, TelegramBot, TelegramError, test_message
from ..privacy import deadline, erase_data, export_json, services_for
from ..rejseplan import ALL_PRODUCTS, PRODUCT_CLASSES, TRAIN_PRODUCTS, RejseplanError, fetch_route
from ..security import (
    MIN_PASSWORD_LENGTH,
    hash_password,
    new_totp_secret,
    token_hash,
    totp_uri,
    verify_password,
    verify_totp,
)
from ..serials import normalize_serial
from ..settings import DEFINITIONS, KEEP, SECTIONS, SettingError, Settings, parse_input
from ..stations import search_stations
from ..telegram import new_link_code
from ..timeutil import local_now, utcnow
from ..validators import is_email, normalize_email
from ..webpush import forget_browsers, subscriptions
from .common import client_bucket, client_ip, csrf_protect, flash, form_data, get_ctx, rate_limit, redirect, render
from .forms import ROUTE_FIELDS, apply_values, describe_changes, parse_service_form, service_values
from .public import form_options, new_confirm_code, telegram_link, unique_serial
from .sessions import ROTATE_KEY

PAGE_SIZE = 50
PENDING_LOGIN_SECONDS = 300
MAX_CODE_ATTEMPTS = 5  # per login, then the password is asked again
MAX_TOTP_FAILURES = 10  # code attempts per 15 minutes across all clients
MAX_UNKNOWN_LOGINS = 200  # password attempts per hour from browsers that never logged in, across all clients
TOTP_ISSUER = "RPNV"
# Browsers that completed a login get a random "device" cookie (hashes kept in the settings state).
# They are exempt from the global login limit, so a flood of attempts cannot lock the admin out.
DEVICE_COOKIE = "rnv_admin_device"
DEVICE_COOKIE_SECURE = "__Host-rnv_admin_device"
DEVICES_STATE = "admin_devices"
MAX_DEVICES = 10
DEVICE_MAX_AGE = 400 * 86400
EVENT_CATEGORIES = ("service", "notify", "api", "email", "admin", "privacy", "security", "system")
ENGLISH = Translator("en")


class LoginRequired(Exception):
    pass


def require_admin(request: Request) -> None:
    ctx = get_ctx(request)
    s = ctx.settings.load()
    info = request.session.get("admin")
    if not isinstance(info, dict):
        raise LoginRequired
    now = time.time()
    with ctx.db.session() as db:
        account = db.get(AdminAccount, 1)
    idle = now - float(info.get("seen", 0)) > s.admin_session_minutes * 60
    too_old = now - float(info.get("login", 0)) > s.admin_session_max_hours * 3600
    if account is None or info.get("epoch") != account.session_epoch or idle or too_old:
        request.session.pop("admin", None)
        raise LoginRequired
    if now - float(info.get("seen", 0)) > 30:
        info["seen"] = now


auth_router = APIRouter(dependencies=[Depends(csrf_protect)])
router = APIRouter(dependencies=[Depends(csrf_protect), Depends(require_admin)])


# --- login


def _pending_login(request: Request) -> dict[str, Any] | None:
    info = request.session.get("admin_pending")
    if not isinstance(info, dict) or time.time() - float(info.get("ts", 0)) > PENDING_LOGIN_SECONDS:
        request.session.pop("admin_pending", None)
        request.session.pop("admin_enroll_secret", None)
        return None
    return info


def _failed_code(request: Request, info: dict[str, Any], retry_url: str):
    info["attempts"] = int(info.get("attempts", 0)) + 1
    if info["attempts"] >= MAX_CODE_ATTEMPTS:
        request.session.pop("admin_pending", None)
        request.session.pop("admin_enroll_secret", None)
        flash(request, "Too many wrong codes. Please log in again.", "error")
        return redirect("/admin/login")
    flash(request, "Wrong or expired code.", "error")
    return redirect(retry_url)


def _device_cookie(request: Request) -> str:
    return DEVICE_COOKIE_SECURE if request.url.scheme == "https" else DEVICE_COOKIE


def _known_device(request: Request) -> bool:
    token = request.cookies.get(_device_cookie(request), "")
    if len(token) < 32:
        return False
    ctx = get_ctx(request)
    with ctx.db.session() as db:
        return token_hash(token) in ctx.settings.get_state(db, DEVICES_STATE, [])


def _remember_device(request: Request, response: RedirectResponse) -> None:
    if _known_device(request):
        return
    ctx = get_ctx(request)
    token = secrets.token_urlsafe(32)
    with ctx.db.session() as db:
        devices = [token_hash(token), *ctx.settings.get_state(db, DEVICES_STATE, [])][:MAX_DEVICES]
        ctx.settings.set_state(db, DEVICES_STATE, devices)
    response.set_cookie(
        _device_cookie(request),
        token,
        max_age=DEVICE_MAX_AGE,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
    )


def _complete_login(request: Request, epoch: int):
    request.session.pop("admin_pending", None)
    request.session.pop("admin_enroll_secret", None)
    now = time.time()
    request.session["admin"] = {"epoch": epoch, "login": now, "seen": now}
    request.session[ROTATE_KEY] = True
    target = str(request.session.pop("admin_next", "") or "")
    response = redirect(target if target.startswith("/admin/") else "/admin/")
    _remember_device(request, response)
    return response


@auth_router.get("/login")
def login_page(request: Request):
    return render(request, "admin/login.html")


@auth_router.post("/login")
def login_submit(request: Request, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    s = ctx.settings.load()
    rate_limit(request, "admin-login", s.login_attempts_per_15min, 900)
    if not _known_device(request):
        # Slows down guessing from many addresses; the admin's own browsers are exempt (see DEVICE_COOKIE).
        rate_limit(request, "admin-login", MAX_UNKNOWN_LOGINS, 3600, key="all")
    password = str(form.get("password") or "")
    with ctx.db.session() as db:
        account = db.get(AdminAccount, 1)
        ok = account is not None and verify_password(password, account.password_hash)
        enrolled = bool(account is not None and account.totp_secret)
        if not ok:
            log_event(db, "security", f"Failed admin login from {client_ip(request)}", level="warning")
    if not ok:
        flash(request, "Wrong password.", "error")
        return redirect("/admin/login")
    ctx.limiter.reset(f"admin-login:{client_bucket(request)}")
    request.session.pop("admin", None)
    request.session["admin_pending"] = {"ts": time.time(), "attempts": 0, "enroll": not enrolled}
    if not enrolled:
        request.session["admin_enroll_secret"] = new_totp_secret()
    request.session[ROTATE_KEY] = True
    return redirect("/admin/totp" if enrolled else "/admin/enroll")


@auth_router.get("/totp")
def totp_page(request: Request):
    info = _pending_login(request)
    if info is None or info.get("enroll"):
        return redirect("/admin/login")
    return render(request, "admin/totp.html")


@auth_router.post("/totp")
def totp_submit(request: Request, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    info = _pending_login(request)
    if info is None or info.get("enroll"):
        return redirect("/admin/login")
    # Global limit: whoever gets here knows the password, so slow down code guessing from anywhere.
    rate_limit(request, "admin-totp", MAX_TOTP_FAILURES, 900, key="all")
    ip = client_ip(request)
    with ctx.db.session() as db:
        account = db.get(AdminAccount, 1)
        step = None
        if account is not None and account.totp_secret:
            step = verify_totp(account.totp_secret, str(form.get("code") or ""), account.totp_last_step)
        if step is None:
            log_event(db, "security", f"Wrong admin TOTP code from {ip}", level="warning")
            ctx.alert_admin(
                db,
                "totp_failure",
                "Wrong two-factor code after a correct admin password",
                f"Somebody at {ip} entered the correct admin password but a wrong authenticator code.\n"
                "If this was not you, change the admin password now (Admin → Security).",
                min_interval=timedelta(hours=1),
            )
        else:
            account.totp_last_step = step
            epoch = account.session_epoch
            log_event(db, "security", f"Admin logged in from {ip}")
    if step is None:
        return _failed_code(request, info, "/admin/totp")
    ctx.limiter.reset("admin-totp:all")
    return _complete_login(request, epoch)


@auth_router.get("/enroll")
def enroll_page(request: Request):
    info = _pending_login(request)
    secret = request.session.get("admin_enroll_secret")
    if info is None or not info.get("enroll") or not secret:
        return redirect("/admin/login")
    uri = totp_uri(secret, "admin", TOTP_ISSUER)
    return render(
        request,
        "admin/enroll.html",
        {
            "qr": segno.make(uri, error="m").svg_data_uri(scale=5, border=2),
            "secret": " ".join(secret[i : i + 4] for i in range(0, len(secret), 4)),
        },
    )


@auth_router.post("/enroll")
def enroll_submit(request: Request, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    info = _pending_login(request)
    secret = request.session.get("admin_enroll_secret")
    if info is None or not info.get("enroll") or not secret:
        return redirect("/admin/login")
    rate_limit(request, "admin-totp", MAX_TOTP_FAILURES, 900, key="all")
    step = verify_totp(secret, str(form.get("code") or ""))
    if step is None:
        return _failed_code(request, info, "/admin/enroll")
    with ctx.db.session() as db:
        account = db.get(AdminAccount, 1)
        if account is None or account.totp_secret:
            flash(request, "Two-factor authentication is already set up. Please log in again.", "error")
            return redirect("/admin/login")
        account.totp_secret, account.totp_last_step = secret, step
        epoch = account.session_epoch
        log_event(db, "security", f"Two-factor authentication set up from {client_ip(request)}")
    flash(request, "Two-factor authentication is set up. Keep your authenticator app safe.", "success")
    return _complete_login(request, epoch)


@auth_router.post("/logout")
def logout(request: Request):
    request.session.pop("admin", None)
    flash(request, "You have been logged out.", "info")
    return redirect("/admin/login")


# --- dashboard


def _checklist(
    s: Settings, untrusted_proxy: str = "", overdue: int = 0, stations: dict[str, Any] | None = None
) -> list[tuple[str, str, str]]:
    items = []
    if s.station_list_url and stations is not None and not stations.get("stations"):
        problem = f" Last attempt failed: {stations['error']}" if stations.get("error") else ""
        items.append(
            (
                "warning",
                "The station list has not been imported yet, so station search uses the API (and its reserve)." + problem,
                "/admin/settings#api",
            )
        )
    if overdue:
        items.append(("error", f"{overdue} privacy request(s) are past their deadline.", "/admin/privacy?status=open"))
    if untrusted_proxy:
        items.append(
            (
                "error",
                f"Requests arrive through a proxy at {untrusted_proxy} that is not trusted, so all visitors share "
                f"one address in the rate limits. Set FORWARDED_ALLOW_IPS={untrusted_proxy} and restart.",
                "/admin/settings#environment",
            )
        )
    if s.api_demo_mode:
        items.append(("warning", "Demo mode is on – train data is simulated.", "/admin/settings#api"))
    elif s.api_source == "transitous" and not s.transitous_contact.strip():
        items.append(("error", "Transitous is the data source but no contact is set – nothing can be monitored yet.", "/admin/settings#api"))
    elif s.api_source == "rejseplanen" and not s.api_access_id:
        items.append(("error", "No Rejseplanen access ID is set – nothing can be monitored yet.", "/admin/settings#api"))
    if not s.api_demo_mode and s.api_fallback == "transitous" and not s.transitous_contact.strip():
        items.append(("warning", "The Transitous fallback needs a contact – it is not used until one is set.", "/admin/settings#api"))
    if not s.smtp_configured:
        if s.require_email_confirmation:
            items.append(("error", "SMTP is not configured, so new services cannot be confirmed.", "/admin/settings#smtp"))
        else:
            items.append(("warning", "SMTP is not configured – no emails can be sent.", "/admin/settings#smtp"))
    if not s.public_base_url:
        items.append(("warning", "No public base URL is set – emails cannot contain links.", "/admin/settings#general"))
    if not s.admin_email:
        items.append(("warning", "No admin email is set – you will not receive alerts.", "/admin/settings#general"))
    if not s.poller_enabled:
        items.append(("warning", "Polling is switched off.", "/admin/settings#polling"))
    if not s.available_channels:
        items.append(("error", "No delivery channel is available – users cannot be notified.", "/admin/settings#channels"))
    if not (s.privacy_controller and (s.privacy_email or s.contact_email)):
        items.append(("warning", "The privacy policy lacks the controller's name or contact email.", "/admin/settings#privacy"))
    return items


@router.get("/")
def dashboard(request: Request):
    ctx = get_ctx(request)
    s = ctx.settings.load()
    now = local_now(s.timezone)
    with ctx.db.session() as db:
        counts = dict(db.execute(select(Service.status, func.count()).group_by(Service.status)).all())
        active = list(db.scalars(select(Service).where(Service.status == "active")))
        calls_today, errors_today = ctx.usage.day(db, now.date())
        polling_month, other_month = ctx.usage.month(db, now.date())
        calls_month = polling_month + other_month
        forecast_month, forecast_remaining = forecast_calls(active, s, now.date())
        since = utcnow() - timedelta(hours=24)
        notifications = db.scalar(
            select(func.count()).select_from(Event).where(Event.category == "notify", Event.level == "info", Event.ts >= since)
        )
        failing = db.scalar(
            select(func.count()).select_from(Service).where(Service.status == "active", Service.delivery_fail_count > 0)
        )
        email_counts = dict(db.execute(select(OutboxEmail.status, func.count()).group_by(OutboxEmail.status)).all())
        events = list(db.scalars(select(Event).order_by(Event.ts.desc()).limit(15)))
        open_requests = list(db.scalars(select(DataRequest).where(DataRequest.status == "open")))
    overdue = sum(1 for r in open_requests if deadline(r, s.privacy_deadline_days) < utcnow())
    return render(
        request,
        "admin/dashboard.html",
        {
            "counts": counts,
            "total": sum(counts.values()),
            "calls_today": calls_today,
            "errors_today": errors_today,
            "calls_month": calls_month,
            "polling_month": polling_month,
            "other_month": other_month,
            "usage_pct": min(100, round(100 * calls_month / max(1, s.api_monthly_limit))),
            "forecast_month": forecast_month,
            "interval": effective_interval(s, forecast_remaining, polling_month),
            "notifications": notifications,
            "failing": failing,
            "email_counts": email_counts,
            "events": events,
            "checklist": _checklist(s, ctx.untrusted_proxy, overdue, ctx.stations.status()),
            "poller": ctx.poller.status,
            "status_labels": STATUS_LABELS,
            "open_requests": len(open_requests),
            "overdue_requests": overdue,
        },
    )


@router.post("/poller/run")
def poller_run(request: Request):
    get_ctx(request).poller.trigger()
    flash(request, "All active routes will be checked now.", "success")
    return redirect("/admin/")


@router.post("/poller/toggle")
def poller_toggle(request: Request):
    ctx = get_ctx(request)
    enabled = not ctx.settings.load().poller_enabled
    ctx.settings.update({"poller_enabled": enabled})
    with ctx.db.session() as db:
        log_event(db, "admin", "Polling " + ("enabled" if enabled else "disabled"))
    flash(request, "Polling is now " + ("enabled." if enabled else "disabled."), "success")
    return redirect("/admin/")


# --- services


@router.get("/services")
def services_page(request: Request, status: str = "", q: str = "", page: int = 1):
    ctx = get_ctx(request)
    page = max(1, page)
    statement = select(Service)
    if status in SERVICE_STATUSES:
        statement = statement.where(Service.status == status)
    q = q.strip()
    if q:
        serial = normalize_serial(q)
        if serial:
            statement = statement.where(Service.serial == serial)
        else:
            like = f"%{q}%"
            statement = statement.where(
                or_(
                    Service.email.ilike(like),
                    Service.label.ilike(like),
                    Service.origin_name.ilike(like),
                    Service.dest_name.ilike(like),
                    Service.serial.ilike(like),
                )
            )
    with ctx.db.session() as db:
        total = db.scalar(select(func.count()).select_from(statement.subquery())) or 0
        services = list(
            db.scalars(statement.order_by(Service.created_at.desc()).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE))
        )
        counts = dict(db.execute(select(Service.status, func.count()).group_by(Service.status)).all())
    return render(
        request,
        "admin/services.html",
        {
            "services": services,
            "total": total,
            "page": page,
            "pages": max(1, -(-total // PAGE_SIZE)),
            "status": status,
            "q": q,
            "counts": counts,
            "statuses": SERVICE_STATUSES,
            "status_labels": STATUS_LABELS,
        },
    )


def _get_service(db: Session, service_id: int) -> Service:
    svc = db.get(Service, service_id)
    if svc is None:
        raise HTTPException(status_code=404, detail="Service not found.")
    return svc


def _service_context(db: Session, request: Request, svc: Service, values=None, errors=None, dry=None) -> dict[str, Any]:
    s = get_ctx(request).settings.load()
    return {
        "svc": svc,
        "values": values or service_values(svc),
        "errors": errors or {},
        "states": list(
            db.scalars(
                select(JourneyState)
                .where(JourneyState.service_id == svc.id)
                .order_by(JourneyState.planned_dep.desc())
                .limit(40)
            )
        ),
        "events": list(
            db.scalars(select(Event).where(Event.service_id == svc.id).order_by(Event.ts.desc()).limit(40))
        ),
        "emails": list(
            db.scalars(select(OutboxEmail).where(OutboxEmail.service_id == svc.id).order_by(OutboxEmail.id.desc()).limit(10))
        ),
        "dry": dry,
        "parse_summary": json.loads,
        "token_hint": ("…" + svc.gotify_token[-4:]) if svc.gotify_token else "",
        "ntfy_token_hint": ("…" + svc.ntfy_token[-4:]) if svc.ntfy_token else "",
        "discord_hint": ("…" + svc.discord_webhook[-4:]) if svc.discord_webhook else "",
        "telegram_link": telegram_link(request, svc),
        "browsers": subscriptions(db, svc.id),
        **form_options(s, svc, get_ctx(request)),
    }


@router.get("/services/{service_id}")
def service_page(request: Request, service_id: int):
    ctx = get_ctx(request)
    with ctx.db.session() as db:
        svc = _get_service(db, service_id)
        context = _service_context(db, request, svc)
    return render(request, "admin/service.html", context)


@router.post("/services/{service_id}")
def service_save(request: Request, service_id: int, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    s = ctx.settings.load()
    with ctx.db.session() as db:
        svc = _get_service(db, service_id)
    values, errors = parse_service_form(form, s, ctx, ENGLISH, existing=svc)
    admin_note = str(form.get("admin_note") or "").strip()[:4000]
    with ctx.db.session() as db:
        svc = _get_service(db, service_id)
        if errors:
            return render(request, "admin/service.html", _service_context(db, request, svc, values, errors), 400)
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
        if values["email"] != svc.email:
            svc.email = values["email"]
            changed.add("email")
            if svc.pending_email:
                svc.pending_email = svc.confirm_code_hash = svc.confirm_expires_at = None
        svc.admin_note = admin_note
        if changed:
            summary = describe_changes(changed) + (["email address"] if "email" in changed else [])
            log_event(db, "admin", "Updated by admin: " + ", ".join(summary), service=svc)
            if form.get("notify_user"):
                owner_t = Translator(svc.lang)
                ctx.mailer.enqueue(
                    db,
                    "updated",
                    svc.email,
                    lang=svc.lang,
                    service=svc,
                    changes=describe_changes(changed, owner_t) + ([owner_t("email address")] if "email" in changed else []),
                    by_admin=True,
                    manage_url=s.public_url(f"/m/{svc.serial}"),
                )
    flash(request, "Service saved.", "success")
    return redirect(f"/admin/services/{service_id}")


@router.post("/services/{service_id}/action")
def service_action(request: Request, service_id: int, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    s = ctx.settings.load()
    action = str(form.get("action") or "")
    reason = str(form.get("reason") or "").strip()[:1000]
    notify_user = bool(form.get("notify_user"))

    if action == "test":
        with ctx.db.session() as db:
            svc = _get_service(db, service_id)
        try:
            ctx.notifier.send(Target.of(svc), test_message(s, svc.display_name, svc.lang))
        except DeliveryError as exc:
            flash(request, f"Test notification failed: {exc}", "error")
        else:
            flash(request, f"Test notification sent via {svc.channel}.", "success")
        return redirect(f"/admin/services/{service_id}")

    if action == "check":
        with ctx.db.session() as db:
            svc = _get_service(db, service_id)
        try:
            dry = dry_run(ctx, svc)
        except RejseplanError as exc:
            flash(request, f"Check failed: {exc}", "error")
            return redirect(f"/admin/services/{service_id}")
        with ctx.db.session() as db:
            svc = _get_service(db, service_id)
            context = _service_context(db, request, svc, dry=dry)
        return render(request, "admin/service.html", context)

    with ctx.db.session() as db:
        svc = _get_service(db, service_id)
        manage_url = s.public_url(f"/m/{svc.serial}")

        def tell_user(what: str, service: Service | None = svc) -> None:
            if notify_user:
                ctx.mailer.enqueue(
                    db,
                    "status",
                    svc.email,
                    lang=svc.lang,
                    service=service,
                    serial=svc.serial,
                    route=svc.route_label,
                    action=what,
                    by_admin=True,
                    reason=reason,
                    manage_url=manage_url,
                )

        if action == "activate":
            if svc.status == "active":
                flash(request, "The service is already active.", "info")
            else:
                previous = svc.status
                svc.status, svc.status_reason, svc.resume_on = "active", "", None
                svc.activated_at = svc.activated_at or utcnow()
                if previous == "unverified":
                    svc.confirm_code_hash = svc.confirm_expires_at = None
                log_event(db, "admin", f"Activated by admin (was {previous})", service=svc)
                tell_user("activated")
                flash(request, "The service is active.", "success")
        elif action in ("suspend", "cancel"):
            svc.status = "suspended" if action == "suspend" else "cancelled"
            svc.status_reason = reason
            log_event(db, "admin", f"{svc.status.capitalize()} by admin" + (f": {reason}" if reason else ""), service=svc)
            tell_user(svc.status)
            flash(request, f"The service is {svc.status}.", "success")
        elif action == "delete":
            if not form.get("confirm"):
                flash(request, "Tick the confirmation box to delete the service.", "error")
                return redirect(f"/admin/services/{service_id}")
            tell_user("deleted", None)
            log_event(db, "admin", f"Deleted by admin ({svc.route_label})" + (f": {reason}" if reason else ""), serial=svc.serial)
            db.delete(svc)
            flash(request, "The service has been deleted.", "success")
            return redirect("/admin/services")
        elif action == "telegram_link" and svc.channel == "telegram":
            new_link_code(svc)
            flash(request, "A new Telegram connect link was created (see Settings → Notifications).", "success")
        elif action == "resend":
            code = new_confirm_code(svc, s) if svc.status == "unverified" else None
            ctx.mailer.enqueue(
                db,
                "created",
                svc.email,
                lang=svc.lang,
                service=svc,
                confirm_code=code,
                confirm_url=s.public_url(f"/confirm/{code}") if code else None,
                manage_url=manage_url,
                needs_approval=svc.status == "pending",
            )
            flash(request, "The service email has been sent again.", "success")
        elif action == "regenerate":
            old = svc.serial
            svc.serial = unique_serial(db)
            log_event(db, "admin", f"Serial number replaced (old: {old})", service=svc)
            ctx.mailer.enqueue(
                db,
                "serial_changed",
                svc.email,
                lang=svc.lang,
                service=svc,
                old_serial=old,
                manage_url=s.public_url(f"/m/{svc.serial}"),
            )
            flash(request, f"New serial number: {svc.serial}. The owner has been emailed.", "success")
        elif action == "reset_state":
            db.execute(delete(JourneyState).where(JourneyState.service_id == svc.id))
            svc.delivery_fail_count, svc.delivery_fail_alerted, svc.delivery_last_error = 0, False, ""
            log_event(db, "admin", "Notification memory reset", service=svc)
            flash(request, "Notification memory cleared – current disruptions will be notified again.", "success")
        else:
            raise HTTPException(status_code=400, detail="Unknown action.")
    return redirect(f"/admin/services/{service_id}")


# --- settings


def _settings_context(request: Request, errors=None, submitted=None) -> dict[str, Any]:
    ctx = get_ctx(request)
    values = ctx.settings.load().as_dict()
    values.update(submitted or {})
    sections = [
        {"key": key, "title": title, "description": description, "defs": [d for d in DEFINITIONS if d.section == key]}
        for key, title, description in SECTIONS
    ]
    return {
        "sections": sections,
        "values": values,
        "errors": errors or {},
        "boot": ctx.boot,
        "available_channels": ctx.settings.load().available_channels,
        "telegram_error": ctx.telegram.last_error,
        "station_list": ctx.stations.status(),
        "tile_cache": ctx.tiles.size(),
    }


@router.get("/settings")
def settings_page(request: Request):
    return render(request, "admin/settings.html", _settings_context(request))


@router.post("/settings")
def settings_save(request: Request, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    section = str(form.get("section") or "")
    definitions = [d for d in DEFINITIONS if d.section == section]
    if not definitions:
        raise HTTPException(status_code=400, detail="Unknown settings section.")
    changes: dict[str, Any] = {}
    errors: dict[str, str] = {}
    submitted: dict[str, Any] = {}
    for defn in definitions:
        raw = form.get(defn.key)
        try:
            value = parse_input(defn, None if raw is None else str(raw), clear=bool(form.get(f"{defn.key}__clear")))
        except SettingError as exc:
            errors[defn.key] = str(exc)
            submitted[defn.key] = raw
            continue
        if value is not KEEP:
            changes[defn.key] = value
            if defn.kind != "secret":
                submitted[defn.key] = value
    merged = {**ctx.settings.load().as_dict(), **changes}
    if merged["default_lead_minutes"] > merged["max_lead_minutes"]:
        errors["default_lead_minutes"] = "Must not be larger than the max lead time."
    if merged["min_delay_threshold"] > merged["max_delay_threshold"]:
        errors["min_delay_threshold"] = "Must not be larger than the max delay threshold."
    elif not merged["min_delay_threshold"] <= merged["default_delay_threshold"] <= merged["max_delay_threshold"]:
        errors["default_delay_threshold"] = "Must be between the min and max delay threshold."
    if merged["renotify_step_minutes"] < merged["min_renotify_step_minutes"]:
        errors["renotify_step_minutes"] = "Must not be smaller than the min delay update step."
    if not all(part in merged["map_tile_url"] for part in ("{z}", "{x}", "{y}")):
        errors["map_tile_url"] = "The URL must contain {z}, {x} and {y}."
    if merged["api_reserve_calls"] >= merged["api_monthly_limit"]:
        errors["api_reserve_calls"] = "Must be lower than the monthly limit."
    if errors:
        flash(request, "Please correct the highlighted settings.", "error")
        return render(request, "admin/settings.html", _settings_context(request, errors, submitted), 400)
    tile_source_changed = "map_tile_url" in changes and changes["map_tile_url"] != ctx.settings.load().map_tile_url
    ctx.settings.update(changes)
    if tile_source_changed:
        ctx.tiles.clear()  # tiles of the old provider must not be shown with the new provider's credit
    adjusted = 0
    with ctx.db.session() as db:
        log_event(db, "admin", f"Settings saved ({section})")
        if section == "registration":
            adjusted = enforce_service_limits(db, ctx.settings.load())
    flash(request, "Settings saved.", "success")
    if adjusted:
        flash(request, f"{adjusted} existing service(s) were adjusted to the new lead time / delay limits.", "info")
    return redirect(f"/admin/settings#{section}")


@router.post("/settings/clear-tiles")
def settings_clear_tiles(request: Request):
    ctx = get_ctx(request)
    ctx.tiles.clear()
    with ctx.db.session() as db:
        log_event(db, "admin", "Map tile cache cleared")
    flash(request, "The tile cache was cleared.", "success")
    return redirect("/admin/settings#map")


@router.post("/settings/test-email")
def settings_test_email(request: Request, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    s = ctx.settings.load()
    to = normalize_email(str(form.get("to") or "") or s.admin_email)
    if not is_email(to):
        flash(request, "Enter a valid recipient address.", "error")
        return redirect("/admin/settings#smtp")
    try:
        ctx.mailer.send_now(to, f"{s.site_name}: test email", "This is a test email from RPNV.\n\nSMTP works.\n")
    except Exception as exc:  # report any SMTP/SSL/socket problem to the admin
        flash(request, f"Sending failed: {exc.__class__.__name__}: {exc}", "error")
    else:
        flash(request, f"Test email sent to {to}.", "success")
    return redirect("/admin/settings#smtp")


@router.post("/settings/test-api")
def settings_test_api(request: Request):
    ctx = get_ctx(request)
    try:
        results = search_stations(ctx, "København", use_cache=False, admin=True)
    except RejseplanError as exc:
        flash(request, f"API test failed: {exc}", "error")
    else:
        names = ", ".join(r["name"] for r in results[:4]) or "no stations"
        flash(request, f"The API answered: {len(results)} stations for “København” ({names}).", "success")
    return redirect("/admin/settings#api")


@router.post("/settings/update-stations")
def settings_update_stations(request: Request):
    ctx = get_ctx(request)
    if not ctx.settings.load().station_list_url:
        flash(request, "Enter the address of the station list first.", "error")
        return redirect("/admin/settings#api")
    result = ctx.stations.update_now()
    status = ctx.stations.status()
    if result == "started":
        flash(request, "The station list is being updated – reload this page in a minute.", "info")
    elif result == "updated":
        flash(request, f"Station list updated: {status.get('count', 0)} stations.", "success")
    elif result == "unchanged":
        flash(request, "The station list has not changed since the last update.", "info")
    else:
        flash(request, f"Updating the station list failed: {status.get('error', 'unknown error')}", "error")
    return redirect("/admin/settings#api")


@router.post("/settings/test-channel")
def settings_test_channel(request: Request, form: FormData = Depends(form_data)):
    """Send a test message over any channel, e.g. to your own ntfy topic or Pushover key."""
    ctx = get_ctx(request)
    s = ctx.settings.load()
    channel = str(form.get("channel") or "")
    recipient = str(form.get("recipient") or "").strip()
    server = str(form.get("server") or "").strip()
    fields: dict[str, dict[str, Any]] = {
        "email": {"email": recipient},
        "ntfy": {"ntfy_topic": recipient, "ntfy_use_default": not server, "ntfy_url": server},
        "telegram": {"telegram_chat_id": recipient},
        "pushover": {"pushover_user": recipient},
        "discord": {"discord_webhook": recipient},
        "gotify": {"gotify_token": recipient, "gotify_use_default": not server, "gotify_url": server},
    }
    if channel not in fields or not recipient:
        flash(request, "Choose a channel and enter a recipient.", "error")
        return redirect("/admin/settings#channels")
    target_fields = {"email": s.admin_email, **fields[channel]}
    target = Target(service_id=None, serial="TEST", channel=channel, lang="en", label="admin test", **target_fields)
    try:
        ctx.notifier.send(target, test_message(s, "admin test"))
    except DeliveryError as exc:
        flash(request, f"{channel} test failed: {exc}", "error")
    else:
        flash(request, f"{channel} test message sent.", "success")
    return redirect("/admin/settings#channels")


@router.post("/settings/test-telegram")
def settings_test_telegram(request: Request):
    ctx = get_ctx(request)
    s = ctx.settings.load()
    if not s.telegram_bot_token:
        flash(request, "No Telegram bot token is set.", "error")
        return redirect("/admin/settings#channels")
    try:
        me = TelegramBot(s.telegram_bot_token, transport=ctx.telegram.transport).get_me()
    except TelegramError as exc:
        flash(request, f"Telegram check failed: {exc}", "error")
    else:
        flash(request, f"The bot @{me.get('username')} works – connect links point to t.me/{me.get('username')}.", "success")
    return redirect("/admin/settings#channels")


# --- security


@router.get("/security")
def security_page(request: Request):
    ctx = get_ctx(request)
    with ctx.db.session() as db:
        account = db.get(AdminAccount, 1)
    return render(
        request,
        "admin/security.html",
        {
            "account": account,
            "min_length": MIN_PASSWORD_LENGTH,
            "initial_file": (ctx.boot.data_dir / "initial-admin-password.txt").exists(),
            "boot": ctx.boot,
        },
    )


@router.post("/security/password")
def security_password(request: Request, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    rate_limit(request, "admin-password", 10, 900)
    current, new, confirm = (str(form.get(k) or "") for k in ("current", "new", "confirm"))
    with ctx.db.session() as db:
        account = db.get(AdminAccount, 1)
        if account is None or not verify_password(current, account.password_hash):
            flash(request, "The current password is wrong.", "error")
            return redirect("/admin/security")
        if len(new) < MIN_PASSWORD_LENGTH:
            flash(request, f"The new password must have at least {MIN_PASSWORD_LENGTH} characters.", "error")
            return redirect("/admin/security")
        if new != confirm:
            flash(request, "The new passwords do not match.", "error")
            return redirect("/admin/security")
        account.password_hash = hash_password(new)
        account.password_changed_at = utcnow()
        account.session_epoch += 1
        epoch = account.session_epoch
        log_event(db, "security", "Admin password changed; other sessions logged out")
    request.session["admin"]["epoch"] = epoch
    (ctx.boot.data_dir / "initial-admin-password.txt").unlink(missing_ok=True)
    flash(request, "Password changed. Other admin sessions have been logged out.", "success")
    return redirect("/admin/security")


@router.post("/security/totp-reset")
def security_totp_reset(request: Request, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    rate_limit(request, "admin-password", 10, 900)
    with ctx.db.session() as db:
        account = db.get(AdminAccount, 1)
        if account is None or not verify_password(str(form.get("current") or ""), account.password_hash):
            flash(request, "The password is wrong.", "error")
            return redirect("/admin/security")
        step = verify_totp(account.totp_secret or "", str(form.get("code") or ""), account.totp_last_step)
        if step is None:
            flash(request, "The authenticator code is wrong.", "error")
            return redirect("/admin/security")
        account.totp_secret, account.totp_last_step = None, 0
        account.session_epoch += 1
        log_event(db, "security", "Two-factor authentication reset by admin")
    request.session.pop("admin", None)
    flash(request, "Two-factor authentication was removed. Log in again to set up your new authenticator.", "success")
    return redirect("/admin/login")


@router.post("/security/logout-all")
def security_logout_all(request: Request):
    ctx = get_ctx(request)
    with ctx.db.session() as db:
        account = db.get(AdminAccount, 1)
        account.session_epoch += 1
        epoch = account.session_epoch
        ctx.settings.set_state(db, DEVICES_STATE, [])  # every browser is unknown again until it logs in
        log_event(db, "security", "All other admin sessions logged out")
    request.session["admin"]["epoch"] = epoch
    flash(request, "All other admin sessions have been logged out.", "success")
    return redirect("/admin/security")


# --- logs


@router.get("/events")
def events_page(request: Request, category: str = "", level: str = "", q: str = "", page: int = 1):
    ctx = get_ctx(request)
    page = max(1, page)
    statement = select(Event)
    if category in EVENT_CATEGORIES:
        statement = statement.where(Event.category == category)
    if level in ("debug", "info", "warning", "error"):
        statement = statement.where(Event.level == level)
    if q.strip():
        like = f"%{q.strip()}%"
        statement = statement.where(or_(Event.message.ilike(like), Event.serial.ilike(like)))
    with ctx.db.session() as db:
        total = db.scalar(select(func.count()).select_from(statement.subquery())) or 0
        events = list(db.scalars(statement.order_by(Event.ts.desc()).offset((page - 1) * 100).limit(100)))
    return render(
        request,
        "admin/events.html",
        {
            "events": events,
            "total": total,
            "page": page,
            "pages": max(1, -(-total // 100)),
            "category": category,
            "level": level,
            "q": q,
            "categories": EVENT_CATEGORIES,
        },
    )


@router.get("/emails")
def emails_page(request: Request, status: str = ""):
    ctx = get_ctx(request)
    statement = select(OutboxEmail)
    if status in ("pending", "sent", "failed"):
        statement = statement.where(OutboxEmail.status == status)
    with ctx.db.session() as db:
        emails = list(db.scalars(statement.order_by(OutboxEmail.id.desc()).limit(200)))
        counts = dict(db.execute(select(OutboxEmail.status, func.count()).group_by(OutboxEmail.status)).all())
    return render(request, "admin/emails.html", {"emails": emails, "status": status, "counts": counts})


@router.post("/emails/retry")
def emails_retry(request: Request, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    email_id = str(form.get("id") or "")
    with ctx.db.session() as db:
        statement = select(OutboxEmail).where(OutboxEmail.status == "failed")
        if email_id.isdigit():
            statement = statement.where(OutboxEmail.id == int(email_id))
        emails = list(db.scalars(statement))
        for email in emails:
            email.status, email.attempts, email.next_attempt_at = "pending", 0, utcnow()
    ctx.mailer.wake()
    flash(request, f"{len(emails)} email(s) queued again.", "success")
    return redirect("/admin/emails")


# --- privacy requests


def _get_request(db: Session, request_id: int) -> DataRequest:
    item = db.get(DataRequest, request_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Request not found.")
    return item


def _close(item: DataRequest, status: str, resolution: str) -> None:
    item.status, item.completed_at, item.resolution = status, utcnow(), resolution


@router.get("/privacy")
def privacy_page(request: Request, status: str = "open"):
    ctx = get_ctx(request)
    s = ctx.settings.load()
    statement = select(DataRequest)
    if status in DATA_REQUEST_STATUSES:
        statement = statement.where(DataRequest.status == status)
    with ctx.db.session() as db:
        items = list(db.scalars(statement.order_by(DataRequest.created_at.desc()).limit(200)))
        counts = dict(db.execute(select(DataRequest.status, func.count()).group_by(DataRequest.status)).all())
    now = utcnow()
    rows = []
    for item in items:
        due = deadline(item, s.privacy_deadline_days)
        rows.append({"item": item, "due": due, "overdue": item.status == "open" and due is not None and due < now})
    return render(
        request,
        "admin/privacy.html",
        {"rows": rows, "status": status, "counts": counts, "statuses": DATA_REQUEST_STATUSES},
    )


@router.get("/privacy/{request_id}")
def privacy_request_page(request: Request, request_id: int):
    ctx = get_ctx(request)
    s = ctx.settings.load()
    with ctx.db.session() as db:
        item = _get_request(db, request_id)
        services = services_for(db, item.email)
        data = json.loads(export_json(db, item.email))
    due = deadline(item, s.privacy_deadline_days)
    return render(
        request,
        "admin/privacy_request.html",
        {
            "item": item,
            "services": services,
            "found": {key: len(data[key]) for key in ("services", "events", "emails", "data_requests")},
            "due": due,
            "overdue": item.status == "open" and due is not None and due < utcnow(),
            "status_labels": STATUS_LABELS,
        },
    )


@router.get("/privacy/{request_id}/export")
def privacy_download(request: Request, request_id: int):
    ctx = get_ctx(request)
    with ctx.db.session() as db:
        item = _get_request(db, request_id)
        content = export_json(db, item.email)
        log_event(db, "privacy", f"Data export for request #{item.id} downloaded by the admin")
    return Response(
        content,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="rnv-data-{item.id}.json"'},
    )


@router.post("/privacy/{request_id}")
def privacy_action(request: Request, request_id: int, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    action = str(form.get("action") or "")
    reply = str(form.get("reply") or "").strip()[:2000]
    back = redirect(f"/admin/privacy/{request_id}")
    with ctx.db.session() as db:
        item = _get_request(db, request_id)
        if action == "note":
            item.admin_note = str(form.get("admin_note") or "").strip()[:4000]
            flash(request, "Note saved.", "success")
            return back
        if item.status != "open":
            flash(request, "Only open (confirmed) requests can be handled.", "error")
            return back
        if action == "send_export":
            content = export_json(db, item.email)
            ctx.mailer.enqueue(
                db,
                "privacy_export",
                item.email,
                lang=item.lang,
                reply=reply,
                attachment=(f"rnv-data-{item.id}.json", content),
            )
            _close(item, "completed", "Data export emailed to the requester.")
        elif action == "erase":
            if not form.get("confirm"):
                flash(request, "Tick the confirmation box to delete the data.", "error")
                return back
            counts = erase_data(db, item.email)
            ctx.mailer.enqueue(db, "privacy_deleted", item.email, lang=item.lang, reply=reply, counts=counts)
            _close(
                item,
                "completed",
                f"Deleted {counts['services']} service(s), {counts['events']} event(s), {counts['emails']} "
                f"email(s) and {counts['sessions']} browser session(s).",
            )
        elif action == "reject":
            if not reply:
                flash(request, "Tell the requester why the request is rejected.", "error")
                return back
            ctx.mailer.enqueue(db, "privacy_rejected", item.email, lang=item.lang, reply=reply, kind=item.kind)
            _close(item, "rejected", f"Rejected: {reply}")
        elif action == "complete":
            if reply:
                ctx.mailer.enqueue(db, "privacy_completed", item.email, lang=item.lang, reply=reply, kind=item.kind)
            _close(item, "completed", "Marked as handled by the admin." + (f" Reply: {reply}" if reply else ""))
        else:
            raise HTTPException(status_code=400, detail="Unknown action.")
        log_event(db, "privacy", f"Request #{item.id} {item.status}: {item.resolution}")
    flash(request, "The request has been handled.", "success")
    return back


# --- API console


def _console_defaults(s: Settings) -> dict[str, Any]:
    now = local_now(s.timezone)
    return {
        "q": "",
        "origin_id": "",
        "origin_name": "",
        "dest_id": "",
        "dest_name": "",
        "mode": "direct",
        "max_changes": 1,
        "products": TRAIN_PRODUCTS,
        "date": f"{now:%Y-%m-%d}",
        "time": f"{now:%H:%M}",
        "duration": 60,
    }


@router.get("/console")
def console_page(request: Request):
    s = get_ctx(request).settings.load()
    return render(request, "admin/console.html", {"form": _console_defaults(s), "product_classes": PRODUCT_CLASSES})


@router.post("/console")
def console_run(request: Request, form: FormData = Depends(form_data)):
    ctx = get_ctx(request)
    s = ctx.settings.load()
    values = _console_defaults(s)
    values.update({k: str(v) for k, v in form.items() if k in values and k != "products"})
    result: dict[str, Any] = {"form": values, "product_classes": PRODUCT_CLASSES}
    try:
        if form.get("action") == "stations":
            result["stations"] = search_stations(ctx, values["q"], use_cache=False, admin=True)
        else:
            products = 0
            for raw in form.getlist("products"):
                products |= int(raw) if str(raw).isdigit() else 0
            values["products"] = products & ALL_PRODUCTS or TRAIN_PRODUCTS
            try:
                start = datetime.combine(date.fromisoformat(values["date"]), datetime.strptime(values["time"], "%H:%M").time())
                duration = max(1, min(1439, int(values["duration"])))
                max_changes = max(0, min(3, int(values["max_changes"])))
            except ValueError:
                raise HTTPException(status_code=400, detail="Check the date, time, duration and changes fields.") from None
            with ctx.make_client(s, polling=False) as client:
                journeys, raw = fetch_route(
                    client,
                    origin_id=values["origin_id"].strip(),
                    origin_name=values["origin_name"].strip(),
                    dest_id=values["dest_id"].strip(),
                    dest_name=values["dest_name"].strip(),
                    products=values["products"],
                    mode="changes" if values["mode"] == "changes" else "direct",
                    max_changes=max_changes,
                    start=start,
                    end=start + timedelta(minutes=duration),
                    use_direction=s.api_use_direction_filter,
                    max_pages=s.api_trip_max_pages,
                )
            result["journeys"] = journeys
            result["raw"] = json.dumps(raw, indent=2, ensure_ascii=False)[:300_000]
    except RejseplanError as exc:
        result["error"] = str(exc)
    return render(request, "admin/console.html", result)
