"""The route map on the service form: page data and the JSON for a route."""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING, Any

from ..models import RouteSnapshot, Service
from ..railmap import observed_routes, typical_route
from ..rejseplan import ALL_PRODUCTS, Journey

if TYPE_CHECKING:
    from ..context import AppContext
    from ..settings import Settings

log = logging.getLogger(__name__)

STATION_ID_RE = re.compile(r"^[0-9A-Za-z_.:-]{1,64}$")


def map_available(ctx: AppContext, s: Settings) -> bool:
    return bool(s.map_enabled and ctx.stations.network() is not None)


def route_json(
    ctx: AppContext, origin: str, dest: str, mode: str, max_changes: int, products: int
) -> dict[str, Any]:
    """The typical route between two stations, from the timetable (no API calls)."""
    network = ctx.stations.network()
    if network is None or not (STATION_ID_RE.match(origin) and STATION_ID_RE.match(dest)) or origin == dest:
        return {"routes": []}
    changes = max(1, min(3, max_changes)) if mode == "changes" else 0
    result = typical_route(network, ctx.stations.index(), origin, dest, products & ALL_PRODUCTS, changes)
    return result or {"routes": []}


def _observed(ctx: AppContext, svc: Service) -> dict[str, Any] | None:
    """Connections Rejseplanen returned for the service's outbound journey (connections with changes)."""
    from ..monitor import service_watches

    network = ctx.stations.network()
    watches = [w for w in service_watches(svc) if w.name == "out"]
    if network is None or svc.mode != "changes" or not watches:
        return None
    with ctx.db.session() as db:
        snapshot = db.get(RouteSnapshot, watches[0].group_key)
        raw = snapshot.journeys if snapshot is not None else "[]"
    try:
        journeys = watches[0].relevant([Journey.from_dict(item) for item in json.loads(raw)])
    except (TypeError, ValueError):
        return None
    return observed_routes(network, ctx.stations.index(), journeys)


def route_map_data(ctx: AppContext, s: Settings, existing: Service | None) -> dict[str, Any] | None:
    """Data for the map on the service form; None hides the map."""
    if not map_available(ctx, s):
        return None
    data: dict[str, Any] = {
        "tiles": "/tiles/{z}/{x}/{y}.png",
        "attribution": s.map_attribution,
        "attributionUrl": s.map_attribution_url,
        "saved": None,
        "observed": None,
    }
    if existing is not None:
        data["saved"] = {
            "origin": existing.origin_id,
            "dest": existing.dest_id,
            "mode": existing.mode,
            "max_changes": existing.max_changes,
            "products": existing.products,
        }
        try:
            data["observed"] = _observed(ctx, existing)
        except Exception:  # the map is a nicety: never break the page for it
            log.exception("Drawing the observed routes failed")
    return data
