# Ranks discovery results by what the question is after (policy "recommendation" in query_assumptions.json).

import math
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from ..query_generation.cypher_generation import DEFAULT_MIN_REVIEWS, PRICE_POSITIONS, load_vocabulary
from ..shared.config import policy
from ..shared.messages import response
from ..shared.neo4j import execute_cypher
from .opening_hours import WEEKDAYS, _yesterday, closes_at, hours_on, now_local, on_day, open_now
from .presentation import money_label, time_label

RANKINGS = ("relevance", "popularity", "rating", "price", "distance", "closing")
FALLBACK_PRIOR = 4.2
PJ_RATING = "MATCH (:Restaurant {counted_as_open: true})-[:HAS_RATING]->(rt:Rating) RETURN avg(rt.rating_score) AS mean"


@dataclass(frozen=True)
class Intent:
    category: str | None = None
    types: tuple[str, ...] = ()
    venues: tuple[str, ...] = ()
    related: tuple[str, ...] = ()
    # Each value with how directly it shows the wish (1: the wish itself).
    ambiance: tuple[tuple[str, float], ...] = ()
    segments: tuple[tuple[str, float], ...] = ()
    facilities: tuple[tuple[str, float], ...] = ()
    opens_by: int | None = None
    # Minutes of the day the place must be open at for the meal asked.
    open_at: tuple[int, ...] = ()
    meal_name: str | None = None
    day: str | None = None
    # The price bands (0 budget ... 3 luxury) the user asked for without a number; () when price was not asked.
    price_bands: tuple[int, ...] = ()
    ranking: str = "relevance"
    # Tags that work against the request.
    conflicts: tuple[str, ...] = ()
    # The user set their own minimum reviews.
    own_review_floor: bool = False

    @property
    def explicit(self) -> bool:
        return self.ranking != "relevance"

    @property
    def budget(self) -> bool:
        return 0 in self.price_bands

    @property
    def active(self) -> bool:
        return bool(self.types or self.ambiance or self.segments or self.facilities or self.opens_by
                    or self.open_at or self.price_bands or self.explicit)


def _pattern(terms: list[str]) -> re.Pattern:
    return re.compile(r"\b(?:" + "|".join(re.escape(term) for term in terms) + r")\b", re.IGNORECASE)


# Checked against categories.json once, so a renamed value fails at start-up instead of never matching.
@lru_cache(maxsize=1)
def _policy() -> dict:
    settings = policy("recommendation")
    columns = load_vocabulary()["columns"]
    known = {name: set(columns[column]["values"]) for name, column in (
        ("types", "business_profile.restaurant_type"), ("venues", "restaurant.amenity_type"),
        ("ambiance", "business_profile.ambiance"), ("segments", "business_profile.target_segment"),
        ("facilities", "facility.name"))}
    entries = [*settings["categories"].values(), *settings["preferences"].values(),
               *(entry["conflicts"] for entry in settings["preferences"].values() if "conflicts" in entry)]
    for entry in entries:
        for key, values in entry.items():
            unknown = set(values) - known[key] if key in known else set()
            if key == "related":
                unknown = set(values) - known["types"]
            if unknown:
                raise ValueError(f"recommendation policy names unknown {key} values: {sorted(unknown)}")
    if set(settings.get("ranking_terms", {})) - set(RANKINGS):
        raise ValueError("recommendation ranking_terms may only name " + ", ".join(RANKINGS[1:]))
    positions = settings["price_positions"]
    unknown = (set(positions) - set(PRICE_POSITIONS)) | {tier for tiers in positions.values() for tier in tiers
                                                         if tier not in price_tiers()}
    if unknown:
        raise ValueError(f"recommendation price_positions names unknown values: {sorted(unknown)}")
    return settings


# The graph's price tiers, cheapest first, with the price each starts at (categories.json price_range.tier).
@lru_cache(maxsize=1)
def price_tiers() -> dict[str, float]:
    values = load_vocabulary()["columns"]["price_range.tier"]["values"]
    return dict(sorted(((name, float(entry["min_price"])) for name, entry in values.items()), key=lambda item: item[1]))


