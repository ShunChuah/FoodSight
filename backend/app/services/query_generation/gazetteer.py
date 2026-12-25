"""Where a typed place name is: graph areas, then graph landmarks, then OpenStreetMap."""

import difflib
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from ..shared.config import policy
from ..shared.neo4j import execute_cypher
from .coverage import OutsidePlace, short_area

KNOWLEDGE = Path(__file__).resolve().parents[2] / "knowledge_graph"
OSM_PATH = KNOWLEDGE / "osm_places.json"
CITY_BOUNDARY = "MATCH (c:City) WHERE c.boundary_geojson IS NOT NULL RETURN c.boundary_geojson AS boundary LIMIT 1"
AREA_BOUNDARIES = ("MATCH (a:Area) WHERE a.boundary_geojson IS NOT NULL "
                   "RETURN a.name AS name, a.boundary_geojson AS boundary, "
                   "COUNT { MATCH (:Restaurant {counted_as_open: true})-[:LOCATED_IN]->(:Location)-[:IN_AREA]->(a) } "
                   "AS places")
LANDMARKS = ("MATCH (n:NearbyPlace) WHERE n.name IS NOT NULL AND n.latitude IS NOT NULL AND n.longitude IS NOT NULL "
             "RETURN n.name AS name, n.kind AS kind, n.latitude AS latitude, n.longitude AS longitude")
KM_PER_DEGREE = 111.32
SOURCES = ("area", "landmark", "map")


@dataclass(frozen=True)
class Place:
    name: str
    kind: str
    latitude: float
    longitude: float
    inside: bool | None = None   # inside the city; None when its boundary cannot be read
    area: str | None = None
    nearby: tuple[str, ...] = ()
    source: str = "map"
    brand: str = ""
    id: str | None = None   # a restaurant's restaurant_id
    town: str = ""   # outside the city: "Subang Jaya"


def _settings() -> dict:
    return policy("gazetteer")


# Lowercase words, short forms written out and codes split ("Tmn. SS15" -> taman ss 15).
def words(text: str) -> tuple[str, ...]:
    spaced = re.sub(r"(?<=[a-z])(?=\d)|(?<=\d)(?=[a-z])", " ", str(text or "").casefold())
    short = _settings()["abbreviations"]
    return tuple(part for word in re.findall(r"[a-z0-9]+", spaced) for part in short.get(word, word).split())


def _rings(geojson: str) -> list[list[list[float]]]:
    shape = json.loads(geojson)
    polygons = shape["coordinates"] if shape.get("type") == "MultiPolygon" else [shape["coordinates"]]
    return [polygon[0] for polygon in polygons if polygon]


_BOUNDARIES: dict = {}


def _boundaries() -> dict:
    if not _BOUNDARIES:
        city = execute_cypher(CITY_BOUNDARY, {}, timeout_seconds=10, purpose="city boundary")
        areas = execute_cypher(AREA_BOUNDARIES, {}, timeout_seconds=10, purpose="area boundaries")
        if city.status == "success" and city.records and areas.status == "success":
            _BOUNDARIES.update(city=_rings(city.records[0]["boundary"]),
                               areas=[(row["name"], _rings(row["boundary"])) for row in areas.records],
                               stocked={row["name"] for row in areas.records if row.get("places")},
                               sizes={row["name"]: row.get("places") or 0 for row in areas.records})
    return _BOUNDARIES


def _area_names(name: str) -> list[str]:
    code, _, rest = str(name).partition(" (")
    return list(dict.fromkeys([name, code, *(part.strip() for part in rest.rstrip(")").split(",") if part.strip())]))


def _centre(rings: list) -> tuple[float, float]:
    points = max(rings, key=len) if rings else []
    if not points:
        return 0.0, 0.0
    return sum(p[1] for p in points) / len(points), sum(p[0] for p in points) / len(points)


@lru_cache(maxsize=1)
def _osm_file() -> dict:
    return json.loads(OSM_PATH.read_text(encoding="utf-8")) if OSM_PATH.exists() else {}


@lru_cache(maxsize=1)
def _file_rows() -> tuple[dict, ...]:
    return tuple({"name": name, "type": place["type"], "lat": place["lat"], "lon": place["lon"],
                  "source": "map", "brand": place.get("brand", "")}
                 for place in _osm_file().get("places", [])
                 for name in [place["name"], *place.get("alt", [])])


def _file_towns() -> list[dict]:
    return _osm_file().get("towns", [])


_TOWNS: dict = {}


