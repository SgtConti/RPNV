"""Route polling, disruption detection and notification dispatch.

Every active service has one or two *watches* (outbound and optional return
journey). Watches with the same route and options form a *group* that is
fetched with a single API call per check, however many services share it.
Direct-train watches share a group whatever train types they select: the
departure board is fetched for all of the members' types and each service
only sees its own. (Connection searches are not merged that way – the
journey planner would return other connections for other options.)
A group is only polled from ``lead`` minutes before a watched time window
until the last train of the window has arrived, which keeps the API usage low.
More than ``NEAR_WINDOW_MINUTES`` before the window it is polled less often
(``early_poll_minutes``): far ahead, cancellations rarely change.
"""

from __future__ import annotations

import calendar
import contextlib
import json
import logging
import math
import threading
import time as clock
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import case, delete, select, update
from sqlalchemy.orm import Session

from .events import log_event
from .models import (
    ApiUsage,
    DataRequest,
    Disruption,
    Event,
    JourneyState,
    OutboxEmail,
    RouteSnapshot,
    Service,
    StationCache,
    WebSession,
)
from .notify import DeliveryError, Message, Target, compose, compose_summary, journey_values
from .rejseplan import ApiClient, Journey, RejseplanAuthError, RejseplanError, RejseplanQuotaError, fetch_route, match_key
from .settings import MAX_DELAY_STEP, NEAR_WINDOW_MINUTES, Settings
from .timeutil import local_now, minutes_of, parse_hhmm, utcnow

if TYPE_CHECKING:
    from .context import AppContext

log = logging.getLogger(__name__)

TICK_SECONDS = 10
HOUSEKEEPING_SECONDS = 900
MAX_INTERVAL_SECONDS = 3600
RECOVERY_HYSTERESIS = 2  # a delay must drop this far below the threshold to count as recovered
# Better news than the user was told must hold this long before it is sent. Realtime feeds sometimes report a
# late train as exactly on time for a few minutes and then return to the real delay; bad news is sent at once.
GOOD_NEWS_MINUTES = 6
FORECAST_TAIL_MINUTES = 30  # assumed tracking time after a window, for the usage forecast
SNAPSHOT_MAX_AGE = timedelta(minutes=30)
FALLBACK_RETRY_SECONDS = 300  # while the fallback is in use, retry the source this often
SOURCE_NAMES = {"rejseplanen": "Rejseplanen API", "transitous": "Transitous", "website": "Rejseplanen website"}


@dataclass(frozen=True)
class Watch:
    name: str  # "out" or "ret"
    origin_id: str
    origin_name: str
    dest_id: str
    dest_name: str
    start: time
    end: time
    days: int
    products: int
    mode: str
    max_changes: int
    lead: int

    @property
    def group_key(self) -> str:
        if self.mode == "direct":
            return f"direct|{self.origin_id}|{self.dest_id}"
        return f"{self.mode}|{self.origin_id}|{self.dest_id}|{self.products}|{self.max_changes}"

    def relevant(self, journeys: list[Journey]) -> list[Journey]:
        """The journeys of a shared group that this watch asked for."""
        return [j for j in journeys if j.matches_products(self.products)]

    @property
    def route(self) -> str:
        return f"{self.origin_name} → {self.dest_name}"

    def runs_on(self, day: date) -> bool:
        return bool(self.days >> day.weekday() & 1)

    @property
    def overnight(self) -> bool:
        return self.end <= self.start

    def window(self, day: date) -> tuple[datetime, datetime]:
        """The window that starts on ``day``; a window past midnight ends on the next day."""
        end_day = day + timedelta(days=1) if self.overnight else day
        return datetime.combine(day, self.start), datetime.combine(end_day, self.end)


def service_watches(svc: Service) -> list[Watch]:
    common = dict(
        days=svc.days, products=svc.products, mode=svc.mode, max_changes=svc.max_changes, lead=svc.lead_minutes
    )
    watches = []
    start, end = parse_hhmm(svc.window_start), parse_hhmm(svc.window_end)
    if start and end:
        watches.append(Watch("out", svc.origin_id, svc.origin_name, svc.dest_id, svc.dest_name, start, end, **common))
    if svc.return_enabled:
        start, end = parse_hhmm(svc.return_start), parse_hhmm(svc.return_end)
        if start and end:
            watches.append(Watch("ret", svc.dest_id, svc.dest_name, svc.origin_id, svc.origin_name, start, end, **common))
    return watches


def next_window(watch: Watch, now: datetime, grace_minutes: int = 0) -> tuple[datetime, datetime] | None:
    """The current or next occurrence of the watch's time window."""
    for offset in range(-1, 8):  # from yesterday: a window past midnight may still be running
        day = now.date() + timedelta(days=offset)
        if watch.runs_on(day):
            start, end = watch.window(day)
            if end + timedelta(minutes=grace_minutes) >= now:
                return start, end
    return None


def tracking_minutes(s: Settings) -> int:
    """How long trains are followed after their planned departure.

    At least the max delay threshold, so a train that is hours late is not dropped while it still runs.
    It only costs calls while such a train has not arrived yet."""
    return max(s.lookback_minutes, s.max_delay_threshold)


# --- planning


@dataclass
class Member:
    service_id: int
    watch: Watch
    window_start: datetime
    window_end: datetime


