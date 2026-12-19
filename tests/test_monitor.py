from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import select

from rnv.models import ApiUsage, Event, JourneyState, OutboxEmail, Service
from rnv.monitor import (
    Decision,
    build_plans,
    classify,
    decide,
    effective_interval,
    enforce_service_limits,
    forecast_calls,
    is_quiet,
    next_window,
    service_watches,
    tracking_minutes,
)
from rnv.rejseplan import Journey, RejseplanAuthError, RejseplanError, match_key

from .conftest import FakeApi, departure, make_service

MONDAY = date(2026, 11, 2)


def at(clock: str) -> datetime:
    return datetime.combine(MONDAY, datetime.strptime(clock, "%H:%M").time())


def enable_api(ctx, **extra) -> None:
    ctx.settings.update({"api_access_id": "test-key", **extra})


def journey(dep="07:10", arr="07:35", delay=None, cancelled=False) -> Journey:
    planned_dep, planned_arr = at(dep), at(arr)
    shift = timedelta(minutes=delay) if delay is not None else None
    return Journey(
        key=f"Re 1|{dep}",
        name="Re 1",
        planned_dep=planned_dep,
        planned_arr=planned_arr,
        rt_dep=planned_dep + shift if shift is not None else None,
        rt_arr=planned_arr + shift if shift is not None else None,
        cancelled=cancelled,
    )


class Svc:
    notify_cancellations = notify_delays = notify_recovery = True
    delay_threshold = 5
    delay_step = 5
    delay_basis = "either"


# --- pure decision logic


def test_classify():
    assert classify(journey(delay=7), 5, "either") == ("delayed", 7)
    assert classify(journey(delay=4), 5, "either") == ("ok", 4)
    assert classify(journey(cancelled=True), 5, "either") == ("cancelled", 0)


def test_decide_delay_lifecycle():
    now = at("06:50")
    svc = Svc()
    assert decide(None, 0, "delayed", 7, journey(delay=7), svc, now) == Decision("delayed", "delayed", 7)
    assert decide("delayed", 7, "delayed", 9, journey(delay=9), svc, now) is None  # change below step
    assert decide("delayed", 7, "delayed", 12, journey(delay=12), svc, now) == Decision("delayed", "delayed", 12)
    assert decide("delayed", 12, "ok", 4, journey(delay=4), svc, now) is None  # hysteresis
    assert decide("delayed", 12, "ok", 2, journey(delay=2), svc, now) == Decision("recovered", None, 0)
    assert decide(None, 0, "ok", 0, journey(delay=0), svc, now) is None


def test_decide_cancellation_and_reinstatement():
    now = at("06:50")
    svc = Svc()
    assert decide(None, 0, "cancelled", 0, journey(cancelled=True), svc, now) == Decision("cancelled", "cancelled", 0)
    assert decide("cancelled", 0, "cancelled", 0, journey(cancelled=True), svc, now) is None
    assert decide("cancelled", 0, "ok", 0, journey(), svc, now) == Decision("recovered", None, 0)
    svc.notify_recovery = False
    assert decide("cancelled", 0, "ok", 0, journey(), svc, now) == Decision(None, None, 0)  # silent reset


def test_decide_stale_and_finished_trains():
    svc = Svc()
    # cancelled train whose departure is long gone
    assert decide(None, 0, "cancelled", 0, journey(cancelled=True), svc, at("07:20")) is None
    # arrived train: nothing to say
    assert decide(None, 0, "delayed", 7, journey(delay=7), svc, at("07:50")) is None
    # departed but still travelling: arrival delay still matters ...
    assert decide(None, 0, "delayed", 7, journey(delay=7), svc, at("07:25")) is not None
    # ... unless only the departure delay is of interest
    svc.delay_basis = "departure"
    assert decide(None, 0, "delayed", 7, journey(delay=7), svc, at("07:25")) is None


def test_decide_reports_only_changes_of_at_least_the_step():
    now = at("06:50")
    svc = Svc()  # threshold 5, step 5
    assert decide(None, 0, "delayed", 5, journey(delay=5), svc, now) == Decision("delayed", "delayed", 5)
    # A forecast wobbling between +3 and +5 used to send "+5", "back on schedule", "+5", ... on every swing.
    assert decide("delayed", 5, "ok", 3, journey(delay=3), svc, now) is None  # a change of 2: the alert stands
    assert decide("delayed", 5, "delayed", 5, journey(delay=5), svc, now) is None
    assert decide("delayed", 5, "ok", 0, journey(delay=0), svc, now) == Decision("recovered", None, 0)
    svc.notify_recovery = False
    assert decide("delayed", 5, "ok", 3, journey(delay=3), svc, now) is None  # not even forgotten silently
    assert decide("delayed", 5, "ok", 0, journey(delay=0), svc, now) == Decision(None, None, 0)

    svc.notify_recovery, svc.delay_step = True, 10
    assert decide("delayed", 5, "delayed", 14, journey(delay=14), svc, now) is None
    assert decide("delayed", 5, "delayed", 15, journey(delay=15), svc, now) == Decision("delayed", "delayed", 15)
    assert decide("delayed", 15, "delayed", 6, journey(delay=6), svc, now) is None
    assert decide("delayed", 15, "ok", 3, journey(delay=3), svc, now) == Decision("recovered", None, 0)
    assert decide("delayed", 5, "ok", 0, journey(delay=0), svc, now) is None  # +5 → on time is less than 10
    # the hysteresis around the threshold still applies to big steps down
    assert decide("delayed", 15, "ok", 4, journey(delay=4), svc, now) is None
    # cancellations and reinstated trains are not subject to the step
    assert decide("delayed", 5, "cancelled", 0, journey(cancelled=True), svc, now) == Decision("cancelled", "cancelled", 0)
    assert decide("cancelled", 0, "ok", 2, journey(delay=2), svc, now) == Decision("recovered", None, 0)

    svc.delay_step = 0  # never an update on every check
    assert decide("delayed", 7, "delayed", 7, journey(delay=7), svc, now) is None


