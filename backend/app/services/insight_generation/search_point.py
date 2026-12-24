"""Where to search around when the user names places to be near: a bank, a petrol station, a mall, a restaurant, or
several of them. The query model lists them (intent near); this module only looks each one up and settles its pin."""

import re
from dataclasses import dataclass, replace

from ..query_generation.coverage import OutsidePlace, area_choices, short_area
from ..query_generation.cypher_generation import load_vocabulary, searched_around, whole_city
from ..query_generation.gazetteer import (Place, _metres, _one_per_spot, area_sizes, areas_in, areas_named,
                                          landmarks_of_kind, names_kind, places_called, spots_called, words)
from ..query_generation.location import outside_named
from ..query_generation.proximity import coordinates_from_context
from ..shared.config import policy
from ..shared.messages import response
from ..shared.neo4j import execute_cypher
from .clarification import AMBIGUOUS, CALLED_LIKE, MISSING, Clarification, _area_meanings, _compact, _compact_words, \
    max_choices
from .graph_reads import _query_time, branches
from .presentation import distance_label, radius_label

WHICH, WHICH_AREA, UNKNOWN = "search point: which", "search point: which area", "search point: unknown"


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
    source: str = ""                 # landmark: a NearbyPlace node in the graph
    restaurant_id: str | None = None

    def where(self) -> str:
        return response("search_point.where", place=self.name, area=short_area(self.area)) if self.area else self.name

    def label(self) -> str:
        return response("search_point.nearest_one", place=self.where(), distance=distance_label(self.nearest_m)) \
            if self.nearest_m is not None else self.where()

    # Read by the query model and the app as the position to measure from. Its area is left out: the search is by
    # distance, across area borders.
    def context(self) -> str:
        return f"Search point: {self.name} ({self.kind}): latitude {self.latitude:.6f}, longitude {self.longitude:.6f}"

    def state(self) -> dict:
        return {"name": self.name, "kind": self.kind, "latitude": self.latitude, "longitude": self.longitude,
                "area": self.area, "asked": self.asked, "source": self.source, "restaurant_id": self.restaurant_id}

    def note(self, radius: object) -> str | None:
        distance = radius_label(radius)
        if self.kept:
            return None
        if distance is None:
            return response("search_point.around", place=self.where())
        if self.nearest_m is not None:
            return response("search_point.nearest", radius=distance, place=self.where(),
                            distance=distance_label(self.nearest_m))
        return response("search_point.searched", radius=distance, place=self.where())


# The places a search is around, with the named places left out: outside the city, or known to no source.
@dataclass(frozen=True)
class Where:
    points: tuple[SearchPoint, ...]
    left_out: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()

    @property
    def name(self) -> str:
        return _join([point.name for point in self.points], "or")

    @property
    def asked(self) -> tuple[str, ...]:
        return tuple(point.asked or point.name for point in self.points)

    @property
    def kept(self) -> bool:
        return all(point.kept for point in self.points)

    def context(self) -> str:
        return "\n".join(point.context() for point in self.points)

    def state(self) -> list[dict]:
        return [point.state() for point in self.points]

    def centres(self) -> tuple[dict, ...]:
        names = [point.name for point in self.points]
        if len(set(names)) < len(names):
            names = [point.where() for point in self.points]
        return tuple({"name": name, "latitude": point.latitude, "longitude": point.longitude, "kind": point.kind,
                      **({"landmark": point.name} if point.source == "landmark" else {}),
                      **({"restaurant_id": point.restaurant_id} if point.restaurant_id else {})}
                     for name, point in zip(names, self.points))

    # counts: places found near each, for a comparison.
    def note(self, radius: object, joined: str = "", counts: dict[str, str] | None = None) -> str | None:
        if self.kept:
            return None
        if len(self.points) == 1:
            return self.points[0].note(radius)
        distance = radius_label(radius)
        places = _join([point.label() for point in self.points], "or" if joined in ("", "any") else "and")
        if distance is None:
            return response("search_point.around", place=places)
        if joined == "between":
            return response("search_point.searched_between", places=places, radius=distance)
        if joined == "all":
            return response("search_point.searched_all", places=places, radius=distance)
        if joined == "compare" and counts:
            found = [response("search_point.count_near", count=count, place=name) for name, count in counts.items()]
            return response("search_point.searched_compare", places=places, radius=distance, counts=_join(found, "and"))
        return response("search_point.searched_any", places=places, radius=distance)


# Every named place is outside the city.
@dataclass(frozen=True)
class Outside:
    place: OutsidePlace


