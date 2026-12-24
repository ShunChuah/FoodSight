import json
import logging
import math
import re
from typing import Any

from ...contracts import MapOverlay, QueryPlan
from ..query_generation.cypher_generation import landmarks, load_vocabulary
from ..shared.config import policy
from ..shared.graph_facts import landmark
from ..shared.messages import response
from ..shared.neo4j import execute_cypher

logger = logging.getLogger(__name__)

MAX_AREAS = 10
AREA_BOUNDARIES = "MATCH (a:Area) WHERE a.boundary_geojson IS NOT NULL RETURN a.name AS name, a.boundary_geojson AS boundary"
ANCHOR_POINT = """
MATCH (t:Restaurant {restaurant_id: $id})-[:LOCATED_IN]->(l:Location)
RETURN t.name AS name, l.latitude AS latitude, l.longitude AS longitude
LIMIT 1
""".strip()
# Every restaurant in the food clusters that reach into the areas (all of PJ when no area is named), as heatmap points.
CLUSTER_POINTS = """
MATCH (c:Cluster)
WHERE $areas = [] OR EXISTS { MATCH (c)-[:SPANS]->(a:Area) WHERE a.name IN $areas }
MATCH (r:Restaurant {counted_as_open: true})-[:IN_CLUSTER]->(c)
MATCH (r)-[:LOCATED_IN]->(l:Location)
WHERE l.latitude IS NOT NULL AND l.longitude IS NOT NULL
RETURN count(DISTINCT c) AS clusters, collect([round(l.longitude, 5), round(l.latitude, 5)]) AS points
""".strip()
READS_CLUSTERS = re.compile(r":\s*(?:Cluster\b|IN_CLUSTER\b|SPANS\b)")
STUDY_FIGURES = ("restaurants", "competitors", "competitor_share", "area_price", "places", "share_pct")
RADIUS_PARAMETERS = ("radius_m", "default_radius_m")

_boundaries: dict[str, dict] | None = None


class OverlayError(Exception):
    pass


# Area outlines never change between graph builds of a running app, so they are read once.
def _area_boundaries(timeout_seconds: float | None) -> dict[str, dict]:
    global _boundaries
    if _boundaries is None:
        found = _query(AREA_BOUNDARIES, {}, timeout_seconds)
        _boundaries = {row["name"]: json.loads(row["boundary"]) for row in found if row.get("name")}
    return _boundaries


def _query(cypher: str, parameters: dict[str, Any], timeout_seconds: float | None) -> list[dict[str, Any]]:
    result = execute_cypher(cypher, parameters, timeout_seconds=timeout_seconds, purpose="map overlays")
    if result.status != "success":
        raise OverlayError(result.message or "map overlay query failed")
    return result.records


def _label(area: str) -> str:
    match = re.fullmatch(r"(.+?)\s*\((.+)\)", area)
    return f"{match[1]} ({match[2].split(',')[0].strip()})" if match else area


def _area(name: str, boundaries: dict[str, dict], properties: dict[str, Any]) -> MapOverlay | None:
    geometry = boundaries.get(name)
    if not geometry or geometry.get("type") not in ("Polygon", "MultiPolygon"):
        return None
    return MapOverlay(f"area:{name}", "area", _label(name), geometry, properties)


def _polygons(geometry: dict | None) -> list:
    if not geometry:
        return []
    return [geometry["coordinates"]] if geometry.get("type") == "Polygon" else \
        list(geometry["coordinates"]) if geometry.get("type") == "MultiPolygon" else []


def _figures(row: dict[str, Any], skip: set[str]) -> dict[str, Any]:
    return {key: value for key, value in row.items()
            if key not in skip and isinstance(value, (int, float)) and not isinstance(value, bool)}


def _point(latitude: Any, longitude: Any) -> dict[str, Any] | None:
    if not isinstance(latitude, (int, float)) or not isinstance(longitude, (int, float)):
        return None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    return {"type": "Point", "coordinates": [round(float(longitude), 6), round(float(latitude), 6)]}


