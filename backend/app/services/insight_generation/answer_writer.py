import json
import re
from time import perf_counter
from typing import Any, Callable

from ...contracts import AnswerResult, RetrievalResult
from ..query_generation.cypher_generation import MARKET_ANALYSES, RESTAURANT_DETAILS_FIELD
from ..shared.config import policy
from ..shared.diagnostics import kg_debug, log_timing, note_turn
from ..shared.progress import TurnCancelled
from ..shared.messages import response
from .analysis_answer import _analysis
from .answer_checks import _checked_payload, _numbers, asked_dish, asked_wishes, dish_note, supported_claims, wish_note
from .answer_evidence import _restaurant_evidence, asked_day
from .answer_model import _model_answer
from .answer_prompts import ANSWER_INSTRUCTIONS, CARD_FORMAT, COMPARE_FORMAT, LIST_FORMAT, NOTE_SHOWN
from .answer_text import _earlier_chat, _without_markers
from .graph_query import few_area_matches, is_the_named_place, named_places, wish_unmet_in_area
from .mix_answer import mix_answer
from .opening_hours import weekday_today
from .restaurant_answer import _brand_branches, _render_model_answer, _restaurant_fallback, brand_view


def generate_answer(
    user_query: str,
    retrieval: RetrievalResult,
    *,
    conversation_context: str = "No previous conversation.",
    deadline: float | None = None,
    on_answer: Callable[[str], None] | None = None,
) -> AnswerResult:
    # on_answer gets the full answer so far, not a delta.
    started_at = perf_counter()
    result = _answer(user_query, retrieval, conversation_context, deadline, on_answer)
    log_timing("answer.generation", started_at, status=result.status, used_llm=result.used_llm)
    return result


ANALYSIS_LAYOUTS = ("areas", "reviews", "restaurants", "groups")


# Cards are the places an answer names; pattern answers (density, breakdowns, prices) name none.
def _named_rows(rows: list[dict[str, Any]], layout: str) -> list[dict[str, Any]]:
    if layout in ("list", "card", "compare", "restaurants", "reviews"):
        return rows
    if layout == "groups":
        return (rows[0].get("counted_places") or [])[:policy("market_mix")["table_rows"]] if len(rows) == 1 else []
    if layout == "areas":
        return [place for row in rows for place in row.get("main_competitors") or [] if place]
    if layout == "mix":
        return [{"restaurant_id": place} for row in rows for place in row.get("existing_ids") or []]
    return []


def answer_places(rows: list[dict[str, Any]], layout: str) -> tuple[str, ...]:
    named = _named_rows(rows, layout)
    ids = dict.fromkeys(str(row["restaurant_id"]) for row in named if row.get("restaurant_id") is not None)
    return tuple(ids)[:policy("results")["place_cards"]]


def answer_layout(retrieval: RetrievalResult) -> str:
    rows, plan = retrieval.records, retrieval.query_plan
    if rows and rows[0].get("analysis") in MARKET_ANALYSES:
        return "mix"
    restaurants = bool(rows) and all(row.get("restaurant_name") for row in rows)
    # A card is the named place itself: asked about in detail, or the one place the question names ("where is
    # malgudi"). A competitor of it (rows with anchor_id) is a list.
    card = (restaurants and len(rows) == 1
            and (RESTAURANT_DETAILS_FIELD in plan.requested_fields or is_the_named_place(plan, rows[0]))
            and rows[0].get("anchor_id") is None and not rows[0].get("competitor_of"))
    shortlist = bool(rows) and not restaurants and all("main_competitors" in row for row in rows)
    reviews = any("review" in row for row in rows)
    # A place's competitors (competitor_of) are a business question whoever asks.
    competing = restaurants and any(row.get("competitor_of") for row in rows)
    # Market figures and reviews across places always get an analysis; places only when a business asked.
    if (plan.business or competing or shortlist or not restaurants or (reviews and not card)) and (not card or reviews):
        return "areas" if shortlist else "reviews" if reviews else "restaurants" if restaurants else "groups"
    if card:
        return "card"
    picks_one = plan.intent.get("answer") == "pick_one"
    return "compare" if len(rows) >= 2 and (len(named_places(plan)) >= 2 or picks_one) else "list"


# Only the places the model has started describing.
# Show nothing until the model has written an opening.
def _with_opening(payload: Any) -> Any:
    if not isinstance(payload, dict) or not isinstance(payload.get("introduction"), str) \
            or not payload["introduction"].strip():
        raise ValueError("invalid_response_json")
    return payload


