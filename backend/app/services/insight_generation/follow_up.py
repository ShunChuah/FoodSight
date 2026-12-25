# The follow-up question: the smallest change to the search that the graph shows finds a fitting place.

from dataclasses import dataclass, replace
from time import perf_counter
from typing import Any, Callable

from ...contracts import QueryPlan
from ..query_generation.cypher_generation import DEFAULT_RADIUS
from ..shared.config import policy
from ..shared.messages import response
from . import ledger
from .graph_reads import ANSWER_SECONDS, USER_RADIUS, _area_parameters, _query_time, _run, _with_restaurant_details
from .presentation import radius_label
from .why_empty import Requirement, graded, offer_places, past_limit, requirements


@dataclass(frozen=True)
class FollowUp:
    question: str
    reply: str


Wanted = Callable[[dict[str, Any]], bool]
Fit = Callable[[int], str]


def follow_up(plan: QueryPlan, rows: list[dict[str, Any]], needs: tuple, meal: bool, meal_missed: bool, few: bool,
              area_search: bool, deadline: float | None) -> FollowUp | None:
    lacking = ledger.unmet_by_all(rows, needs)
    not_meals = set(policy("meals")["not_meals"]) if meal else set()
    shown = {row.get("restaurant_id") for row in rows}

    def listed(row: dict[str, Any]) -> bool:
        return row.get("restaurant_id") not in shown and row.get("restaurant_type") not in not_meals \
            and all(ledger.judge(row, need) if need.kind == "dish" else ledger.judge(row, need) is not False
                    for need in needs if need.kind in ("dish", "wish"))

    if lacking or meal_missed:
        def wanted(row: dict[str, Any]) -> bool:
            return listed(row) and all(ledger.judge(row, need) for need in lacking)

        wish = " or ".join(need.label for need in lacking)
        fit: Fit = (lambda count: response("follow_up.fit_wish", count=count, wish=wish)) if lacking \
            else (lambda count: response("follow_up.fit_meal", count=count))
        lead = ""
    elif few and area_search:
        wanted = listed
        fit = lambda count: response("follow_up.fit_more")
        lead = response("follow_up.only_these", count=len(rows)) + " "
    else:
        return None
    for change in (_closer_limit, _further_out, _whole_city if area_search else None):
        if change is None or _late(deadline):
            continue
        offer = change(plan, wanted, fit, deadline)
        if offer:
            return replace(offer, question=lead + offer.question)
    return None


def _closer_limit(plan: QueryPlan, wanted: Wanted, fit: Fit, deadline: float | None) -> FollowUp | None:
    for requirement in requirements(plan.cypher, plan.parameters):
        if not graded(requirement):
            continue
        limit = requirement.values[0] if requirement.values else None
        near = past_limit(plan, requirement, policy("results")["maximum_limit"], _query_time(deadline))
        values = {place: value for place, value in near if not _within(requirement, value, limit)}
        found = [row for row in _details(list(values), deadline) if wanted(row)]
        value = values[found[0]["restaurant_id"]] if found else None
        places = offer_places(requirement, value)
        if places:
            count = sum(_within(requirement, values[row["restaurant_id"]], value) for row in found)
            return FollowUp(response("follow_up.limit", places=places, fit=fit(count)),
                            response("why_empty.anyway_reply", places=places))
    return None


def _within(requirement: Requirement, value: float, offered: float) -> bool:
    return value <= offered if requirement.operator in ("<", "<=") else value >= offered


def _further_out(plan: QueryPlan, wanted: Wanted, fit: Fit, deadline: float | None) -> FollowUp | None:
    found = USER_RADIUS.search(plan.cypher)
    name = found[1] if found else None
    current = plan.parameters.get(name) if name else None
    if name == DEFAULT_RADIUS or not isinstance(current, (int, float)) or isinstance(current, bool):
        return None
    for step in policy("near_misses")["wider_radius_meters"]:
        if step <= current or _late(deadline):
            continue
        matches = _matching(replace(plan, parameters={**plan.parameters, name: step}), wanted, deadline)
        if matches:
            distance = radius_label(step)
            return FollowUp(response("follow_up.radius", distance=distance, fit=fit(len(matches))),
                            response("why_empty.radius_reply", distance=distance))
    return None


def _whole_city(plan: QueryPlan, wanted: Wanted, fit: Fit, deadline: float | None) -> FollowUp | None:
    areas = _area_parameters(plan)
    if not areas or any(how == "equals" for _, _, how in areas):
        return None
    anywhere = {**plan.parameters, **{name: "(?i).*" if how == "pattern" else "" for name, _, how in areas}}
    matches = _matching(replace(plan, parameters=anywhere), wanted, deadline)
    return FollowUp(response("follow_up.city", fit=fit(len(matches))), response("follow_up.city_reply")) \
        if matches else None


def _matching(plan: QueryPlan, wanted: Wanted, deadline: float | None) -> list[dict[str, Any]]:
    execution = _run(plan, deadline, more_candidates=True)
    if execution.status != "success":
        return []
    ids = list(dict.fromkeys(row["restaurant_id"] for row in execution.records if row.get("restaurant_id") is not None))
    return [row for row in _details(ids, deadline) if wanted(row)]


def _details(ids: list[Any], deadline: float | None) -> list[dict[str, Any]]:
    return _with_restaurant_details([{"restaurant_id": i} for i in ids], deadline) if ids else []


def _late(deadline: float | None) -> bool:
    return deadline is not None and perf_counter() > deadline - ANSWER_SECONDS
