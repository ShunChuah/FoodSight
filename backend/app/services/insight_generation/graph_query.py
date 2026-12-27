import math
import re
from collections import Counter
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Callable

from . import opening_hours
from ...contracts import EvidenceScope, QueryPlan, RetrievalResult
from ..maps.answer_map import answer_map, site_map_result
from ..query_generation.coverage import MAX_SUGGESTIONS, coverage_reply, join_all, position_lead, short_area
from ..query_generation.location import resolve_location
from ..query_generation.gazetteer import _metres, Place, known_area, located, places_called, words
from ..query_generation.proximity import coordinates_from_context, default_radius
from ..query_generation.cypher_generation import (
    AREA_FIGURES,
    CUISINE_NAMES,
    DEFAULT_MIN_REVIEWS,
    DEFAULT_RADIUS,
    INTENT_DEFAULTS,
    MARKET_ANALYSES,
    NEAR_KINDS,
    NO_POSITION,
    CypherResult,
    RECOMMENDATION,
    RESTAURANT_DETAILS_FIELD,
    cuisine_labels,
    generate_cypher,
    landmarks,
    returns_restaurants,
    searched_around,
    user_turns,
)
from ..query_generation.cypher_validation import STAND_IN_SEARCH, WRITTEN_NAME, searched_words
from ..query_generation.scope import about_food, food_words
from ..shared.config import policy
from ..shared.diagnostics import kg_debug, note_turn
from ..maps.overlays import RADIUS_PARAMETERS, study_marks
from ..shared.graph_facts import landmark
from ..shared.messages import response, wording
from ..shared.neo4j import execution_enabled
from ..shared import progress
from .answer_checks import asked_dish, serves_dish, spellings
from .answer_text import TECHNICAL_WORDS, area_label, lead_with
from . import clarification, ledger, place_resolution
from . import search_point as search_point_module
from .clarification import Clarification
from .search_point import Outside, Where
from .graph_reads import (
    _area_parameters,
    BRANCHES,
    COUNT_RETURN,
    detail_column,
    _dish_places,
    area_centre,
    branches,
    each_place_in_turn,
    with_nearest_landmarks,
    _matches_anywhere,
    _named_place_id,
    _plain,
    _query_time,
    _relax,
    _run,
    _with_restaurant_details,
    nearest_outside,
    wider_radius,
    with_counted_places,
    with_reviewed_places,
)
from .competition_landscape import landscape, suggestions
from .follow_up import FollowUp, follow_up
from .market_mix import NOT_KNOWN, analyse, compares_nothing, concept_ids, group_places, type_name, works_on_circles
from .mix_answer import most_over_represented
from .market_study import circle_members, settings as market_settings, study
from .opening_hours import _yesterday, hours_on, hours_then, minutes_away, open_now, time_asked
from .presentation import distance_label, hours_label, radius_label, time_label
from .why_empty import (Requirement, anyway_offer, blocked, closest_found, explained, graded, near_miss_plan,
                        near_note, places_meeting, requirements, unmet_phrase)
from .ranking import Intent, candidate_pool, rank_for_intent, recommendation_intent, without_soft_filters