def categories() -> list[str]:
    return list(_policy()["categories"])


def preferences() -> dict[str, list[str]]:
    return {name: entry["terms"] for name, entry in _policy()["preferences"].items()}


# A mood request ranks a wider pool, so a well-fitting lower-rated place is still a candidate.
def candidate_pool(intent: "Intent | None" = None) -> int:
    settings = _policy()
    mood = intent is not None and bool(intent.ambiance or intent.segments or intent.facilities)
    return settings["mood_candidate_pool"] if mood else settings["candidate_pool"]


# The app's own minimum is $default_min_reviews; any other was set by the user.
REVIEW_FLOOR = re.compile(r"\btotal_reviews\s*(?:,\s*\d+\s*\))?\s*>=?\s*(?:\$(\w+)|\d+)")


# The query model's intent; policy terms are only a fallback when a reply has none.
def recommendation_intent(question: str, named: dict | None = None, cypher: str = "") -> Intent:
    settings, named = _policy(), named if isinstance(named, dict) else {}
    from_model = bool(named)
    chosen = set() if from_model else {name for name, entry in settings["categories"].items()
                                       if _pattern(entry["terms"]).search(question)}
    entry = settings["categories"].get(named.get("category"))
    if entry and any(f"'{value}'" in cypher for value in [*entry["types"], *entry["venues"]]):
        chosen.add(named["category"])
    wished = set() if from_model else {name for name, entry in settings["preferences"].items()
                                       if _pattern(entry["terms"]).search(question)}
    wished |= {name for name in named.get("preferences") or [] if name in settings["preferences"]}

    types, venues, related, conflicts = [], [], [], []
    wanted: dict[str, dict[str, float]] = {"ambiance": {}, "segments": {}, "facilities": {}}
    opens_by, open_at, meal_name = None, [], None
    for name in [name for name in settings["categories"] if name in chosen]:
        entry = settings["categories"][name]
        types += entry["types"]
        venues += entry["venues"]
        related += entry["related"]
    for name in [name for name in settings["preferences"] if name in wished]:
        entry = settings["preferences"][name]
        for group, weights in wanted.items():
            for value, weight in entry[group].items():
                weights[value] = max(weight, weights.get(value, 0))
        conflicts += [*entry.get("conflicts", {}).get("ambiance", []), *entry.get("conflicts", {}).get("segments", [])]
        if entry.get("opens_by"):
            opens_by = min(filter(None, [opens_by, _minutes(entry["opens_by"])]))
        if entry.get("open_at"):
            open_at.append(_minutes(entry["open_at"]))
        if entry.get("opens_by") or entry.get("open_at"):
            meal_name = meal_name or name
    if from_model:
        ranking = named.get("ranking") if named.get("ranking") in RANKINGS else "relevance"
        position = named.get("price_position") if named.get("price_position") in settings["price_positions"] else \
            "budget" if named.get("budget") is True else None
    else:
        ranking = next((kind for kind, terms in settings["ranking_terms"].items()
                        if _pattern(terms).search(question)), "relevance")
        position = "budget" if _pattern(settings["budget_terms"]).search(question) else None
    bands = list(price_tiers())
    price_bands = tuple(bands.index(tier) for tier in settings["price_positions"].get(position, []))
    return Intent(
        category=next((name for name in settings["categories"] if name in chosen), None),
        types=tuple(dict.fromkeys(types)), venues=tuple(dict.fromkeys(venues)),
        related=tuple(value for value in dict.fromkeys(related) if value not in types),
        ambiance=tuple(wanted["ambiance"].items()), segments=tuple(wanted["segments"].items()),
        facilities=tuple(wanted["facilities"].items()), opens_by=opens_by,
        open_at=tuple(dict.fromkeys(open_at)), meal_name=meal_name,
        day=named.get("day") if named.get("day") in WEEKDAYS else None,
        price_bands=price_bands, ranking=ranking,
        # A tag the request itself asks for never counts against it.
        conflicts=tuple(value for value in dict.fromkeys(conflicts)
                        if value not in wanted["ambiance"] and value not in wanted["segments"]),
        own_review_floor=any(found[1] != DEFAULT_MIN_REVIEWS for found in REVIEW_FLOOR.finditer(cypher)))


