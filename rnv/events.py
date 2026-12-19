"""Audit/event log stored in the database and mirrored to the process log."""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy.orm import Session

from .models import Event, Service

log = logging.getLogger("rnv.events")

_LEVELS = {"info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}


def mask_serial(serial: str) -> str:
    """Enough of a serial number to tell services apart in logs, too little to use it."""
    return f"{serial[:4]}-…" if serial else ""


def log_event(
    db: Session,
    category: str,
    message: str,
    *,
    level: str = "info",
    service: Service | None = None,
    serial: str = "",
    details: dict[str, Any] | None = None,
) -> None:
    serial = service.serial if service is not None else serial
    db.add(
        Event(
            category=category,
            level=level,
            message=message[:2000],
            service_id=service.id if service is not None else None,
            serial=serial,
            details=json.dumps(details, default=str) if details else "",
        )
    )
    # The process log (docker logs) is often shipped elsewhere: never write whole serial numbers to it.
    shown = f" {mask_serial(serial)}" if serial else ""
    log.log(_LEVELS.get(level, logging.INFO), "[%s]%s %s", category, shown, message)
