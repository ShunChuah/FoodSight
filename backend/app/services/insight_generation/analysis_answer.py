import json
import re
from collections import Counter
from functools import lru_cache
from typing import Any, Callable

from ...contracts import AnswerResult
from ..query_generation.cypher_generation import load_vocabulary
from ..shared.config import policy
from ..shared.diagnostics import kg_debug
from ..shared.progress import TurnCancelled
from ..shared.messages import response
from .analysis_method import analysis_method
from .answer_checks import _checked_payload, _numbers
from .answer_evidence import _business_evidence, _group_evidence
from .answer_model import _model_answer
from .answer_prompts import ANALYSIS_FORMAT, ANALYST_INSTRUCTIONS, AREAS_FORMAT, REVIEWS_FORMAT
from .answer_text import (TIER_WORDS, _earlier_chat, _sentence, _text_of, _without_markers, advice_lines, area_label,
                          clean_opening, lead_with)
from .graph_query import COMPETITOR_WORDS
from .graph_reads import reviewed_place
from .presentation import distance_label, money_label
from .study_answer import _study_evidence, render_area_analysis

ANALYSIS_OPENINGS = {"areas": "Here are the areas I'd shortlist, best first.",
                     "groups": "Here's what the available records show.",
                     "restaurants": "Here's how these places compare.",
                     "reviews": "Here's what the available reviews show."}
HIDDEN_COLUMNS = {"restaurant_id", "anchor_id", "competitor_ids", "position", "latitude", "longitude",
                  "main_competitors", "compared_with_pj", "counted_places", "currency", "weekly_hours", "hours"}
COLUMN_NAMES = {"area_name": "Area", "all_restaurants": "Restaurants", "avg_rating": "Average rating",
                "average_rating": "Average rating", "avg_meal_price": "Average meal price",
                "average_price": "Average meal price", "average_meal_price": "Average meal price",
                "share_pct": "Share", "pj_share_pct": "PJ share", "review_count": "Reviews",
                "total_reviews": "Reviews", "price_tier": "Price tier",
                "density_score": "Restaurants per km²", "restaurants_per_km2": "Restaurants per km²"}


def _hidden(key: str) -> bool:
    return key in HIDDEN_COLUMNS or key == "id" or key.endswith(("_id", "_ids"))


def _record(value: Any) -> bool:
    return isinstance(value, dict) or (isinstance(value, list) and any(isinstance(item, dict) for item in value))


NOT_A_COUNT = re.compile(r"pct|share|rating|price|spend|avg|average|per_|ratio|rate|stars", re.IGNORECASE)


