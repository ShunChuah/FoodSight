# Every read here is limited to the request's remaining time budget.

import re
from dataclasses import replace
from datetime import date, datetime, time
from itertools import zip_longest
from time import perf_counter
from typing import Any, Callable

from . import opening_hours
from .answer_checks import dish_words, singular_forms, spellings
from ...contracts import QueryPlan
from ..query_generation.cypher_generation import (DEFAULT_RADIUS, check_cypher, ontology_graph_schema,
                                                  relaxed_parameters, translate_cuisines)
from ..shared.config import policy
from ..shared.diagnostics import kg_debug
from ..shared.messages import response
from ..shared.neo4j import CypherExecutionResult, execute_cypher
from .opening_hours import WEEKDAYS, weekday_today, _yesterday, open_now, opens_next
from .presentation import distance_label

# Details for the restaurant_ids a generated query returns (generated queries return ids only).
RESTAURANT_DETAILS = """
UNWIND range(0, size($ids) - 1) AS position
MATCH (r:Restaurant) WHERE r.restaurant_id = $ids[position]
OPTIONAL MATCH (r)-[:LOCATED_IN]->(l:Location)
OPTIONAL MATCH (l)-[:IN_AREA]->(a:Area)
OPTIONAL MATCH (r)-[:HAS_RATING]->(rt:Rating)
OPTIONAL MATCH (r)-[:PRICED_AT]->(p:PriceRange)
OPTIONAL MATCH (r)-[:HAS_PROFILE]->(bp:BusinessProfile)
OPTIONAL MATCH (r)-[:HAS_HOURS]->(h:OperatingHours)
OPTIONAL MATCH (r)-[ns:NEAREST_STATION]->(st:NearbyPlace)
RETURN position, r.restaurant_id AS restaurant_id, r.name AS restaurant_name, r.amenity_type AS venue_type,
       r.brand AS brand,
       r.business_status AS business_status, r.phone AS phone, r.website AS website,
       l.latitude AS latitude, l.longitude AS longitude, l.full_address AS address, a.name AS area,
       rt.rating_score AS average_rating, rt.total_reviews AS review_count,
       p.avg_meal_price AS average_price, p.tier AS price_tier,
       bp.halal_status AS halal_status, bp.restaurant_type AS restaurant_type, bp.target_segment AS good_for,
       bp.ambiance AS ambiance, bp.service_style AS service_style, bp.evidence_level AS evidence_level,
       r.editorial_summary AS summary, st.name AS station, st.station_type AS station_type,
       ns.distance_m AS station_distance_m,
       h {.monday, .tuesday, .wednesday, .thursday, .friday, .saturday, .sunday, .is_24_7} AS hours,
       COLLECT { MATCH (r)-[:SERVES]->(c:Cuisine) RETURN c.name } AS cuisines,
       COLLECT { MATCH (r)-[:HAS_FACILITY]->(f:Facility) RETURN f.name } AS facilities
ORDER BY position
""".strip()


# The detail column holding a node property ("PriceRange", "avg_meal_price" -> "average_price"), read from the query.
def detail_column(label: str, prop: str) -> str | None:
    node = re.search(rf"\((\w+):{label}\)", RESTAURANT_DETAILS)
    column = re.search(rf"\b{node[1]}\.{prop} AS (\w+)", RESTAURANT_DETAILS) if node else None
    return column[1] if column else None


OPENING_HOURS = ("MATCH (r:Restaurant)-[:HAS_HOURS]->(h:OperatingHours) WHERE r.restaurant_id IN $ids "
                 "RETURN r.restaurant_id AS restaurant_id, "
                 "h {.monday, .tuesday, .wednesday, .thursday, .friday, .saturday, .sunday, .is_24_7} AS hours")

