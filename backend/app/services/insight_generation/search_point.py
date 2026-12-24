"""A place to search around that is a spot, not an area: a bank, a petrol station, a named building."""

import re
from dataclasses import dataclass

from ...contracts import QueryPlan
from ..query_generation.coverage import area_choices, short_area
from ..query_generation.cypher_generation import load_vocabulary, whole_city
from ..query_generation.gazetteer import (Place, _metres, area_sizes, areas_in, is_place, names_kind, outside_place,
                                          places_called, spots_called, words)
from ..query_generation.location import named_place, near_text
from ..query_generation.proximity import coordinates_from_context, place_phrases
from ..shared.config import policy
from ..shared.messages import response
from ..shared.neo4j import execute_cypher
from .clarification import AMBIGUOUS, CALLED_LIKE, MISSING, Clarification, _area_meanings, _compact, max_choices, \
    names_like
from .graph_reads import _query_time
from .presentation import distance_label

WHICH, UNKNOWN = "search point: which", "search point: unknown"


def settings() -> dict:
    return policy("search_point")


@dataclass(frozen=True)
class SearchPoint:
    name: str
    kind: str
    latitude: float
    longitude: float
    area: str | None = None
    asked: str = ""                  # as the user wrote it ("cimb bank")
    nearest_m: float | None = None   # from the user, when the nearest of several was taken
    kept: bool = False               # carried over from the last turn

    def where(self) -> str:
        return response("search_point.where", place=self.name, area=short_area(self.area)) if self.area else self.name

    # Read by the query model and the app as the position to measure from. Its area is left out: the search is by
    # distance, across area borders.
    def context(self) -> str:
        return f"Search point: {self.name} ({self.kind}): latitude {self.latitude:.6f}, longitude {self.longitude:.6f}"

    def state(self) -> dict:
        return {"name": self.name, "kind": self.kind, "latitude": self.latitude, "longitude": self.longitude,
                "area": self.area, "asked": self.asked}

    def note(self, radius: object) -> str | None:
        if self.kept:
            return None
        if isinstance(radius, bool) or not isinstance(radius, (int, float)) or radius <= 0:
            return response("search_point.around", place=self.where())
        distance = f"{radius / 1000:g} km" if radius >= 1000 else f"{int(radius)} m"
        if self.nearest_m is not None:
            return response("search_point.nearest", radius=distance, place=self.where(),
                            distance=distance_label(self.nearest_m))
        return response("search_point.searched", radius=distance, place=self.where())


def from_state(state: object, kept: bool = False) -> SearchPoint | None:
    try:
        return SearchPoint(str(state["name"]), str(state.get("kind") or ""), float(state["latitude"]),
                           float(state["longitude"]), state.get("area"), str(state.get("asked") or ""), kept=kept)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def _point(place: Place, asked: str, nearest_m: float | None = None) -> SearchPoint:
    return SearchPoint(place.name, place.kind, place.latitude, place.longitude, place.area, asked, nearest_m)


# The spot a question is near: a SearchPoint, a question back (which one?) or None to search as before.
# picked: the option tapped; follow_up: the question names no place, so last turn's spot is kept.
def resolve(question: str, location_context: str, *, picked: dict | None = None, pending: dict | None = None,
            chat_state: dict | None = None, follow_up: bool = False, may_clarify: bool = True,
            deadline: float | None = None) -> SearchPoint | Clarification | None:
    if picked and picked.get("spot"):
        return from_state(picked["spot"])
    user = coordinates_from_context(location_context)
    asked = _spots_asked(question, deadline)
    if asked is None:
        answered = _area_answer(question, pending, user)
        near = (chat_state or {}).get("near")
        return answered or (from_state(near, kept=True) if follow_up and near and not areas_in(question) else None)
    text, spots = asked
    areas = _areas_meant(question, text)
    spots = [spot for spot in spots if spot.area in areas] or spots
    if len(spots) == 1 or user:
        return _chosen(spots, text, user)
    options = _options(spots)
    if len(options) < 2 or not may_clarify:
        return _point(next(iter(options.values()), spots[0]), text)
    meanings = {option: {"name": option, "areas": [spot.area], "spot": _point(spot, text).state(), "asked": text}
                for option, spot in options.items()}
    return Clarification(AMBIGUOUS, WHICH, response("search_point.which", count=len(spots), asked=text,
                                                    city=policy("coverage")["city"]), tuple(options), meanings)


def _chosen(spots: list[Place], asked: str, user: dict | None) -> SearchPoint:
    if not user or len(spots) == 1:
        return _point(spots[0], asked)
    you = Place("you", "", user["latitude"], user["longitude"])
    nearest = min(spots, key=lambda spot: _metres(you, spot))
    return _point(nearest, asked, _metres(you, nearest))


# One spot per area, the areas with the most places to eat first.
def _options(spots: list[Place]) -> dict[str, Place]:
    sizes = area_sizes()
    first: dict[str, Place] = {}
    for spot in spots:
        if spot.area:
            first.setdefault(spot.area, spot)
    ranked = sorted(first.values(), key=lambda spot: -(sizes.get(spot.area) or 0))[:max_choices()]
    return {response("search_point.option", place=spot.name, area=short_area(spot.area)): spot for spot in ranked}


