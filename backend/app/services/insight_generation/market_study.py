# Where to open an F&B outlet: the app ranks the areas, the model explains them.

import math
import re
from collections import Counter
from functools import lru_cache
from typing import Any

from ..query_generation.cypher_generation import load_vocabulary
from ..query_generation.gazetteer import words
from ..shared.config import policy
from ..shared.graph_facts import area_density, rating_range
from ..shared.neo4j import execute_cypher

# Each group's restaurants, reviews and prices, and the direct competitors among them.
_FIGURES = """
OPTIONAL MATCH (r)-[:HAS_RATING]->(rt:Rating)
OPTIONAL MATCH (r)-[:PRICED_AT]->(p:PriceRange)
OPTIONAL MATCH (r)-[:HAS_PROFILE]->(bp:BusinessProfile)
WITH area_name, residents, r, l, rt, p, bp, r.restaurant_id IN $competitor_ids AS rival
RETURN area_name, residents,
       count(DISTINCT r) AS restaurants,
       sum(coalesce(rt.total_reviews, 0)) AS reviews,
       count(rt.rating_score) AS rated,
       avg(p.avg_meal_price) AS area_price,
       count(p.avg_meal_price) AS priced,
       collect(p.tier) AS tiers,
       collect(bp.restaurant_type) AS kinds,
       collect(bp.target_segment) AS segments,
       collect(CASE WHEN rival THEN {restaurant_id: r.restaurant_id, restaurant_name: r.name,
                                     average_rating: rt.rating_score, review_count: rt.total_reviews,
                                     average_price: p.avg_meal_price, price_tier: p.tier,
                                     latitude: l.latitude, longitude: l.longitude, kind: bp.restaurant_type,
                                     sentiments: COLLECT { MATCH (r)-[:HAS_REVIEW]->(v:Review) RETURN v.sentiment }}
               END) AS rivals
""".strip()
# All of PJ in one pass, by area.
AREA_MARKET = """
MATCH (r:Restaurant {counted_as_open: true})-[:LOCATED_IN]->(l:Location)-[:IN_AREA]->(a:Area)
WITH a.name AS area_name, a.residents AS residents, r, l
""".strip() + "\n" + _FIGURES
# The open places within $radius_m of each named place, as a group like an area.
IN_CIRCLE = """
UNWIND $circles AS circle
MATCH (r:Restaurant {counted_as_open: true})-[:LOCATED_IN]->(l:Location)
WHERE point.distance(point({latitude: l.latitude, longitude: l.longitude}),
                     point({latitude: circle.latitude, longitude: circle.longitude})) <= $radius_m
""".strip()
CIRCLE_MARKET = IN_CIRCLE + "\nWITH circle.name AS area_name, null AS residents, r, l\n" + _FIGURES
CIRCLE_MEMBERS = IN_CIRCLE + "\nRETURN circle.name AS name, collect(r.restaurant_id) AS ids"
_NEARBY_COUNT = """
MATCH (r)-[:NEAR]->(np:NearbyPlace)
WITH area_name, np.kind AS kind, count(DISTINCT np) AS places
RETURN area_name, collect([kind, places]) AS nearby
""".strip()
NEARBY = """
UNWIND $areas AS area_name
MATCH (r:Restaurant {counted_as_open: true})-[:LOCATED_IN]->(:Location)-[:IN_AREA]->(:Area {name: area_name})
""".strip() + "\n" + _NEARBY_COUNT
CIRCLE_NEARBY = IN_CIRCLE + "\nWITH circle.name AS area_name, r\n" + _NEARBY_COUNT

DIMENSIONS = ("market", "competition", "generators", "residents", "price", "differentiation", "confidence",
              "competitor_strength", "density")
OBJECTIVES = ("balanced", "exposure", "low_competition", "strongest_market")
PRICE_POSITIONS = ("none", "budget", "mid", "premium")


