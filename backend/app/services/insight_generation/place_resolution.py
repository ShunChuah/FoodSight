"""Turns a place name the graph has no area for into what to search, decline or ask."""

import re
from dataclasses import replace
from typing import Callable

from ...contracts import QueryPlan, RetrievalResult
from ..query_generation.coverage import OutsidePlace, coverage_reply
from ..query_generation.cypher_generation import landmarks
from ..query_generation.location import outside_named
from ..query_generation.gazetteer import (Place, area_names, areas_named, describe, known_area, places_called,
                                          spots_called, without_city, without_settlement, words)
from ..shared.config import policy
from ..shared.diagnostics import note_turn
from ..shared.messages import response
from .answer_text import area_label
from . import clarification
from .clarification import Clarification
from .graph_reads import _area_parameters, _query_time

PLACE_FACTS = ("\"{name}\" is not an area name in the graph. Known places called that (graph areas and landmarks, "
               "OpenStreetMap):\n{places}\n"
               "Decide what the user means. One place in {city} fits: query it, filtering on its area's exact name, or "
               "near the landmark by its name as written here. Several fit: clarify, with those places as options. "
               "They mean a place outside {city}: decline.")
NO_PLACE_FACTS = ("\"{name}\" is not an area in the graph, and no known place (graph landmarks, OpenStreetMap for "
                  "Selangor and Kuala Lumpur) is called that. If it is a place outside {city}, decline; otherwise "
                  "clarify which area in {city} they mean.")
LEFT_OUT_FACTS = "{places} outside {city}: leave {them} out and answer for the other places the user named."
NEAR_FACTS = ("The app finds {places} on the map and searches around {them}: list {them} in near and write the query "
              "around $latitude and $longitude instead of declining.")
NEIGHBOURHOOD_FACTS = "\"{name}\" is a neighbourhood in {city}, whatever else shares its name:\n{places}"
ONE_AREA_FACTS = ("\"{name}\" is not an area name in the graph. Known places called that (graph areas and landmarks, "
                  "OpenStreetMap):\n{places}\nEvery one of them in {city} is in the area \"{area}\": query that area, "
                  "unless the user clearly means a place outside {city}.")


def place_facts(name: str, places: list[Place]) -> str:
    city, area = policy("coverage")["city"], one_area(places)
    if area:
        return ONE_AREA_FACTS.format(name=name, places=describe(places), city=city, area=area)
    return PLACE_FACTS.format(name=name, places=describe(places), city=city) if places \
        else NO_PLACE_FACTS.format(name=name, city=city)


# The place the guard found outside the city: it only gets this far named with others, so it is left out.
def left_out_named(name: str | None) -> list[str]:
    return [" ".join(name.split())] if name and outside_named(name) else []


# Facts sent with the question about the place the guard found.
def question_facts(name: str | None, named: tuple[str, list[Place]] | None) -> str:
    left = left_out_named(name)
    if left:
        return left_out_facts(left) or ""
    return place_facts(*named) if named else neighbourhood_facts(name)


def neighbourhood_facts(name: str | None) -> str:
    areas = areas_named(name) if name else []
    if not areas or any(words(name) in (words(area), words(area.partition(" (")[0])) for area in areas):
        return ""
    return NEIGHBOURHOOD_FACTS.format(name=name, city=policy("coverage")["city"], places=describe(places_called(name)))


# A name the graph has no area for, with the places called that. A place to be near (a mall, a bank) is left to the
# query model, which lists it in near, and looked up after.
def named_place(name: str | None, deadline: float | None) -> tuple[str, list[Place]] | None:
    if not name or known_area(name, _query_time(deadline)) is not False:
        return None
    places = places_called(name)
    if any(place.inside and place.source == "landmark" for place in places) or spots_called(name):
        return None
    return (name, places) if places else None


# Places outside the city named with others: left out and the rest searched, not declined.
def outside_of(names: list[str]) -> list[str]:
    named = list(dict.fromkeys(str(name) for name in names if str(name).strip()))
    outside = [name for name in named if outside_named(name)] if len(named) > 1 else []
    return outside if len(outside) < len(named) else []


