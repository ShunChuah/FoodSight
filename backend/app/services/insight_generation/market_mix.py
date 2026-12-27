# An area's mix of places, missing concepts and competitor prices; the app computes, the model explains.

import math
import re
from collections import Counter
from functools import lru_cache
from statistics import mean, median, quantiles
from typing import Any

from ..query_generation.coverage import area_parts
from ..query_generation.cypher_generation import AREA_FIGURES, MIX_COLUMNS, RECOMMENDATION, load_vocabulary
from ..shared.config import policy
from ..shared.graph_facts import area_density, area_sizes, rating_range
from ..shared.messages import response, wording
from ..shared.neo4j import execute_cypher
from .answer_text import area_label
from .market_study import named_areas, settings as study_settings


PLACES = """
MATCH (r:Restaurant {counted_as_open: true})-[:LOCATED_IN]->(l:Location)-[:IN_AREA]->(a:Area)
OPTIONAL MATCH (r)-[:HAS_PROFILE]->(bp:BusinessProfile)
OPTIONAL MATCH (r)-[:HAS_RATING]->(rt:Rating)
OPTIONAL MATCH (r)-[:PRICED_AT]->(p:PriceRange)
OPTIONAL MATCH (r)-[:HAS_HOURS]->(h:OperatingHours)
RETURN r.restaurant_id AS restaurant_id, r.name AS restaurant_name, a.name AS area_name,
       l.latitude AS latitude, l.longitude AS longitude, bp.restaurant_type AS kind,
       COLLECT { MATCH (r)-[:SERVES]->(c:Cuisine) RETURN c.name } AS cuisines,
       COLLECT { MATCH (r)-[:HAS_FACILITY]->(f:Facility) RETURN f.name } AS facility,
       rt.rating_score AS average_rating, rt.total_reviews AS review_count, p.avg_meal_price AS average_price,
       p.tier AS price_tier, bp.business_style AS business_style, bp.halal_status AS halal,
       bp.target_segment AS target_segment, bp.service_style AS service_style, bp.ambiance AS ambiance,
       CASE WHEN h.is_24_7 THEN true
            WHEN h IS NULL OR all(day IN [h.monday, h.tuesday, h.wednesday, h.thursday, h.friday, h.saturday,
                                          h.sunday] WHERE day IS NULL) THEN null
            ELSE false END AS open_24_hours
""".strip()
# Columns that hold several values per place, so their shares can add up to more than 100%.
MANY_VALUES = ("cuisine", "target_segment", "ambiance", "facility")
# Distinct nearby places of each kind around each area's restaurants (NEAR is drawn within 500 m or 1 km).
NEARBY_BY_AREA = """
MATCH (r:Restaurant {counted_as_open: true})-[:LOCATED_IN]->(:Location)-[:IN_AREA]->(a:Area)
MATCH (r)-[:NEAR]->(np:NearbyPlace)
WHERE $kinds = [] OR np.kind IN $kinds
RETURN a.name AS area_name, np.kind AS kind, count(DISTINCT np) AS places
""".strip()
AREA_RESIDENTS = "MATCH (a:Area) WHERE a.residents IS NOT NULL RETURN a.name AS area_name, a.residents AS residents"
NOT_KNOWN = "Not known"
TYPE_NAMES = {"bar_pub": "Bar or pub", "drinks_shop": "Drinks shop", "dessert_shop": "Dessert shop",
              "casual_restaurant": "Casual restaurant", None: "Not classified"}


@lru_cache(maxsize=1)
def settings() -> dict:
    values = policy("market_mix")
    if set(values["weights"]) - {"gap", "demand", "room"}:
        raise ValueError("market_mix weights may only be gap, demand and room")
    return values


def type_name(kind: Any) -> str:
    return TYPE_NAMES.get(kind) or str(kind).replace("_", " ").capitalize()


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _share(part: int, whole: int) -> float | None:
    return round(100 * part / whole, 1) if whole else None


# "Under RM20 per person." becomes "Budget (under RM20)", from the tier definitions the graph's tiers follow.
@lru_cache(maxsize=1)
def tier_names() -> dict[str, str]:
    values = load_vocabulary()["columns"]["price_range.tier"]["values"]
    return {tier: f"{tier.replace('mid', 'mid-range').capitalize()} "
                  f"({detail['definition'].removesuffix(' per person.').replace('Under', 'under')})"
            for tier, detail in values.items()}


def _hours_names() -> dict[str, str]:
    return wording("analyst")["hours_groups"]


def _label(value: Any) -> str:
    if value in (None, "", "unknown"):
        return NOT_KNOWN
    return str(value).replace("_", " ").capitalize()


def _values(place: dict[str, Any], by: str) -> list[str]:
    if by == "cuisine":
        return [NOT_KNOWN if _label(str(name).casefold()) == NOT_KNOWN else name
                for name in place.get("cuisines") or []] or [NOT_KNOWN]
    if by == "facility":
        # A place with no facility listed at all is not known, never "has none".
        return list(place.get("facility") or []) or [NOT_KNOWN]
    if by == "type":
        return [type_name(place.get("kind"))]
    if by == "price_tier":
        return [tier_names().get(place.get("price_tier"), NOT_KNOWN)]
    if by == "hours":
        # No opening times recorded is not known, never "not open 24 hours".
        flag = place.get("open_24_hours")
        return [NOT_KNOWN if flag is None else _hours_names()[str(bool(flag)).lower()]]
    value = place.get(by)
    return [_label(item) for item in value] if isinstance(value, list) else [_label(value)]


# Places whose value for this column is recorded. Comparisons with PJ divide by these, so an area whose listings are
# patchier (more "Not known") never reads as having fewer halal places, or fewer of any cuisine.
def _known(places: list[dict[str, Any]], by: str) -> int:
    return sum(any(value != NOT_KNOWN for value in _values(place, by)) for place in places)


def _groups(places: list[dict[str, Any]], by: str) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for place in places:
        for name in dict.fromkeys(_values(place, by)):
            groups.setdefault(name, []).append(place)
    return groups