@dataclass
class GroupPlan:
    key: str
    watch: Watch  # any member's watch; they share route and options
    start: datetime
    end: datetime
    members: list[Member] = field(default_factory=list)
    products: int = 0  # train types to fetch: all the members' types (0 = all)
    near: bool = False  # some member is within NEAR_WINDOW_MINUTES of its window (or in/after it)

    def add(self, member: Member) -> None:
        if not self.members:
            self.products = member.watch.products
        elif self.products and member.watch.products:
            self.products |= member.watch.products
        else:
            self.products = 0
        self.members.append(member)


def _has_unfinished(db: Session, service_id: int, watch: str, start: datetime, end: datetime, now: datetime) -> bool:
    rows = db.execute(
        select(JourneyState.expected_arr, JourneyState.planned_dep, JourneyState.status).where(
            JourneyState.service_id == service_id,
            JourneyState.watch == watch,
            JourneyState.planned_dep >= start,
            JourneyState.planned_dep <= end,
        )
    ).all()
    for expected_arr, planned_dep, status in rows:
        if status != "cancelled" and (expected_arr or planned_dep + timedelta(minutes=15)) >= now - timedelta(minutes=2):
            return True
    return False


def build_plans(db: Session, services: list[Service], now: datetime, lookback: int) -> dict[str, GroupPlan]:
    """Groups that need data at ``now``, with the time span to fetch."""
    plans: dict[str, GroupPlan] = {}
    for svc in services:
        for watch in service_watches(svc):
            for offset in (-1, 0, 1):
                day = now.date() + timedelta(days=offset)
                if not watch.runs_on(day):
                    continue
                start, end = watch.window(day)
                if now < start - timedelta(minutes=watch.lead) or now > end + timedelta(minutes=lookback):
                    continue
                if now > end and not _has_unfinished(db, svc.id, watch.name, start, end, now):
                    continue
                fetch_from = max(start, now - timedelta(minutes=lookback))
                plan = plans.get(watch.group_key)
                if plan is None:
                    plan = plans[watch.group_key] = GroupPlan(watch.group_key, watch, fetch_from, end)
                else:
                    plan.start, plan.end = min(plan.start, fetch_from), max(plan.end, end)
                plan.add(Member(svc.id, watch, start, end))
                plan.near = plan.near or now >= start - timedelta(minutes=NEAR_WINDOW_MINUTES)
    return plans


def poll_interval_for(plan: GroupPlan, interval: int, s: Settings) -> int:
    """Seconds between checks of a group: longer while all its windows are still far ahead."""
    return interval if plan.near else max(interval, s.early_poll_minutes * 60)


# --- evaluation


def classify(journey: Journey, threshold: int, basis: str) -> tuple[str, int]:
    if journey.cancelled:
        return "cancelled", 0
    delay = journey.delay_for(basis)
    return ("delayed" if delay >= threshold else "ok"), delay


@dataclass(frozen=True)
class Decision:
    kind: str | None  # notification to send; None = only update the remembered state
    new_status: str | None  # remembered "notified" status after delivery
    new_delay: int


def decide(
    notified: str | None,
    notified_delay: int,
    status: str,
    delay: int,
    journey: Journey,
    svc: Service,
    now: datetime,
) -> Decision | None:
    """Compare what the user was last told with what is observed now.

    After a delay alert, only changes of at least the service's ``delay_step`` are reported, in either
    direction – "back on schedule" included. A forecast that wobbles by a minute or two around the
    threshold therefore does not turn into a stream of "delayed" / "back on schedule" messages."""
    if (journey.expected_arr or journey.expected_dep) < now - timedelta(minutes=1):
        return None  # the train has arrived – nothing useful to say any more
    departed = journey.departed(now)
    departure_only = svc.delay_basis == "departure"
    step = max(1, svc.delay_step)

    if status == "cancelled":
        if notified == "cancelled" or not svc.notify_cancellations:
            return None
        if journey.planned_dep < now - timedelta(minutes=5):
            return None  # stale
        return Decision("cancelled", "cancelled", 0)

    if status == "delayed":
        if not svc.notify_delays or (departed and departure_only):
            return None
        if notified == "delayed":
            return Decision("delayed", "delayed", delay) if abs(delay - notified_delay) >= step else None
        return Decision("delayed", "delayed", delay)  # new delay, or reinstated after a cancellation

    # on time, or late by less than the threshold
    if notified == "delayed" and (
        notified_delay - delay < step or delay > max(0, svc.delay_threshold - RECOVERY_HYSTERESIS)
    ):
        return None  # a smaller change than the step, or still close to the threshold: the alert stands
    if notified in ("delayed", "cancelled"):
        if svc.notify_recovery and not (departed and departure_only):
            return Decision("recovered", None, 0)
        return Decision(None, None, 0)
    return None


def is_quiet(kind: str, delay: int, journey: Journey, svc: Service, now: datetime) -> bool:
    """Whether a message should arrive without a sound: the train has left, so nobody can act on it any more.

    A delay that has grown well past the threshold still rings – it matters for connections and pick-ups."""
    if kind == "cancelled" or not journey.departed(now):
        return False
    return kind == "recovered" or delay < svc.delay_threshold + svc.delay_step


# --- quota


def _merged_minutes(spans: list[tuple[int, int]]) -> int:
    total, current_start, current_end = 0, None, None
    for start, end in sorted(spans):
        if current_end is None or start > current_end:
            if current_end is not None:
                total += current_end - current_start
            current_start, current_end = start, end
        else:
            current_end = max(current_end, end)
    if current_end is not None:
        total += current_end - current_start
    return total


