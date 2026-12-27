"""Every check that decides to ask the user instead of answering (missing, ambiguous, unclear)."""

import difflib
import re
from dataclasses import dataclass, field
from typing import Any

from ...contracts import QueryPlan
from ..shared.config import policy
from ..shared.messages import response, wording
from ..shared.neo4j import execute_cypher
from . import ranking
from ..query_generation.coverage import area_choices, area_parts, coverage_reply, position_lead, short_area
from ..query_generation.cypher_generation import NEAR_KINDS, landmarks, searched_around, whole_city
from ..query_generation.gazetteer import areas_named, known_area, likely_areas, outside_place
from .graph_reads import _area_parameters, _query_time

MISSING, AMBIGUOUS, UNCLEAR = "missing", "ambiguous", "unclear"


def settings() -> dict:
    return policy("clarification")


def max_choices() -> int:
    return settings()["max_choices"]


@dataclass(frozen=True)
class Clarification:
    kind: str       # missing, ambiguous or unclear
    check: str      # which check asked, for the turn log and the evaluation report
    question: str
    options: tuple[str, ...] = ()
    # Option -> {name, exact areas}, so a tapped option is applied exactly.
    meanings: dict[str, dict] = field(default_factory=dict, compare=False)

    # Saved in the chat state for the next turn.
    def pending(self) -> dict:
        return {"check": self.check, "options": list(self.options), "meanings": self.meanings}


def _meaning(name: str, areas) -> dict:
    return {"name": name, "areas": sorted(areas)}


def _area_meanings(options) -> dict[str, dict]:
    return {option: _meaning(option, areas_named(option)) for option in options if areas_named(option)}


# The option the reply matches, or None.
def picked(pending: dict | None, reply: str) -> dict | None:
    typed = " ".join(re.sub(r"[.!?]+$", "", reply.strip()).split()).casefold()
    for option, meaning in ((pending or {}).get("meanings") or {}).items():
        if typed == " ".join(option.split()).casefold() and meaning.get("areas"):
            return meaning
    return None


# The checks that need no search results, cheapest and most certain first.
def before_search(plan: QueryPlan, has_position: bool, deadline: float | None,
                  question: str = "") -> Clarification | None:
    return clashing_wishes(plan.intent, plan.business) or unnamed_landmark(plan, has_position, deadline, question) \
        or shortened_name(plan, deadline) or broad_area(plan, has_position, deadline)


def clashing_wishes(intent: dict, business: bool = False) -> Clarification | None:
    if business or intent.get("analysis", "none") != "none":
        return None
    clash = ranking.clashing_wishes(intent)
    if not clash:
        return None
    kind, *wishes = clash
    labels = wording("clarify")["price_choice"] if kind == "price" else wording("wishes")["labels"]
    options = tuple(labels[wish][:1].upper() + labels[wish][1:] for wish in wishes)
    return Clarification(AMBIGUOUS, f"{kind} clash", response("clarify.conflict"),
                         (*options, response("clarify.one_of_each")))


def after_search(rows: list[dict[str, Any]], deadline: float | None) -> Clarification | None:
    return several_branches(rows, deadline)


# Why a search found nothing, surest first: area outside the city, unknown restaurant, unknown area name.
def after_empty(plan: QueryPlan, question: str, conversation_context: str,
                deadline: float | None) -> Clarification | None:
    return unknown_area(plan, question, conversation_context, deadline, outside_only=True) \
        or missing_place(plan, False, deadline) or unknown_area(plan, question, conversation_context, deadline)


# A clash the app can see is asked in its own words, whoever spotted it.
def from_model(question: str, options: tuple[str, ...], intent: dict | None = None,
               business: bool = False) -> Clarification:
    return clashing_wishes(intent or {}, business) or Clarification(UNCLEAR, "query model", question, tuple(options))


def area_instead_of_position() -> Clarification:
    options = area_choices()
    return Clarification(MISSING, "area instead of position", response("location.area_instead"), options,
                         _area_meanings(options))


# The user's position is outside the city and nothing is near it: the nearest areas are offered.
def area_instead_of_outside(position) -> Clarification:
    options = position.nearby or area_choices()
    question = response("location.area_outside", lead=position_lead(position), city=policy("coverage")["city"])
    return Clarification(MISSING, "position outside the city", question, options, _area_meanings(options))


def which_place(name: str, reply: str | None, options: tuple[str, ...], is_real) -> Clarification | None:
    real = tuple(option for option in options if is_real(option))
    if len(real) < 2:
        return None
    return Clarification(AMBIGUOUS, "gazetteer place", reply or response("clarify.which_place", place=name), real,
                         _area_meanings(real))