# Places of a category (e.g. cafe) that serve any of the cuisines.
def in_category(places: list[dict[str, Any]], category: str | None,
                cuisines: list[str] | None = None) -> list[dict[str, Any]]:
    types = (RECOMMENDATION["categories"].get(category) or {}).get("types") if category else None
    places = [place for place in places if place.get("kind") in types] if types else places
    wanted = {_same(name) for name in cuisines or []}
    return [place for place in places if wanted & {_same(name) for name in place.get("cuisines") or []}] \
        if wanted else places


# Places serving every cuisine family named ("Korean BBQ" = Korean and Hot Pot & BBQ); None if none named.
def concept_ids(cuisines: list[str] | None, timeout_seconds: float | None = None) -> set[Any] | None:
    families: dict[str, set[str]] = {}
    for name in cuisines or []:
        families.setdefault(_same(str(name).partition(" (")[0]), set()).add(_same(name))
    if not families:
        return None
    found = execute_cypher(PLACES, {}, timeout_seconds=timeout_seconds, purpose="concept places")
    if found.status != "success":
        return None
    return {place["restaurant_id"] for place in found.records
            if all(family & {_same(name) for name in place.get("cuisines") or []} for family in families.values())}


def _median_reviews(places: list[dict[str, Any]]) -> int | None:
    counts = [place["review_count"] for place in places if isinstance(place.get("review_count"), int)]
    return round(median(counts)) if counts else None


# A group's own figures; the rating only from places with enough reviews to trust it.
def _figures(places: list[dict[str, Any]]) -> dict[str, Any]:
    minimum = settings()["rated_minimum_reviews"]
    rated = [place["average_rating"] for place in places if _number(place.get("average_rating")) is not None
             and (place.get("review_count") or 0) >= minimum]
    prices = [place["average_price"] for place in places if _number(place.get("average_price")) is not None]
    return {"average_rating": round(sum(rated) / len(rated), 1) if rated else None, "rated_places": len(rated),
            "median_reviews": _median_reviews(places),
            "average_price": round(sum(prices) / len(prices), 1) if prices else None, "priced_places": len(prices)}


def _exact_figure(places: list[dict[str, Any]], ranked_by: str) -> tuple[float, int]:
    minimum = settings()["rated_minimum_reviews"]
    values = [_number(place.get("average_price")) for place in places] if ranked_by != "highest_rating" else \
        [_number(place.get("average_rating")) for place in places if (place.get("review_count") or 0) >= minimum]
    known = [value for value in values if value is not None]
    return (sum(known) / len(known), len(known)) if known else (0.0, 0)


# Most to least common.
COMPARED = ("much more common than in PJ overall", "more common than in PJ overall", "about the same as PJ overall",
            "less common than in PJ overall", "much less common than in PJ overall", "none here yet")


def _compared(share: float | None, pj_share: float | None, places: int, known: int) -> str | None:
    if share is None or not pj_share:
        return None
    if not places:
        return COMPARED[5]
    ratio, values = share / pj_share, settings()
    # Less than min_place_gap places from what PJ's share would give here is noise, not a difference.
    if abs(places - pj_share / 100 * known) < values["min_place_gap"]:
        return COMPARED[2]
    if ratio >= values["crowded_ratio"]:
        return COMPARED[0]
    if ratio >= values["more_ratio"]:
        return COMPARED[1]
    if ratio <= values["under_ratio"]:
        return COMPARED[4]
    if ratio <= 1 / values["more_ratio"]:
        return COMPARED[3]
    return COMPARED[2]


# Crowded: well above PJ's share by ratio or by percentage points. Fewer uses _compared, so noise reads as in line.
def _signal(share: float, pj_share: float, places: int, known: int) -> str:
    values = settings()
    if not places:
        return response("analyst.signal_none_here")
    ratio = share / pj_share
    if (ratio >= values["crowded_ratio"] and places >= values["crowded_min_places"]) or \
            (ratio >= values["more_ratio"] and share - pj_share >= values["crowded_points"]):
        return response("analyst.signal_crowded")
    compared = _compared(share, pj_share, places, known)
    return response("analyst.signal_far_fewer" if compared == COMPARED[4] else
                    "analyst.signal_fewer" if compared == COMPARED[3] else "analyst.signal_in_line")


