# What the user asked for, judged once per place: the opening note, the PJ offer, the answer's evidence and the
# claim checks all read these verdicts, so they never disagree.

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from ...contracts import QueryPlan
from ..shared.messages import response, wording
from .answer_checks import Dish, asked_dish, dish_evidence, dish_words, serves_dish
from .answer_evidence import asked_day
from .presentation import money_label
from .ranking import _list, meal_served, preferences, price_band, price_tiers, recommendation_intent

# dish and wish are judged per place; budget and not_recorded are said of the whole search.
PER_PLACE = ("dish", "wish")


@dataclass(frozen=True)
class Need:
    key: str
    kind: str
    label: str
    # The user's words for it, so a claim about a place that lacks it can be cut.
    words: str | None = None
    dish: Dish | None = None
    day: str | None = None
    count: int = 1

    @property
    def per_place(self) -> bool:
        return self.kind in PER_PLACE


def own_price(parameters: dict[str, Any]) -> bool:
    return any(isinstance(value, (int, float)) and not isinstance(value, bool) and "price" in name
               for name, value in parameters.items())


# search: a search for places (not a business question), where a budget wish can be checked.
def asked(question: str, plan: QueryPlan, search: bool = True) -> tuple[Need, ...]:
    intent = plan.intent or {}
    needs: list[Need] = []
    dish = asked_dish(question, plan.parameters, intent.get("places"), intent.get("dish_spellings"))
    if dish:
        needs.append(dish_need(dish))
    labels, day = wording("wishes")["labels"], asked_day(intent)
    for wish, words in _wishes(intent, question).items():
        needs.append(Need(wish, "wish", labels.get(wish, wish.replace("_", " ")), words, day=day))
    if search and (intent.get("budget") is True or intent.get("price_position") == "budget") \
            and not own_price(plan.parameters):
        needs.append(Need("budget", "budget", "budget"))
    things = [thing for thing in intent.get("not_recorded") or [] if not _covered(thing, needs)]
    if things:
        needs.append(Need("not_recorded", "not_recorded", _join(things, "or"), count=len(things)))
    return tuple(needs)


def dish_need(dish: Dish | str) -> Need:
    return Need("dish", "dish", str(dish), dish_words(dish), dish=dish)


def _wishes(intent: dict[str, Any], question: str) -> dict[str, str]:
    known, wishes = preferences(), {}
    for wish in intent.get("preferences") or []:
        if wish in known:
            used = [term for term in known[wish] if re.search(rf"\b{re.escape(term)}\b", question, re.IGNORECASE)]
            wishes[wish] = _words(used or known[wish])
    return wishes


def _words(terms: list[str]) -> str:
    return "(?:" + "|".join(r"[\s-]+".join(map(re.escape, term.split())) for term in terms) + ")(?:e?s)?"


# A dish or a wish the user asked for is recorded, so it is never also "not recorded".
def _covered(thing: str, needs: list[Need]) -> bool:
    if asked_dish(thing, {}):
        return True
    known = preferences()
    return any(re.search(rf"\b{need.words if need.kind == 'dish' else _words(known[need.key])}\b", thing,
                         re.IGNORECASE) for need in needs if need.per_place)


@lru_cache(maxsize=None)
def _wish_intent(wish: str, day: str | None):
    return recommendation_intent("", {"preferences": [wish], "day": day})


# True: the place clearly has it; False: it clearly does not; None: the data can't tell.
def judge(row: dict[str, Any], need: Need) -> bool | None:
    return verdict(row, need)[0]


def verdict(row: dict[str, Any], need: Need) -> tuple[bool | None, str | None]:
    if need.kind == "dish":
        return (True if serves_dish(row, need.dish) else None), dish_evidence(row, need.dish)
    if need.kind == "wish":
        return _wish_verdict(row, need)
    if need.kind == "budget":
        band = price_band(row)
        return (True if band == 0 else None if band == len(price_tiers()) else False), None
    return None, None