def forecast_calls(services: list[Service], s: Settings, today: date) -> tuple[int, int]:
    """Estimated polling calls (whole current month, rest of the month incl. today)."""
    # Per group and weekday: spans polled at the normal interval, and all polled spans (incl. the early part).
    near_spans: dict[str, list[list[tuple[int, int]]]] = {}
    all_spans: dict[str, list[list[tuple[int, int]]]] = {}
    pages: dict[str, int] = {}
    for svc in services:
        for watch in service_watches(svc):
            near_day = near_spans.setdefault(watch.group_key, [[] for _ in range(7)])
            all_day = all_spans.setdefault(watch.group_key, [[] for _ in range(7)])
            pages[watch.group_key] = 1 if watch.mode == "direct" else min(2, s.api_trip_max_pages)
            start, end = minutes_of(watch.start), minutes_of(watch.end) + FORECAST_TAIL_MINUTES
            if watch.overnight:
                end += 1440  # counted on the weekday the window starts
            near = (start - min(watch.lead, NEAR_WINDOW_MINUTES), end)
            full = (start - watch.lead, end)
            for weekday in range(7):
                if watch.days >> weekday & 1:
                    near_day[weekday].append(near)
                    all_day[weekday].append(full)
    early_interval = max(s.poll_interval_seconds, s.early_poll_minutes * 60)
    per_weekday = [0.0] * 7
    for key, per_day in near_spans.items():
        for weekday in range(7):
            near_minutes = _merged_minutes(per_day[weekday])
            early_minutes = _merged_minutes(all_spans[key][weekday]) - near_minutes
            calls = near_minutes * 60 / s.poll_interval_seconds + early_minutes * 60 / early_interval
            per_weekday[weekday] += calls * pages[key]
    days_in_month = calendar.monthrange(today.year, today.month)[1]
    first = today.replace(day=1)
    month = sum(per_weekday[(first + timedelta(days=i)).weekday()] for i in range(days_in_month))
    remaining = sum(per_weekday[(today + timedelta(days=i)).weekday()] for i in range(days_in_month - today.day + 1))
    return round(month), round(remaining)


def effective_interval(s: Settings, remaining_forecast: int, used_this_month: int) -> int:
    """The configured interval, stretched if the forecast would exceed the budget."""
    base = s.poll_interval_seconds
    if not s.auto_throttle or remaining_forecast <= 0:
        return base
    budget = s.api_monthly_limit - s.api_reserve_calls - used_this_month
    if budget <= 0:
        return MAX_INTERVAL_SECONDS
    if remaining_forecast <= budget:
        return base
    return min(MAX_INTERVAL_SECONDS, math.ceil(base * remaining_forecast / budget))


# --- presentation helpers (manage page, admin)


def snapshot_rows(db: Session, svc: Service, watch: Watch, now: datetime, lookback: int) -> tuple[datetime | None, list[dict[str, Any]]]:
    """Latest polled trains of the current/next window, if the data is fresh."""
    snapshot = db.get(RouteSnapshot, watch.group_key)
    if snapshot is None or snapshot.fetched_at < utcnow() - SNAPSHOT_MAX_AGE:
        return None, []
    window = next_window(watch, now, lookback)
    if window is None:
        return snapshot.fetched_at, []
    rows = []
    journeys = watch.relevant([Journey.from_dict(data) for data in json.loads(snapshot.journeys)])
    for journey in journeys:
        if window[0] <= journey.planned_dep <= window[1]:
            status, delay = classify(journey, svc.delay_threshold, svc.delay_basis)
            rows.append({"journey": journey, "status": status, "delay": delay})
    return snapshot.fetched_at, rows


def dry_run(ctx: AppContext, svc: Service, now: datetime | None = None) -> list[dict[str, Any]]:
    """Fetch and classify the next window of each watch without notifying anybody."""
    s = ctx.settings.load()
    now = now or local_now(s.timezone)
    results: list[dict[str, Any]] = []
    with ctx.make_client(s, polling=False) as client:
        for watch in service_watches(svc):
            window = next_window(watch, now, tracking_minutes(s))
            if window is None:
                results.append({"watch": watch, "window": None, "rows": [], "error": "No monitored days selected."})
                continue
            start = max(window[0], now - timedelta(minutes=tracking_minutes(s)))
            try:
                journeys, _ = fetch_route(
                    client,
                    origin_id=watch.origin_id,
                    origin_name=watch.origin_name,
                    dest_id=watch.dest_id,
                    dest_name=watch.dest_name,
                    products=watch.products,
                    mode=watch.mode,
                    max_changes=watch.max_changes,
                    start=start,
                    end=window[1],
                    use_direction=s.api_use_direction_filter,
                    max_pages=s.api_trip_max_pages,
                )
            except RejseplanError as exc:
                results.append({"watch": watch, "window": window, "rows": [], "error": str(exc)})
                continue
            rows = []
            for journey in journeys:
                if window[0] <= journey.planned_dep <= window[1]:
                    status, delay = classify(journey, svc.delay_threshold, svc.delay_basis)
                    rows.append({"journey": journey, "status": status, "delay": delay})
            results.append({"watch": watch, "window": window, "rows": rows, "error": ""})
    return results