DETAIL_COLUMNS = {
    "position", "restaurant_id", "restaurant_name", "venue_type", "brand", "business_status", "latitude", "longitude", "area",
    "average_rating", "review_count", "average_price", "price_tier", "halal_status", "restaurant_type", "good_for",
    "ambiance", "service_style", "hours", "cuisines", "facilities", "hours_today", "currency", "anchor_id",
    "phone", "website", "address", "open_now", "opens_at", "weekly_hours", "summary", "nearest_station",
    "profile_is_a_guess", "evidence_level", "fit_tier",
}


def _relax(plan: QueryPlan, deadline: float | None,
           found: int = 0) -> tuple[QueryPlan, CypherExecutionResult, int | None] | None:
    settings = policy("alternatives")
    stop = perf_counter() + settings["time_budget_seconds"]
    if deadline is not None:
        stop = min(stop, deadline - ANSWER_SECONDS)
    for parameters, radius in relaxed_parameters(plan.parameters):
        if perf_counter() >= stop:
            break
        looser = replace(plan, parameters=parameters, result_limit=min(plan.result_limit, settings["result_limit"]))
        execution = run_around(looser, looser.cypher, parameters, lambda: max(0.5, stop - perf_counter()), "relaxed")
        kg_debug("Cypher relaxed", {"parameters": parameters, "rows": len(execution.records)})
        if execution.status == "success" and len(execution.records) > found:
            return looser, execution, radius
    return None


DISH_PLACES = """
MATCH (r:Restaurant {counted_as_open: true})
OPTIONAL MATCH (r)-[:LOCATED_IN]->(l:Location)
OPTIONAL MATCH (l)-[:IN_AREA]->(a:Area)
OPTIONAL MATCH (r)-[:HAS_PROFILE]->(bp:BusinessProfile)
OPTIONAL MATCH (r)-[:PRICED_AT]->(p:PriceRange)
OPTIONAL MATCH (r)-[:HAS_RATING]->(rt:Rating)
WITH r, a, bp, p, rt,
     r.name =~ $mention OR coalesce(r.editorial_summary, '') =~ $mention AS named,
     CASE WHEN $radius IS NULL OR l IS NULL THEN null
          ELSE point.distance(point({latitude: l.latitude, longitude: l.longitude}),
                              point({latitude: $latitude, longitude: $longitude})) END AS distance_m
WHERE ($area IS NULL OR a.name =~ $area)
  AND ($radius IS NULL OR distance_m <= $radius)
WITH r, bp, p, rt, named, distance_m,
     COUNT { MATCH (r)-[:HAS_REVIEW]->(rv:Review)
             WHERE any(word IN $words WHERE toLower(rv.text) CONTAINS word) AND rv.text =~ $mention } AS mentions
WHERE named OR mentions >= $min_mentions
   OR ($cuisine IS NOT NULL AND EXISTS { MATCH (r)-[:SERVES]->(:Cuisine {name: $cuisine}) }
       AND NOT coalesce(bp.restaurant_type, '') IN $not_meals)
WITH DISTINCT r, named, mentions, p, rt, distance_m
RETURN r.restaurant_id AS restaurant_id, round(distance_m) AS distance_m, mentions AS reviews_mentioning_dish,
       named AS dish_named
ORDER BY CASE WHEN $nearest THEN named OR mentions >= $min_mentions ELSE named END DESC,
         CASE WHEN $nearest THEN distance_m END,
         mentions >= $min_mentions DESC, CASE WHEN $budget THEN coalesce(p.avg_meal_price, 1000) ELSE 0 END,
         coalesce(rt.rating_score, 0) DESC, coalesce(rt.total_reviews, 0) DESC
LIMIT $limit
""".strip()


def dish_mention(dish: str) -> str:
    return r"(?is).*\b" + dish_words(dish) + r"\b.*"


def _longest_words(dish: str) -> list[str]:
    return list(dict.fromkeys(singular_forms(max(re.split(r"[\s-]+", spelling.lower()), key=len))[-1]
                              for spelling in spellings(dish)))