# Checked once against categories.json, so a renamed nearby kind fails at start-up.
@lru_cache(maxsize=1)
def settings() -> dict:
    values = policy("market_study")
    kinds = set(load_vocabulary()["columns"]["nearby_place.kind"]["values"])
    named = set(values["weights"]) | {key for weights in values["objectives"].values() for key in weights}
    if named - set(DIMENSIONS):
        raise ValueError(f"market_study names unknown dimensions: {sorted(named - set(DIMENSIONS))}")
    if set(values["objectives"]) - set(OBJECTIVES):
        raise ValueError("market_study objectives may only be " + ", ".join(OBJECTIVES[1:]))
    unknown = (set(values["nearby"]) | {kind for group in values["preference_nearby"].values() for kind in group}) - kinds
    if unknown:
        raise ValueError(f"market_study names unknown nearby kinds: {sorted(unknown)}")
    return values


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _scaled(values: list[float | None]) -> list[float | None]:
    known = [value for value in values if value is not None]
    if not known:
        return [None] * len(values)
    low, high = min(known), max(known)
    return [None if value is None else 0.5 if high == low else (value - low) / (high - low) for value in values]


def _log(value: float | None) -> float | None:
    return math.log1p(value) if value is not None else None


def _common(values: list[Any], limit: int) -> list[str]:
    counts = Counter(value for value in values if isinstance(value, str) and value)
    return [value for value, _ in counts.most_common(limit)]


def _tier_price(rivals: list[dict[str, Any]], tiers: tuple[str, ...]) -> float | None:
    prices = [place["average_price"] for place in rivals
              if place.get("price_tier") in tiers and _number(place.get("average_price")) is not None]
    return round(_mean(prices), 1) if prices else None


def _rival(place: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in place.items() if key not in ("sentiments", "kind")}


# One area's figures, each from the population it describes: area-wide figures from all its restaurants,
# competitor figures only from its direct competitors.
def _area(row: dict[str, Any], nearby: dict[str, int] | None, tiers: tuple[str, ...] = ()) -> dict[str, Any]:
    rivals = [place for place in row.get("rivals") or [] if place]
    restaurants = row.get("restaurants") or 0
    rated = [place for place in rivals if _number(place.get("average_rating")) is not None]
    prices = [place["average_price"] for place in rivals if _number(place.get("average_price")) is not None]
    reviewed = [place for place in rivals if isinstance(place.get("review_count"), int)]
    competitor_reviews = sum(place["review_count"] for place in reviewed)
    sentiments = Counter(value for place in rivals for value in place.get("sentiments") or [] if value)
    sampled = sum(sentiments.values())
    minimum = settings()["rated_minimum_reviews"]
    established = [place for place in rated if (place.get("review_count") or 0) >= minimum]
    segments = [value for values in row.get("segments") or [] for value in values or []]
    area_price = _number(row.get("area_price"))
    residents = _number(row.get("residents"))
    return {
        "area_name": row["area_name"],
        "restaurants": restaurants,
        "residents": int(residents) if residents is not None else None,
        "residents_per_restaurant": round(residents / restaurants) if residents is not None and restaurants else None,
        "reviews": row.get("reviews") or 0,
        "reviews_per_restaurant": round((row.get("reviews") or 0) / restaurants) if restaurants else None,
        "rated_share": (row.get("rated") or 0) / restaurants if restaurants else 0.0,
        "priced_share": (row.get("priced") or 0) / restaurants if restaurants else 0.0,
        "area_price": round(area_price, 1) if area_price is not None else None,
        "area_tier": next(iter(_common(row.get("tiers") or [], 1)), None),
        "restaurant_mix": _common(row.get("kinds") or [], 3),
        "customers": [value.replace("_", " ") for value in _common(segments, 3)],
        "competitors": len(rivals),
        "competitor_share": round(100 * len(rivals) / restaurants, 1) if restaurants else None,
        # Only competitors with a review count: one without Google data is unknown, not zero reviews.
        "competitor_reviews": competitor_reviews if reviewed else None,
        "competitor_reviews_avg": round(competitor_reviews / len(reviewed)) if reviewed else None,
        "competitor_rating": round(_mean([place["average_rating"] for place in rated]), 1) if rated else None,
        "rated_competitors": len(rated),
        "competitor_price": round(_mean(prices), 1) if prices else None,
        "competitor_price_low": min(prices) if prices else None,
        "competitor_price_high": max(prices) if prices else None,
        "competitor_tiers": dict(Counter(place["price_tier"] for place in rivals if place.get("price_tier"))),
        "premium_competitor_price": _tier_price(rivals, ("upscale", "luxury")),
        "budget_competitor_price": _tier_price(rivals, ("budget",)),
        "main_competitors": [_rival(place) for place in
                             sorted(rivals, key=lambda place: (bool(tiers) and place.get("price_tier") not in tiers,
                                                               -(place.get("review_count") or 0)))[:3]],
        "top_rated": _rival(max(established, key=lambda place: (place["average_rating"], place["review_count"])))
        if established else None,
        "lowest_rated": _rival(min(established, key=lambda place: (place["average_rating"], -place["review_count"])))
        if len(established) >= 2 else None,
        "negative_share": round(100 * sentiments["negative"] / sampled)
        if sampled >= settings()["sentiment_minimum_reviews"] else None,
        "sentiment_sample": sampled or None,
        "nearby_places": nearby or None,
        "market_study": True,
    }


