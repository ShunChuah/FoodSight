# Rule-based screen before any LLM call: off-topic requests and food data the graph does not have.

import re
from dataclasses import dataclass
from functools import lru_cache

from ..shared.config import policy
from ..shared.messages import response
from ..shared.neo4j import execute_cypher
from ..shared.text import contains_phrase, normalize_query_text
from .cypher_generation import load_vocabulary

FNB_ENTITY_TERMS = {
    "bakery", "beverage", "beverages", "boba", "breakfast", "brunch",
    "cafe", "cafes", "coffee", "craving", "cuisine", "dessert", "desserts",
    "dinner", "dining", "dish", "dishes", "drink", "drinks", "eat", "fastfood", "food",
    "hungry", "lunch", "meal", "menu", "restaurant", "restaurants", "supper",
    "want to drink", "want to eat", "what should i eat", "what to eat",
}

NON_FNB_TERMS = {
    "cryptocurrency", "flight", "football", "hotel", "movie", "movies",
    "politics", "president", "programming", "python", "stock market",
    "weather",
}

_NON_FNB_TOPICS = "|".join(re.escape(term) for term in sorted(NON_FNB_TERMS))
CLEAR_NON_FNB_REQUEST = re.compile(
    r"^(?:please\s+)?(?:(?:(?:tell|teach) me about|explain|discuss|"
    r"what is|what are|what's|who is|help me with)\s+)?(?:the\s+)?"
    rf"(?:{_NON_FNB_TOPICS})(?:\s+(?:today|now|please))?[.!?]*$"
)
WEATHER_REQUEST = re.compile(
    r"^(?:please\s+)?(?:(?:what(?:'s| is)|how(?:'s| is))\s+(?:the\s+)?weather"
    r"|(?:check|tell me about|show me|give me)\s+(?:the\s+)?weather|weather)"
    r"(?:[.!?]*$|\s+(?:today|tomorrow|now|forecast|like|in|at|near|around)\b)"
)

UNSUPPORTED_CAPABILITY_PATTERNS = (
    (r"\brecipes?\b", "recipes"),
    (r"\b(?:calories?|nutrition|nutritional)\b", "nutrition information"),
    (r"\b(?:allergens?|allergies)\b", "allergen information"),
    (r"\brevenue\b", "revenue"),
    (r"\bsales forecast\b", "sales forecasts"),
    (r"\bmonthly sales\b", "monthly sales"),
    (r"\bopening cost\b", "opening costs"),
    (r"\boperating cost\b", "operating costs"),
    (r"\brental cost\b", "rental costs"),
    (r"\bstartup cost\b", "startup costs"),
    (r"\bbudget\s+to\s+open\b", "startup budget"),
    (r"\bcalculate\s+(?:the\s+)?budget\b", "startup budget"),
    (r"\bhow\s+much\s+(?:budget|money|capital)\b", "startup budget"),
    (r"\bstartup\s+budget\b", "startup budget"),
    (r"\bstarting\s+budget\b", "startup budget"),
    (r"\bhow\s+much\s+(?:can|could|does|do|will|would)\b.*\b(?:make|earn)\b", "revenue"),
    (r"\bfoot\s*traffic\b|\bfootfall\b", "foot traffic"),
)
NO_FOOD_WORD_NEEDED = {"foot traffic"}


@dataclass(frozen=True)
class ScopeDecision:
    status: str
    scope: str | None = None
    reason: str | None = None
    suggestions: tuple[str, ...] = ()


def classify_query_scope(user_query: str, conversation_context: str = "No previous conversation.") -> ScopeDecision:
    normalized = normalize_query_text(user_query)
    if asks_for_alcohol(normalized):
        return ScopeDecision(status="unsupported", scope="fnb", reason=response("alcohol.decline"),
                             suggestions=tuple(policy("alcohol")["suggestions"]))
    if CLEAR_NON_FNB_REQUEST.fullmatch(normalized) or WEATHER_REQUEST.match(normalized):
        return ScopeDecision(status="out_of_scope")
    fnb_signal = has_fnb_signal(user_query)
    unsupported = _unsupported_capabilities(normalized)
    scope = _fnb_scope(normalized, conversation_context, fnb_signal)
    if unsupported and (about_food(user_query) or NO_FOOD_WORD_NEEDED.intersection(unsupported)):
        return ScopeDecision(status="unsupported", scope=scope,
                             reason=response("errors.unsupported_capability", capabilities=", ".join(unsupported)))
    # Missing keywords are not evidence that the request is unrelated: the model decides.
    return ScopeDecision(status="supported", scope=scope or "fnb")


