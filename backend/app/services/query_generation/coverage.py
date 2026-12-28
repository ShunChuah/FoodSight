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
    town: str = ""   # "Subang Jaya"
    spelling: str = ""   # the map's spelling ("SS 19")

    @classmethod
    def of(cls, name: str, place=None) -> "OutsidePlace":
        return cls(" ".join(str(name).split()), place.nearby if place else (), place.town if place else "",
                   place.name if place else "")


@dataclass(frozen=True)
class CoverageReply:
    message: str
    suggestions: tuple[str, ...]


# Areas to offer when the user must pick one: those with the most places to eat in the graph, by their short name;
# the configured popular_areas only if the graph cannot be read.
def area_choices() -> tuple[str, ...]:
    largest = tuple(dict.fromkeys(short_area(name) for name in largest_areas(MAX_SUGGESTIONS)))
    return (largest or tuple(policy("coverage")["popular_areas"]))[:MAX_SUGGESTIONS]


def asks_food(question: str, conversation_context: str = "") -> bool:
    user_turns = " ".join(re.findall(r"^User:\s*(.+)$", conversation_context or "", flags=re.MULTILINE))
    return about_food(question) or about_food(user_turns)


# Names the town and offers nearby areas; a food question keeps its own wording in the buttons.
def coverage_reply(question: str, place: OutsidePlace, conversation_context: str = "",
                   food: bool = False) -> CoverageReply:
    from .gazetteer import meant_area, words

    settings = policy("coverage")
    typed = _as_written(question, place)
    # "ss19" reads as the map spells it ("SS 19"); words the user added stay ("KL city centre").
    shown = place.spelling + typed.name[len(place.name):] \
        if place.spelling and words(place.spelling) == words(place.name) else typed.name
    areas = (place.nearby_areas or area_choices())[:MAX_SUGGESTIONS]
    meant = (meant_area(place.name) or "").partition(" (")[0]
    lead = response("coverage.outside_town" if place.town else "coverage.outside_lead",
                    city=settings["city"], place=shown, town=place.town)
    if meant:
        message = response("coverage.outside_meant", lead=lead, meant=meant)
        areas = tuple(dict.fromkeys((meant, *areas)))[:MAX_SUGGESTIONS]
    else:
        message = response("coverage.outside_nearby" if place.nearby_areas else "coverage.outside_far",
                           lead=lead, areas=join_all(areas))
    food = food or asks_food(question, conversation_context)
    return CoverageReply(message, tuple(dict.fromkeys(_suggestion(question, typed, area, food) for area in areas)))


def position_lead(place) -> str:
    city = policy("coverage")["city"]
    return response("location.you_in_town", town=place.town, city=city) if place.town \
        else response("location.you_outside", city=city)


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


# "PJU 5 (Kota Damansara, Sierra Damansara)" -> ("PJU 5", ["Kota Damansara", "Sierra Damansara"]).
# A neighbourhood that only repeats the code ("Seksyen 16 (Seksyen 16 (Petaling Jaya))") is left out.
def area_parts(area: str) -> tuple[str, list[str]]:
    code, _, inside = str(area).partition(" (")
    inside = inside[:-1] if inside.endswith(")") else inside
    parts = [part.strip() for part in inside.split(",") if part.strip()]
    return code, [part for part in parts if not part.casefold().startswith(code.casefold())]


# "PJU 5 (Kota Damansara, Sierra Damansara)" reads as "Kota Damansara"; a bare code such as "SS 2" stays.
def short_area(area: str) -> str:
    code, parts = area_parts(area)
    return parts[0] if parts else code
