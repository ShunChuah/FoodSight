# Analyst answers (mix, what to open, pricing, compare, density); the app writes every figure.

import json
import math
import re
from typing import Any, Callable

from ...contracts import AnswerResult
from ..shared.config import policy
from ..shared.diagnostics import kg_debug
from ..shared.messages import response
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
              "service_style": ("Service styles", "Service style"), "ambiance": ("Atmosphere", "Atmosphere"),
              "facility": ("Facilities", "Facility")}
MANY_NOTE = "A place can belong to more than one group here, so the shares can add up to more than 100%."
SAME = "about the same as PJ"


def _rows_shown() -> int:
    return policy("market_mix")["table_rows"]


# e.g. "Japanese cafes"; "" when not narrowed.
def _narrowed(rows: list[dict[str, Any]]) -> str:
    category, cuisines = rows[0].get("category"), _cuisine_words(rows[0].get("cuisines") or [])
    if not category and not cuisines:
        return ""
    terms = (RECOMMENDATION["categories"].get(category) or {}).get("terms") or []
    kind = terms[1] if len(terms) > 1 else category or "places"
    return f"{cuisines} {kind}".strip()


# "Chinese (Malaysia)" reads as "Chinese".
def _cuisine_words(cuisines: list[str]) -> str:
    families = list(dict.fromkeys(name.partition(" (")[0] for name in cuisines))
    return ", ".join(families[:-1]) + " or " + families[-1] if len(families) > 1 else "".join(families)


def _among(rows: list[dict[str, Any]]) -> str:
    narrowed = _narrowed(rows)
    return f" among {narrowed}" if narrowed else ""


def _kind_plural(rows: list[dict[str, Any]]) -> str:
    return _narrowed(rows) or "places"


# The app's own labels and bare figures in brackets ("(role Top opportunity)", "(823 typical)") never reach the reader.
MARKET_HEDGE = "based on the available market data"
LEAKED = re.compile(r"\s*\((?:role|signal)\b[^)]*\)|\s*\(\d[\d,.]*(?:\s+typical)?\)", re.IGNORECASE)


def _plain_words(text: str) -> str:
    return LEAKED.sub("", text)


def _where(rows: list[dict[str, Any]]) -> str:
    return area_label(rows[0]["area_name"]) if rows[0].get("area_name") else "Petaling Jaya"


def _pct(value: Any) -> str:
    return f"{value:g}%" if isinstance(value, (int, float)) else "–"


