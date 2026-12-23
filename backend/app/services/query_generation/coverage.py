# City coverage: the reply for a place outside Petaling Jaya. Whether a place is outside comes from gazetteer.py.

import re
from dataclasses import dataclass, replace

from ..shared.config import policy
from ..shared.graph_facts import largest_areas
from ..shared.messages import response
from .scope import about_food

MAX_SUGGESTIONS = 3
MAX_SUGGESTION_LENGTH = 80


@dataclass(frozen=True)
class OutsidePlace:
    name: str
    nearby_areas: tuple[str, ...]   # closest areas; () when its position is not known


@dataclass(frozen=True)
class CoverageReply:
    message: str
    suggestions: tuple[str, ...]


# Areas to offer when the user must pick one: those with the most places to eat in the graph, by their short name;
# the configured popular_areas only if the graph cannot be read.
def area_choices() -> tuple[str, ...]:
    largest = tuple(dict.fromkeys(short_area(name) for name in largest_areas(MAX_SUGGESTIONS)))
    return (largest or tuple(policy("coverage")["popular_areas"]))[:MAX_SUGGESTIONS]


def coverage_reply(question: str, place: OutsidePlace, conversation_context: str = "") -> CoverageReply:
    settings = policy("coverage")
    place = _as_written(question, place)
    areas = (place.nearby_areas or area_choices())[:MAX_SUGGESTIONS]
    message = response("coverage.outside_nearby" if place.nearby_areas else "coverage.outside_far",
                       city=settings["city"], place=place.name, areas=join_all(areas))
    user_turns = " ".join(re.findall(r"^User:\s*(.+)$", conversation_context or "", flags=re.MULTILINE))
    food = about_food(question) or about_food(user_turns)
    return CoverageReply(message, tuple(dict.fromkeys(_suggestion(question, place, area, food) for area in areas)))


def _as_written(question: str, place: OutsidePlace) -> OutsidePlace:
    start = question.casefold().find(place.name.casefold())
    if start < 0:
        return place
    end = start + len(place.name)
    descriptors = "|".join(re.escape(word) for word in policy("gazetteer")["place_descriptors"])
    end += re.match(rf"(?:\s+(?:{descriptors})\b)*", question[end:], re.IGNORECASE).end()
    return replace(place, name=question[start:end])


def _suggestion(question: str, place: OutsidePlace, area: str, food: bool) -> str:
    start = question.casefold().find(place.name.casefold())
    if food and start >= 0:
        end = start + len(place.name)
        rewritten = " ".join(f"{question[:start]}{area}{question[end:]}".split())
        if len(rewritten) <= MAX_SUGGESTION_LENGTH:
            return rewritten[:1].upper() + rewritten[1:]
    return f"Places to eat in {area}"


def join_all(names: tuple[str, ...]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


# "PJU 5 (Kota Damansara, Sierra Damansara)" reads as "Kota Damansara"; a bare code such as "SS 2" stays.
def short_area(area: str) -> str:
    code, _, places = area.partition(" (")
    first = (places[:-1] if places.endswith(")") else places).split(",")[0].strip()
    # A neighbourhood that only repeats the code ("Seksyen 16 (Seksyen 16 (Petaling Jaya))") is the code itself.
    return first if first and not first.casefold().startswith(code.casefold()) else code