def test_wobbling_forecast_is_notified_once(ctx, api, gotify):
    enable_api(ctx)
    make_service(ctx, delay_step=5)
    for minute, delay in enumerate((5, 3, 5, 3, 4, 5, 3)):
        api.board = {"Departure": [departure("IC 22", "07:10", "07:35", delay=delay)]}
        ctx.poller.tick(at("06:50") + timedelta(minutes=2 * minute), force=True)
    assert gotify.titles == ["⚠️ +5 min: IC 22 07:10 Roskilde St. → København H"]
    api.board = {"Departure": [departure("IC 22", "07:10", "07:35", delay=0)]}
    for clock in ("07:03", "07:09"):  # must hold for GOOD_NEWS_MINUTES
        ctx.poller.tick(at(clock), force=True)
    assert gotify.titles[-1] == "✅ Back on schedule: IC 22 07:10 Roskilde St. → København H"
    assert len(gotify.sent) == 2


def test_windows_and_watches(ctx):
    svc = make_service(ctx, days=0b0000001, return_enabled=True, return_start="16:00", return_end="17:00")
    out, ret = service_watches(svc)
    assert (out.origin_id, ret.origin_id) == ("8600617", "8600626")
    assert out.group_key != ret.group_key
    assert next_window(out, at("09:00")) == (datetime(2026, 11, 9, 7), datetime(2026, 11, 9, 8))  # next Monday
    assert next_window(ret, at("09:00")) == (at("16:00"), at("17:00"))


def test_forecast_and_throttling(ctx):
    make_service(ctx, days=0b0011111)  # weekdays, 07:00-08:00, lead 60
    make_service(
        ctx, serial="ZZZZ-ZZZZ-ZZZZ-ZZZZ", email="other@example.com", days=0b0011111, window_start="07:30", window_end="08:30"
    )
    with ctx.db.session() as db:
        services = list(db.scalars(select(Service)))
    s = ctx.settings.load()
    month, remaining = forecast_calls(services, s, MONDAY)
    # shared route 06:00-09:00 (incl. lead and tail) = 180 min at 120 s = 90 calls per weekday;
    # November 2026 has 21 weekdays, all of them from Monday the 2nd onwards
    assert month == remaining == 90 * 21
    assert effective_interval(s, remaining, used_this_month=0) == 120
    assert effective_interval(s, 98_000, used_this_month=0) > 120
    assert effective_interval(s, 1000, used_this_month=s.api_monthly_limit) == 3600


# --- polling end to end with the fake API


def test_poller_idle_without_access_id(ctx, api):
    make_service(ctx)
    report = ctx.poller.tick(at("07:00"))
    assert report["skipped"] and not api.calls


def test_poller_notifies_delay_update_and_recovery(ctx, api, gotify):
    enable_api(ctx)
    make_service(ctx)
    assert ctx.poller.tick(at("05:30"))["polled"] == 0  # before the lead time
    assert not api.calls

    api.board = {"Departure": [departure("Re 4521", "07:10", "07:35", delay=7), departure("Re 4523", "07:30", "07:55", delay=0)]}
    report = ctx.poller.tick(at("06:50"), force=True)
    assert report["polled"] == 1 and report["sent"] == 1
    board_call = api.board_calls[0]
    assert board_call[1:3] == ("8600617", at("07:00")) and board_call[5] == "8600626"
    message = gotify.sent[0]["message"]
    assert message.title == "⚠️ +7 min: Re 4521 07:10 Roskilde St. → København H"
    assert "Departure Roskilde St.: 07:10 → 07:17 (+7 min)" in message.body
    assert message.priority == 5
    assert gotify.sent[0]["url"] == "https://gotify.example.com" and gotify.sent[0]["token"] == "AppToken123"

    ctx.poller.tick(at("06:52"), force=True)
    assert len(gotify.sent) == 1  # unchanged – no repeat

    api.board = {"Departure": [departure("Re 4521", "07:10", "07:35", delay=15)]}
    ctx.poller.tick(at("06:54"), force=True)
    assert gotify.titles[-1].startswith("⚠️ +15 min")

    api.board = {"Departure": [departure("Re 4521", "07:10", "07:35", delay=1)]}
    ctx.poller.tick(at("06:56"), force=True)
    assert len(gotify.sent) == 2  # good news must hold for a while first
    ctx.poller.tick(at("07:02"), force=True)
    assert gotify.titles[-1] == "✅ Back on schedule: Re 4521 07:10 Roskilde St. → København H"
    assert len(gotify.sent) == 3

    with ctx.db.session() as db:
        svc = db.scalar(select(Service))
        assert svc.notifications_sent == 3
        events = list(db.scalars(select(Event).where(Event.category == "notify")))
        assert len(events) == 3