def _cell(value: Any, text: Callable[[Any], str]) -> str:
    return text(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else "–"


def _rating(value: Any) -> str:
    return _cell(value, lambda number: f"{number:.1f}")


def _places(count: int) -> str:
    return f"{count:,} {'place' if count == 1 else 'places'}"


def _facts(pairs: list[tuple[str, str]]) -> list[str]:
    return [f"- **{label}:** {text}." for label, text in pairs if text]


def _table(head: list[str], numeric: list[bool], body: list[list[str]]) -> list[str]:
    return ["| " + " | ".join(head) + " |", "|" + "|".join("---:" if right else "---" for right in numeric) + "|",
            *("| " + " | ".join(cells) + " |" for cells in body)]


def _ordinal(number: int) -> str:
    suffix = "th" if 10 <= number % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


# Shares on the basis the comparison with PJ uses (places with a known value), so a table never contradicts it.
def _here(row: dict[str, Any]) -> Any:
    return row["known_share_pct"] if row.get("known_share_pct") is not None else row.get("share_pct")


def _across(row: dict[str, Any]) -> Any:
    return row["pj_known_share_pct"] if row.get("pj_known_share_pct") is not None else row.get("pj_share_pct")


def _ratio(row: dict[str, Any]) -> float:
    here, across = _here(row), _across(row)
    return here / across if isinstance(here, (int, float)) and across else 1.0


def _signal_word(compared: str | None) -> str:
    text = re.sub(r" (?:than across|as) PJ$", "", compared or "")
    return text[:1].upper() + text[1:]


# --- mix: how an area's places split, against PJ ---------------------------------------------------------------

# The group most above its PJ share (with at least 3 places), which the answer leads with.
def most_over_represented(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    return max((row for row in rows if row["places"] >= 3 and row["group"] != NOT_KNOWN and _across(row)
                and "more common" in (row.get("compared_with_pj") or "")), key=_ratio, default=None)


def residents_fact(row: dict[str, Any]) -> tuple[str, str] | None:
    if not row.get("area_name") or not row.get("area_residents"):
        return None
    pj = row.get("pj_residents_per_restaurant")
    return response("analyst.residents_label"), response(
        "analyst.residents_fact", count=f"{row['area_residents']:,}", per=f"{row['area_residents_per_restaurant']:,}",
        pj=f"{pj:,}" if pj else "N/A")


def _with_residents(facts: list[tuple[str, str]], row: dict[str, Any]) -> list[tuple[str, str]]:
    fact = residents_fact(row)
    return facts + [fact] if fact else facts


def mix_glance(rows: list[dict[str, Any]]) -> list[str]:
    area = bool(rows[0].get("area_name"))
    present = [row for row in rows if row["places"] and row["group"] != NOT_KNOWN]
    if not present:
        return []
    largest = max(present, key=lambda row: row["places"])
    facts = [("Largest group", f"{largest['group']}, {_places(largest['places'])} ("
              + (f"{_pct(_here(largest))} against {_pct(_across(largest))} across PJ)" if area
                 else f"{_pct(_here(largest))} of places" + (" with a known value)" if largest.get("known_share_pct")
                                                             is not None else ")")))]
    if area:
        compared = [row for row in present if _across(row)]
        more = most_over_represented(rows)
        if more and more is not largest:
            facts.append(("Most over-represented", f"{more['group']}, {_pct(_here(more))} against {_pct(_across(more))} "
                                                   "across PJ"))
        less = min((row for row in compared if "less common" in (row.get("compared_with_pj") or "")),
                   key=_ratio, default=None)
        if less and less is not largest:
            text = f"{less['group']}, {_pct(_here(less))} against {_pct(_across(less))} across PJ"
            if (less.get("average_rating") or 0) > (less.get("pj_average_rating") or 5):
                text += f", yet rated {less['average_rating']:.1f} against {less['pj_average_rating']:.1f}"
            facts.append(("Most under-represented", text))
    # Diner interest shows where demand is proven; ratings and the dearest group do not change what to open.
    enough = [row for row in present if row["places"] >= 3]
    reviewed = max((row for row in enough if row.get("median_reviews")), key=lambda row: row["median_reviews"],
                   default=None)
    if reviewed:
        facts.append(("Most reviewed", f"{reviewed['group']}, a typical one has {reviewed['median_reviews']:,} "
                                       "Google reviews"))
    order = {"Most under-represented": 0, "Most over-represented": 1, "Largest group": 2, "Most reviewed": 3}
    return _facts(sorted(facts, key=lambda fact: order[fact[0]]))


# The groups that differ most from PJ, biggest difference first; every other group is summed up in one line.
def _mix_table(rows: list[dict[str, Any]], first: str) -> list[str]:
    where, area = _where(rows), bool(rows[0].get("area_name"))
    groups = [row for row in rows if row["group"] != NOT_KNOWN]
    limit = _rows_shown()
    if area:
        differ = [row for row in groups if row.get("compared_with_pj") and row["compared_with_pj"] != SAME]
        # By places above or below PJ's share, so one place in a small area (5.9% against 0.1%) never leads.
        base = rows[0]["area_restaurants"]

        def extra(row: dict[str, Any]) -> float:
            return row["places"] - (_across(row) or 0) / 100 * (row.get("known_places") or base)

        differ.sort(key=lambda row: (-abs(extra(row)), -abs(math.log(max(_ratio(row), 0.01)))))
        shown = differ[:limit] or groups[:limit]
        shown.sort(key=lambda row: -extra(row))
        title = response("analyst.differs", where=where) if differ else response("analyst.largest_groups", title=_dimension_title(rows),
                                                                    where=where)
        table = _table([first, "Places", "Share here", "Across PJ", "Signal"], [False, True, True, True, False],
                       [[row["group"], str(row["places"]), _pct(_here(row)), _pct(_across(row)),
                         _signal_word(row.get("compared_with_pj")) or "N/A"] for row in shown])
    else:
        shown = groups[:limit]
        title = response("analyst.largest_groups", title=_dimension_title(rows), where=where)
        table = _table([first, "Places", "Share", "Average rating", "Average price"], [False, True, True, True, True],
                       [[row["group"], str(row["places"]), _pct(_here(row)), _rating(row.get("average_rating")),
                         _cell(row.get("average_price"), _money)] for row in shown])
    lines = [f"**{title}**" + (f" ({rows[0]['area_restaurants']:,} open {_kind_plural(rows)})" if area else ""), "", *table]
    rest = [row for row in groups if row not in shown and row["places"]]
    if rest:
        close = area and all(row.get("compared_with_pj") == SAME for row in rest)
        largest = sorted(rest, key=lambda row: -row["places"])[:2]
        names = [f"{row['group']} ({_places(row['places'])})" for row in largest]
        if len(rest) > len(largest):
            names.append(f"{len(rest) - len(largest)} more")
        lines += ["", response("analyst.others_close", names=", ".join(names[:-1]) + " and " + names[-1]
                               if len(names) > 1 else names[0]) if close
                  else response("analyst.others_more", count=len(rest))]
    unknown = next((row for row in rows if row["group"] == NOT_KNOWN and row["places"]), None)
    if unknown:
        total = rows[0]["area_restaurants"]
        lines += ["", f"Shares are among the {total - unknown['places']:,} places with a known {first.lower()}; "
                      f"{unknown['places']:,} of {total:,} are not known."]
    if rows[0].get("mix_by") in MANY_VALUES:
        lines += ["", MANY_NOTE]
    return lines


def _dimension_title(rows: list[dict[str, Any]]) -> str:
    return DIMENSIONS.get(rows[0].get("mix_by"), DIMENSIONS["type"])[0] + _among(rows)


# --- focus: only the groups asked about ("is the cafe market saturated", "how many do delivery") -------------

def focus_glance(rows: list[dict[str, Any]]) -> list[str]:
    if len(rows) != 1:
        return []
    row, area = rows[0], bool(rows[0].get("area_name"))
    total = row["area_restaurants"]
    against = f", against {_pct(row['pj_share_pct'])} across PJ" if area and row.get("pj_share_pct") is not None else ""
    facts = _with_residents([("Places", f"{row['places']:,} of {total:,} open places ({_pct(row['share_pct'])})"
                                        f"{against}")], row)
    if row.get("median_reviews") and row.get("all_median_reviews"):
        facts.append(("Interest", f"a typical one has {row['median_reviews']:,} Google reviews, against "
                                  f"{row['all_median_reviews']:,} for all places"))
    if row.get("existing"):
        facts.append(("Most reviewed", _and(row["existing"])))
    if row.get("average_price") is not None:
        facts.append(("Average price", f"around {_money(row['average_price'])} per person"))
    # Where else the group gathers is only worth saying when no area was asked.
    if row.get("most_in") and not area:
        facts.append(("Most in", _and(row["most_in"])))
    known = row.get("known_places")
    if isinstance(known, int) and known < total:
        facts.append(("Recorded", f"{known:,} of {total:,} places have their "
                                  f"{DIMENSIONS.get(row.get('mix_by'), DIMENSIONS['type'])[1].lower()} recorded"))
    return _facts(facts)


def _and(names: list[str]) -> str:
    return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]


def _focus_lines(rows: list[dict[str, Any]], answer: str) -> list[str]:
    where, row = _where(rows), rows[0]
    lines = []
    if len(rows) == 1 and row.get("compared_with_pj"):
        lines.append("**" + response("analyst.focus_title", group=row["group"], where=where, compared=row["compared_with_pj"]) + "**")
    lines.append(answer)
    if len(rows) == 1:
        lines += ["", f"**{response('analyst.at_a_glance')}**", *focus_glance(rows)]
    else:
        area = bool(row.get("area_name"))
        head = [DIMENSIONS.get(row.get("mix_by"), DIMENSIONS["type"])[1], "Places", "Share"] + \
            (["Across PJ"] if area else []) + ["Average rating", "Average price"]
        lines += ["", *_table(head, [False] + [True] * (len(head) - 1), [
            [item["group"], str(item["places"]), _pct(item["share_pct"])]
            + ([_pct(item.get("pj_share_pct"))] if area else [])
            + [_rating(item.get("average_rating")), _cell(item.get("average_price"), _money)] for item in rows])]
    if len(rows) == 1 and row.get("area_name") and "compared_with_pj" not in row:
        lines += ["", response("analyst.too_few_known")]
    if row.get("mix_by") == "facility":
        lines += ["", response("analyst.unlisted_facility")]
    return lines


# --- what to open: concepts scored against PJ -----------------------------------------------------------------

def _concept_bullets(row: dict[str, Any]) -> list[str]:
    facts = [("Supply", f"{_places(row['places'])} here ({_pct(row['share_pct'])}), against {_pct(row['pj_share_pct'])} "
                        "across PJ" if row["places"] else f"none here yet, against {_pct(row['pj_share_pct'])} of places "
                                                          "across PJ")]
    if row.get("pj_median_reviews") and row.get("all_median_reviews"):
        facts.append(("Interest", f"a typical {row['group']} place across PJ has {row['pj_median_reviews']:,} Google "
                                  f"reviews, against {row['all_median_reviews']:,} for all places"))
    if row.get("existing"):
        facts.append(("Existing competitors", " and ".join(row["existing"])))
    price = _money(row.get("average_price") if row["places"] else row.get("pj_average_price"))
    if price:
        facts.append(("Price benchmark", f"around {price} per person" + ("" if row["places"] else " across PJ")))
    return _facts(facts)


def _scorecard(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    top = [row for row in rows if row.get("role") == "Top opportunity"]
    crowded = [row for row in rows if row.get("role") == "Crowded"]
    others = [row for row in rows if not row.get("role")]
    room = max(0, _rows_shown() - len(top) - len(crowded))
    return top + others[:room] + crowded


def _concept_table(rows: list[dict[str, Any]]) -> list[str]:
    return _table(["Concept", "Places here", "Share here", "Across PJ", "Typical reviews (PJ)", "Signal"],
                  [False, True, True, True, True, False],
                  [[row["group"], str(row["places"]), _pct(row["share_pct"]), _pct(row["pj_share_pct"]),
                    _cell(row.get("pj_median_reviews"), lambda value: f"{value:,}"), row.get("signal") or "N/A"]
                   for row in _scorecard(rows)])


# --- pricing: the competitors' price ladder ---------------------------------------------------------------------

PRICING_SUMMARY = ("competitors_here", "competitors_pj", "price_low", "price_typical", "price_high", "pj_price_typical",
                   "pj_price_low", "pj_price_high", "area_average_price", "cheapest", "dearest", "best_rated")


def _local_ladder(rows: list[dict[str, Any]]) -> bool:
    return bool(rows[0].get("area_name") and rows[0].get("competitors_here"))


def _range(low: Any, high: Any) -> str:
    if low is None:
        return "–"
    return _money(low) if low == high else f"{_money(low)} to {_money(high)}"


def _pricing_table(rows: list[dict[str, Any]]) -> list[str]:
    local, tiers = _local_ladder(rows), [row for row in rows if row["group"] != NOT_KNOWN]
    key = "" if local else "pj_"
    count = (lambda row: row["places"]) if local else (lambda row: row["pj_places"])  # noqa: E731
    head = ["Price tier", "Places", "Price range", "Average price", "Average rating"] + (["Across PJ"] if local else [])
    body = [[row["group"], str(count(row)), _range(row.get(f"{key}tier_low"), row.get(f"{key}tier_high")),
             _cell(row.get("average_price" if local else "pj_average_price"), _money) if count(row) else "–",
             _rating(row.get("average_rating" if local else "pj_average_rating")) if count(row) else "–"]
            + ([_pct(row.get("pj_share_pct"))] if local else []) for row in tiers]
    table = _table(head, [False] + [True] * (len(head) - 1), body)
    unknown = next((row for row in rows if row["group"] == NOT_KNOWN and count(row)), None)
    return table + (["", response("analyst.no_price", count=count(unknown))] if unknown else [])


def _place_text(place: dict[str, Any] | None) -> str:
    if not place:
        return ""
    facts = [f"around {_money(place['average_price'])}"] if _money(place.get("average_price")) else []
    if isinstance(place.get("average_rating"), (int, float)):
        facts.append(f"rated {place['average_rating']:.1f}")
    return f"{place['restaurant_name']}" + (f" ({', '.join(facts)})" if facts else "")


# The price points that frame a decision: where most competitors sit, the extremes, the best rated, empty tiers.
def pricing_points(rows: list[dict[str, Any]]) -> list[str]:
    first, where, local = rows[0], _where(rows), _local_ladder(rows)
    facts = []
    if first.get("area_name") and not first.get("competitors_here"):
        facts.append(("Here", f"no direct competitors are recorded in {where}, so these are PJ-wide figures"))
    low, typical, high = (("price_low", "price_typical", "price_high") if local or not first.get("area_name")
                          else ("pj_price_low", "pj_price_typical", "pj_price_high"))
    spread = first.get(low) != first.get(high)
    if first.get(typical) is not None:
        facts.append(("Typical", f"around {_money(first[typical])} per person"
                                 + (f", from {_money(first[low])} to {_money(first[high])}" if spread else "")))
    if local and first.get("pj_price_typical") is not None:
        facts.append(("Across PJ", f"typically around {_money(first['pj_price_typical'])} among "
                                   f"{first['competitors_pj']:,} competitors"))
    count = (lambda row: row["places"]) if local else (lambda row: row["pj_places"])  # noqa: E731
    known = [row for row in rows if row["group"] != NOT_KNOWN]
    filled = [index for index, row in enumerate(known) if count(row)]
    # A tier between filled ones, or above the top one, is a gap; below the cheapest it is just not the market.
    empty = [row["group"] for index, row in enumerate(known) if not count(row) and filled and index > filled[0]]
    if empty:
        facts.append(("Empty tier", response("analyst.empty_tier", tiers=" or ".join(empty)).rstrip(".")))
    # The best-rated rival shows the price that wins; the cheapest and dearest only restate the range above.
    if first.get("best_rated") and spread:
        facts.append(("Best rated", _place_text(first["best_rated"])))
    if local and first.get("area_average_price") is not None:
        facts.append(("All places here", f"an average meal is about {_money(first['area_average_price'])}"))
    return _facts(facts)


# --- density: how packed an area's food hotspots are -----------------------------------------------------------

def density_glance(rows: list[dict[str, Any]]) -> list[str]:
    named = [row for row in rows if row.get("named")]
    if len(named) != 1:
        return []
    row = named[0]
    facts = [("In hotspots", f"{row['in_hotspots']:,} of {_places(row['restaurants'])} ({_pct(row['in_hotspots_pct'])})")]
    if row["hotspots"]:
        facts.append(("Hotspots", f"{row['hotspots']}; the largest has {_places(row['largest_hotspot'])}"))
        facts.append(("Densest hotspot", f"about {row['densest_per_km2']:,.0f} places per km²"))
    if row.get("rank"):
        facts.append(("Rank", f"{_ordinal(row['rank'])} densest of {row['ranked_areas']} areas"))
    return _facts(facts)


def _density_table(rows: list[dict[str, Any]]) -> list[str]:
    def name(row: dict[str, Any]) -> str:
        return f"**{area_label(row['group'])}**" if row.get("named") else area_label(row["group"])

    return _table(["Rank", "Area", "Hotspots", "Places in hotspots", "Places per km²"], [True, False, True, True, True],
                  [[str(row["rank"]) if row.get("rank") else "–", name(row), str(row["hotspots"]),
                    f"{row['in_hotspots']:,} of {row['restaurants']:,}", f"{row['per_km2']:,.0f}"] for row in rows])


# --- compare areas ----------------------------------------------------------------------------------------------

NEARBY_NAMES = {"office": "Offices", "university": "Universities", "school": "Schools", "mall": "Malls",
                "hotel": "Hotels", "hospital": "Hospitals", "station": "Stations"}


def _focus_text(rows: list[dict[str, Any]]) -> str:
    first = rows[0]
    if first["mix_by"] == "residents":
        return response("analyst.residents_focus")
    if first["mix_by"] == "nearby":
        return " and ".join(NEARBY_NAMES.get(kind, kind).lower() for kind in first["focus"]) + " nearby"
    return f"places for {' or '.join(first['focus'])}" + _among(rows) if first["mix_by"] == "target_segment" \
        else f"{' or '.join(first['focus'])} places" + _among(rows)


def _compare_title(rows: list[dict[str, Any]]) -> str:
    return f"Areas ranked by {_focus_text(rows)}" if rows[0]["mix_by"] in ("nearby", "residents") \
        else f"Areas ranked by their share of {_focus_text(rows)}"


def _compare_table(rows: list[dict[str, Any]]) -> list[str]:
    if rows[0]["mix_by"] == "residents":
        return [response("analyst.residents_table"), "|---|---:|---:|---:|",
                *(f"| {area_label(row['group'])} | {row['restaurants']} | {row['residents']:,} | "
                  f"{row['residents_per_restaurant']:,} |" for row in rows)]
    if rows[0]["mix_by"] == "nearby":
        kinds = rows[0]["focus"]
        return _table(["Area", "Restaurants", *(NEARBY_NAMES.get(kind, kind) for kind in kinds)],
                      [False, True, *(True for _ in kinds)],
                      [[area_label(row["group"]), str(row["restaurants"]),
                        *(str(row["nearby"].get(kind, 0)) for kind in kinds)] for row in rows])
    matched = "For " + " or ".join(rows[0]["focus"]) if rows[0]["mix_by"] == "target_segment" else "Matching"
    shown = len([row for row in rows if not row.get("named")]) + 1

    def name(row: dict[str, Any]) -> str:
        if not row.get("named"):
            return area_label(row["group"])
        return f"**{area_label(row['group'])}**" + (f" (ranked {row['rank']})" if row["rank"] > shown else "")

    return _table(["Area", "Restaurants", matched, "Share", "Average rating"], [False, True, True, True, True],
                  [[name(row), str(row["restaurants"]), str(row["places"]), _pct(row["share_pct"]),
                    _rating(row.get("average_rating"))] for row in rows])


# Worked out in code: the share across PJ to read the table against, and the area with the most in number when
# that is not the one with the highest share.
def compare_highlights(rows: list[dict[str, Any]]) -> list[str]:
    first, lines = rows[0], []
    if first["mix_by"] == "residents":
        count = first.get("pj_residents_per_restaurant")
        return [response("analyst.residents_pj", count=f"{count:,}")] if count else lines
    if first["mix_by"] == "nearby":
        return lines
    if first.get("pj_share_pct") is not None:
        lines.append(f"Across PJ, {_pct(first['pj_share_pct'])} of {_kind_plural(rows)} are "
                     + (f"for {' or '.join(first['focus'])}." if first["mix_by"] == "target_segment"
                        else f"{' or '.join(first['focus'])}."))
    most = next((row for row in rows if row["group"] == first.get("most_places")), None)
    if most and most is not first:
        lines.append(f"{area_label(most['group'])} has the most in number, but a lower share because it is a bigger "
                     "market.")
    return lines


# --- the briefing -----------------------------------------------------------------------------------------------

def _focused(rows: list[dict[str, Any]]) -> bool:
    return rows[0]["analysis"] == "mix" and bool(rows[0].get("focus"))


def _default_answer(rows: list[dict[str, Any]]) -> str:
    where, kind = _where(rows), rows[0]["analysis"]
    if kind == "compare_areas":
        return f"Here is how the areas compare on {_focus_text(rows)}."
    if kind == "pricing":
        return f"Here is how the competitors in {where} price."
    if kind == "density":
        return "Here is how packed PJ's food areas are."
    if kind != "what_to_open":
        return f"Here is the mix of places in {where}."
    top = [row["group"] for row in rows if row.get("role") == "Top opportunity"]
    return (f"Based on the available market data, the clearest openings in {where} are "
            + (", ".join(top[:-1]) + " and " + top[-1] if len(top) > 1 else top[0]) + "." if top
            else f"Based on the available market data, no concept stands out clearly in {where}.")


def _opening(payload: dict, rows: list[dict[str, Any]]) -> str:
    answer = _plain_words(_text_of(payload.get("answer")))
    if answer and not answer.lower().startswith(MARKET_HEDGE):
        answer = clean_opening(answer)
    # The hedge opens the answer once; a second "Based on the available market data, " is dropped.
    first_hedge = answer.lower().find(MARKET_HEDGE)
    if first_hedge >= 0:
        cut = first_hedge + len(MARKET_HEDGE)
        rest = re.sub(rf"(?<=[.!?] ){re.escape(MARKET_HEDGE)},?\s*(\w)", lambda found: found[1].upper(), answer[cut:],
                      flags=re.IGNORECASE)
        answer = answer[:cut] + rest
    return _sentence(answer) if answer else _default_answer(rows)


def render_mix(rows: list[dict[str, Any]], payload: dict | None = None, business: bool = True,
               partial: bool = False) -> str:
    if payload is not None and not _text_of(payload.get("answer")):
        raise ValueError("invalid_response_json")
    payload = payload or {}
    rows = _for_reader(rows, business)
    answer = _opening(payload, rows)
    where, kind = _where(rows), rows[0]["analysis"]
    if _focused(rows):
        lines = _focus_lines(rows, answer)
    else:
        lines = [answer]
    if kind == "what_to_open":
        lines += ["", response("analyst.sample", count=rows[0]["area_restaurants"], kind=_kind_plural(rows), where=where),
                  *_facts(_with_residents([], rows[0])),
                  "", f"**{response('analyst.scorecard')}**", "", *_concept_table(rows)]
        top = next((row for row in rows if row.get("role") == "Top opportunity"), None)
        if top:
            lines += ["", f"**{response('analyst.top_pick', group=top['group'])}**", *_concept_bullets(top)]
    elif kind == "compare_areas":
        lines += ["", f"**{_compare_title(rows)}** (areas with {rows[0]['min_restaurants']}+ open {_kind_plural(rows)})", "",
                  *_compare_table(rows)]
        highlights = compare_highlights(rows)
        if highlights:
            lines += ["", f"**{response('analyst.stands_out')}**", *(f"- {line}" for line in highlights)]
    elif kind == "pricing":
        title = response("analyst.ladder", where=where) if _local_ladder(rows) else response("analyst.ladder_pj")
        lines += ["", f"**{title}**", "", *_pricing_table(rows), "", f"**{response('analyst.price_points')}**",
                  *pricing_points(rows)]
    elif kind == "density":
        glance = density_glance(rows)
        if glance:
            lines += ["", f"**{response('analyst.at_a_glance')}**", *glance]
        lines += ["", f"**{response('analyst.density_table')}**", "", *_density_table(rows)]
    elif not _focused(rows):
        glance = mix_glance(rows)
        if glance:
            lines += ["", f"**{response('analyst.at_a_glance')}**", *glance]
        first = DIMENSIONS.get(rows[0].get("mix_by"), DIMENSIONS["type"])[1]
        lines += ["", *_mix_table(rows, first)]
    if partial and "recommendation" not in payload:
        return "\n".join(lines)
    if business and _text_of(payload.get("recommendation")):
        lines += ["", f"**{response('analyst.recommendation')}**", _sentence(_plain_words(_text_of(payload["recommendation"])))]
    return "\n".join(lines)


AREA_PEOPLE = {"area_residents": "estimated residents in the area",
               "area_residents_per_restaurant": "estimated residents per restaurant in the area",
               "pj_residents_per_restaurant": "estimated residents per restaurant across PJ"}


def _for_reader(rows: list[dict[str, Any]], business: bool) -> list[dict[str, Any]]:
    kind = "focus" if _focused(rows) else rows[0]["analysis"]
    if rows[0].get("mix_by") == "residents" or business and kind in policy("market_mix")["residents_for"]:
        return rows
    return [{key: value for key, value in row.items() if key not in AREA_PEOPLE} for row in rows]


def _evidence(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    hidden = {"analysis", "area_name", "area_names", "areas_left_out", "area_restaurants", "pj_restaurants", "score",
              "all_median_reviews", "mix_by", "category", "cuisines", "focus", "most_places", "min_restaurants",
              *PRICING_SUMMARY, *AREA_PEOPLE}
    # Plain names, so the model's words never echo field names such as pj_median_reviews.
    plain = {"pj_median_reviews": "typical Google reviews per place across PJ",
             "pj_places": "places across PJ",
             "pj_share_pct": "share across PJ %", "share_pct": "share in this area %",
             "known_share_pct": "share in this area among places with a known value %",
             "pj_known_share_pct": "share across PJ among places with a known value %",
             "compared_with_pj": "compared with PJ (among places with a known value)",
             "pj_average_price": "average price across PJ", "existing": "most reviewed places in this area",
             "pj_average_rating": "average rating across PJ", "places": "places in this area",
             "named": "the area the user asked about", "per_km2": "restaurants per km2 in its hotspots",
             "in_hotspots": "places in hotspots", "ranked_areas": "areas ranked", "most_in": "areas with the most of them (count)",
             "median_reviews": "Google reviews of a typical one",
             "residents": "estimated residents", "residents_per_restaurant": "estimated residents per restaurant",
             "all_median_reviews": "Google reviews of a typical place of any kind"}
    # The densest single hotspot is a fact about the area asked about; for the others it competes with the ranking.
    return [{plain.get(key, key): value for key, value in row.items() if key not in hidden
             and value not in (None, [], "") and (key != "densest_per_km2" or row.get("named"))} for row in rows]


def _summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    first, kind = rows[0], rows[0]["analysis"]
    glance = (focus_glance(rows) if _focused(rows) else mix_glance(rows) if kind == "mix"
              else density_glance(rows) if kind == "density" else [])
    return {"area": _where(rows), "open_restaurants_in_area": first["area_restaurants"],
            "open_restaurants_in_pj": first["pj_restaurants"],
            **{name: first.get(key) for key, name in AREA_PEOPLE.items()},
            "typical Google reviews per place, all of PJ": first.get("all_median_reviews"),
            "split_by": _dimension_title(rows) if kind == "mix" else None,
            "groups_asked_about": first.get("focus") if _focused(rows) else None,
            "too_few_recorded_here_to_compare_with_PJ": True if _focused(rows) and len(rows) == 1
            and first.get("area_name") and "compared_with_pj" not in first else None,
            "at_a_glance": glance or None,
            "price_points": pricing_points(rows) if kind == "pricing" else None,
            "top_opportunities_in_order": [row["group"] for row in rows if row.get("role") == "Top opportunity"]
            if kind == "what_to_open" else None,
            "areas_compared_on": _focus_text(rows) if kind == "compare_areas" else None,
            "share across all of PJ %": first.get("pj_share_pct") if kind == "compare_areas" else None,
            "what_stands_out_across_areas": compare_highlights(rows) if kind == "compare_areas" else None}


def mix_answer(user_query: str, rows: list[dict[str, Any]], note: str | None, conversation_context: str,
               deadline: float | None, on_answer: Callable[[str], None] | None, business: bool) -> AnswerResult:
    business = business or rows[0]["analysis"] in ("what_to_open", "pricing")
    rows = _for_reader(rows, business)
    fallback = render_mix(rows, business=business)
    if note:
        fallback = f"{note}\n\n{fallback}"
    audience = "" if business else "The user is a diner, not a business: set recommendation to \"\".\n\n"
    prompt = _earlier_chat(conversation_context) + audience + f"Latest question: {user_query}\n\nSummary: " + \
        json.dumps({key: value for key, value in _summary(rows).items() if value is not None}, ensure_ascii=False) + \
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
