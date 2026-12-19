"""Station search: the imported station list, or the API with caching (every call counts against the quota)."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from .demo import DEMO_STATIONS
from .models import StationCache
from .rejseplan import ALL_PRODUCTS, RejseplanQuotaError
from .stationlist import MAX_RESULTS
from .timeutil import utcnow

if TYPE_CHECKING:
    from .context import AppContext

MIN_QUERY_LENGTH = 2


def _normalize(query: str) -> str:
    return " ".join(query.split())[:60]


def search_stations(ctx: AppContext, query: str, *, use_cache: bool = True, admin: bool = False) -> list[dict[str, Any]]:
    """Public searches use the station list when there is one (no API calls at all).

    Without it they call the API and may use the reserved part of the monthly quota,
    spread out by an hourly cap; admin searches always ask the API and are not capped.
    """
    s = ctx.settings.load()
    query = _normalize(query)
    if len(query) < MIN_QUERY_LENGTH:
        return []
    if not admin and not s.api_demo_mode:
        index = ctx.stations.index()
        if index is not None:
            return index.search(query, MAX_RESULTS)
    key = f"{'demo' if s.api_demo_mode else 'api'}:{query.casefold()}"
    with ctx.db.session() as db:
        cached = db.get(StationCache, key)
        if (
            use_cache
            and cached is not None
            and s.station_cache_days
            and cached.fetched_at > utcnow() - timedelta(days=s.station_cache_days)
        ):
            return json.loads(cached.results)
        if not admin and not s.api_demo_mode:
            if ctx.usage.month(db)[1] >= s.api_reserve_calls:
                raise RejseplanQuotaError("Station search has used this month's reserved API calls.")
            # Nobody can use up the whole reserve in one go: at most 5 % of it per hour.
            if not ctx.limiter.hit("station-api:all", max(10, s.api_reserve_calls // 20), 3600):
                raise RejseplanQuotaError("Too many station searches with the API this hour.")
    with ctx.make_client(s, polling=False) as client:
        stations = client.search_stations(query, MAX_RESULTS)
    results = [
        {"id": st.id, "name": st.name, "products": st.products}
        for st in stations
        if not st.products or st.products & ALL_PRODUCTS  # drop bus-only stops
    ]
    if s.station_cache_days:
        with ctx.db.session() as db:
            db.merge(StationCache(query=key, results=json.dumps(results), fetched_at=utcnow()))
    return results


def resolve_station(ctx: AppContext, name: str) -> dict[str, Any] | None:
    """Best match for a typed station name when none was picked from the suggestions."""
    s = ctx.settings.load()
    if not s.api_demo_mode:
        index = ctx.stations.index()
        if index is not None:
            return index.resolve(name)
    results = search_stations(ctx, name)
    wanted = _normalize(name).casefold()
    exact = [r for r in results if r["name"].casefold() == wanted]
    if len(exact) == 1:
        return exact[0]
    return results[0] if len(results) == 1 else None


def lookup_station(ctx: AppContext, station_id: str) -> dict[str, Any] | None:
    """A known station by id: from the station list, or from earlier search results.

    Forms take the station name from here rather than from what was submitted, so
    a made-up "station name" cannot end up in emails and notifications.
    """
    s = ctx.settings.load()
    if s.api_demo_mode:
        name = dict(DEMO_STATIONS).get(station_id)
        return {"id": station_id, "name": name, "products": 31} if name else None
    index = ctx.stations.index()
    if index is not None:
        return index.get(station_id)
    needle = json.dumps({"id": station_id})[1:-1]  # how the id appears in cached results: "id": "8600626"
    with ctx.db.session() as db:
        for results in db.scalars(
            select(StationCache.results).where(StationCache.results.contains(needle, autoescape=True)).limit(5)
        ):
            match = next((item for item in json.loads(results) if item.get("id") == station_id), None)
            if match is not None:
                return match
    return None