# Two wishes no one place can meet ("cheap and expensive", "quiet and lively"), as (kind, first, second).
def clashing_wishes(named: dict | None) -> tuple[str, str, str] | None:
    named = named if isinstance(named, dict) else {}
    return _clashing_prices(named) or _clashing_moods(named)


def _clashing_prices(named: dict) -> tuple[str, str, str] | None:
    settings = _policy()
    levels = [level for level in dict.fromkeys(("budget" if named.get("budget") is True else None,
                                                named.get("price_position")))
              if level in settings["price_positions"]]
    if len(levels) < 2:
        return None
    bands = list(price_tiers())
    first, second = ([bands.index(tier) for tier in settings["price_positions"][level]] for level in levels)
    # This far apart, a place at one level has no fit for the other.
    apart = min(abs(one - other) for one in first for other in second)
    return ("price", levels[0], levels[1]) if apart >= settings["price_tier_steps"] else None


def _clashing_moods(named: dict) -> tuple[str, str, str] | None:
    wishes = _policy()["preferences"]
    asked = [name for name in dict.fromkeys(named.get("preferences") or []) if name in wishes]
    core = {name: {tag for tag, weight in wishes[name]["ambiance"].items() if weight >= 1} for name in asked}
    against = {name: set(wishes[name].get("conflicts", {}).get("ambiance", [])) for name in asked}
    for index, first in enumerate(asked):
        for second in asked[index + 1:]:
            if against[first] & core[second] and against[second] & core[first]:
                return "mood", first, second
    return None


REQUIRED = re.compile(r"\b(?:only|must|need|needs|has to|have to)\b", re.IGNORECASE)


# Mood and customer filters the query model wrote anyway become true, so the ranking, not the filter, decides.
def without_soft_filters(cypher: str, intent: Intent, question: str) -> str:
    values = [*dict(intent.ambiance), *dict(intent.segments)]
    if not values or REQUIRED.search(question):
        return cypher
    choice = "|".join(re.escape(value) for value in values)
    cypher = re.sub(rf"'(?:{choice})'\s+IN\s+(?:coalesce\(\s*)?\w+\.(?:ambiance|target_segment)(?:\s*,\s*\[\s*\]\s*\))?",
                    "true", cypher)
    return re.sub(r"\w+\.(?:ambiance|target_segment)\s+IS\s+NOT\s+NULL", "true", cypher)


def _minutes(clock: str) -> int:
    hour, minute = clock.split(":")
    return int(hour) * 60 + int(minute)


# First opening time in today's hours ("07:00-15:00, 18:00-22:00" opens at 7:00); 0 when open all day.
def opens_at(hours: Any) -> int | None:
    if hours == "open 24 hours":
        return 0
    found = re.search(r"(\d{1,2}):(\d{2})\s*[-–]", hours) if isinstance(hours, str) else None
    return int(found[1]) * 60 + int(found[2]) if found else None


def _clip(value: float) -> float:
    return max(0.0, min(1.0, value))


def _words(value: str) -> str:
    return value.replace("_", " ")


def _list(value: Any) -> list:
    items = value if isinstance(value, list) else value.split(",") if isinstance(value, str) else []
    return [str(item).strip().replace(" ", "_") for item in items if str(item).strip()]


_prior: list[float] = []


# PJ's average rating, read once; a failed read falls back without being kept.
def _prior_rating() -> float:
    if not _prior:
        result = execute_cypher(PJ_RATING, {}, purpose="PJ average rating")
        mean = result.records[0].get("mean") if result.status == "success" and result.records else None
        if not isinstance(mean, (int, float)):
            return FALLBACK_PRIOR
        _prior.append(float(mean))
    return _prior[0]