def _benchmark(rows: list[dict[str, Any]]) -> dict[str, Any]:
    rivals = [place for row in rows for place in row.get("rivals") or [] if place]
    restaurants = sum(row.get("restaurants") or 0 for row in rows)
    rated = [place["average_rating"] for place in rivals if _number(place.get("average_rating")) is not None]
    prices = [place["average_price"] for place in rivals if _number(place.get("average_price")) is not None]
    priced = sum(row.get("priced") or 0 for row in rows)
    area_price = (sum((row.get("area_price") or 0) * (row.get("priced") or 0) for row in rows) / priced
                  if priced else None)
    reviewed = [place["review_count"] for place in rivals if isinstance(place.get("review_count"), int)]
    competitor_reviews = sum(reviewed)
    counted = [row for row in rows if _number(row.get("residents")) is not None and row.get("restaurants")]
    housed = sum(row["restaurants"] for row in counted)
    most = sorted(((row["area_name"], len([place for place in row.get("rivals") or [] if place])) for row in rows),
                  key=lambda item: -item[1])
    return {
        "restaurants": restaurants,
        "residents_per_restaurant": round(sum(row["residents"] for row in counted) / housed) if housed else None,
        "competitors": len(rivals),
        "competitors_most_in": [(area, count) for area, count in most[:3] if count],
        # The competitors the study kept (drinks shops left out for a meal), so the map and landscape count the same.
        "competitor_ids": [place["restaurant_id"] for place in rivals],
        "competitor_share": round(100 * len(rivals) / restaurants, 1) if restaurants else None,
        "competitor_rating": round(_mean(rated), 1) if rated else None,
        "competitor_reviews": competitor_reviews if reviewed else None,
        "competitor_reviews_avg": round(competitor_reviews / len(reviewed)) if reviewed else None,
        "competitor_price": round(_mean(prices), 1) if prices else None,
        "area_price": round(area_price, 1) if area_price is not None else None,
    }


def _weights(objective: str, price_position: str, target_price: float | None, near: bool = False) -> dict[str, float]:
    values = settings()
    weights = {name: 0.0 for name in DIMENSIONS}
    weights.update(values["weights"])
    weights.update(values["objectives"].get(objective, {}))
    if price_position in ("none", "mid") and target_price is None:
        weights["price"] = 0.0  # no price aim: nothing to judge prices against
    if near:
        weights["generators"] = values["near_weight"]
    return weights


