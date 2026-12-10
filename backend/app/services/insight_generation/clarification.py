"""FR-50: check whether a question has missing, ambiguous or unclear information before answering it.

Each check returns a Clarification or None. It reads what the query model extracted from the question (intent
areas, places and near) or the knowledge graph, never the text of the generated Cypher, so a new way of writing a
query cannot fool it.

- missing: something the answer needs is not known. A named restaurant that is not in the graph (missing_place),
  an area that does not exist (graph_reads._unknown_area_question), the user's position for "near me", or an
  area when they refused to share it (pipeline).
- ambiguous: what the user named fits several things in the graph. Several branches with one name
  (graph_reads._anchor_question), an area name that covers several neighbourhoods (broad_area), a landmark the
  user means but does not name (unnamed_landmark).
- unclear: the request itself can mean different things, or asks for things no one place can be. The query model
  reports it in its ambiguity field and the app decides (cypher_generation._read_reply).
"""

import re
from dataclasses import dataclass
from typing import Any

from ...contracts import QueryPlan
from ..shared.config import policy
from ..shared.messages import response
from ..shared.neo4j import execute_cypher
from ..query_generation.coverage import short_area
from .graph_reads import _anchor_question, _query_time, _unknown_area_question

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
    asked = _anchor_question(rows, deadline)
    return Clarification(AMBIGUOUS, "several branches", asked[0], tuple(asked[1])) if asked else None


# The checks that only make sense once the search found nothing: the data decides, so a name the model wrote with
# extra words ("village park nasi lemak") is never questioned while the search itself finds the place.
def after_empty(plan: QueryPlan, question: str, conversation_context: str,
                deadline: float | None) -> Clarification | None:
    asked = _unknown_area_question(plan, deadline, question, conversation_context)
    if asked:
        return Clarification(MISSING, "unknown area", asked[0], tuple(asked[1]))
    return missing_place(plan, False, deadline)


def from_model(question: str, options: tuple[str, ...]) -> Clarification:
    return Clarification(UNCLEAR, "query model", question, tuple(options))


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
    return Clarification(MISSING, "unknown place", response("clarify.unknown_place"))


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


# The covered city itself ("Petaling Jaya", "PJ") is the whole coverage, not an area to narrow down.
def _whole_city(value: str) -> bool:
    city = policy("coverage")["city"].lower()
    return value in (city, "".join(word[0] for word in city.split()))


# ambiguous: an area name that covers several neighbourhoods ("Damansara": Damansara Utama, Kota Damansara...).
# The neighbourhoods are the names in brackets of each graph Area; a section code ("SS 2") is always one area.
def broad_area(plan: QueryPlan, has_position: bool, deadline: float | None) -> Clarification | None:
    for value in (plan.intent or {}).get("areas") or []:
        wanted = str(value).strip().lower()
        if not wanted or _whole_city(wanted):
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
