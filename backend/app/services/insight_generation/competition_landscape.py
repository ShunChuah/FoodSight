# How direct competition and demand compare across every PJ area (policy "competition_landscape" in
# query_assumptions.json). The app computes each figure and each area's group from the graph; the answer model only
# explains them.

from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any

from ..query_generation.cypher_generation import load_vocabulary
from ..shared.config import policy
from ..shared.neo4j import execute_cypher
from .market_mix import AREA_RESIDENTS, COMPARED, NEARBY_BY_AREA, PLACES, _compared, _share
from .market_study import settings as study_settings
from .opening_hours import WEEKDAYS, open_now

HOURS = """
MATCH (r:Restaurant {counted_as_open: true})-[:HAS_HOURS]->(h:OperatingHours)
RETURN r.restaurant_id AS restaurant_id, h.is_24_7 AS always,
       h.monday AS monday, h.tuesday AS tuesday, h.wednesday AS wednesday, h.thursday AS thursday,
       h.friday AS friday, h.saturday AS saturday, h.sunday AS sunday
""".strip()
# A Monday, so WEEKDAYS[i] is this date plus i days.
_MONDAY = datetime(2024, 1, 1)


@lru_cache(maxsize=1)
def settings() -> dict:
    values = policy("competition_landscape")
    bands = {"low", "average", "high"}, {"weak", "average", "strong"}
    for name, rule in values["groups"].items():
        if rule.get("competition") not in bands[0] or rule.get("demand") not in bands[1]:
            raise ValueError(f"competition_landscape group {name} needs competition low/average/high and "
                             "demand weak/average/strong")
    if set(values["suggested_groups"]) - set(values["groups"]):
        raise ValueError("competition_landscape suggested_groups must be groups")
    return values


# Facilities of the category the policy names (parking), read from categories.json.
@lru_cache(maxsize=1)
def _facilities(category: str) -> frozenset[str]:
    values = load_vocabulary()["columns"]["facility.name"]["values"]
    return frozenset(name for name, detail in values.items() if detail.get("category") == category)


def _minute(text: str) -> tuple[int, int]:
    hour, minute = text.split(":")
    return int(hour), int(minute)


# Open at the given time on at least min_days days of the week; None when the hours are unknown.
def _open_at(row: dict[str, Any], clock: str) -> bool | None:
    if row.get("always"):
        return True
    hour, minute = _minute(clock)
    days = []
    for index, day in enumerate(WEEKDAYS):
        moment = _MONDAY + timedelta(days=index, hours=hour, minutes=minute)
        days.append(open_now(row.get(day), moment, row.get(WEEKDAYS[index - 1])))
    known = [day for day in days if day is not None]
    return sum(known) >= settings()["min_days"] if known else None


def _band(compared: str | None) -> str | None:
    if compared is None:
        return None
    index = COMPARED.index(compared)
    return "high" if index <= 1 else "average" if index == 2 else "low"


def _demand(ratio: float | None) -> str | None:
    if ratio is None:
        return None
    values = settings()
    return "strong" if ratio >= values["demand_strong_ratio"] else "weak" if ratio <= values["demand_weak_ratio"] \
        else "average"


def _ratio(value: float | None, pj: float | None) -> float | None:
    return round(value / pj, 2) if value is not None and pj else None


def _figures(found: list[dict[str, Any]], late: dict, lunch: dict, listed: dict) -> dict[str, Any]:
    reviews = [place["review_count"] for place in found if isinstance(place.get("review_count"), int)]
    ids = [place["restaurant_id"] for place in found]
    return {"reviews_per_restaurant": round(sum(reviews) / len(reviews)) if reviews else None,
            "late_share": _share_of([late.get(rid) for rid in ids]), "lunch_share": _share_of([lunch.get(rid) for rid in ids]),
            "parking_share": _share_of([listed.get(rid) for rid in ids])}


# The share that is true, among places where it is known; None with fewer than min_known_places known.
def _share_of(flags: list[bool | None]) -> float | None:
    known = [flag for flag in flags if flag is not None]
    return _share(sum(known), len(known)) if len(known) >= settings()["min_known_places"] else None


