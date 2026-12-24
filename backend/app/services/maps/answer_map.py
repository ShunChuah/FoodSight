import re
from typing import Any

from ...contracts import MapResult, MapTour, QueryPlan
from ..query_generation.cypher_generation import NEAR_KINDS, landmarks, load_vocabulary
from .map_result import build_map_result
from .overlays import answer_overlays, safely, site_overlays


def answer_map(plan: QueryPlan, rows: list[dict[str, Any]], *, area_filter: bool,
               timeout_seconds: float | None = None, searched: list[str] | None = None) -> MapResult:
    overlays, failed = safely(answer_overlays, plan, rows, area_filter=area_filter, timeout_seconds=timeout_seconds,
                              searched=searched)
    market = plan.business or any(row.get("competitor_of") for row in rows)
    return build_map_result(rows, overlays, failed, tour="market" if market else "picks", context=answer_context(plan))


# The kinds of place the answer is about: the landmark kinds it wants to be near, the kinds of the places it searched
# around, and the facility categories its query filters on ("parking").
def answer_context(plan: QueryPlan) -> tuple[str, ...]:
    kinds = [item["kind"] for item in landmarks(plan.intent) if item["kind"] not in NEAR_KINDS]
    kinds += [str(centre["kind"]) for centre in plan.centres if centre.get("kind")]
    return tuple(dict.fromkeys([*kinds, *_facility_categories(plan)]))


def _facility_categories(plan: QueryPlan) -> list[str]:
    if not re.search(r":HAS_FACILITY\b", plan.cypher or ""):
        return []
    columns = load_vocabulary()["columns"]
    names = {name.casefold(): detail.get("category") for name, detail in columns["facility.name"]["values"].items()
             if isinstance(detail, dict)}
    categories = {category.casefold(): category for category in columns["facility.category"]["values"]}
    written = re.findall(r"'([^']+)'", plan.cypher) + [item for value in plan.parameters.values()
                                                       for item in (value if isinstance(value, list) else [value])
                                                       if isinstance(item, str)]
    found = [names.get(text.casefold()) or categories.get(text.casefold()) for text in written]
    return [category for category in found if category]


# The studied areas as a site (see site_overlays); the markers are the direct competitors in them.
def site_map_result(focus: list[str], marks: dict[str, dict[str, Any]], places: list[dict[str, Any]],
                    alternatives: list[dict[str, Any]], timeout_seconds: float | None = None, whole: bool = False,
                    hotspots: bool = True, tour: MapTour = "market", circles: list[dict[str, Any]] | None = None,
                    radius_m: float | None = None) -> MapResult:
    overlays, failed = safely(site_overlays, focus, marks, alternatives, timeout_seconds=timeout_seconds, whole=whole,
                              hotspots=hotspots, circles=circles, radius_m=radius_m)
    return build_map_result(places, overlays, failed, tour=tour)