def test_poller_respects_interval(ctx, api):
    enable_api(ctx)
    make_service(ctx)
    ctx.poller.tick(at("06:50"))
    ctx.poller.tick(at("06:51"))  # within the 120 s interval (monotonic clock)
    assert len(api.board_calls) == 1


def test_poller_shares_api_calls_between_services(ctx, api, gotify):
    enable_api(ctx)
    make_service(ctx)
    make_service(ctx, serial="ZZZZ-ZZZZ-ZZZZ-ZZZZ", email="b@example.com", gotify_token="OtherToken1", window_start="07:30", window_end="09:00")
    api.board = {"Departure": [departure("IC 832", "08:30", "08:52", cancelled=True)]}
    ctx.poller.tick(at("07:00"), force=True)
    assert len(api.board_calls) == 1
    assert api.board_calls[0][2:4] == (at("07:00"), 121)  # union of both windows
    assert [item["token"] for item in gotify.sent] == ["OtherToken1"]  # 08:30 is only in the second window
    assert gotify.sent[0]["message"].title.startswith("❌ Cancelled: IC 832 08:30")
    assert gotify.sent[0]["message"].priority == 8


def test_direct_services_with_different_train_types_share_one_call(ctx, api, gotify):
    enable_api(ctx)
    make_service(ctx, products=4)  # regional trains only
    make_service(ctx, serial="ZZZZ-ZZZZ-ZZZZ-ZZZZ", email="b@example.com", gotify_token="OtherToken1", products=1 | 2)
    api.board = {
        "Departure": [
            departure("Re 4521", "07:10", "07:35", cancelled=True, cls=4),
            departure("IC 832", "07:40", "08:02", cancelled=True, cls=1),
        ]
    }
    ctx.poller.tick(at("06:30"), force=True)
    assert len(api.board_calls) == 1 and api.board_calls[0][4] == 1 | 2 | 4  # all the members' train types
    sent = sorted((item["token"], item["message"].title.split(": ")[1].split(" 07")[0]) for item in gotify.sent)
    assert sent == [("AppToken123", "Re 4521"), ("OtherToken1", "IC 832")]

    make_service(ctx, serial="YYYY-YYYY-YYYY-YYYY", email="c@example.com", products=0)  # all train types
    ctx.poller.tick(at("06:40"), force=True)
    assert api.board_calls[-1][4] is None and len(api.board_calls) == 2


def test_connection_searches_with_other_options_are_not_merged(ctx, api):
    enable_api(ctx)
    make_service(ctx, mode="changes", max_changes=1)
    make_service(ctx, serial="ZZZZ-ZZZZ-ZZZZ-ZZZZ", email="b@example.com", mode="changes", max_changes=2)
    ctx.poller.tick(at("06:30"), force=True)
    assert sorted(call[5] for call in api.calls if call[0] == "trip") == [1, 2]


def test_poller_sends_summary_for_many_disruptions(ctx, api, gotify):
    enable_api(ctx)
    make_service(ctx)
    api.board = {"Departure": [departure(f"Re {n}", f"07:{10 * n:02d}", f"07:{10 * n + 5:02d}", cancelled=True) for n in range(1, 5)]}
    ctx.poller.tick(at("06:30"), force=True)
    assert len(gotify.sent) == 1
    message = gotify.sent[0]["message"]
    assert message.title == "⚠️ 4 trains affected: Roskilde St. → København H"
    assert message.body.count("❌") == 4


def test_gotify_failure_is_retried_and_owner_emailed(ctx, api, gotify):
    enable_api(ctx)
    make_service(ctx)
    api.board = {"Departure": [departure("IC 832", "07:40", "08:02", cancelled=True)]}
    gotify.error = "Could not reach the Gotify server (ConnectError)."
    for minute in range(3):
        ctx.poller.tick(at(f"07:0{minute}"), force=True)
    with ctx.db.session() as db:
        svc = db.scalar(select(Service))
        assert svc.delivery_fail_count == 3 and svc.delivery_fail_alerted
        emails = list(db.scalars(select(OutboxEmail).where(OutboxEmail.kind == "delivery_failing")))
        assert len(emails) == 1 and emails[0].to_addr == "user@example.com"
        state = db.scalar(select(JourneyState))
        assert state.notified_status is None  # not delivered, so it is tried again

    gotify.error = None
    ctx.poller.tick(at("07:05"), force=True)
    assert gotify.titles == ["❌ Cancelled: IC 832 07:40 Roskilde St. → København H"]
    with ctx.db.session() as db:
        svc = db.scalar(select(Service))
        assert svc.delivery_fail_count == 0 and not svc.delivery_fail_alerted