# LLM call 1 and the Neo4j query; replies collects the chat title and quick replies.
def query_graph(
    user_query: str,
    conversation_context: str,
    location_context: str,
    *,
    deadline: float | None = None,
    replies: dict | None = None,
    want_title: bool = False,
    may_clarify: bool = True,
    picked: dict | None = None,
    chat_state: str = "",
    shown: tuple[str, ...] = (),
    loosened_plan: QueryPlan | None = None,
    named_place: str | None = None,
    query_calls: list[int] | None = None,
    search_point: Where | None = None,
    saved_plan: QueryPlan | None = None,
    answering: str = "",
) -> RetrievalResult:
    replies = replies if replies is not None else {}
    query_calls = query_calls if query_calls is not None else [0]
    named = place_resolution.named_place(named_place, deadline) if loosened_plan is None else None
    generate = _limited(partial(generate_cypher, user_query, conversation_context,
                                search_point.context() if search_point else location_context, deadline=deadline,
                                chat_state=chat_state, answering=answering,
                                place_facts=place_resolution.question_facts(named_place, named)
                                if loosened_plan is None else ""),
                       query_calls)
    # A loosened plan reruns the search without asking the model, and so does the query saved with "which area?".
    given = loosened_plan or saved_plan
    generated = CypherResult("success", plan=given) if given is not None \
        else generate(want_title=want_title, may_clarify=may_clarify)
    if want_title and generated.chat_title:
        replies["chat_title"] = generated.chat_title
    if generated.status == "clarify" and (not may_clarify or clarification.already_said(user_query, generated.options)):
        retry = generate(previous=("", NO_SECOND_QUESTION_ERROR), may_clarify=False)
        generated = retry if retry.status != "skipped_deadline" else generated
    elif generated.status == "clarify" and clarification.same_options(generated.options):
        kg_debug("Clarifying options mean the same thing", generated.options)
        retry = generate(previous=("", SAME_OPTIONS_ERROR), may_clarify=may_clarify)
        if retry.status == "clarify" and clarification.same_options(retry.options):
            retry = generate(previous=("", NO_SECOND_QUESTION_ERROR), may_clarify=False)
        generated = retry if retry.status != "skipped_deadline" else generated
    if generated.status == "rejected_validation" and generated.error == STAND_IN_SEARCH:
        words = searched_words(generated.cypher or "")
        if not words or not all(_named_place_id(re.findall(r"[^\W_]+", re.sub(r"\(\?\w+\)", " ", word.lower())),
                                                deadline) is not None for word in words):
            # A fact the graph lacks (a Michelin star) is declined, not retried.
            note_turn(outcome="declined: not recorded")
            return RetrievalResult(status="unsupported", query_plan=QueryPlan(), message=UNSUPPORTED_REQUEST)
        generated = replace(generated, error=WRITTEN_NAME.format(words=", ".join(f"'{word}'" for word in words)))
    if generated.status == "rejected_validation":
        retry = generate(previous=(generated.cypher or "", generated.error or ""), may_clarify=may_clarify)
        generated = _keep_details(retry, generated) if retry.status != "skipped_deadline" else generated
    if generated.status == "cannot_answer" and loosened_plan is None:
        facts = place_resolution.declined_inside([*generated.areas, *([named[0]] if named else [])], deadline) \
            or place_resolution.left_out_facts(place_resolution.outside_of([*generated.areas, *generated.near])) \
            or place_resolution.near_facts(list(generated.near))
        if facts:
            retry = generate(previous=(generated.cypher or "", facts), may_clarify=may_clarify)
            note_turn(declined_inside=retry.status)
            if retry.status in ("success", "clarify"):
                generated = retry
    note_turn(outcome=OUTCOMES.get(generated.status, generated.status))
    if generated.status == "clarify":
        return _ask(replies, clarification.from_model(generated.reply or "", generated.options, generated.intent,
                                                      generated.business))
    if generated.status == "explain":
        # An explanation is for food and drink: one the model marks as about neither ("Who is Obama?") is out of scope.
        # The model's judgement alone is not enough: an explanation full of food words is kept.
        if not generated.food and food_words(generated.reply or "") < policy("coverage")["explanation_food_words"]:
            return RetrievalResult(status="unsupported", query_plan=QueryPlan(), message=response("errors.out_of_scope"))
        return RetrievalResult(status="success", query_plan=QueryPlan(),
                               message=generated.reply)
    if generated.status == "cannot_answer":
        branch_reply = _outside_branches(generated, deadline, replies)
        if branch_reply:
            return branch_reply
        named_areas = (*generated.areas, *([named[0]] if named else []))
        # A food question the model declined without naming its place.
        outside = next(filter(None, (place_resolution.declined_place(area, deadline) for area in named_areas)), None) \
            or (resolve_location(user_query).outside if generated.food else None)
        if outside:
            coverage = coverage_reply(user_query, outside, conversation_context, food=generated.food)
            replies["quick_replies"] = list(coverage.suggestions)
            return RetrievalResult(status="unsupported", query_plan=QueryPlan(), message=coverage.message)
        reason = _friendly_reason(generated.reply)
        replies["quick_replies"] = [option for option in generated.options if about_food(option)] \
            if reason != UNSUPPORTED_REQUEST else []
        return RetrievalResult(status="unsupported", query_plan=QueryPlan(), message=reason)
    if generated.status != "success" or not generated.plan:
        status = "invalid_query" if generated.status == "rejected_validation" else "execution_error"
        return RetrievalResult(status=status, query_plan=QueryPlan(),
                               message=response("errors.validation" if status == "invalid_query" else "errors.retrieval"),
                               failure=None if status == "invalid_query" else _model_failure(generated.status))

    plan = _only_places_the_user_named(generated.plan, shown, user_query, conversation_context)
    note_turn(intent={name: value for name, value in plan.intent.items() if value != INTENT_DEFAULTS.get(name)})
    # The places to be near the model listed, looked up now; the query was written around one position for them.
    if given is None:
        around = search_point_module.from_intent(user_query, plan.intent, location_context, search_point,
                                                 may_clarify, deadline)
        if isinstance(around, Clarification):
            return _ask(replies, around, plan)
        if isinstance(around, Outside):
            return place_resolution.outside_reply(user_query, around.place, conversation_context, replies, plan.food)
        search_point = around
        # An analysis counts the places around them itself; only a search measures from them.
        if not search_point or plan.intent.get("analysis", "none") == "none":
            plan = _measured_from(plan, search_point, generate, user_query, conversation_context, deadline, chat_state,
                                  query_calls)
    if search_point:
        note_turn(search_point=[{"name": point.name, "area": point.area} for point in search_point.points],
                  kept=search_point.kept)
        progress.set_place(search_point.name)
        replies["where"] = search_point
    plan = _without_centres(plan, search_point)
    if not execution_enabled():
        return RetrievalResult(status="preview", query_plan=plan)
    progress.report_stage(progress.UNDERSTOOD, question_summary(plan, user_query))
    analysis = plan.intent.get("analysis", "none")
    progress.report_stage(progress.COMPARING if plan.intent.get("location_study") is True or analysis != "none"
                          else progress.SEARCHING)
    if analysis in MARKET_ANALYSES and analysis != "pricing" and landmarks(plan.intent) \
            and not _circles(plan, search_point, user_query)[0]:
        retry = generate(previous=(plan.cypher, LANDMARK_NOT_AREA))
        if retry.status == "success" and retry.plan and retry.plan.intent.get("analysis") not in MARKET_ANALYSES:
            plan, analysis = retry.plan, retry.plan.intent.get("analysis", "none")
            note_turn(landmark_requery=True, intent=plan.intent)
    if picked and loosened_plan is None:
        plan = place_resolution.with_picked(plan, picked)
        note_turn(picked=picked["name"])
    # Only a search needs the area filter in its query.
    if analysis not in MARKET_ANALYSES and plan.intent.get("location_study") is not True and _area_left_out(plan):
        retry = generate(previous=(plan.cypher, AREA_LEFT_OUT.format(areas=", ".join(plan.intent["areas"]))))
        if retry.status == "success" and retry.plan and filters_on_area(retry.plan.cypher):
            plan = replace(retry.plan, intent=plan.intent, business=plan.business or retry.plan.business)
            note_turn(area_requery=True)
    # One place step for every kind of answer.
    placed = _resolve_places(plan, named, picked, generate, user_query, conversation_context, location_context,
                             deadline, replies, may_clarify, loosened_plan, shown)
    if isinstance(placed, RetrievalResult):
        return placed
    plan, place_note = placed
    plan = _at_point(plan, search_point)
    analysis = plan.intent.get("analysis", "none")
    circles, radius = _circles(plan, search_point, user_query)
    if analysis in MARKET_ANALYSES:
        return _with_note(_market_mix(plan, analysis, deadline, replies, generate, circles, radius), place_note)
    if plan.intent.get("location_study") is True:
        studied = _market_study(plan, generate, user_query, deadline, replies, circles, radius)
        if studied is not None:
            return _with_note(studied, place_note)
    elsewhere = _branch_elsewhere(plan, deadline) if loosened_plan is None else None
    if elsewhere:
        return elsewhere
    wanted = time_asked(plan.intent, opening_hours.now_local())
    best = _asks_best_rated(plan)
    intent = recommendation_intent(user_query, plan.intent, plan.cypher) if _discovery(plan) else None
    meal = _meal_only(plan, intent)
    rank = bool(intent and (intent.active or meal or _rating_order(plan.cypher)))
    if rank:
        plan = replace(plan, cypher=without_soft_filters(plan.cypher, intent, user_query))
    # An explicit ranking (most popular, cheapest) keeps its order.
    prefer_open = not wanted and not (intent and intent.explicit) and _prefers_open(plan)
    widen = bool(wanted or best or prefer_open or rank or meal)
    candidates = candidate_pool(intent) if rank else None
    # A near-me query with no distance limit keeps to the default radius.
    radius = _missing_radius(plan, user_query)
    # Places near all the named places, or each one's count, need every match around each.
    if radius or (plan.joined in ("all", "compare") and returns_restaurants(plan.cypher)):
        widen, candidates = True, max(candidates or 0, ALL_MATCHES)
    execution = _run(plan, deadline, more_candidates=widen and returns_restaurants(plan.cypher),
                     pool=candidates)
    if execution.status == "error" and execution.detail:
        retry = _keep_details(generate(previous=(plan.cypher, execution.detail)), generated)
        if retry.status == "success" and retry.plan:
            plan = _at_point(retry.plan, search_point)
            # Same wider pool, or filtering by hours can leave nothing.
            execution = _run(plan, deadline, more_candidates=widen and returns_restaurants(plan.cypher),
                     pool=candidates)
    note_turn(business=plan.business, cypher=plan.cypher, rows=len(execution.records),
              parameters={key: value for key, value in plan.parameters.items()
                          if plan.centres or key not in ("latitude", "longitude")})
    if plan.centres:
        note_turn(centres=[centre["name"] for centre in plan.centres], joined=plan.joined)
    if execution.status != "success":
        return RetrievalResult(status="execution_error", query_plan=plan, message=execution.message,
                               failure=_search_failure(execution.status))
    widened, fewer_reviews = None, 0
    # The distance first searched; a wider one found later has its own note.
    searched_radius = _radius(plan) or _missing_radius(plan, user_query)
    # Too little found: loosen only the app's own defaults, never the user's values, and say so.
    enough = min(policy("alternatives")["min_results"], plan.result_limit)
    if not execution.records or (returns_restaurants(plan.cypher) and len(execution.records) < enough):
        relaxed = _relax(plan, deadline, found=len(execution.records))
        if relaxed:
            if not relaxed[0].parameters.get(DEFAULT_MIN_REVIEWS):
                fewer_reviews = plan.parameters.get(DEFAULT_MIN_REVIEWS) or 0
            plan, execution, widened = relaxed
    point_note = search_point.note(searched_radius, plan.joined, _counts(plan, execution.records)) \
        if search_point and plan.centres else None
    meal_note, time_note, branch_note = None, None, None
    earlier ="\n".join(user_turns(conversation_context))
    needs = ledger.asked(user_query, plan, search=_discovery(plan), earlier=earlier)

    rows = [{key: _plain(value) for key, value in row.items()} for row in execution.records]
    if radius:
        nearby = [row for row in rows if isinstance(row.get("distance_m"), (int, float)) and row["distance_m"] <= radius]
        note_turn(radius_added=radius)
        rows = nearby or rows
    branches = clarification.after_search(rows, deadline)
    if branches:
        return _ask(replies, branches)
    if rows and returns_restaurants(plan.cypher):
        pool = plan.result_limit * (OPEN_FIRST_POOL if prefer_open else 1)
        rows = _with_restaurant_details(rows if wanted or best or rank or meal else rows[:pool], deadline)
        rows = _whole_word_matches(rows, plan)
        if meal:
            served = _serves_meals(rows)
            if rows and not served:
                meal_note = response("meal_time.no_meal_place", count=min(len(rows), plan.result_limit))
            rows = served or rows
        # A restaurant concept (intent meal) does not compete with drinks or dessert shops.
        if plan.business and plan.intent.get("meal") is True:
            rows = _meal_competitors(rows)
        if best and not fewer_reviews:
            kept = _well_reviewed(rows)
            if len(kept) < min(enough, len(rows)):
                fewer_reviews = policy("ranking").get("rated_minimum_reviews", 0)
            else:
                rows = kept
        if rank:
            rows = ledger.without_meal_misses(rank_for_intent(
                rows, intent, branches=bool(plan.intent.get("places")),
                later=tuple(policy("meals")["only_if_needed"]) if meal else ()), needs)
        elif meal:
            rows = _meal_places_first(rows)
        if wanted:
            opened = _open_at(rows, wanted) or _open_near(rows, wanted)[:plan.result_limit]
            if not opened:
                return RetrievalResult(status="no_results", query_plan=plan,
                                       message=response("meal_time.not_open_then"))
            if not opened[0].get("open_at_time_asked", True):
                when = response("meal_time.on_day", day=plan.intent["day"].capitalize()) \
                    if plan.intent.get("day", "today") != "today" else response("meal_time.today")
                time_note = response("meal_time.near_time", time=time_label(wanted.hour, wanted.minute), when=when,
                                     count=len(opened))
            rows = opened
        elif prefer_open:
            rows = sorted(rows[:pool], key=_open_first_ranked if rank else _open_first)
        rows = each_place_in_turn(rows, plan)[:plan.result_limit]
        if not wanted:
            plan, rows, branch_note = _every_branch(plan, rows, deadline)
        rows = with_nearest_landmarks(rows, [item["kind"] for item in landmarks(plan.intent)
                                             if item["which"] != "named" and item["kind"] not in NEAR_KINDS], deadline)
    reviewed = []
    counted_note = None
    if rows and not returns_restaurants(plan.cypher):
        rows = with_counted_places(rows, plan, deadline)
        rows, counted_note = _meal_counted(plan, rows)
        rows, reviewed = with_reviewed_places(rows, plan, deadline)
        rows = _brand_labels(plan, rows, deadline)
    dish_miss = None
    if returns_restaurants(plan.cypher) and not plan.business and RESTAURANT_DETAILS_FIELD not in plan.requested_fields:
        rows, dish_miss = _dish_matches(rows, plan, user_query, deadline, wanted, intent if rank else None, earlier)
        rows = ledger.without_meal_misses(rows, needs) if rank else rows
        meal_note = meal_note if any(row.get("restaurant_type") in policy("meals")["not_meals"] for row in rows) \
            else None
        time_note = time_note if not all(row.get("open_at_time_asked", True) for row in rows) else None
    kg_debug("Cypher rows", rows)
    for looser, mark in (_looser_plans(plan, user_query) if not rows and loosened_plan is None else ()):
        note_turn(**mark)
        rerun = query_graph(user_query, conversation_context, location_context, deadline=deadline, replies=replies,
                            loosened_plan=looser, query_calls=query_calls, search_point=search_point,
                            named_place=named_place)
        if rerun.records:
            return rerun
    away = _user_outside(plan, search_point, location_context)
    if not rows:
        if away:
            return _ask(replies, clarification.area_instead_of_outside(away))
        unknown_area = clarification.after_empty(plan, user_query, conversation_context, deadline)
        if unknown_area:
            return _ask(replies, unknown_area)
        if dish_miss is not None:
            return _no_dish_place(plan, dish_miss, replies)
        if re.search(r"COMPETES_WITH", plan.cypher):
            return _nearby_rivals(plan, deadline) or RetrievalResult(status="no_results", query_plan=plan,
                                                                      message=NO_COMPETITORS)
        if filters_on_area(plan.cypher) and plan.business and returns_restaurants(plan.cypher):
            nearest, areas = nearest_outside(plan, deadline)
            if nearest:
                return RetrievalResult(
                    status="success", query_plan=plan, records=nearest,
                    map_result=answer_map(plan, nearest, area_filter=True, timeout_seconds=_query_time(deadline),
                                          searched=areas),
                    message=response("analyst.nearest_outside", where=_join([area_label(area) for area in areas])))
        among_shown = bool(shown and SHOWN_IDS.search(plan.cypher))
        block = None if plan.business else blocked(plan, deadline, wanted=wanted)
        near = near_miss_plan(plan, block) if block and loosened_plan is None and not among_shown else None
        if near is not None:
            rerun = query_graph(user_query, conversation_context, location_context, deadline=deadline,
                                replies=replies, loosened_plan=near, query_calls=query_calls, search_point=search_point,
                                named_place=named_place)
            if rerun.records:
                note_turn(near_miss=block.requirement.key)
                wider = not rerun.follow_up and filters_on_area(plan.cypher) and _matches_anywhere(plan, deadline)
                if wider:
                    replies["quick_replies"] = [SEARCH_ALL_PJ]
                    rerun = replace(rerun, follow_up=response("why_empty.wider"))
                return _with_note(rerun, near_note(block, rerun.records))
        return _nothing_found(plan, block, among_shown, generated.options, replies, deadline)
    left: list[str] = []
    for name in [*(search_point.left_out if search_point else ()), *place_resolution.left_out_named(named_place),
                 *place_resolution.outside_of(plan.intent.get("areas") or [])]:
        left += [name] if all(words(name) != words(other) for other in left) else []
    notes = [note for note in (response("location.closest_shown", lead=position_lead(away)) if away else None,
                               _halal_instead(plan, None), place_note, point_note,
                               response("search_point.left_out", places=search_point_module._join(left, "and"),
                                        city=policy("coverage")["city"]) if left else None,
                               _widened_note(widened) if widened else None,
                               response("open_request.note") if _open_request(plan) else None) if note]
    if fewer_reviews and rows:
        notes.append(response("loosened.reviews", count=fewer_reviews))
    if meal_note:
        notes.append(meal_note)
    if time_note:
        notes.append(time_note)
    if branch_note:
        notes.append(branch_note)
    if dish_miss is not None and (dish_note := _dish_places_missing(dish_miss)):
        notes.append(dish_note)
    if counted_note:
        notes.append(counted_note)
    rows = _with_named_places(plan, rows, deadline)
    rows, compared = _with_brand_figures(plan, rows, deadline, by_branch=bool(wanted or radius))
    map_rows = rows[0]["counted_places"] if len(rows) == 1 and rows[0].get("counted_places") \
        else reviewed or _with_branches(rows, compared)
    missing = [*_missing_places(rows, named_places(plan), user_query), *(search_point.missing if search_point else ())]
    if missing:
        notes.append(response("clarify.left_out_one" if len(missing) == 1 else "clarify.left_out_many",
                              places=_join(missing)))
    offer = FollowUp(response("wishes.wider", wish=dish_miss.dish), SEARCH_ALL_PJ) \
        if dish_miss is not None and dish_miss.elsewhere else \
        follow_up(plan, rows, needs, meal=bool(meal), meal_missed=bool(meal_note),
                  few=loosened_plan is None and few_area_matches(plan, rows),
                  area_search=_area_search(plan), deadline=deadline) if _place_search(plan) else None
    if offer:
        replies["quick_replies"] = [offer.reply]
    elif generated.options:
        # An unclear question answered by its likeliest reading: the other readings are one tap away.
        replies["quick_replies"] = list(generated.options)
    elif _open_request(plan):
        replies["quick_replies"] = list(wording("open_request")["suggestions"])
    return RetrievalResult(
        status="success",
        query_plan=plan,
        records=rows,
        map_result=answer_map(plan, map_rows, area_filter=filters_on_area(plan.cypher),
                              timeout_seconds=_query_time(deadline)),
        message=" ".join(notes) or None,
        needs=needs,
        follow_up=offer.question if offer else None,
    )


FEW_RESULTS = 3


def _open_at(rows: list[dict[str, Any]], wanted: Any) -> list[dict[str, Any]]:
    kept = []
    for row in rows:
        if open_now(hours_on(row, wanted), wanted, _yesterday(row.get("weekly_hours"), wanted)) is not True:
            continue
        then = hours_then(row, wanted)
        kept.append({**row, "hours_at_time_asked": response(
            "meal_time.hours_then", time=time_label(wanted.hour, wanted.minute), day=then[0].capitalize(),
            hours=hours_label(then[1]))} if then else row)
    return kept