# Bayesian average: few reviews pull the rating towards PJ's average, so 5.0 from 2 reviews is not "the best".
def bayesian_rating(row: dict[str, Any]) -> float | None:
    rating, reviews = row.get("average_rating"), row.get("review_count")
    if not isinstance(rating, (int, float)):
        return None
    reviews = reviews if isinstance(reviews, int) else 0
    prior = _policy()["prior_reviews"]
    return (reviews * rating + prior * _prior_rating()) / (reviews + prior)


def _kind(row: dict[str, Any], intent: Intent) -> str:
    kind = row.get("restaurant_type")
    if kind in intent.types or (kind is None and row.get("venue_type") in intent.venues):
        return "exact"
    if kind not in intent.related:
        return "other"
    return "exact" if _names_the_kind(row, intent.category) else "related"


# A related place named like the kind ("Dough! Bakery & Cafe") counts as that kind.
def _names_the_kind(row: dict[str, Any], category: str | None) -> bool:
    entry = _policy()["categories"].get(category or "")
    if not entry:
        return False
    terms = "|".join(re.escape(term) for term in sorted(entry["terms"], key=len, reverse=True))
    cuisines = {str(name).casefold() for name in row.get("cuisines") or []}
    return bool(re.search(rf"(?<!\w)(?:{terms})(?!\w)", str(row.get("restaurant_name") or ""), re.IGNORECASE)) \
        or _words(category).casefold() in cuisines


TAG_SHARES = {
    "ambiance": "MATCH (r:Restaurant {counted_as_open: true})-[:HAS_PROFILE]->(bp:BusinessProfile) "
                "UNWIND coalesce(bp.ambiance, []) AS tag RETURN tag, count(DISTINCT r) AS places",
    "segments": "MATCH (r:Restaurant {counted_as_open: true})-[:HAS_PROFILE]->(bp:BusinessProfile) "
                "UNWIND coalesce(bp.target_segment, []) AS tag RETURN tag, count(DISTINCT r) AS places",
    "facilities": "MATCH (r:Restaurant {counted_as_open: true})-[:HAS_FACILITY]->(f:Facility) "
                  "RETURN f.name AS tag, count(DISTINCT r) AS places",
}
OPEN_PLACES = "MATCH (r:Restaurant {counted_as_open: true}) RETURN count(r) AS places"
_shares: dict[str, dict[str, float]] = {}


# Share of open places holding each tag, read once from the graph.
def _tag_shares() -> dict[str, dict[str, float]]:
    if not _shares:
        total = execute_cypher(OPEN_PLACES, {}, purpose="open places")
        places = total.records[0].get("places") if total.status == "success" and total.records else None
        if not places:
            return {}
        found = {}
        for group, query in TAG_SHARES.items():
            result = execute_cypher(query, {}, purpose=f"{group} shares")
            if result.status != "success":
                return {}
            found[group] = {row["tag"]: row["places"] / places for row in result.records if row.get("tag")}
        _shares.update(found)
    return _shares


# Rarer tags say more: one held by specific_share of places or fewer counts fully.
def specificity(group: str, tag: str) -> float:
    share = _tag_shares().get(group, {}).get(tag)
    if not share:
        return 1.0
    settings = _policy()
    rarity = _clip(math.log(1 / share) / math.log(1 / settings["specific_share"]))
    # A requested tag never counts below specificity_floor, however common.
    floor = settings["specificity_floor"]
    return floor + (1 - floor) * rarity


def _combined(strengths: list[float]) -> float:
    # Matched tags add up towards 1: 0.6 and 0.5 make 0.8.
    return 1 - math.prod(1 - _clip(value) for value in strengths)