def _dish_places(dish: str, cuisine: str | None, area: str | None, budget: bool, limit: int,
                 deadline: float | None, near: tuple[float, float, float] | None = None,
                 nearest: bool = False) -> list[dict[str, Any]]:
    latitude, longitude, radius = near or (None, None, None)
    meals = policy("meals")
    found = execute_cypher(DISH_PLACES, {"cuisine": cuisine, "area": area, "budget": budget, "nearest": nearest,
                                         "limit": limit, "not_meals": [*meals["not_meals"], *meals["only_if_needed"]],
                                         "mention": dish_mention(dish), "words": _longest_words(dish),
                                         "min_mentions": policy("dishes")["min_review_mentions"],
                                         "latitude": latitude,
                                         "longitude": longitude, "radius": radius},
                           timeout_seconds=_query_time(deadline), purpose="dish places")
    return found.records if found.status == "success" else []


# The area values a query filters by: (parameter, value, how it is compared: pattern, contains or equals).
def _area_parameters(plan: QueryPlan) -> list[tuple[str, str, str]]:
    found = []
    for variable in set(re.findall(r"\(\s*([A-Za-z_]\w*)\s*:\s*Area\b", plan.cypher)):
        v = re.escape(variable)
        pattern = re.search(rf"\b{v}\.name\s*=~\s*\$(\w+)", plan.cypher)
        text = re.search(rf"toLower\(\s*{v}\.name\s*\)\s*(CONTAINS|=|STARTS\s+WITH)\s*toLower\(\s*\$(\w+)\s*\)"
                         rf"|\b{v}\.name\s*(=|CONTAINS)\s*\$(\w+)", plan.cypher, flags=re.IGNORECASE)
        inline = re.search(rf"\(\s*{v}\s*:\s*Area\s*\{{\s*name\s*:\s*\$(\w+)\s*\}}", plan.cypher)
        if pattern:
            found.append((pattern.group(1), "pattern"))
        elif inline:
            found.append((inline.group(1), "equals"))
        elif text:
            operator = (text.group(1) or text.group(3)).upper()
            found.append((text.group(2) or text.group(4), "equals" if operator == "=" else "contains"))
    return [(name, plan.parameters[name], how) for name, how in found if isinstance(plan.parameters.get(name), str)]


NAMED_PLACE = """
MATCH (r:Restaurant {counted_as_open: true})
OPTIONAL MATCH (r)-[:LOCATED_IN]->(:Location)-[:IN_AREA]->(a:Area)
WITH r, replace(replace(replace(toLower(r.name + ' ' + coalesce(a.name, '')), "'", ''), '’', ''), ' ', '') AS label
WHERE all(word IN $words WHERE label CONTAINS word)
OPTIONAL MATCH (r)-[:HAS_RATING]->(rt:Rating)
RETURN r.restaurant_id AS restaurant_id
ORDER BY coalesce(rt.total_reviews, 0) DESC
LIMIT 1
""".strip()


# The open restaurant a name means (its most-reviewed branch), compared without spaces or apostrophes.
def _named_place_id(words: list[str], deadline: float | None) -> Any:
    compact = [word.lower().replace("'", "").replace("’", "").replace(" ", "") for word in words]
    found = execute_cypher(NAMED_PLACE, {"words": compact}, timeout_seconds=_query_time(deadline), purpose="named place")
    return found.records[0]["restaurant_id"] if found.status == "success" and found.records else None


BRANCHES = """
MATCH (r:Restaurant {counted_as_open: true})
WITH r, replace(replace(replace(toLower(r.name), "'", ''), '’', ''), ' ', '') AS label
WHERE all(word IN $words WHERE label CONTAINS word)
OPTIONAL MATCH (r)-[:LOCATED_IN]->(l:Location)-[:IN_AREA]->(a:Area)
OPTIONAL MATCH (r)-[:HAS_RATING]->(rt:Rating)
RETURN r.restaurant_id AS restaurant_id, coalesce(r.brand, r.name) AS brand, a.name AS area,
       l.latitude AS latitude, l.longitude AS longitude
ORDER BY coalesce(rt.total_reviews, 0) DESC
""".strip()
AREA_CENTRE = """
MATCH (:Restaurant)-[:LOCATED_IN]->(l:Location)-[:IN_AREA]->(a:Area)
WHERE replace(toLower(a.name), ' ', '') CONTAINS $value
RETURN avg(l.latitude) AS latitude, avg(l.longitude) AS longitude
""".strip()