# Town outlines, smallest first, except those holding most of the city (Selangor).
def _towns(bounds: dict) -> list[tuple[str, bool, list]]:
    files = _file_rows()
    if _TOWNS.get("areas") is not bounds["areas"] or _TOWNS.get("files") is not files:
        centres = [_centre(rings) for _, rings in bounds["areas"]]
        kinds = _settings()["town_kinds"]
        _TOWNS.update(areas=bounds["areas"], files=files,
                      names={words(row["name"]) for row in files if row["type"] in kinds},
                      towns=[(town["name"], bool(town.get("named_after_town")), town["rings"]) for town in _file_towns()
                             if sum(_inside(lon, lat, town["rings"]) for lat, lon in centres) * 2 <= len(centres)])
    return _TOWNS["towns"]


# "SS 17": Subang Jaya; "" for a town itself ("Puchong", "Rawang" station) or a name that says its town.
def _town(place: "Place", bounds: dict) -> str:
    towns = _towns(bounds)
    named = words(place.name)
    if place.kind in _settings()["town_kinds"] or named and named in _TOWNS["names"]:
        return ""
    holding = [(name, named) for name, named, rings in towns if _inside(place.longitude, place.latitude, rings)]
    name = next((name for name, named in holding if named), holding[0][0] if holding else "")
    return "" if not name or _within(words(place.name), words(name)) else name


_GRAPH_ROWS: list = []


def _graph_rows() -> list[dict]:
    if not _GRAPH_ROWS:
        bounds = _boundaries()
        found = execute_cypher(LANDMARKS, {}, timeout_seconds=10, purpose="landmarks")
        if bounds and found.status == "success":
            for area, rings in bounds["areas"]:
                lat, lon = _centre(rings)
                _GRAPH_ROWS.extend({"name": name, "type": "area", "lat": lat, "lon": lon,
                                    "source": "area", "area": area} for name in _area_names(area))
            _GRAPH_ROWS.extend({"name": row["name"], "type": row.get("kind") or "landmark",
                                "lat": row["latitude"], "lon": row["longitude"], "source": "landmark"}
                               for row in found.records)
    return _GRAPH_ROWS


_KEYED: dict = {}


def _entries() -> tuple[tuple[tuple[str, ...], dict], ...]:
    graph, files = _graph_rows(), _file_rows()
    if _KEYED.get("graph") is not graph or _KEYED.get("size") != len(graph) or _KEYED.get("files") is not files:
        entries = tuple((words(row["name"]), row) for row in (*graph, *files))
        _KEYED.update(graph=graph, size=len(graph), files=files, entries=entries,
                      words={word for key, _ in entries for word in key},
                      areas={key for key, row in entries if row.get("source") == "area"})
    return _KEYED["entries"]


def _within(longer: tuple[str, ...], wanted: tuple[str, ...]) -> bool:
    return any(longer[start:start + len(wanted)] == wanted for start in range(len(longer) - len(wanted) + 1))


def _rank(row: dict) -> int:
    return SOURCES.index(row.get("source", "map"))


def _kind_word(wanted: tuple[str, ...]) -> tuple[str | None, tuple[str, ...]]:
    for kind, kind_words in _settings()["kind_words"].items():
        bare = tuple(word for word in wanted if word not in kind_words)
        if bare and bare != wanted:
            return kind, bare
    return None, wanted


# A typo ("Kota Damansra"): close names among graph areas and landmarks only; the map has too many near-twins.
def _close(wanted: tuple[str, ...], entries: tuple) -> list[dict]:
    values = _settings()
    text = " ".join(wanted)
    if len(text) < values["fuzzy_min_length"]:
        return []
    numbers = [word for word in wanted if word.isdigit()]
    keys = {}
    for key, row in entries:
        if row.get("source") in ("area", "landmark") and [word for word in key if word.isdigit()] == numbers:
            keys.setdefault(" ".join(key), []).append(row)
    matches = difflib.get_close_matches(text, list(keys), n=values["max_candidates"], cutoff=values["fuzzy_cutoff"])
    return [{**row, "guess": True} for match in matches for row in sorted(keys[match], key=_rank)]


