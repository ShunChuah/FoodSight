from typing import Any

from ...contracts import MapResult, MapTour, QueryPlan
from .map_result import build_map_result
from .overlays import answer_overlays, safely, site_overlays


def answer_map(plan: QueryPlan, rows: list[dict[str, Any]], *, area_filter: bool,
               timeout_seconds: float | None = None, searched: list[str] | None = None) -> MapResult:
    overlays, failed = safely(answer_overlays, plan, rows, area_filter=area_filter, timeout_seconds=timeout_seconds,
                              searched=searched)
    market = plan.business or any(row.get("competitor_of") for row in rows)
    return build_map_result(rows, overlays, failed, tour="market" if market else "picks")


# The studied areas as a site (see site_overlays); the markers are the direct competitors in them.
def site_map_result(focus: list[str], marks: dict[str, dict[str, Any]], places: list[dict[str, Any]],
                    alternatives: list[dict[str, Any]], timeout_seconds: float | None = None, whole: bool = False,
                    hotspots: bool = True, tour: MapTour = "market") -> MapResult:
    overlays, failed = safely(site_overlays, focus, marks, alternatives, timeout_seconds=timeout_seconds, whole=whole,
                              hotspots=hotspots)
    return build_map_result(places, overlays, failed, tour=tour)