def branches(words: list[str], deadline: float | None) -> list[dict[str, Any]]:
    compact = [word.lower().replace("'", "").replace("’", "").replace(" ", "") for word in words]
    if not compact:
        return []
    found = execute_cypher(BRANCHES, {"words": compact}, timeout_seconds=_query_time(deadline), purpose="branches")
    return [row for row in found.records if row.get("restaurant_id") is not None] if found.status == "success" else []


def area_centre(name: str, deadline: float | None) -> tuple[float, float] | None:
    value = re.sub(r"\s+", "", str(name or "").casefold())
    found = execute_cypher(AREA_CENTRE, {"value": value}, timeout_seconds=_query_time(deadline), purpose="area centre")
    row = found.records[0] if found.status == "success" and found.records else {}
    return (row["latitude"], row["longitude"]) if isinstance(row.get("latitude"), (int, float)) else None


# Whether the query finds anything once its area filter is lifted; None when that cannot be tried.
USER_RADIUS = re.compile(r"\bdistance_m\s*<=?\s*\$(\w+)")


# (the user's distance, the first wider one that finds places)
def wider_radius(plan: QueryPlan, deadline: float | None) -> tuple[int, int] | None:
    found = USER_RADIUS.search(plan.cypher)
    name = found[1] if found else None
    current = plan.parameters.get(name) if name else None
    if name == DEFAULT_RADIUS or not isinstance(current, (int, float)) or isinstance(current, bool):
        return None
    for step in policy("near_misses")["wider_radius_meters"]:
        if step <= current:
            continue
        execution = run_around(plan, plan.cypher, {**plan.parameters, name: step}, lambda: _query_time(deadline),
                               "wider radius")
        if execution.status != "success":
            return None
        if execution.records:
            return current, step
    return None


def _matches_anywhere(plan: QueryPlan, deadline: float | None) -> bool | None:
    areas = _area_parameters(plan)
    if not areas or any(how == "equals" for _, _, how in areas):
        return None
    parameters = {**plan.parameters, **{name: "(?i).*" if how == "pattern" else "" for name, _, how in areas}}
    execution = execute_cypher(*translate_cuisines(plan.cypher, parameters), timeout_seconds=_query_time(deadline),
                               purpose="search anywhere")
    return bool(execution.records) if execution.status == "success" else None


NAMED_AREAS = """
MATCH (r:Restaurant)-[:LOCATED_IN]->(l:Location)-[:IN_AREA]->(a:Area)
WHERE CASE WHEN $pattern THEN a.name =~ $value ELSE toLower(a.name) CONTAINS toLower($value) END
RETURN collect(DISTINCT a.name) AS areas, avg(l.latitude) AS latitude, avg(l.longitude) AS longitude
""".strip()
NEAREST_OUTSIDE = """
MATCH (r:Restaurant)-[:LOCATED_IN]->(l:Location)-[:IN_AREA]->(a:Area)
WHERE r.restaurant_id IN $ids AND NOT a.name IN $areas
RETURN DISTINCT r.restaurant_id AS restaurant_id,
       point.distance(point({latitude: l.latitude, longitude: l.longitude}),
                      point({latitude: $latitude, longitude: $longitude})) AS distance_m
ORDER BY distance_m
LIMIT $limit
""".strip()