# The model writes the answer and the recommendation (and review themes); the code writes the figures, so every
# number is exact.
def _analysis(user_query: str, rows: list[dict[str, Any]], note: str | None, conversation_context: str,
              deadline: float | None, kind: str, on_answer: Callable[[str], None] | None = None,
              business: bool = True, counted: str = "", places: tuple[str, ...] = ()) -> AnswerResult:
    # A diner's count or review summary gets the figures, not business advice.
    diner = not business and kind in ("groups", "reviews")
    place = reviewed_place(rows, deadline) if kind == "reviews" else None
    fallback = render_area_analysis(rows) if kind == "areas" else render_analysis(rows, kind, question=user_query,
                                                                                    diner=diner, place=place)
    if note:
        fallback = lead_with(note, fallback)
    areas = kind == "areas"
    if areas:
        evidence = _study_evidence(rows)
    else:
        evidence = [{re.sub(r"\bpj\b", "PJ", key.replace("_pct", " %").replace("_", " ")): _plain_value(value)
                     for key, value in (_business_evidence(row) if row.get("restaurant_name")
                                        else _group_evidence(row)).items() if not _hidden(key) and not _record(value)}
                    for row in rows]
    if not areas and not any(evidence):
        # Only ids came back, so the model would write about missing records.
        kg_debug("No evidence for the analysis", rows)
        return AnswerResult(status="fallback", text=response("errors.no_results"))
    sample = _review_sample(rows) if kind == "reviews" else ""
    highlights = _competitor_highlights(rows) if kind == "restaurants" else []
    shown = f"The app shows what stands out: {json.dumps(highlights, ensure_ascii=False)}\n\n" if highlights else ""
    audience = "The user is a diner, not a business: set recommendation to \"\".\n\n" if diner else ""
    # Column names alone can mislead (a count may already be only places with delivery, reviews only Japanese ones).
    how = f"How the figures were selected (never mention this):\n{counted.strip()}\n\n" if counted else ""
    prompt = _earlier_chat(conversation_context) + audience + f"Latest question: {user_query}\n\n{sample}{shown}{how}Evidence:\n" + \
        "\n".join((f"[A{index}] " if areas else "- ") + json.dumps(item, ensure_ascii=False, default=str)
                  for index, item in enumerate(evidence, 1))
    known = _numbers(prompt.replace(how, "") if how else prompt)  # the query's own numbers are not evidence
    try:
        if areas:
            render = lambda payload: render_area_analysis(  # noqa: E731
                rows, _checked_payload(payload, known) or {"answer": ""})
            partial = lambda payload: render_area_analysis(  # noqa: E731
                rows, _checked_payload(payload, known, streaming=True) or {"answer": ""}, partial=True)
            output_format = AREAS_FORMAT
        else:
            render = lambda payload: render_analysis(  # noqa: E731
                rows, kind, _checked_payload(payload, known) or {"answer": ""}, user_query, diner, place)
            partial = lambda payload: render_analysis(  # noqa: E731
                rows, kind, _checked_payload(payload, known, streaming=True) or {"answer": ""}, user_query, diner,
                place)
            output_format = REVIEWS_FORMAT if kind == "reviews" else ANALYSIS_FORMAT
        answer = _model_answer(prompt, ANALYST_INSTRUCTIONS + "\n\n" + output_format, deadline, render, partial,
                               note, on_answer)
        if answer is None:
            return AnswerResult(status="fallback", text=fallback, places=places)
    except TurnCancelled:
        raise
    # Any failure while writing still shows the places found, written out without the model.
    except Exception as exc:
        kg_debug("Answer used the written-out fallback", {"reason": f"{type(exc).__name__}: {exc}"})
        return AnswerResult(status="fallback", text=fallback, places=places)
    answer = _without_markers(answer)
    return AnswerResult(status="success", text=lead_with(note, answer), used_llm=True,
                        places=places)


# The briefing: the answer, one block of figures (a competitor table, review themes or key figures), what stands out,
# then the recommendation.
def render_analysis(rows: list[dict[str, Any]], kind: str, payload: dict | None = None, question: str = "",
                    diner: bool = False, place: dict[str, Any] | None = None) -> str:
    if payload is not None and not _text_of(payload.get("answer")):
        raise ValueError("invalid_response_json")
    payload = payload or {}
    answer = _text_of(payload.get("answer"))
    if answer and kind == "reviews":
        answer = _sampled(answer, rows)
    lines = []
    if kind == "reviews" and place:
        lines += [_place_header(place), ""]
    lines.append(clean_opening(answer) if answer else ANALYSIS_OPENINGS[kind])
    if kind == "reviews":
        lines += _theme_table(payload.get("themes"), _review_count(rows))
        places = list({row.get("restaurant_id", row["restaurant_name"]): row for row in rows
                       if row.get("restaurant_name")}.values())
        if len(places) >= 2:
            lines += _competitor_block(places, question, highlights=False)
    elif kind == "restaurants":
        lines += _competitor_block(rows, question)
    else:
        # One number ("SS 2 has 56 restaurants") is the opening sentence itself; a table of it would only repeat it.
        figures = [] if answer and _one_number(rows, kind) else _figures(rows)
        if figures and not figures[0].startswith("|"):
            figures = [line for line in figures if not _stated(line, answer)]
        if figures:
            table = figures[0].startswith("|")
            lines += ["", f"**{response('analyst.key_figures')}**", *([""] if table else []),
                      *(figures if table else [f"- {line}" for line in figures])]
        counted = rows[0].get("counted_places") if len(rows) == 1 else None
        if counted:
            total = next((value for key, value in rows[0].items() if not _hidden(key)
                          and isinstance(value, int) and not isinstance(value, bool)), len(counted))
            # The map shows every counted place; the answer names a few.
            counted = counted[:policy("market_mix")["table_rows"]]
            title = (response("analyst.counted_all") if total <= len(counted)
                     else response("analyst.counted_places", count=f"{total:,}"))
            lines += _competitor_block(counted, question, title=title, highlights=False)
    lines += analysis_method(rows, kind)
    if not diner and _text_of(payload.get("recommendation")):
        lines += advice_lines(_sentence(_text_of(payload["recommendation"])), payload)
    return "\n".join(lines)