def _matching(wanted: tuple[str, ...], exact_only: bool, entries: tuple, kind: str | None = None) -> list[dict]:
    if kind:
        entries = tuple((key, row) for key, row in entries if row.get("type") == kind)
    exact = [row for key, row in entries if key == wanted]
    # The city's own area of that exact name is the one meant ("Section 13" is PJ's, not Shah Alam's).
    own = [row for row in exact if row.get("source") == "area"]
    if own:
        return own
    if exact or exact_only:
        aliases = [{**row, "alias": True} for key, row in entries
                   if row.get("source") == "landmark" and key != wanted and _within(key, wanted)] \
            if exact and not exact_only else []
        return sorted(exact, key=_rank) + aliases
    held = [(len(key), _rank(row), index, row) for index, (key, row) in enumerate(entries) if _within(key, wanted)]
    return [row for *_, row in sorted(held, key=lambda item: item[:3])]


# "1U" is found only whole: inside a longer name it is a code ("1 U8/12A").
def _whole_only(wanted: tuple[str, ...], exact_only: bool) -> bool:
    return exact_only or not any(sum(char.isalpha() for char in word) >= 2 for word in wanted)


def without_city(name: str) -> str:
    city = policy("coverage")["city"].split()
    forms = "|".join((r"\s+".join(map(re.escape, city)), re.escape("".join(word[0] for word in city))))
    text = str(name or "").strip()
    return re.sub(rf"(?i)[\s,]+(?:{forms})\W*$", "", text) or text


# "Bandar Damansara Perdana" where the sources only have "Damansara Perdana". A word left alone must be long enough
# to be a name ("Taman Tropicana" is Tropicana, "Taman Megah" is never just "megah").
def without_settlement(key: tuple[str, ...]) -> tuple[str, ...] | None:
    if len(key) < 2 or key[0] not in _settings()["settlement_words"]:
        return None
    return key[1:] if len(key) > 2 or len(key[1]) >= _settings()["fuzzy_min_length"] else None


def _rows(name: str, exact_only: bool = False, guess: bool = True) -> list[dict]:
    entries = _entries()
    names = list(dict.fromkeys(key for key in (words(name), words(without_city(name))) if key))
    shorter = [] if exact_only else [key for key in map(without_settlement, names) if key and key not in names]
    # A word no place name has can match no name exactly or as whole words; only a spelling guess is left.
    known = _KEYED["words"]
    for wanted in names + shorter:
        found = _matching(wanted, _whole_only(wanted, exact_only), entries) if set(wanted) <= known else []
        if found:
            return found
    wanted = names[-1] if names else ()
    if not wanted or _whole_only(wanted, exact_only):
        return []
    kind, bare = _kind_word(wanted)
    if kind and set(bare) <= known:
        found = _matching(bare, False, entries, kind) or _matching(bare, False, entries)
        if found:
            return found
    return _close(wanted, entries) if guess else []


def _inside(longitude: float, latitude: float, rings: list) -> bool:
    hit = False
    for ring in rings:
        for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
            if (y1 > latitude) != (y2 > latitude) and longitude < (x2 - x1) * (latitude - y1) / (y2 - y1) + x1:
                hit = not hit
    return hit


def _km(longitude: float, latitude: float, rings: list) -> float:
    scale = math.cos(math.radians(latitude))
    return min(math.hypot((x - longitude) * scale, y - latitude) for ring in rings for x, y in ring) * KM_PER_DEGREE


def _placed(row: dict) -> Place:
    place = Place(str(row["name"]).strip(), str(row.get("type") or ""),
                  float(row["lat"]), float(row["lon"]), source=row.get("source", "map"), brand=row.get("brand") or "")
    if row.get("area"):
        return replace(place, inside=True, area=row["area"])
    bounds = _boundaries()
    if not bounds:
        return place
    lon, lat = place.longitude, place.latitude
    if _inside(lon, lat, bounds["city"]):
        area = next((name for name, rings in bounds["areas"] if _inside(lon, lat, rings)), None)
        return replace(place, inside=True, area=area)
    stocked = bounds.get("stocked")
    closest = sorted((item for item in bounds["areas"] if not stocked or item[0] in stocked),
                     key=lambda item: _km(lon, lat, item[1]))
    nearby = tuple(dict.fromkeys(short_area(name) for name, _ in closest))[:_settings()["nearby_areas"]]
    return replace(place, inside=False, nearby=nearby, town=_town(place, bounds))


def located(latitude: float, longitude: float) -> Place:
    return _placed({"name": "", "lat": latitude, "lon": longitude})


def _metres(first: Place, second: Place) -> float:
    scale = math.cos(math.radians(first.latitude))
    return math.hypot((first.longitude - second.longitude) * scale, first.latitude - second.latitude) \
        * KM_PER_DEGREE * 1000


