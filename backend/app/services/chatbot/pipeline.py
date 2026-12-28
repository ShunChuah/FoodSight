# One chat turn: rule-based screen -> Cypher generation (LLM 1) -> answer (LLM 2).

import os
from dataclasses import dataclass, field
from functools import partial
from time import perf_counter
from typing import Callable

from ...contracts import FailureReason, GuardrailDecision
from ..insight_generation import clarification, search_point
from ..insight_generation.answer_writer import generate_answer
from ..insight_generation.graph_evidence import build_graph_evidence
from ..insight_generation.graph_query import query_graph, saved_plan
from ..maps.photos import with_photos
from ..query_generation.coverage import asks_food, coverage_reply
from ..query_generation.gazetteer import words
from ..query_generation.location import resolve_location
from ..query_generation.scope import classify_query_scope
from ..shared import progress
from ..shared.diagnostics import kg_debug, note_turn, turn_record
from ..shared.messages import response
from .conversation_state import after_empty, search_state, shown_places, state_prompt

NO_LOCATION = "No location context provided."
NO_CONVERSATION = "No previous conversation."
LLM_ERROR_ANSWER = response("errors.answer")
LOCATION_REQUEST_ANSWER = response("location.permission", venue="restaurants")
OUT_OF_SCOPE_ANSWER = response("errors.out_of_scope")

# With the chat state, earlier answers only need their opening.
SHORT_ANSWER_CHARACTERS = 300
# Used when RESPONSE_BUDGET_SECONDS is not set.
DEFAULT_RESPONSE_BUDGET_SECONDS = 14.0
MIN_RESPONSE_BUDGET_SECONDS = 6.0
MAX_RESPONSE_BUDGET_SECONDS = 90.0
# Chats saved before pending questions were stored.
NOT_RECORDED = object()


def get_response_budget_seconds() -> float:
    try:
        budget = float(os.getenv("RESPONSE_BUDGET_SECONDS", str(DEFAULT_RESPONSE_BUDGET_SECONDS)))
    except ValueError:
        budget = DEFAULT_RESPONSE_BUDGET_SECONDS
    return max(MIN_RESPONSE_BUDGET_SECONDS, min(budget, MAX_RESPONSE_BUDGET_SECONDS))


@dataclass
class AssistantTurn:
    answer: str
    map_data: dict | None = None
    build_graph: Callable[[], dict | None] | None = None
    quick_replies: list[str] = field(default_factory=list)
    chat_title: str | None = None
    # Why the answer failed, shown with Try again; None for a normal answer.
    failure: FailureReason | None = None
    # None keeps the previous state.
    state: dict | None = None
    # The question this turn asked, for the next turn.
    pending: dict | None = None
    log: dict = field(default_factory=dict, compare=False, repr=False)


def generate_assistant_response(
    messages: list[dict[str, str]],
    location_context: str = NO_LOCATION,
    location_permission_denied: bool = False,
    preflight_decision: GuardrailDecision | None = None,
    deadline: float | None = None,
    title_needed: bool | None = None,
    chat_state: dict | None = None,
    on_answer: Callable[[str], None] | None = None,
    pending_question: dict | None | object = NOT_RECORDED,
) -> AssistantTurn:
    user_query = messages[-1]["content"] if messages else ""
    with turn_record(question=user_query[:300]) as record:
        turn = _respond(user_query, messages, location_context, location_permission_denied, preflight_decision,
                        deadline, title_needed, chat_state, on_answer, pending_question)
    turn.log = record
    return turn


# The request our last question was about, if this message answers it.
def _question_answered(messages: list[dict[str, str]], pending: dict | None) -> str:
    if not (pending and pending.get("options")) or len(messages) < 3:
        return ""
    asked, before = messages[-2], messages[-3]
    return before["content"] if asked["role"] == "assistant" and before["role"] == "user" else ""


