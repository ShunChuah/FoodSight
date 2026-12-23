import re
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Any

from ..query_generation.cypher_generation import load_vocabulary
from ..shared.config import policy
from ..shared.diagnostics import kg_debug, note_turn
from ..shared.messages import response, wording
from .presentation import comparison_evidence
from .ranking import fits_wish, preferences

NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
CLOCK = re.compile(r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b|\b\d{1,2}:\d{2}\b", re.IGNORECASE)
NOT_CHECKED = {"record_id", "fields"}


def _numbers(text: str) -> list[float]:
    found = []
    for match in NUMBER.findall(CLOCK.sub(" ", text)):
        try:
            found.append(float(match.replace(",", "")))
        except ValueError:
            continue
    return found


# "RM" with no figure after it reads as broken.
EMPTY_PRICE = re.compile(r"\bRM\b(?!\s*\d)", re.IGNORECASE)


def _supported(sentence: str, known: list[float]) -> bool:
    if EMPTY_PRICE.search(sentence):
        return False
    return all((value.is_integer() and value <= 12)
               or any(abs(value - figure) <= (max(1.0, 0.02 * figure) if figure >= 10 else 0.05) for figure in known)
               for value in _numbers(sentence))


# The answer model explains the figures; a sentence with a figure it was not given is dropped, not shown.
def _checked_payload(payload: Any, known: list[float], streaming: bool = False) -> Any:
    if isinstance(payload, dict):
        return {name: value if name in NOT_CHECKED else _checked_payload(value, known, streaming)
                for name, value in payload.items()}
    if isinstance(payload, list):
        return [_checked_payload(item, known, streaming) for item in payload]
    if not isinstance(payload, str):
        return payload
    sentences = re.split(r"(?<=[.!?])\s+", payload)
    unfinished = sentences.pop() if streaming and sentences and not sentences[-1].rstrip().endswith((".", "!", "?")) \
        else None
    kept = [sentence for sentence in sentences if _supported(sentence, known)]
    if len(kept) < len(sentences) and not streaming:
        dropped = [sentence for sentence in sentences if sentence not in kept]
        kg_debug("Dropped sentences with figures not in the evidence", dropped)
        note_turn(unsupported_figures=dropped)
    return " ".join(kept + ([unfinished] if unfinished else [])).strip()


SUPERLATIVES = {
    "average_price": r"cheapest|lowest (?:average )?price|least expensive|most affordable",
    "average_rating": r"highest[- ]rated|highest rating|best[- ]rated|top[- ]rated|best rating",
    # "the closest match" is about fit, not distance.
    "distance_m": r"(?:closest|nearest)(?!\s+(?:[\w'-]+\s+){0,3}?(?:match|option|alternative|thing|choice|substitute)"
                  r"|\s+(?:station|mrt|lrt|bus))|shortest distance",
    "review_count": r"most[- ]reviewed|most reviews|widest praise",
}
# Dish and style keywords from the cuisine vocabulary ("Omakase", "Nasi Lemak"), longest first.
@lru_cache(maxsize=1)
def _dish_terms() -> tuple[str, ...]:
    values = load_vocabulary()["columns"]["cuisine.name"]["values"]
    terms = {label.lower() for value, detail in values.items() for label in detail.get("includes", [])
             if label.lower() != str(detail.get("origin_country", "")).lower()}
    return tuple(sorted((term for term in terms if _not_a_cuisine(term)), key=len, reverse=True))


# Cuisines, kinds of place ("mamak") and ranking wishes are never dishes.
def _not_a_cuisine(term: str) -> bool:
    names = [name.lower() for name in load_vocabulary()["columns"]["cuisine.name"]["values"]]
    wishes = {word.lower() for terms in preferences().values() for word in terms}
    kinds = {word.replace("_", " ").lower() for name, entry in policy("recommendation")["categories"].items()
             for word in [name, *entry["types"], *entry["venues"]]}
    return term not in policy("dishes")["not_dishes"] and term not in wishes and term not in kinds \
        and not any(term in name or name in term for name in names)


class Dish(str):
    """A dish name that also carries the other ways it is spelt ("satay", "sate")."""
    spellings: tuple[str, ...]

    def __new__(cls, name: str, spellings: tuple[str, ...] = ()):
        made = super().__new__(cls, name)
        made.spellings = tuple(dict.fromkeys([name, *spellings]))
        return made


def spellings(dish: str) -> tuple[str, ...]:
    return getattr(dish, "spellings", None) or (str(dish),)


def singular_forms(word: str) -> tuple[str, ...]:
    if len(word) <= 3 or not word.endswith("s") or word.endswith("ss"):
        return (word,)
    return tuple(dict.fromkeys([word, word[:-1], *([word[:-2]] if word.endswith("es") else [])]))


def dish_words(dish: str) -> str:
    def spelt(spelling: str) -> str:
        *first, last = spelling.split()
        ending = "(?:" + "|".join(re.escape(form) for form in singular_forms(last)) + ")"
        return r"[\s-]+".join([*(re.escape(word) for word in first), ending])

    return "(?:" + "|".join(spelt(spelling) for spelling in spellings(dish) if spelling.split()) + ")(?:e?s)?"


def asked_dish(question: str, parameters: dict[str, Any], places: list[Any] | None = None,
               spelt: list[str] | None = None) -> str | None:
    dish = _asked_dish(question, parameters, places, spelt or [])
    return Dish(dish, _other_spellings(dish, spelt or [])) if dish else None


def _asked_dish(question: str, parameters: dict[str, Any], places: list[Any] | None, spelt: list[str]) -> str | None:
    named = parameters.get("dish")
    if isinstance(named, str) and named.strip():
        return named.strip().lower()
    # "Nasi Lemak Bumbung" names a place, not a dish.
    names = [re.sub(r"\W", "", "".join(map(str, words)).lower())
             for words in [*(places or []), parameters.get("name_words")] if isinstance(words, list)]
    own = spelt[:1] if spelt and (set(spelt) & set(_dish_terms()) or _not_a_cuisine(spelt[0])) else []
    # Longest first, so "claypot noodles" beats "claypot".
    known = sorted(dict.fromkeys([*_dish_terms(), *own]), key=len, reverse=True)
    return next((term for term in known if re.search(rf"\b{re.escape(term)}(?:e?s)?\b", question, re.IGNORECASE)
                 and not any(re.sub(r"\W", "", term) in name for name in names)), None)


def _other_spellings(dish: str, spelt: list[str]) -> tuple[str, ...]:
    alike = policy("dishes")["spelling_similarity"]
    return tuple(spelling for spelling in spelt if spelling != dish
                 and len(spelling.split()) >= len(dish.split())
                 and SequenceMatcher(None, spelling, dish).ratio() >= alike)


def _dish_text(row: dict[str, Any]) -> str:
    return " ".join(str(row.get(key) or "") for key in ("restaurant_name", "brand", "restaurant_type", "summary"))


# Menus aren't recorded, so a dish is confirmed by name, summary or enough reviews.
def serves_dish(row: dict[str, Any], dish: str) -> bool:
    mentions = row.get("reviews_mentioning_dish")
    return row.get("dish_named") is True or bool(re.search(rf"\b{dish_words(dish)}\b", _dish_text(row), re.IGNORECASE)) \
        or isinstance(mentions, int) and mentions >= policy("dishes")["min_review_mentions"]


def dish_evidence(row: dict[str, Any], dish: str) -> str:
    if re.search(rf"\b{dish_words(dish)}\b", _dish_text(row), re.IGNORECASE):
        return response("dish.evidence_named", dish=dish)
    if serves_dish(row, dish):
        return response("dish.evidence_reviews", dish=dish, count=row["reviews_mentioning_dish"])
    return response("dish.evidence_unconfirmed", dish=dish)


def dish_note(rows: list[dict[str, Any]], dish: str, wider: bool = False) -> str | None:
    confirmed = [row["restaurant_name"] for row in rows if serves_dish(row, dish) and row.get("restaurant_name")]
    if not confirmed:
        note = response("dish.unconfirmed", dish=dish, count=len(rows))
        return f"{note} {response('wishes.wider')}" if wider else note
    if len(confirmed) < len(rows):
        return response("dish.some_confirmed" if len(confirmed) > 1 else "dish.one_confirmed",
                        names=_names(confirmed), dish=dish, others=len(rows) - len(confirmed))
    return None


def _names(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def asked_wishes(intent: dict[str, Any] | None, question: str) -> dict[str, str]:
    known, wishes = preferences(), {}
    for wish in (intent or {}).get("preferences") or []:
        if wish in known:
            used = [term for term in known[wish] if re.search(rf"\b{re.escape(term)}\b", question, re.IGNORECASE)]
            wishes[wish] = "(?:" + "|".join(r"[\s-]+".join(map(re.escape, term.split()))
                                            for term in used or known[wish]) + ")(?:e?s)?"
    return wishes


def wish_note(rows: list[dict[str, Any]], wishes: dict[str, str], day: str | None = None,
              wider: bool = False) -> str | None:
    labels, notes, unmet = wording("wishes")["labels"], [], []
    for wish in wishes:
        label = labels.get(wish, wish.replace("_", " "))
        named = [row for row in rows if row.get("restaurant_name")]
        fitting = [row["restaurant_name"] for row in named if fits_wish(row, wish, day)]
        missing = [row["restaurant_name"] for row in named if row["restaurant_name"] not in fitting]
        if not fitting:
            unmet.append(label)
        elif len(missing) and len(fitting) > len(missing):
            notes.append(response("wishes.most", names=_names(missing), wish=label, others=len(missing)))
        elif missing:
            notes.append(response("wishes.some", names=_names(fitting), count=len(fitting), wish=label,
                                  others=len(missing)))
    if unmet:
        notes.insert(0, response("wishes.none", wish=" or ".join(unmet), count=len(rows)))
        notes += [response("wishes.wider")] if wider else []
    return " ".join(notes) or None


def supported_claims(payload: Any, rows: list[dict[str, Any]], dish: str | None = None,
                     wishes: dict[str, str] | None = None, day: str | None = None) -> Any:
    if not isinstance(payload, dict):
        return payload
    supported = {item["metric"] for item in comparison_evidence(rows) if len(item["names"]) < len(rows)}
    unsupported = [pattern for metric, pattern in SUPERLATIVES.items() if metric not in supported] if len(rows) > 1 \
        else []
    names = [str(row["restaurant_name"]) for row in rows if row.get("restaurant_name")]
    unmet = [_unmet(row, dish, wishes or {}, day) for row in rows]
    noted = list(dict.fromkeys(words for words_here in unmet for words in words_here))
    nobody = [words for words in noted if all(words in words_here for words_here in unmet)]
    checked = {}
    for key, value in payload.items():
        if key == "restaurants" and isinstance(value, list):
            checked[key] = [_checked_place(item, unmet, unsupported, names) for item in value]
        elif isinstance(value, str):
            checked[key] = _claims(value, noted if key == "introduction" else nobody, unsupported, names)
        else:
            checked[key] = value
    return checked


def _unmet(row: dict[str, Any], dish: str | None, wishes: dict[str, str], day: str | None) -> list[str]:
    return [*([dish_words(dish)] if dish and not serves_dish(row, dish) else []),
            *(words for wish, words in wishes.items() if not fits_wish(row, wish, day))]


def _checked_place(item: Any, unmet: list[list[str]], unsupported: list[str], names: list[str]) -> Any:
    if not isinstance(item, dict):
        return item
    match = re.fullmatch(r"R(\d+)", str(item.get("record_id", "")))
    words = unmet[int(match[1]) - 1] if match and 0 < int(match[1]) <= len(unmet) else []
    return {key: _claims(value, words, unsupported, names) if isinstance(value, str) and key != "record_id"
            else value for key, value in item.items()}


def _claims(text: str, unmet: list[str], unsupported: list[str], names: list[str]) -> str:
    if unsupported:
        sentences = re.split(r"(?<=[.!?])\s+", text)
        pattern = re.compile(rf"\b(?:{'|'.join(unsupported)})\b", re.IGNORECASE)
        kept = [sentence for sentence in sentences if not pattern.search(sentence)]
        if len(kept) < len(sentences):
            note_turn(unsupported_comparisons=[sentence for sentence in sentences if sentence not in kept])
        text = " ".join(kept)
    for words in unmet:
        text = _without_words(text, words, names)
    return text.strip()


CLAUSE_BREAK = re.compile(r"[,;]\s+|\s+[—–-]\s+")
# A clause head with no noun yet ("This casual").
DANGLING = re.compile(r"\b(?:a|an|the|this|that|these|those|its|their|our|your)(?:\s+[\w-]+)?\s*$", re.IGNORECASE)


def _without_words(text: str, words: str, names: list[str]) -> str:
    masked = {f"\x00{index}\x00": name for index, name in enumerate(names) if re.search(words, name, re.I)}
    for token, name in masked.items():
        text = text.replace(name, token)
    text = re.sub(rf",?\s+(?:like|such as|including|especially)\s+{words}\b|\s*\b{words}[- ](?:style|inspired)\b",
                  "", text, flags=re.IGNORECASE)
    mention, kept = re.compile(rf"\b{words}\b", re.IGNORECASE), []
    for sentence in re.split(r"(?<=[.!?])\s+", text.strip()):
        found = mention.search(sentence)
        if not found:
            kept.append(sentence)
            continue
        breaks = list(CLAUSE_BREAK.finditer(sentence, 0, found.start()))
        # "a traditional, no-frills spot": that comma is not a clause end.
        while breaks and DANGLING.search(sentence[:breaks[-1].start()]):
            breaks.pop()
        head = sentence[:breaks[-1].start()].rstrip() if breaks else ""
        if re.search(r"\w", head):
            kept.append(head + (sentence[-1] if sentence[-1] in ".!?" else "."))
    text = " ".join(kept)
    text = re.sub(r"\b([Aa])n?\s+(?=[aeiouAEIOU])", r"\1n ", text)
    text = re.sub(r"\b([Aa])n\s+(?=[^aeiouAEIOU\W])", r"\1 ", text)
    text = re.sub(r"\s{2,}", " ", re.sub(r"\s+([,.;])", r"\1", text))
    for token, name in masked.items():
        text = text.replace(token, name)
    return text
