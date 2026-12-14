"""FR-50: every check that decides to ask the user instead of answering (missing, ambiguous, unclear)."""

import re
from dataclasses import dataclass
from typing import Any

from ...contracts import QueryPlan
from ..shared.config import policy
from ..shared.messages import response
from ..shared.neo4j import execute_cypher
from ..query_generation.coverage import area_choices, coverage_reply, short_area
from ..query_generation.cypher_generation import whole_city
from ..query_generation.gazetteer import known_area, outside_place
from .graph_reads import _area_parameters, _query_time

MISSING, AMBIGUOUS, UNCLEAR = "missing", "ambiguous", "unclear"
MAX_CHOICES = 4


@dataclass(frozen=True)
class Clarification:
    kind: str       # missing, ambiguous or unclear (FR-50)
    check: str      # which check asked, for the turn log and the evaluation report
    question: str
    options: tuple[str, ...] = ()


# The checks that need no search results, cheapest and most certain first.
def before_search(plan: QueryPlan, has_position: bool, deadline: float | None,
                  question: str = "") -> Clarification | None:
    return unnamed_landmark(plan, has_position, deadline, question) or broad_area(plan, has_position, deadline)


def after_search(rows: list[dict[str, Any]], deadline: float | None) -> Clarification | None:
    return several_branches(rows, deadline)


# Why a search found nothing, surest first: area outside the city, unknown restaurant, unknown area name.
def after_empty(plan: QueryPlan, question: str, conversation_context: str,
                deadline: float | None) -> Clarification | None:
    return unknown_area(plan, question, conversation_context, deadline, outside_only=True) \
        or missing_place(plan, False, deadline) or unknown_area(plan, question, conversation_context, deadline)


def from_model(question: str, options: tuple[str, ...]) -> Clarification:
    return Clarification(UNCLEAR, "query model", question, tuple(options))


def area_instead_of_position() -> Clarification:
    return Clarification(MISSING, "area instead of position", response("location.area_instead"), area_choices())


def which_place(name: str, reply: str | None, options: tuple[str, ...], is_real) -> Clarification | None:
    real = tuple(option for option in options if is_real(option))
    if len(real) < 2:
        return None
    return Clarification(AMBIGUOUS, "gazetteer place", reply or response("clarify.which_place", place=name), real)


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
                         tuple(dict.fromkeys(options))[:MAX_CHOICES])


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
        city = policy("coverage")["city"]
        message = response("clarify.unknown_area", place=label, city=city) if label \
            else response("clarify.unknown_area_unnamed", city=city)
        return Clarification(MISSING, "unknown area", message, area_choices())
    return None


FILLER_WORDS = {"the", "a", "an", "one", "branch", "outlet", "in", "at", "yes", "no", "please", "that"}


def already_said(question: str, options: tuple[str, ...] | list[str]) -> bool:
    asked = re.sub(r"[^a-z0-9]", "", question.lower())
    named = 0
    for option in options or ():
        words = [word for word in re.findall(r"[a-z0-9]+", option.lower()) if word not in FILLER_WORDS]
        named += len(words) >= 2 and all(word in asked for word in words)
    # Several options named in the question are the ambiguity itself ("Japanese Chinese food").
    return named == 1


OPTION_WORDS = {"i", "mean", "want", "option", "options", "place", "places", "restaurant", "restaurants", "one",
                "each", "a", "an", "the", "and", "or", "for", "of", "to", "with", "food", "please", "just", "both"}
SAME_MEANING = {"budget": "cheap", "affordable": "cheap", "inexpensive": "cheap", "cheaper": "cheap",
                "premium": "expensive", "pricey": "expensive", "luxury": "expensive", "upscale": "expensive",
                "fine": "expensive", "dining": "", "high": "expensive", "end": ""}


def same_options(options: tuple[str, ...] | list[str]) -> bool:
    keys = []
    for option in options or ():
        words = {SAME_MEANING.get(word, word) for word in re.findall(r"[a-z]+", option.lower())}
        keys.append(frozenset(words - OPTION_WORDS - {""}))
    return any(keys[i] and keys[i] == keys[j] for i in range(len(keys)) for j in range(i + 1, len(keys)))


NAMED_PLACES = """
MATCH (t:Restaurant)
OPTIONAL MATCH (t)-[:LOCATED_IN]->(:Location)-[:IN_AREA]->(ta:Area)
WITH replace(replace(replace(toLower(t.name + ' ' + coalesce(ta.name, '')), "'", ''), '’', ''), ' ', '') AS label
WHERE all(word IN $words WHERE label CONTAINS word)
RETURN count(*) AS places
""".strip()


def _compact(word: str) -> str:
    return word.lower().replace("'", "").replace("’", "").replace(" ", "")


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


# Restaurants whose name has the longest start of what was typed as whole words ("village park nasi lemak" ->
# Village Park; "my" inside "Salmy" is no match), most-reviewed first, as "Name (area)" choices.
def names_like(words: list[str], deadline: float | None) -> tuple[str, ...]:
    for end in range(len(words) - 1, 0, -1):
        patterns = [rf"(?s).*\b{re.escape(_compact(word))}\b.*" for word in words[:end]]
        found = execute_cypher(CALLED_LIKE, {"patterns": patterns, "limit": MAX_CHOICES - 1},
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
RETURN np.name AS name, count(r) AS restaurants
ORDER BY restaurants DESC
LIMIT $limit
""".strip()


# "the mall" is one mall the user has in mind; "a mall" or "malls" is any of them. The model names the kind
# reliably but not this difference, so the user's own article decides it.
def _one_in_mind(question: str, kind: str) -> bool:
    return bool(re.search(rf"\bthe\s+(?:\w+\s+)?{re.escape(kind.replace('_', ' '))}\b(?!s)", question, re.IGNORECASE))


# ambiguous: "near the mall" means one mall the user has in mind; with no name and no position, ask which one,
# offering the places of that kind with the most restaurants around them.
def unnamed_landmark(plan: QueryPlan, has_position: bool, deadline: float | None,
                     question: str = "") -> Clarification | None:
    near = (plan.intent or {}).get("near") or {}
    if near.get("which") in ("none", "named", None) or has_position:
        return None
    if near.get("which") != "unnamed" and not _one_in_mind(question, near["kind"]):
        return None
    rows = execute_cypher(NEARBY_BY_RESTAURANTS, {"kind": near["kind"], "limit": MAX_CHOICES},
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
        places: dict[str, int] = {}
        for row in rows:
            code, _, inside = str(row.get("area") or "").partition(" (")
            if wanted in code.lower():
                places = {}
                break
            for name in (part.strip() for part in inside.rstrip(")").split(",")):
                if wanted in name.lower():
                    places[name] = places.get(name, 0) + (row.get("restaurants") or 0)
        if len(places) < 2 or any(name.lower() == wanted for name in places):
            continue
        busiest = sorted(places, key=places.get, reverse=True)[:MAX_CHOICES - 1]
        label = str(value).strip()
        return Clarification(AMBIGUOUS, "broad area", response("clarify.broad_area", place=label),
                             (*busiest, response("clarify.whole_area", place=label)))
    return None
