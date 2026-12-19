"""GDPR data requests: everything RNV stores about an email address, and erasing it."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, false, or_, select
from sqlalchemy.orm import Session

from .i18n import WEEKDAYS
from .models import DataRequest, Event, OutboxEmail, Service, WebSession
from .security import token_hash
from .serials import generate_confirm_code
from .timeutil import utcnow
from .webpush import subscriptions

VERIFY_HOURS = 48


def _iso(value: datetime | None) -> str | None:
    return f"{value.isoformat(timespec='seconds')}Z" if value else None


def services_for(db: Session, email: str) -> list[Service]:
    return list(
        db.scalars(
            select(Service)
            .where(or_(Service.email == email, Service.pending_email == email))
            .order_by(Service.created_at)
        )
    )


def _event_filter(email: str, services: list[Service]):
    conditions = [Event.message.contains(email, autoescape=True), Event.details.contains(email, autoescape=True)]
    if services:
        conditions.append(Event.service_id.in_([svc.id for svc in services]))
        conditions.append(Event.serial.in_([svc.serial for svc in services]))
    return or_(*conditions)


def service_record(db: Session, svc: Service) -> dict[str, Any]:
    return {
        "serial": svc.serial,
        "status": svc.status,
        "paused_until": svc.resume_on.isoformat() if svc.resume_on else None,
        "name": svc.label,
        "email": svc.email,
        "pending_email": svc.pending_email,
        "language": svc.lang,
        "route": {
            "from": svc.origin_name,
            "from_station_id": svc.origin_id,
            "to": svc.dest_name,
            "to_station_id": svc.dest_id,
            "connections": "direct" if svc.mode == "direct" else f"up to {svc.max_changes} change(s)",
            "train_types_bitmask": svc.products,
        },
        "days": [name for i, name in enumerate(WEEKDAYS) if svc.days >> i & 1],
        "departure_window": f"{svc.window_start}-{svc.window_end}",
        "return_window": f"{svc.return_start}-{svc.return_end}" if svc.return_enabled else None,
        "lead_minutes": svc.lead_minutes,
        "alerts": {
            "cancellations": svc.notify_cancellations,
            "delays_from_minutes": svc.delay_threshold if svc.notify_delays else None,
            "delay_updates_from_minutes": svc.delay_step if svc.notify_delays else None,
            "delay_measured_at": svc.delay_basis,
            "back_on_schedule": svc.notify_recovery,
        },
        "delivery": {
            "channel": svc.channel,
            "gotify_server": svc.gotify_url or ("site default" if svc.gotify_use_default else None),
            "gotify_token": svc.gotify_token or None,
            "ntfy_server": svc.ntfy_url or ("site default" if svc.ntfy_use_default else None),
            "ntfy_topic": svc.ntfy_topic or None,
            "ntfy_token": svc.ntfy_token or None,
            "telegram_chat_id": svc.telegram_chat_id or None,
            "pushover_user_key": svc.pushover_user or None,
            "discord_webhook": svc.discord_webhook or None,
            "browsers": [
                {"name": sub.label, "endpoint": sub.endpoint, "key": sub.p256dh, "secret": sub.auth, "since": _iso(sub.created_at)}
                for sub in subscriptions(db, svc.id)
            ],
        },
        "notifications_sent": svc.notifications_sent,
        "last_notification": _iso(svc.last_notification_at),
        "created": _iso(svc.created_at),
        "updated": _iso(svc.updated_at),
        "activated": _iso(svc.activated_at),
    }


def export_data(db: Session, email: str) -> dict[str, Any]:
    services = services_for(db, email)
    events = db.scalars(select(Event).where(_event_filter(email, services)).order_by(Event.ts))
    emails = db.scalars(select(OutboxEmail).where(OutboxEmail.to_addr == email).order_by(OutboxEmail.created_at))
    requests = db.scalars(select(DataRequest).where(DataRequest.email == email).order_by(DataRequest.created_at))
    return {
        "generated": _iso(utcnow()),
        "email": email,
        "services": [service_record(db, svc) for svc in services],
        "events": [
            {"time": _iso(ev.ts), "type": ev.category, "service": ev.serial or None, "message": ev.message}
            for ev in events
        ],
        "emails": [{"time": _iso(m.created_at), "subject": m.subject, "status": m.status} for m in emails],
        "data_requests": [{"time": _iso(r.created_at), "type": r.kind, "status": r.status} for r in requests],
        "not_stored": "IP addresses are only held in memory for rate limiting; RNV does not store them.",
    }


def export_json(db: Session, email: str) -> str:
    return json.dumps(export_data(db, email), indent=2, ensure_ascii=False)


def erase_data(db: Session, email: str) -> dict[str, int]:
    """Delete services, history, emails and browser sessions belonging to an address.

    Data requests themselves are kept (as documentation of how they were handled)
    and removed by housekeeping after the configured retention period.
    """
    services = services_for(db, email)
    ids = [svc.id for svc in services]
    counts = {"services": len(services)}
    counts["events"] = db.execute(delete(Event).where(_event_filter(email, services))).rowcount or 0
    counts["emails"] = (
        db.execute(
            delete(OutboxEmail).where(
                or_(OutboxEmail.to_addr == email, OutboxEmail.service_id.in_(ids) if ids else false())
            )
        ).rowcount
        or 0
    )
    sessions = 0
    for svc in services:
        sessions += db.execute(delete(WebSession).where(WebSession.data.contains(svc.serial, autoescape=True))).rowcount or 0
        db.delete(svc)
    counts["sessions"] = sessions
    return counts


def new_request(db: Session, kind: str, email: str, message: str, lang: str) -> tuple[DataRequest, str]:
    """Create an unverified request; returns it with the code to email to the requester."""
    code = generate_confirm_code()
    request = DataRequest(
        kind=kind,
        email=email,
        message=message,
        lang=lang,
        status="unverified",
        verify_hash=token_hash(code),
        verify_expires_at=utcnow() + timedelta(hours=VERIFY_HOURS),
    )
    db.add(request)
    db.flush()
    return request, code


def find_unverified(db: Session, code: str | None) -> DataRequest | None:
    if not code:
        return None
    return db.scalar(
        select(DataRequest).where(
            DataRequest.verify_hash == token_hash(code),
            DataRequest.status == "unverified",
            DataRequest.verify_expires_at > utcnow(),
        )
    )


def deadline(request: DataRequest, days: int) -> datetime | None:
    return request.verified_at + timedelta(days=days) if request.verified_at else None