# An area the model wrote that the graph lacks: a plan with a note, an outside reply, a Clarification or None.
# resolved: the name the lookup before the model call already placed, which needs no second look.
def from_model_area(plan: QueryPlan, generate: Callable, question: str, conversation_context: str,
                    deadline: float | None, replies: dict, may_clarify: bool, resolved: str | None = None
                    ) -> tuple[QueryPlan, str | None] | RetrievalResult | Clarification | None:
    done = words(resolved) if resolved else None
    # A place to be near is looked up on its own; one outside the city named with others is left out.
    near = [item["name"] for item in landmarks(plan.intent) if item["name"]]
    skipped = {words(name) for name in [*near, *outside_of([*(plan.intent.get("areas") or []), *near])]}
    name = next((str(area).strip() for area in plan.intent.get("areas") or []
                 if words(str(area)) not in (done, *skipped) and known_area(area, _query_time(deadline)) is False), None)
    if not name:
        return None
    places = places_called(name)
    # No model call when the data is certain: every place of exactly that name is outside the city ...
    exact = places_called(name, exact_only=True)
    if exact and all(place.inside is False for place in exact):
        note_turn(gazetteer={"name": name, "places": [place.name for place in exact], "decision": "outside"})
        return outside_reply(question, OutsidePlace.of(name, exact[0]), conversation_context, replies, plan.food)
    # ... or the name is the city's own area spelt another way ("Section 14"), and the filter takes its real name.
    respelt = _respelt_area(plan, name, places, deadline)
    if respelt:
        note_turn(gazetteer={"name": name, "places": [place.name for place in places], "decision": "area"})
        return respelt
    if one_area(places):
        note_turn(gazetteer={"name": name, "places": [place.name for place in places], "decision": "one area"})
        return searched_place(plan, name, places, deadline)
    decided = generate(previous=(plan.cypher, place_facts(name, places)), may_clarify=may_clarify)
    note_turn(gazetteer={"name": name, "places": [place.name for place in places], "decision": decided.status})
    if decided.status == "clarify":
        return clarification.which_place(name, decided.reply, tuple(decided.options),
                                         lambda option: real_place(option, places, deadline))
    if decided.status == "cannot_answer":
        outside = [place for place in places if place.inside is False]
        if places and not outside:
            return None
        return outside_reply(question, OutsidePlace.of(name, outside[0] if outside else None), conversation_context,
                             replies, decided.food)
    if decided.status == "success" and decided.plan:
        return searched_place(replace(decided.plan, business=plan.business or decided.plan.business), name, places,
                              deadline)
    return None


def outside_reply(question: str, place: OutsidePlace, conversation_context: str, replies: dict,
                  food: bool = False) -> RetrievalResult:
    reply = coverage_reply(question, place, conversation_context, food=food)
    replies["quick_replies"] = list(reply.suggestions)
    return RetrievalResult(status="unsupported", query_plan=QueryPlan(), message=reply.message)


def _respelt_area(plan: QueryPlan, name: str, places: list[Place],
                  deadline: float | None) -> tuple[QueryPlan, str | None] | None:
    area = own_area(places)
    if not area:
        return None
    searched, note = searched_place(plan, name, places, deadline)
    return (searched, note) if _filters_on(searched, area) else None


# An area written another way ("Section 14", "uptown damansara").
def own_area(places: list[Place]) -> str | None:
    inside = [place for place in places if place.inside]
    if not inside or len(inside) != len(places) or any(place.source != "area" for place in inside):
        return None
    return one_area(inside)


def _filters_on(plan: QueryPlan, area: str) -> bool:
    return any(re.fullmatch(value, area) if how == "pattern" else value.casefold() in area.casefold()
               for _, value, how in _area_parameters(plan))