# Pubs, bars and alcohol (policy "alcohol"): phrases that only look like them ("salad bar", "alcohol-free",
# "does it serve alcohol") are taken out first, so a halal check or a juice bar is never refused.
def asks_for_alcohol(text: str) -> bool:
    settings = policy("alcohol")
    text = normalize_query_text(text)
    for phrase in sorted(settings["not_alcohol"], key=len, reverse=True):
        text = re.sub(rf"(?<!\w){re.escape(phrase)}(?!\w)", " ", text)
    return contains_phrase(text, set(settings["terms"]))


def has_fnb_signal(text: str) -> bool:
    return contains_phrase(normalize_query_text(text), FNB_ENTITY_TERMS)


@lru_cache(maxsize=1)
def _food_terms() -> re.Pattern:
    terms = {"food", "eat", "eats", "drink", "drinks", "dish", "dishes", "meal", "meals", "dinner", "lunch", "breakfast"}
    for column in load_vocabulary()["columns"].values():
        for value, detail in column["values"].items():
            terms.add(value.replace("_", " "))
            terms.update(detail.get("includes", []) if isinstance(detail, dict) else [])
    pattern = "|".join(sorted((re.escape(term.casefold()) for term in terms if len(term) > 2), key=len, reverse=True))
    return re.compile(rf"(?<!\w)(?:{pattern})(?!\w)")


def about_food(text: str) -> bool:
    return has_fnb_signal(text) or bool(_food_terms().search(text.casefold()))


# How many food and drink words from the vocabulary a text uses, counting repeats.
def food_words(text: str) -> int:
    return len(_food_terms().findall(text.casefold()))


def _fnb_scope(normalized: str, conversation_context: str, fnb_signal: bool) -> str | None:
    if not fnb_signal:
        normalized = normalize_query_text(" ".join(
            line.removeprefix("User:") for line in conversation_context.splitlines() if line.startswith("User:")))
        if not contains_phrase(normalized, FNB_ENTITY_TERMS):
            return None
    return "fnb"


def _unsupported_capabilities(normalized: str) -> list[str]:
    found = _capabilities(normalized)
    return _capabilities(_without_names(normalized)) if found else found


def _capabilities(text: str) -> list[str]:
    return sorted({label for pattern, label in UNSUPPORTED_CAPABILITY_PATTERNS if re.search(pattern, text)})


RESTAURANT_NAMES = "MATCH (r:Restaurant) WHERE r.name IS NOT NULL RETURN DISTINCT r.name AS name"
_NAMES: list = []


def _name_words(text: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[a-z0-9]+", str(text).casefold().replace("'", "").replace("’", "")))


def _restaurant_names() -> list[tuple[str, ...]]:
    if not _NAMES:
        found = execute_cypher(RESTAURANT_NAMES, {}, timeout_seconds=10, purpose="restaurant names")
        if found.status == "success":
            _NAMES.extend({words for row in found.records if len(words := _name_words(row["name"])) > 1})
    return _NAMES


def in_restaurant_name(text: str) -> bool:
    said = _name_words(text)
    return len(said) > 1 and any(name[start:start + len(said)] == said
                                 for name in _restaurant_names() for start in range(len(name) - len(said) + 1))


# Restaurant names are removed so "Secret Recipe" is never a recipe request.
def _without_names(normalized: str) -> str:
    said = _name_words(normalized)
    named = set()
    for name in _restaurant_names():
        for start in range(len(said)):
            for offset in range(len(name)):
                length = 0
                while start + length < len(said) and offset + length < len(name) \
                        and said[start + length] == name[offset + length]:
                    length += 1
                if length > 1:
                    named.update(range(start, start + length))
    return " ".join(word for index, word in enumerate(said) if index not in named)
