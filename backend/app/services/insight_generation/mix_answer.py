# Mix, what-to-open and pricing answers. The app writes every figure, table and comparison; the model writes only
# the opening answer, one reason per top concept and the recommendation.

import json
import re
from typing import Any, Callable

from ...contracts import AnswerResult
from ..shared.diagnostics import kg_debug
from ..shared.progress import TurnCancelled
from .answer_checks import _checked_payload, _numbers
from .answer_model import _model_answer
from .answer_prompts import ANALYST_INSTRUCTIONS, MIX_FORMAT
from ..query_generation.cypher_generation import RECOMMENDATION
from .market_mix import MANY_VALUES, NOT_KNOWN
from .answer_text import _earlier_chat, _sentence, _text_of, _without_markers, area_label, clean_opening
from .study_answer import _money

# Each mix dimension's heading and first column.
DIMENSIONS = {"type": ("Restaurant types", "Type"), "cuisine": ("Cuisines", "Cuisine"),
              "business_style": ("Chains and independents", "Ownership"), "price_tier": ("Price tiers", "Price tier"),
              "halal": ("Halal status", "Halal status"), "target_segment": ("Customer groups", "Customer group"),
              "service_style": ("Service styles", "Service style"), "ambiance": ("Atmosphere", "Atmosphere")}
MANY_NOTE = "A place can belong to more than one group here, so the shares can add up to more than 100%."


def _among(rows: list[dict[str, Any]]) -> str:
    category = rows[0].get("category")
    terms = (RECOMMENDATION["categories"].get(category) or {}).get("terms") or []
    return f" among {terms[1] if len(terms) > 1 else category}" if category else ""


# The app's own labels and bare figures in brackets ("(role Top opportunity)", "(823 typical)") never reach the reader.
MARKET_HEDGE = "based on the available market data"
LEAKED = re.compile(r"\s*\((?:role|signal)\b[^)]*\)|\s*\(\d[\d,.]*(?:\s+typical)?\)", re.IGNORECASE)


def _plain_words(text: str) -> str:
    return LEAKED.sub("", text)


def _where(rows: list[dict[str, Any]]) -> str:
    return area_label(rows[0]["area_name"]) if rows[0].get("area_name") else "Petaling Jaya"


def _pct(value: Any) -> str:
    return f"{value:g}%" if isinstance(value, (int, float)) else "N/A"