def one_area(places: list[Place]) -> str | None:
    inside = [place for place in places if place.inside]
    areas = {place.area for place in inside}
    if not inside or len(areas) != 1 or None in areas or any(place.source == "landmark" for place in inside):
        return None
    return areas.pop()


def searched_place(plan: QueryPlan, name: str, places: list[Place],
                   deadline: float | None) -> tuple[QueryPlan, str | None]:
    plan = with_place_name(plan, name, places)
    areas = {place.area for place in places if place.inside and place.area}
    if len(areas) != 1:
        return plan, None
    area = areas.pop()
    fixed = {parameter: area for parameter, value, how in _area_parameters(plan)
             if how != "pattern" and known_area(value, _query_time(deadline)) is False}
    # Analyses read the area from the intent, so it gets the area's name too.
    asked = words(name)
    named = [area if words(str(value)) == asked else value for value in plan.intent.get("areas") or []]
    plan = replace(plan, parameters={**plan.parameters, **fixed}, intent={**plan.intent, "areas": named})
    # The graph's own area spelt another way ("Section 14") needs no note.
    respelt = all(place.source == "area" for place in places if place.inside)
    return plan, response("clarify.place_in_area", place=_written(name, places), area=area_label(area)) \
        if (_filters_on(plan, area) or area in named) and not respelt else None


def _written(name: str, places: list[Place]) -> str:
    asked = words(without_city(name))
    for wanted in filter(None, (asked, without_settlement(asked))):
        pattern = r"\W+".join(re.escape(word) for word in wanted)
        found = next((hit.group(0) for place in places if (hit := re.search(rf"(?i)\b{pattern}\b", place.name))), None)
        if found:
            return found
    return name


def shared_name(places: list[Place]) -> str | None:
    inside = [place for place in places if place.inside]
    if not inside:
        return None
    if len({words(place.name) for place in inside}) == 1:
        return inside[0].name
    first = words(inside[0].name)
    spans = sorted(((first[start:end]) for start in range(len(first)) for end in range(start + 1, len(first) + 1)),
                   key=len, reverse=True)
    shared = next((span for span in spans if all(_inside_words(words(place.name), span) for place in inside)), None)
    return " ".join(shared) if shared else None


def _inside_words(longer: tuple, wanted: tuple) -> bool:
    return any(longer[start:start + len(wanted)] == wanted for start in range(len(longer) - len(wanted) + 1))


def with_place_name(plan: QueryPlan, name: str, places: list[Place]) -> QueryPlan:
    found, asked = shared_name(places), words(name)
    if not found or words(found) == asked:
        return plan
    same = lambda value: _names_the_place(value, asked, places)  # noqa: E731
    parameters = {key: found if same(value) else value for key, value in plan.parameters.items()}
    near = landmarks(plan.intent)
    renamed = [{**item, "name": found} if same(item["name"]) else item for item in near]
    intent = {**plan.intent, "near": renamed} if renamed != near else plan.intent
    if parameters == plan.parameters and intent is plan.intent:
        return plan
    note_turn(place_name={"asked": name, "searched": found})
    return replace(plan, parameters=parameters, intent=intent)


def _names_the_place(value: object, asked: tuple, places: list[Place]) -> bool:
    if not isinstance(value, str) or not words(value):
        return False
    given = words(value)
    if given == asked:
        return True
    return _inside_words(asked, given) and bool({words(place.name) for place in places_called(value, guess=False)}
                                                & {words(place.name) for place in places})


# Applies a tapped option: the intent gets its name, area filters match its exact areas.
def with_picked(plan: QueryPlan, picked: dict) -> QueryPlan:
    exact = "(?i)^(?:" + "|".join(re.escape(area) for area in picked["areas"]) + ")$"
    cypher, parameters = plan.cypher, dict(plan.parameters)
    for parameter, _, _ in _area_parameters(plan):
        cypher, parameters[parameter] = _as_pattern(cypher, parameter), exact
    return replace(plan, cypher=cypher, parameters=parameters, intent={**plan.intent, "areas": [picked["name"]]})