def enforce_service_limits(db: Session, s: Settings) -> int:
    """Bring lead times, delay thresholds and update steps of existing services within the admin's limits.

    Returns the number of services changed."""
    lead = case(
        (Service.lead_minutes > s.max_lead_minutes, s.max_lead_minutes),
        (Service.lead_minutes < 0, 0),
        else_=Service.lead_minutes,
    )
    threshold = case(
        (Service.delay_threshold < s.min_delay_threshold, s.min_delay_threshold),
        (Service.delay_threshold > s.max_delay_threshold, s.max_delay_threshold),
        else_=Service.delay_threshold,
    )
    step = case(
        (Service.delay_step < s.min_renotify_step_minutes, s.min_renotify_step_minutes),
        (Service.delay_step > MAX_DELAY_STEP, MAX_DELAY_STEP),
        else_=Service.delay_step,
    )
    outside = (
        (Service.lead_minutes > s.max_lead_minutes)
        | (Service.lead_minutes < 0)
        | (Service.delay_threshold < s.min_delay_threshold)
        | (Service.delay_threshold > s.max_delay_threshold)
        | (Service.delay_step < s.min_renotify_step_minutes)
        | (Service.delay_step > MAX_DELAY_STEP)
    )
    ids = list(db.scalars(select(Service.id).where(outside)))
    if not ids:
        return 0
    db.execute(
        update(Service)
        .where(Service.id.in_(ids))
        .values(lead_minutes=lead, delay_threshold=threshold, delay_step=step),
        execution_options={"synchronize_session": False},
    )
    # A delay alert below the new threshold would otherwise be followed by a misleading "back on schedule"
    # message: forget it silently (alerts at or above the new threshold stay valid).
    db.execute(
        update(JourneyState)
        .where(
            JourneyState.service_id.in_(ids),
            JourneyState.notified_status == "delayed",
            JourneyState.notified_delay
            < select(Service.delay_threshold).where(Service.id == JourneyState.service_id).scalar_subquery(),
        )
        .values(notified_status=None, notified_delay=0),
        execution_options={"synchronize_session": False},
    )
    log_event(
        db,
        "service",
        f"Lead time / delay threshold / update step of {len(ids)} service(s) adjusted to the current limits",
        details={
            "max_lead_minutes": s.max_lead_minutes,
            "min_delay_threshold": s.min_delay_threshold,
            "max_delay_threshold": s.max_delay_threshold,
            "min_renotify_step_minutes": s.min_renotify_step_minutes,
        },
    )
    return len(ids)


def run_housekeeping(ctx: AppContext, s: Settings, now: datetime) -> None:
    utc = utcnow()
    try:
        ctx.tiles.prune(s.map_tile_cache_mb * 1024 * 1024)
    except OSError:
        log.exception("Pruning the map tile cache failed")
    with ctx.db.session() as db:
        enforce_service_limits(db, s)
        expired = db.scalars(
            select(Service).where(
                Service.status == "unverified",
                Service.created_at < utc - timedelta(hours=s.unverified_expiry_hours),
            )
        )
        for svc in list(expired):
            log_event(db, "service", "Unconfirmed service deleted after expiry", serial=svc.serial)
            db.delete(svc)
        resuming = db.scalars(
            select(Service).where(Service.status == "paused", Service.resume_on.is_not(None), Service.resume_on <= now.date())
        )
        for svc in list(resuming):
            svc.status, svc.resume_on = "active", None
            log_event(db, "service", "Resumed after the pause the owner chose", service=svc)
        stale_changes = db.scalars(
            select(Service).where(Service.pending_email.is_not(None), Service.confirm_expires_at < utc)
        )
        for svc in stale_changes:
            svc.pending_email, svc.confirm_code_hash, svc.confirm_expires_at = None, None, None
        db.execute(delete(JourneyState).where(JourneyState.planned_dep < now - timedelta(days=2)))
        db.execute(delete(Disruption).where(Disruption.window_start < now - timedelta(days=2)))
        db.execute(delete(Event).where(Event.ts < utc - timedelta(days=s.retention_days)))
        db.execute(
            delete(OutboxEmail).where(
                OutboxEmail.status != "pending", OutboxEmail.created_at < utc - timedelta(days=s.retention_days)
            )
        )
        db.execute(delete(WebSession).where(WebSession.expires_at < utc))
        db.execute(delete(RouteSnapshot).where(RouteSnapshot.fetched_at < utc - timedelta(days=2)))
        if s.station_cache_days:
            db.execute(delete(StationCache).where(StationCache.fetched_at < utc - timedelta(days=s.station_cache_days)))
        db.execute(delete(ApiUsage).where(ApiUsage.day < now.date() - timedelta(days=400)))
        db.execute(delete(DataRequest).where(DataRequest.status == "unverified", DataRequest.verify_expires_at < utc))
        db.execute(
            delete(DataRequest).where(
                DataRequest.status.in_(("completed", "rejected")),
                DataRequest.completed_at < utc - timedelta(days=s.privacy_request_retention_days),
            )
        )


def _store_disruption(db: Session, service_id: int, watch: str, window_start: datetime, active: bool, worst: int) -> None:
    record = db.scalar(
        select(Disruption).where(
            Disruption.service_id == service_id, Disruption.watch == watch, Disruption.window_start == window_start
        )
    )
    if record is None:
        record = Disruption(service_id=service_id, watch=watch, window_start=window_start)
        db.add(record)
    record.active, record.worst_delay, record.updated_at = active, worst, utcnow()


# --- the poller