# Every area with market_study.min_restaurants places: its competition and demand against PJ, its group, and the
# evening, lunch and parking facts; plus the same figures for all of PJ. None when the graph cannot be read.
def landscape(competitor_ids: list[Any], timeout_seconds: float | None = None) -> dict[str, Any] | None:
    places = execute_cypher(PLACES, {}, timeout_seconds=timeout_seconds, purpose="competition landscape")
    hours = execute_cypher(HOURS, {}, timeout_seconds=timeout_seconds, purpose="opening hours by area")
    nearby = execute_cypher(NEARBY_BY_AREA, {"kinds": []}, timeout_seconds=timeout_seconds, purpose="nearby by area")
    if places.status != "success" or hours.status != "success" or nearby.status != "success":
        return None
    # Residents are one demand part among three: without them, demand stands on the other two.
    people = execute_cypher(AREA_RESIDENTS, {}, timeout_seconds=timeout_seconds, purpose="residents by area")
    residents = {row["area_name"]: row["residents"] for row in people.records} if people.status == "success" else {}
    values, weights = settings(), study_settings()["nearby"]
    rivals = set(competitor_ids)
    times = {row["restaurant_id"]: row for row in hours.records}
    parking = _facilities(values["parking_category"])
    drivers: dict[str, float] = {}
    counts: dict[str, dict[str, int]] = {}
    for row in nearby.records:
        if row["kind"] in weights:
            drivers[row["area_name"]] = drivers.get(row["area_name"], 0) + weights[row["kind"]]["weight"] * row["places"]
            counts.setdefault(row["area_name"], {})[row["kind"]] = row["places"]
    everyone = places.records
    # Each place's evening, lunch and parking facts, once, so an area and all of PJ are counted the same way.
    late = {place["restaurant_id"]: _open_at(times[place["restaurant_id"]], values["late_time"])
            for place in everyone if place["restaurant_id"] in times}
    lunch = {place["restaurant_id"]: _open_at(times[place["restaurant_id"]], values["lunch_time"])
             for place in everyone if place["restaurant_id"] in times}
    listed = {place["restaurant_id"]: bool(set(place["facility"]) & parking) for place in everyone if place.get("facility")}
    by_area: dict[str, list[dict[str, Any]]] = {}
    for place in everyone:
        by_area.setdefault(place["area_name"], []).append(place)
    pj_share = _share(sum(place["restaurant_id"] in rivals for place in everyone), len(everyone))
    minimum = study_settings()["min_restaurants"]
    areas = {}
    for area, found in by_area.items():
        if len(found) < minimum:
            continue
        mine = [place for place in found if place["restaurant_id"] in rivals]
        rated = [place for place in mine if isinstance(place.get("average_rating"), (int, float))]
        areas[area] = {
            "restaurants": len(found), "competitors": len(mine), "competitor_share": _share(len(mine), len(found)),
            "competition": _compared(_share(len(mine), len(found)), pj_share, len(mine), len(found)),
            **_figures(found, late, lunch, listed),
            "drivers": round(drivers.get(area, 0), 1), "nearby": counts.get(area, {}),
            "residents_per_restaurant": round(residents[area] / len(found)) if area in residents else None,
            "competitor_rating": round(sum(place["average_rating"] for place in rated) / len(rated), 1) if rated else None,
            "competitors_late": sum(bool(late.get(place["restaurant_id"])) for place in mine),
            "competitors_lunch": sum(bool(lunch.get(place["restaurant_id"])) for place in mine),
        }
    if not areas:
        return None
    # All of PJ: the same figures over every place, and the average area's nearby places.
    housed = [place for place in everyone if place["area_name"] in residents]
    pj = {**_figures(everyone, late, lunch, listed),
          "drivers": round(sum(area["drivers"] for area in areas.values()) / len(areas), 1),
          "residents_per_restaurant": round(sum(residents.values()) / len(housed)) if housed else None}
    for area in areas.values():
        parts = [ratio for ratio in (_ratio(area["reviews_per_restaurant"], pj["reviews_per_restaurant"]),
                                     _ratio(area["drivers"], pj["drivers"]),
                                     _ratio(area["residents_per_restaurant"], pj["residents_per_restaurant"]))
                 if ratio is not None]
        # Demand is proven diner traffic (reviews per place), who is around (weighted nearby places) and who lives
        # there (residents per place), against all of PJ.
        area["demand_ratio"] = round(sum(parts) / len(parts), 2) if parts else None
        area["demand"] = _demand(area["demand_ratio"])
        area["group"] = _group(_band(area["competition"]), area["demand"])
    return {"areas": areas, "pj": {"competitor_share": pj_share, **pj}}


def _group(competition: str | None, demand: str | None) -> str | None:
    return next((name for name, rule in settings()["groups"].items()
                 if rule["competition"] == competition and rule["demand"] == demand), None)


# Up to areas_listed other areas worth a look: those in suggested_groups, in that order, most demand first.
def suggestions(found: dict[str, Any], exclude: list[str]) -> list[dict[str, Any]]:
    values = settings()
    order = {name: index for index, name in enumerate(values["suggested_groups"])}
    picked = sorted((area for area, facts in found["areas"].items() if facts["group"] in order and area not in exclude),
                    key=lambda area: (order[found["areas"][area]["group"]], -(found["areas"][area]["demand_ratio"] or 0)))
    return [{"area_name": area, **{key: found["areas"][area][key] for key in ("competitors", "demand", "group")}}
            for area in picked[:values["areas_listed"]]]