# No match in the named area: the nearest matches outside it, measured from its centre.
def nearest_outside(plan: QueryPlan, deadline: float | None) -> tuple[list[dict[str, Any]], list[str]]:
    areas = _area_parameters(plan)
    if len(areas) != 1 or areas[0][2] == "equals":
        return [], []
    name, value, how = areas[0]
    named = execute_cypher(NAMED_AREAS, {"value": value, "pattern": how == "pattern"},
                           timeout_seconds=_query_time(deadline), purpose="named area")
    if named.status != "success" or not named.records or named.records[0].get("latitude") is None:
        return [], []
    centre = named.records[0]
    cypher = re.sub(r"\bLIMIT\s+\d+\b", f"LIMIT {policy('market_study')['max_competitors']}", plan.cypher,
                    flags=re.IGNORECASE)
    anywhere = execute_cypher(*translate_cuisines(cypher, {**plan.parameters, name: "(?i).*" if how == "pattern" else ""}),
                              timeout_seconds=_query_time(deadline), purpose="search anywhere")
    ids = [row["restaurant_id"] for row in anywhere.records if row.get("restaurant_id") is not None] \
        if anywhere.status == "success" else []
    if not ids:
        return [], centre["areas"]
    nearest = execute_cypher(NEAREST_OUTSIDE, {"ids": ids, "areas": centre["areas"], "latitude": centre["latitude"],
                                               "longitude": centre["longitude"],
                                               "limit": policy("market_mix")["table_rows"]},
                             timeout_seconds=_query_time(deadline), purpose="nearest outside")
    if nearest.status != "success" or not nearest.records:
        return [], centre["areas"]
    distance = {row["restaurant_id"]: row["distance_m"] for row in nearest.records}
    places = _with_restaurant_details([dict(row) for row in nearest.records], deadline)
    return [{**place, "distance_m": distance.get(place.get("restaurant_id"))} for place in places], centre["areas"]


def _run(plan: QueryPlan, deadline: float | None, more_candidates: bool = False,
         pool: int | None = None) -> CypherExecutionResult:
    # Re-checked so a retried query never runs unchecked.
    if check_cypher(plan.cypher, plan.parameters):
        return CypherExecutionResult([], "invalid", response("errors.validation"))
    cypher = plan.cypher
    if more_candidates:
        maximum = pool or policy("results")["maximum_limit"]
        cypher = re.sub(r"\bLIMIT\s+\d+\b", f"LIMIT {maximum}", cypher, flags=re.IGNORECASE)
    return run_around(plan, cypher, plan.parameters, lambda: _query_time(deadline), "search")


# A query written around one position, run around each place the user named and joined: places near any of them
# (each once, nearest first), near all of them, or each place's own rows for a comparison. "Between" is one run.
def run_around(plan: QueryPlan, cypher: str, parameters: dict[str, Any], timeout: Callable[[], float | None],
               purpose: str) -> CypherExecutionResult:
    if len(plan.centres) < 2 or plan.joined == "between":
        return _not_a_centre(plan, execute_cypher(*translate_cuisines(cypher, parameters), timeout_seconds=timeout(),
                                                  purpose=purpose))
    runs = []
    for centre in plan.centres:
        around = {**parameters, "latitude": centre["latitude"], "longitude": centre["longitude"]}
        execution = execute_cypher(*translate_cuisines(cypher, around), timeout_seconds=timeout(), purpose=purpose)
        if execution.status != "success":
            return execution
        runs.append((centre["name"], execution.records))
    return _not_a_centre(plan, CypherExecutionResult(joined_rows(runs, plan.joined, BY_DISTANCE.search(cypher) is not None),
                                                     "success"))


# A restaurant the search is around ("cafes near Village Park") is not one of its results.
def _not_a_centre(plan: QueryPlan, execution: CypherExecutionResult) -> CypherExecutionResult:
    ids = {centre["restaurant_id"] for centre in plan.centres if centre.get("restaurant_id") is not None}
    if not ids or execution.status != "success":
        return execution
    return replace(execution, records=[row for row in execution.records if row.get("restaurant_id") not in ids])


BY_DISTANCE = re.compile(r"\bORDER\s+BY\s+(?:\w+\.)?distance_m\b(?!\s+DESC)", re.IGNORECASE)