# Each dimension from 0 to 1 per area, normalised across the compared areas; None where an area has no data.
def _dimensions(areas: list[dict[str, Any]], price_position: str, target_price: float | None,
                boosted: set[str], objective: str = "balanced",
                ratings: tuple[float, float] | None = None,
                pj_share: float | None = None, near: set[str] | None = None) -> list[dict[str, float | None]]:
    values = settings()
    reviews = _scaled([_log(area["reviews"]) for area in areas])
    size = _scaled([float(area["restaurants"]) for area in areas])
    engagement = _scaled([_number(area["reviews_per_restaurant"]) for area in areas])
    market = [None if reviews[i] is None else 0.5 * reviews[i] + 0.3 * (size[i] or 0) + 0.2 * (engagement[i] or 0)
              for i in range(len(areas))]
    # Competition is scored against PJ's share.
    if not pj_share:
        restaurants = sum(area["restaurants"] or 0 for area in areas)
        pj_share = 100 * sum(area["competitors"] for area in areas) / restaurants if restaurants else None
    share = [None if (value := _number(area["competitor_share"])) is None or not pj_share
             else 1 - 1 / (1 + value / pj_share) for area in areas]
    nearby = _scaled([_log(sum(values["nearby"][kind]["weight"] * (2 if kind in boosted else 1) * count
                                for kind, count in area["nearby_places"].items()
                                if kind in values["nearby"] and (not near or kind in near)))
                      if area["nearby_places"] else None for area in areas])
    # People living there per place to eat: more locals each place can serve.
    residents = _scaled([_log(_number(area.get("residents_per_restaurant"))) for area in areas])
    area_price = _scaled([_number(area["area_price"]) for area in areas])
    # Packed food streets draw passing trade: hotspot density times the share of the area's places in hotspots.
    # An area with no hotspot scores 0; unknown (the clusters could not be read) leaves the dimension out.
    density = _scaled([_log(_hotspot_density(area)) if area.get("density_known") else None for area in areas])
    strength = _scaled([_log(float(area["competitor_reviews"] or 0)) for area in areas])
    count = _scaled([float(area["competitors"]) for area in areas])
    dimensions = []
    for i, area in enumerate(areas):
        competition = None
        if share[i] is not None:
            # Low competition counts for more in a bigger market, unless low competition is what the user asked
            # for; none at all is a possible gap, not proof of demand.
            low = objective == "low_competition"
            competition = (1 - share[i]) * (1 if low else 0.6 + 0.4 * (market[i] or 0))
            if area["competitors"] == 0:
                competition = min(competition, values["no_competitor_cap_low_competition" if low
                                                      else "no_competitor_cap"])
        price = None
        reference = _number(area["competitor_price"]) or _number(area["area_price"])
        if target_price and reference is not None:
            price = max(0.0, 1 - abs(reference - target_price) / target_price)
        elif price_position == "premium":
            price = area_price[i]
        elif price_position == "budget" and area_price[i] is not None:
            price = 1 - area_price[i]
        differentiation = None
        if area["competitor_rating"] is not None and ratings:
            # Within PJ's usual spread of ratings, lower leaves more room to stand out.
            low, top = ratings
            room = max(0.0, min(1.0, (top - area["competitor_rating"]) / (top - low)))
            negative = area["negative_share"]
            differentiation = 0.7 * room + 0.3 * negative / 100 if negative is not None else room
        dimensions.append({
            "market": market[i],
            "competition": competition,
            "generators": nearby[i],
            "residents": residents[i],
            "price": price,
            "differentiation": differentiation,
            "confidence": 0.5 * area["rated_share"] + 0.3 * area["priced_share"] + 0.2 * bool(area["nearby_places"]),
            "competitor_strength": None if strength[i] is None else 0.6 * strength[i] + 0.4 * (count[i] or 0),
            "density": density[i],
        })
    return dimensions


def _hotspot_density(area: dict[str, Any]) -> float:
    clusters = area.get("clusters")
    if not clusters or not area["restaurants"]:
        return 0.0
    return clusters["density"] * min(1.0, clusters["clustered"] / area["restaurants"])


def _score(dimensions: dict[str, float | None], weights: dict[str, float]) -> float:
    parts = [(weights[name], value) for name, value in dimensions.items() if value is not None and weights[name] > 0]
    total = sum(weight for weight, _ in parts)
    return round(100 * sum(weight * value for weight, value in parts) / total, 1) if total else 0.0


def _compact(text: str) -> str:
    return "".join(words(text))


# Areas the user named ("SS2", "Damansara Utama"), matched on the section code or a place in its brackets.
# A neighbourhood can span several areas (Damansara Utama is in SS 20 and SS 21): each one counts.
def named_areas(names: list[str], area_names: list[str]) -> list[str]:
    found = []
    for name in names or []:
        wanted = _compact(str(name))
        matched = [area for area in area_names if wanted and (
            wanted in (_compact(area.partition(" (")[0]), _compact(area))
            or any(wanted == _compact(place) for place in area.partition(" (")[2].rstrip(")").split(",")))]
        found += matched or _by_words(str(name), area_names)
    return list(dict.fromkeys(found))


# A short name ("Uptown", "Sunway"): every area with a place of that name. Ambiguous names are asked earlier.
def _by_words(name: str, area_names: list[str]) -> list[str]:
    words = set(re.findall(r"[a-z0-9]+", name.lower()))
    if not words:
        return []
    return [area for area in area_names if any(words <= set(re.findall(r"[a-z0-9]+", place.lower()))
                                                for place in area.partition(" (")[2].rstrip(")").split(","))]