def _stated(figure: str, answer: str) -> bool:
    numbers = re.findall(r"\d[\d,]*(?:\.\d+)?", figure.partition(": ")[2])
    said = {number.replace(",", "") for number in re.findall(r"\d[\d,]*(?:\.\d+)?", answer)}
    return bool(numbers) and all(number.replace(",", "") in said for number in numbers)


def _one_number(rows: list[dict[str, Any]], kind: str) -> bool:
    numbers = [value for key, value in (rows[0].items() if len(rows) == 1 else ())
               if not _hidden(key) and isinstance(value, (int, float)) and not isinstance(value, bool)]
    return kind == "groups" and len(rows) == 1 and len(numbers) == 1


# --- competitors and other place comparisons -------------------------------------------------------------------

def _rated(row: dict[str, Any]) -> bool:
    return isinstance(row.get("average_rating"), (int, float))


def _competitor_block(rows: list[dict[str, Any]], question: str, title: str = "",
                      highlights: bool = True) -> list[str]:
    title = title or (response("analyst.competitors") if COMPETITOR_WORDS.search(question) or any(
        "anchor_id" in row or "competitor_of" in row for row in rows) else response("analyst.compared"))
    rated = [row for row in rows if _rated(row)] or rows
    distance = any(distance_label(row.get("distance_m")) for row in rated)
    head = ["Place", "Area", "Rating", "Reviews", "Price"] + (["Distance"] if distance else [])
    body = [[row["restaurant_name"], row.get("branches") or (area_label(row["area"]) if row.get("area") else "–"),
             f"{row['average_rating']:.1f}" if _rated(row) else "–",
             f"{row['review_count']:,}" if isinstance(row.get("review_count"), int) else "–",
             money_label(row["average_price"], "MYR") if isinstance(row.get("average_price"), (int, float)) else "–"]
            + ([distance_label(row.get("distance_m")) or "–"] if distance else []) for row in rated]
    lines = ["", f"**{title}**", "", "| " + " | ".join(head) + " |",
             "|---|---|" + "---:|" * (len(head) - 2), *("| " + " | ".join(cells) + " |" for cells in body)]
    unrated = [row for row in rows if row not in rated]
    if unrated:
        lines += ["", response("analyst.unrated", names=", ".join(
            row["restaurant_name"] + (f" in {area_label(row['area'])}" if row.get("area") else "") for row in unrated))]
    stands_out = _competitor_highlights(rows) if highlights else []
    if stands_out:
        lines += ["", f"**{response('analyst.stands_out')}**", *(f"- {line}" for line in stands_out)]
    return lines


# Worked out from the rows: where they cluster, the price band and the review leader.
def _competitor_highlights(rows: list[dict[str, Any]]) -> list[str]:
    if len(rows) < 3:
        return []
    lines = []
    areas = Counter(area_label(row["area"]) for row in rows if row.get("area"))
    if areas:
        area, count = areas.most_common(1)[0]
        if count >= 2 and len(areas) > 1:
            ratings = [row["average_rating"] for row in rows if _rated(row) and row.get("area")
                       and area_label(row["area"]) == area]
            rated = (f", rated {min(ratings):.1f} to {max(ratings):.1f}" if ratings and min(ratings) != max(ratings)
                     else f", all rated {ratings[0]:.1f}" if len(ratings) == count else "")
            lines.append(f"**{area}:** {count} of the {len(rows)} places{rated}.")
    prices = sorted(row["average_price"] for row in rows if isinstance(row.get("average_price"), (int, float)))
    if len(prices) >= 2 and prices[0] != prices[-1]:
        lines.append(f"**Price band:** {money_label(prices[0], 'MYR')} to {money_label(prices[-1], 'MYR')} per person.")
    reviewed = [row for row in rows if isinstance(row.get("review_count"), int)]
    if len(reviewed) >= 2:
        leader = max(reviewed, key=lambda row: row["review_count"])
        lines.append(f"**Most reviewed:** {leader['restaurant_name']}, {leader['review_count']:,} reviews.")
    return lines


# --- reviews ----------------------------------------------------------------------------------------------------

def _place_header(place: dict[str, Any]) -> str:
    facts = [area_label(place["area"])] if place.get("area") else []
    if _rated(place):
        facts.append(f"rated {place['average_rating']:.1f}" + (
            f" from {place['review_count']:,} Google reviews" if isinstance(place.get("review_count"), int) else ""))
    if isinstance(place.get("average_price"), (int, float)):
        facts.append(f"around {money_label(place['average_price'], 'MYR')} per person")
    return f"**{place['restaurant_name']}**" + (": " + ", ".join(facts) + "." if facts else "")