def joined_rows(runs: list[tuple[str, list[dict[str, Any]]]], joined: str, by_distance: bool) -> list[dict[str, Any]]:
    if any(row.get("restaurant_id") is None for _, rows in runs for row in rows):
        return [{**row, "near_place": name} for name, rows in runs for row in rows]
    merged: dict[Any, dict[str, Any]] = {}
    for position in range(max((len(rows) for _, rows in runs), default=0)):
        for name, rows in runs:
            if position >= len(rows):
                continue
            row = rows[position]
            entry = merged.setdefault(row["restaurant_id"], {**row, "near_places": [], "distances_m": {}})
            entry["near_places"].append(name)
            if isinstance(row.get("distance_m"), (int, float)):
                entry["distances_m"][name] = row["distance_m"]
    rows = [row for row in merged.values() if joined != "all" or len(row["near_places"]) == len(runs)]
    for row in rows:
        distances = row.pop("distances_m")
        if distances:
            row["near_places"] = sorted(row["near_places"], key=lambda name: distances.get(name, float("inf")))
            row["distance_m"] = (max if joined == "all" else min)(distances.values())
            row["distances_m"] = {name: distances[name] for name in row["near_places"] if name in distances}
    far = float("inf")
    return sorted(rows, key=lambda row: row["distance_m"] if isinstance(row.get("distance_m"), (int, float)) else far) \
        if by_distance and joined != "compare" else rows


NEAREST_OF_KINDS = """
MATCH (r:Restaurant)-[n:{links}]->(np:NearbyPlace)
WHERE r.restaurant_id IN $ids AND np.kind IN $kinds
WITH r, np, n ORDER BY n.distance_m
WITH r.restaurant_id AS restaurant_id, np.kind AS kind,
     collect({{name: np.name, latitude: np.latitude, longitude: np.longitude, distance_m: n.distance_m}})[0] AS nearest
RETURN restaurant_id, kind, nearest.name AS name, nearest.latitude AS latitude, nearest.longitude AS longitude,
       nearest.distance_m AS distance_m
""".strip()


# "Near a mall" or "an MRT station": each result's nearest one by every link the schema gives a restaurant to a
# NearbyPlace, whatever columns the generated query returned. near_landmarks keeps their pins for the map.
def with_nearest_landmarks(rows: list[dict[str, Any]], kinds: list[str], deadline: float | None) -> list[dict[str, Any]]:
    ids = [row["restaurant_id"] for row in rows if row.get("restaurant_id") is not None]
    if not kinds or not ids:
        return rows
    links = "|".join(sorted({item.type for item in ontology_graph_schema().relationships
                             if (item.source, item.target) == ("Restaurant", "NearbyPlace")}))
    found = execute_cypher(NEAREST_OF_KINDS.format(links=links), {"ids": ids, "kinds": kinds},
                           timeout_seconds=_query_time(deadline), purpose="nearest landmarks")
    nearest: dict[Any, dict[str, Any]] = {}
    for row in found.records if found.status == "success" else []:
        label = distance_label(row.get("distance_m"))
        facts = nearest.setdefault(row["restaurant_id"], {"near_landmarks": []})
        facts[f"nearest_{row['kind']}"] = f"{row['name']}, {label}" if label else row["name"]
        facts["near_landmarks"].append({key: row.get(key) for key in ("name", "kind", "latitude", "longitude",
                                                                      "distance_m")})
    # A fact the row already states (its nearest station, with the line) is kept as it is.
    return [{**{key: value for key, value in nearest.get(row.get("restaurant_id"), {}).items() if not row.get(key)},
             **row} for row in rows]


# A comparison shows each place's picks in turn, keeping their order within each place.
def each_place_in_turn(rows: list[dict[str, Any]], plan: QueryPlan) -> list[dict[str, Any]]:
    if plan.joined != "compare" or len(plan.centres) < 2:
        return rows
    sides: dict[str, list] = {centre["name"]: [] for centre in plan.centres}
    rest = []
    for row in rows:
        side = next((name for name in row.get("near_places") or [] if name in sides), None)
        (sides[side] if side else rest).append(row)
    return [row for turn in zip_longest(*sides.values()) for row in turn if row is not None] + rest


ANSWER_SECONDS = 3.0