def _join(names: list[str], word: str) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" {word} " + names[-1]


def from_state(state: object, kept: bool = False) -> SearchPoint | None:
    try:
        return SearchPoint(str(state["name"]), str(state.get("kind") or ""), float(state["latitude"]),
                           float(state["longitude"]), state.get("area"), str(state.get("asked") or ""), kept=kept,
                           source=str(state.get("source") or ""), restaurant_id=state.get("restaurant_id"))
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


# One saved place (older chats) or a list of them.
def where_from_state(state: object, kept: bool = False) -> Where | None:
    points = [from_state(item, kept) for item in (state if isinstance(state, list) else [state])]
    return Where(tuple(points)) if points and all(points) else None


def _point(place: Place, asked: str, nearest_m: float | None = None) -> SearchPoint:
    return SearchPoint(place.name, place.kind, place.latitude, place.longitude, place.area, asked, nearest_m,
                       source=place.source, restaurant_id=place.id)


def _place(point: SearchPoint) -> Place:
    return Place(point.name, point.kind, point.latitude, point.longitude, True, point.area, source=point.source,
                 id=point.restaurant_id)


@dataclass(frozen=True)
class Mention:
    text: str
    kind: str                        # city, area, centre, outside or unknown
    places: tuple[Place, ...] = ()
    near: str = ""                   # the model's kind for it: a landmark kind, restaurant or other


# Places settled before the model reads the question: an option tapped or an area typed after "which area?", or
# last turn's places for a follow-up that names no place.
def given(question: str, location_context: str, *, picked: dict | None = None, pending: dict | None = None,
          chat_state: dict | None = None, follow_up: bool = False, deadline: float | None = None) -> Where | None:
    if picked and (picked.get("centres") or picked.get("spot")):
        return where_from_state(picked.get("centres") or picked["spot"])
    answered = _area_answer(question, pending, coordinates_from_context(location_context), deadline)
    near = (chat_state or {}).get("near")
    return answered or (where_from_state(near, kept=True) if follow_up and near and not areas_in(question) else None)


# The places the query model listed to be near, each looked up: a Where, a question back (which one? where is it?),
# Outside, or None when the search is not around named places.
def from_intent(question: str, intent: dict, location_context: str, before: Where | None = None,
                may_clarify: bool = True, deadline: float | None = None) -> Where | Clarification | Outside | None:
    items = searched_around(intent)
    if not items:
        return before
    kept = [_kept(item, before) for item in items]
    if before and all(kept):
        return Where(tuple(dict.fromkeys(kept)))
    mentions = [Mention(item["name"], "centre", (_place(point),), item["kind"]) if point else _mention(item, deadline)
                for item, point in zip(items, kept)]
    centres = [mention for mention in mentions if mention.kind == "centre"]
    left = tuple(mention.text for mention in mentions if mention.kind == "outside")
    missing = tuple(mention.text for mention in mentions if mention.kind == "unknown")
    if not centres and left:
        return Outside(outside_named(left[0]))
    if not centres and missing:
        options = area_choices()
        return Clarification(MISSING, UNKNOWN, response("search_point.unknown", asked=missing[0],
                                                        city=policy("coverage")["city"]),
                             options, _area_meanings(options))
    if not centres:
        return None
    settled = _settled(question, centres, coordinates_from_context(location_context), may_clarify,
                       list(intent.get("areas") or []))
    return replace(settled, left_out=left, missing=missing) if isinstance(settled, Where) else settled


# A place carried over from the last turn that the model lists again.
def _kept(item: dict, before: Where | None) -> SearchPoint | None:
    asked = name_words(item["name"])
    for point in (before.points if before and asked else ()):
        if asked in (name_words(point.asked), name_words(point.name)) or \
                (item["which"] == "named" and set(asked) <= set(name_words(point.name))):
            return point
    return None


# One place, looked up surest source first: the city, an area, a graph landmark (by name, or by kind: "an LRT
# station"), a chain the map knows by brand or kind, another mapped place, a restaurant. A place the model calls a
# restaurant is looked up among restaurants first. A name ending in an area ("Petronas Kelana Jaya") is the place
# before it, in that area.
def _mention(item: dict, deadline: float | None) -> Mention:
    text, near = item["name"] or item["kind"].replace("_", " "), item["kind"]
    found = _looked_up(text, near, deadline)
    tokens = text.split()
    for cut in range(len(tokens) - 1, 0, -1) if found.kind == "unknown" else ():
        areas = areas_in(" ".join(tokens[cut:]))
        head = _looked_up(" ".join(tokens[:cut]), near, deadline) if areas else None
        if head and head.kind == "centre":
            there = tuple(place for place in head.places if place.area in areas)
            return Mention(text, "centre", there or head.places, near)
    return found