# Score (0-100), request fit (0-1) and reasons; a missing attribute scores 0.
def _score(row: dict[str, Any], intent: Intent, kind: str) -> tuple[float, float | None, list[str]]:
    settings = _policy()
    weights = settings["weights"]
    # A name-guessed profile counts for nothing; Google facilities always count fully.
    profiled = not row.get("profile_is_a_guess")
    trust = settings["evidence"].get(row.get("evidence_level") or "high", 1.0) if profiled else 0.0
    parts: list[tuple[float, float]] = []
    fit_parts: list[tuple[float, float]] = []
    reasons: list[str] = []
    if intent.types:
        parts.append((weights["category"], {"exact": 1.0, "related": 0.5}.get(kind, 0.0)))
        if kind == "exact" and row.get("restaurant_type"):
            reasons.append(f"a {_words(row['restaurant_type'])}")
    tags = {"ambiance": _list(row.get("ambiance")), "segments": _list(row.get("good_for"))}
    against = _combined([specificity(group, value) * trust for group in tags for value in tags[group]
                         if value in intent.conflicts])
    keep = 1 - settings["conflict_penalty"] * against
    if intent.ambiance:
        wanted = dict(intent.ambiance)
        found = [value for value in tags["ambiance"] if value in wanted] if profiled else []
        value = _combined([wanted[tag] * specificity("ambiance", tag) * trust for tag in found]) * keep
        parts.append((weights["ambiance"], value))
        fit_parts.append((weights["ambiance"], value))
        if found:
            reasons.append(f"described as {' and '.join(_words(value) for value in found)}")
    if intent.segments or intent.facilities or intent.opens_by or intent.open_at:
        groups, named = dict(intent.segments), dict(intent.facilities)
        segments = [value for value in tags["segments"] if value in groups] if profiled else []
        # Facility names keep their spaces ("Kids Menu"); only profile tags use underscores.
        listed = row.get("facilities") if isinstance(row.get("facilities"), list) else []
        facilities = [value for value in listed if value in named]
        if intent.opens_by or intent.open_at:
            # A meal tag on a place that is not open for it counts for little.
            served, said = meal_served(row, intent)
            suits = (1.0 if served and facilities else 0.8 if served else 0.3 if facilities else 0.0) * keep
            if served:
                reasons.append(said)
        else:
            suits = _combined([*(groups[tag] * specificity("segments", tag) * trust for tag in segments),
                               *(named[tag] * specificity("facilities", tag) for tag in facilities)]) * keep
        parts.append((weights["suitability"], suits))
        fit_parts.append((weights["suitability"], suits))
        if facilities:
            reasons.append("Google lists " + " and ".join(facilities))
        if segments:
            reasons.append(f"described as suiting {' and '.join(_words(value) for value in segments)}")
    distance = row.get("distance_m")
    if isinstance(distance, (int, float)) and not isinstance(distance, bool):
        radius = policy("proximity")["default_radius_meters"]
        parts.append((weights["distance"], _clip(1 - distance / radius)))
    rated = bayesian_rating(row)
    reviews = row.get("review_count") if isinstance(row.get("review_count"), int) else 0
    # Rating earns from rating_scale low (nothing) to high (full); popularity is full at full_reviews, on a log scale.
    low, high = settings["rating_scale"]["low"], settings["rating_scale"]["high"]
    parts.append((weights["rating"], _clip((rated - low) / (high - low)) if rated else 0.0))
    parts.append((weights["reviews"], _clip(math.log10(1 + reviews) / math.log10(1 + settings["full_reviews"]))))
    if intent.price_bands:
        # Fits fully in a wanted tier and loses 1/price_tier_steps per tier away; an unpriced place earns nothing.
        steps = tiers_away(row, intent)
        parts.append((weights["price"], _clip(1 - steps / settings["price_tier_steps"]) if steps is not None else 0.0))
        price = row.get("average_price")
        if steps == 0 and isinstance(price, (int, float)):
            reasons.append(f"around {money_label(price, 'MYR')} per person (estimated)")
    total = sum(weight for weight, _ in parts)
    score = 100 * sum(weight * value for weight, value in parts) / total if total else 0.0
    fit_total = sum(weight for weight, _ in fit_parts)
    fit = sum(weight * value for weight, value in fit_parts) / fit_total if fit_total else None
    return score, fit, reasons