ANCHOR_PLACES = """
UNWIND $ids AS id
MATCH (r:Restaurant) WHERE r.restaurant_id = id
OPTIONAL MATCH (r)-[:LOCATED_IN]->(:Location)-[:IN_AREA]->(a:Area)
OPTIONAL MATCH (r)-[:HAS_RATING]->(rt:Rating)
RETURN r.name AS name, a.name AS area
ORDER BY coalesce(rt.total_reviews, 0) DESC
""".strip()


def several_branches(rows: list[dict[str, Any]], deadline: float | None) -> Clarification | None:
    anchors = list(dict.fromkeys(row["anchor_id"] for row in rows if row.get("anchor_id") is not None))
    if len(anchors) < 2:
        return None
    places = execute_cypher(ANCHOR_PLACES, {"ids": anchors}, timeout_seconds=_query_time(deadline),
                            purpose="named places").records
    if len(places) < 2:
        return None
    names = [place["name"] for place in places]
    options = [
        f"{place['name']} in {place['area']}" if names.count(place["name"]) > 1 and place.get("area") else place["name"]
        for place in places
    ]
    return Clarification(AMBIGUOUS, "several branches", response("clarify.several_branches"),
                         tuple(dict.fromkeys(options))[:max_choices()])


AREA_BY_PATTERN = "MATCH (a:Area) WHERE a.name =~ $value RETURN count(a) AS areas"


def _has_area(value: str, how: str, deadline: float | None) -> bool | None:
    if how != "pattern":
        return known_area(value, _query_time(deadline))
    found = execute_cypher(AREA_BY_PATTERN, {"value": value}, timeout_seconds=_query_time(deadline))
    return bool(found.records and found.records[0].get("areas")) if found.status == "success" else None


def unknown_area(plan: QueryPlan, question: str, conversation_context: str, deadline: float | None,
                 outside_only: bool = False) -> Clarification | None:
    for _, value, how in _area_parameters(plan):
        label = None if how == "pattern" else value
        outside = outside_place(label, _query_time(deadline)) if label else None
        if outside:
            coverage = coverage_reply(question, outside, conversation_context)
            return Clarification(MISSING, "unknown area", coverage.message, tuple(coverage.suggestions))
        if outside_only or _has_area(value, how, deadline) is not False:
            continue
        return area_not_found(label)
    return None


def area_not_found(name: str | None) -> Clarification:
    city, likely = policy("coverage")["city"], closest_areas(name)
    message = response("clarify.unknown_area_guess", place=name, city=city, guess=likely[0]) if name and likely \
        else response("clarify.unknown_area", place=name, city=city) if name \
        else response("clarify.unknown_area_unnamed", city=city)
    options = likely or area_choices()
    return Clarification(MISSING, "unknown area", message, options, _area_meanings(options))


def closest_areas(name: str | None) -> tuple[str, ...]:
    return tuple(dict.fromkeys(short_area(area) for area in likely_areas(name)))[:max_choices() - 1]


def already_said(question: str, options: tuple[str, ...] | list[str]) -> bool:
    asked = re.sub(r"[^a-z0-9]", "", question.lower())
    filler = set(settings()["filler_words"])
    named = 0
    for option in options or ():
        words = [word for word in re.findall(r"[a-z0-9]+", option.lower()) if word not in filler]
        named += len(words) >= 2 and all(word in asked for word in words)
    # Several options named in the question are the ambiguity itself ("Japanese Chinese food").
    return named == 1


def same_options(options: tuple[str, ...] | list[str]) -> bool:
    ignored, same = set(settings()["option_words"]), settings()["same_meaning"]
    keys = []
    for option in options or ():
        words = {same.get(word, word) for word in re.findall(r"[a-z]+", option.lower())}
        keys.append(frozenset(words - ignored - {""}))
    return any(keys[i] and keys[i] == keys[j] for i in range(len(keys)) for j in range(i + 1, len(keys)))


NAMED_PLACES = """
MATCH (t:Restaurant)
OPTIONAL MATCH (t)-[:LOCATED_IN]->(:Location)-[:IN_AREA]->(ta:Area)
WITH replace(replace(replace(toLower(t.name + ' ' + coalesce(ta.name, '')), "'", ''), '’', ''), ' ', '') AS label
WHERE all(word IN $words WHERE label CONTAINS word)
RETURN count(*) AS places
""".strip()


def _compact(word: str) -> str:
    return _compact_words(word).replace(" ", "")


