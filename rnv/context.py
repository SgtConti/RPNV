"""Application context shared by the web layer and the background workers."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .config import BootConfig
from .db import Database
from .demo import DemoClient
from .events import log_event
from .gate import GateClient
from .mailer import Mailer
from .models import ApiUsage
from .rejseplan import ApiClient, RejseplanClient, RejseplanError
from .security import RateLimiter
from .settings import Settings, SettingsStore
from .timeutil import local_now, utcnow
from .transitous import PlanBudget, TransitousClient

if TYPE_CHECKING:
    from starlette.templating import Jinja2Templates

    from .monitor import Poller
    from .notify import Notifier
    from .stationlist import StationList
    from .telegram import TelegramLinker
    from .tiles import TileCache

log = logging.getLogger(__name__)


class UsageTracker:
    """Counts Rejseplanen API calls per (local) day.

    Polling gets the monthly limit minus the reserve; station search and admin
    tools ("other" calls) use the reserve, so neither can starve the other.
    """

    def __init__(self, db: Database, settings: SettingsStore) -> None:
        self._db = db
        self._settings = settings

    def today(self) -> date:
        return local_now(self._settings.load().timezone).date()

    def record(self, ok: bool, *, polling: bool = True) -> None:
        error, other = int(not ok), int(not polling)
        statement = sqlite_insert(ApiUsage).values(day=self.today(), calls=1, errors=error, other=other)
        statement = statement.on_conflict_do_update(
            index_elements=[ApiUsage.day],
            set_={
                "calls": ApiUsage.calls + 1,
                "errors": ApiUsage.errors + error,
                "other": ApiUsage.other + other,
            },
        )
        with self._db.session() as db:
            db.execute(statement)

    def month(self, db: Session, today: date | None = None) -> tuple[int, int]:
        """(polling calls, other calls) so far this month."""
        today = today or self.today()
        total, other = db.execute(
            select(func.coalesce(func.sum(ApiUsage.calls), 0), func.coalesce(func.sum(ApiUsage.other), 0)).where(
                ApiUsage.day >= today.replace(day=1), ApiUsage.day <= today
            )
        ).one()
        return int(total) - int(other), int(other)

    def day(self, db: Session, day: date) -> tuple[int, int]:
        row = db.get(ApiUsage, day)
        return (row.calls, row.errors) if row else (0, 0)


@dataclass
class AppContext:
    boot: BootConfig
    db: Database
    settings: SettingsStore
    usage: UsageTracker
    limiter: RateLimiter
    mailer: Mailer
    templates: Jinja2Templates
    client_factory: Callable[[Settings], ApiClient] | None = None
    fallback_factory: Callable[[Settings], ApiClient | None] | None = None
    plan_budget: PlanBudget = field(default_factory=PlanBudget)
    poller: Poller = field(init=False)
    notifier: Notifier = field(init=False)
    telegram: TelegramLinker = field(init=False)
    stations: StationList = field(init=False)
    tiles: TileCache = field(init=False)
    vapid_key: str = ""  # signs browser notifications (see webpush.py)
    untrusted_proxy: str = ""  # last proxy address seen sending X-Forwarded-For without being trusted

    def make_client(self, s: Settings, *, polling: bool = True) -> ApiClient:
        """The client of the configured source; Rejseplanen API calls are counted as polling or as
        "other" (search, admin tools)."""
        if self.client_factory is not None:
            return self.client_factory(s)
        if s.api_demo_mode:
            return DemoClient(tz=s.timezone)
        if s.api_source == "transitous":
            return self._transitous(s)
        if not s.api_access_id:
            raise RejseplanError("No Rejseplanen access ID is configured (Admin → Settings → Rejseplanen API).")
        return RejseplanClient(
            s.api_base_url,
            s.api_access_id,
            timeout=s.api_timeout_seconds,
            lang=s.api_language,
            on_request=partial(self.usage.record, polling=polling),
        )

    def make_fallback(self, s: Settings) -> ApiClient | None:
        """The fallback client, or None when there is none (or it is the source itself)."""
        if self.fallback_factory is not None:
            return self.fallback_factory(s)
        if s.api_demo_mode or not s.api_fallback or s.api_fallback == s.api_source:
            return None
        if s.api_fallback == "website":
            return GateClient(timeout=s.api_timeout_seconds, lang=s.api_language)
        if s.api_fallback == "transitous":
            return self._transitous(s)
        return None

    def _transitous(self, s: Settings) -> TransitousClient:
        return TransitousClient(
            s.transitous_contact,
            tz=s.timezone,
            timeout=s.api_timeout_seconds,
            lang=s.api_language,
            budget=self.plan_budget,
        )

    def alert_admin(
        self,
        db: Session,
        kind: str,
        subject: str,
        body: str,
        *,
        min_interval: timedelta = timedelta(hours=6),
    ) -> None:
        """Log an error event and email the admin, at most once per ``min_interval`` per kind."""
        last = self.settings.get_state(db, f"alert:{kind}")
        now = utcnow()
        if last and now - datetime.fromisoformat(last) < min_interval:
            return
        self.settings.set_state(db, f"alert:{kind}", now.isoformat())
        log_event(db, "system", subject, level="error", details={"body": body})
        self.email_admin(db, subject, body)

    def email_admin(self, db: Session, subject: str, body: str) -> None:
        s = self.settings.load()
        if s.admin_email:
            self.mailer.enqueue(db, "admin_alert", s.admin_email, subject=subject, body=body)