def _looked_up(text: str, near: str, deadline: float | None) -> Mention:
    if whole_city(text):
        return Mention(text, "city")
    if outside_named(text):
        return Mention(text, "outside")
    restaurants = _restaurants(text, deadline) if near == "restaurant" else []
    if restaurants:
        return Mention(text, "centre", tuple(restaurants), near)
    area_kinds = set(settings()["area_kinds"])
    if areas_named(text) or any(place.inside and (place.source == "area" or place.kind in area_kinds)
                                for place in places_called(text, exact_only=True)):
        return Mention(text, "area")
    landmarks = [place for place in places_called(text, guess=False) if place.inside and place.source == "landmark"]
    landmarks = landmarks or [place for place in landmarks_of_kind(text) if place.inside]
    if landmarks:
        return Mention(text, "centre", tuple(landmarks), near)
    spots = spots_called(text, _landmark_kinds())
    if spots and (names_kind(text) or _branded(text, spots)):
        return Mention(text, "centre", tuple(spots), near)
    exact = [place for place in places_called(text, exact_only=True) if place.inside and place.source != "area"]
    found = spots or exact or (_restaurants(text, deadline) if near != "restaurant" else [])
    return Mention(text, "centre", tuple(found), near) if found else Mention(text, "unknown")


# A restaurant or chain by name ("KFC"): its branches, when they all share one brand; a word many differently named
# places share ("cafe") names no place.
def _restaurants(text: str, deadline: float | None) -> list[Place]:
    if not _restaurant_named(text, deadline):
        return []
    rows = [row for row in branches(name_words(text), deadline)
            if isinstance(row.get("latitude"), (int, float)) and isinstance(row.get("longitude"), (int, float))]
    if len({words(str(row.get("brand") or "")) for row in rows}) != 1:
        return []
    return [Place(str(row.get("brand") or text), "restaurant", row["latitude"], row["longitude"], True, row.get("area"),
                  source="restaurant", id=row.get("restaurant_id")) for row in rows]


# Each place settled to one pin, asking at most once: one of a kind (a CIMB) in the area the question names, the one
# nearest the user, or the one nearest the places already settled; otherwise the user picks a branch or an area.
def _settled(question: str, mentions: list[Mention], user: dict | None, may_clarify: bool,
             named_areas: list[str]) -> Where | Clarification:
    texts = [mention.text for mention in mentions]
    areas = _areas_meant(question, texts, named_areas)
    chains = [_one_per_spot([place for place in mention.places if place.area in areas] or list(mention.places))
              for mention in mentions]
    chosen: dict[int, SearchPoint] = {}
    for index, (text, places) in enumerate(zip(texts, chains)):
        if len(places) == 1 or user:
            chosen[index] = _chosen(places, text, user)
    if chosen and len(chosen) < len(chains):
        middle = _middle([chosen[index] for index in sorted(chosen)])
        for index, (text, places) in enumerate(zip(texts, chains)):
            chosen.setdefault(index, _point(min(places, key=lambda place: _metres(middle, place)), text))
    if len(chosen) == len(chains):
        return Where(tuple(chosen[index] for index in range(len(chains))))
    options = _options(chains[0], texts[0]) if len(chains) == 1 else _area_options(chains, texts)
    if len(options) < 2 or not may_clarify:
        return next(iter(options.values()), None) or Where(tuple(_point(places[0], text)
                                                                 for text, places in zip(texts, chains)))
    meanings = {option: {"name": option, "areas": [point.area for point in where.points if point.area][:1],
                         "centres": where.state(), "asked": texts, "kinds": [mention.near for mention in mentions]}
                for option, where in options.items()}
    city = policy("coverage")["city"]
    question_text = response("search_point.which", count=len(chains[0]), asked=texts[0], city=city) \
        if len(chains) == 1 else response("search_point.which_area", city=city,
                                          asked=_join([f"“{text}”" for text in texts], "and"))
    return Clarification(AMBIGUOUS, WHICH if len(chains) == 1 else WHICH_AREA, question_text, tuple(options), meanings)


def _chosen(spots: list[Place], asked: str, user: dict | None) -> SearchPoint:
    if not user or len(spots) == 1:
        return _point(spots[0], asked)
    you = Place("you", "", user["latitude"], user["longitude"])
    nearest = min(spots, key=lambda spot: _metres(you, spot))
    return _point(nearest, asked, _metres(you, nearest))