def places_called(name: str, exact_only: bool = False, guess: bool = True) -> list[Place]:
    found: dict[tuple, Place] = {}
    parts: dict[tuple, list[Place]] = {}
    for row in _rows(name, exact_only, guess):
        place = _placed(row)
        # A spelling guess may find a place in the city, never prove one is outside it.
        if row.get("guess") and place.inside is not True:
            continue
        same = next((key for key, group in parts.items()
                     if any(_metres(part, place) <= _settings()["same_place_m"]
                            and (not row.get("alias") or part.kind == place.kind) for part in group)
                     and not (place.source == "area" and any(part.source == "area" and part.area != place.area
                                                             for part in group))), None)
        if same is not None:
            parts[same].append(place)
            if SOURCES.index(place.source) < SOURCES.index(found[same].source):
                found[same] = place
            continue
        if row.get("alias"):
            continue
        key = (words(place.name), place.area)
        if key in found:
            continue
        found[key], parts[key] = place, [place]
        if len(found) >= _settings()["max_candidates"]:
            break
    return list(found.values())


_SPOTS: dict = {}


# Map places that are spots, each with the word forms a user may call it by: its names, its brand, its kind.
def _spot_rows() -> list[tuple[dict, tuple, tuple, tuple]]:
    files = _file_rows()
    if _SPOTS.get("files") is not files:
        areas = {kind.casefold() for kind in policy("search_point")["area_kinds"]}
        rows = [(row, words(row["name"]), words(row.get("brand") or ""), words(row["type"]))
                for row in files if str(row["type"]).casefold() not in areas]
        _SPOTS.update(files=files, rows=rows, kinds={kind for *_, kind in rows},
                      firsts={key[0] for _, name, brand, _ in rows for key in (name, brand) if key})
    return _SPOTS["rows"]


# "banks" or "a petrol station": a kind of spot, not one by name.
def names_kind(name: str) -> bool:
    wanted = words(name)
    _spot_rows()
    return bool(wanted) and bool(_singular(wanted) & _SPOTS["kinds"])


def _singular(wanted: tuple[str, ...]) -> set[tuple[str, ...]]:
    *head, last = wanted
    forms = {last, *([last[:-1]] if last.endswith("s") else []), *([last[:-2]] if last.endswith("es") else []),
             *([last[:-3] + "y"] if last.endswith("ies") else [])}
    return {(*head, form) for form in forms if form}


# Spots to search around, never areas: one name ("Tropicana Avenue"), a chain ("cimb" or "cimb bank": every CIMB
# Bank, and branches named after it) or a kind ("banks"); only those inside the city, one per spot.
def spots_called(name: str, skip_kinds: tuple[str, ...] = ()) -> list[Place]:
    wanted = words(name)
    if not wanted:
        return []
    rows = _spot_rows()
    # Every match by name starts with the name's first word; a kind is matched by its own words.
    if wanted[0] not in _SPOTS["firsts"] and not _singular(wanted) & _SPOTS["kinds"]:
        return []
    named = [(row, key) for row, key, brand, kind in rows
             if wanted in (key, brand) or (*wanted, *kind) in (key, brand)
             or wanted in ((*key, *kind), (*brand, *kind))]
    if named:
        kinds = {row["type"] for row, _ in named}
        chain = len({key for _, key in named}) > 1 or any(row.get("brand") for row, _ in named)
        named += [(row, key) for row, key, _, _ in rows
                  if chain and row["type"] in kinds and key[:len(wanted)] == wanted and (row, key) not in named]
        found = [row for row, _ in named]
    else:
        skipped = {words(kind) for kind in skip_kinds}
        found = [row for row, _, _, kind in rows if kind in _singular(wanted) and kind not in skipped]
    return _one_per_spot([place for place in map(_placed_once, found) if place.inside])


_PLACED: dict = {}


# Kept only once the boundaries could be read, so a slow start never leaves a place unplaced.
def _placed_once(row: dict) -> Place:
    key = (row["name"], row["type"], row["lat"], row["lon"])
    if key not in _PLACED:
        place = _placed(row)
        if place.inside is None:
            return place
        _PLACED[key] = place
    return _PLACED[key]


# A bank and its ATM at one branch are one spot; the chain's most common kind names it.
def _one_per_spot(places: list[Place]) -> list[Place]:
    common = {kind: index for index, (kind, _) in enumerate(Counter(place.kind for place in places).most_common())}
    kept: list[Place] = []
    for place in sorted(places, key=lambda item: common[item.kind]):
        if not any(_metres(place, other) <= policy("search_point")["same_spot_m"] for other in kept):
            kept.append(place)
    return kept