def _query_time(deadline: float | None) -> float | None:
    return max(0.5, deadline - perf_counter() - ANSWER_SECONDS) if deadline is not None else None


REVIEWED_PLACE = """
MATCH (r:Restaurant {counted_as_open: true}) WHERE r.name = $name
OPTIONAL MATCH (r)-[:LOCATED_IN]->(:Location)-[:IN_AREA]->(a:Area)
OPTIONAL MATCH (r)-[:HAS_RATING]->(rt:Rating)
OPTIONAL MATCH (r)-[:PRICED_AT]->(p:PriceRange)
RETURN r.name AS restaurant_name, a.name AS area, rt.rating_score AS average_rating, rt.total_reviews AS review_count,
       p.avg_meal_price AS average_price
LIMIT 2
""".strip()


# The one place whose reviews these are, for the answer's header; None for several places or a chain's branches.
def reviewed_place(rows: list[dict[str, Any]], deadline: float | None) -> dict[str, Any] | None:
    names = {str(row.get("restaurant") or row.get("restaurant_name") or "") for row in rows} - {""}
    if len(names) != 1:
        return None
    found = execute_cypher(REVIEWED_PLACE, {"name": next(iter(names))}, timeout_seconds=_query_time(deadline),
                           purpose="reviewed place")
    return dict(found.records[0]) if found.status == "success" and len(found.records) == 1 else None


COUNT_RETURN = re.compile(r"\bRETURN\s+count\s*\(\s*(?:DISTINCT\s+)?(\w+)\s*\)\s+AS\s+(\w+)\s*(?:LIMIT\s+\d+\s*)?;?\s*$",
                          re.IGNORECASE)


# A count also reads the places it counted, most reviewed first, for the map and cards.
def with_counted_places(rows: list[dict[str, Any]], plan: QueryPlan, deadline: float | None) -> list[dict[str, Any]]:
    match = COUNT_RETURN.search(plan.cypher)
    if len(rows) != 1 or not match or not re.search(rf"\(\s*{match[1]}\s*:Restaurant\b", plan.cypher):
        return rows
    name = match[1]
    cypher = (plan.cypher[:match.start()] + f"WITH DISTINCT {name}\n"
              f"OPTIONAL MATCH ({name})-[:HAS_RATING]->(counted_rating:Rating)\n"
              f"RETURN {name}.restaurant_id AS restaurant_id\n"
              "ORDER BY coalesce(counted_rating.total_reviews, 0) DESC\nLIMIT $counted_places")
    found = execute_cypher(cypher, {**plan.parameters, "counted_places": policy("market_mix")["map_places"]},
                           timeout_seconds=_query_time(deadline), purpose="counted places")
    if found.status != "success" or not found.records:
        return rows
    places = _with_restaurant_details([dict(row) for row in found.records], deadline)
    return [{**rows[0], "counted_places": places}] if places and places[0].get("restaurant_name") else rows


NAME_RETURN = re.compile(r"\b(\w+)\.name\s+AS\s+(\w+)", re.IGNORECASE)