# Only a value that is the wish itself shows it (cosy is close to quiet, not quiet); a guessed profile shows nothing.
def _wish_verdict(row: dict[str, Any], need: Need) -> tuple[bool | None, str]:
    intent = _wish_intent(need.key, need.day)
    served, said = meal_served(row, intent)
    if served is not None:
        return served, f"{need.label}: {said}"
    full = {value for value, weight in (*intent.ambiance, *intent.segments, *intent.facilities) if weight >= 1}
    profile = [] if row.get("profile_is_a_guess") else [*_list(row.get("ambiance")), *_list(row.get("good_for"))]
    listed = row.get("facilities") if isinstance(row.get("facilities"), list) else []
    described, google = [tag for tag in profile if tag in full], [name for name in listed if name in full]
    if google:
        return True, f"{need.label}: {response('asked.google_lists', tags=_join(google, 'and'))}"
    if described:
        return True, f"{need.label}: {response('asked.described_as', tags=_join(described, 'and').replace('_', ' '))}"
    # A meal with no hours and no dining options listed can't be told either way.
    return (None if _meal(need) else False), f"{need.label}: {response('asked.not_shown')}"


def _meal(need: Need) -> bool:
    intent = _wish_intent(need.key, need.day)
    return bool(intent.opens_by or intent.open_at)


# A place shut for the meal asked, or whose Google dining options leave it out, never fills a list that has other
# places; one whose hours aren't known stays as a close match.
def without_meal_misses(rows: list[dict[str, Any]], needs: tuple[Need, ...]) -> list[dict[str, Any]]:
    for need in needs:
        if need.kind == "wish" and _meal(need):
            rows = [row for row in rows if judge(row, need) is not False] or rows
    return rows


# Words per place of what the user asked for that the place does not show, for the claim checks.
def unmet(rows: list[dict[str, Any]], needs: tuple[Need, ...]) -> list[list[str]]:
    return [[need.words for need in needs if need.per_place and need.words and judge(row, need) is not True]
            for row in rows]


# What each place shows of the request, in words, for the answer model.
def evidence(rows: list[dict[str, Any]], needs: tuple[Need, ...]) -> list[list[str]]:
    return [[said for need in needs if need.per_place and (said := verdict(row, need)[1])] for row in rows]


def unmet_by_all(rows: list[dict[str, Any]], needs: tuple[Need, ...], kind: str = "wish") -> list[Need]:
    return [need for need in needs if need.kind == kind and rows and not any(judge(row, need) for row in rows)]


# One sentence per need, in a fixed order (the dish, the wishes, the budget, what isn't recorded); the only question,
# the offer to look across PJ, comes last.
def opening(needs: tuple[Need, ...], rows: list[dict[str, Any]], wider: bool = False,
            dish_elsewhere: bool = False) -> str | None:
    said, question = [], None
    named = [row for row in rows if row.get("restaurant_name")]
    for need in [need for need in needs if need.kind == "dish"]:
        confirmed = [row["restaurant_name"] for row in named if judge(row, need)]
        if not confirmed:
            said.append(response("dish.unconfirmed", dish=need.label, count=len(rows)))
            question = response("wishes.wider", wish=need.label) if dish_elsewhere else None
        elif len(confirmed) < len(rows):
            said.append(response("dish.some_confirmed" if len(confirmed) > 1 else "dish.one_confirmed",
                                 names=_join(confirmed, "and"), dish=need.label, others=len(rows) - len(confirmed)))
    wishes = [need for need in needs if need.kind == "wish"]
    nowhere = [need.label for need in unmet_by_all(named, tuple(wishes))]
    if nowhere:
        said.append(response("wishes.none", wish=" or ".join(nowhere), count=len(rows)))
        question = question or (response("wishes.wider", wish=" or ".join(nowhere)) if wider else None)
    for need in wishes:
        fitting = [row["restaurant_name"] for row in named if judge(row, need)]
        missing = [row["restaurant_name"] for row in named if not judge(row, need)]
        if fitting and missing and len(fitting) > len(missing):
            said.append(response("wishes.most", names=_join(missing, "and"), wish=need.label, others=len(missing)))
        elif fitting and missing:
            said.append(response("wishes.some", names=_join(fitting, "and"), count=len(fitting), wish=need.label,
                                 others=len(missing)))
    # The budget tier ends where the next one starts (categories.json).
    for need in unmet_by_all(rows, needs, "budget"):
        said.append(response("asked.budget_none", ceiling=money_label(list(price_tiers().values())[1], "MYR")))
    for need in [need for need in needs if need.kind == "not_recorded"]:
        said.append(response("not_recorded.note", things=need.label, count=need.count))
    return " ".join([*said, *([question] if question else [])]) or None


def _join(names: list[str], word: str) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" {word} " + names[-1]