def test_poller_tracks_trains_after_the_window(ctx, api):
    enable_api(ctx)
    make_service(ctx)
    api.board = {"Departure": [departure("Re 4521", "07:55", "08:20", delay=3)]}
    ctx.poller.tick(at("07:50"), force=True)
    ctx.poller.tick(at("08:10"), force=True)  # window over, train still travelling
    assert len(api.board_calls) == 2
    ctx.poller.tick(at("08:40"), force=True)  # arrived
    assert len(api.board_calls) == 2


def test_return_journey_is_polled_in_reverse(ctx, api):
    enable_api(ctx)
    make_service(ctx, return_enabled=True, return_start="16:00", return_end="17:00")
    ctx.poller.tick(at("15:30"), force=True)
    assert [(c[1], c[5]) for c in api.board_calls] == [("8600626", "8600617")]


def test_quota_guard_stops_polling_and_alerts(ctx, api):
    enable_api(ctx, api_monthly_limit=1000, api_reserve_calls=100, admin_email="admin@example.com")
    make_service(ctx)
    with ctx.db.session() as db:
        db.add(ApiUsage(day=MONDAY, calls=900))
    report = ctx.poller.tick(at("07:00"), force=True)
    assert report["skipped"] and not api.calls
    with ctx.db.session() as db:
        assert db.scalar(select(Event).where(Event.category == "system")).level == "error"
        assert db.scalar(select(OutboxEmail).where(OutboxEmail.kind == "admin_alert")).to_addr == "admin@example.com"


def test_auth_error_alerts_admin_once(ctx, api):
    enable_api(ctx, admin_email="admin@example.com")
    make_service(ctx)
    api.error = RejseplanAuthError("Access denied by Rejseplanen (API_AUTH)", "API_AUTH", 401)
    ctx.poller.tick(at("07:00"), force=True)
    ctx.poller.tick(at("07:05"), force=True)
    assert ctx.poller.status.last_error.startswith("Access denied")
    with ctx.db.session() as db:
        alerts = list(db.scalars(select(OutboxEmail).where(OutboxEmail.kind == "admin_alert")))
        assert len(alerts) == 1


def test_paused_services_are_not_polled(ctx, api):
    enable_api(ctx)
    make_service(ctx, status="paused")
    ctx.poller.tick(at("07:00"), force=True)
    assert not api.calls


def test_housekeeping_removes_expired_and_old_data(ctx):
    from rnv.monitor import run_housekeeping
    from rnv.timeutil import utcnow

    old = utcnow() - timedelta(days=60)
    make_service(ctx, status="unverified", created_at=old)
    make_service(ctx, serial="ZZZZ-ZZZZ-ZZZZ-ZZZZ", status="unverified")
    with ctx.db.session() as db:
        db.add(Event(category="system", message="ancient", ts=old))
        db.add(Event(category="system", message="recent"))
    run_housekeeping(ctx, ctx.settings.load(), at("12:00"))
    with ctx.db.session() as db:
        assert [s.serial for s in db.scalars(select(Service))] == ["ZZZZ-ZZZZ-ZZZZ-ZZZZ"]
        messages = [e.message for e in db.scalars(select(Event))]
    assert "ancient" not in messages and "recent" in messages
    assert "Unconfirmed service deleted after expiry" in messages


# --- lead time and delay threshold limits


def test_paused_service_resumes_on_the_chosen_day(ctx, api):
    enable_api(ctx)
    make_service(ctx, status="paused", resume_on=MONDAY)
    make_service(ctx, serial="ZZZZ-YYYY-XXXX-WWWW", status="paused")  # paused until resumed by hand
    ctx.poller.tick(at("06:30") - timedelta(days=1))
    with ctx.db.session() as db:
        assert [svc.status for svc in db.scalars(select(Service).order_by(Service.id))] == ["paused", "paused"]
    ctx.poller._last_housekeeping = float("-inf")
    report = ctx.poller.tick(at("06:30"))
    with ctx.db.session() as db:
        services = list(db.scalars(select(Service).order_by(Service.id)))
        assert [(svc.status, svc.resume_on) for svc in services] == [("active", None), ("paused", None)]
    assert report["polled"] == 1  # polled at once


def test_long_lead_time_is_polled_less_often_until_near_the_window(ctx, api, monkeypatch):
    enable_api(ctx, max_lead_minutes=360)
    make_service(ctx, lead_minutes=300)  # window 07:00-08:00, checks from 02:00
    seconds = [0.0]
    monkeypatch.setattr("rnv.monitor.clock.monotonic", lambda: seconds[0])

    def tick(clock: str, offset: float) -> None:
        seconds[0] = offset
        ctx.poller.tick(at(clock))

    tick("01:59", 0)
    assert len(api.board_calls) == 0  # before the lead time
    tick("02:00", 60)
    tick("02:05", 360)  # early: every 10 minutes (early_poll_minutes), not every 120 s
    assert len(api.board_calls) == 1
    tick("02:10", 660)
    assert len(api.board_calls) == 2
    tick("06:00", 15_060)
    tick("06:02", 15_180)  # within NEAR_WINDOW_MINUTES: the normal 120 s interval
    assert len(api.board_calls) == 4