def _tone(tone: str) -> str:
    return (response("analyst.tone_praise") if tone == "praise" else response("analyst.tone_complaint")
            if tone == "complaint" else response("analyst.tone_mixed") if tone == "mixed" else "–")


# The model's themes, as a table; counts are kept within the sample, and a theme with no count is left out.
def _theme_table(themes: Any, sample: int) -> list[str]:
    rows = []
    for item in themes if isinstance(themes, list) else []:
        if not isinstance(item, dict) or not _text_of(item.get("theme")):
            continue
        count = item.get("reviews")
        if not isinstance(count, int) or isinstance(count, bool) or count < 1:
            continue
        tone = str(item.get("tone") or "").lower()
        rows.append((_text_of(item["theme"]).rstrip("."), min(count, sample),
                     _tone(tone)))
    if not rows:
        return []
    rows.sort(key=lambda row: -row[1])
    return ["", f"**{response('analyst.themes')}**", "", "| Theme | Reviews | Tone |", "|---|---:|---|",
            *(f"| {theme[:1].upper() + theme[1:]} | {count} of {sample} | {tone} |" for theme, count, tone in rows)]


def _sentiments(rows: list[dict[str, Any]]) -> Counter:
    return Counter(str(value).lower() for row in rows
                   for value in (row["sentiment"] if isinstance(row.get("sentiment"), list) else [row.get("sentiment")])
                   if isinstance(value, str) and value)


def _sampled(answer: str, rows: list[dict[str, Any]]) -> str:
    if answer.lower().startswith(("in the", "across the", "among the")):
        return answer
    sentiments = _sentiments(rows)
    kind = f" {next(iter(sentiments))}" if len(sentiments) == 1 else ""
    mix = " (" + ", ".join(f"{count} {name}" for name, count in sentiments.most_common()) + ")" \
        if len(sentiments) > 1 else ""
    text = re.sub(r"\b(?:most often|mostly|usually|generally|most commonly)\s+(?=complain|mention|praise|say|like)",
                  "", answer, flags=re.IGNORECASE)
    text = re.sub(r"^(?:most\s+)?(?:customers|people|diners)\b", "reviewers", text, flags=re.IGNORECASE)
    return f"In the {_review_count(rows)} available{kind} reviews{mix}, {text[:1].lower() + text[1:]}"


def _review_sample(rows: list[dict[str, Any]]) -> str:
    sentiments = Counter(str(row.get("sentiment") or "unknown").lower() for row in rows if _review_count([row]))
    mix = "all " + next(iter(sentiments)) if len(sentiments) == 1 else ", ".join(
        f"{count} {name}" for name, count in sentiments.most_common())
    return f"Review sample: {_review_count(rows)} reviews, {mix}.\n\n"


# A place the query joined with no review is not a review.
def _review_count(rows: list[dict[str, Any]]) -> int:
    texts = [value for row in rows for value in (row["review"] if isinstance(row.get("review"), list)
                                                 else [row.get("review")])]
    return sum(1 for text in texts if isinstance(text, str) and text.strip()) if any("review" in row for row in rows) \
        else len(rows)


# --- counts, shares and averages of groups ----------------------------------------------------------------------

def _figures(rows: list[dict[str, Any]]) -> list[str]:
    table = _group_table(rows)
    if table:
        return table
    columns = [key for key in rows[0] if not _hidden(key) and not _record(rows[0].get(key))]
    label = columns[0] if columns and isinstance(rows[0].get(columns[0]), str) else None
    if len(rows) == 1:
        return [f"{_column_name(key)}: {_cell(key, rows[0][key])}" for key in columns
                if rows[0].get(key) not in (None, "", [])]
    figures = []
    for row in rows:
        values = ", ".join(_figure(key, row[key]) for key in columns
                           if key != label and row.get(key) not in (None, "", []))
        name = _cell(label, row[label]) if label and row.get(label) else ""
        figures.append(f"**{name[:1].upper() + name[1:]}:** {values}" if name else values)
    return [figure for figure in figures if figure]