def _clock(minute: int) -> str:
    return time_label(minute // 60, minute % 60)


def meal_time(row: dict[str, Any], intent: Intent) -> tuple[bool | None, str | None]:
    if not (intent.opens_by or intent.open_at):
        return None, None
    day = on_day(intent.day, now_local())
    when = response("meal_time.on_day", day=intent.day.capitalize()) if intent.day else response("meal_time.today")
    hours, meal = hours_on(row, day), intent.meal_name
    if isinstance(hours, str) and hours.strip().lower() == "closed":
        return False, response("meal_time.closed_on", when=when)
    opens = opens_at(hours)
    if intent.opens_by and opens is not None and opens > intent.opens_by:
        return False, response("meal_time.opens_late", time=_clock(opens), meal=meal, when=when)
    known = opens is not None or not intent.opens_by
    for minute in intent.open_at:
        moment = day.replace(hour=minute // 60, minute=minute % 60, second=0, microsecond=0)
        state = open_now(hours, moment, _yesterday(row.get("weekly_hours"), moment))
        if state is False:
            return False, response("meal_time.closed_then", time=_clock(minute), meal=meal, when=when)
        known = known and state is True
    if not known:
        return None, None
    if opens == 0:
        return True, response("meal_time.open_all_day", when=when)
    if intent.open_at:
        return True, response("meal_time.open_then", time=_clock(intent.open_at[0]), when=when)
    return True, response("meal_time.opens_by", time=_clock(opens), when=when)


# 0 budget, 1 mid, 2 upscale, 3 luxury (the graph's tiers, cheapest first), from the tier or else the average price;
# unpriced places come last.
def price_band(row: dict[str, Any]) -> int:
    tiers = price_tiers()
    if row.get("price_tier") in tiers:
        return list(tiers).index(row["price_tier"])
    price = row.get("average_price")
    if isinstance(price, (int, float)) and not isinstance(price, bool):
        return max(index for index, start in enumerate(tiers.values()) if price >= start)
    return len(tiers)


# How many tiers a place is from the nearest one the user asked for; None when it has no price.
def tiers_away(row: dict[str, Any], intent: Intent) -> int | None:
    band = price_band(row)
    return None if band == len(price_tiers()) or not intent.price_bands else \
        min(abs(band - wanted) for wanted in intent.price_bands)


def _asked_range(intent: Intent) -> tuple[float, float]:
    starts = list(price_tiers().values())
    ends = [*starts[1:], math.inf]
    return min(starts[band] for band in intent.price_bands), max(ends[band] for band in intent.price_bands)


def _price_gap(row: dict[str, Any], intent: Intent) -> float:
    price = row.get("average_price")
    if not isinstance(price, (int, float)) or isinstance(price, bool):
        return math.inf
    start, end = _asked_range(intent)
    return max(start - price, price - end, 0.0)


def _outside_price(row: dict[str, Any], intent: Intent) -> str | None:
    price = row.get("average_price")
    start, end = _asked_range(intent)
    if not isinstance(price, (int, float)) or isinstance(price, bool) or start <= price < end:
        return None
    money = {"start": money_label(start, "MYR"), "end": money_label(end, "MYR") if end != math.inf else ""}
    span = response("price_asked.under" if not start else "price_asked.from" if end == math.inf
                    else "price_asked.between", **money)
    return response("price_asked.above" if price >= end else "price_asked.below", range=span)


# Fit groups come first, so a popular weak match never outranks a strong one.
def fit_tier(fit: float | None) -> int:
    if fit is None:
        return 0
    tiers = _policy()["fit_tiers"]
    return 2 if fit >= tiers["strong"] else 1 if fit >= tiers["some"] else 0


# Google's features for a place list the meals it serves: features without this meal mean it doesn't, whatever its hours.
def meal_listed(row: dict[str, Any], intent: Intent) -> bool | None:
    meals = {name for entry in _policy()["preferences"].values() if entry.get("opens_by") or entry.get("open_at")
             for name in entry["facilities"]}
    wanted = meals & set(dict(intent.facilities))
    listed = row.get("facilities") if isinstance(row.get("facilities"), list) else []
    return bool(wanted.intersection(listed)) if wanted and listed else None


# Whether the place serves the meal asked, and why: Google's meal list first, then its hours.
def meal_served(row: dict[str, Any], intent: Intent) -> tuple[bool | None, str | None]:
    if meal_listed(row, intent) is False:
        return False, response("meal_time.not_listed", meal=intent.meal_name)
    return meal_time(row, intent)


def _explicit_key(row: dict[str, Any], intent: Intent) -> float:
    ranking = intent.ranking
    if ranking == "distance":
        distance = row.get("distance_m")
        return distance if isinstance(distance, (int, float)) else math.inf
    if ranking == "popularity":
        return -(row.get("review_count") or 0)
    if ranking == "rating":
        rated = row.get("average_rating") if intent.own_review_floor else bayesian_rating(row)
        return -rated if isinstance(rated, (int, float)) else math.inf
    if ranking == "price":
        price = row.get("average_price")
        return price if isinstance(price, (int, float)) else math.inf
    if ranking == "closing":
        closes = closes_at(hours_on(row, on_day(intent.day, now_local())))
        return -closes if closes is not None else math.inf
    return 0.0


# One branch per brand: chains otherwise fill the list with the same place.
def _one_per_brand(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen, kept = set(), []
    for row in rows:
        brand = str(row.get("brand") or str(row.get("restaurant_name") or "").split(" - ")[0]).strip().casefold()
        if brand and brand in seen:
            continue
        seen.add(brand)
        kept.append(row)
    return kept


# Best matches first, then up to max_alternatives related places, each labelled; unrelated kinds are dropped
# unless nothing else is left. An explicit ranking (most popular, cheapest) orders by its metric instead of the score.
def rank_for_intent(rows: list[dict[str, Any]], intent: Intent, branches: bool = False,
                    later: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    # branches: the user named the restaurant, so each of its branches is an answer, not a repeat.
    # later: kinds of place that come after the others of the same fit group (cafes for a meal).
    one_each = (lambda found: found) if branches else _one_per_brand
    scored = []
    for index, row in enumerate(rows):
        kind = _kind(row, intent) if intent.types else "exact"
        score, fit, reasons = _score(row, intent, kind)
        alternative = None
        if kind != "exact":
            found = _words(row["restaurant_type"]) if row.get("restaurant_type") else "a different kind of place"
            alternative = f"{found}, not a {_words(intent.category or 'match')}"
        # Places shut for the meal go last; a price level asked is never jumped by another tier.
        served, said = meal_served(row, intent)
        steps = tiers_away(row, intent) if intent.price_bands else 0
        band = len(price_tiers()) if steps is None else steps
        gap = _price_gap(row, intent) if steps else 0.0
        order = (served is False, band, -fit_tier(fit), gap, row.get("restaurant_type") in later,
                 _explicit_key(row, intent) if intent.explicit else -score)
        # fit_tier stays so "open now first" never crosses fit groups.
        scored.append((kind, order, index, {**row, "why_it_matches": reasons, "alternative": alternative,
                                            "fit_tier": fit_tier(fit),
                                            "outside_price_asked": _outside_price(row, intent) if steps else None,
                                            "not_open_for_meal": said if served is False else None}))
    scored.sort(key=lambda item: item[1:3])
    exact = one_each([row for kind, _, _, row in scored if kind == "exact"])
    related = one_each([row for kind, _, _, row in scored if kind == "related"])
    other = one_each([row for kind, _, _, row in scored if kind == "other"])
    if not exact:
        return related + other
    return exact + related[:_policy()["max_alternatives"]]