def _places_called(words: list[str], deadline: float | None) -> int | None:
    found = execute_cypher(NAMED_PLACES, {"words": [_compact(word) for word in words]},
                           timeout_seconds=_query_time(deadline), purpose="named place")
    return found.records[0].get("places") if found.status == "success" and found.records else None


CALLED_LIKE = """
MATCH (t:Restaurant {counted_as_open: true})
WITH t, replace(replace(toLower(t.name), "'", ''), '’', '') AS name
WHERE all(pattern IN $patterns WHERE name =~ pattern)
OPTIONAL MATCH (t)-[:LOCATED_IN]->(:Location)-[:IN_AREA]->(a:Area)
OPTIONAL MATCH (t)-[:HAS_RATING]->(rt:Rating)
RETURN t.name AS name, a.name AS area
ORDER BY coalesce(rt.total_reviews, 0) DESC
LIMIT $limit
""".strip()


NAME_WORDS = """
MATCH (t:Restaurant)
OPTIONAL MATCH (t)-[:LOCATED_IN]->(:Location)-[:IN_AREA]->(a:Area)
RETURN toLower(t.name + ' ' + coalesce(a.name, '')) AS label
""".strip()


def _name_vocabulary(deadline: float | None) -> set[str]:
    found = execute_cypher(NAME_WORDS, {}, timeout_seconds=_query_time(deadline), purpose="name words")
    return {word for row in found.records for word in re.findall(r"[a-z0-9]+", _compact_words(row.get("label")))} \
        if found.status == "success" else set()


def _compact_words(text: Any) -> str:
    return str(text or "").lower().replace("'", "").replace("’", "")


# Asks first when the query dropped a misspelt word of the named restaurant ("vilage park").
def shortened_name(plan: QueryPlan, deadline: float | None) -> Clarification | None:
    places = (plan.intent or {}).get("places") or []
    searched = plan.parameters.get("name_words")
    if len(places) != 1 or not isinstance(searched, list) or not searched:
        return None
    dropped = set(map(_compact, places[0])) - {_compact(str(word)) for word in searched}
    if not dropped or not dropped - _name_vocabulary(deadline):
        return None
    return missing_place(plan, False, deadline)


# Typos replaced by the closest restaurant-name word ("vilage" -> "village").
def _respelt(words: list[str], deadline: float | None) -> list[str]:
    settings = policy("gazetteer")
    vocabulary = sorted(_name_vocabulary(deadline))
    return [word if word in vocabulary or len(word) < settings["fuzzy_min_length"]
            else next(iter(difflib.get_close_matches(word, vocabulary, 1, settings["fuzzy_cutoff"])), word)
            for word in map(_compact, words)]


# Restaurants named like the longest start of the typed words, most reviewed first; typos corrected if none.
def names_like(words: list[str], deadline: float | None) -> tuple[str, ...]:
    found = _names_like(words, deadline, len(words) - 1)
    if found:
        return found
    respelt = _respelt(words, deadline)
    return _names_like(respelt, deadline, len(respelt)) if respelt != list(map(_compact, words)) else ()


def _names_like(words: list[str], deadline: float | None, longest: int) -> tuple[str, ...]:
    for end in range(longest, 0, -1):
        patterns = [rf"(?s).*\b{re.escape(_compact(word))}\b.*" for word in words[:end]]
        found = execute_cypher(CALLED_LIKE, {"patterns": patterns, "limit": max_choices() - 1},
                               timeout_seconds=_query_time(deadline), purpose="named place").records
        rows = [row for row in found if row.get("name")]
        if rows:
            return tuple(dict.fromkeys(f"{row['name']} ({short_area(row.get('area'))})" if row.get("area")
                                       else row["name"] for row in rows))
    return ()


# missing: the restaurants the question names, and not one of them is in the graph ("my restaurant", a typo).
def missing_place(plan: QueryPlan, has_position: bool, deadline: float | None) -> Clarification | None:
    places = list((plan.intent or {}).get("places") or [])
    # A business question about one place names it in $name_words, the prompt's convention for a named place.
    words = plan.parameters.get("name_words")
    if not places and isinstance(words, list) and words and all(isinstance(word, str) for word in words):
        places = [words]
    if not places:
        return None
    for named in places:
        if _places_called(named, deadline) != 0:
            return None
    # Never answer for a different place without asking: offer the restaurants whose name the user's words start.
    choices = names_like(places[0], deadline) if len(places) == 1 else ()
    if choices:
        return Clarification(MISSING, "unknown place: did you mean", response("clarify.did_you_mean"), choices)
    place = " ".join(str(word).capitalize() for word in places[0])
    return Clarification(MISSING, "unknown place", response("clarify.unknown_place", place=place,
                                                            city=policy("coverage")["city"]))