def test_forecast_counts_the_early_part_at_the_early_interval(ctx):
    ctx.settings.update({"max_lead_minutes": 360})
    make_service(ctx, days=0b0011111, lead_minutes=300)  # 02:00-08:30 incl. lead and tail
    with ctx.db.session() as db:
        services = list(db.scalars(select(Service)))
    s = ctx.settings.load()
    month, _ = forecast_calls(services, s, MONDAY)
    # 06:00-08:30 = 150 min at 120 s = 75 calls, 02:00-06:00 = 240 min every 10 min = 24 calls
    assert month == (75 + 24) * 21


def test_existing_services_are_brought_within_the_limits(ctx):
    make_service(ctx, lead_minutes=600, delay_threshold=2)
    make_service(ctx, serial="ZZZZ-ZZZZ-ZZZZ-ZZZZ", lead_minutes=30, delay_threshold=500, delay_step=500)
    make_service(ctx, serial="YYYY-YYYY-YYYY-YYYY", lead_minutes=60, delay_threshold=10)
    make_service(ctx, serial="XXXX-XXXX-XXXX-XXXX", delay_step=1)
    with ctx.db.session() as db:
        assert enforce_service_limits(db, ctx.settings.load()) == 3
    with ctx.db.session() as db:
        values = {
            svc.serial[:4]: (svc.lead_minutes, svc.delay_threshold, svc.delay_step) for svc in db.scalars(select(Service))
        }
        assert "adjusted" in db.scalar(select(Event.message).where(Event.category == "service"))
    assert values == {"AAAA": (240, 5, 5), "ZZZZ": (30, 240, 120), "YYYY": (60, 10, 5), "XXXX": (60, 5, 3)}


def test_overnight_window_is_polled_across_midnight(ctx, api):
    enable_api(ctx)
    make_service(ctx, days=0b0000001, window_start="23:30", window_end="00:30", lead_minutes=30)  # Mondays only
    with ctx.db.session() as db:
        services = list(db.scalars(select(Service)))
    (watch,) = service_watches(services[0])
    assert watch.window(MONDAY) == (at("23:30"), at("00:30") + timedelta(days=1))
    assert next_window(watch, at("00:10") + timedelta(days=1)) == watch.window(MONDAY)  # still running on Tuesday
    ctx.poller.tick(at("00:10") + timedelta(days=1))
    assert len(api.board_calls) == 1
    month, _ = forecast_calls(services, ctx.settings.load(), MONDAY)
    assert month == 60 * 5  # 23:00-01:00 = 120 min at 120 s, on the 5 Mondays of November 2026


def test_very_late_trains_are_tracked_up_to_the_max_delay_threshold(ctx):
    ctx.settings.update({"lookback_minutes": 60, "max_delay_threshold": 240})
    make_service(ctx)
    s = ctx.settings.load()
    assert tracking_minutes(s) == 240
    with ctx.db.session() as db:
        db.add(JourneyState(service_id=1, watch="out", journey_key="Re 1|07:10", planned_dep=at("07:10"),
                            expected_arr=at("11:35"), status="delayed", delay=240))
    with ctx.db.session() as db:
        services = list(db.scalars(select(Service)))
        plans = build_plans(db, services, at("10:00"), tracking_minutes(s))
    (plan,) = plans.values()
    assert plan.start == at("07:00")  # the train planned at 07:10 is still fetched three hours later


def test_clamped_threshold_forgets_delay_alerts_below_it(ctx):
    make_service(ctx, delay_threshold=500)
    with ctx.db.session() as db:
        for key, delay in (("a", 300), ("b", 200)):
            db.add(JourneyState(service_id=1, watch="out", journey_key=key, planned_dep=at("07:10"),
                                status="delayed", delay=delay, notified_status="delayed", notified_delay=delay))
    with ctx.db.session() as db:
        enforce_service_limits(db, ctx.settings.load())  # threshold 500 -> 240
    with ctx.db.session() as db:
        states = {st.journey_key: (st.notified_status, st.notified_delay) for st in db.scalars(select(JourneyState))}
    assert states == {"a": ("delayed", 300), "b": (None, 0)}


def test_match_key_ignores_how_sources_spell_names():
    assert match_key("S-Tog C|2026-11-02T07:10") == match_key("C|2026-11-02T07:10") == "C|2026-11-02T07:10"
    assert match_key("Re 1060|2026-11-02T07:10") == match_key("1060|2026-11-02T07:10")
    assert match_key("Re 4521+S-Tog C|2026-11-02T07:10") == match_key("Re 4521+C|2026-11-02T07:10") == "4521+C|2026-11-02T07:10"
    assert match_key("Re 4521|2026-11-02T07:10") != match_key("Re 4521|2026-11-02T07:20")


