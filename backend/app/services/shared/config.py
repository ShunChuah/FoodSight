# Search policy from query_assumptions.json, read once per process: restart after editing it.

import json
import os
from datetime import timedelta, timezone, tzinfo
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

load_dotenv()

PROXIMITY_MODES = {"radius_search", "nearest_search", "walking_proxy", "distance_measurement", "delivery_search"}
# Malaysia has no daylight saving, so a fixed +08:00 is exact if the timezone database is missing.
MALAYSIA_TIME = timezone(timedelta(hours=8), "MYT")


# The containers run on UTC, so opening hours and dates always use this zone.
@lru_cache(maxsize=1)
def app_timezone() -> tzinfo:
    name = os.getenv("APP_TIMEZONE", "Asia/Kuala_Lumpur").strip() or "Asia/Kuala_Lumpur"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        try:
            return ZoneInfo("Asia/Kuala_Lumpur")
        except ZoneInfoNotFoundError:
            return MALAYSIA_TIME


def get_query_assumptions_path() -> Path:
    path = Path(os.getenv("QUERY_ASSUMPTIONS_PATH", "app/knowledge_graph/query_assumptions.json"))
    return path if path.is_absolute() else Path(__file__).resolve().parents[3] / path


@lru_cache(maxsize=1)
def load_query_assumptions() -> dict:
    path = get_query_assumptions_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        _validate(data)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f"Invalid query assumptions at {path}: {exc}") from exc
    return data


def policy(section: str) -> dict:
    return load_query_assumptions()["policy"][section]


def _positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _names(value: object) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(name, str) and name.strip() for name in value)


def _validate(data: dict) -> None:
    if data["version"] != 1:
        raise ValueError("unsupported version")
    settings = data["policy"]
    coverage = settings["coverage"]
    city = coverage["city"]
    if not isinstance(city, str) or not city.strip():
        raise ValueError("coverage.city must name a supported city")
    if not _names(coverage["popular_areas"]):
        raise ValueError("coverage.popular_areas must list area names")
    gazetteer = settings["gazetteer"]
    if not all(isinstance(short, str) and isinstance(full, str) for short, full in gazetteer["abbreviations"].items()):
        raise ValueError("gazetteer.abbreviations must map short forms to words")
    for key in ("max_candidates", "max_name_words", "nearby_areas", "fuzzy_min_length"):
        if not _positive_int(gazetteer[key]):
            raise ValueError(f"gazetteer.{key} must be a positive integer")
    if not all(isinstance(kind, str) and _names(kind_words) for kind, kind_words in gazetteer["kind_words"].items()):
        raise ValueError("gazetteer.kind_words must list words for each kind")
    if not _names(gazetteer["settlement_words"]):
        raise ValueError("gazetteer.settlement_words must list words")
    cutoff = gazetteer["fuzzy_cutoff"]
    if isinstance(cutoff, bool) or not isinstance(cutoff, (int, float)) or not 0 < cutoff < 1:
        raise ValueError("gazetteer.fuzzy_cutoff must be between 0 and 1")
    point = settings["search_point"]
    if not all(_names(point[key]) for key in ("area_kinds", "join_words")):
        raise ValueError("search_point.area_kinds and join_words must list words")
    if not all(_positive_int(point[key]) for key in ("radius_meters", "same_spot_m", "between_extra_m")):
        raise ValueError("search_point.radius_meters, same_spot_m and between_extra_m must be positive whole numbers")
    reads = settings["graph_reads"]
    floor = reads["min_attempt_seconds"]
    if not _positive_int(reads["attempts"]) or isinstance(floor, bool) or not isinstance(floor, (int, float)) or floor <= 0:
        raise ValueError("graph_reads.attempts must be a positive whole number and min_attempt_seconds above 0")

    alternatives = settings["alternatives"]
    if not isinstance(alternatives["enabled"], bool):
        raise ValueError("alternatives.enabled must be boolean")
    for key, maximum in (("maximum_attempts", 5), ("result_limit", 25)):
        if not _positive_int(alternatives[key]) or alternatives[key] > maximum:
            raise ValueError(f"alternatives.{key} must be between 1 and {maximum}")
    budget = alternatives["time_budget_seconds"]
    if isinstance(budget, bool) or not isinstance(budget, (float, int)) or not 0 < budget <= 4:
        raise ValueError("alternatives.time_budget_seconds must be in (0, 4]")

    limits = settings["results"]
    for key in ("default_limit", "discovery_limit", "maximum_limit", "place_cards"):
        if not _positive_int(limits[key]):
            raise ValueError(f"policy.results.{key} must be a positive integer")
    if not max(limits["default_limit"], limits["discovery_limit"]) <= limits["maximum_limit"] <= 25:
        raise ValueError("result defaults must fit maximum_limit (safety ceiling: 25)")

    proximity = settings["proximity"]
    radii = ("default_radius_meters", "delivery_radius_meters", "walking_radius_meters",
             "minimum_radius_meters", "maximum_radius_meters")
    for key in radii:
        if not _positive_int(proximity[key]):
            raise ValueError(f"policy.proximity.{key} must be a positive integer")
    low, high = proximity["minimum_radius_meters"], proximity["maximum_radius_meters"]
    for value in [proximity[key] for key in radii[:3]] + list(proximity["venue_radius_meters"].values()):
        if not low <= value <= high <= 50000:
            raise ValueError("radius defaults must fit configured bounds (safety ceiling: 50000m)")
    steps = alternatives["automatic_radius_steps_meters"]
    if not steps or any(not _positive_int(v) or not low <= v <= high for v in steps) or steps != sorted(set(steps)):
        raise ValueError("alternatives.automatic_radius_steps_meters must increase within proximity bounds")
    modes = proximity["modes"]
    if set(modes) != PROXIMITY_MODES:
        raise ValueError("proximity.modes must define all supported spatial operations")
    if any(not isinstance(mode.get("terms"), list) or not mode["terms"]
           or any(not isinstance(term, str) or not term.strip() for term in mode["terms"]) for mode in modes.values()):
        raise ValueError("proximity mode terms must be nonempty strings")
    if not 1 <= modes["nearest_search"]["default_limit"] <= limits["maximum_limit"]:
        raise ValueError("nearest_search.default_limit must fit result bounds")

    tour = settings["tour_script"]
    if not all(isinstance(ends, list) and ends and set(ends) <= {"highest", "lowest"} for ends in tour["compare"].values()):
        raise ValueError("tour_script.compare must list highest and/or lowest for each fact")
    if isinstance(tour["retries"], bool) or not isinstance(tour["retries"], int) or not 0 <= tour["retries"] <= 2:
        raise ValueError("tour_script.retries must be 0, 1 or 2")
    if not _positive_int(tour["retry_min_seconds"]):
        raise ValueError("tour_script.retry_min_seconds must be a positive integer")

    minimum = settings["ranking"].get("rated_minimum_reviews", 0)
    if isinstance(minimum, bool) or not isinstance(minimum, int) or minimum < 0:
        raise ValueError("ranking.rated_minimum_reviews must be a whole number of reviews")

    currency = settings["price_matching"]["default_currency"]
    if currency is not None and (not isinstance(currency, str) or len(currency) != 3 or not currency.isascii()
                                 or not currency.isalpha() or not currency.isupper()):
        raise ValueError("price_matching.default_currency must be an uppercase currency code or null")