NEARBY_BY_RESTAURANTS = """
MATCH (r:Restaurant {counted_as_open: true})-[:NEAR]->(np:NearbyPlace {kind: $kind})
WHERE np.name IS NOT NULL
OPTIONAL MATCH (r)-[:LOCATED_IN]->(:Location)-[:IN_AREA]->(a:Area)
WITH np, r, a
WHERE size($areas) = 0 OR any(area IN $areas WHERE toLower(a.name) CONTAINS area)
RETURN np.name AS name, count(DISTINCT r) AS restaurants
ORDER BY restaurants DESC
LIMIT $limit
""".strip()


# "the mall" is one mall the user has in mind; "a mall" or "malls" is any of them. The model names the kind
# reliably but not this difference, so the user's own article decides it.
def _one_in_mind(question: str, kind: str) -> bool:
    words = "|".join(re.escape(word) for word in settings()["one_in_mind_words"])
    return bool(re.search(rf"\b(?:{words})\s+(?:\w+\s+)?{re.escape(kind.replace('_', ' '))}\b(?!s)", question,
                          re.IGNORECASE))


# "near the mall" with no name or position: ask which, from the busiest ones in the area named.
def unnamed_landmark(plan: QueryPlan, has_position: bool, deadline: float | None,
                     question: str = "") -> Clarification | None:
    graph_kinds = [item for item in landmarks(plan.intent) if item["kind"] not in NEAR_KINDS]
    near = next((item for which in ("unnamed", "any") for item in graph_kinds if item["which"] == which), None)
    if near is None or has_position or searched_around(plan.intent):
        return None
    if near.get("which") != "unnamed" and not _one_in_mind(question, near["kind"]):
        return None
    areas = [str(area).strip().lower() for area in (plan.intent or {}).get("areas") or [] if str(area).strip()]
    rows = execute_cypher(NEARBY_BY_RESTAURANTS, {"kind": near["kind"], "limit": max_choices(), "areas": areas},
                          timeout_seconds=_query_time(deadline), purpose="nearby places").records
    names = tuple(row["name"] for row in rows if row.get("name"))
    if len(names) < 2:
        return None
    return Clarification(AMBIGUOUS, "unnamed landmark", response("clarify.vague_place", kind=near["kind"].replace("_", " ")),
                         names)


AREA_RESTAURANTS = """
MATCH (r:Restaurant {counted_as_open: true})-[:LOCATED_IN]->(:Location)-[:IN_AREA]->(a:Area)
WHERE toLower(a.name) CONTAINS toLower($value)
RETURN a.name AS area, count(r) AS restaurants
""".strip()


# ambiguous: an area name that covers several neighbourhoods ("Damansara": Damansara Utama, Kota Damansara...).
# The neighbourhoods are the names in brackets of each graph Area; a section code ("SS 2") is always one area.
def broad_area(plan: QueryPlan, has_position: bool, deadline: float | None) -> Clarification | None:
    # A named restaurant's own branches settle the area (after_search asks if several match), so never ask first.
    if (plan.intent or {}).get("places"):
        return None
    for value in (plan.intent or {}).get("areas") or []:
        wanted = str(value).strip().lower()
        if not wanted or whole_city(wanted):
            continue
        rows = execute_cypher(AREA_RESTAURANTS, {"value": wanted}, timeout_seconds=_query_time(deadline),
                              purpose="area check").records
        # Whole words only.
        asked = set(_words(wanted))
        places: dict[str, int] = {}
        areas: dict[str, set[str]] = {}
        for row in rows:
            area = str(row.get("area") or "")
            code, parts = area_parts(area)
            if asked <= set(_words(code)):
                places = {}
                break
            for name in parts:
                if asked and asked <= set(_words(name)):
                    places[name] = places.get(name, 0) + (row.get("restaurants") or 0)
                    areas.setdefault(name, set()).add(area)
        if len(places) < 2 or any(name.lower() == wanted for name in places):
            continue
        # Skip a choice whose areas a busier one already covers.
        busiest, covered = [], set()
        for name in sorted(places, key=places.get, reverse=True):
            if not areas[name] <= covered and len(busiest) < max_choices() - 1:
                busiest.append(name)
                covered |= areas[name]
        if len(busiest) < 2:
            continue
        label = str(value).strip()
        whole = response("clarify.whole_area", place=label)
        meanings = {name: _meaning(name, areas[name]) for name in busiest}
        meanings[whole] = _meaning(label, set().union(*areas.values()))
        return Clarification(AMBIGUOUS, "broad area", response("clarify.broad_area", place=label),
                             (*busiest, whole), meanings)
    return None


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())
