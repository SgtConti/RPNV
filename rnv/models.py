"""Database tables."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base
from .timeutil import utcnow

# Service lifecycle:
#   unverified -> (pending) -> active <-> paused
#   any state  -> suspended / cancelled (admin), or deleted
SERVICE_STATUSES = ("unverified", "pending", "active", "paused", "suspended", "cancelled")


class Service(Base):
    __tablename__ = "services"

    id: Mapped[int] = mapped_column(primary_key=True)
    serial: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(16), index=True, default="active")
    status_reason: Mapped[str] = mapped_column(Text, default="")
    label: Mapped[str] = mapped_column(String(80), default="")

    email: Mapped[str] = mapped_column(String(254), index=True)
    pending_email: Mapped[str | None] = mapped_column(String(254), default=None)
    confirm_code_hash: Mapped[str | None] = mapped_column(String(64), index=True, default=None)
    confirm_expires_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)

    origin_id: Mapped[str] = mapped_column(String(64))
    origin_name: Mapped[str] = mapped_column(String(120))
    dest_id: Mapped[str] = mapped_column(String(64))
    dest_name: Mapped[str] = mapped_column(String(120))
    mode: Mapped[str] = mapped_column(String(16), default="direct")  # direct | changes
    max_changes: Mapped[int] = mapped_column(Integer, default=1)
    products: Mapped[int] = mapped_column(Integer, default=31)
    days: Mapped[int] = mapped_column(Integer, default=0b0011111)  # bit 0 = Monday
    window_start: Mapped[str] = mapped_column(String(5))
    window_end: Mapped[str] = mapped_column(String(5))
    return_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    return_start: Mapped[str] = mapped_column(String(5), default="")
    return_end: Mapped[str] = mapped_column(String(5), default="")
    lead_minutes: Mapped[int] = mapped_column(Integer, default=60)

    delay_threshold: Mapped[int] = mapped_column(Integer, default=5)
    # After a delay alert, only changes of at least this many minutes are notified (incl. "back on schedule").
    delay_step: Mapped[int] = mapped_column(Integer, default=5)
    delay_basis: Mapped[str] = mapped_column(String(16), default="either")  # departure | arrival | either
    notify_cancellations: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_delays: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_recovery: Mapped[bool] = mapped_column(Boolean, default=True)
    lang: Mapped[str] = mapped_column(String(5), default="en")  # emails and notifications

    # Delivery channel: email | webpush (see PushSubscription) | ntfy | telegram | pushover | discord | gotify
    channel: Mapped[str] = mapped_column(String(16), default="email")
    gotify_use_default: Mapped[bool] = mapped_column(Boolean, default=False)
    gotify_url: Mapped[str] = mapped_column(String(300), default="")
    gotify_token: Mapped[str] = mapped_column(String(200), default="")
    ntfy_use_default: Mapped[bool] = mapped_column(Boolean, default=True)
    ntfy_url: Mapped[str] = mapped_column(String(300), default="")
    ntfy_topic: Mapped[str] = mapped_column(String(64), default="")
    ntfy_token: Mapped[str] = mapped_column(String(200), default="")
    telegram_chat_id: Mapped[str] = mapped_column(String(32), default="")
    telegram_link_code: Mapped[str | None] = mapped_column(String(64), index=True, default=None)
    telegram_link_expires_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    pushover_user: Mapped[str] = mapped_column(String(40), default="")
    discord_webhook: Mapped[str] = mapped_column(String(200), default="")
    # The columns predate the other channels, hence their gotify_ names.
    delivery_fail_count: Mapped[int] = mapped_column("gotify_fail_count", Integer, default=0)
    delivery_last_error: Mapped[str] = mapped_column("gotify_last_error", Text, default="")
    delivery_fail_alerted: Mapped[bool] = mapped_column("gotify_fail_alerted", Boolean, default=False)

    admin_note: Mapped[str] = mapped_column(Text, default="")
    notifications_sent: Mapped[int] = mapped_column(Integer, default=0)
    last_notification_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    resume_on: Mapped[date | None] = mapped_column(Date, default=None)  # a paused service becomes active on this day

    @property
    def route_label(self) -> str:
        return f"{self.origin_name} → {self.dest_name}"

    @property
    def display_name(self) -> str:
        return self.label or self.route_label


class JourneyState(Base):
    """What has been observed and notified for one train of one service."""

    __tablename__ = "journey_states"
    __table_args__ = (UniqueConstraint("service_id", "watch", "journey_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    service_id: Mapped[int] = mapped_column(ForeignKey("services.id", ondelete="CASCADE"), index=True)
    watch: Mapped[str] = mapped_column(String(8))  # out | ret
    journey_key: Mapped[str] = mapped_column(String(200))
    planned_dep: Mapped[datetime] = mapped_column(DateTime, index=True)
    expected_arr: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    status: Mapped[str] = mapped_column(String(16), default="ok")  # ok | delayed | cancelled
    delay: Mapped[int] = mapped_column(Integer, default=0)
    notified_status: Mapped[str | None] = mapped_column(String(16), default=None)
    notified_delay: Mapped[int] = mapped_column(Integer, default=0)
    # Local time since when the source has reported better news than the user was told (see GOOD_NEWS_MINUTES).
    better_since: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    summary: Mapped[str] = mapped_column(Text, default="{}")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Disruption(Base):
    """A time window of one service in which several trains are late at once: they are reported together."""

    __tablename__ = "disruptions"
    __table_args__ = (UniqueConstraint("service_id", "watch", "window_start"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    service_id: Mapped[int] = mapped_column(ForeignKey("services.id", ondelete="CASCADE"), index=True)
    watch: Mapped[str] = mapped_column(String(8))  # out | ret
    window_start: Mapped[datetime] = mapped_column(DateTime, index=True)  # local time
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    worst_delay: Mapped[int] = mapped_column(Integer, default=0)  # the longest delay in the last message
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PushSubscription(Base):
    """A browser that shows the notifications of a service (see ``webpush.py``)."""

    __tablename__ = "push_subscriptions"
    __table_args__ = (UniqueConstraint("service_id", "endpoint"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    service_id: Mapped[int] = mapped_column(ForeignKey("services.id", ondelete="CASCADE"), index=True)
    endpoint: Mapped[str] = mapped_column(String(1000), index=True)  # the browser's address at its push service
    p256dh: Mapped[str] = mapped_column(String(100))  # the browser's public key
    auth: Mapped[str] = mapped_column(String(32))
    label: Mapped[str] = mapped_column(String(60), default="")  # e.g. "Firefox, Android"
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    level: Mapped[str] = mapped_column(String(8), default="info")  # info | warning | error
    category: Mapped[str] = mapped_column(String(16), index=True)
    service_id: Mapped[int | None] = mapped_column(
        ForeignKey("services.id", ondelete="SET NULL"), index=True, default=None
    )
    serial: Mapped[str] = mapped_column(String(32), default="")
    message: Mapped[str] = mapped_column(Text)
    details: Mapped[str] = mapped_column(Text, default="")


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)  # JSON
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class AdminAccount(Base):
    __tablename__ = "admin_account"

    id: Mapped[int] = mapped_column(primary_key=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    totp_secret: Mapped[str | None] = mapped_column(String(64), default=None)
    totp_last_step: Mapped[int] = mapped_column(Integer, default=0)
    session_epoch: Mapped[int] = mapped_column(Integer, default=1)
    password_changed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class WebSession(Base):
    __tablename__ = "web_sessions"

    id_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    data: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class ApiUsage(Base):
    __tablename__ = "api_usage"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    calls: Mapped[int] = mapped_column(Integer, default=0)  # all calls
    errors: Mapped[int] = mapped_column(Integer, default=0)
    other: Mapped[int] = mapped_column(Integer, default=0)  # station search and admin calls (not polling)


class StationCache(Base):
    __tablename__ = "station_cache"

    query: Mapped[str] = mapped_column(String(120), primary_key=True)
    results: Mapped[str] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class StationEntry(Base):
    """A train, metro or light-rail station from the imported station list (see ``stationlist.py``)."""

    __tablename__ = "stations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # the API's extId, e.g. 8600626
    name: Mapped[str] = mapped_column(String(120))
    products: Mapped[int] = mapped_column(Integer, default=0)
    weight: Mapped[int] = mapped_column(Integer, default=0)  # scheduled stops in the timetable: busy stations first


class RailStop(Base):
    """A stop of the rail network (see ``railmap.py``): a station, or one platform of it."""

    __tablename__ = "rail_stops"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # the API's extId (GTFS stop id without zeros)
    station_id: Mapped[str] = mapped_column(String(64))  # the StationEntry it belongs to
    lat: Mapped[float] = mapped_column(Float)
    lon: Mapped[float] = mapped_column(Float)


class RailPattern(Base):
    """A distinct stop sequence of trains, with the track shape they run on."""

    __tablename__ = "rail_patterns"

    id: Mapped[int] = mapped_column(primary_key=True)
    shape_id: Mapped[str] = mapped_column(String(64))
    line: Mapped[str] = mapped_column(String(40), default="")
    products: Mapped[int] = mapped_column(Integer, default=0)
    stops: Mapped[str] = mapped_column(Text)  # JSON list of RailStop ids


class RailShape(Base):
    __tablename__ = "rail_shapes"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    points: Mapped[str] = mapped_column(Text)  # encoded polyline (precision 5), simplified to ~10 m


class RailTransfer(Base):
    """Stops with different names that one can change between on foot (e.g. train and Metro)."""

    __tablename__ = "rail_transfers"

    from_stop: Mapped[str] = mapped_column(String(64), primary_key=True)
    to_stop: Mapped[str] = mapped_column(String(64), primary_key=True)


class RouteSnapshot(Base):
    """Latest polled journeys for a route group, shown on the manage page."""

    __tablename__ = "route_snapshots"

    group_key: Mapped[str] = mapped_column(String(200), primary_key=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    journeys: Mapped[str] = mapped_column(Text, default="[]")
    error: Mapped[str] = mapped_column(Text, default="")


class OutboxEmail(Base):
    __tablename__ = "email_outbox"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    kind: Mapped[str] = mapped_column(String(32))
    to_addr: Mapped[str] = mapped_column(String(254))
    subject: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending | sent | failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    service_id: Mapped[int | None] = mapped_column(
        ForeignKey("services.id", ondelete="SET NULL"), index=True, default=None
    )
    attachment_name: Mapped[str] = mapped_column(String(120), default="")
    attachment: Mapped[str] = mapped_column(Text, default="")  # text content (JSON data export)


# Privacy (GDPR) request lifecycle: unverified -> open -> completed | rejected
DATA_REQUEST_STATUSES = ("unverified", "open", "completed", "rejected")


class DataRequest(Base):
    """A request for a copy of one's data or for its deletion."""

    __tablename__ = "data_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    kind: Mapped[str] = mapped_column(String(16))  # access | deletion
    email: Mapped[str] = mapped_column(String(254), index=True)
    message: Mapped[str] = mapped_column(Text, default="")
    lang: Mapped[str] = mapped_column(String(5), default="en")
    status: Mapped[str] = mapped_column(String(16), default="unverified", index=True)
    verify_hash: Mapped[str | None] = mapped_column(String(64), index=True, default=None)
    verify_expires_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    resolution: Mapped[str] = mapped_column(Text, default="")  # what was done, shown to the admin
    admin_note: Mapped[str] = mapped_column(Text, default="")