def _middle(points: list) -> Place:
    return Place("middle", "", sum(point.latitude for point in points) / len(points),
                 sum(point.longitude for point in points) / len(points))


# One branch per area, the areas with the most places to eat first.
def _options(spots: list[Place], asked: str) -> dict[str, Where]:
    sizes = area_sizes()
    first: dict[str, Place] = {}
    for spot in spots:
        if spot.area:
            first.setdefault(spot.area, spot)
    ranked = sorted(first.values(), key=lambda spot: -(sizes.get(spot.area) or 0))[:max_choices()]
    return {response("search_point.option", place=spot.name, area=short_area(spot.area)): Where((_point(spot, asked),))
            for spot in ranked}


# Several places with many branches each: the areas that have all of them, biggest first, each with the branches
# there that are closest together. With no such area, the first place's branches, each with the others nearest it.
def _area_options(chains: list[list[Place]], texts: list[str]) -> dict[str, Where]:
    sizes = area_sizes()
    shared = set.intersection(*({place.area for place in places if place.area} for places in chains))
    options = {}
    for area in sorted(shared, key=lambda name: -(sizes.get(name) or 0))[:max_choices()]:
        there = [[place for place in places if place.area == area] for places in chains]
        middle = _middle([place for places in there for place in places])
        options[short_area(area)] = Where(tuple(_point(min(places, key=lambda place: _metres(middle, place)), text)
                                                for text, places in zip(texts, there)))
    if options:
        return options
    return {option: Where((first.points[0], *(_point(min(places, key=lambda place: _metres(first.points[0], place)),
                                                       text) for text, places in zip(texts[1:], chains[1:]))))
            for option, first in _options(chains[0], texts[0]).items()}


# "SS2" typed after "which one?": the places asked about, in that area.
def _area_answer(question: str, pending: dict | None, user: dict | None, deadline: float | None) -> Where | None:
    meanings = [meaning for meaning in ((pending or {}).get("meanings") or {}).values()
                if meaning.get("centres") or meaning.get("spot")]
    if not meanings:
        return None
    asked = meanings[0].get("asked") or []
    texts = [asked] if isinstance(asked, str) else [str(text) for text in asked]
    areas = _areas_meant(question, texts, []) if texts else []
    if not areas:
        return None
    offered = next((meaning for meaning in meanings if set(meaning.get("areas") or []) & set(areas)), None)
    if offered:
        return where_from_state(offered.get("centres") or offered["spot"])
    kinds = list(meanings[0].get("kinds") or []) + [""] * len(texts)
    chains = [[place for place in _mention({"name": text, "kind": kind, "which": "named"}, deadline).places
               if place.area in areas] for text, kind in zip(texts, kinds)]
    return Where(tuple(_chosen(places, text, user) for text, places in zip(texts, chains))) if all(chains) else None


# The areas the places should be in: areas the question names, and those the model read as areas ("in Tropicana"),
# never one the place's own name contains.
def _areas_meant(question: str, asked: list[str], named_areas: list[str]) -> list[str]:
    own = {word for text in asked for word in words(text)}
    areas = [area for area in areas_in(question)
             if not any(set(words(text)) >= set(words(short_area(area))) for text in asked)]
    for name in named_areas:
        if not set(words(name)) <= own:
            areas += areas_named(name) or [place.area for place in places_called(name) if place.inside and place.area]
    return list(dict.fromkeys(areas))


def _landmark_kinds() -> tuple[str, ...]:
    return tuple(load_vocabulary()["columns"]["nearby_place.kind"]["values"])


# A chain the map knows by its brand ("Shell") means the chain, even with a restaurant of that word.
def _branded(span: str, spots: list[Place]) -> bool:
    wanted = words(span)
    return any(spot.brand and words(spot.brand) == wanted[:len(words(spot.brand))] for spot in spots)


# Restaurant names are compared without apostrophes ("McDonald's" is mcdonalds), as the graph query reads them.
def name_words(span: str) -> list[str]:
    return re.findall(r"[^\W_]+", _compact_words(span))


def _restaurant_named(span: str, deadline: float | None) -> bool:
    patterns = [rf"(?s).*\b{re.escape(_compact(word))}\b.*" for word in name_words(span)]
    if not patterns:
        return False
    found = execute_cypher(CALLED_LIKE, {"patterns": patterns, "limit": 1}, timeout_seconds=_query_time(deadline),
                           purpose="search point")
    return found.status == "success" and bool(found.records)