# Counts, shares and averages as a table: one column per area or group (and PJ overall when the rows carry PJ
# figures) for a few rows, one row per group for more. None when the rows are not a group comparison.
def _names(value: Any) -> bool:
    return isinstance(value, str) or (isinstance(value, list) and bool(value)
                                      and all(isinstance(item, str) for item in value))


# The row label is the first text column that tells the rows apart, and may be a list of names ("PJU 3, PJU 5").
def _group_table(rows: list[dict[str, Any]]) -> list[str] | None:
    columns = [key for key in rows[0] if not _hidden(key)
               and (not isinstance(rows[0].get(key), (dict, list)) or _names(rows[0].get(key)))]
    named = [key for key in columns if _names(rows[0].get(key))]
    # A name every row shares (all "SS 2") does not tell the rows apart, so the next one labels them.
    label = next((key for key in named if len({str(row.get(key)) for row in rows}) > 1), named[0] if named else None)
    shared = set(named[:named.index(label)]) if label else set()
    metrics = [key for key in columns if key != label and key not in shared and not isinstance(rows[0].get(key), list)]
    if not label or not metrics:
        return None
    rows = [row for row in rows if row.get(label) not in (None, "", [])] or rows

    def name(value: Any) -> str:
        text = ", ".join(area_label(item) for item in value) if isinstance(value, list) else \
            area_label(value) if label == "area_name" else _cell(label, value)
        return text[:1].upper() + text[1:]

    names = [name(row[label]) if row.get(label) else "" for row in rows]
    if len(rows) > 4:
        table = ["| " + _column_name(label) + " | " + " | ".join(_column_name(key) for key in metrics) + " |",
                 "|---|" + "---:|" * len(metrics)]
        return table + ["| " + name + " | " + " | ".join(_cell(key, row.get(key)) if row.get(key) is not None
                                                     else "–" for key in metrics) + " |"
                        for name, row in zip(names, rows)]
    pj = {key[3:]: key for key in metrics if key.startswith("pj_")}
    shown = [key for key in metrics if not key.startswith("pj_")] + [key for key in pj.values() if key[3:] not in metrics]
    header = names + (["PJ overall"] if pj else [])
    table = ["| Metric | " + " | ".join(header) + " |", "|---|" + "---:|" * len(header)]
    for key in shown:
        own = key.startswith("pj_")
        cells = ["–" if own or rows[i].get(key) is None else _cell(key, rows[i][key]) for i in range(len(rows))]
        if pj:
            source = key if own else pj.get(key)
            cells.append(_cell(source, rows[0][source]) if source and rows[0].get(source) is not None else "–")
        table.append(f"| {_column_name(key[3:] if own else key)} | " + " | ".join(cells) + " |")
    return table


def _column_name(key: str) -> str:
    if key in COLUMN_NAMES:
        return COLUMN_NAMES[key]
    words = re.sub(r"_pct$", "", key).replace("avg_", "average_").replace("_", " ")
    words = re.sub(r"\bpj\b", "PJ", words)
    return words[:1].upper() + words[1:]


def _figure(key: str, value: Any) -> str:
    name = _column_name(key)
    first = name.split(" ")[0]
    if not (first.isupper() or first.lower() in _proper_words()):
        name = name[:1].lower() + name[1:]
    if isinstance(value, int) and not isinstance(value, bool) and not NOT_A_COUNT.search(key):
        return f"{value:,} {name}"
    return f"{name} {_cell(key, value)}"


def _cell(key: str, value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return ", ".join(_cell(key, item) for item in value if item not in (None, ""))
    if isinstance(value, (int, float)):
        if "pct" in key or "share" in key:
            return f"{value:g}%"
        if "price" in key or "spend" in key:
            return money_label(value, "MYR") or str(value)
        if "rating" in key or key == "stars":
            return f"{value:.1f}"
        return f"{int(value):,}" if float(value).is_integer() else f"{value:,.1f}"
    if key in ("price_tier", "tier"):
        return TIER_WORDS.get(str(value), str(value))
    return str(_plain_value(value))


def _plain_value(value: Any) -> Any:
    if isinstance(value, str) and value in load_vocabulary()["columns"]["restaurant.business_status"]["values"]:
        return value.replace("_", " ").capitalize()
    return value


@lru_cache(maxsize=1)
def _proper_words() -> frozenset[str]:
    columns = load_vocabulary()["columns"]
    return frozenset(value.split(" ")[0].lower() for column in ("cuisine.name", "cuisine.category")
                     for value in columns[column]["values"])
