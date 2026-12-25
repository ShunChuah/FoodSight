# Where a question is about: the user's position, a named place, a place outside PJ or anywhere.

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from ..shared.config import policy
from ..shared.text import contains_phrase, normalize_query_text
from .coverage import OutsidePlace
from .cypher_generation import load_vocabulary, whole_city
from .gazetteer import is_place, outside_place, words
from .proximity import explicit_radius_meters, place_phrases
from .scope import in_restaurant_name

LocationKind = Literal["near_user", "named", "outside", "anywhere"]
POSITION_MODES = ("radius_search", "nearest_search", "walking_proxy", "distance_measurement")
USER_POSITION_TERMS = {"near me", "around me", "close to me", "current location", "around here"}
DISTANCE = (r"(?:\d+(?:\.\d+)?\s*(?:km|kilomet(?:er|re)s?|m|met(?:er|re)s?)|(?:walking|driving)\s+distance|"
            r"(?:a\s+)?(?:short\s+)?(?:\d+|five|ten|fifteen)[- ]?min(?:ute)?s?\s+(?:walk|drive))")
# "within 2km of X", "1km from X" and "closest mamak to X" all mean "near X".
NEAR_PHRASES = (
    (re.compile(rf"\b(?:within\s+)?{DISTANCE}\s+(?:of|from|away\s+from)\s+", re.IGNORECASE), "near "),
    (re.compile(r"\b((?:closest|nearest)\s+(?:[\w'-]+\s+){0,3}?)to\s+", re.IGNORECASE), r"\1near "),
)


@dataclass(frozen=True)
class Location:
    kind: LocationKind = "anywhere"
    name: str | None = None
    outside: OutsidePlace | None = None
    text: str = ""


def near_text(question: str) -> str:
    text = question
    for pattern, replacement in NEAR_PHRASES:
        text = pattern.sub(replacement, text)
    return text


def resolve_location(question: str) -> Location:
    text = near_text(question)
    normalized = normalize_query_text(text)
    modes = policy("proximity")["modes"]
    terms = {term for mode in POSITION_MODES for term in modes.get(mode, {}).get("terms", [])}
    near_user = contains_phrase(normalized, USER_POSITION_TERMS)
    phrases = [phrase for phrase in place_phrases(text)
               if not _starts_with(normalize_query_text(phrase), terms | USER_POSITION_TERMS)]
    named = named_place(phrases)
    # Answered before any LLM call only when every known place of exactly that name is outside the city, and no other
    # place is named with it: "near KLCC or KFC" goes to the query model, which lists both, and KLCC is left out.
    outside = outside_named(named) if named else None
    if outside and not _joined(question, named):
        return Location("outside", outside.name, outside, text)
    # A place the lookup does not know is still a place: the query model reads it, the user is not asked for GPS.
    if phrases and not near_user:
        return Location("named", named, text=text)
    if near_user or (contains_phrase(normalized, terms) and not _about_nearby_places(normalized)) \
            or explicit_radius_meters(normalized) is not None:
        return Location("near_user", named, text=text)
    return Location(text=text)


def outside_named(name: str) -> OutsidePlace | None:
    return outside_place(name) or outside_place(_core(name))


# The name is followed by a comma or a join word ("KLCC or KFC"): another place may be named with it.
def _joined(question: str, name: str) -> bool:
    joins, size = {",", *(word.casefold() for word in policy("search_point")["join_words"])}, len(name.split())
    for phrase in place_phrases(near_text(question), commas=True):
        tokens = re.findall(r",|[^\s,]+", phrase)
        if words(" ".join(tokens[:size])) == words(name) and len(tokens) > size and tokens[size].casefold() in joins:
            return True
    return False


def _starts_with(text: str, terms: set[str]) -> bool:
    return any(text == term or text.startswith(term + " ") for term in terms)


# "subang jaya city" -> "subang jaya".
def _core(name: str) -> str:
    descriptors, tokens = set(policy("gazetteer")["place_descriptors"]), name.split()
    while len(tokens) > 1 and tokens[-1].casefold() in descriptors:
        tokens.pop()
    return " ".join(tokens)


def named_place(phrases: list[str]) -> str | None:
    limit = policy("gazetteer")["max_name_words"]
    for guess in (False, True):
        for phrase in phrases:
            tokens = phrase.split()
            for end in range(min(len(tokens), limit), 0, -1):
                span = " ".join(tokens[:end]).strip(" '’&/-")
                if span and (whole_city(span) or is_place(span, guess)):
                    # "pantai seafood" is the restaurant Pantai Seafood, not a place called Pantai.
                    if end < len(tokens) and in_restaurant_name(" ".join(tokens[:end + 1])):
                        break
                    return span
    return None


# "offices nearby" or "how far from the mrt" is about NearbyPlace kinds, not the user's position.
@lru_cache(maxsize=1)
def _nearby_kinds() -> re.Pattern:
    words = [*load_vocabulary()["columns"]["nearby_place.kind"]["values"],
             *(word for kind_words in policy("gazetteer")["kind_words"].values() for word in kind_words)]
    kinds = "|".join(re.escape(word) for word in dict.fromkeys(words))
    return re.compile(rf"\b(?:{kinds})(?:e?s)?\s+(?:nearby|around|close by)\b"
                      rf"|\b(?:near|around|close to|from)\s+(?:a|an|the|any)?\s*(?:\w+\s+)?(?:{kinds})(?:e?s)?\b",
                      re.IGNORECASE)


def _about_nearby_places(normalized: str) -> bool:
    return bool(_nearby_kinds().search(normalized.replace("universities", "university")))