# Repairs and loosenings of the app's own reading, tried in order before an empty search is explained.
def _looser_plans(plan: QueryPlan, user_query: str):
    if _wished_budget(plan):
        yield replace(plan, cypher=BUDGET_TIER.sub("true", BUDGET_PATTERN.sub("", plan.cypher))), {"budget_tier_dropped": True}
    related = _with_related_kinds(plan)
    if related is not None:
        yield related, {"kind_widened": True}
    retyped = _areas_as_typed(plan, user_query)
    if retyped is not None:
        yield retyped, {"area_retyped": True}
    renamed = _name_without_dish(plan)
    if renamed is not None:
        yield renamed, {"dish_left_out_of_name": renamed.parameters["name_words"]}


def _nothing_found(plan: QueryPlan, block: Any, among_shown: bool, options: tuple[str, ...], replies: dict,
                   deadline: float | None) -> RetrievalResult:
    reason = explained(block, among_shown) if block else None
    anyway = anyway_offer(block) if block and not among_shown else None
    wider = question = None
    if among_shown:
        fallback = response("follow_up.none_of_shown")
    elif filters_on_area(plan.cypher):
        # All of PJ only when PJ has a match; otherwise the wishes themselves clash.
        if _matches_anywhere(plan, deadline) is not False:
            wider, question = SEARCH_ALL_PJ, response("why_empty.wider")
        fallback = (NO_MATCHES_IN_AREA if plan.business else NO_RESULTS_IN_AREA) if wider \
            else response("clarify.no_match_anywhere")
    else:
        radii = wider_radius(plan, deadline)
        if radii:
            wider = response("why_empty.radius_reply", distance=radius_label(radii[1]))
            question = response("why_empty.wider_radius", distance=radius_label(radii[1]))
        fallback = f"{response('why_empty.none_within', distance=radius_label(radii[0]))} {question}" if radii \
            else NO_RESULTS
    offers = [offer for offer in (anyway and response("why_empty.anyway_reply", places=anyway), wider) if offer]
    if offers or (filters_on_area(plan.cypher) and not among_shown):
        replies["quick_replies"] = offers or list(options)
    question = response("why_empty.anyway_question", places=anyway) if anyway else question
    message = f"{reason} {question}" if reason and question else reason or fallback
    return RetrievalResult(status="no_results", query_plan=plan, message=_halal_instead(plan, message))


