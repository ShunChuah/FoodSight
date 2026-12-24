import math
import re

from ..shared.config import policy

USER_REFERENCE = re.compile(r"^(?:the\s+)?(?:me|here|my|your|user(?:['’]s)?|current|device|browser|gps)(?:\b|_)", re.I)


def is_user_reference(text: object) -> bool:
    cleaned = str(text or "").strip().strip("()[]\"“”‘’'.,;: ").strip()
    return bool(cleaned) and bool(USER_REFERENCE.match(cleaned))


GENERIC_PLACES = re.compile(
    r"^(?:the\s+|a\s+|any\s+)?(?:universit(?:y|ies)|colleges?|campus(?:es)?|schools?|offices?|office buildings?|malls?|"
    r"shopping (?:malls?|centres?|centers?)|stations?|lrt|mrt|hospitals?|residential areas?|housing areas?|tourist spots?)\b",
    re.I)


DISTANCE_PATTERN = r"(?<![\w.])(-?\d+(?:\.\d+)?)\s*(km|kilomet(?:er|re)s?|m|met(?:er|re)s?)\b"


# The position a search measures from: the user's, or a place they named ("Search point: CIMB Bank (bank, in SS 2)").
POSITION = re.compile(r"(User browser coordinates|Search point: (.+?)):\s*latitude\s+(-?\d+(?:\.\d+)?),\s*"
                      r"longitude\s+(-?\d+(?:\.\d+)?)\.?", re.I)


# One line per position; several search points when the user named several places.
def _positions(context: str) -> list[re.Match]:
    lines = [line.strip() for line in (context or "").strip().splitlines() if line.strip()]
    found = [POSITION.fullmatch(line) for line in lines]
    return found if found and all(found) else []


def search_points_from_context(context: str) -> list[str]:
    return [match.group(2) for match in _positions(context) if match.group(2)]


def search_point_from_context(context: str) -> str | None:
    return next(iter(search_points_from_context(context)), None)


def coordinates_from_context(context: str) -> dict[str, float] | None:
    match = next(iter(_positions(context)), None)
    if not match:
        return None
    latitude, longitude = map(float, match.groups()[2:])
    if not (math.isfinite(latitude) and math.isfinite(longitude) and abs(latitude) <= 90 and abs(longitude) <= 180):
        return None
    return {"latitude": latitude, "longitude": longitude}


def explicit_radius_meters(query: str) -> int | None:
    numeric = re.search(DISTANCE_PATTERN, query, re.I)
    if numeric:
        return int(float(numeric[1]) * (1000 if numeric[2].lower().startswith("k") else 1))
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
             "eight": 8, "nine": 9, "ten": 10, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
             "one hundred": 100, "hundred": 100}
    spelled = re.search(r"\b(" + "|".join(sorted(words, key=len, reverse=True)) + r")\s+(km|kilomet(?:er|re)s?|m|met(?:er|re)s?)\b", query, re.I)
    return words[spelled[1].lower()] * (1000 if spelled[2].lower().startswith("k") else 1) if spelled else None


def mode_for(query: str) -> str | None:
    text = query.lower()
    modes = policy("proximity")["modes"]
    for mode in ("distance_measurement", "nearest_search", "walking_proxy", "delivery_search", "radius_search"):
        if any(re.search(rf"(?<!\w){re.escape(term)}(?!\w)", text) for term in modes[mode]["terms"]):
            return mode
    if explicit_radius_meters(text) is not None or re.search(r"\b(?:near|around|close to)\s+\S", text):
        return "radius_search"
    return None


# spot: around a place the user named (a bank), not the user.
def default_radius(query: str, spot: bool = False) -> int | None:
    settings = policy("proximity")
    mode = mode_for(query)
    if mode == "distance_measurement":
        return None
    explicit = explicit_radius_meters(query)
    if explicit is not None:
        return explicit
    if mode == "nearest_search":
        return settings["maximum_radius_meters"]
    if mode == "walking_proxy":
        return settings["walking_radius_meters"]
    if mode == "delivery_search":
        return settings["delivery_radius_meters"]
    if spot:
        return policy("search_point")["radius_meters"]
    for venue, radius in settings["venue_radius_meters"].items():
        if re.search(rf"\b{re.escape(venue)}s?\b", query, re.I):
            return radius
    return settings["default_radius_meters"]


def _time_words() -> str:
    # From the proximity policy: words after "at" that name a time, not a place.
    return "".join(f"{re.escape(word)}|" for word in policy("proximity").get("time_words", []))


PLACE_WORDS = ("near", "in", "at", "around", "within", "close to")


# The words after each "in", "near", "at"... up to punctuation; the place lookup decides where the name ends.
# before: only after these words ("near", "close to"); commas: a list's commas are kept.
def place_phrases(user_query: str, before: list[str] | tuple[str, ...] | None = None, commas: bool = False) -> list[str]:
    phrases = []
    starts = "|".join(r"\s+".join(map(re.escape, word.split())) for word in before or PLACE_WORDS)
    end = r"[?!.;:]|[^\w\s'’&/,-]" if commas else r"[?!.,;:]|[^\w\s'’&/-]"
    for match in re.finditer(rf"\b(?:{starts})\s+", user_query, flags=re.IGNORECASE):
        rest = user_query[match.end():]
        if re.match(rf"(?:{_time_words()}\d{{1,2}}(?::\d{{2}})?\s*(?:am|pm)|\d{{1,2}}:\d{{2}})\b", rest, re.I):
            continue
        phrase = " ".join(re.split(end, rest, maxsplit=1)[0].split())
        if not phrase or GENERIC_PLACES.match(phrase) or is_user_reference(phrase) \
                or re.match(r"^\d+(?:\.\d+)?\s*(?:km|m|kilometres?|kilometers?|metres?|meters?)\b", phrase, re.I):
            continue
        if explicit_radius_meters(phrase) is not None and re.match(
                r"^(?:one|two|three|four|five|six|seven|eight|nine|ten|twenty|thirty|forty|fifty|hundred)\b", phrase, re.I):
            continue
        phrases.append(phrase)
    return phrases