def test_train_named_differently_by_the_fallback_keeps_its_state(ctx, api, gotify):
    fallback = FakeApi()
    ctx.fallback_factory = lambda s: fallback
    enable_api(ctx, api_fallback="website")
    make_service(ctx)
    api.board = {"Departure": [departure("S-Tog C", "07:10", "07:35", delay=7)]}
    ctx.poller.tick(at("06:50"), force=True)
    assert gotify.titles == ["⚠️ +7 min: S-Tog C 07:10 Roskilde St. → København H"]

    api.error = RejseplanError("Could not reach Rejseplanen")
    fallback.board = {"Departure": [departure("C", "07:10", "07:35", delay=7)]}
    ctx.poller.tick(at("06:52"), force=True)
    assert len(gotify.sent) == 1  # the same train – no second alert

    fallback.board = {"Departure": [departure("C", "07:10", "07:35", delay=0)]}
    for clock in ("06:54", "07:00"):
        ctx.poller.tick(at(clock), force=True)
    assert len(gotify.sent) == 2 and gotify.titles[-1].startswith("✅ Back on schedule: C 07:10")
    with ctx.db.session() as db:
        states = list(db.scalars(select(JourneyState)))
        assert [(s.journey_key, s.notified_status) for s in states] == [("S-Tog C|2026-11-02T07:10", None)]  # recovered


def test_ambiguous_renamed_trains_get_their_own_state(ctx, api):
    enable_api(ctx)
    make_service(ctx)
    api.board = {"Departure": [departure("S-Tog C", "07:10", "07:35")]}
    ctx.poller.tick(at("06:50"), force=True)
    api.board = {"Departure": [departure("C", "07:10", "07:35"), departure("Bus C", "07:10", "07:35")]}
    ctx.poller.tick(at("06:52"), force=True)
    with ctx.db.session() as db:
        keys = sorted(s.journey_key for s in db.scalars(select(JourneyState)))
    assert keys == ["Bus C|2026-11-02T07:10", "C|2026-11-02T07:10", "S-Tog C|2026-11-02T07:10"]


# --- realtime gaps, and messages after departure


def test_missing_realtime_data_is_not_back_on_schedule(ctx, api, gotify):
    # Seen live: "+18", "back on schedule", "+21", "back on schedule", … while the train was late all along.
    enable_api(ctx)
    make_service(ctx, delay_step=10)
    for clock, delay in (("06:40", 18), ("06:42", None), ("06:44", 21), ("06:46", None), ("06:48", 17)):
        api.board = {"Departure": [departure("IC 21", "07:10", "07:35", delay=delay)]}
        ctx.poller.tick(at(clock), force=True)
    assert len(gotify.sent) == 1 and gotify.titles[0].startswith("⚠️ +18 min")
    api.board = {"Departure": [departure("IC 21", "07:10", "07:35", delay=0)]}  # realtime data says so: believe it
    for clock in ("06:50", "06:56"):
        ctx.poller.tick(at(clock), force=True)
    assert len(gotify.sent) == 2 and gotify.titles[-1].startswith("✅ Back on schedule")


def test_short_lived_good_news_is_not_sent(ctx, api, gotify):
    # Seen live: late trains reported as exactly on time for 2-4 minutes (+6, 0, 0, +6).
    enable_api(ctx)
    make_service(ctx, delay_step=5)
    for clock, delay in (("06:30", 16), ("06:32", 0), ("06:36", 0), ("06:38", 16), ("06:40", 8), ("06:44", None), ("06:46", 0), ("06:50", 0)):
        api.board = {"Departure": [departure("IC 855", "07:10", "07:35", delay=delay)]}
        ctx.poller.tick(at(clock), force=True)
    assert len(gotify.sent) == 1
    api.board = {"Departure": [departure("IC 855", "07:10", "07:35", delay=21)]}  # bad news goes out at once
    ctx.poller.tick(at("06:51"), force=True)
    assert len(gotify.sent) == 2 and gotify.titles[-1].startswith("⚠️ +21 min")


def test_short_lived_good_news_is_not_forgotten_silently(ctx, api, gotify):
    enable_api(ctx)
    make_service(ctx, notify_recovery=False)
    for clock, delay in (("06:30", 16), ("06:32", 0), ("06:34", 16)):
        api.board = {"Departure": [departure("IC 855", "07:10", "07:35", delay=delay)]}
        ctx.poller.tick(at(clock), force=True)
    assert len(gotify.sent) == 1  # no second "+16"


def test_missing_realtime_data_does_not_revive_a_cancelled_train(ctx, api, gotify):
    enable_api(ctx)
    make_service(ctx)
    for clock, train in (
        ("06:40", departure("IC 21", "07:10", "07:35", cancelled=True)),
        ("06:42", departure("IC 21", "07:10", "07:35")),
        ("06:44", departure("IC 21", "07:10", "07:35", cancelled=True)),
    ):
        api.board = {"Departure": [train]}
        ctx.poller.tick(at(clock), force=True)
    assert len(gotify.sent) == 1 and gotify.titles[0].startswith("❌ Cancelled")


def test_late_train_is_followed_through_a_realtime_gap(ctx, api, gotify):
    enable_api(ctx)
    make_service(ctx, delay_step=10)
    api.board = {"Departure": [departure("IC 21", "07:50", "08:15", delay=30)]}
    ctx.poller.tick(at("07:40"), force=True)
    for clock, delay in (("08:18", None), ("08:20", 0)):  # past the planned arrival: no realtime data, a false zero
        api.board = {"Departure": [departure("IC 21", "07:50", "08:15", delay=delay)]}
        ctx.poller.tick(at(clock), force=True)
    with ctx.db.session() as db:
        services = list(db.scalars(select(Service)))
        assert build_plans(db, services, at("08:25"), 180)  # still expected at 08:45
        assert not build_plans(db, services, at("08:50"), 180)