def _open_near(rows: list[dict[str, Any]], wanted: Any) -> list[dict[str, Any]]:
    near = sorted(((away, row) for row in rows if (away := minutes_away(row, wanted)) and away[0] > 0
                   and away[0] <= policy("near_misses")["open_minutes"]), key=lambda item: item[0][0])
    asked = time_label(wanted.hour, wanted.minute)
    return [{**row, "open_at_time_asked": False, "hours_at_time_asked": response(
        "meal_time.opens_after" if side == "opens" else "meal_time.closes_before", time=asked,
        at=time_label(at // 60, at % 60))} for (_, side, at), row in near]


# Each model call takes seconds, so a turn makes at most max_calls_per_turn.
def _limited(generate: Callable[..., CypherResult], calls: list[int]) -> Callable[..., CypherResult]:
    def limited(**kwargs: Any) -> CypherResult:
        if calls[0] >= policy("query_model")["max_calls_per_turn"]:
            note_turn(query_calls_capped=True)
            return CypherResult("skipped_deadline")
        calls[0] += 1
        return generate(**kwargs)
    return limited


# The query model gave no usable query: it ran out of time, or the AI service failed or answered nonsense.
def _model_failure(status: str) -> str:
    return "timeout" if status in ("timeout", "skipped_deadline") else "model"


def _search_failure(status: str) -> str:
    return "timeout" if status == "timeout" else "search"
TIER_SUMMARY = {"budget": "budget", "mid": "mid-range", "upscale": "upscale", "luxury": "fine dining"}


def _quoted(cypher: str, field: str) -> list[str]:
    single = re.findall(rf"\b{field}\s*(?::|=)\s*'([^']+)'", cypher)
    listed = [value for group in re.findall(rf"\b{field}\s+IN\s*\[([^\]]*)\]", cypher)
              for value in re.findall(r"'([^']+)'", group)]
    return single + listed


# The area the query filters on, readable: a study's named areas, or "(?i)^SS ?2\b.*" read as "SS 2".
def _area_name(plan: QueryPlan) -> str | None:
    areas = [area for area in plan.intent.get("areas") or [] if isinstance(area, str)]
    if areas:
        return ", ".join(areas[:2])
    pattern = _area_pattern(plan)
    if not pattern:
        match = re.search(r"\(\s*(\w+)\s*:\s*Area\b", plan.cypher)
        contains = match and re.search(rf"\b{match.group(1)}\.name\s*\)?\s*CONTAINS\s+(?:toLower\(\s*)?\$(\w+)",
                                       plan.cypher)
        value = plan.parameters.get(contains.group(1)) if contains else None
        return value if isinstance(value, str) else None
    text = re.sub(r"\(\?i\)|\\b|\.\*|[\^$]", "", pattern)
    group = re.fullmatch(r"\(\?:(.*)\)", text)
    parts = re.split(r"(?<!\\)\|", group.group(1) if group else text)
    return ", ".join(part.replace(" ?", " ").replace("\\", "").strip() for part in parts).strip(", ") or None


def _searched_name(plan: QueryPlan) -> str | None:
    found = place_resolution.searched_areas(plan)
    return join_all(tuple(area_label(name) for name in found)) if 0 < len(found) <= MAX_SUGGESTIONS \
        else _area_name(plan)


def _plural(kind: str) -> str:
    words = kind.replace("_", " ")
    return words if words.endswith("s") else words + "s"


# What the app understood, in a few words for the processing card ("competition, SS 2, cafes").
def question_summary(plan: QueryPlan, user_query: str) -> list[str]:
    words: list[str] = []
    if plan.intent.get("analysis") == "what_to_open":
        words.append("what to open")
    elif plan.intent.get("analysis") == "compare_areas":
        words.append("area comparison")
    elif plan.intent.get("analysis") == "pricing":
        words.append("pricing")
    elif plan.intent.get("analysis") == "mix":
        words.append(f"{str(plan.intent.get('mix_by') or 'type').replace('_', ' ')} mix")
    elif plan.intent.get("location_study") is True:
        words.append("where to open")
    elif plan.business:
        words.append("competition" if COMPETITOR_WORDS.search(user_query) or "COMPETES_WITH" in plan.cypher
                     else "market analysis")
    elif RESTAURANT_DETAILS_FIELD in plan.requested_fields:
        words.append("restaurant details")
    place = progress.place() or _area_name(plan)
    if place:
        words.append(place)
    elif "distance_m" in plan.cypher and isinstance(plan.parameters.get("latitude"), (int, float)):
        words.append("near you")
    words += re.findall(r"Cuisine\s*\{\s*name\s*:\s*'([^']+)'", plan.cypher)
    words += [value for key, value in plan.parameters.items() if "cuisine" in key and isinstance(value, str)]
    words += [_plural(kind) for kind in _quoted(plan.cypher, "restaurant_type")]
    tiers = [TIER_SUMMARY.get(tier, tier) for tier in _quoted(plan.cypher, "tier")]
    words += tiers or (["budget"] if plan.intent.get("budget") is True else [])
    if time_asked(plan.intent, opening_hours.now_local()):
        words.append("opening hours")
    return progress.summary_words(words)
OUTCOMES = {"success": "query", "cannot_answer": "decline"}


@dataclass(frozen=True)
class DishMiss:
    dish: str
    area: str | None
    near: bool
    elsewhere: bool
    shown: int = 0
    unmet: str | None = None
    closest: int = 0
    # The places counted are across the city: none where the user looked shows the dish.
    citywide: bool = False


# A named dish outranks soft filters such as price: when no result clearly offers it, search for the dish itself.
def _dish_matches(rows: list[dict[str, Any]], plan: QueryPlan, user_query: str, deadline: float | None,
                  wanted: Any = None, intent: Intent | None = None, earlier: str = ""
                  ) -> tuple[list[dict[str, Any]], DishMiss | None]:
    dish = asked_dish(user_query, plan.parameters, plan.intent.get("places"), plan.intent.get("dish_spellings"),
                      earlier)
    words = plan.parameters.get("name_words")
    named = plan.intent.get("places") or ([words] if isinstance(words, list) and words else [])
    if not dish or (rows and all(any(_matches_words(row, place) for place in named) for row in rows)) \
            or (rows and all(serves_dish(row, dish) for row in rows)):
        return rows, None
    budget = bool(plan.intent.get("budget")) or plan.intent.get("price_position") == "budget"
    rest = _other_requirements(plan)
    ranked = intent is not None and intent.active
    limit = plan.result_limit * (OPEN_FIRST_POOL if wanted or rest or ranked else 1)
    labels = cuisine_labels()[CUISINE_NAMES]
    cuisine = next((labels[spelling] for spelling in spellings(dish) if spelling in labels), None)
    area, circle = _area_pattern(plan), _search_circle(plan, rows, user_query, deadline)
    found = _dish_places(dish, cuisine, area, budget, ALL_MATCHES if rest else limit, deadline, circle,
                         nearest=bool(circle) and plan.intent.get("ranking") == "distance")

    def miss(places: list[dict[str, Any]], unmet: Callable[[list], str | None], closest: int = 0) -> DishMiss:
        shown = [row for row in places if serves_dish(row, dish)]
        across, elsewhere = _dish_across_pj(dish, cuisine, budget, rest, deadline) if area or circle else ([], False)
        where, near = _searched_name(plan) if area else None, bool(circle) and not area
        if not shown and across and not elsewhere:
            return DishMiss(dish, where, near, False, len(across), _unmet(across, rest, deadline), citywide=True)
        return DishMiss(dish, where, near, elsewhere, len(shown), unmet(shown) if shown else None, closest)

    # Dish places missing only limits the near-miss policy grades (never a need like halal) are shown anyway.
    def graded_misses(places: list[dict[str, Any]]):
        serving = [row for row in places if serves_dish(row, dish)]
        missed = _missed(serving, rest, deadline) if serving else []
        if not missed or not all(graded(requirement) for requirement in missed):
            return None
        top = _closest_first(_with_restaurant_details(serving, deadline), missed[0])[:plan.result_limit]
        return top, miss(places, lambda shown: _unmet(shown, rest, deadline, top, missed), len(top))

    if not found and not rows:
        return [], miss([], lambda shown: None)
    dropped = []
    if found and rest:
        kept = places_meeting([row["restaurant_id"] for row in found], rest, _query_time(deadline))
        dropped = [] if kept is None else [row for row in found if row["restaurant_id"] not in kept]
        found = (found if kept is None else [row for row in found if row["restaurant_id"] in kept])[:limit]
        if not found and not rows:
            return graded_misses(dropped) or ([], miss(dropped, lambda shown: _unmet(shown, rest, deadline)))
    found = _with_restaurant_details(found, deadline) if found else []
    if wanted:
        opened = _open_at(found, wanted)
        if found and not opened and not rows:
            top = found[:plan.result_limit]
            return top, miss(found, lambda shown: response("dish.not_open", count=len(shown)), len(top))
        found = opened
    # Places that clearly serve the dish come first; close matches fill the rest.
    ids = set()
    confirmed = [row for row in [*rows, *found] if serves_dish(row, dish)
                 and not (row.get("restaurant_id") in ids or ids.add(row.get("restaurant_id")))]
    anyway = graded_misses(dropped) if not confirmed and dropped else None
    if anyway:
        return anyway
    if not confirmed:
        closest = rows if rows else found[:plan.result_limit]
        return closest, miss(dropped, lambda shown: _unmet(shown, rest, deadline)) \
            if closest and (area or circle or dropped) else None
    close = [row for row in [*rows, *found] if row.get("restaurant_id") not in ids
             and not ids.add(row.get("restaurant_id"))]
    if ranked:
        confirmed, close = rank_for_intent(confirmed, intent), rank_for_intent(close, intent)
    found = (confirmed + close)[:plan.result_limit]
    kg_debug("Dish search replaced the results", {"dish": dish, "rows": len(found)})
    return found, None


def _missed(places: list[dict[str, Any]], rest: list[Requirement], deadline: float | None) -> list[Requirement]:
    ids = [row["restaurant_id"] for row in places]
    return [requirement for requirement in rest
            if len(rest) == 1 or places_meeting(ids, [requirement], _query_time(deadline)) == set()]


def _closest_first(rows: list[dict[str, Any]], requirement: Requirement) -> list[dict[str, Any]]:
    column, below = detail_column(requirement.label, requirement.prop), requirement.operator in ("<", "<=")
    numbers = [row for row in rows if isinstance(row.get(column), (int, float))]
    return sorted(numbers, key=lambda row: row[column], reverse=not below) + [row for row in rows if row not in numbers]


# Every requirement none of the places meets, with the closest value among the places shown.
def _unmet(places: list[dict[str, Any]], rest: list[Requirement], deadline: float | None,
           shown: list[dict[str, Any]] = (), missed: list[Requirement] | None = None) -> str:
    total = len(places)
    missed = _missed(places, rest, deadline) if missed is None else missed
    phrases = [unmet_phrase(requirement, total) + closest_found(requirement, total, shown) for requirement in missed]
    return (" and " if total == 1 else " or ").join(phrases) or response("dish.rest_unmet", count=total)


def _dish_across_pj(dish: str, cuisine: str | None, budget: bool, rest: list[Requirement],
                    deadline: float | None) -> tuple[list[dict[str, Any]], bool]:
    shown = [row for row in _dish_places(dish, cuisine, None, budget, ALL_MATCHES if rest else 1, deadline)
             if serves_dish(row, dish)]
    if not shown or not rest:
        return shown, bool(shown)
    kept = places_meeting([row["restaurant_id"] for row in shown], rest, _query_time(deadline))
    return shown, kept is None or bool(kept)


def _no_dish_place(plan: QueryPlan, miss: DishMiss, replies: dict) -> RetrievalResult:
    city = policy("coverage")["city"]
    here = response("dish.none_near", dish=miss.dish) if miss.near else \
        response("dish.none_in", dish=miss.dish, where=miss.area or city)
    if note := _dish_places_missing(miss):
        message = f"{here} {note}" if miss.citywide else note
    else:
        message = here if miss.elsewhere else response("dish.none_in", dish=miss.dish, where=city)
    if miss.elsewhere and (miss.area or miss.near):
        replies["quick_replies"] = [SEARCH_ALL_PJ]
        message = f"{message} {response('why_empty.wider')}"
    note_turn(dish_unknown_here=miss.dish, dish_known_elsewhere=miss.elsewhere)
    return RetrievalResult(status="no_results", query_plan=plan, message=_halal_instead(plan, message))


def _dish_places_missing(miss: DishMiss) -> str | None:
    if not (miss.shown and miss.unmet):
        return None
    city = policy("coverage")["city"]
    near = miss.near and not miss.citywide
    note = response("dish.none_meeting_near" if near else "dish.none_meeting", count=miss.shown, dish=miss.dish,
                    where=city if miss.citywide else miss.area or city, requirement=miss.unmet,
                    closest=response("dish.closest", count=miss.closest) if miss.closest else "")
    return f"{response('why_empty.no_exact')} {note}" if miss.closest else note


# A budget only orders dish places; it never filters them.
def _other_requirements(plan: QueryPlan) -> list[Requirement]:
    cypher = BUDGET_TIER.sub("true", BUDGET_PATTERN.sub("", plan.cypher))
    return [requirement for requirement in requirements(cypher, plan.parameters) if requirement.label != "Cuisine"]


def _area_pattern(plan: QueryPlan) -> str | None:
    for _, value, how in _area_parameters(plan):
        if how == "pattern":
            return value
        return f"(?i){re.escape(value)}" if how == "equals" else f"(?i).*{re.escape(value)}.*"
    return None


def _search_circle(plan: QueryPlan, rows: list[dict[str, Any]] | None = None, question: str = "",
                   deadline: float | None = None) -> tuple[float, float, float] | None:
    def number(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool)

    match = re.search(r"\bdistance_m\s*<=\s*\$(\w+)", plan.cypher)
    values = [plan.parameters.get(name) for name in ("latitude", "longitude", match.group(1) if match else "")]
    if all(number(value) for value in values):
        return values[0], values[1], values[2]
    spot = bool(plan.centres)
    if "$latitude" in plan.cypher and number(values[0]) and number(values[1]) and default_radius(question, spot):
        return values[0], values[1], default_radius(question, spot)
    ids = [row["restaurant_id"] for row in rows or [] if row.get("restaurant_id") is not None]
    near = next(iter(landmarks(plan.intent)), {})
    found = landmark(near, ids, _query_time(deadline))
    if not found and near.get("which") == "named" and near.get("name"):
        place = next((place for place in places_called(str(near["name"])) if place.inside), None)
        found = {"latitude": place.latitude, "longitude": place.longitude} if place else None
    if not found:
        return None
    radius = next((plan.parameters[name] for name in RADIUS_PARAMETERS if number(plan.parameters.get(name))), None)
    radius = radius or default_radius(question)
    return (found["latitude"], found["longitude"], radius) if radius else None


NO_STUDY_AREAS = response("analyst.no_study_areas")


AREA_LEFT_OUT = "The user means {areas}, but the query has no area filter. Keep it to that area."
LANDMARK_NOT_AREA = ("The user asked about places near a landmark, but that analysis compares areas. Set analysis "
                     "none and write the query for the places near the landmark.")
STUDY_QUERY = ("This is a location study: return only the concept's direct competitors across all of Petaling Jaya, "
               "as RETURN DISTINCT r.restaurant_id AS restaurant_id, filtered on the concept's cuisine or kind (and "
               "halal only if the user asked), with no Area, IN_AREA, NEAR, distance, price, customer or atmosphere "
               "filter, counts, shares or other aggregation. The app compares the areas or the places around the "
               "named places and judges price and customers itself.")
AREA_WORK = re.compile(r"\bIN_AREA\b|:Area\b|\bPRICED_AT\b|:PriceRange\b|\b(?:target_segment|ambiance)\b"
                       r"|:NEAR(?:EST_STATION)?\b|\$latitude\b|\b(?:count|collect|sum|avg)\s*\(", re.IGNORECASE)
ANY_CUISINE = re.compile(r"\(\s*(\w*)\s*:Cuisine\s*\)")


# A location study needs the plain list of competitors: an area or price filter or an aggregate would skew every
# figure, and a Cuisine that names no cuisine counts every restaurant as a competitor.
def _competitor_query_issue(cypher: str) -> str | None:
    if not returns_restaurants(cypher) or AREA_WORK.search(cypher):
        return STUDY_QUERY
    for match in ANY_CUISINE.finditer(cypher):
        if not match[1] or not re.search(rf"\b{match[1]}\.(?:name|category)\b", cypher):
            return STUDY_QUERY + " Name the cuisine, for example (:Cuisine {name: 'Japanese'})."
    return None


# "Where to open": the generated Cypher lists competitors, then one aggregate query ranks every area.
# None falls back to an ordinary business answer.
def _market_study(plan: QueryPlan, generate: Callable[..., CypherResult], user_query: str,
                  deadline: float | None, replies: dict, circles: list[dict[str, Any]] | None = None,
                  radius: int | None = None) -> RetrievalResult | None:
    issue = _competitor_query_issue(plan.cypher)
    if issue:
        retry = generate(previous=(plan.cypher, issue))
        if retry.status != "success" or not retry.plan or _competitor_query_issue(retry.plan.cypher):
            return None
        plan = replace(retry.plan, intent=plan.intent)
    limit = market_settings()["max_competitors"]
    execution = _run(plan, deadline, more_candidates=True, pool=limit)
    if execution.status == "error" and execution.detail:
        retry = generate(previous=(plan.cypher, execution.detail))
        if retry.status == "success" and retry.plan:
            plan = replace(retry.plan, intent=plan.intent)
            execution = _run(plan, deadline, more_candidates=True, pool=limit)
    note_turn(business=True, cypher=plan.cypher, rows=len(execution.records), study=plan.intent)
    if execution.status != "success":
        return RetrievalResult(status="execution_error", query_plan=plan, message=execution.message,
                               failure=_search_failure(execution.status))
    competitors = list(dict.fromkeys(row["restaurant_id"] for row in execution.records
                                     if row.get("restaurant_id") is not None))
    found = study(competitors, plan.intent, user_query, timeout_seconds=_query_time(deadline), circles=circles,
                  radius_m=radius)
    if found is None:
        return RetrievalResult(status="execution_error", query_plan=plan, message=response("errors.retrieval"),
                               failure="search")
    areas, places = found
    plan = replace(plan, business=True)
    if not areas and circles:
        return RetrievalResult(status="no_results", query_plan=plan, message=_no_places_around(circles, radius))
    if not areas and plan.intent.get("areas"):
        return _ask(replies, clarification.area_not_found(plan.intent["areas"][0]))
    if not areas:
        return RetrievalResult(status="no_results", query_plan=plan, message=NO_STUDY_AREAS)
    if len(areas) == 1:
        areas = [_with_concept_gaps(areas[0], plan.intent.get("category"), deadline,
                                    [circle for circle in circles or [] if circle["name"] == areas[0]["area_name"]],
                                    radius)]
    competitors = areas[0]["pj"].get("competitor_ids") or competitors
    # The landscape and its other areas worth a look are by area.
    areas = areas if circles else _with_landscape(areas, competitors, deadline)
    # The studied areas as a site map: the map shows what the answer covers, nothing more.
    # The pins are the main competitors the answer names, with the full details their cards show.
    places = _with_restaurant_details(places, deadline) or places
    return RetrievalResult(status="success", query_plan=plan, records=areas,
                           map_result=_site_map(areas, places, deadline, whole=not plan.intent.get("areas"),
                                                circles=circles, radius=radius),
                           evidence=_evidence(places, [] if circles else [area["area_name"] for area in areas],
                                              hotspots=not circles))


def _site_map(areas: list[dict[str, Any]], places: list[dict[str, Any]], deadline: float | None, whole: bool = False,
              circles: list[dict[str, Any]] | None = None, radius: int | None = None):
    studied = [area["area_name"] for area in areas]
    return site_map_result(studied, study_marks(areas), places, [], timeout_seconds=_query_time(deadline),
                           whole=whole, circles=circles, radius_m=radius)


# The places the user named, each a circle an analysis studies in place of an area, and the circle's radius.
def _circles(plan: QueryPlan, where: Where | None, user_query: str) -> tuple[list[dict[str, Any]], int | None]:
    analysis = plan.intent.get("analysis", "none")
    if not where or not where.points or not works_on_circles(analysis, plan.intent.get("mix_by") or "type"):
        return [], None
    radius = _radius(plan) or default_radius(user_query, spot=True) or policy("search_point")["radius_meters"]
    return [{"name": response("analyst.circle", radius=radius_label(radius), place=centre["name"]),
             "place": centre["name"], "latitude": centre["latitude"], "longitude": centre["longitude"]}
            for centre in where.centres()], radius


def _no_places_around(circles: list[dict[str, Any]], radius: int | None) -> str:
    return response("analyst.circle_empty", radius=radius_label(radius),
                    places=" or ".join(circle["place"] for circle in circles))




# A mix or what-to-open question runs the app's own analysis; the model's query is not used.
def _market_mix(plan: QueryPlan, analysis: str, deadline: float | None, replies: dict,
                generate: Callable[..., CypherResult] | None = None, circles: list[dict[str, Any]] | None = None,
                radius: int | None = None) -> RetrievalResult:
    competitors = None
    intent = plan.intent
    ranked_by = intent.get("areas_by") or "share"
    if analysis == "compare_areas" and ranked_by not in (*AREA_FIGURES, "number") and compares_nothing(
            intent.get("mix_by") or "type", intent.get("focus"), intent.get("category"), intent.get("cuisines")):
        analysis, circles = "density", []
        plan = replace(plan, intent={**plan.intent, "analysis": analysis})
        note_turn(compare_without_group="density")
    if circles:
        note_turn(circles=[circle["place"] for circle in circles], radius_m=radius)
    if analysis == "pricing":
        # Pricing reads the concept's direct competitors from the model's query, as a location study does,
        # and sends a query that is not a competitor list back once.
        issue = _competitor_query_issue(plan.cypher)
        if issue and generate:
            retry = generate(previous=(plan.cypher, issue))
            if retry.status == "success" and retry.plan and not _competitor_query_issue(retry.plan.cypher):
                plan, issue = replace(retry.plan, intent=plan.intent), None
        note_turn(cypher=plan.cypher, competitor_query_issue=issue)
        if issue:
            return RetrievalResult(status="no_results", query_plan=plan, message=NO_PRICING_CONCEPT)
        execution = _run(plan, deadline, more_candidates=True, pool=market_settings()["max_competitors"])
        if execution.status != "success":
            return RetrievalResult(status="execution_error", query_plan=plan, message=execution.message,
                                   failure=_search_failure(execution.status))
        competitors = [row["restaurant_id"] for row in execution.records if row.get("restaurant_id") is not None]
        # The intent's concept decides the competitors; the query's extra filters (halal) still apply.
        concept = concept_ids(plan.intent.get("cuisines"), _query_time(deadline))
        if concept is not None:
            agreed = [restaurant for restaurant in competitors if restaurant in concept]
            competitors = agreed or sorted(concept) or competitors
            note_turn(pricing_concept={"cuisines": plan.intent.get("cuisines"), "competitors": len(competitors)})
        if not competitors:
            return RetrievalResult(status="no_results", query_plan=plan, message=NO_PRICING_CONCEPT)
    # The places within the radius of each named place stand in for areas, in the analysis and on the map.
    members = circle_members(circles, radius, _query_time(deadline)) if circles else None
    found = None if circles and members is None else analyse(
        analysis, plan.intent.get("areas") or [], timeout_seconds=_query_time(deadline),
        mix_by=plan.intent.get("mix_by") or "type", category=plan.intent.get("category"), competitor_ids=competitors,
        focus=plan.intent.get("focus") or [], cuisines=plan.intent.get("cuisines") or [],
        ranked_by=ranked_by, members=members, radius_m=radius)
    note_turn(analysis=analysis, rows=len(found[0]) if found else None)
    if found is None:
        return RetrievalResult(status="execution_error", query_plan=plan, message=response("errors.retrieval"),
                               failure="search")
    rows, places = found
    if not rows and circles and analysis != "compare_areas":
        return RetrievalResult(status="no_results", query_plan=plan, message=_no_places_around(circles, radius))
    if not rows and analysis == "compare_areas":
        figure = wording("analyst")["area_figures"].get(ranked_by)
        category = plan.intent.get("category")
        kind = " ".join([*(plan.intent.get("cuisines") or []), *([category] if category not in (None, "none") else []),
                         "places"])
        return RetrievalResult(status="no_results", query_plan=plan, message=response(
            "analyst.no_averaged_areas", kind=kind, measure=figure["measure"]) if figure else NO_COMPARE_GROUP)
    if not rows:
        return _ask(replies, clarification.area_not_found(next(iter(plan.intent.get("areas") or []), None)))
    plan = replace(plan, business=plan.business or analysis in ("what_to_open", "pricing"))
    note_turn(business=plan.business)
    area = rows[0]["area_name"]
    where = f" in {area_label(area)}" if area else " in PJ"
    if analysis == "what_to_open":
        top = next((row["group"] for row in rows if row.get("role") == "Top opportunity"), None)
        replies["quick_replies"] = [response("analyst.where_next", group=top)] if top else []
    elif analysis in ("pricing", "compare_areas"):
        replies["quick_replies"] = []
    else:
        replies["quick_replies"] = [response("analyst.what_next", where=where)]
    compared = analysis == "compare_areas"
    shaded = compared and rows[0].get("mix_by") == "residents"
    marked = {row["group"]: {"rank": row["rank"], **({"named": True} if row.get("named") else {}),
                             **({key: row[key] for key in RESIDENT_FIGURES} if shaded else {})}
              for row in rows if compared and row.get("rank")
              and (shaded or row in rows[:3] or row.get("named") or row["group"] in (row.get("most_places") or []))} or \
        {name: {"named": True} for name in ([] if compared else rows[0]["area_names"] or [])}
    left_out = rows[0]["areas_left_out"]
    note = (f"I looked at {area_label(area)} here. Ask about {' and '.join(left_out)} on its own to see it too."
            if left_out else None)
    tour = "market" if compared else None
    mapped = _mapped_group(analysis, rows)
    scope = [] if compared else rows[0]["area_names"]
    # Around named places the map keeps to the places in their circles, the first one's for a single-place analysis.
    shown_circles = (circles if compared else circles[:1]) if circles else None
    inside = set().union(*(members[circle["name"]] for circle in shown_circles)) if shown_circles else None
    # The map shows what the answer is about: the asked or ranked areas with the places it counts, or all of PJ as
    # one region when no area was asked. Density adds the ranked areas' hotspots.
    if analysis == "pricing":
        shown = group_places("type", [], ids=competitors, timeout_seconds=_query_time(deadline), scope=scope,
                             inside=inside)
    elif analysis == "density":
        shown = None
        marked = {row["group"]: {"rank": row["rank"]} for row in rows[:3] if row.get("rank")}
    else:
        shown = group_places(*mapped, timeout_seconds=_query_time(deadline), scope=scope,
                             marks_in=list(marked) if compared and not circles else None,
                             cuisines=rows[0].get("cuisines"), inside=inside) if mapped else None
    shown = shown or places or []
    shown = _with_restaurant_details(shown, deadline) or shown if shown else []
    return RetrievalResult(status="success", query_plan=plan, records=rows, message=note,
                           map_result=site_map_result(list(marked), marked, shown, [],
                                                      timeout_seconds=_query_time(deadline), whole=not area,
                                                      hotspots=analysis == "density", tour=tour,
                                                      circles=shown_circles, radius_m=radius),
                           evidence=_evidence(shown, [] if circles else list(marked), hotspots=analysis == "density",
                                              matched=plan.intent.get("cuisines") or []))


# The places and areas an analysis used.
def _evidence(places: list[dict[str, Any]], areas: list[str], hotspots: bool = False,
              matched: list[str] | None = None) -> EvidenceScope:
    ids = tuple(place["restaurant_id"] for place in places or [] if place.get("restaurant_id") is not None)
    return EvidenceScope(restaurant_ids=ids, areas=tuple(areas), hotspots=hotspots, matched=tuple(matched or []))


# The group whose places the map shows: (column, values, category), or None.
def _mapped_group(analysis: str, rows: list[dict[str, Any]]) -> tuple[str, list[str], str | None] | None:
    first = rows[0]
    if first.get("mix_by") == "residents":
        return None
    if analysis == "compare_areas" and first["mix_by"] != "nearby" and first.get("focus"):
        return first["mix_by"], list(first["focus"]), first.get("category")
    if analysis == "mix" and first.get("focus"):
        return first["mix_by"], [first["group"]], first.get("category")
    if analysis == "mix" and first["mix_by"] != "nearby":
        return first["mix_by"], [_signature(rows)], first.get("category")
    top = next((row for row in rows if row.get("role") == "Top opportunity"), None)
    if analysis == "what_to_open" and top:
        return "cuisine", [top["group"]], first.get("category")
    return None


# A whole mix maps the group the answer calls most over-represented, else the largest group.
def _signature(rows: list[dict[str, Any]]) -> str:
    present = [row for row in rows if row["group"] != NOT_KNOWN and row["places"]] or rows
    return (most_over_represented(rows) or max(present, key=lambda row: row["places"]))["group"]


# Every studied area's competition and demand against PJ, and other areas worth a look; the study stands without
# them when they cannot be read.
def _with_landscape(areas: list[dict[str, Any]], competitors: list[Any], deadline: float | None):
    found = landscape(competitors, timeout_seconds=_query_time(deadline))
    if not found:
        return areas
    summary = {"pj": found["pj"], "others": suggestions(found, [area["area_name"] for area in areas])}
    return [{**area, "landscape": found["areas"].get(area["area_name"]), "pj_landscape": summary} for area in areas]


# One named area answers "is it good for X" and "what kind of X would do well": its assessment also lists the
# concepts of that kind it lacks, from the what-to-open analysis.
def _with_concept_gaps(area: dict[str, Any], category: str | None, deadline: float | None,
                       circles: list[dict[str, Any]] | None = None, radius: int | None = None) -> dict[str, Any]:
    members = circle_members(circles, radius, _query_time(deadline)) if circles else None
    found = None if circles and members is None else analyse(
        "what_to_open", [] if circles else [area["area_name"]], timeout_seconds=_query_time(deadline),
        category=category, members=members, radius_m=radius)
    gaps = [row for row in (found[0] if found else [])
            if row.get("role") == "Top opportunity" and row.get("signal") != response("analyst.signal_in_line")]
    if not gaps:
        return area
    terms = (RECOMMENDATION["categories"].get(category) or {}).get("terms") or []
    return {**area, "concept_gaps": gaps, "concept_kind": terms[1] if len(terms) > 1 else None}


RESIDENT_FIGURES = ("restaurants", "residents", "residents_per_restaurant")
NO_COMPARE_GROUP = response("analyst.no_compare_group")
NO_PRICING_CONCEPT = response("analyst.no_pricing_concept")
# A place in no food cluster has no recorded competitors: the nearest places that share a cuisine with it.
NEARBY_RIVALS = """
MATCH (t:Restaurant)
OPTIONAL MATCH (t)-[:LOCATED_IN]->(:Location)-[:IN_AREA]->(ta:Area)
WITH t, toLower(t.name + ' ' + coalesce(ta.name, '')) AS label
WHERE all(word IN $name_words WHERE label CONTAINS word)
WITH t LIMIT 1
MATCH (t)-[:LOCATED_IN]->(tl:Location)
MATCH (t)-[:SERVES]->(:Cuisine)<-[:SERVES]-(r:Restaurant {counted_as_open: true})-[:LOCATED_IN]->(l:Location)
WHERE r <> t
WITH DISTINCT t, r, point.distance(point({latitude: l.latitude, longitude: l.longitude}),
                                   point({latitude: tl.latitude, longitude: tl.longitude})) AS distance_m
WHERE distance_m <= $radius_m
RETURN r.restaurant_id AS restaurant_id, t.restaurant_id AS anchor_id, t.name AS competitor_of,
       round(distance_m) AS distance_m
ORDER BY distance_m
LIMIT 5
""".strip()


def _nearby_rivals(plan: QueryPlan, deadline: float | None) -> RetrievalResult | None:
    words = plan.parameters.get("name_words")
    if not isinstance(words, list) or not words:
        return None
    radius = market_settings()["fallback_competitor_radius_m"]
    plan = replace(plan, cypher=NEARBY_RIVALS, parameters={"name_words": words, "radius_m": radius})
    execution = _run(plan, deadline)
    if execution.status != "success" or not execution.records:
        return None
    rows = _with_restaurant_details([{key: _plain(value) for key, value in row.items()} for row in execution.records],
                                    deadline)
    return RetrievalResult(status="success", query_plan=plan, records=rows,
                           message=response("analyst.nearby_rivals", radius=distance_label(radius)),
                           map_result=answer_map(plan, rows, area_filter=False, timeout_seconds=_query_time(deadline)))


ALL_MATCHES = 1000
BUDGET_TIER = re.compile(r"\b\w+\.tier\s*=\s*'budget'|\b\w+\.tier\s+IN\s+\[\s*'budget'\s*\]", re.IGNORECASE)
BUDGET_PATTERN = re.compile(r"\s*\{\s*tier\s*:\s*'budget'\s*\}")


# A budget tier the user only wished for (cheap) with no price given.
def _wished_budget(plan: QueryPlan) -> bool:
    has_tier = BUDGET_TIER.search(plan.cypher) or BUDGET_PATTERN.search(plan.cypher)
    return bool(has_tier and plan.intent.get("budget") is True and not ledger.own_price(plan.parameters)
                and returns_restaurants(plan.cypher))


def _missing_radius(plan: QueryPlan, user_query: str) -> int | None:
    measures = re.search(r"\$latitude\b", plan.cypher) and re.search(r"\bdistance_m\b", plan.cypher)
    limited = re.search(r"\bdistance_m\s*<=?", plan.cypher)
    if not measures or limited or plan.intent.get("ranking") == "distance" or not returns_restaurants(plan.cypher):
        return None
    if plan.joined == "between":
        return between_reach(plan.centres)
    return default_radius(user_query, spot=bool(plan.centres)) or policy("proximity")["default_radius_meters"]


# A search measured from places the user named carries them, for the runs, the map and the note; it measures from the
# first, or between two places from halfway, as far as reaches both and a little past.
def _at_point(plan: QueryPlan, where: Where | None) -> QueryPlan:
    if not where or plan.centres or not re.search(r"\$latitude\b", plan.cypher):
        return plan
    centres = where.centres()
    joined = plan.intent.get("places_joined") or "any" if len(centres) > 1 else ""
    first = _halfway(centres) if joined == "between" else _halfway(centres[:1])
    parameters = {**plan.parameters, "latitude": first.latitude, "longitude": first.longitude}
    if joined == "between" and DEFAULT_RADIUS in parameters:
        parameters[DEFAULT_RADIUS] = between_reach(centres)
    return replace(plan, centres=centres, joined=joined, parameters=parameters)


AROUND_PLACES = ("Measure distance_m from $latitude and $longitude, the position of {places}: the app runs the query "
                 "around each place the user named.")


# The query must measure from the places just looked up (a NEAR query already answers for one graph landmark); one
# around a position nobody has, because the model read an area as a place, searches the area instead.
def _measured_from(plan: QueryPlan, where: Where | None, generate: Callable[..., CypherResult], user_query: str,
                   conversation_context: str, deadline: float | None, chat_state: str,
                   query_calls: list[int]) -> QueryPlan:
    measures = re.search(r"\$latitude\b", plan.cypher)
    near_links = len(where.points) == 1 and where.points[0].source == "landmark" and re.search(r":NEAR\b", plan.cypher) \
        if where else False
    if where and not where.kept and not measures and not near_links and searched_around(plan.intent):
        around = _limited(partial(generate_cypher, user_query, conversation_context, where.context(),
                                  deadline=deadline, chat_state=chat_state), query_calls)
        retry = around(previous=(plan.cypher, AROUND_PLACES.format(places=where.name)), may_clarify=False)
    elif not where and measures and not isinstance(plan.parameters.get("latitude"), (int, float)):
        retry = generate(previous=(plan.cypher, NO_POSITION), may_clarify=False)
    else:
        return plan
    note_turn(position_requery=retry.status)
    fixed = retry.status == "success" and retry.plan and bool(re.search(r"\$latitude\b", retry.plan.cypher)) == bool(where)
    return replace(retry.plan, intent=plan.intent, business=plan.business or retry.plan.business) if fixed else plan


# A place the search is around ("near a Domino's") is no restaurant the user wants, whatever the model put in places.
def _without_centres(plan: QueryPlan, where: Where | None) -> QueryPlan:
    named = {word for point in (where.points if where else ()) for text in (point.name, point.asked)
             for word in search_point_module.name_words(text)}
    places = [place for place in plan.intent.get("places") or [] if not set(place) <= named]
    return replace(plan, intent={**plan.intent, "places": places}) if named and places != plan.intent.get("places") \
        else plan


def _halfway(centres: tuple[dict[str, Any], ...]) -> Place:
    return Place("halfway", "", sum(centre["latitude"] for centre in centres) / len(centres),
                 sum(centre["longitude"] for centre in centres) / len(centres))


def between_reach(centres: tuple[dict[str, Any], ...]) -> int:
    middle = _halfway(centres)
    far = max(_metres(middle, Place(centre["name"], "", centre["latitude"], centre["longitude"])) for centre in centres)
    reach = policy("search_point")
    return int(math.ceil((far + reach["between_extra_m"]) / reach["step_m"]) * reach["step_m"])


# For a comparison, how many places were found near each named place.
def _counts(plan: QueryPlan, rows: list[dict[str, Any]]) -> dict[str, str] | None:
    if plan.joined != "compare" or not returns_restaurants(plan.cypher):
        return None
    found = Counter(name for row in rows for name in row.get("near_places") or [row.get("near_place")] if name)
    return {centre["name"]: str(found.get(centre["name"], 0)) for centre in plan.centres}


def _radius(plan: QueryPlan) -> Any:
    return next((plan.parameters[name] for name in RADIUS_PARAMETERS
                 if isinstance(plan.parameters.get(name), (int, float))), None)


def _asks_best_rated(plan: QueryPlan) -> bool:
    asked = plan.intent.get("best") is True or plan.intent.get("ranking") == "rating"
    return bool(asked and returns_restaurants(plan.cypher)
                and re.search(r"ORDER\s+BY[^\n]*rating_score", plan.cypher, re.IGNORECASE)
                and not re.search(r"total_reviews\s*>=?", plan.cypher, re.IGNORECASE))


def _discovery(plan: QueryPlan) -> bool:
    return (returns_restaurants(plan.cypher) and not plan.business
            and RESTAURANT_DETAILS_FIELD not in plan.requested_fields and not named_places(plan))


EVERY_PLACE = re.compile(r"^\s*MATCH\s*\(\s*\w+\s*:\s*Restaurant\s*(?:\{\s*counted_as_open\s*:\s*true\s*\})?\s*\)"
                         r"(?:\s*OPTIONAL\s+MATCH\s*\([^()]*\)\s*-\s*\[[^\]]*\]\s*->\s*\([^()]*\))*\s*RETURN\b",
                         re.IGNORECASE)
NARROWING_WISHES = ("category", "preferences", "budget", "price_position", "time", "places", "areas", "cuisines")


def _open_request(plan: QueryPlan) -> bool:
    intent = {**INTENT_DEFAULTS, **(plan.intent or {})}
    return (_discovery(plan) and bool(EVERY_PLACE.match(plan.cypher))
            and all(intent[name] == INTENT_DEFAULTS[name] for name in NARROWING_WISHES)
            and not landmarks(intent) and intent["ranking"] in ("relevance", "rating"))


# Halal stands in for "no pork", which menus don't record.
def _halal_instead(plan: QueryPlan, message: str | None) -> str | None:
    if not (plan.intent or {}).get("halal_instead") or not re.search(r"\bhalal_status\b", plan.cypher):
        return message
    return f"{response('halal.instead')} {message}" if message else response("halal.instead")


def _well_reviewed(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    minimum = policy("ranking").get("rated_minimum_reviews", 0)
    kept = [row for row in rows if isinstance(row.get("review_count"), int) and row["review_count"] >= minimum]
    return kept or rows


# A retry only fixes the query; the first reply's intent is kept.
def _keep_details(retry: CypherResult, first: CypherResult) -> CypherResult:
    if not retry.plan:
        return retry
    if first.plan:
        retry = replace(retry, plan=replace(retry.plan, intent=first.plan.intent))
    if first.plan and first.plan.business and not retry.plan.business:
        retry = replace(retry, plan=replace(retry.plan, business=True))
    if not first.details or retry.details:
        return retry
    plan = replace(retry.plan, requested_fields=(*retry.plan.requested_fields, RESTAURANT_DETAILS_FIELD))
    return replace(retry, plan=plan, details=True)


# Prefer whole-word name matches: "gem" is Restoran Gem, not Restoran Gembira.
def _whole_word_matches(rows: list[dict[str, Any]], plan: QueryPlan) -> list[dict[str, Any]]:
    names = re.findall(r"\ball\s*\(\s*\w+\s+IN\s+\$(\w+)", plan.cypher, flags=re.IGNORECASE)
    words = next((plan.parameters[name] for name in names if isinstance(plan.parameters.get(name), list)
                  and all(isinstance(word, str) for word in plan.parameters[name])), None)
    if not words or len(rows) < 2:
        return rows
    exact = [row for row in rows if _whole_words(row, words)]
    return exact or rows


def _whole_words(row: dict[str, Any], words: list[str]) -> bool:
    label = re.sub(r"['\u2019]", "", f"{row.get('restaurant_name', '')} {row.get('area', '')}".casefold())
    # "SS 2" reads "ss2", so "ss2" matches SS 2 but not SS 24.
    label = re.sub(r"\b([a-z]+) (\d)", r"\1\2", label)
    return all(re.search(rf"(?<![a-z0-9]){re.escape(word.casefold())}(?![a-z0-9])", label) for word in words)


# The places a comparison names: what the model read from the question (intent places), else the $places list.
def named_places(plan: QueryPlan) -> list[list[str]]:
    places = (plan.intent or {}).get("places") or []
    return places if len(places) >= 2 else _parameter_places(plan.parameters)


def _parameter_places(parameters: dict[str, Any] | None) -> list[list[str]]:
    for value in (parameters or {}).values():
        if isinstance(value, list) and len(value) >= 2 and all(
                isinstance(words, list) and words and all(isinstance(word, str) for word in words) for words in value):
            return value
    return []


def _matches_words(row: dict[str, Any], words: list[str]) -> bool:
    text = f"{row.get('restaurant_name', '')} {row.get('area', '')}" if row.get("restaurant_name") \
        else " ".join(value for value in row.values() if isinstance(value, str))
    label = re.sub(r"[\s'’]", "", text.casefold())
    return all(re.sub(r"[\s'’]", "", word.casefold()) in label for word in words)


# Whether a row is the one restaurant the question names (intent places, or the $name_words convention).
def is_the_named_place(plan: QueryPlan, row: dict[str, Any]) -> bool:
    places = (plan.intent or {}).get("places") or []
    words = plan.parameters.get("name_words")
    if not places and isinstance(words, list) and words and all(isinstance(word, str) for word in words):
        places = [words]
    return len(places) == 1 and _matches_words(row, places[0])


# Every place a comparison names takes part, whatever query the model wrote: one it left out (five ZUS branches
# filling the LIMIT, or a name it never searched) is looked up in the graph by itself.
def _with_named_places(plan: QueryPlan, rows: list[dict[str, Any]], deadline: float | None) -> list[dict[str, Any]]:
    if not returns_restaurants(plan.cypher):
        return rows
    added = []
    for words in named_places(plan):
        if any(_matches_words(row, words) for row in rows):
            continue
        found = _named_place_id(words, deadline)
        if found is not None:
            added += _with_restaurant_details([{"restaurant_id": found}], deadline)
    if not added:
        return rows
    # Room for each named place: the most-reviewed of the others give way.
    return [*rows[:max(1, plan.result_limit - len(added))], *added]


# A place named without its branch is shown at every branch there is room for; the rest are counted.
def _every_branch(plan: QueryPlan, rows: list[dict[str, Any]],
                  deadline: float | None) -> tuple[QueryPlan, list[dict[str, Any]], str | None]:
    if not rows or len(rows) < plan.result_limit or not all(is_the_named_place(plan, row) for row in rows):
        return plan, rows, None
    found = _run(plan, deadline, more_candidates=True, pool=ALL_MATCHES)
    ids = list(dict.fromkeys(row["restaurant_id"] for row in found.records if row.get("restaurant_id") is not None)) \
        if found.status == "success" else []
    seen = {row.get("restaurant_id") for row in rows}
    others = [place for place in ids if place not in seen]
    if not others:
        return plan, rows, None
    every = _with_restaurant_details([{"restaurant_id": place} for place in others], deadline)
    room = max(plan.result_limit, policy("results")["discovery_limit"])
    shown = [*rows, *every[:room - len(rows)]]
    plan = replace(plan, result_limit=len(shown))
    if len(ids) <= len(shown):
        return plan, shown, None
    note = response("brand.some_shown", place=rows[0]["restaurant_name"], count=len(ids),
                    where=_scope(plan, [*rows, *every]), shown=len(shown))
    ratings = [row["average_rating"] for row in [*rows, *every] if isinstance(row.get("average_rating"), (int, float))]
    if len(ratings) > 1 and RATED_FIRST.search(plan.cypher):
        note += " " + response("brand.rating_range", low=f"{min(ratings):.1f}", high=f"{max(ratings):.1f}")
    return plan, shown, note


# Brands are judged on every branch found, not only those within LIMIT.
def _with_brand_figures(plan: QueryPlan, rows: list[dict[str, Any]], deadline: float | None,
                        by_branch: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    names = named_places(plan)
    leads = [words[0].casefold() for words in names if words]
    if len(names) < 2 or len(set(leads)) < len(leads) or by_branch \
            or any(isinstance(row.get("distance_m"), (int, float)) for row in rows):
        return rows, []
    found = _run(plan, deadline, more_candidates=True, pool=ALL_MATCHES)
    ids = list(dict.fromkeys(row["restaurant_id"] for row in found.records if row.get("restaurant_id") is not None)) \
        if found.status == "success" else []
    every = _with_restaurant_details([{"restaurant_id": place} for place in ids], deadline) if ids else []
    groups = {index: branches for index, words in enumerate(names)
              if (branches := _brand_group(_branches_named(every, words)))}
    if not groups:
        return rows, []
    where = _scope(plan, [branch for group in groups.values() for branch in group])
    kept: list[dict[str, Any]] = []
    for index, words in enumerate(names):
        kept += [_brand_row(groups[index], where)] if index in groups else \
            [row for row in rows if _matches_words(row, words) and row not in kept]
    kept += [row for row in rows if not any(_matches_words(row, words) for words in names)]
    note_turn(brands_compared={str(index): len(group) for index, group in groups.items()})
    return kept, [branch for group in groups.values() for branch in group]


# Whole-word matches first ("gem" is not Gembira).
def _branches_named(rows: list[dict[str, Any]], words: list[str]) -> list[dict[str, Any]]:
    found = [row for row in rows if _matches_words(row, words)]
    return [row for row in found if _whole_words(row, words)] or found


# A word many places share ("kopitiam") is no brand.
def _brand_group(places: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def name(row: dict[str, Any]) -> str:
        return " ".join(re.split(r"\s+-\s+", str(row.get("restaurant_name") or ""))[0].casefold().split())

    common = Counter(name(row) for row in places).most_common(1)
    if not common or common[0][1] < 2 or common[0][1] * 2 <= len(places):
        return []
    return [row for row in places if name(row) == common[0][0]]


def _brand_row(branches: list[dict[str, Any]], where: str) -> dict[str, Any]:
    rated = [(row["average_rating"], row["review_count"]) for row in branches
             if isinstance(row.get("average_rating"), (int, float)) and isinstance(row.get("review_count"), int)
             and row["review_count"] > 0]
    reviews = sum(count for _, count in rated)
    prices = [row["average_price"] for row in branches if isinstance(row.get("average_price"), (int, float))]
    top = max(branches, key=lambda row: row.get("review_count") or 0)
    return {**top, "brand_figures": {
        "branches": len(branches), "where": where,
        "average_rating": round(sum(rating * count for rating, count in rated) / reviews, 1) if reviews else None,
        "review_count": reviews or None,
        "average_price": round(sum(prices) / len(prices), 1) if prices else None,
        "facilities": dict(Counter(name for row in branches for name in set(row.get("facilities") or [])).most_common()),
        "halal": dict(Counter(row.get("halal_status") or "unknown" for row in branches).most_common())}}


def _scope(plan: QueryPlan, branches: list[dict[str, Any]]) -> str:
    if not filters_on_area(plan.cypher):
        return policy("coverage")["city"]
    asked = [str(area) for area in plan.intent.get("areas") or []]
    return join_all(tuple(asked or sorted({area_label(row["area"]) for row in branches if row.get("area")})))


def _brand_labels(plan: QueryPlan, rows: list[dict[str, Any]], deadline: float | None) -> list[dict[str, Any]]:
    names = named_places(plan)
    leads = [words[0].casefold() for words in names if words]
    searched = {}
    for words in names:
        searched[" ".join(words).casefold()] = words
        if leads.count(words[0].casefold()) == 1:
            searched[words[0].casefold()] = words
    if not searched:
        return rows

    def label(value: Any) -> Any:
        typed = " ".join(value) if isinstance(value, list) and all(isinstance(item, str) for item in value) else value
        words = searched.get(typed.casefold()) if isinstance(typed, str) else None
        return (_brand_name(words, deadline) or value) if words else value

    return [{key: label(value) for key, value in row.items()} for row in rows]


def _brand_name(words: list[str], deadline: float | None) -> str | None:
    found = Counter(re.split(r"\s+-\s+", str(row.get("brand") or ""))[0].strip() for row in branches(words, deadline))
    found.pop("", None)
    return found.most_common(1)[0][0] if found else None


def _with_branches(rows: list[dict[str, Any]], branches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen = {row.get("restaurant_id") for row in rows}
    return [*rows, *(branch for branch in branches if branch.get("restaurant_id") not in seen)]


# The words of a place as the user typed them, or None: "mcdonalds" finds "McDonald's", "zus coffee" "ZUS  Coffee".
def _typed(words: list[str], text: str) -> str | None:
    found = re.search(r"\W*".join("['’]?".join(map(re.escape, word)) for word in words), text, re.IGNORECASE)
    return found.group(0) if found else None


def _only_places_the_user_named(plan: QueryPlan, shown: tuple[str, ...], question: str,
                                conversation_context: str) -> QueryPlan:
    places = (plan.intent or {}).get("places") or []
    if not places or not shown:
        return plan
    typed = "\n".join([question, *user_turns(conversation_context)])
    kept = [words for words in places if _typed(words, typed)
            or not any(_matches_words({"restaurant_name": name}, words) for name in shown)]
    if len(kept) == len(places):
        return plan
    kg_debug("Places shown earlier, not named by the user", [words for words in places if words not in kept])
    return replace(plan, intent={**plan.intent, "places": kept})


KIND_FILTER = re.compile(r"\b(\w+)\.restaurant_type\s*(?:=\s*'([^']+)'|IN\s*\[([^\]]*)\])", re.IGNORECASE)
# (:BusinessProfile {restaurant_type: 'bakery'})
KIND_MAP = re.compile(r"\((\w*)\s*:\s*BusinessProfile\s*\{([^{}]*\brestaurant_type\s*:\s*'[^']+'[^{}]*)\}\s*\)")
MAP_ENTRY = re.compile(r"(\w+)\s*:\s*('(?:[^'\\]|\\.)*'|\$\w+|[\w.-]+)")


# The query with its kind-of-place filter widened to the category's related kinds (policy recommendation), or None
# when the query does not filter on exactly that category's kinds.
def _with_related_kinds(plan: QueryPlan) -> QueryPlan | None:
    entry = policy("recommendation")["categories"].get(plan.intent.get("category"))
    if not entry or not entry.get("related") or not returns_restaurants(plan.cypher):
        return None
    kinds = list(dict.fromkeys([*entry["types"], *entry["related"]]))
    listed = f"[{', '.join(repr(kind) for kind in kinds)}]"

    def widen(found: re.Match) -> str:
        named = [found[2]] if found[2] else re.findall(r"'([^']+)'", found[3] or "")
        if not named or not set(named) <= set(entry["types"]):
            return found[0]
        return f"{found[1]}.restaurant_type IN {listed}"

    # A property map can't hold IN, so the other values move to an inline WHERE.
    def widen_map(found: re.Match) -> str:
        values = dict(MAP_ENTRY.findall(found[2]))
        if values.get("restaurant_type", "").strip("'") not in entry["types"]:
            return found[0]
        name = found[1] or next(f"kind{index}" for index in range(10) if not re.search(rf"\bkind{index}\b", plan.cypher))
        kept = [f"{name}.{key} = {value}" for key, value in values.items() if key != "restaurant_type"]
        return f"({name}:BusinessProfile WHERE {' AND '.join([*kept, f'{name}.restaurant_type IN {listed}'])})"

    cypher = KIND_MAP.sub(widen_map, KIND_FILTER.sub(widen, plan.cypher))
    return replace(plan, cypher=cypher) if cypher != plan.cypher else None


SHOWN_IDS = re.compile(r"\brestaurant_id\s+IN\s+\[\s*\d", re.IGNORECASE)


def _said(text: str, question: str) -> bool:
    return re.sub(r"\s+", "", str(text)).casefold() in re.sub(r"\s+", "", question).casefold()


# The user's own words win over the model's copy of them: an area parameter the question never says ("seksyon 17")
# while the intent read one area the question does say ("Seksyen 17") is the model's typo, not an unknown area.
def _areas_as_typed(plan: QueryPlan, question: str) -> QueryPlan | None:
    said = [area for area in plan.intent.get("areas") or [] if _said(area, question)]
    if len(said) != 1:
        return None
    fixed = {name: said[0] for name, value, how in _area_parameters(plan)
             if how != "pattern" and not _said(value, question) and value.casefold() != said[0].casefold()}
    return replace(plan, parameters={**plan.parameters, **fixed}) if fixed else None


def _name_without_dish(plan: QueryPlan) -> QueryPlan | None:
    words = plan.parameters.get("name_words")
    if not isinstance(words, list) or not words or not all(isinstance(word, str) for word in words):
        return None
    dish = asked_dish(" ".join(words), {})
    kept = [word for word in words if word.lower() not in dish.split()] if dish else words
    if not kept or len(kept) == len(words):
        return None
    places = plan.intent.get("places") or []
    intent = {**plan.intent, "places": [kept]} if places == [words] else plan.intent
    return replace(plan, parameters={**plan.parameters, "name_words": kept}, intent=intent)


def _missing_places(rows: list[dict[str, Any]], places: list[list[str]], question: str) -> list[str]:
    if rows and not any(isinstance(value, str) for row in rows for value in row.values()):
        return []
    missing = []
    for words in places:
        if not any(_matches_words(row, words) for row in rows):
            # Only a name the user typed is reported, as typed.
            typed = _typed(words, question)
            if typed:
                missing.append(typed)
    return missing


def _join(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]


def few_area_matches(plan: QueryPlan, rows: list[dict[str, Any]]) -> bool:
    return 0 < len(rows) < min(FEW_RESULTS, plan.result_limit) and _area_search(plan)


# A diner's search for places, which a follow-up can widen.
def _place_search(plan: QueryPlan) -> bool:
    return (not plan.business and returns_restaurants(plan.cypher)
            and RESTAURANT_DETAILS_FIELD not in plan.requested_fields and not named_places(plan)
            # A named restaurant's branches are the whole answer, not a short list to widen.
            and not (plan.intent or {}).get("places"))


def _area_search(plan: QueryPlan) -> bool:
    return _place_search(plan) and filters_on_area(plan.cypher)


def _widened_note(radius: int) -> str:
    return response("loosened.radius", distance=radius_label(radius))


SEARCH_ALL_PJ = response("follow_up.city_reply")
NO_RESULTS_IN_AREA = response("why_empty.none_in_area")
NO_MATCHES_IN_AREA = response("analyst.none_in_area")
NO_COMPETITORS = response("analyst.no_competitors")
NO_RESULTS = response("errors.no_results_hint")


# An area the user means ("there" after a study of PJU 5) that the query left out.
def _area_left_out(plan: QueryPlan) -> bool:
    intent = plan.intent
    return (bool(intent.get("areas")) and returns_restaurants(plan.cypher) and not filters_on_area(plan.cypher)
            and not intent.get("places") and not landmarks(intent) and not SHOWN_IDS.search(plan.cypher))


def filters_on_area(cypher: str) -> bool:
    for variable in re.findall(r"\(\s*([A-Za-z_]\w*)\s*:\s*Area\b", cypher):
        v = re.escape(variable)
        if re.search(rf"\(\s*{v}\s*:\s*Area\s*\{{|\b{v}\.name\s*(?:=~|=|CONTAINS|STARTS\s+WITH)"
                     rf"|toLower\(\s*{v}\.name\s*\)\s*(?:=|CONTAINS|STARTS\s+WITH)", cypher, flags=re.IGNORECASE):
            return True
    return False


NO_SECOND_QUESTION_ERROR ="You asked the user a question again. Choose another action and use sensible defaults."
SAME_OPTIONS_ERROR = ("Your options meant the same thing in different words. Offer readings that lead to different "
                      "searches, or use a sensible default and query.")
def _compact(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "").casefold())


def _area_asked(area: str, asked: list[str], deadline: float | None) -> bool:
    for value in asked:
        if _compact(value) in _compact(area):
            return True
        if known_area(value, _query_time(deadline)) is False and any(
                place.inside and place.area == area for place in places_called(value)):
            return True
    return False


def _brand_words(words: list[str], asked: list[str]) -> list[str]:
    return [word for word in words if not any(_compact(word) in _compact(area) for area in asked)]


def _asked_centre(asked: list[str], deadline: float | None) -> tuple[float, float] | None:
    for value in asked:
        centre = area_centre(value, deadline) if known_area(value, _query_time(deadline)) else next(
            ((place.latitude, place.longitude) for place in places_called(value) if place.inside), None)
        if centre:
            return centre
    return None


def _branch_areas(found: list[dict[str, Any]], centre: tuple[float, float] | None) -> list[str]:
    def distance(row: dict[str, Any]) -> float:
        if not centre or not isinstance(row.get("latitude"), (int, float)):
            return 0.0
        return math.hypot(row["latitude"] - centre[0], (row["longitude"] - centre[1]) * math.cos(math.radians(centre[0])))

    return list(dict.fromkeys(row["area"] for row in sorted(found, key=distance) if row.get("area")))


# A restaurant named with an area it has no branch in ("Sushi King SS2"): show its closest branches.
def _branch_elsewhere(plan: QueryPlan, deadline: float | None) -> RetrievalResult | None:
    places, asked = plan.intent.get("places") or [], [str(area) for area in plan.intent.get("areas") or []]
    if plan.business or len(places) != 1 or not asked or plan.intent.get("analysis", "none") != "none":
        return None
    # Only when the query returns the named place itself, not places like it ("cafes like ZUS in SS2").
    returned = re.search(r"RETURN\s+(?:DISTINCT\s+)?(\w+)\.restaurant_id", plan.cypher)
    if not returned or not re.search(rf"\b{re.escape(returned.group(1))}\.name\b", plan.cypher):
        return None
    words = _brand_words(places[0], asked)
    found = branches(words, deadline)
    if not found or any(_area_asked(row.get("area") or "", asked, deadline) for row in found):
        return None
    plan = replace(plan, cypher=BRANCHES, parameters={"words": [_compact(word) for word in words]},
                   intent={**plan.intent, "areas": []})
    areas = _branch_areas(found, _asked_centre(asked, deadline))
    if not areas:
        return None
    shown = areas[:MAX_SUGGESTIONS]
    brand = found[0]["brand"]
    note_turn(branch_elsewhere={"place": brand, "asked": asked, "areas": shown, "branches": len(found)})
    rows = _with_restaurant_details([next(row for row in found if row.get("area") == area) for area in shown], deadline)
    city = policy("coverage")["city"]
    where = join_all(tuple(area_label(area) for area in shown))
    message = response("clarify.branch_elsewhere", place=brand, asked=_join(asked), city=city, areas=where) \
        if len(found) <= len(shown) else \
        response("clarify.branches_elsewhere", place=brand, asked=_join(asked), city=city, areas=where, count=len(found))
    return RetrievalResult(status="success", query_plan=plan, records=rows, message=message,
                           map_result=answer_map(plan, rows, area_filter=False, timeout_seconds=_query_time(deadline)))


def _outside_branches(generated: CypherResult, deadline: float | None, replies: dict) -> RetrievalResult | None:
    if len(generated.places) != 1:
        return None
    asked = next((area for area in generated.areas if known_area(area, _query_time(deadline)) is False), None)
    if asked and any(place.inside for place in places_called(asked)):
        return None
    found = branches(_brand_words(list(generated.places[0]), list(generated.areas)), deadline)
    areas = [short_area(area) for area in _branch_areas(found, None)][:MAX_SUGGESTIONS]
    if not areas:
        return None
    brand = found[0]["brand"]
    replies["quick_replies"] = [response("coverage.branch_reply", place=brand, area=area) for area in areas]
    city = policy("coverage")["city"]
    message = response("coverage.outside_branch", city=city, asked=asked, place=brand, areas=join_all(tuple(areas))) \
        if asked \
        else _friendly_reason(generated.reply)
    return RetrievalResult(status="unsupported", query_plan=QueryPlan(), message=message)


# Settles the places a question names before any search or analysis: (plan, note) or a reply.
def _resolve_places(plan: QueryPlan, named, picked: dict | None, generate: Callable[..., CypherResult],
                    user_query: str, conversation_context: str, location_context: str, deadline: float | None,
                    replies: dict, may_clarify: bool, loosened_plan: QueryPlan | None,
                    shown: tuple[str, ...]) -> tuple[QueryPlan, str | None] | RetrievalResult:
    place_note = None
    # A picked option is exact; a loosened rerun keeps its places.
    settled = picked or loosened_plan is not None
    if named and not settled:
        note_turn(gazetteer={"name": named[0], "places": [place.name for place in named[1]], "decision": "first call"})
        plan, place_note = place_resolution.searched_place(plan, *named, deadline)
    # The lookup can catch part of the name ("bandar damansara" of "bandar damansara perdana"), so the area the
    # model wrote is looked up too.
    if not settled and not place_note:
        placed = place_resolution.from_model_area(plan, generate, user_query, conversation_context, deadline, replies,
                                                  may_clarify, resolved=named[0] if named else None)
        if isinstance(placed, Clarification):
            return _ask(replies, placed)
        if isinstance(placed, RetrievalResult):
            return placed
        if placed is not None:
            plan, place_note = _only_places_the_user_named(placed[0], shown, user_query, conversation_context), placed[1]
    plan = place_resolution.with_picked(plan, picked) if picked else place_resolution.exact_area_filters(plan)
    if may_clarify and loosened_plan is None:
        asked = clarification.before_search(plan, coordinates_from_context(location_context) is not None, deadline,
                                            user_query)
        if asked:
            return _ask(replies, asked)
    return plan, place_note


# The user's own position when the search is around it and it is outside the city.
def _user_outside(plan: QueryPlan, search_point: Where | None, location_context: str) -> Place | None:
    user = coordinates_from_context(location_context)
    if search_point or not user or not re.search(r"\$latitude\b", plan.cypher):
        return None
    position = located(user["latitude"], user["longitude"])
    return position if position.inside is False else None


def _with_note(result: RetrievalResult, note: str | None) -> RetrievalResult:
    if not note or result.status != "success":
        return result
    return replace(result, message=lead_with(note, result.message))


# Every clarifying question goes through here, so the turn log says which check asked it. A question about which
# places to search around keeps the query, so the reply needs no second model call.
def _ask(replies: dict, asked: Clarification, plan: QueryPlan | None = None) -> RetrievalResult:
    note_turn(clarification=f"{asked.kind}: {asked.check}")
    saved = {"plan": {"cypher": plan.cypher, "parameters": plan.parameters, "intent": plan.intent,
                      "business": plan.business, "result_limit": plan.result_limit,
                      "requested_fields": list(plan.requested_fields)}} \
        if plan and any(meaning.get("centres") for meaning in asked.meanings.values()) else {}
    replies["pending"] = {**asked.pending(), **saved}
    return _clarification(replies, asked.question, asked.options)


def saved_plan(pending: object) -> QueryPlan | None:
    saved = pending.get("plan") if isinstance(pending, dict) else None
    try:
        return QueryPlan(cypher=str(saved["cypher"]), parameters=dict(saved["parameters"]), intent=dict(saved["intent"]),
                         business=saved.get("business") is True, result_limit=int(saved["result_limit"]),
                         requested_fields=tuple(saved.get("requested_fields") or ())) if saved else None
    except (KeyError, TypeError, ValueError):
        return None


def _clarification(replies: dict, question: str, options: tuple[str, ...] | list[str]) -> RetrievalResult:
    replies["quick_replies"] = list(options)
    return RetrievalResult(status="clarification_required", query_plan=QueryPlan(),
                           message=question)


SYSTEM_PHRASES = ((re.compile(r"\s+(?:in|from) (?:the|this|my|our) (?:database|dataset|data)\b", re.IGNORECASE), ""),
                  (re.compile(r"\b(?:the|this|my|our) (?:database|dataset|data)\b", re.IGNORECASE), "my information"),
                  (re.compile(r"\bqueries\b", re.IGNORECASE), "searches"),
                  (re.compile(r"\bquery\b", re.IGNORECASE), "search"))
UNSUPPORTED_REQUEST = response("errors.unsupported_request")


def _friendly_reason(reason: str | None) -> str:
    if not reason:
        return response("errors.outside")
    if TECHNICAL_WORDS.search(reason):
        return UNSUPPORTED_REQUEST
    for pattern, replacement in SYSTEM_PHRASES:
        reason = pattern.sub(replacement, reason)
    return reason


OPEN_FIRST_POOL = 2
OPEN_FIRST = {True: 0, None: 1, False: 2}


def _open_first(row: dict[str, Any]) -> int:
    return OPEN_FIRST.get(row.get("open_now"), 1)


# Open places move up, but never above an exact match or a better fit.
def _open_first_ranked(row: dict[str, Any]) -> tuple[bool, int, bool]:
    return bool(row.get("alternative")), -(row.get("fit_tier") or 0), row.get("open_now") is not True


# Open places go first unless the user plans for later or another day.
def _prefers_open(plan: QueryPlan) -> bool:
    planning = plan.intent.get("time") == "later" or plan.intent.get("day", "today") != "today"
    return not (planning or RESTAURANT_DETAILS_FIELD in plan.requested_fields
                or len(named_places(plan)) >= 2)


COMPETITOR_WORDS = re.compile(r"\bcompet\w*|\brivals?\b", re.IGNORECASE)


# The query's own default order (by rating, or none at all); any other order, such as closing time, is the user's.
RATING_ORDER = re.compile(r"\bORDER\s+BY\s+(?:coalesce\(\s*)?\w+\.(?:rating_score|average_rating|total_reviews)\b",
                          re.IGNORECASE)
RATED_FIRST = re.compile(r"\bORDER\s+BY\s+(?:coalesce\(\s*)?\w+\.(?:rating_score|average_rating)\b", re.IGNORECASE)


def _rating_order(cypher: str) -> bool:
    return bool(RATING_ORDER.search(cypher) or not re.search(r"\bORDER\s+BY\b", cypher, re.IGNORECASE))


# A meal request leaves out dessert, drink and bakery places (policy "meals").
def _meal_only(plan: QueryPlan, intent: Any) -> bool:
    settings = policy("meals")
    if plan.business or RESTAURANT_DETAILS_FIELD in plan.requested_fields or not returns_restaurants(plan.cypher):
        return False
    if plan.intent.get("meal") is not True:
        return False
    if intent is not None and intent.category in settings["unless_category"]:
        return False
    return not any(f"'{kind}'" in plan.cypher for kind in settings["not_meals"])


def _serves_meals(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    excluded = set(policy("meals")["not_meals"])
    kept = [row for row in rows if row.get("restaurant_type") not in excluded]
    if len(kept) < len(rows):
        kg_debug("Left out places that do not serve meals", [row.get("restaurant_name") for row in rows
                                                             if row not in kept])
    return kept


# Cafes come after the other meal places, so a coffee chain never leads a dinner list; the order is kept otherwise.
def _meal_places_first(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    later = set(policy("meals")["only_if_needed"])
    return sorted(rows, key=lambda row: row.get("restaurant_type") in later)


# A Korean restaurant does not compete with a drinks shop that also carries the Korean tag.
def _meal_competitors(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    excluded = set(market_settings()["not_restaurant_competitors"])
    kept = [row for row in rows if row.get("restaurant_type") not in excluded]
    return kept or rows


def _meal_counted(plan: QueryPlan, rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str | None]:
    match = COUNT_RETURN.search(plan.cypher)
    if not (plan.business and plan.intent.get("meal") is True and match and len(rows) == 1):
        return rows, None
    places, column = rows[0].get("counted_places") or [], match[2]
    kept = _meal_competitors(places)
    if not places or len(kept) == len(places) or rows[0].get(column) != len(places):
        return rows, None
    left = [place for place in places if place not in kept]
    note_turn(meal_competitors={"counted": len(places), "kept": len(kept)})
    names = join_all(tuple(f"{place['restaurant_name']} ({type_name(place.get('restaurant_type')).lower()})"
                           for place in left))
    return [{**rows[0], column: len(kept), "counted_places": kept}], \
        response("analyst.not_meal_competitors", names=names)