def _respond(user_query, messages, location_context, location_permission_denied, preflight_decision, deadline,
             title_needed, chat_state, on_answer, pending_question=NOT_RECORDED) -> AssistantTurn:
    started_at = perf_counter()
    deadline = deadline or started_at + get_response_budget_seconds()
    state_text = state_prompt(chat_state)
    conversation_context = format_conversation_context(
        messages[:-1], answer_characters=SHORT_ANSWER_CHARACTERS if state_text else None)

    decision = preflight_decision or assess_query_guardrails(user_query, conversation_context)
    note_turn(preflight=decision.status, scope=decision.scope, location=decision.location_kind,
              place=decision.detected_location, gps=location_context != NO_LOCATION, follow_up=len(messages) > 1)
    if decision.status != "ready":
        note_turn(outcome="blocked")
        return AssistantTurn(decision.message or response("errors.unknown"), quick_replies=list(decision.suggestions))
    if decision.location_required and location_context == NO_LOCATION and not location_permission_denied:
        note_turn(outcome="location_request")
        return AssistantTurn(LOCATION_REQUEST_ANSWER, pending={"check": "location request", "options": [], "meanings": {}})
    if decision.location_required and location_context == NO_LOCATION:
        # With the position refused, "near me" has no place to search, so ask for an area,
        # offering the areas with the most places to eat in the graph.
        asked = clarification.area_instead_of_position()
        note_turn(outcome="location_request", clarification=f"{asked.kind}: {asked.check}")
        return AssistantTurn(asked.question, quick_replies=list(asked.options), pending=asked.pending())

    progress.set_place(decision.detected_location if decision.location_kind == "named" else None)
    if title_needed is None:
        title_needed = len(messages) <= 1
    # Never ask twice in a row; a tapped option is applied exactly.
    if pending_question is NOT_RECORDED:
        previous_reply = messages[-2] if len(messages) >= 2 and messages[-2]["role"] == "assistant" else None
        may_clarify, picked = not (previous_reply and previous_reply["content"].rstrip().endswith("?")), None
    else:
        may_clarify, picked = not pending_question, clarification.picked(pending_question, user_query)
    place = decision.detected_location if decision.location_kind == "named" else None
    # Places to be near (a bank, two malls) are searched from their pins: the query model lists them and they are
    # looked up after. Only places already settled (an option picked, last turn's places) are known here.
    pending = pending_question if isinstance(pending_question, dict) else None
    point = search_point.given(user_query, location_context, picked=picked, pending=pending, chat_state=chat_state,
                               follow_up=decision.location_kind == "anywhere", deadline=deadline)
    saved = None
    if point:
        picked = None if picked and (picked.get("spot") or picked.get("centres")) else picked
        asked = {word for text in point.asked for word in words(text)}
        place = None if place and set(words(place)) & asked else place
        saved = None if point.kept else saved_plan(pending)
    replies: dict = {}
    result = query_graph(user_query, conversation_context, location_context, deadline=deadline,
                         answering=_question_answered(messages, pending),
                         replies=replies, want_title=title_needed, may_clarify=may_clarify, picked=picked,
                         chat_state=state_text, shown=shown_places(chat_state) if state_text else (),
                         named_place=place, search_point=point, saved_plan=saved)
    answer = generate_answer(user_query, result, conversation_context=conversation_context, deadline=deadline,
                             on_answer=on_answer)
    note_turn(result=result.status, answer=answer.status, used_llm=answer.used_llm)
    kg_debug("Final answer", answer.text)
    has_rows = result.status == "success" and bool(result.records)
    where = replies.get("where")
    near = where.state() if where and result.query_plan.centres else None
    state = search_state(result.query_plan, result.records, place, near) if has_rows else \
        after_empty(chat_state, result.query_plan) if result.status == "no_results" else None
    landmarks = tuple(centre["landmark"] for centre in result.query_plan.centres if centre.get("landmark"))
    return AssistantTurn(
        answer=answer.text or LLM_ERROR_ANSWER,
        failure=result.failure or (None if answer.text else "model"),
        map_data=_with_answer_places(with_photos(result.map_result.to_dict()), answer.places) if has_rows else None,
        build_graph=partial(build_graph_evidence, result.records, result.evidence, cypher=result.query_plan.cypher,
                            parameters=result.query_plan.parameters, answer=answer.text,
                            landmarks=landmarks) if has_rows else None,
        quick_replies=replies.get("quick_replies", []),
        chat_title=replies.get("chat_title"),
        state=state,
        pending=replies.get("pending"),
    )


def _with_answer_places(map_data: dict, places: tuple[str, ...]) -> dict:
    on_map = {str(feature.get("id")) for feature in (map_data.get("feature_collection") or {}).get("features") or []}
    shown = [place for place in places if place in on_map]
    return {**map_data, "answer_places": shown} if shown else map_data


def assess_query_guardrails(user_query: str, conversation_context: str = NO_CONVERSATION) -> GuardrailDecision:
    screen = classify_query_scope(user_query, conversation_context)
    if screen.status == "out_of_scope":
        return GuardrailDecision(status="out_of_scope", message=OUT_OF_SCOPE_ANSWER)
    if screen.status == "unsupported":
        return GuardrailDecision(status="unsupported", scope=screen.scope, message=screen.reason,
                                 suggestions=screen.suggestions)
    location = resolve_location(user_query)
    # Declined before the LLM only when its words show food; else the model reads it first.
    if location.kind == "outside" and location.outside and asks_food(location.text, conversation_context):
        coverage = coverage_reply(location.text, location.outside, conversation_context)
        return GuardrailDecision(status="outside_coverage", scope=screen.scope, message=coverage.message,
                                 location_kind=location.kind, detected_location=location.name,
                                 suggestions=coverage.suggestions)
    return GuardrailDecision(status="ready", scope=screen.scope, location_kind=location.kind,
                             detected_location=location.name)


def format_conversation_context(messages: list[dict[str, str]], answer_characters: int | None = None) -> str:
    turns = []
    for message in messages[-8:]:
        role = "Assistant" if message["role"] == "assistant" else "User"
        content = " ".join(message["content"].strip().split())
        limit = answer_characters if answer_characters and role == "Assistant" else 1200
        turns.append(f"{role}: {content[:limit]}")
    return "\n".join(turns) if turns else NO_CONVERSATION