# "an LRT station" or "malls": every graph landmark of the kind its words name (gazetteer kind_words).
def landmarks_of_kind(name: str) -> list[Place]:
    said = words(name)
    for kind, kind_words in _settings()["kind_words"].items():
        if said and all(word in kind_words or word.removesuffix("s") in kind_words for word in said):
            return [_placed_once(row) for row in _graph_rows() if row.get("source") == "landmark" and row["type"] == kind]
    return []


def area_sizes() -> dict[str, int]:
    return _boundaries().get("sizes") or {}


def is_place(name: str, guess: bool = False) -> bool:
    wanted = words(name)
    short = len(wanted) == 1 and len(wanted[0]) < _settings()["fuzzy_min_length"]
    return bool(wanted) and bool(places_called(name, exact_only=short, guess=guess))


def area_names() -> list[str]:
    return list(dict.fromkeys(row["area"] for row in _graph_rows() if row.get("area")))


def areas_named(name: str) -> list[str]:
    wanted = words(name)
    return list(dict.fromkeys(row["area"] for row in _graph_rows() if row.get("area") and words(row["name"]) == wanted))


# The user's words if a source knows them, else the model's full name ("KD": Kota Damansara) if known.
def written_out(said: str, full: str) -> str:
    if not words(full) or words(full) == words(said) or areas_named(said) \
            or places_called(said, exact_only=True, guess=False):
        return said
    return full if areas_named(full) or places_called(full, guess=False) else said


# The graph areas a text names by any of their names ("SS2", "SEA Park"); the city's own name is no area.
def areas_in(text: str) -> list[str]:
    said, city = words(text), words(policy("coverage")["city"])
    return list(dict.fromkeys(row["area"] for row in _graph_rows() if row.get("area") and words(row["name"])
                              and words(row["name"]) != city and _within(said, words(row["name"]))))


# A code the city has no area for ("SS 17") may mean its area of the same number under the other code (Seksyen 17).
def meant_area(name: str) -> str | None:
    wanted = words(name)
    other = _settings()["code_may_mean"].get(wanted[0]) if len(wanted) >= 2 and wanted[1].isdigit() else None
    entries = _entries()
    if not other or wanted in _KEYED["areas"]:
        return None
    meant = (*words(other), *wanted[1:])
    return next((row["area"] for key, row in entries if key == meant and row.get("source") == "area"), None)


# Areas a name likely means, surest first: meant_area, then areas of places with that name.
def likely_areas(name: str | None) -> list[str]:
    if not name:
        return []
    found = [meant_area(name), *(place.area for place in places_called(name) if place.inside and place.area)]
    return list(dict.fromkeys(area for area in found if area))[:_settings()["max_candidates"]]


def known_area(name: str, timeout_seconds: float | None = None) -> bool | None:
    wanted = words(name)
    areas = [key for key, row in _entries() if row.get("source") == "area"]
    if not wanted or not areas:
        return None
    return any(_within(key, wanted) for key in areas)


def outside_place(name: str, timeout_seconds: float | None = None) -> OutsidePlace | None:
    if known_area(name, timeout_seconds) is not False:
        return None
    places = places_called(name, exact_only=True)
    if not places or not all(place.inside is False for place in places):
        return None
    return OutsidePlace.of(name, places[0])


# A neighbourhood across several areas is listed once.
def describe(places: list[Place]) -> str:
    lines, spans = [], {}
    for place in places:
        if place.inside and place.area:
            spans.setdefault((words(place.name), place.kind), []).append(place.area)
    for place in places:
        where = f"{place.name} ({place.kind})" if place.kind else place.name
        if place.inside:
            areas = spans.pop((words(place.name), place.kind), None) if place.area else []
            if areas is None:
                continue
            area = (f", in the area \"{areas[0]}\"" if len(areas) == 1 else
                    ", one neighbourhood across the areas " + ", ".join(f"\"{name}\"" for name in areas)) if areas else ""
            lines.append(f"- {where}: inside {policy('coverage')['city']}{area}")
        elif place.inside is False:
            town = f", in {place.town}" if place.town else ""
            lines.append(f"- {where}: outside {policy('coverage')['city']}{town}; "
                         f"closest areas: {', '.join(place.nearby)}")
        else:
            lines.append(f"- {where}")
    return "\n".join(lines)