@dataclass
class PollerStatus:
    running: bool = False
    heartbeat: datetime | None = None  # updated during every check, also while a long check is running
    last_tick: datetime | None = None
    last_poll: datetime | None = None
    last_error: str = ""
    last_error_at: datetime | None = None
    effective_interval: int = 0
    active_groups: int = 0
    skipped: str = ""
    fallback_since: datetime | None = None  # the fallback is in use since then
    fallback_name: str = ""


@dataclass
class _Pending:
    state_id: int
    service_id: int
    kind: str
    decision: Decision
    values: dict[str, Any]
    quiet: bool
    departed: bool = False


@dataclass(frozen=True)
class _Line:
    """A train that is late or cancelled after a check, as a combined message lists it."""

    kind: str  # delayed | cancelled
    delay: int
    values: dict[str, Any]
    quiet: bool


@dataclass
class _Outgoing:
    service_id: int
    message: Message
    covered: list[_Pending]  # stored as told once the message is delivered
    disruption: tuple[str, datetime, bool, int] | None = None  # (watch, window start, active, worst delay), likewise


class Poller:
    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx
        self.status = PollerStatus()
        self._last_poll: dict[str, float] = {}
        self._last_housekeeping = float("-inf")
        self._failures = 0
        self._primary_down_until = float("-inf")  # use the fallback until then (monotonic)
        self._logged_errors: dict[str, float] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._force = False
        self._thread: threading.Thread | None = None

    # thread control -------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="rnv-poller", daemon=True)
        self.status.heartbeat = utcnow()
        self._thread.start()
        self.status.running = True

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=15)
            self._thread = None
        self.status.running = False

    def trigger(self) -> None:
        """Poll all active groups as soon as possible (admin "run now")."""
        self._force = True
        self._wake.set()

    def stalled(self, limit: timedelta = timedelta(minutes=15)) -> bool:
        """True when the poller thread runs but has not made progress for ``limit`` (see /healthz)."""
        heartbeat = self.status.heartbeat
        return self.status.running and (heartbeat is None or utcnow() - heartbeat > limit)

    def _run(self) -> None:
        log.info("Poller started")
        while not self._stop.is_set():
            force, self._force = self._force, False
            try:
                self.tick(force=force)
            except Exception:
                log.exception("Poller tick failed")
            self._wake.wait(TICK_SECONDS)
            self._wake.clear()
        log.info("Poller stopped")

    # one check ------------------------------------------------------------

    def tick(self, now: datetime | None = None, *, force: bool = False) -> dict[str, Any]:
        with self._lock:
            return self._tick(now, force)

    def _tick(self, now: datetime | None, force: bool) -> dict[str, Any]:
        s = self.ctx.settings.load()
        now = now or local_now(s.timezone)
        report: dict[str, Any] = {"polled": 0, "sent": 0, "failed": 0, "skipped": ""}
        self.status.last_tick = self.status.heartbeat = utcnow()
        self._housekeeping(s, now)

        if not s.poller_enabled and not force:
            report["skipped"] = "Polling is disabled."
        elif not s.api_configured:
            report["skipped"] = (
                "No Transitous contact is configured." if s.api_source == "transitous" else "No Rejseplanen access ID is configured."
            )
        if report["skipped"]:
            self.status.skipped = report["skipped"]
            return report

        with self.ctx.db.session() as db:
            services = list(db.scalars(select(Service).where(Service.status == "active")))
            used, _ = self.ctx.usage.month(db, now.date())
            _, remaining = forecast_calls(services, s, now.date())
            interval = self.status.effective_interval = effective_interval(s, remaining, used)
            if not s.api_demo_mode and s.api_source == "rejseplanen" and used >= s.api_monthly_limit - s.api_reserve_calls:
                report["skipped"] = self.status.skipped = "The monthly API budget is used up."
                self.ctx.alert_admin(
                    db,
                    "quota",
                    "RPNV stopped polling: monthly API budget used up",
                    f"Polling has used {used} API calls this month: the monthly limit of {s.api_monthly_limit} "
                    f"minus {s.api_reserve_calls} calls reserved for station search. Polling resumes next month, "
                    "or raise the limit in Admin → Settings → Polling & quota.",
                    min_interval=timedelta(hours=24),
                )
                return report
            plans = build_plans(db, services, now, tracking_minutes(s))
        self.status.skipped = ""
        self.status.active_groups = len(plans)

        started = clock.monotonic()
        self._last_poll = {k: v for k, v in self._last_poll.items() if started - v < 86400}
        due = [
            plan
            for plan in plans.values()
            if force or started - self._last_poll.get(plan.key, float("-inf")) >= poll_interval_for(plan, interval, s)
        ]
        if not due:
            return report
        try:
            client = self.ctx.make_client(s)
        except RejseplanError as exc:
            self._api_failed(exc)
            return report
        try:
            fallback = self.ctx.make_fallback(s)
        except RejseplanError as exc:  # e.g. Transitous without a contact
            with self.ctx.db.session() as db:
                self.ctx.alert_admin(db, "api_fallback_config", "The fallback cannot be used", str(exc))
            fallback = None
        with client, (fallback or contextlib.nullcontext()):
            for plan in due:
                self._last_poll[plan.key] = started
                self.status.heartbeat = utcnow()
                journeys: list[Journey] | None = None
                if fallback is None or clock.monotonic() >= self._primary_down_until:
                    try:
                        journeys = self._fetch(client, plan, s)
                    except RejseplanError as exc:
                        self._api_failed(exc, plan.key)
                        if isinstance(exc, (RejseplanAuthError, RejseplanQuotaError)):
                            break  # not an outage: the fallback is not meant for these
                        if fallback is None:
                            continue
                        self._primary_down_until = clock.monotonic() + FALLBACK_RETRY_SECONDS
                    else:
                        self._failures = 0
                        self._fallback_ended(s)
                if journeys is None:
                    assert fallback is not None
                    try:
                        journeys = self._fetch(fallback, plan, s, use_direction=True)
                    except RejseplanError as exc:
                        self._api_failed(RejseplanError(f"Fallback ({SOURCE_NAMES.get(s.api_fallback, s.api_fallback)}): {exc}", exc.code, exc.status), plan.key)
                        continue
                    self._fallback_used(s, str(self.status.last_error))
                self.status.last_poll = utcnow()
                report["polled"] += 1
                sent, failed = self._handle_results(plan, journeys, now, s)
                report["sent"] += sent
                report["failed"] += failed
        return report

    @staticmethod
    def _fetch(client: ApiClient, plan: GroupPlan, s: Settings, *, use_direction: bool | None = None) -> list[Journey]:
        watch = plan.watch
        journeys, _ = fetch_route(
            client,
            origin_id=watch.origin_id,
            origin_name=watch.origin_name,
            dest_id=watch.dest_id,
            dest_name=watch.dest_name,
            products=plan.products,
            mode=watch.mode,
            max_changes=watch.max_changes,
            start=plan.start,
            end=plan.end,
            use_direction=s.api_use_direction_filter if use_direction is None else use_direction,
            max_pages=s.api_trip_max_pages,
        )
        return journeys

    def _fallback_used(self, s: Settings, api_error: str) -> None:
        if self.status.fallback_since is not None:
            return
        source = SOURCE_NAMES.get(s.api_source, s.api_source)
        fallback = self.status.fallback_name = SOURCE_NAMES.get(s.api_fallback, s.api_fallback)
        self.status.fallback_since = utcnow()
        with self.ctx.db.session() as db:
            log_event(db, "api", f"{source} unavailable – checking trains through {fallback} instead", level="error")
            self.ctx.alert_admin(
                db,
                "api_fallback",
                f"{source} unavailable – using the fallback ({fallback})",
                f"RPNV could not use {source} and now checks trains through {fallback}. "
                f"{source} is tried again every {FALLBACK_RETRY_SECONDS // 60} minutes.\n\nLast error:\n\n{api_error}",
            )

    def _fallback_ended(self, s: Settings) -> None:
        if self.status.fallback_since is None:
            return
        since, self.status.fallback_since = self.status.fallback_since, None
        with self.ctx.db.session() as db:
            source = SOURCE_NAMES.get(s.api_source, s.api_source)
            log_event(db, "api", f"{source} works again (fallback used since {since:%Y-%m-%d %H:%M} UTC)")

    def _handle_results(self, plan: GroupPlan, journeys: list[Journey], now: datetime, s: Settings) -> tuple[int, int]:
        outgoing: list[_Outgoing] = []
        targets: dict[int, Target] = {}
        with self.ctx.db.session() as db:
            db.merge(
                RouteSnapshot(
                    group_key=plan.key,
                    fetched_at=utcnow(),
                    journeys=json.dumps([j.to_dict() for j in journeys]),
                    error="",
                )
            )
            for member in plan.members:
                svc = db.get(Service, member.service_id)
                if svc is None or svc.status != "active":
                    continue
                found = self._evaluate(db, svc, member, member.watch.relevant(journeys), now, s)
                if found:
                    outgoing.extend(found)
                    targets[svc.id] = Target.of(svc)
        if not outgoing:
            return 0, 0

        # Deliver outside the database transaction (network I/O), then record the outcome.
        outcomes: dict[int, tuple[list[_Outgoing], DeliveryError | None]] = {}
        sent = failed = 0
        for service_id, target in targets.items():
            delivered: list[_Outgoing] = []
            error = None
            for out in (o for o in outgoing if o.service_id == service_id):
                try:
                    self.ctx.notifier.send(target, out.message)
                except DeliveryError as exc:
                    error = exc
                    failed += 1
                    break
                delivered.append(out)
                sent += 1
            outcomes[service_id] = (delivered, error)

        with self.ctx.db.session() as db:
            for service_id, (delivered, error) in outcomes.items():
                svc = db.get(Service, service_id)
                if svc is None:
                    continue
                for out in delivered:
                    for item in out.covered:
                        state = db.get(JourneyState, item.state_id)
                        if state is not None:
                            state.notified_status = item.decision.new_status
                            state.notified_delay = item.decision.new_delay
                            state.better_since = None
                    if out.disruption is not None:
                        _store_disruption(db, service_id, *out.disruption)
                    log_event(db, "notify", out.message.title, service=svc)
                if delivered:
                    svc.notifications_sent += len(delivered)
                    svc.last_notification_at = utcnow()
                if error is None:
                    if svc.delivery_fail_count:
                        svc.delivery_fail_count, svc.delivery_last_error, svc.delivery_fail_alerted = 0, "", False
                else:
                    self._delivery_failed(db, svc, error, s)
        return sent, failed

    def _evaluate(
        self, db: Session, svc: Service, member: Member, journeys: list[Journey], now: datetime, s: Settings
    ) -> list[_Outgoing]:
        relevant = [j for j in journeys if member.window_start <= j.planned_dep <= member.window_end]
        if not relevant:
            return []
        known = list(
            db.scalars(
                select(JourneyState).where(
                    JourneyState.service_id == svc.id,
                    JourneyState.watch == member.watch.name,
                    JourneyState.planned_dep.in_({j.planned_dep for j in relevant}),
                )
            )
        )
        states = {state.journey_key: state for state in known}
        # Data sources name some trains differently, so a train may come back under another key
        # (e.g. from the fallback). Match those by train number/line and time – when unambiguous.
        by_match: dict[str, JourneyState | None] = {}
        for state in known:
            mk = match_key(state.journey_key)
            by_match[mk] = None if mk in by_match else state
        keys = {j.key for j in relevant}
        match_counts = Counter(match_key(j.key) for j in relevant)
        pending: list[_Pending] = []
        seen: list[tuple[Journey, JourneyState, bool]] = []  # (journey, state, realtime data missing)
        for journey in relevant:
            state = states.get(journey.key)
            if state is None:
                mk = match_key(journey.key)
                candidate = by_match.get(mk)
                if candidate is not None and match_counts[mk] == 1 and candidate.journey_key not in keys:
                    state = candidate
            if state is None:
                state = JourneyState(
                    service_id=svc.id,
                    watch=member.watch.name,
                    journey_key=journey.key,
                    planned_dep=journey.planned_dep,
                    notified_status=None,
                    notified_delay=0,
                )
                db.add(state)
                states[journey.key] = state
            if state.notified_status and not journey.cancelled and not journey.has_realtime:
                # The realtime data of a train we warned about has dropped out. That does not mean it is
                # on time (or runs again): keep what we last knew until the source reports on it again.
                state.better_since = None
                seen.append((journey, state, True))
                continue
            seen.append((journey, state, False))
            status, delay = classify(journey, svc.delay_threshold, svc.delay_basis)
            state.status, state.delay = status, delay
            # A late train that is suddenly "on time" may be a glitch: follow it until the latest arrival we heard of.
            if not (state.notified_status == "delayed" and state.expected_arr and journey.expected_arr and journey.expected_arr < state.expected_arr):
                state.expected_arr = journey.expected_arr
            state.summary = json.dumps(journey.to_dict())
            state.updated_at = utcnow()
            decision = decide(state.notified_status, state.notified_delay, status, delay, journey, svc, now)
            if decision is None:
                state.better_since = None
                continue
            if decision.kind in (None, "recovered") or (state.notified_status == "delayed" and delay < state.notified_delay):
                state.better_since = state.better_since or now
                if now - state.better_since < timedelta(minutes=GOOD_NEWS_MINUTES):
                    continue
            if decision.kind is None:
                state.notified_status, state.notified_delay = decision.new_status, decision.new_delay
                state.better_since = None
                continue
            db.flush()  # assigns state.id
            values = journey_values(
                journey,
                origin=member.watch.origin_name,
                destination=member.watch.dest_name,
                label=svc.display_name,
                serial=svc.serial,
                delay=delay,
                lang=svc.lang,
                search_base=s.rejseplan_web_url,
                en_route=journey.departed(now),
            )
            quiet = is_quiet(decision.kind, delay, journey, svc, now)
            pending.append(_Pending(state.id, svc.id, decision.kind, decision, values, quiet, journey.departed(now)))
        late = self._late_trains(svc, member, seen, pending, now, s)
        return self._messages(db, svc, member, pending, late, now, s)

    @staticmethod
    def _late_trains(
        svc: Service,
        member: Member,
        seen: list[tuple[Journey, JourneyState, bool]],
        pending: list[_Pending],
        now: datetime,
        s: Settings,
    ) -> list[_Line]:
        """The trains of the window that are late or cancelled once this check's news is told."""
        decided = {item.state_id: item for item in pending}
        late = []
        for journey, state, missing in seen:
            item = decided.get(state.id) if state.id is not None else None
            status = item.decision.new_status if item is not None else state.notified_status
            if status not in ("delayed", "cancelled"):
                continue
            if item is not None:
                late.append(_Line(status, item.values["delay"], item.values, item.quiet))
                continue
            shown = journey
            if missing:  # the realtime data dropped out: list the train as it was last reported
                with contextlib.suppress(ValueError, TypeError, KeyError):
                    shown = Journey.from_dict(json.loads(state.summary))
            if status == "cancelled":
                if shown.planned_dep < now - timedelta(minutes=5):
                    continue  # its departure is long gone
            elif (state.expected_arr or shown.expected_arr or shown.expected_dep) < now - timedelta(minutes=1):
                continue  # arrived
            values = journey_values(
                shown,
                origin=member.watch.origin_name,
                destination=member.watch.dest_name,
                label=svc.display_name,
                serial=svc.serial,
                delay=state.delay,
                lang=svc.lang,
                search_base=s.rejseplan_web_url,
                en_route=shown.departed(now),
            )
            late.append(_Line(status, state.delay, values, is_quiet(status, state.delay, shown, svc, now)))
        return late

    def _messages(
        self,
        db: Session,
        svc: Service,
        member: Member,
        pending: list[_Pending],
        late: list[_Line],
        now: datetime,
        s: Settings,
    ) -> list[_Outgoing]:
        """What to send about one time window after a check.

        A single late train gets its own alerts. Once ``disruption_trains`` trains are late at the same time,
        they are reported together in one message, and until none is late any more a new one is only sent
        when it matters: news about a train that has not left yet (the user may still be waiting for it), or
        a longest delay that has at least doubled since the last message. Other changes – trains already
        running whose delays move – are stored as told without a message; the manage page shows them, and the
        next message lists them. At the end comes one "back on schedule" message (if the service wants those)."""
        record = db.scalar(
            select(Disruption).where(
                Disruption.service_id == svc.id,
                Disruption.watch == member.watch.name,
                Disruption.window_start == member.window_start,
            )
        )
        active = record is not None and record.active
        worst = max((line.delay for line in late if line.kind == "delayed"), default=0)
        recovered = [item for item in pending if item.kind == "recovered"]

        def summary(lines: list[tuple[str, dict[str, Any]]], quiet: bool, disruption: tuple | None) -> _Outgoing:
            message = compose_summary(
                lines, route=member.watch.route, label=svc.display_name, s=s, lang=svc.lang, quiet=quiet
            )
            return _Outgoing(svc.id, message, pending, disruption)

        def combined() -> _Outgoing:
            lines = [(line.kind, line.values) for line in late] + [(item.kind, item.values) for item in recovered]
            quiet = all(line.quiet for line in late) and all(item.quiet for item in recovered)
            return summary(lines, quiet, (member.watch.name, member.window_start, True, worst))

        if active:
            assert record is not None
            if not late:  # over: the late trains are back on schedule or have arrived
                if recovered:
                    lines = [(item.kind, item.values) for item in recovered]
                    disruption = (member.watch.name, member.window_start, False, 0)
                    return [summary(lines, all(item.quiet for item in recovered), disruption)]
                record.active = False
                self._store_as_told(db, svc, pending, s)
                return []
            actionable = any(not item.departed for item in pending)
            escalated = worst >= 2 * record.worst_delay and worst - record.worst_delay >= max(1, svc.delay_step)
            if pending and (actionable or escalated):
                return [combined()]
            self._store_as_told(db, svc, pending, s)
            return []
        if not pending:
            return []
        if len(late) >= s.disruption_trains:
            return [combined()]
        if len(pending) == 1:
            item = pending[0]
            return [_Outgoing(svc.id, compose(item.kind, item.values, s, svc.lang, quiet=item.quiet), pending)]
        return [summary([(item.kind, item.values) for item in pending], all(item.quiet for item in pending), None)]

    @staticmethod
    def _store_as_told(db: Session, svc: Service, pending: list[_Pending], s: Settings) -> None:
        """Changes during a disruption that need no message of their own: the next message lists them."""
        for item in pending:
            state = db.get(JourneyState, item.state_id)
            if state is not None:
                state.notified_status = item.decision.new_status
                state.notified_delay = item.decision.new_delay
                state.better_since = None
            title = compose(item.kind, item.values, s, svc.lang).title
            log_event(db, "notify", f"Not sent (several trains late): {title}", level="debug", service=svc)

    # failures ---------------------------------------------------------------

    def _delivery_failed(self, db: Session, svc: Service, error: DeliveryError, s: Settings) -> None:
        svc.delivery_fail_count += 1
        svc.delivery_last_error = error.text(svc.lang)[:500]  # shown to the owner
        if svc.delivery_fail_count == 1 or svc.delivery_fail_count % 10 == 0:
            log_event(
                db,
                "notify",
                f"{svc.channel} delivery failed ({svc.delivery_fail_count}×): {error}",
                level="warning",
                service=svc,
            )
        threshold = s.delivery_failure_email_threshold
        if threshold and svc.delivery_fail_count >= threshold and not svc.delivery_fail_alerted and svc.channel != "email":
            svc.delivery_fail_alerted = True
            self.ctx.mailer.enqueue(
                db,
                "delivery_failing",
                svc.email,
                lang=svc.lang,
                service=svc,
                error=svc.delivery_last_error,
                manage_url=s.public_url(f"/m/{svc.serial}"),
            )

    def _api_failed(self, exc: RejseplanError, plan_key: str | None = None) -> None:
        self._failures += 1
        message = str(exc)
        self.status.last_error, self.status.last_error_at = message, utcnow()
        now = clock.monotonic()
        with self.ctx.db.session() as db:
            if plan_key is not None:
                snapshot = db.get(RouteSnapshot, plan_key)
                if snapshot is not None:
                    snapshot.error = message
            if now - self._logged_errors.get(message, float("-inf")) >= 900:
                self._logged_errors[message] = now
                log_event(db, "api", f"Train data request failed: {message}", level="error")
            if isinstance(exc, RejseplanAuthError):
                self.ctx.alert_admin(
                    db,
                    "api_auth",
                    "Rejseplanen rejected the access ID",
                    f"Polling cannot work until this is fixed in Admin → Settings → Rejseplanen API.\n\n{message}",
                )
            elif isinstance(exc, RejseplanQuotaError):
                self.ctx.alert_admin(db, "api_quota", "The train data source reports that a limit is reached", message)
            elif self._failures >= 10:
                self.ctx.alert_admin(
                    db,
                    "api_errors",
                    "Train data requests keep failing",
                    f"{self._failures} requests in a row have failed. Last error:\n\n{message}",
                )

    def _housekeeping(self, s: Settings, now: datetime) -> None:
        started = clock.monotonic()
        if started - self._last_housekeeping < HOUSEKEEPING_SECONDS:
            return
        self._last_housekeeping = started
        try:
            run_housekeeping(self.ctx, s, now)
        except Exception:
            log.exception("Housekeeping failed")