def test_small_delays_after_departure_arrive_silently(ctx, api, gotify):
    enable_api(ctx)
    make_service(ctx, delay_step=10)
    for clock, arr_delay in (("07:00", 5), ("07:15", 15), ("07:20", 2), ("07:26", 2), ("07:28", 6)):
        train = departure("IC 847", "07:10", "07:55", delay=0)
        train["Stops"]["Stop"][1].update(rtArrDate="2026-11-02", rtArrTime=f"{at('07:55') + timedelta(minutes=arr_delay):%H:%M:%S}")
        api.board = {"Departure": [train]}
        ctx.poller.tick(at(clock), force=True)
    sent = [(item["message"].title, item["message"].priority) for item in gotify.sent]
    route = "IC 847 07:10 Roskilde St. → København H"
    assert sent == [
        (f"⚠️ Departs on time, arrives +5 min: {route}", 5),  # can still act on it
        (f"⚠️ En route, arrives 08:10 (+15 min): {route}", 5),  # threshold + step: worth a sound
        (f"✅ Back on schedule: {route}", 2),
        (f"⚠️ En route, arrives 08:01 (+6 min): {route}", 2),
    ]


def test_cancellation_at_departure_time_is_never_silent():
    svc, now = Svc(), at("07:13")
    assert not is_quiet("cancelled", 0, journey(cancelled=True), svc, now)
    assert is_quiet("delayed", 6, journey(delay=0), svc, now)
    assert not is_quiet("delayed", 6, journey(delay=6), svc, now)  # leaves at 07:16


# --- many late trains at once


def _train(name: str, dep: str, arr: str, dep_delay: int | None = None, arr_delay: int | None = None) -> dict:
    """A departure with separate realtime delays at departure and arrival (None = no realtime data)."""
    entry = departure(name, dep, arr)
    day = "2026-11-02"
    if dep_delay is not None:
        rt_dep = f"{at(dep) + timedelta(minutes=dep_delay):%H:%M:%S}"
        entry.update(rtTime=rt_dep, rtDate=day)
        entry["Stops"]["Stop"][0].update(rtDepTime=rt_dep, rtDepDate=day)
    if arr_delay is not None:
        entry["Stops"]["Stop"][1].update(rtArrTime=f"{at(arr) + timedelta(minutes=arr_delay):%H:%M:%S}", rtArrDate=day)
    return entry


# A made-up morning on which every train is late: delays (departure, arrival) reported from a time on.
LATE_MORNING = {
    ("Re 11", "07:05", "07:59"): {"07:28": (0, 7), "08:02": (0, 38), "09:20": (0, 95)},
    ("Re 12", "07:28", "08:25"): {"07:44": (0, 6), "08:02": (0, 41), "08:38": (0, 51)},
    ("Re 13", "08:05", "08:59"): {"08:50": (60, 55)},
    ("Re 14", "08:28", "09:25"): {"09:12": (45, 40)},
}


def _board_at(clock: str) -> dict:
    trains = []
    for (name, dep, arr), changes in LATE_MORNING.items():
        reported = [delays for since, delays in changes.items() if since <= clock]
        trains.append(_train(name, dep, arr, *reported[-1]) if reported else _train(name, dep, arr))
    return {"Departure": trains}


def _replay_morning(ctx, api) -> None:
    enable_api(ctx)
    make_service(ctx, window_start="07:00", window_end="09:00", delay_step=10, lead_minutes=30)
    clock = at("06:40")
    while clock <= at("10:30"):
        api.board = _board_at(f"{clock:%H:%M}")
        ctx.poller.tick(clock, force=True)
        clock += timedelta(minutes=2)


def test_many_late_trains_send_one_message_each_time_it_matters(ctx, api, gotify):
    # One message per train and change would be 8 messages, 6 of them with a sound.
    _replay_morning(ctx, api)
    sent = [(item["message"].title, item["message"].priority) for item in gotify.sent]
    route = "Roskilde St. → København H"
    assert sent == [
        (f"⚠️ En route, arrives 08:06 (+7 min): Re 11 07:05 {route}", 2),  # one late train: its own alert
        (f"⚠️ 2 trains affected, up to +7 min: {route}", 2),  # a second one: from now on together
        (f"⚠️ 2 trains affected, up to +41 min: {route}", 5),  # the longest delay has more than doubled
        # 08:38 Re 12 +41 → +51 while running: no message of its own
        (f"⚠️ 2 trains affected, up to +60 min: {route}", 5),  # Re 13 late before it left
        (f"⚠️ 3 trains affected, up to +60 min: {route}", 5),  # Re 14 late before it left
        # 09:20 Re 11 +38 → +95 while running: not double the +60 of the last message
    ]
    body = gotify.sent[-1]["message"].body
    assert "⚠️ 07:28 Re 12: En route, arrives 09:16 (+51 min)" in body
    assert "⚠️ 08:28 Re 14: +45 min (dep. 09:13, arr. 10:05)" in body
    with ctx.db.session() as db:
        state = db.scalar(select(JourneyState).where(JourneyState.journey_key.like("Re 11%")))
        assert (state.notified_status, state.notified_delay) == ("delayed", 95)  # told in the next message
        held = list(db.scalars(select(Event).where(Event.level == "debug")))
        assert [event.message for event in held] == [
            f"Not sent (several trains late): ⚠️ En route, arrives 09:16 (+51 min): Re 12 07:28 {route}",
            f"Not sent (several trains late): ⚠️ En route, arrives 09:34 (+95 min): Re 11 07:05 {route}",
        ]
        assert db.scalar(select(Service)).notifications_sent == 5