# An area filter means exactly the areas its name does ("ss2" is SS 2, never SS 20), however the model wrote it.
def exact_area_filters(plan: QueryPlan) -> QueryPlan:
    names, filters = area_names(), _area_parameters(plan)
    for parameter, value, how in filters:
        found = {name for name in names if _matches(name, value, how)}
        asked = list(dict.fromkeys(area for name in plan.intent.get("areas") or [] for area in areas_named(str(name))))
        meant = areas_named(value) if how != "pattern" else asked if not found and len(filters) == 1 else []
        if not meant and names and not found and how != "pattern":
            area = own_area(places_called(value))
            meant = [area] if area else []
        if not meant:
            continue
        cypher = _as_pattern(plan.cypher, parameter)
        if found == set(meant) or (how != "pattern" and cypher == plan.cypher):
            continue
        exact = re.escape(meant[0]) if len(meant) == 1 else "(?:" + "|".join(re.escape(name) for name in meant) + ")"
        note_turn(area_filter={"asked": value, "areas": meant})
        plan = replace(plan, cypher=cypher, parameters={**plan.parameters, parameter: f"(?i)^{exact}$"})
    return plan


def searched_areas(plan: QueryPlan) -> list[str]:
    filters = _area_parameters(plan)
    return [name for name in area_names() if any(_matches(name, value, how) for _, value, how in filters)]


def _matches(name: str, value: str, how: str) -> bool:
    if how == "pattern":
        try:
            return re.fullmatch(value, name) is not None
        except re.error:
            return False
    return name.casefold() == value.casefold() if how == "equals" else value.casefold() in name.casefold()


def _as_pattern(cypher: str, parameter: str) -> str:
    areas = "|".join(re.escape(name) for name in set(re.findall(r"\(\s*([A-Za-z_]\w*)\s*:\s*Area\b", cypher)))
    if not areas:
        return cypher
    p = re.escape(parameter)
    cypher = re.sub(rf"toLower\(\s*({areas})\.name\s*\)\s*(?:CONTAINS|=|STARTS\s+WITH)\s*toLower\(\s*\${p}\s*\)",
                    rf"\1.name =~ ${parameter}", cypher, flags=re.IGNORECASE)
    return re.sub(rf"\b({areas})\.name\s*(?:=|CONTAINS|STARTS\s+WITH)\s*\${p}\b", rf"\1.name =~ ${parameter}", cypher,
                  flags=re.IGNORECASE)


def left_out_facts(names: list[str]) -> str | None:
    if not names:
        return None
    places = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    return LEFT_OUT_FACTS.format(places=f"{places} is" if len(names) == 1 else f"{places} are",
                                 city=policy("coverage")["city"], them="it" if len(names) == 1 else "them")


# Facts for one retry when the model declined but listed places to be near that may be inside the city.
def near_facts(names: list[str]) -> str | None:
    inside = [name for name in dict.fromkeys(names) if name and not outside_named(name)]
    if not inside:
        return None
    places = inside[0] if len(inside) == 1 else ", ".join(inside[:-1]) + " and " + inside[-1]
    return NEAR_FACTS.format(places=places, them="it" if len(inside) == 1 else "them")


# Facts for one retry when the model declined a place that is inside the city ("Sunway").
def declined_inside(names: list[str], deadline: float | None) -> str | None:
    for name in names:
        if not name or areas_named(name):
            continue
        places = places_called(name)
        if any(place.inside for place in places):
            return place_facts(name, places)
    return None


def declined_place(name: str, deadline: float | None) -> OutsidePlace | None:
    if known_area(name, _query_time(deadline)) is not False:
        return None
    places = places_called(name)
    if places and all(place.inside is False for place in places):
        return OutsidePlace.of(name, places[0])
    return None


# A choice is a place shown to the model or an area of the graph, never one the model made up.
def real_place(option: str, places: list[Place], deadline: float | None) -> bool:
    return any(words(option) == words(place.name) for place in places) \
        or known_area(option, _query_time(deadline)) is True