# Each studied area's rank, role and figures, as its map shape carries them.
def study_marks(areas: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    marks = {}
    for rank, area in enumerate(areas, start=1):
        marks[area["area_name"]] = {"role": area.get("role"), "rank": area.get("rank") or rank,
                                    **{key: area[key] for key in STUDY_FIGURES if area.get(key) is not None},
                                    **({"score": area["score"]} if area.get("show_score")
                                       and area.get("score") is not None else {})}
    return marks


# All of PJ as one region, for an answer about PJ as a whole that ranks or names no area (the ranks already say it).
def _whole(boundaries: dict[str, Any]) -> MapOverlay | None:
    polygons = [polygon for geometry in boundaries.values() for polygon in _polygons(geometry)]
    return MapOverlay("area:whole", "area", response("maps.whole_area"), {"type": "MultiPolygon", "coordinates": polygons},
                      {"whole": True}) if polygons else None


# The areas an answer names (focus) and the other areas it suggests; hotspots only where the answer talks about them.
# circles: the places the answer studied around ({name, place, latitude, longitude}), each a circle of radius_m.
def site_overlays(focus: list[str], marks: dict[str, dict[str, Any]], alternatives: list[dict[str, Any]],
                  timeout_seconds: float | None = None, whole: bool = False, hotspots: bool = True,
                  circles: list[dict[str, Any]] | None = None, radius_m: float | None = None) -> list[MapOverlay]:
    if circles:
        size = {"radius_m": radius_m} if radius_m else {}
        return _place_circles([(circle["place"], _point(circle.get("latitude"), circle.get("longitude")),
                                {**marks.get(circle["name"], {}), **size}) for circle in circles])
    boundaries = _area_boundaries(timeout_seconds)
    shapes = [_whole(boundaries) if whole and not focus else None]
    shapes += [_area(name, boundaries, {**marks.get(name, {}), "named": True}) for name in focus]
    shapes += [_area(area["area_name"], boundaries, {"alternative": True, "verdict": area["verdict"],
                                                     "competitors": area["competitors"]}) for area in alternatives]
    overlays = [shape for shape in shapes if shape]
    clusters = cluster_overlay(focus, timeout_seconds) if hotspots and focus else None
    return [*overlays, clusters] if clusters else overlays


def cluster_overlay(area_names: list[str], timeout_seconds: float | None = None) -> MapOverlay | None:
    # An optional layer: when it cannot be read, the map keeps its other overlays.
    try:
        found = _query(CLUSTER_POINTS, {"areas": area_names}, timeout_seconds)
    except OverlayError:
        logger.warning("Food clusters could not be read for the map")
        return None
    row = found[0] if found else {}
    if not row.get("points"):
        return None
    return MapOverlay("clusters:restaurants", "clusters", response("maps.hotspots_layer"),
                      {"type": "MultiPoint", "coordinates": row["points"]},
                      {"clusters": row["clusters"], "places": len(row["points"])})


def answer_overlays(plan: QueryPlan, rows: list[dict[str, Any]], *, area_filter: bool,
                    timeout_seconds: float | None = None, searched: list[str] | None = None) -> list[MapOverlay]:
    overlays = []
    compared = [row for row in rows if isinstance(row.get("area_name"), str)]
    if searched is None:
        searched = list(dict.fromkeys(row["area"] for row in rows if isinstance(row.get("area"), str))) \
            if area_filter else []
    clusters = bool(READS_CLUSTERS.search(plan.cypher or ""))
    centres = _search_centres(plan, rows, timeout_seconds)
    # Food clusters across PJ with no ranked area, asked area or search point sit on all of PJ as one region.
    whole = clusters and not compared and not searched and not area_filter and not centres
    if compared or searched or whole:
        boundaries = _area_boundaries(timeout_seconds)
        found = [_whole(boundaries) if whole else None]
        found += [_area(row["area_name"], boundaries, {"rank": rank, "named": True,
                                                         **_figures(row, {"latitude", "longitude"})})
                 for rank, row in enumerate(compared[:MAX_AREAS], start=1)]
        found += [_area(name, boundaries, {}) for name in searched[:MAX_AREAS]]
        overlays += [overlay for overlay in found if overlay]
    # A query that reads the food clusters themselves ("biggest food hubs") shows them as the heatmap.
    if clusters:
        hotspots = cluster_overlay([], timeout_seconds)
        if hotspots:
            overlays.append(hotspots)
    return [*overlays, *centres, *_reference_pins(rows, {overlay.label for overlay in centres})]


# Each landmark the answer says its places are near (a hospital, an MRT station): a green pin with its name and a
# circle out to its farthest result listed.
def _reference_pins(rows: list[dict[str, Any]], shown: set[str]) -> list[MapOverlay]:
    pins: dict[str, dict[str, Any]] = {}
    for row in rows:
        for place in row.get("near_landmarks") or []:
            point = _point(place.get("latitude"), place.get("longitude"))
            if point and place.get("name") and place["name"] not in shown:
                pin = pins.setdefault(place["name"], {"point": point, "farthest": 0})
                if isinstance(place.get("distance_m"), (int, float)):
                    pin["farthest"] = max(pin["farthest"], place["distance_m"])
    step = policy("search_point")["step_m"]
    return [MapOverlay(f"radius:reference:{index}", "radius", name, pin["point"],
                       {"reference": True, **({"radius_m": math.ceil(pin["farthest"] / step) * step} if pin["farthest"] else {})})
            for index, (name, pin) in enumerate(pins.items(), start=1)]


# The places named, in green, each with its circle; between two places, one circle halfway and a pin for each.
def _named_centres(plan: QueryPlan, properties: dict[str, Any]) -> list[MapOverlay]:
    pins = [(centre["name"], _point(centre.get("latitude"), centre.get("longitude"))) for centre in plan.centres]
    pins = [(name, point) for name, point in pins if point]
    if plan.joined == "between":
        middle = _point(plan.parameters.get("latitude"), plan.parameters.get("longitude"))
        label = response("search_point.between_label", places=" and ".join(name for name, _ in pins))
        halfway = [MapOverlay("radius:between", "radius", label, middle, properties)] if middle else []
        return halfway + _place_circles([(name, point, {}) for name, point in pins])
    if len(pins) == 1:
        return [MapOverlay("radius:place", "radius", pins[0][0], pins[0][1], properties)]
    return _place_circles([(name, point, properties) for name, point in pins])


# A green circle for each named place: (name, point, properties).
def _place_circles(places: list[tuple[str, dict[str, Any] | None, dict[str, Any]]]) -> list[MapOverlay]:
    return [MapOverlay(f"radius:place:{index}", "radius", name, point, properties)
            for index, (name, point, properties) in enumerate(places, start=1) if point]


def _search_centres(plan: QueryPlan, rows: list[dict[str, Any]], timeout_seconds: float | None) -> list[MapOverlay]:
    centre = _search_centre(plan, rows, timeout_seconds)
    return centre if isinstance(centre, list) else [centre] if centre else []


def _search_centre(plan: QueryPlan, rows: list[dict[str, Any]],
                   timeout_seconds: float | None) -> MapOverlay | list[MapOverlay] | None:
    radius = next((plan.parameters[name] for name in RADIUS_PARAMETERS
                   if isinstance(plan.parameters.get(name), (int, float))), None)
    properties = {"radius_m": radius} if radius else {}
    # The shared position is the centre only when the query measures from it, not for "near Starling Mall".
    measured = re.search(r"\$latitude\b", plan.cypher or "")
    point = _point(plan.parameters.get("latitude"), plan.parameters.get("longitude")) if measured else None
    if point and plan.centres:
        return _named_centres(plan, properties)
    if point:
        return MapOverlay("radius:user", "radius", "Your location", point, properties)
    anchors = list(dict.fromkeys(row["anchor_id"] for row in rows if row.get("anchor_id") is not None))
    if len(anchors) == 1:
        found = _query(ANCHOR_POINT, {"id": anchors[0]}, timeout_seconds)
        point = _point(found[0].get("latitude"), found[0].get("longitude")) if found else None
        return MapOverlay("radius:anchor", "radius", found[0].get("name") or "Search centre", point, properties) \
            if point else None
    # A named landmark ("near 1 Utama"): the one the results are near, the same one the dish search keeps to.
    ids = list(dict.fromkeys(row["restaurant_id"] for row in rows if row.get("restaurant_id") is not None))
    near = next(iter(landmarks(plan.intent)), {})
    found = landmark(near, ids, timeout_seconds) if ids else None
    point = _point(found.get("latitude"), found.get("longitude")) if found else None
    # NEAR links reach as far as the kind's counting radius (categories.json).
    reach = (load_vocabulary()["columns"]["nearby_place.kind"]["values"].get(near.get("kind")) or {}).get("radius_m")
    properties = properties or ({"radius_m": reach} if reach and re.search(r":NEAR\b", plan.cypher or "") else {})
    return MapOverlay("radius:landmark", "radius", found["name"], point, properties) if point else None


def safely(build, *args, **kwargs) -> tuple[list[MapOverlay], bool]:
    try:
        return build(*args, **kwargs), False
    except Exception:  # noqa: BLE001
        logger.warning("Map overlays could not be built", exc_info=True)
        return [], True