def _cell(value: Any, text: Callable[[Any], str]) -> str:
    return text(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else "N/A"


# With unknown values in an area, shares are shown among the places whose value is known, the same basis the
# comparison with PJ uses, so the table never contradicts "What stands out"; the unknowns are stated once below it.
def _mix_table(rows: list[dict[str, Any]], first: str) -> list[str]:
    area = bool(rows[0].get("area_name"))
    unknown = next((row for row in rows if row["group"] == NOT_KNOWN and row["places"]), None) if area else None
    columns = [(first, lambda row: row["group"]),
               ("Places", lambda row: str(row["places"]))]
    if unknown:
        columns += [("Share of known", lambda row: _pct(row.get("known_share_pct")) if row is not unknown else "–"),
                    ("Across PJ, of known", lambda row: _pct(row.get("pj_known_share_pct")) if row is not unknown
                     else "–")]
    else:
        columns.append(("Share", lambda row: _pct(row["share_pct"])))
    if area and not unknown:
        columns.append(("Share across PJ", lambda row: _pct(row.get("pj_share_pct"))))
    columns.append(("Average rating", lambda row: _cell(row.get("average_rating"), lambda value: f"{value:.1f}")))
    if area:
        columns.append(("Rating across PJ", lambda row: _cell(row.get("pj_average_rating"), lambda value: f"{value:.1f}")))
    columns.append(("Average price", lambda row: _cell(row.get("average_price"), _money)))
    table = ["| " + " | ".join(name for name, _ in columns) + " |",
             "|---|" + "---:|" * (len(columns) - 1),
             *("| " + " | ".join(text(row) for _, text in columns) + " |" for row in rows)]
    if unknown:
        total = rows[0]["area_restaurants"]
        table += ["", f"Shares are among the {total - unknown['places']:,} places with a known {first.lower()}. "
                      f"{unknown['places']:,} of {total:,} ({_pct(unknown['share_pct'])}) are not known, against "
                      f"{_pct(unknown.get('pj_share_pct'))} across PJ."]
    return table


# What stands out, worked out from the figures: the biggest differences from PJ in percentage points (among groups
# with at least 3 places), and common kinds that are missing.
def mix_highlights(rows: list[dict[str, Any]]) -> list[str]:
    where, present = _where(rows), [row for row in rows if row["places"] and row["group"] != NOT_KNOWN]
    if not present:
        return []
    # The table already shows each group; these are only the differences from PJ worth reading first.
    lines: list[str] = []
    if not rows[0].get("area_name"):
        return lines
    # Differences among places with a known value, so patchy listings never read as a real gap.
    def difference(row: dict[str, Any]) -> float:
        return row["known_share_pct"] - row["pj_known_share_pct"]

    known = [row for row in present if row.get("known_share_pct") is not None and row.get("pj_known_share_pct") is not None]
    above = max((row for row in known if row["places"] >= 3), key=difference, default=None)
    if above and "more common" in (above.get("compared_with_pj") or ""):
        lines.append(f"{above['group']} is {above['compared_with_pj']}.")
    below = min(known, key=difference, default=None)
    if below and "less common" in (below.get("compared_with_pj") or ""):
        lines.append(f"{below['group']} is {below['compared_with_pj']}.")
    missing = [row for row in rows if not row["places"] and row["group"] != NOT_KNOWN][:3]
    if missing:
        names = [row["group"].lower() for row in missing]
        lines.append(f"There is no {', '.join(names[:-1]) + ' or ' + names[-1] if len(names) > 1 else names[0]} in "
                     f"{where} yet, though {'it is' if len(missing) == 1 else 'each is'} common across PJ.")
    return lines


def _concept_bullets(row: dict[str, Any], where: str) -> list[str]:
    lines = []
    if row["places"]:
        lines.append(f"- **Supply:** {row['places']} {'place' if row['places'] == 1 else 'places'} in {where} "
                     f"({_pct(row['share_pct'])}), against {_pct(row['pj_share_pct'])} across PJ.")
    else:
        lines.append(f"- **Supply:** none in {where} yet, against {_pct(row['pj_share_pct'])} of places across PJ.")
    if row.get("pj_median_reviews") and row.get("all_median_reviews"):
        lines.append(f"- **Interest:** a typical {row['group']} place across PJ has {row['pj_median_reviews']:,} Google "
                     f"reviews, against {row['all_median_reviews']:,} for all places.")
    local = []
    if row.get("average_rating") is not None:
        local.append(f"rated {row['average_rating']:.1f} on average")
    price = _money(row.get("average_price") if row["places"] else row.get("pj_average_price"))
    if price:
        local.append(f"around {price} per person" + ("" if row["places"] else " across PJ"))
    if local:
        lines.append(f"- **Benchmark:** {', '.join(local)}.")
    if row.get("existing"):
        lines.append(f"- **Existing competitors:** {' and '.join(row['existing'])}.")
    return lines


def _concept_table(rows: list[dict[str, Any]]) -> list[str]:
    where = _where(rows)
    head = f"| Cuisine | Places in {where} | Share | Share across PJ | Typical reviews (PJ) | Signal |"
    return [head, "|---|---:|---:|---:|---:|---|",
            *(f"| {row['group']} | {row['places']} | {_pct(row['share_pct'])} | {_pct(row['pj_share_pct'])} | "
              f"{_cell(row.get('pj_median_reviews'), lambda value: f'{value:,}')} | {row.get('signal') or 'N/A'} |"
              for row in rows)]


def _default_answer(rows: list[dict[str, Any]]) -> str:
    where = _where(rows)
    if rows[0]["analysis"] == "compare_areas":
        return f"Here is how the areas compare on {_focus_text(rows)}."
    if rows[0]["analysis"] == "pricing":
        return f"Here is how the competitors in {where} price, based on {rows[0]['competitors_here']:,} of them."
    if rows[0]["analysis"] != "what_to_open":
        return f"Here is the mix of places in {where}."
    top = [row["group"] for row in rows if row.get("role") == "Top opportunity"]
    return (f"Based on the available market data, the clearest openings in {where} are "
            + (", ".join(top[:-1]) + " and " + top[-1] if len(top) > 1 else top[0]) + "." if top
            else f"Based on the available market data, no concept stands out clearly in {where}.")


def render_mix(rows: list[dict[str, Any]], payload: dict | None = None, business: bool = True,
               partial: bool = False) -> str:
    if payload is not None and not _text_of(payload.get("answer")):
        raise ValueError("invalid_response_json")
    payload = payload or {}
    answer = _plain_words(_text_of(payload.get("answer")))
    if answer and not answer.lower().startswith("based on the available market data"):
        answer = clean_opening(answer)
    # The hedge opens the answer once; a second "Based on the available market data, " is dropped.
    first_hedge = answer.lower().find(MARKET_HEDGE)
    if first_hedge >= 0:
        cut = first_hedge + len(MARKET_HEDGE)
        rest = re.sub(rf"(?<=[.!?] ){re.escape(MARKET_HEDGE)},?\s*(\w)", lambda found: found[1].upper(), answer[cut:],
                      flags=re.IGNORECASE)
        answer = answer[:cut] + rest
    where, kind = _where(rows), rows[0]["analysis"]
    lines = [_sentence(answer) if answer else _default_answer(rows)]
    if kind == "what_to_open":
        top = [(index, row) for index, row in enumerate(rows, 1) if row.get("role") == "Top opportunity"]
        if top:
            lines += ["", f"**Top opportunities in {where}**"]
        for rank, (_, row) in enumerate(top, 1):
            lines += ["", f"**{rank}. {row['group']} — {row.get('signal') or 'Opportunity'}**",
                      *_concept_bullets(row, where)]
        if partial and "recommendation" not in payload:
            return "\n".join(lines)
        others = [row for row in rows if not row.get("role")]
        if others:
            lines += ["", f"**Other cuisines in {where}**", "", *_concept_table(others)]
        crowded = sorted((row for row in rows if row.get("role") == "Crowded"),
                         key=lambda row: row["pj_share_pct"] - row["share_pct"])
        if crowded:
            lines += ["", "**Already crowded:** " + "; ".join(
                f"{row['group']} is {_pct(row['share_pct'])} of {where} against {_pct(row['pj_share_pct'])} across PJ"
                for row in crowded) + ", so a new one would face the most direct competition."]
    elif kind == "compare_areas":
        lines += ["", f"**{_compare_title(rows)}** (areas with {rows[0]['min_restaurants']}+ open places)", "",
                  *_compare_table(rows)]
        highlights = compare_highlights(rows)
        if highlights:
            lines += ["", "**What stands out**", *(f"- {line}" for line in highlights)]
        if partial and "recommendation" not in payload:
            return "\n".join(lines)
    elif kind == "pricing":
        title = f"Competitor prices in {where}" if rows[0].get("competitors_here") else "Competitor prices across PJ"
        lines += ["", f"**{title}**", "", *_pricing_table(rows), "", "**Price points**",
                  *(f"- {line}" for line in pricing_points(rows))]
        if partial and "recommendation" not in payload:
            return "\n".join(lines)
    else:
        mix_by = rows[0].get("mix_by") or "type"
        title, first = DIMENSIONS.get(mix_by, DIMENSIONS["type"])
        lines += ["", f"**{title}{_among(rows)} in {where}** ({rows[0]['area_restaurants']:,} open places)", "",
                  *_mix_table(rows, first)]
        if mix_by in MANY_VALUES:
            lines += ["", MANY_NOTE]
        highlights = mix_highlights(rows)
        if highlights:
            lines += ["", "**What stands out**", *(f"- {line}" for line in highlights)]
        if partial and "recommendation" not in payload:
            return "\n".join(lines)
    if business and _text_of(payload.get("recommendation")):
        lines += ["", "**My recommendation**", _sentence(_plain_words(_text_of(payload["recommendation"])))]
    return "\n".join(lines)


PRICING_SUMMARY = ("competitors_here", "competitors_pj", "price_low", "price_typical", "price_high", "pj_price_typical",
                   "pj_price_low", "pj_price_high",
                   "area_average_price", "cheapest", "dearest", "best_rated")


def _pricing_table(rows: list[dict[str, Any]]) -> list[str]:
    rating = lambda value: _cell(value, lambda number: f"{number:.1f}")  # noqa: E731
    if not rows[0].get("competitors_here"):
        # Nothing to ladder locally: PJ's ladder is the benchmark.
        return ["| Price tier | Share of competitors across PJ | Average price | Average rating |", "|---|---:|---:|---:|",
                *(f"| {row['group']} | {_pct(row['pj_share_pct'])} | {_cell(row.get('pj_average_price'), _money)} | "
                  f"{rating(row.get('pj_average_rating'))} |" for row in rows)]
    head = "| Price tier | Competitors here | Share | Share across PJ | Average rating | Rating across PJ |"
    return [head, "|---|---:|---:|---:|---:|---:|",
            *(f"| {row['group']} | {row['places']} | {_pct(row['share_pct'])} | {_pct(row['pj_share_pct'])} | "
              f"{rating(row.get('average_rating'))} | {rating(row.get('pj_average_rating'))} |" for row in rows)]


def _place_text(place: dict[str, Any] | None) -> str:
    if not place:
        return ""
    facts = [f"around {_money(place['average_price'])}"] if _money(place.get("average_price")) else []
    if isinstance(place.get("average_rating"), (int, float)):
        facts.append(f"rated {place['average_rating']:.1f}")
    return f"{place['restaurant_name']}" + (f" ({', '.join(facts)})" if facts else "")


# The price points that frame a decision: the local range, the typical price here and across PJ, the area's spend.
def pricing_points(rows: list[dict[str, Any]]) -> list[str]:
    first, where = rows[0], _where(rows)
    lines = []
    if first.get("price_low") is not None:
        lines.append(f"Competitors here charge from about {_money(first['price_low'])} to {_money(first['price_high'])} "
                     f"per person, typically {_money(first['price_typical'])}.")
    else:
        lines.append(f"No direct competitors are recorded in {where}, so these are PJ-wide figures.")
    if first.get("pj_price_typical") is not None:
        lines.append(f"Across PJ, {first['competitors_pj']:,} competitors charge from about {_money(first['pj_price_low'])} "
                     f"to {_money(first['pj_price_high'])}, typically {_money(first['pj_price_typical'])}.")
    if first.get("area_average_price") is not None:
        lines.append(f"The average meal across all places in {where} is about {_money(first['area_average_price'])}.")
    if first.get("cheapest") and first.get("dearest"):
        lines.append(f"Cheapest here: {_place_text(first['cheapest'])}. Dearest: {_place_text(first['dearest'])}.")
    if first.get("best_rated"):
        lines.append(f"Best rated here: {_place_text(first['best_rated'])}.")
    return lines


def _evidence(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    hidden = {"analysis", "area_name", "area_names", "areas_left_out", "area_restaurants", "pj_restaurants", "score",
              "all_median_reviews", "mix_by", "category", "focus", "most_places", "min_restaurants",
              *PRICING_SUMMARY}
    # Plain names, so the model's words never echo field names such as pj_median_reviews.
    plain = {"pj_median_reviews": "typical Google reviews per place across PJ",
             "median_reviews": "typical Google reviews per place in this area", "pj_places": "places across PJ",
             "pj_share_pct": "share across PJ %", "share_pct": "share in this area %",
             "known_share_pct": "share in this area among places with a known value %",
             "pj_known_share_pct": "share across PJ among places with a known value %",
             "compared_with_pj": "compared with PJ (among places with a known value)",
             "pj_average_price": "average price across PJ", "existing": "existing competitors in this area",
             "pj_average_rating": "average rating across PJ", "places": "places in this area"}
    return [{plain.get(key, key): value for key, value in row.items() if key not in hidden
             and value not in (None, [], "")} for row in rows]


NEARBY_NAMES = {"office": "Offices", "university": "Universities", "school": "Schools", "mall": "Malls",
                "hotel": "Hotels", "hospital": "Hospitals", "station": "Stations"}


def _focus_text(rows: list[dict[str, Any]]) -> str:
    first = rows[0]
    if first["mix_by"] == "nearby":
        return " and ".join(NEARBY_NAMES.get(kind, kind).lower() for kind in first["focus"]) + " nearby"
    return f"places for {' or '.join(first['focus'])}" + _among(rows) if first["mix_by"] == "target_segment" \
        else f"{' or '.join(first['focus'])} places" + _among(rows)


def _compare_title(rows: list[dict[str, Any]]) -> str:
    return f"Areas ranked by {_focus_text(rows)}" if rows[0]["mix_by"] == "nearby" \
        else f"Areas ranked by their share of {_focus_text(rows)}"


def _compare_table(rows: list[dict[str, Any]]) -> list[str]:
    if rows[0]["mix_by"] == "nearby":
        kinds = rows[0]["focus"]
        head = "| Area | Restaurants | " + " | ".join(NEARBY_NAMES.get(kind, kind) for kind in kinds) + " |"
        return [head, "|---|---:|" + "---:|" * len(kinds),
                *(f"| {area_label(row['group'])} | {row['restaurants']} | "
                  + " | ".join(str(row["nearby"].get(kind, 0)) for kind in kinds) + " |" for row in rows)]
    rating = lambda value: _cell(value, lambda number: f"{number:.1f}")  # noqa: E731
    matched = "For " + " or ".join(rows[0]["focus"]) if rows[0]["mix_by"] == "target_segment" else "Matching"
    return [f"| Area | Restaurants | {matched} | Share | Average rating |", "|---|---:|---:|---:|---:|",
            *(f"| {area_label(row['group'])} | {row['restaurants']} | {row['places']} | {_pct(row['share_pct'])} | "
              f"{rating(row.get('average_rating'))} |" for row in rows)]


# Worked out in code: the share across PJ to read the table against, and the area with the most in number when
# that is not the one with the highest share.
def compare_highlights(rows: list[dict[str, Any]]) -> list[str]:
    first, lines = rows[0], []
    if first["mix_by"] == "nearby":
        return lines
    if first.get("pj_share_pct") is not None:
        lines.append(f"Across PJ, {_pct(first['pj_share_pct'])} of places are "
                     + (f"for {' or '.join(first['focus'])}." if first["mix_by"] == "target_segment"
                        else f"{' or '.join(first['focus'])}."))
    most = next((row for row in rows if row["group"] == first.get("most_places")), None)
    if most and most is not first:
        lines.append(f"{area_label(most['group'])} has the most in number, but a lower share because it is a bigger "
                     "market.")
    return lines


def mix_answer(user_query: str, rows: list[dict[str, Any]], note: str | None, conversation_context: str,
               deadline: float | None, on_answer: Callable[[str], None] | None, business: bool) -> AnswerResult:
    business = business or rows[0]["analysis"] in ("what_to_open", "pricing")
    fallback = render_mix(rows, business=business)
    if note:
        fallback = f"{note}\n\n{fallback}"
    first = rows[0]
    summary = {"area": _where(rows), "open_restaurants_in_area": first["area_restaurants"],
               "open_restaurants_in_pj": first["pj_restaurants"],
               "typical Google reviews per place, all of PJ": first.get("all_median_reviews"),
               "split_by": DIMENSIONS.get(first.get("mix_by"), DIMENSIONS["type"])[0] + _among(rows)
               if first["analysis"] == "mix" else None,
               "what_stands_out": mix_highlights(rows) if first["analysis"] == "mix" else None,
               "price_points": pricing_points(rows) if first["analysis"] == "pricing" else None,
               "top_opportunities_in_order": [row["group"] for row in rows if row.get("role") == "Top opportunity"]
               if first["analysis"] == "what_to_open" else None,
               "areas_compared_on": _focus_text(rows) if first["analysis"] == "compare_areas" else None,
               "share across all of PJ %": first.get("pj_share_pct") if first["analysis"] == "compare_areas" else None,
               "what_stands_out_across_areas": compare_highlights(rows) if first["analysis"] == "compare_areas"
               else None}
    audience = "" if business else "The user is a diner, not a business: set recommendation to \"\".\n\n"
    prompt = _earlier_chat(conversation_context) + audience + f"Latest question: {user_query}\n\nSummary: " + \
        json.dumps({key: value for key, value in summary.items() if value is not None}, ensure_ascii=False) + \
        "\n\nEvidence:\n" + "\n".join(f"[C{index}] " + json.dumps(item, ensure_ascii=False, default=str)
                                      for index, item in enumerate(_evidence(rows), 1))
    known = _numbers(prompt)
    try:
        answer = _model_answer(
            prompt, ANALYST_INSTRUCTIONS + "\n\n" + MIX_FORMAT, deadline,
            lambda payload: render_mix(rows, _checked_payload(payload, known) or {"answer": ""}, business),
            lambda payload: render_mix(rows, _checked_payload(payload, known, streaming=True) or {"answer": ""},
                                       business, partial=True),
            note, on_answer)
        if answer is None:
            return AnswerResult(status="fallback", text=fallback)
    except TurnCancelled:
        raise
    except Exception as exc:
        kg_debug("Answer used the written-out fallback", {"reason": f"{type(exc).__name__}: {exc}"})
        return AnswerResult(status="fallback", text=fallback)
    answer = _without_markers(answer)
    return AnswerResult(status="success", text=f"{note}\n\n{answer}" if note else answer, used_llm=True)