# "SS2" typed after "which one?": the spot asked about in that area.
def _area_answer(question: str, pending: dict | None, user: dict | None) -> SearchPoint | None:
    meanings = [meaning for meaning in ((pending or {}).get("meanings") or {}).values() if meaning.get("spot")]
    asked = meanings[0].get("asked") if meanings else ""
    areas = _areas_meant(question, asked) if asked else []
    spots = [spot for spot in spots_called(asked, _landmark_kinds()) if spot.area in areas] if asked and areas else []
    return _chosen(spots, asked, user) if spots else None


# The areas the spot should be in: areas the question names, and the areas of other places it names ("in Tropicana").
def _areas_meant(question: str, asked: str) -> list[str]:
    areas = areas_in(question)
    for phrase in place_phrases(near_text(question)):
        name = named_place([phrase])
        if name and not set(words(name)) & set(words(asked)):
            areas += [place.area for place in places_called(name) if place.inside and place.area]
    return list(dict.fromkeys(areas))


def _landmark_kinds() -> tuple[str, ...]:
    return tuple(load_vocabulary()["columns"]["nearby_place.kind"]["values"])


def _names(question: str) -> list[list[str]]:
    lead = set(settings()["lead_words"])
    limit = policy("gazetteer")["max_name_words"]
    names = []
    for phrase in place_phrases(near_text(question), settings()["near_words"]):
        tokens = phrase.split()
        while tokens and tokens[0].casefold() in lead:
            tokens = tokens[1:]
        if tokens:
            names.append(tokens[:limit])
    return names


# The longest start of the words after "near" that names spots. A known place that is not a spot (an area, a graph
# landmark, a restaurant) keeps its own search, and so does a question about a place outside the city.
def _spots_asked(question: str, deadline: float | None) -> tuple[str, list[Place]] | None:
    names = _names(question)
    if not names or _outside(question):
        return None
    for tokens in names:
        for end in range(len(tokens), 0, -1):
            span = " ".join(tokens[:end]).strip(" '’&/-")
            spots = spots_called(span, _landmark_kinds()) if span else []
            if spots:
                if _searched_already(span, spots) or (not names_kind(span) and not _branded(span, spots)
                                                      and _restaurant_named(span, deadline)):
                    break
                return span, spots
            if span and (whole_city(span) or is_place(span)):
                break
    return None


def _outside(question: str) -> bool:
    found = (named_place([phrase]) for phrase in place_phrases(near_text(question)))
    return any(outside_place(name) for name in found if name)


def _searched_already(span: str, spots: list[Place]) -> bool:
    kinds, area_kinds = {spot.kind for spot in spots}, set(settings()["area_kinds"])
    if any(place.source in ("area", "landmark") or place.kind in area_kinds
           for place in places_called(span, exact_only=True)):
        return True
    return any(place.source == "landmark" and place.kind in kinds for place in places_called(span, guess=False))


# A chain the map knows by its brand ("Shell") means the chain, even with a restaurant of that word.
def _branded(span: str, spots: list[Place]) -> bool:
    wanted = words(span)
    return any(spot.brand and words(spot.brand) == wanted[:len(words(spot.brand))] for spot in spots)


def _restaurant_named(span: str, deadline: float | None) -> bool:
    patterns = [rf"(?s).*\b{re.escape(_compact(word))}\b.*" for word in words(span)]
    found = execute_cypher(CALLED_LIKE, {"patterns": patterns, "limit": 1}, timeout_seconds=_query_time(deadline),
                           purpose="search point")
    return found.status == "success" and bool(found.records)


# After an empty search: the place to be near that the query looked for is known to no source, so say so.
def unknown(question: str, plan: QueryPlan, deadline: float | None) -> Clarification | None:
    searched = [words(value) for value in _searched_values(plan)]
    for tokens in _names(question):
        for end in range(1, len(tokens) + 1):
            span = " ".join(tokens[:end]).strip(" '’&/-")
            if not span or words(span) not in searched:
                continue
            if whole_city(span) or is_place(span, guess=True) or spots_called(span) \
                    or names_like(span.split(), deadline):
                return None
            options = area_choices()
            return Clarification(MISSING, UNKNOWN, response("search_point.unknown", asked=span,
                                                            city=policy("coverage")["city"]),
                                 options, _area_meanings(options))
    return None


# Every name the query searched for: its text parameters, its named places and landmark.
def _searched_values(plan: QueryPlan) -> list[str]:
    values = []
    for value in (plan.parameters or {}).values():
        if isinstance(value, list) and value and all(isinstance(item, str) for item in value):
            value = " ".join(value)
        if isinstance(value, str):
            values.append(re.sub(r"\(\?\w+\)", " ", value))
    intent = plan.intent or {}
    values += [" ".join(map(str, place)) for place in intent.get("places") or [] if isinstance(place, list)]
    near = intent.get("near") or {}
    return values + ([str(near["name"])] if near.get("name") else [])