def _described_rows(payload: dict | None, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    numbers = [int(match.group(1)) for item in (payload or {}).get("restaurants") or []
               if isinstance(item, dict) and ("description" in item or "best_for" in item)
               and (match := re.fullmatch(r"R(\d+)", str(item.get("record_id", ""))))]
    return rows[:max(numbers, default=0)]


def _answer(user_query: str, retrieval: RetrievalResult, conversation_context: str,
            deadline: float | None, on_answer: Callable[[str], None] | None = None) -> AnswerResult:
    if retrieval.status == "no_results":
        return AnswerResult(status="no_results", text=retrieval.message or response("errors.no_results"))
    if retrieval.status == "clarification_required":
        return AnswerResult(status="clarification_required", text=retrieval.message or response("errors.clarify"))
    if retrieval.status == "success" and not retrieval.records and retrieval.message:
        return AnswerResult(status="success", text=retrieval.message, used_llm=True)
    if retrieval.status != "success":
        status = "unsupported" if retrieval.status == "unsupported" else "fallback"
        return AnswerResult(status=status, text=retrieval.message or response("errors.retrieval"))

    note = retrieval.message
    rows = [brand_view(row) for row in retrieval.records]
    layout = answer_layout(retrieval)
    note_turn(layout=layout)
    if layout == "mix":
        return mix_answer(user_query, rows, note, conversation_context, deadline, on_answer,
                          business=retrieval.query_plan.business, places=answer_places(rows, layout))
    if layout in ANALYSIS_LAYOUTS:
        return _analysis(user_query, rows, note, conversation_context, deadline, layout, on_answer,
                         business=retrieval.query_plan.business,
                         counted=retrieval.query_plan.cypher if layout in ("groups", "reviews") else "",
                         places=answer_places(rows, layout))
    card = layout == "card"
    if layout == "compare":
        rows = _brand_branches(rows, named_places(retrieval.query_plan))
    intent = retrieval.query_plan.intent
    dish = None if card else asked_dish(user_query, retrieval.query_plan.parameters, intent.get("places"),
                                        intent.get("dish_spellings"))
    wishes, day = {} if card else asked_wishes(intent, user_query), asked_day(intent)
    dish_wider = bool(dish) and retrieval.dish_elsewhere
    wider = bool(wishes) and not dish_wider and wish_unmet_in_area(retrieval.query_plan, retrieval.records)
    for unconfirmed in (dish_note(rows, dish, dish_wider) if dish else None,
                        wish_note(rows, wishes, day, wider) if wishes else None):
        if unconfirmed:
            note = f"{note}\n\n{unconfirmed}" if note else unconfirmed
    evidence = _restaurant_evidence(rows, card, day=day, dish=dish)
    places = answer_places(rows, layout)
    fallback = _restaurant_fallback(rows, card, user_query, compare=layout == "compare")
    if note:
        fallback = f"{note}\n\n{fallback}"

    context = _earlier_chat(conversation_context)
    if card:
        context += f"Today is {weekday_today().capitalize()}.\n\n"
    compare = layout == "compare"
    if few_area_matches(retrieval.query_plan, rows) and not wider and not dish_wider:
        context += (f"Only {len(rows)} place{'s' if len(rows) > 1 else ''} in the area the user asked about "
                    "match. In the conclusion, say so in a few words and offer to look across Petaling Jaya.\n\n")
    if note:
        context += NOTE_SHOWN.format(note=note) + "\n\n"
    prompt = context + f"Latest question: {user_query}\n\nEvidence:\n" + "\n".join(
        f"[R{index}] {json.dumps(item, ensure_ascii=False, default=str)}" for index, item in enumerate(evidence, 1))
    output_format = CARD_FORMAT if card else COMPARE_FORMAT if compare else LIST_FORMAT
    known = _numbers(prompt)
    try:
        answer = _model_answer(
            prompt, ANSWER_INSTRUCTIONS + "\n\n" + output_format, deadline,
            lambda payload: _render_model_answer(
                supported_claims(_checked_payload(_with_opening(payload), known), rows, dish, wishes, day),
                rows, card, user_query, compare, note=note or ""),
            lambda payload: _render_model_answer(
                supported_claims(_checked_payload(_with_opening(payload), known, streaming=True), rows, dish,
                                 wishes, day),
                rows if card else _described_rows(payload, rows), card, user_query, compare, note=note or ""),
            note, on_answer)
        if answer is None:
            return AnswerResult(status="fallback", text=fallback, places=places)
        if not answer:
            raise ValueError("invalid_response_json")
    except TurnCancelled:
        raise
    # Any failure while writing still shows the places found, written out without the model.
    except Exception as exc:
        kg_debug("Answer used the written-out fallback", {"reason": f"{type(exc).__name__}: {exc}"})
        return AnswerResult(status="fallback", text=fallback, places=places)
    answer = _without_markers(answer)
    return AnswerResult(status="success", text=f"{note}\n\n{answer}" if note else answer, used_llm=True,
                        places=places)