# Reviews found by name: rerun for place ids, for the map and cards.
def with_reviewed_places(rows: list[dict[str, Any]], plan: QueryPlan, deadline: float | None
                         ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    returned = plan.cypher.upper().rfind("RETURN")
    named = NAME_RETURN.search(plan.cypher[returned:]) if returned >= 0 else None
    if not rows or not named or any(row.get("restaurant_id") is not None for row in rows) \
            or not any("review" in row for row in rows) \
            or not re.search(rf"\(\s*{named[1]}\s*:Restaurant\b", plan.cypher):
        return rows, []
    variable, column = named[1], named[2]
    cypher = (plan.cypher[:returned] + f"RETURN DISTINCT {variable}.restaurant_id AS restaurant_id, "
              f"{variable}.name AS restaurant_name")
    found = execute_cypher(cypher, plan.parameters, timeout_seconds=_query_time(deadline), purpose="reviewed places")
    if found.status != "success":
        return rows, []
    wanted = {row.get(column) for row in rows}
    ids = {}
    for row in found.records:
        if row.get("restaurant_name") in wanted:
            ids.setdefault(row["restaurant_name"], row["restaurant_id"])
    places = _with_restaurant_details([{"restaurant_id": place} for place in ids.values()], deadline)
    return [{**row, "restaurant_id": ids.get(row.get(column))} for row in rows], places


def _with_restaurant_details(rows: list[dict[str, Any]], deadline: float | None) -> list[dict[str, Any]]:
    groups: dict[Any, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("restaurant_id") is not None:
            groups.setdefault(row["restaurant_id"], []).append(row)
    if not groups:
        return []
    first = {}
    for restaurant_id, group in groups.items():
        row = dict(group[0])
        for key in row:
            values = [item.get(key) for item in group]
            if len(group) > 1 and key not in DETAIL_COLUMNS and any(value != values[0] for value in values):
                row[key] = values
        first[restaurant_id] = row
    details = execute_cypher(RESTAURANT_DETAILS, {"ids": list(first)}, timeout_seconds=_query_time(deadline),
                             purpose="restaurant details")
    if details.status != "success":
        kg_debug("Restaurant details unavailable", details.message)
        return rows
    found = {row["restaurant_id"]: {key: _plain(value) for key, value in row.items()} for row in details.records}
    today = weekday_today()
    merged = []
    for restaurant_id, row in first.items():
        detail = found.get(restaurant_id)
        if not detail:
            continue
        hours = detail.pop("hours", None) or {}
        detail.pop("position", None)
        for key in ("good_for", "ambiance", "service_style"):
            detail[key] = _readable(detail.get(key))
        # Kept for ranking; hidden from the answer.
        detail["profile_is_a_guess"] = detail.get("evidence_level") == "low" or None
        station, kind, metres = (detail.pop(key, None) for key in ("station", "station_type", "station_distance_m"))
        detail["nearest_station"] = (f"{station}" + (f" ({kind})" if kind and kind != "Other" else "")
                                     + (f", {distance_label(metres)}" if distance_label(metres) else "")
                                     if station else None)
        detail["hours_today"], detail["weekly_hours"] = _day_hours(hours, today)
        now = opening_hours.now_local()
        detail["open_now"] = open_now(detail["hours_today"], now, _yesterday(detail["weekly_hours"], now))
        detail["opens_at"] = opens_next(detail["weekly_hours"], now) if detail["open_now"] is False else None
        detail["currency"] = "MYR"
        merged.append({**{k: v for k, v in row.items() if k not in DETAIL_COLUMNS}, **detail})
    return merged


def _day_hours(hours: dict[str, Any], today: str) -> tuple[Any, dict[str, Any] | None]:
    if hours.get("is_24_7"):
        return "open 24 hours", None
    return hours.get(today), {day: hours[day] for day in WEEKDAYS if hours.get(day)}


def open_at(ids: list[Any], moment: datetime, timeout_seconds: float | None) -> list[Any] | None:
    found = execute_cypher(OPENING_HOURS, {"ids": list(ids)}, timeout_seconds=timeout_seconds, purpose="opening hours")
    if found.status != "success":
        return None
    day, kept = WEEKDAYS[moment.weekday()], []
    for row in found.records:
        hours_then, weekly = _day_hours(row.get("hours") or {}, day)
        if open_now(hours_then, moment, _yesterday(weekly, moment)) is True:
            kept.append(row["restaurant_id"])
    return kept


def _readable(value: Any) -> Any:
    if isinstance(value, list):
        return ", ".join(str(item).replace("_", " ") for item in value) or None
    return value.replace("_", " ") if isinstance(value, str) else value


def _plain(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if hasattr(value, "iso_format"):
        return value.iso_format()
    if hasattr(value, "items") and hasattr(value, "labels"):
        return {key: _plain(item) for key, item in value.items()}
    if hasattr(value, "x") and hasattr(value, "y"):
        return {"longitude": value.x, "latitude": value.y}
    return str(value)