# The most-reviewed places, one per name: a chain's busiest branch stands for it.
def _most_reviewed(places: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    named = {}
    for place in sorted(places, key=lambda place: -(place.get("review_count") or 0)):
        if place.get("restaurant_name"):
            named.setdefault(place["restaurant_name"], place)
    return list(named.values())[:limit]


# Ids of the _examples places, for cards.
def _example_ids(places: list[dict[str, Any]], limit: int = 2) -> list[Any]:
    return [place["restaurant_id"] for place in _most_reviewed(places, limit) if place.get("restaurant_id") is not None]


def _examples(places: list[dict[str, Any]], limit: int = 2) -> list[str]:
    return [place["restaurant_name"] for place in _most_reviewed(places, limit)]


# Each group in the area (or all of PJ) with its share, PJ's share and its own figures, most common first.
def _mix(scope: list[dict[str, Any]], everyone: list[dict[str, Any]], by: str, area: str | None) -> list[dict[str, Any]]:
    local, pj = _groups(scope, by), _groups(everyone, by)
    known_here, known_pj = _known(scope, by), _known(everyone, by)
    rows = []
    for name, places in local.items():
        share, pj_share = _share(len(places), len(scope)), _share(len(pj.get(name, [])), len(everyone))
        compared: dict[str, Any] = {}
        if not area and name != NOT_KNOWN and known_here < len(scope):
            compared = {"known_places": known_here, "known_share_pct": _share(len(places), known_here)}
        if area and name != NOT_KNOWN:
            known_share, pj_known_share = _share(len(places), known_here), _share(len(pj.get(name, [])), known_pj)
            # With too few places recorded here, any comparison with PJ would be noise.
            compared = {"known_places": known_here, "known_share_pct": known_share, "pj_known_share_pct": pj_known_share,
                        **({"compared_with_pj": _compared(known_share, pj_known_share, len(places), known_here)}
                           if known_here >= settings()["min_known_places"] else {})}
        rows.append({"group": name, "places": len(places), "share_pct": share,
                     **({"pj_share_pct": pj_share, **compared,
                         "pj_average_rating": _figures(pj.get(name, []))["average_rating"]} if area else compared),
                     **_figures(places)})
    tiers = list(tier_names().values())
    rows.sort(key=lambda row: (row["group"] == NOT_KNOWN, tiers.index(row["group"]) if row["group"] in tiers else 0,
                               -row["places"], row["group"]))
    if area:
        # Common across PJ but missing here is a finding too.
        floor = settings()["missing_min_pj_share"]
        enough = known_here >= settings()["min_known_places"]
        rows += [{"group": name, "places": 0, "share_pct": 0.0, "pj_share_pct": _share(len(places), len(everyone)),
                  "known_places": known_here, **({"compared_with_pj": "none here yet"} if enough else {})}
                 for name, places in sorted(pj.items(), key=lambda item: -len(item[1]))
                 if name not in local and name != NOT_KNOWN and _share(len(places), len(everyone)) >= floor]
    return rows


def _scaled_demand(reviews: int | None, overall: int | None) -> float | None:
    if not reviews or not overall:
        return None
    return max(0.0, min(1.0, 0.5 + math.log2(reviews / overall) / 2))


def _score(parts: dict[str, float | None]) -> float:
    weights = settings()["weights"]
    used = [(weights[name], value) for name, value in parts.items() if value is not None and weights.get(name)]
    total = sum(weight for weight, _ in used)
    return round(100 * sum(weight * value for weight, value in used) / total, 1) if total else 0.0


# Concepts ranked by gap, demand and room to beat local ratings; a concept absent here has its gap capped.
def _concepts(scope: list[dict[str, Any]], everyone: list[dict[str, Any]], area: str | None,
              ratings: tuple[float, float] | None = None) -> list[dict[str, Any]]:
    values = settings()
    local, pj = _groups(scope, "cuisine"), _groups(everyone, "cuisine")
    known_here, known_pj = _known(scope, "cuisine"), _known(everyone, "cuisine")
    overall = _median_reviews(everyone)
    rows = []
    for name, pj_places in pj.items():
        if name == NOT_KNOWN or name in values["not_concepts"] or len(pj_places) < values["min_pj_places"]:
            continue
        places = local.get(name, [])
        share, pj_share = _share(len(places), len(scope)), _share(len(pj_places), len(everyone))
        # The gap is judged among places with a recorded cuisine, like every comparison with PJ.
        known_share, pj_known_share = _share(len(places), known_here), _share(len(pj_places), known_pj)
        figures = _figures(places)
        gap = None
        if area and pj_known_share and known_share is not None:
            gap = (max(-1.0, min(1.0, (pj_known_share - known_share) / pj_known_share)) + 1) / 2
            if not places:
                gap = min(gap, values["no_place_cap"])
        rating = figures["average_rating"]
        room = max(0.0, min(1.0, (ratings[1] - rating) / (ratings[1] - ratings[0]))) \
            if rating is not None and ratings else None
        pj_reviews = _median_reviews(pj_places)
        parts = {"gap": gap, "demand": _scaled_demand(pj_reviews, overall), "room": room}
        rows.append({"group": name, "places": len(places), "share_pct": share, "pj_places": len(pj_places),
                     "pj_share_pct": pj_share, "known_share_pct": known_share, "pj_known_share_pct": pj_known_share,
                     "known_here": known_here, "pj_median_reviews": pj_reviews, "all_median_reviews": overall,
                     "pj_average_price": _figures(pj_places)["average_price"], **figures,
                     "signal": _signal(known_share, pj_known_share, len(places), known_here)
                     if area and pj_known_share and known_share is not None else None,
                     "existing": _examples(places), "score": _score(parts),
                     "_places": places})
    rows.sort(key=lambda row: (-row["score"], row["group"]))
    return rows


def _pick(concepts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    values = settings()
    # An opportunity also needs at least typical interest: an empty gap nobody reviews is not one.
    top = [row for row in concepts if row["signal"] != "Crowded" and row["pj_median_reviews"] and row["all_median_reviews"]
           and row["pj_median_reviews"] >= values["min_interest_ratio"] * row["all_median_reviews"]
           ][:values["opportunities"]]
    crowded = sorted((row for row in concepts if row["signal"] == "Crowded"),
                     key=lambda row: row["pj_share_pct"] - row["share_pct"])[:values["crowded_shown"]]
    for row in top:
        row["role"] = "Top opportunity"
    for row in crowded:
        row["role"] = "Crowded"
    rest = [row for row in concepts if row not in top and row not in crowded]
    shown = top + rest[:max(0, values["max_rows"] - len(top) - len(crowded))] + crowded
    return sorted(shown, key=lambda row: (-row["score"], row["group"]))


# A name the analysis already covers ("Damansara Uptown" inside Damansara Utama); an unknown name never is.
def _inside(areas: list[str], covered: list[str]) -> bool:
    return bool(areas) and set(areas) <= set(covered)


def _scope_label(name: Any, covered: list[str]) -> str:
    if len(covered) == 1:
        return covered[0]
    return f"{str(name).strip()} ({_codes([area.partition(' (')[0] for area in covered])})"


# "SS 4 to SS 7" for a run of codes.
def _codes(codes: list[str]) -> str:
    parts = [re.fullmatch(r"(.*?)(\d+)", code) for code in codes]
    if len(codes) > 2 and all(parts) and len({part[1] for part in parts}) == 1:
        numbers = sorted(int(part[2]) for part in parts)
        if numbers == list(range(numbers[0], numbers[0] + len(numbers))):
            return f"{parts[0][1]}{numbers[0]} to {parts[0][1]}{numbers[-1]}"
    ordered = sorted(codes, key=lambda code: [int(piece) if piece.isdigit() else piece
                                              for piece in re.split(r"(\d+)", code)])
    return " and ".join(ordered)


# The analysis rows (each carries the analysis, area and totals) and the places to show on the map.
# Given members (the place ids within radius_m of each named place, by circle name), those stand in for the areas.
# None when the graph could not be read; ([], []) when a named area is unknown.
def analyse(analysis: str, areas: list[str], timeout_seconds: float | None = None, *, mix_by: str = "type",
            category: str | None = None, competitor_ids: list[Any] | None = None, focus: list[str] | None = None,
            cuisines: list[str] | None = None, ranked_by: str = "share", members: dict[str, set[Any]] | None = None,
            radius_m: float | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    found = execute_cypher(PLACES, {}, timeout_seconds=timeout_seconds, purpose="market mix")
    if found.status != "success":
        return None
    if analysis in ("mix", "compare_areas"):
        focus = group_asked(mix_by, focus, category, cuisines)
        if category and mix_by != "type" and _holds_all(in_category(found.records, category), mix_by, focus):
            mix_by, focus = "type", group_asked("type", [], category, None)
    if mix_by == "type" and analysis in ("mix", "compare_areas"):
        category = None
    cuisines = [] if mix_by == "cuisine" or analysis not in ("mix", "compare_areas") else list(cuisines or [])
    if analysis == "compare_areas":
        pool = in_category(found.records, category, cuisines)
        groups = {name: [place for place in pool if place["restaurant_id"] in ids]
                  for name, ids in members.items()} if members is not None else None
        sizes = {name: len(ids) for name, ids in members.items()} if members is not None else \
            Counter(place["area_name"] for place in found.records)
        found_areas = compare_areas(pool, mix_by, focus or [], category, timeout_seconds, areas, sizes, ranked_by,
                                    groups=groups)
        if found_areas is None:
            return None
        rows, places = found_areas
        return [{**row, "cuisines": cuisines, **({"around_m": radius_m} if members else {})} for row in rows], places
    every_area = sorted({place["area_name"] for place in found.records})
    # The first known name the user gave, with every area it covers; other names are left for their own question.
    first = next((name for name in areas or [] if named_areas([name], every_area)), None) if not members else None
    if areas and first is None and not members:
        return [], []
    covered = named_areas([first], every_area) if first else []
    label = next(iter(members)) if members else _scope_label(first, covered) if covered else None
    everyone = in_category(found.records, None if analysis == "pricing" else category, cuisines)
    scope = [place for place in everyone if place["restaurant_id"] in members[label]] if members else \
        [place for place in everyone if place["area_name"] in covered] if covered else everyone
    if not scope:
        return [], []
    if analysis == "density":
        groups = [(str(name), found) for name in areas or [] if (found := named_areas([name], every_area))]
        asked = [area for _, found in groups for area in found]
        rows = _density(everyone, groups, timeout_seconds)
        if rows is None:
            return None
        totals = {"analysis": analysis, "area_name": label, "area_names": asked or [row["group"] for row in rows[:3]],
                  "area_restaurants": len(scope), "pj_restaurants": len(everyone), "areas_left_out": [],
                  "category": None, "mix_by": mix_by}
        return [{**totals, **row} for row in rows], []
    left_out = list(members)[1:] if members else \
        [str(name) for name in areas if name != first and not _inside(named_areas([name], every_area), covered)]
    totals = {"analysis": analysis, "area_name": label, "area_names": covered, "area_restaurants": len(scope),
              "pj_restaurants": len(everyone), "areas_left_out": left_out,
              "category": category if category in RECOMMENDATION["categories"] else None, "mix_by": mix_by,
              "cuisines": cuisines, **({"around_m": radius_m} if members else {})}
    people = (_residents(timeout_seconds) or {}) if analysis in ("mix", "what_to_open") and covered else {}
    if people:
        totals.update(_people(covered, people, Counter(place["area_name"] for place in found.records)))
    if analysis == "pricing":
        rows, places = _pricing(scope, everyone, set(competitor_ids or []))
        return [{**totals, **row} for row in rows], places
    if analysis == "what_to_open":
        ratings = rating_range(settings()["rated_minimum_reviews"], timeout_seconds=timeout_seconds)
        rows = _pick(_concepts(scope, everyone, label, ratings))
        places = [place for row in rows if row.get("role") == "Top opportunity" for place in row.pop("_places")]
        for row in rows:
            row.pop("_places", None)
        return [{**totals, **row} for row in rows], places
    rows = _mix(scope, everyone, mix_by, label)
    wanted = _focus_labels(mix_by, focus or [])
    # A focus that names no group ("popular") leaves the whole mix.
    focused = _focused(rows, scope, everyone, mix_by, wanted, label) if wanted else []
    if focused:
        together = _together(focused, scope, everyone, mix_by, bool(label))
        per_place = [_residents_per_place(row, covered, people) for row in focused]
        return [{**totals, "focus": [row["group"] for row in focused], **together, **row, **extra}
                for row, extra in zip(focused, per_place)], []
    return [{**totals, **row} for row in rows[:settings()["max_rows"] + 5]], []


# Only the groups asked about ("cafes", "delivery"), each with its most-reviewed places; a group with none here
# still gets a row, since none is the answer.
def _focused(rows: list[dict[str, Any]], scope: list[dict[str, Any]], everyone: list[dict[str, Any]], by: str,
             wanted: set[str], area: str | None) -> list[dict[str, Any]]:
    local, pj = _groups(scope, by), _groups(everyone, by)
    names = {_same(name): name for name in pj}
    # "chain" is every kind of chain (local_chain, international_chain) when no value is called just that.
    matched = []
    for key in sorted(wanted):
        matched += [names[key]] if key in names else [name for same, name in sorted(names.items())
                                                      if set(key.split()) <= set(same.split())]
    chosen = []
    for name in dict.fromkeys(matched):
        known = _known(scope, by)
        row = next((row for row in rows if row["group"] == name), None) or {
            "group": name, "places": 0, "share_pct": 0.0,
            **({"pj_share_pct": _share(len(pj[name]), len(everyone)), "known_places": known,
                **({"compared_with_pj": "none here yet"} if known >= settings()["min_known_places"] else {})}
               if area else {})}
        extra = {}
        if not area:
            # Across PJ there is no wider share to compare with: where they are and the reviews they draw instead.
            areas = Counter(place["area_name"] for place in pj[name] if place.get("area_name"))
            extra = {"most_in": [f"{count} in {area_label(where)}" for where, count in areas.most_common(3)],
                     "median_reviews": _median_reviews(pj[name]), "all_median_reviews": _median_reviews(everyone)}
        if area and row.get("compared_with_pj"):
            extra = {**_calculation(len(local.get(name, [])), known, len(pj[name]), _known(everyone, by)),
                     **_demand(local.get(name, []), pj[name], everyone)}
        chosen.append({**row, "existing": _examples(local.get(name, []), 3),
                       "existing_ids": _example_ids(local.get(name, []), 3), "_pj_places": pj[name], **extra})
    return chosen


def _together(focused: list[dict[str, Any]], scope: list[dict[str, Any]], everyone: list[dict[str, Any]], by: str,
              area: bool) -> dict[str, Any]:
    if len(focused) < 2:
        return {}
    names = {row["group"] for row in focused}
    here = [place for place in scope if names & set(_values(place, by))]
    pj = [place for place in everyone if names & set(_values(place, by))]
    return {"together_places": len(here), "together_share_pct": _share(len(here), len(scope)),
            **({"pj_together_share_pct": _share(len(pj), len(everyone))} if area else {})}


# Expected count at PJ's rate, and the gap from it.
def _calculation(places: int, known: int, pj_places: int, pj_known: int) -> dict[str, Any]:
    if not known or not pj_known or not pj_places:
        return {}
    rate = pj_places / pj_known
    return {"pj_known_places": pj_known, "pj_group_places": pj_places, "expected_places": round(rate * known, 2),
            "known_share_pct": _share(places, known), "pj_known_share_pct": _share(pj_places, pj_known),
            "place_gap": round(places - rate * known, 1),
            "within_place_gap": abs(places - _share(pj_places, pj_known) / 100 * known) < settings()["min_place_gap"],
            "vs_pj_pct": round(100 * (places / known / rate - 1)) if places else None,
            "small_sample": min(places, rate * known) < settings()["small_sample_places"]}


# Busy or quiet: median reviews here against the group across PJ.
def _demand(here: list[dict[str, Any]], pj_places: list[dict[str, Any]], everyone: list[dict[str, Any]]
            ) -> dict[str, Any]:
    values = settings()
    reviewed = [place for place in here if isinstance(place.get("review_count"), int)]
    if len(reviewed) >= values["min_demand_places"]:
        mine, other, basis = _median_reviews(reviewed), _median_reviews(pj_places), "here"
    elif not here:
        mine, other, basis = _median_reviews(pj_places), _median_reviews(everyone), "pj"
    else:
        return {}
    if not mine or not other:
        return {}
    ratio = mine / other
    level = "busy" if ratio >= values["busy_ratio"] else "quiet" if ratio <= values["quiet_ratio"] else "usual"
    return {"demand": level, "demand_basis": basis, "demand_reviews": mine, "demand_against": other,
            "reviewed_places": len(reviewed)}


# Residents per place of the group, here and in PJ.
def _residents_per_place(row: dict[str, Any], covered: list[str], people: dict[str, int]) -> dict[str, Any]:
    pj_places = row.pop("_pj_places", [])
    if not people or not row.get("places") or any(area not in people for area in covered):
        return {}
    housed = [place for place in pj_places if place.get("area_name") in people]
    housed_areas = {place["area_name"] for place in housed}
    return {"residents_per_place": round(sum(people[area] for area in covered) / row["places"]),
            "pj_residents_per_place": round(sum(people[area] for area in housed_areas) / len(housed))
            if housed else None}


# Areas ranked by how packed their food hotspots are (restaurants per km2), among areas where most places sit in
# hotspots; a named area is always kept, with its rank when it qualifies.
def _residents(timeout_seconds: float | None) -> dict[str, int] | None:
    found = execute_cypher(AREA_RESIDENTS, {}, timeout_seconds=timeout_seconds, purpose="residents by area")
    return {row["area_name"]: row["residents"] for row in found.records if row.get("residents")} \
        if found.status == "success" else None


def _people(covered: list[str], people: dict[str, int], counts: Counter) -> dict[str, Any]:
    housed = [area for area in people if counts.get(area)]
    pj = round(sum(people[area] for area in housed) / sum(counts[area] for area in housed)) if housed else None
    if not covered or any(area not in people for area in covered) or not sum(counts.get(area, 0) for area in covered):
        return {"pj_residents_per_restaurant": pj} if pj else {}
    residents = sum(people[area] for area in covered)
    return {"area_residents": residents, "pj_residents_per_restaurant": pj,
            "area_residents_per_restaurant": round(residents / sum(counts.get(area, 0) for area in covered))}


def _density_row(group: str, restaurants: int, size: float, clusters: int, clustered: int, largest: int,
                 minimum: int) -> dict[str, Any]:
    clustered = min(clustered, restaurants)
    return {"group": group, "restaurants": restaurants, "area_km2": round(size, 1), "per_km2": round(restaurants / size),
            "exact_per_km2": restaurants / size, "hotspots": clusters, "in_hotspots": clustered,
            "in_hotspots_pct": _share(clustered, restaurants), "largest_hotspot": largest,
            "few_places": restaurants < minimum}


# A name covering several areas is measured as one.
def _combined(name: str, sections: list[dict[str, Any]], minimum: int) -> dict[str, Any]:
    codes = [row["group"].partition(" (")[0] for row in sections]
    row = _density_row(f"{_neighbourhood(name, sections)} ({', '.join(codes)})",
                       sum(row["restaurants"] for row in sections), sum(row["exact_size"] for row in sections),
                       sum(row["hotspots"] for row in sections), sum(row["in_hotspots"] for row in sections),
                       max(row["largest_hotspot"] for row in sections), minimum)
    return {**row, "named": True, "combined_areas": len(sections)}


def _neighbourhood(name: str, sections: list[dict[str, Any]]) -> str:
    wanted = re.sub(r"[^a-z0-9]", "", name.lower())
    places = [place for row in sections for place in area_parts(row["group"])[1]]
    return next((place for place in places if re.sub(r"[^a-z0-9]", "", place.lower()) == wanted), name.title())


# Areas by open places per km2; named areas are compared with a typical PJ area, else the densest are listed.
def _density(everyone: list[dict[str, Any]], named: list[tuple[str, list[str]]], timeout_seconds: float | None
             ) -> list[dict[str, Any]] | None:
    hotspots, sizes = area_density(timeout_seconds=timeout_seconds), area_sizes(timeout_seconds=timeout_seconds)
    if hotspots is None or sizes is None:
        return None
    counts = Counter(place["area_name"] for place in everyone)
    minimum, values = study_settings()["min_restaurants"], settings()
    asked_areas = {area for _, areas in named for area in areas}
    rows = {}
    for area, restaurants in counts.items():
        size = sizes.get(area)
        if not size or (restaurants < minimum and area not in asked_areas):
            continue
        item = hotspots.get(area) or {}
        rows[area] = {**_density_row(area, restaurants, size, item.get("clusters", 0), item.get("clustered", 0),
                                     item.get("largest", 0), minimum), "exact_size": size, "named": False}
    ranked = sorted((row for row in rows.values() if not row["few_places"]),
                    key=lambda row: (-row["exact_per_km2"], row["group"]))
    middle = median(row["exact_per_km2"] for row in ranked) if ranked else None
    for rank, row in enumerate(ranked, 1):
        row["rank"], row["ranked_areas"] = rank, len(ranked)
    asked = []
    for name, areas in named:
        sections = [rows[area] for area in areas if area in rows]
        if len(sections) == 1:
            sections[0]["named"] = True
            asked.append(sections[0])
        elif sections:
            asked.append(_combined(name, sections, minimum))
    for row in asked:
        if row.get("combined_areas") and not row["few_places"]:
            row["rank_as_one"] = 1 + sum(other["exact_per_km2"] > row["exact_per_km2"] for other in ranked)
            row["ranked_areas"] = len(ranked)
    for row in [*rows.values(), *asked]:
        row["pj_middle_per_km2"] = round(middle) if middle is not None else None
        row["vs_pj_middle"] = _against(row["exact_per_km2"], middle, values["density_same_within_pct"])
    asked = sorted(asked, key=lambda row: (-row["exact_per_km2"], row["group"]))
    if len(asked) >= 2:
        verdict = _against(asked[0]["exact_per_km2"], asked[1]["exact_per_km2"], values["density_same_within_pct"])
        gap = round(100 * (asked[0]["exact_per_km2"] / asked[1]["exact_per_km2"] - 1))
        for row in asked:
            row.update(compared=True, denser_area=asked[0]["group"], next_area=asked[1]["group"],
                       denser_by_pct=gap, density_verdict=verdict)
        shown = asked
    else:
        shown = ranked[:values["density_rows"]] + [row for row in asked if row not in ranked[:values["density_rows"]]]
    return [{key: value for key, value in row.items() if key not in ("exact_per_km2", "exact_size")} for row in shown]


# "higher", "lower" or "about the same", against a reference, within a margin set in policy.
def _against(value: float, reference: float | None, margin_pct: float) -> str | None:
    if not reference:
        return None
    gap = 100 * (value / reference - 1)
    return "about the same" if abs(gap) <= margin_pct else "higher" if gap > 0 else "lower"


def _price(place: dict[str, Any]) -> float | None:
    return _number(place.get("average_price"))


def _tier_range(places: list[dict[str, Any]], prefix: str) -> dict[str, Any]:
    prices = [price for place in places if (price := _price(place)) is not None]
    return {f"{prefix}tier_low": min(prices) if prices else None, f"{prefix}tier_high": max(prices) if prices else None}


def _middle_half(prices: list[float], prefix: str) -> dict[str, Any]:
    if len(prices) < 4:
        return {}
    low, _, high = quantiles(prices, n=4, method="inclusive")
    return {f"{prefix}price_q1": round(low, 1), f"{prefix}price_q3": round(high, 1)}


def _priced(place: dict[str, Any]) -> dict[str, Any]:
    return {"restaurant_name": place["restaurant_name"], "average_price": place.get("average_price"),
            "average_rating": place.get("average_rating"), "review_count": place.get("review_count")}


def _best_rated(places: list[dict[str, Any]]) -> dict[str, Any] | None:
    minimum = settings()["rated_minimum_reviews"]
    rated = [place for place in places if _number(place.get("average_rating")) is not None
             and (place.get("review_count") or 0) >= minimum]
    return _priced(max(rated, key=lambda place: (place["average_rating"], place["review_count"]))) if rated else None


# The concept's competitors here and across PJ, one row per price tier: how many, at what price and how well rated.
def _pricing(scope: list[dict[str, Any]], everyone: list[dict[str, Any]], competitor_ids: set[Any]
             ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    here = [place for place in scope if place["restaurant_id"] in competitor_ids]
    pj = [place for place in everyone if place["restaurant_id"] in competitor_ids]
    if not pj:
        return [], []
    prices = sorted(price for place in here if (price := _price(place)) is not None)
    pj_prices = sorted(price for place in pj if (price := _price(place)) is not None)
    area_prices = [price for place in scope if (price := _price(place)) is not None]
    summary = {
        "competitors_here": len(here), "competitors_pj": len(pj), "every_place": len(pj) == len(everyone),
        "price_low": prices[0] if prices else None, "price_typical": round(median(prices), 1) if prices else None,
        "price_average": round(mean(prices), 1) if prices else None, "price_high": prices[-1] if prices else None,
        "pj_price_typical": round(median(pj_prices), 1) if pj_prices else None,
        "pj_price_average": round(mean(pj_prices), 1) if pj_prices else None,
        "pj_price_low": pj_prices[0] if pj_prices else None, "pj_price_high": pj_prices[-1] if pj_prices else None,
        **_middle_half(prices, ""), **_middle_half(pj_prices, "pj_"),
        "area_average_price": round(sum(area_prices) / len(area_prices), 1) if area_prices else None,
        "cheapest": _priced(min(here, key=lambda place: _price(place) or 1e9)) if prices else None,
        "dearest": _priced(max(here, key=lambda place: _price(place) or 0)) if len(prices) > 1 else None,
        "best_rated": _best_rated(here), "pj_best_rated": _best_rated(pj),
    }
    local, across = _groups(here, "price_tier"), _groups(pj, "price_tier")
    tiers = list(tier_names().values())
    # Every tier, so an empty one (no competitor between RM60 and RM149) shows as a possible gap.
    rows = [{"group": name, "places": len(local.get(name, [])), "share_pct": _share(len(local.get(name, [])), len(here)),
             "pj_places": len(places), "pj_share_pct": _share(len(places), len(pj)),
             "pj_average_price": _figures(places)["average_price"], "pj_average_rating": _figures(places)["average_rating"],
             **_tier_range(local.get(name, []), ""), **_tier_range(places, "pj_"),
             **_figures(local.get(name, [])), **summary}
            for name, places in {**{tier: [] for tier in tiers}, **across}.items()]
    rows.sort(key=lambda row: (row["group"] not in tiers, tiers.index(row["group"]) if row["group"] in tiers else 0))
    return rows, here


# A split down to one group becomes a focus on that group.
def group_asked(mix_by: str, focus: list[str] | None, category: str | None, cuisines: list[str] | None) -> list[str]:
    if focus:
        return list(focus)
    if mix_by == "type" and category:
        return sorted({type_name(kind) for kind in (RECOMMENDATION["categories"].get(category) or {}).get("types") or []})
    if mix_by == "cuisine" and cuisines:
        return [name.lower() for name in cuisines]
    if mix_by == "hours":
        return [_hours_names()["true"].lower()]
    return []


def _holds_all(places: list[dict[str, Any]], by: str, focus: list[str]) -> bool:
    wanted = _focus_labels(by, focus)
    known = [place for place in places if any(value != NOT_KNOWN for value in _values(place, by))]
    return bool(wanted and known) and all(any(_same(value) in wanted for value in _values(place, by)) for place in known)


# Areas compared on no group ("how busy is SS2 compared to Uptown") are compared on how packed they are.
def compares_nothing(mix_by: str, focus: list[str] | None, category: str | None, cuisines: list[str] | None) -> bool:
    return mix_by not in ("nearby", "residents") and not _focus_labels(mix_by, group_asked(mix_by, focus, category,
                                                                                           cuisines))


def _focus_labels(mix_by: str, focus: list[str]) -> set[str]:
    labels = set()
    for value in focus:
        key = value.strip().lower().replace(" ", "_").replace("-", "_")
        if mix_by == "price_tier":
            labels.add(tier_names().get(key, ""))
        elif mix_by == "type":
            labels.add(type_name(key))
        elif mix_by == "cuisine":
            labels.update(_cuisines(value) or {value.strip()})
        elif mix_by == "hours":
            names = _hours_names()
            labels.add(names["false"] if _same(value) == _same(names["false"]) else names["true"])
        else:
            labels.add(_label(key))
    known, wanted = _column_labels(mix_by), set()
    for label in {_same(label) for label in labels if label}:
        wider = set() if label in known else {name for name in known if re.search(rf"\b{re.escape(label)}\b", name)}
        wanted |= wider or {label}
    return wanted


def _column_labels(mix_by: str) -> set[str]:
    if mix_by == "hours":
        return {_same(name) for name in _hours_names().values()}
    values = (load_vocabulary()["columns"].get(MIX_COLUMNS.get(mix_by, "")) or {}).get("values") or {}
    names = (tier_names().values() if mix_by == "price_tier" else [type_name(value) for value in values]
             if mix_by == "type" else list(values) if mix_by == "cuisine" else [_label(value) for value in values])
    return {_same(name) for name in names}


def _cuisine_match(word: str) -> tuple[set[str], set[str]]:
    values = load_vocabulary()["columns"][MIX_COLUMNS["cuisine"]]["values"]
    wanted = _same(word)
    exact = {name for name in values if _same(name) == wanted}
    if exact:
        return exact, exact
    family = {name for name in values if _same(name.partition(" (")[0]) == wanted}
    if family:
        return family, {name.partition(" (")[0] for name in family}
    included = {name for name, detail in values.items() if isinstance(detail, dict)
                and wanted in {_same(item) for item in detail.get("includes") or []}}
    return included, included


def _cuisines(word: str) -> set[str]:
    return _cuisine_match(word)[0]


def _same(text: str) -> str:
    return re.sub(r"[\s_-]+", " ", str(text).strip().lower()).removesuffix("s")


# The places of one group to show on the map: in the asked or ranked areas, or across PJ when none was named.
# Given ids (a concept's direct competitors) are the group itself. None when the group has no place.
def group_places(mix_by: str, groups: list[str], category: str | None = None, timeout_seconds: float | None = None,
                 scope: list[str] | None = None, ids: list[Any] | None = None,
                 marks_in: list[str] | None = None, cuisines: list[str] | None = None,
                 inside: set[Any] | None = None) -> list[dict[str, Any]] | None:
    found = execute_cypher(PLACES, {}, timeout_seconds=timeout_seconds, purpose="map places")
    if found.status != "success":
        return None
    # inside: the places around the named places the analysis kept to.
    everyone = [place for place in in_category(found.records, category, cuisines)
                if inside is None or place["restaurant_id"] in inside]
    if ids is not None:
        chosen = set(ids)
        matching = [place for place in everyone if place["restaurant_id"] in chosen]
    else:
        wanted = {_same(group) for group in groups} | _focus_labels(mix_by, groups)
        matching = [place for place in everyone if any(_same(value) in wanted for value in _values(place, mix_by))]
    shown = set(marks_in or scope or [])
    matching = [place for place in matching if place["area_name"] in shown] if shown else matching
    return _spread(matching, scope or [], settings()["map_places"]) or None


# Up to `limit` places: all of the scope's first, then each other area's most-reviewed in turn, so every area on the
# map keeps some of its places. Listed scope first, then by reviews.
def _spread(places: list[dict[str, Any]], scope: list[str], limit: int) -> list[dict[str, Any]]:
    reviews = lambda place: -(place.get("review_count") or 0)  # noqa: E731
    turn: dict[str, int] = {}
    order = []
    for place in sorted(places, key=reviews):
        here = place["area_name"] in scope
        turn[place["area_name"]] = turn.get(place["area_name"], -1) + 1
        order.append((not here, 0 if here else turn[place["area_name"]], place))
    chosen = [place for *_, place in sorted(order, key=lambda item: (item[0], item[1], reviews(item[2])))[:limit]]
    return sorted(chosen, key=lambda place: (place["area_name"] not in scope, reviews(place)))


# Residents and the kinds of place nearby are counted by area, so those comparisons keep to areas.
def works_on_circles(analysis: str, mix_by: str) -> bool:
    return analysis in ("mix", "compare_areas", "what_to_open", "pricing", "where_to_open") \
        and (analysis not in ("mix", "compare_areas") or mix_by not in ("residents", "nearby"))


# Areas ranked by one group's share, so a big area doesn't win on size alone.
# groups: the places around each named place, compared in place of the areas.
def compare_areas(everyone: list[dict[str, Any]], mix_by: str, focus: list[str], category: str | None,
                  timeout_seconds: float | None = None, areas: list[str] | None = None,
                  sizes: dict[str, int] | None = None, ranked_by: str = "share",
                  groups: dict[str, list[dict[str, Any]]] | None = None
                  ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    minimum, limit = study_settings()["min_restaurants"], settings()["areas_compared"]
    by_number, figure = ranked_by == "number", ranked_by in AREA_FIGURES
    by_area: dict[str, list[dict[str, Any]]] = dict(groups or {})
    for place in everyone if groups is None else []:
        by_area.setdefault(place["area_name"], []).append(place)
    sizes = sizes or {area: len(places) for area, places in by_area.items()}
    named = list(by_area) if groups is not None else named_areas(areas or [], list(sizes))
    # A count is fair to every area; a share needs enough places to mean something.
    eligible = {area: places for area, places in by_area.items()
                if by_number or figure or len(places) >= minimum or area in named}
    totals = {"analysis": "compare_areas", "area_name": None, "mix_by": mix_by, "focus": focus,
              "category": category if category in RECOMMENDATION["categories"] else None,
              "pj_restaurants": len(everyone), "area_restaurants": len(everyone), "areas_left_out": [],
              "min_restaurants": minimum, "by_number": by_number, "ranked_by": ranked_by}
    if mix_by == "nearby":
        kinds = [value.strip().lower() for value in focus]
        found = execute_cypher(NEARBY_BY_AREA, {"kinds": kinds}, timeout_seconds=timeout_seconds,
                               purpose="nearby by area")
        if found.status != "success":
            return None
        # "Many offices but few places to eat" ranks by nearby places for each place, so small areas take part.
        per_place = ranked_by == "per_place"
        floor = totals["min_restaurants"] = settings()["small_sample_places"] if per_place else minimum
        nearby: dict[str, dict[str, int]] = {}
        for row in found.records:
            if sizes.get(row["area_name"], 0) >= floor or row["area_name"] in named:
                nearby.setdefault(row["area_name"], {})[row["kind"]] = row["places"]
        rows = [{"group": area, "restaurants": len(by_area.get(area, [])), "nearby": counts,
                 "places": sum(counts.values())} for area, counts in nearby.items()]
        for row in rows if per_place else ():
            row["per_place"] = round(row["places"] / max(row["restaurants"], 1), 2)
        rows.sort(key=lambda row: (-row.get("per_place", row["places"]), row["group"]))
        rows = rows[:limit]
        totals["focus"] = kinds or sorted({kind for row in rows for kind in row["nearby"]})
    elif mix_by == "residents":
        found = execute_cypher(AREA_RESIDENTS, {}, timeout_seconds=timeout_seconds, purpose="residents by area")
        if found.status != "success":
            return None
        people = {row["area_name"]: row["residents"] for row in found.records}
        housed = [place for place in everyone if place["area_name"] in people]
        totals["pj_residents_per_restaurant"] = round(sum(people.values()) / len(housed)) if housed else None
        rows = [{"group": area, "restaurants": len(places), "residents": people[area],
                 "residents_per_restaurant": round(people[area] / len(places))}
                for area, places in eligible.items() if area in people]
        # Most people per place to eat first: the least served by the places there now.
        rows.sort(key=lambda row: (-row["residents_per_restaurant"], row["group"]))
        for rank, row in enumerate(rows, 1):
            row.update(rank=rank, named=row["group"] in named)
        rows = rows[:limit] + [row for row in rows[limit:] if row["named"]]
        totals["focus"] = ["residents"]
    else:
        wanted = _focus_labels(mix_by, focus)
        # With no group, every place counts: "cheapest area to eat", "areas with the most restaurants".
        if not wanted and not (figure or by_number):
            return [], []
        matching = (lambda place: any(_same(value) in wanted for value in _values(place, mix_by))) if wanted \
            else (lambda place: True)  # noqa: E731
        pj_matching = [place for place in everyone if matching(place)]
        if not pj_matching:
            return [], []
        if wanted and not figure:
            totals["pj_share_pct"] = _share(len(pj_matching), len(everyone))
        rows = []
        for area, places in eligible.items():
            chosen = [place for place in places if matching(place)]
            rows.append({"group": area, "restaurants": len(places), "places": len(chosen),
                         "share_pct": _share(len(chosen), len(places)) if wanted else None, **_figures(chosen),
                         **({"_exact": _exact_figure(chosen, ranked_by)} if figure else {})})
        if figure:
            pj = _figures(pj_matching)
            totals.update(pj_average_price=pj["average_price"], pj_average_rating=pj["average_rating"])
            # No area at the minimum: small samples are ranked as a rough guide.
            for averaged in (settings()["min_averaged_places"], settings()["small_sample_places"]):
                kept = [row for row in rows if row["_exact"][1] >= averaged or (row["group"] in named and row["_exact"][1])]
                if kept:
                    break
            rows = kept
            totals.update(min_averaged=averaged, rough_average=averaged < settings()["min_averaged_places"])
            sign = 1 if ranked_by == "lowest_price" else -1
            rows.sort(key=lambda row: (sign * row["_exact"][0], -row["_exact"][1], row["group"]))
        else:
            rows.sort(key=lambda row: (-row["places"], -(row["share_pct"] or 0), row["group"]) if by_number
                      else (-row["share_pct"], -row["places"], row["group"]))
        for row in rows:
            row.pop("_exact", None)
        for rank, row in enumerate(rows, 1):
            row.update(rank=rank, named=row["group"] in named)
        most = 0 if figure else max((row["places"] for row in rows), default=0)
        totals["most_places"] = [row["group"] for row in rows if most and row["places"] == most]
        rows = rows[:limit] + [row for row in rows[limit:] if row["named"] or row["group"] in totals["most_places"]]
        # Only cuisines are proper names.
        totals["focus"] = sorted({name for word in focus for name in _cuisine_match(word)[1]}) if mix_by == "cuisine" \
            else sorted({value[:1].lower() + value[1:] for place in pj_matching for value in _values(place, mix_by)
                         if _same(value) in wanted})
        totals["focus"] = totals["focus"] or focus
    totals["area_names"] = [row["group"] for row in rows[:3]]
    return [{**totals, **row} for row in rows], []