def _roles(order: list[dict[str, Any]], objective: str, named: bool,
           price_position: str = "none") -> list[tuple[dict[str, Any], str]]:
    limit = settings()["max_areas"]
    if named:
        if len(order) == 1:
            return [(order[0], "Area Assessment")]
        return [(area, "Best Fit" if index == 0 else "Alternative") for index, area in enumerate(order[:limit])]
    if objective == "strongest_market":
        labels = ("Strongest Existing Market", "Second-Strongest Market", "Third-Strongest Market")
        return list(zip(order[:limit], labels))
    first, rest = order[0], list(order[1:])
    picks = [(first, "Best Overall Opportunity")]
    # "Lower competition" needs a real gap, not a point or two of share.
    gap = settings()["lower_competition_min_points"]
    lower = next((area for area in rest if area["competitor_share"] is not None and first["competitor_share"] is not None
                  and area["competitor_share"] <= first["competitor_share"] - gap), None)
    # When the first already has the least competition, the trade-off is a bigger market with more rivals.
    bigger = None if lower else next((area for area in rest if area["dimensions"].get("market", 0)
                                      > first["dimensions"].get("market", 0)), None)
    if (lower or bigger) and len(picks) < limit:
        picks.append((lower, "Lower-Competition Alternative") if lower else (bigger, "Larger-Market Alternative"))
        rest.remove(lower or bigger)
    # A different price positioning: among the areas that still score well, the one whose spending differs most.
    if len(picks) < limit and first["area_price"] is not None:
        candidates = [area for area in rest if area["area_price"] is not None
                      and area["score"] >= settings()["alternative_min_score_share"] * first["score"]
                      and (price_position != "budget" or area["area_price"] < first["area_price"])
                      and (price_position != "premium" or area["area_price"] > first["area_price"])]
        other = max(candidates, key=lambda area: abs(area["area_price"] - first["area_price"]), default=None)
        if other and abs(other["area_price"] - first["area_price"]) >= 2:
            higher = other["area_price"] > first["area_price"]
            picks.append((other, "Premium Positioning Alternative" if higher else "Budget Positioning Alternative"))
            rest.remove(other)
    picks += [(area, "Alternative") for area in rest[:limit - len(picks)]]
    return picks


# The restaurant ids within radius_m of each circle ({name, latitude, longitude}), by name. None when unread.
def circle_members(circles: list[dict[str, Any]], radius_m: float,
                   timeout_seconds: float | None = None) -> dict[str, set[Any]] | None:
    found = execute_cypher(CIRCLE_MEMBERS, {"circles": _plain_circles(circles), "radius_m": radius_m},
                           timeout_seconds=timeout_seconds, purpose="places around named places")
    if found.status != "success":
        return None
    return {circle["name"]: set(next((row["ids"] for row in found.records if row["name"] == circle["name"]), []))
            for circle in circles}


def _plain_circles(circles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{key: circle[key] for key in ("name", "latitude", "longitude")} for circle in circles]


# Drinks shops and cafes are not a restaurant's rivals, unless they are most of what serves it (a salad bar).
def _not_rivals(rows: list[dict[str, Any]], intent: dict[str, Any]) -> set[str]:
    values = settings()
    if intent.get("meal") is not True or intent.get("category") not in (None, "none"):
        return set()
    excluded = set(values["not_restaurant_competitors"])
    rivals = [place for row in rows for place in row.get("rivals") or [] if place]
    if not rivals:
        return set()
    share = 100 * sum(place.get("kind") in excluded for place in rivals) / len(rivals)
    return excluded if share <= values["not_restaurant_competitors_max_share"] else set()


def _without_rivals(rows: list[dict[str, Any]], kinds: set[str]) -> list[dict[str, Any]]:
    return [{**row, "rivals": [place for place in row.get("rivals") or [] if place and place.get("kind") not in kinds]}
            for row in rows] if kinds else rows