def test_disruption_ends_with_one_back_on_schedule_message(ctx, api, gotify):
    enable_api(ctx)
    make_service(ctx, delay_step=5)
    late = [departure("Re 1", "07:10", "07:35", delay=12), departure("Re 2", "07:30", "07:55", delay=15)]
    api.board = {"Departure": late}
    ctx.poller.tick(at("06:40"), force=True)
    assert gotify.titles == ["⚠️ 2 trains affected, up to +15 min: Roskilde St. → København H"]
    api.board = {"Departure": [departure("Re 1", "07:10", "07:35", delay=1), departure("Re 2", "07:30", "07:55", delay=15)]}
    for clock in ("06:42", "06:48"):
        ctx.poller.tick(at(clock), force=True)
    # Re 1 is on time again, before it leaves: worth knowing at once, still in one message with Re 2
    assert len(gotify.sent) == 2 and gotify.titles[-1] == "⚠️ 2 trains affected, up to +15 min: Roskilde St. → København H"
    assert gotify.sent[-1]["message"].body.splitlines()[:2] == ["⚠️ 07:30 Re 2: +15 min (dep. 07:45, arr. 08:10)", "✅ 07:10 Re 1: back on schedule"]
    api.board = {"Departure": [departure("Re 1", "07:10", "07:35", delay=1), departure("Re 2", "07:30", "07:55", delay=0)]}
    for clock in ("06:50", "06:56"):
        ctx.poller.tick(at(clock), force=True)
    assert gotify.titles[-1] == "✅ Back on schedule: Re 2 07:30 Roskilde St. → København H"
    assert len(gotify.sent) == 3
    # over: the next late train gets its own alert again
    api.board = {"Departure": [departure("Re 1", "07:10", "07:35", delay=1), departure("Re 2", "07:30", "07:55", delay=8)]}
    ctx.poller.tick(at("06:58"), force=True)
    assert gotify.titles[-1] == "⚠️ +8 min: Re 2 07:30 Roskilde St. → København H"


def test_trains_back_on_schedule_together_get_one_message(ctx, api, gotify):
    enable_api(ctx)
    make_service(ctx)
    api.board = {"Departure": [departure("Re 1", "07:10", "07:35", delay=12), departure("Re 2", "07:30", "07:55", delay=15)]}
    ctx.poller.tick(at("06:40"), force=True)
    api.board = {"Departure": [departure("Re 1", "07:10", "07:35", delay=0), departure("Re 2", "07:30", "07:55", delay=0)]}
    for clock in ("06:42", "06:48"):
        ctx.poller.tick(at(clock), force=True)
    assert gotify.titles[-1] == "✅ Back on schedule: Roskilde St. → København H"
    assert gotify.sent[-1]["message"].body == "✅ 07:10 Re 1: back on schedule\n✅ 07:30 Re 2: back on schedule"
    assert gotify.sent[-1]["message"].priority == 3


def test_cancellation_during_a_disruption_is_sent_at_once(ctx, api, gotify):
    enable_api(ctx)
    make_service(ctx, delay_step=10)
    trains = [departure("Re 1", "07:10", "07:35", delay=12), departure("Re 2", "07:30", "07:55", delay=15)]
    api.board = {"Departure": [*trains, departure("Re 3", "07:50", "08:15")]}
    ctx.poller.tick(at("06:40"), force=True)
    api.board = {"Departure": [*trains, departure("Re 3", "07:50", "08:15", cancelled=True)]}
    ctx.poller.tick(at("06:42"), force=True)
    assert len(gotify.sent) == 2
    message = gotify.sent[-1]["message"]
    assert message.title == "⚠️ 3 trains affected, up to +15 min: Roskilde St. → København H"
    assert message.priority == 8 and "❌ 07:50 Re 3" in message.body


def test_failed_disruption_message_is_sent_again(ctx, api, gotify):
    enable_api(ctx)
    make_service(ctx)
    api.board = {"Departure": [departure("Re 1", "07:10", "07:35", delay=12), departure("Re 2", "07:30", "07:55", delay=15)]}
    gotify.error = "Gotify is down"
    ctx.poller.tick(at("06:40"), force=True)
    gotify.error = None
    ctx.poller.tick(at("06:42"), force=True)
    assert gotify.titles == ["⚠️ 2 trains affected, up to +15 min: Roskilde St. → København H"]


def test_combining_can_be_turned_off(ctx, api, gotify):
    enable_api(ctx, disruption_trains=50)
    _replay_morning(ctx, api)
    assert len(gotify.sent) == 7  # as before, but the two alerts of one check come as one message
    assert gotify.titles[2] == "⚠️ 2 trains affected, up to +41 min: Roskilde St. → København H"