# The compared areas, best first, each with its role, figures, dimension scores and the PJ benchmark;
# the competitors to put on the map. Given circles (places the user named), the places within radius_m of each are
# compared instead, with no residents or hotspots, which are only known by area. None when the graph could not be read.
def study(competitor_ids: list[Any], intent: dict[str, Any], question: str,
          timeout_seconds: float | None = None, circles: list[dict[str, Any]] | None = None,
          radius_m: float | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    values = settings()
    market = execute_cypher(AREA_MARKET, {"competitor_ids": competitor_ids}, timeout_seconds=timeout_seconds,
                            purpose="area market")
    if market.status != "success":
        return None
    local = None
    if circles:
        found = execute_cypher(CIRCLE_MARKET, {"competitor_ids": competitor_ids, "circles": _plain_circles(circles),
                                               "radius_m": radius_m}, timeout_seconds=timeout_seconds,
                               purpose="market around named places")
        if found.status != "success":
            return None
        local = found.records
    excluded = _not_rivals(market.records, intent)
    rows = _without_rivals(market.records, excluded)
    if local is not None:
        named = [circle["name"] for circle in circles]
        eligible = [row for row in _without_rivals(local, excluded) if row.get("restaurants")]
    else:
        named = named_areas(intent.get("areas") or [], [row["area_name"] for row in rows])
        # Named areas that match nothing never fall back to all of PJ.
        if intent.get("areas") and not named:
            return [], []
        eligible = [row for row in rows if row["area_name"] in named] if named else \
            [row for row in rows if (row.get("restaurants") or 0) >= values["min_restaurants"]]
    if not eligible:
        return [], []
    nearby = execute_cypher(NEARBY, {"areas": [row["area_name"] for row in eligible]}, timeout_seconds=timeout_seconds,
                            purpose="nearby places") if local is None else \
        execute_cypher(CIRCLE_NEARBY, {"circles": _plain_circles(circles), "radius_m": radius_m},
                       timeout_seconds=timeout_seconds, purpose="nearby places")
    around = ({row["area_name"]: dict(row.get("nearby") or []) for row in nearby.records}
              if nearby.status == "success" else {})
    # The kinds of place the user wants to be near ("close to universities"): areas near none of them are left out.
    near = [kind for kind in intent.get("focus") or [] if kind in values["nearby"]]
    if near and not named:
        eligible = [row for row in eligible if any((around.get(row["area_name"]) or {}).get(kind) for kind in near)] \
            or eligible
    price_position = intent.get("price_position") if intent.get("price_position") in PRICE_POSITIONS else "none"
    tiers = tuple(policy("recommendation")["price_positions"].get(price_position, []))
    areas = [_area(row, around.get(row["area_name"]), tiers) for row in eligible]
    density = area_density(timeout_seconds=timeout_seconds) if local is None else None
    for area in areas:
        area["clusters"] = (density or {}).get(area["area_name"])
        area["density_known"] = density is not None
        area["hotspot_density"] = area["clusters"]["density"] if area["clusters"] else None

    objective = intent.get("objective") if intent.get("objective") in OBJECTIVES else "balanced"
    target_price = float(intent["target_price"]) if isinstance(intent.get("target_price"), (int, float))         and intent["target_price"] > 0 else None
    boosted = list(dict.fromkeys(
        near + [kind for name in intent.get("customer_focus") or [] for kind in values["segment_nearby"].get(name, [])]
        + [kind for name in intent.get("preferences") or [] for kind in values["preference_nearby"].get(name, [])]))
    weights = _weights(objective, price_position, target_price, bool(near))
    ratings = rating_range(values["rated_minimum_reviews"], timeout_seconds=timeout_seconds)
    pj = _benchmark(rows)
    for area, dimensions in zip(areas, _dimensions(areas, price_position, target_price, set(boosted), objective, ratings,
                                                   pj["competitor_share"], set(near))):
        area["dimensions"] = {name: round(value, 3) for name, value in dimensions.items() if value is not None}
        area["score"] = _score(dimensions, weights)
    order = sorted(areas, key=lambda area: (-area["score"], area["area_name"]))
    chosen = _roles(order, objective, bool(named), price_position)
    # A score is only worth showing when it compares enough areas on enough data.
    show = len(eligible) >= 3 and all(area["dimensions"]["confidence"] >= values["show_score_min_confidence"]
                                      for area, _ in chosen)
    focus = bool(boosted) or bool(intent.get("customer_focus"))
    picked = [{**area, "role": role, "show_score": show, "pj": pj, "objective": objective, "weights": weights,
               "areas_scored": len(eligible), **({"around_m": radius_m} if circles else {}),
               "price_position": price_position, "target_price": target_price, "customer_focus": focus,
               "customer_kinds": boosted, "near_kinds": near}
              for area, role in chosen]
    return picked, [place for area in picked for place in area["main_competitors"]]
