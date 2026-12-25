# Analyst answers (mix, what to open, pricing, compare, density); the app writes every figure.

import json
import math
import re
from typing import Any, Callable

from ...contracts import AnswerResult
from ..shared.config import policy
from ..shared.diagnostics import kg_debug
from ..shared.messages import response, wording
from ..shared.progress import TurnCancelled
from .answer_checks import _checked_payload, _numbers
from .answer_model import _model_answer
from .analysis_method import market_method
from .answer_prompts import ANALYST_INSTRUCTIONS, MIX_FORMAT
from ..query_generation.cypher_generation import RECOMMENDATION
from .market_mix import COMPARED, MANY_VALUES, NOT_KNOWN
from .answer_text import _earlier_chat, _sentence, _text_of, _without_markers, advice_lines, area_label, area_title, clean_opening, lead_with
from .study_answer import _money

# Each mix dimension's heading and first column.
DIMENSIONS = {"type": ("Restaurant types", "Type"), "cuisine": ("Cuisines", "Cuisine"),
              "business_style": ("Chains and independents", "Ownership"), "price_tier": ("Price tiers", "Price tier"),
              "halal": ("Halal status", "Halal status"), "target_segment": ("Customer groups", "Customer group"),
              "service_style": ("Service styles", "Service style"), "ambiance": ("Atmosphere", "Atmosphere"),
              "facility": ("Facilities", "Facility"), "hours": ("Opening hours", "Opening hours")}
MANY_NOTE = "A place can belong to more than one group here, so the shares can add up to more than 100%."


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


def sized_kind(rows: list[dict[str, Any]]) -> str:
    return "places" if rows[0].get("mix_by") == "nearby" else _kind_plural(rows)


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
    text = re.sub(r" (?:than in|as) PJ overall$", "", compared or "")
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
              + (f"{_pct(_here(largest))} against {_pct(_across(largest))} in PJ overall)" if area
                 else f"{_pct(_here(largest))} of places" + (" with a known value)" if largest.get("known_share_pct")
                                                             is not None else ")")))]
    if area:
        compared = [row for row in present if _across(row)]
        more = most_over_represented(rows)
        if more and more is not largest:
            facts.append(("Most over-represented", f"{more['group']}, {_pct(_here(more))} against {_pct(_across(more))} "
                                                   "in PJ overall"))
        less = min((row for row in compared if "less common" in (row.get("compared_with_pj") or "")),
                   key=_ratio, default=None)
        if less and less is not largest:
            text = f"{less['group']}, {_pct(_here(less))} against {_pct(_across(less))} in PJ overall"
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
        differ = [row for row in groups if row.get("compared_with_pj") and row["compared_with_pj"] != COMPARED[2]]
        # By places above or below PJ's share, so one place in a small area (5.9% against 0.1%) never leads.
        base = rows[0]["area_restaurants"]

        def extra(row: dict[str, Any]) -> float:
            return row["places"] - (_across(row) or 0) / 100 * (row.get("known_places") or base)

        differ.sort(key=lambda row: (-abs(extra(row)), -abs(math.log(max(_ratio(row), 0.01)))))
        shown = differ[:limit] or groups[:limit]
        shown.sort(key=lambda row: -extra(row))
        title = response("analyst.differs", where=where) if differ else response("analyst.largest_groups", title=_dimension_title(rows),
                                                                    where=where)
        signals = [_signal_word(row.get("compared_with_pj")) for row in shown]
        signed = any(signals)
        table = _table([first, "Places", "Share here", "PJ overall", *(["Signal"] if signed else [])],
                       [False, True, True, True, *([False] if signed else [])],
                       [[row["group"], str(row["places"]), _pct(_here(row)), _pct(_across(row)),
                         *([signal or "N/A"] if signed else [])] for row, signal in zip(shown, signals)])
    else:
        shown = groups[:limit]
        title = response("analyst.largest_groups", title=_dimension_title(rows), where=where)
        table = _table([first, "Places", "Share", "Average rating", "Average price"], [False, True, True, True, True],
                       [[row["group"], str(row["places"]), _pct(_here(row)), _rating(row.get("average_rating")),
                         _cell(row.get("average_price"), _money)] for row in shown])
    lines = [f"**{title}**" + (f" ({rows[0]['area_restaurants']:,} open {_kind_plural(rows)})" if area else ""), "", *table]
    rest = [row for row in groups if row not in shown and row["places"]]
    if rest:
        close = area and all(row.get("compared_with_pj") == COMPARED[2] for row in rest)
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

def on_known(row: dict[str, Any]) -> bool:
    known = row.get("known_places")
    return bool(row.get("area_name")) and isinstance(known, int) and known < row["area_restaurants"] \
        and row.get("pj_known_share_pct") is not None


def dimension_name(row: dict[str, Any]) -> str:
    return DIMENSIONS.get(row.get("mix_by"), DIMENSIONS["type"])[1].lower()


def focus_glance(rows: list[dict[str, Any]]) -> list[str]:
    if len(rows) != 1:
        return []
    row, area = rows[0], bool(rows[0].get("area_name"))
    total, known = row["area_restaurants"], row.get("known_places")
    dimension = dimension_name(row)
    if on_known(row):
        places = response("analyst.places_known", places=f"{row['places']:,}", known=f"{known:,}", dimension=dimension,
                          share=_pct(row.get("known_share_pct") or 0), pj=_pct(row["pj_known_share_pct"]))
    else:
        against = f", against {_pct(row['pj_share_pct'])} in PJ overall" if area and row.get("pj_share_pct") is not None else ""
        places = f"{row['places']:,} of {total:,} open places ({_pct(row['share_pct'])}){against}"
    facts = _with_residents([("Places", places)], row) + _calculation_facts(row, _where(rows))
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
    if isinstance(known, int) and known < total and not on_known(row):
        facts.append(("Recorded", f"{known:,} of {total:,} places have their {dimension} recorded"))
    return _facts(facts)


# Two decimals, so 1.04 against 2 reads as under one place apart.
def _number(value: float) -> str:
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def _about(value: float) -> str:
    return f"{value:,.0f}" if value >= 10 else f"{value:.1f}".removesuffix(".0")


# The calculation and residents per place.
def _calculation_facts(row: dict[str, Any], where: str) -> list[tuple[str, str]]:
    if row.get("expected_places") is None:
        return []
    values, expected = policy("market_mix"), _about(row["expected_places"])
    if not row["places"]:
        text = response("analyst.calc_none", where=where, expected=expected)
    elif row.get("within_place_gap"):
        text = response("analyst.calc_close", where=where, expected=expected, places=row["places"],
                        gap=_number(values["min_place_gap"]))
    elif row.get("small_sample"):
        text = response("analyst.calc_small", where=where, expected=expected, places=row["places"])
    else:
        text = response("analyst.calc_more" if row["vs_pj_pct"] > 0 else "analyst.calc_fewer", where=where,
                        expected=expected, places=row["places"], pct=abs(row["vs_pj_pct"]))
    facts = [(response("analyst.calc_label"), text)]
    if row.get("residents_per_place") and row.get("pj_residents_per_place"):
        facts.append((response("analyst.per_place_label"), response(
            "analyst.per_place", here=f"{row['residents_per_place']:,}", pj=f"{row['pj_residents_per_place']:,}")))
    if row.get("demand"):
        facts.append((response("analyst.demand_label"), response(
            "analyst.demand_here" if row["demand_basis"] == "here" else "analyst.demand_pj", mine=f"{row['demand_reviews']:,}",
            other=f"{row['demand_against']:,}", level=wording("analyst")["demand_levels"][row["demand"]])))
    return facts


def _and(names: list[str]) -> str:
    return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]


# How crowded the group asked is in the area.
def _level(rows: list[dict[str, Any]], table: str) -> str | None:
    row = rows[0]
    if len(rows) != 1 or row.get("mix_by") not in ("type", "cuisine") or row.get("compared_with_pj") not in COMPARED:
        return None
    # Busy or quiet competitors get their own table.
    tables = wording("analyst")
    return tables.get(f"{table}_{row.get('demand')}", tables[table])[COMPARED.index(row["compared_with_pj"])]


def competition_level(rows: list[dict[str, Any]]) -> str | None:
    return _level(rows, "competition_levels")


def entry_decision(rows: list[dict[str, Any]]) -> str | None:
    return _level(rows, "entry_decisions")


def _focus_lines(rows: list[dict[str, Any]], answer: str) -> list[str]:
    where, row = _where(rows), rows[0]
    lines = []
    if len(rows) == 1 and row.get("compared_with_pj"):
        lines.append("**" + response("analyst.focus_title", group=row["group"], where=where,
                                     compared=competition_level(rows) or row["compared_with_pj"]) + "**")
    lines.append(answer)
    if len(rows) == 1:
        lines += ["", f"**{response('analyst.at_a_glance')}**", *focus_glance(rows)]
    else:
        area = bool(row.get("area_name"))
        # Expected count per group at PJ's rate.
        expected = any(item.get("expected_places") is not None for item in rows)
        head = [DIMENSIONS.get(row.get("mix_by"), DIMENSIONS["type"])[1], "Places", "Share"] + \
            (["PJ overall"] if area else []) + ([response("analyst.expected_column")] if expected else []) + \
            ["Average rating", "Average price"]
        body = [[item["group"], str(item["places"]), _pct(item["share_pct"])]
                + ([_pct(item.get("pj_share_pct"))] if area else [])
                + ([_cell(item.get("expected_places"), _about)] if expected else [])
                + [_rating(item.get("average_rating")), _cell(item.get("average_price"), _money)] for item in rows]
        if row.get("together_places") is not None:
            body.append([f"**{response('analyst.together_row')}**", str(row["together_places"]),
                         _pct(row["together_share_pct"])] + ([_pct(row.get("pj_together_share_pct"))] if area else [])
                        + ([""] if expected else []) + ["", ""])
        lines += ["", *_table(head, [False] + [True] * (len(head) - 1), body)]
    if len(rows) == 1 and row.get("area_name") and "compared_with_pj" not in row:
        lines += ["", response("analyst.too_few_known")]
    if row.get("mix_by") == "facility":
        lines += ["", response("analyst.unlisted_facility")]
    return lines


# --- what to open: concepts scored against PJ -----------------------------------------------------------------

def _concept_shares(row: dict[str, Any]) -> tuple[Any, Any]:
    if row.get("known_share_pct") is not None and row.get("pj_known_share_pct") is not None:
        return row["known_share_pct"], row["pj_known_share_pct"]
    return row["share_pct"], row["pj_share_pct"]


def _concept_bullets(row: dict[str, Any]) -> list[str]:
    here, pj = map(_pct, _concept_shares(row))
    facts = [("Supply", f"{_places(row['places'])} here ({here}), against {pj} in PJ overall" if row["places"]
              else f"none here yet, against {pj} of places in PJ overall")]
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
    table = _table(["Concept", "Places here", "Share here", "PJ overall", "Typical reviews (PJ)", "Signal"],
                   [False, True, True, True, True, False],
                   [[row["group"], str(row["places"]), *map(_pct, _concept_shares(row)),
                     _cell(row.get("pj_median_reviews"), lambda value: f"{value:,}"), row.get("signal") or "N/A"]
                    for row in _scorecard(rows)])
    first = rows[0]
    known, total = first.get("known_here"), first.get("area_restaurants")
    if isinstance(known, int) and isinstance(total, int) and known < total:
        table += ["", response("analyst.concept_known", known=known, count=total)]
    return table


# --- pricing: the competitors' price ladder ---------------------------------------------------------------------

PRICING_SUMMARY = ("competitors_here", "competitors_pj", "price_low", "price_typical", "price_average", "price_high",
                   "pj_price_typical", "pj_price_average", "pj_price_low", "pj_price_high", "area_average_price",
                   "cheapest", "dearest", "best_rated", "pj_best_rated", "every_place")


def pool_words(rows: list[dict[str, Any]]) -> dict[str, str]:
    return wording("analyst")["pool"]["every_place" if rows[0].get("every_place") else "competitors"]


def _priced(rows: list[dict[str, Any]], key: str) -> int:
    return sum(row.get(key) or 0 for row in rows if row["group"] != NOT_KNOWN)


# The area's own ladder needs enough priced competitors; with fewer, PJ's ladder is the benchmark.
def _local_ladder(rows: list[dict[str, Any]]) -> bool:
    return bool(rows[0].get("area_name")) and _priced(rows, "places") >= policy("market_mix")["min_priced_competitors"]


def _range(low: Any, high: Any) -> str:
    if low is None:
        return "–"
    return _money(low) if low == high else f"{_money(low)} to {_money(high)}"


def _pricing_table(rows: list[dict[str, Any]]) -> list[str]:
    local, tiers = _local_ladder(rows), [row for row in rows if row["group"] != NOT_KNOWN]
    key = "" if local else "pj_"
    count = (lambda row: row["places"]) if local else (lambda row: row["pj_places"])  # noqa: E731
    head = ["Price tier", "Places", "Price range", "Average price", "Average rating"] + (["PJ overall"] if local else [])
    body = [[row["group"], str(count(row)), _range(row.get(f"{key}tier_low"), row.get(f"{key}tier_high")),
             _cell(row.get("average_price" if local else "pj_average_price"), _money) if count(row) else "–",
             _rating(row.get("average_rating" if local else "pj_average_rating")) if count(row) else "–"]
            + ([_pct(row.get("pj_share_pct"))] if local else []) for row in tiers]
    table = _table(head, [False] + [True] * (len(head) - 1), body)
    unknown = next((row for row in rows if row["group"] == NOT_KNOWN and count(row)), None)
    return table + (["", response("analyst.no_price", count=count(unknown))] if unknown else [])


# The priced competitors the ladder rests on, when too few for a firm price point; None when enough.
def thin_pricing(rows: list[dict[str, Any]]) -> int | None:
    if rows[0]["analysis"] != "pricing":
        return None
    priced = _priced(rows, "places" if _local_ladder(rows) else "pj_places")
    return priced if priced < policy("market_mix")["min_priced_competitors"] else None


def _place_text(place: dict[str, Any] | None) -> str:
    if not place:
        return ""
    facts = [f"around {_money(place['average_price'])}"] if _money(place.get("average_price")) else []
    if isinstance(place.get("average_rating"), (int, float)):
        facts.append(f"rated {place['average_rating']:.1f}")
    return f"{place['restaurant_name']}" + (f" ({', '.join(facts)})" if facts else "")


def _few_local_prices(first: dict[str, Any]) -> str:
    average, low, high = (_money(first.get(key)) for key in ("price_average", "price_low", "price_high"))
    if not average:
        return ""
    return response("analyst.one_priced_figure", average=average) if low == high else \
        response("analyst.few_priced_figures", average=average, low=low, high=high)


# The price points that frame a decision: where most competitors sit, the extremes, the best rated, empty tiers.
def pricing_points(rows: list[dict[str, Any]]) -> list[str]:
    first, where, local, pool = rows[0], _where(rows), _local_ladder(rows), pool_words(rows)
    facts = []
    if first.get("area_name") and not first.get("competitors_here"):
        facts.append(("Here", response("analyst.none_here", where=where)))
    elif first.get("area_name") and not local:
        facts.append(("Here", response("analyst.few_priced_here", count=_priced(rows, "places"), where=where,
                                       figures=_few_local_prices(first), **pool)))
    low, typical, high = (("price_low", "price_typical", "price_high") if local or not first.get("area_name")
                          else ("pj_price_low", "pj_price_typical", "pj_price_high"))
    spread = first.get(low) != first.get(high)
    prefix = "" if typical == "price_typical" else "pj_"
    average = _money(first.get(f"{prefix}price_average"))
    average = response("analyst.price_average", average=average) if average and average != _money(first.get(typical)) else ""
    if first.get(typical) is not None and first.get(f"{prefix}price_q1") not in (None, first.get(f"{prefix}price_q3")):
        facts.append(("Typical", response("analyst.price_middle", typical=_money(first[typical]), average=average,
                                          count=_priced(rows, "places" if not prefix else "pj_places"), **pool,
                                          low=_money(first[f"{prefix}price_q1"]), high=_money(first[f"{prefix}price_q3"]))
                      + (f", all from {_money(first[low])} to {_money(first[high])}" if spread else "")))
    elif first.get(typical) is not None:
        facts.append(("Typical", response("analyst.price_around", typical=_money(first[typical]), average=average)
                                 + (f", from {_money(first[low])} to {_money(first[high])}" if spread else "")))
    if local and first.get("pj_price_typical") is not None:
        facts.append(("PJ overall", response("analyst.price_pj", price=_money(first["pj_price_typical"]),
                                             count=f"{first['competitors_pj']:,}", **pool)))
    count = (lambda row: row["places"]) if local else (lambda row: row["pj_places"])  # noqa: E731
    known = [row for row in rows if row["group"] != NOT_KNOWN]
    filled = [index for index, row in enumerate(known) if count(row)]
    # A tier between filled ones, or above the top one, is a gap; below the cheapest it is just not the market.
    empty = [row["group"] for index, row in enumerate(known) if not count(row) and filled and index > filled[0]]
    if empty:
        facts.append(("Empty tier", response("analyst.empty_tier", tiers=" or ".join(empty), **pool).rstrip(".")))
    best = first.get("best_rated" if not prefix else "pj_best_rated")
    if best and spread:
        facts.append(("Best rated", _place_text(best)))
    if (local or not first.get("area_name")) and first.get("area_average_price") is not None \
            and not first.get("every_place"):
        facts.append(("All places here" if local else "All places in PJ",
                      response("analyst.area_average", price=_money(first["area_average_price"]))))
    return _facts(facts)


# --- density: how packed an area's food hotspots are -----------------------------------------------------------

def _density_name(row: dict[str, Any]) -> str:
    return row["group"] if row.get("combined_areas") else area_label(row["group"])


def _density_fact(row: dict[str, Any]) -> str:
    if not row.get("vs_pj_middle"):
        return f"{row['per_km2']:,}"
    return response("analyst.density_fact", count=f"{row['per_km2']:,}", middle=f"{row['pj_middle_per_km2']:,}",
                    compared=wording("analyst")["density_against"][row["vs_pj_middle"]])


def _hotspot_fact(row: dict[str, Any]) -> str:
    if not row["hotspots"]:
        return ""
    return response("analyst.density_hotspots", count=f"{row['in_hotspots']:,}", total=f"{row['restaurants']:,}",
                    share=_pct(row["in_hotspots_pct"]), largest=_places(row["largest_hotspot"]),
                    hotspots=f"{row['hotspots']} hotspot" + ("s" if row["hotspots"] > 1 else ""))


def density_glance(rows: list[dict[str, Any]]) -> list[str]:
    named = [row for row in rows if row.get("named")]
    if len(named) != 1:
        return []
    row = named[0]
    if row.get("rank"):
        rank = response("analyst.density_rank", rank=_ordinal(row["rank"]), total=row["ranked_areas"])
    elif row.get("rank_as_one"):
        rank = response("analyst.density_rank_as_one", rank=_ordinal(row["rank_as_one"]), total=row["ranked_areas"],
                        areas=row["combined_areas"])
    else:
        rank = response("analyst.density_few", count=row["restaurants"])
    return _facts([("Open places per km²", _density_fact(row)),
                   ("Open places", response("analyst.density_spread", count=f"{row['restaurants']:,}",
                                            size=f"{row['area_km2']:g}")),
                   ("In food hotspots", _hotspot_fact(row)), ("Rank", rank)])


# Worked out in code: which named area is more packed, or that they are about the same.
def density_verdict(rows: list[dict[str, Any]]) -> str:
    first = rows[0]
    if not first.get("compared"):
        return ""
    by_name = {row["group"]: row for row in rows}
    denser, other = by_name[first["denser_area"]], by_name[first["next_area"]]
    key = "analyst.density_same" if first["density_verdict"] == "about the same" else "analyst.density_more"
    return response(key, first=_density_name(denser), second=_density_name(other),
                    a=f"{denser['per_km2']:,}", b=f"{other['per_km2']:,}", gap=first["denser_by_pct"])


def _density_table(rows: list[dict[str, Any]]) -> list[str]:
    def name(row: dict[str, Any]) -> str:
        return f"**{_density_name(row)}**" if row.get("named") and not row.get("compared") else _density_name(row)

    body, last = [], 0
    for row in rows:
        if row.get("rank") and last and row["rank"] > last + 1 and not row.get("compared"):
            body.append(["…", "", "", "", "", ""])
        last = row.get("rank") or last
        body.append([str(row["rank"]) if row.get("rank") else "–", name(row), f"{row['restaurants']:,}",
                     f"{row['area_km2']:g}", f"{row['per_km2']:,}",
                     _pct(row["in_hotspots_pct"]) if row["hotspots"] else "0%"])
    if rows[0].get("pj_middle_per_km2") is not None:
        body.append(["", "Typical PJ area", "", "", f"{rows[0]['pj_middle_per_km2']:,}", ""])
    return _table(["Rank", "Area", "Open places", "Size (km²)", "Places per km²", "In food hotspots"],
                  [True, False, True, True, True, True], body)


# --- compare areas ----------------------------------------------------------------------------------------------

NEARBY_NAMES = {"office": "Offices", "university": "Universities", "school": "Schools", "mall": "Malls",
                "hotel": "Hotels", "hospital": "Hospitals", "station": "Stations"}


def _focus_text(rows: list[dict[str, Any]]) -> str:
    first = rows[0]
    if first["mix_by"] == "residents":
        return response("analyst.residents_focus")
    if first["mix_by"] == "nearby":
        nearby = " and ".join(NEARBY_NAMES.get(kind, kind).lower() for kind in first["focus"]) + " nearby"
        return response("analyst.nearby_per_place", nearby=nearby, kind=_kind_plural(rows)) \
            if first.get("ranked_by") == "per_place" else nearby
    if not first["focus"]:
        return _kind_plural(rows)
    return _group_places(first) + _among(rows)


def _area_figure(rows: list[dict[str, Any]]) -> dict[str, str] | None:
    return wording("analyst")["area_figures"].get(rows[0].get("ranked_by"))


def area_figure_sized(rows: list[dict[str, Any]]) -> str:
    return _area_figure(rows)["sized"].format(min=rows[0]["min_averaged"], kind=sized_kind(rows),
                                              reviews=policy("market_mix")["rated_minimum_reviews"])


def _group_places(first: dict[str, Any]) -> str:
    shapes = wording("analyst")["group_places"]
    return shapes.get(first["mix_by"], shapes["other"]).format(focus=" or ".join(first["focus"]))


def _compare_title(rows: list[dict[str, Any]]) -> str:
    if rows[0]["mix_by"] in ("nearby", "residents"):
        return f"Areas ranked by {_focus_text(rows)}"
    figure = _area_figure(rows)
    if figure:
        return response("analyst.ranked_by_figure", measure=figure["measure"], order=figure["order"],
                        group=_focus_text(rows))
    return response("analyst.ranked_by_number" if rows[0].get("by_number") else "analyst.ranked_by_share",
                    group=_focus_text(rows))


def _compare_table(rows: list[dict[str, Any]]) -> list[str]:
    if rows[0]["mix_by"] == "residents":
        return [response("analyst.residents_table"), "|---|---:|---:|---:|",
                *(f"| {area_label(row['group'])} | {row['restaurants']} | {row['residents']:,} | "
                  f"{row['residents_per_restaurant']:,} |" for row in rows)]
    if rows[0]["mix_by"] == "nearby":
        kinds = rows[0]["focus"]
        return _table(["Area", _narrowed(rows).capitalize() or "Restaurants",
                       *(NEARBY_NAMES.get(kind, kind) for kind in kinds)],
                      [False, True, *(True for _ in kinds)],
                      [[area_label(row["group"]), str(row["restaurants"]),
                        *(str(row["nearby"].get(kind, 0)) for kind in kinds)] for row in rows])
    matched = "For " + " or ".join(rows[0]["focus"]) if rows[0]["mix_by"] == "target_segment" else "Matching"

    # A named area's rank is given when areas ranked above it are not in the table.
    def name(row: dict[str, Any], position: int) -> str:
        if not row.get("named"):
            return area_title(row["group"])
        return f"**{area_title(row['group'])}**" + (f" (ranked {row['rank']})" if row["rank"] != position else "")

    focused = bool(rows[0]["focus"])
    if _area_figure(rows):
        return _table(["Area", "Restaurants", *([matched] if focused else []), "Average meal price", "Average rating"],
                      [False, True, *([True] if focused else []), True, True],
                      [[name(row, position), str(row["restaurants"]), *([str(row["places"])] if focused else []),
                        _money(row.get("average_price")) or "–", _rating(row.get("average_rating"))]
                       for position, row in enumerate(rows, 1)])
    return _table(["Area", "Restaurants", *([matched, "Share"] if focused else []), "Average rating"],
                  [False, True, *([True, True] if focused else []), True],
                  [[name(row, position), str(row["restaurants"]),
                    *([str(row["places"]), _pct(row["share_pct"])] if focused else []),
                    _rating(row.get("average_rating"))] for position, row in enumerate(rows, 1)])


# Worked out in code: the share across PJ to read the table against, and the area with the most in number when
# that is not the one with the highest share.
def compare_highlights(rows: list[dict[str, Any]]) -> list[str]:
    first, lines = rows[0], []
    if first["mix_by"] == "residents":
        count = first.get("pj_residents_per_restaurant")
        return [response("analyst.residents_pj", count=f"{count:,}")] if count else lines
    if first["mix_by"] == "nearby":
        return lines
    if _area_figure(rows) and first.get("rough_average"):
        lines.append(response("analyst.rough_average", min=policy("market_mix")["min_averaged_places"],
                              kind=_focus_text(rows)))
    if _area_figure(rows) and first.get("pj_average_price") is not None:
        lines.append(response("analyst.pj_figures", kind=_focus_text(rows), price=_money(first["pj_average_price"]),
                              rating=_rating(first.get("pj_average_rating"))))
    if first.get("pj_share_pct") is not None:
        lines.append(response("analyst.pj_share", share=_pct(first["pj_share_pct"]), kind=_kind_plural(rows),
                              matching=_group_places(first)))
    leaders = [row for row in rows if row["group"] in (first.get("most_places") or [])]
    if leaders and first not in leaders:
        names = " and ".join(area_label(row["group"]) for row in leaders)
        lines.append(response("analyst.most_in_number" if len(leaders) == 1 else "analyst.most_in_number_tied",
                              areas=names, count=leaders[0]["places"]))
    return lines


# --- the briefing -----------------------------------------------------------------------------------------------

def _focused(rows: list[dict[str, Any]]) -> bool:
    return rows[0]["analysis"] == "mix" and bool(rows[0].get("focus"))


def _default_answer(rows: list[dict[str, Any]]) -> str:
    where, kind = _where(rows), rows[0]["analysis"]
    if kind == "compare_areas":
        figure = _area_figure(rows)
        return f"Here is how the areas compare on {figure['measure'] if figure else _focus_text(rows)}."
    if kind == "pricing":
        return response("analyst.price_default", where=where, **pool_words(rows))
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


# A sentence naming every compared area repeats the app's verdict.
def _restates(sentence: str, rows: list[dict[str, Any]]) -> bool:
    text = sentence.casefold()
    compared = [row for row in rows if row.get("compared")]

    def names(row: dict[str, Any]) -> set[str]:
        code, _, rest = _density_name(row).partition(" (")
        return {code.casefold(), *(part.strip().casefold() for part in rest.rstrip(")").split(",") if part.strip())}

    return bool(compared) and all(any(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text) for name in names(row))
                                  for row in compared)


# A verdict the app worked out opens the answer; the model's words follow it.
def _with_verdict(answer: str, rows: list[dict[str, Any]]) -> str:
    verdict = density_verdict(rows) if rows[0]["analysis"] == "density" else ""
    if not verdict:
        return answer
    rest = re.sub(rf"^{re.escape(MARKET_HEDGE)},?\s*", "", answer, flags=re.IGNORECASE)
    rest = "" if rest == _default_answer(rows) else " ".join(
        sentence for sentence in re.split(r"(?<=[.!?])\s+", rest) if not _restates(sentence, rows))
    rest = rest[:1].upper() + rest[1:]
    return f"Based on the available market data, {verdict}" + (f" {rest}" if rest else "")


def render_mix(rows: list[dict[str, Any]], payload: dict | None = None, business: bool = True,
               partial: bool = False) -> str:
    if payload is not None and not _text_of(payload.get("answer")):
        raise ValueError("invalid_response_json")
    payload = payload or {}
    rows = _for_reader(rows, business)
    answer = _with_verdict(_opening(payload, rows), rows)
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
        # Named places are all compared, whatever their size.
        sized = "" if rows[0].get("by_number") or rows[0].get("around_m") else \
            f" ({area_figure_sized(rows)})" if _area_figure(rows) else \
            f" (areas with {rows[0]['min_restaurants']}+ open {sized_kind(rows)})"
        lines += ["", f"**{_compare_title(rows)}**{sized}", "", *_compare_table(rows)]
        highlights = compare_highlights(rows)
        if highlights:
            lines += ["", f"**{response('analyst.stands_out')}**", *(f"- {line}" for line in highlights)]
    elif kind == "pricing":
        title = response("analyst.ladder" if _local_ladder(rows) else "analyst.ladder_pj", where=where, **pool_words(rows))
        lines += ["", f"**{title}**", "", *_pricing_table(rows), "", f"**{response('analyst.price_points')}**",
                  *pricing_points(rows)]
    elif kind == "density":
        glance = density_glance(rows)
        if glance:
            lines += ["", f"**{response('analyst.at_a_glance')}**", *glance]
        title = response("analyst.density_compared" if rows[0].get("compared") else "analyst.density_table")
        lines += ["", f"**{title}**", "", *_density_table(rows)]
    elif not _focused(rows):
        glance = mix_glance(rows)
        if glance:
            lines += ["", f"**{response('analyst.at_a_glance')}**", *glance]
        first = DIMENSIONS.get(rows[0].get("mix_by"), DIMENSIONS["type"])[1]
        lines += ["", *_mix_table(rows, first)]
    lines += market_method(rows)
    if partial and "recommendation" not in payload:
        return "\n".join(lines)
    # The app states a saturation decision itself; the model adds why it fits.
    decision = entry_decision(rows) if _focused(rows) else None
    advice = _sentence(_plain_words(_text_of(payload.get("recommendation")))) if _text_of(payload.get("recommendation")) else ""
    if decision:
        # The model is asked for one sentence, the reason; anything before it restates the decision.
        reason = re.split(r"(?<=[.!?])\s+", advice)[-1] if advice else ""
        advice = " ".join(part for part in (_sentence(decision[0].upper() + decision[1:]), reason) if part)
    if business and thin_pricing(rows) is None:
        plain = {"next_steps": [_plain_words(_text_of(step)) for step in payload.get("next_steps") or []],
                 "risk": _plain_words(_text_of(payload.get("risk")))}
        lines += advice_lines(advice, plain)
    return "\n".join(lines)


AREA_PEOPLE = {"area_residents": "estimated residents in the area",
               "area_residents_per_restaurant": "estimated residents per restaurant in the area",
               "pj_residents_per_restaurant": "estimated residents per restaurant across PJ",
               "residents_per_place": "estimated residents for each place of the group here",
               "pj_residents_per_place": "estimated residents for each place of the group across PJ"}


def _for_reader(rows: list[dict[str, Any]], business: bool) -> list[dict[str, Any]]:
    kind = "focus" if _focused(rows) else rows[0]["analysis"]
    if rows[0].get("mix_by") == "residents" or business and kind in policy("market_mix")["residents_for"]:
        return rows
    return [{key: value for key, value in row.items() if key not in AREA_PEOPLE} for row in rows]


def _evidence(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    hidden = {"analysis", "area_name", "area_names", "areas_left_out", "area_restaurants", "pj_restaurants", "score",
              "all_median_reviews", "mix_by", "category", "cuisines", "focus", "most_places", "min_restaurants", "by_number",
              "ranked_by", "min_averaged", "rough_average",
              "around_m",
              "compared", "denser_area", "next_area", "density_verdict", "denser_by_pct", "pj_middle_per_km2",
              "demand_basis", "small_sample", "existing_ids", "together_places", "together_share_pct",
              "pj_together_share_pct", "known_here", *PRICING_SUMMARY, *AREA_PEOPLE}
    # Plain names, so the model's words never echo field names such as pj_median_reviews.
    plain = {"pj_median_reviews": "typical Google reviews per place across PJ",
             "pj_places": "places across PJ",
             "pj_share_pct": "share across PJ %", "share_pct": "share in this area %",
             "known_share_pct": "share in this area among places with a known value %",
             "pj_known_share_pct": "share across PJ among places with a known value %",
             "compared_with_pj": "compared with PJ (among places with a known value)",
             "pj_average_price": "average price across PJ", "existing": "most reviewed places in this area",
             "pj_average_rating": "average rating across PJ", "places": "places in this area",
             "named": "the area the user asked about", "per_km2": "open places per km2 across the whole area",
             "area_km2": "area size km2", "vs_pj_middle": "places per km2 compared with a typical PJ area",
             "few_places": "too few places to rank", "largest_hotspot": "places in its largest food hotspot",
             "in_hotspots": "places in food hotspots", "in_hotspots_pct": "share of places in food hotspots %", "ranked_areas": "areas ranked", "most_in": "areas with the most of them (count)",
             "median_reviews": "Google reviews of a typical one",
             "demand": "how busy they are against the same kind across PJ",
             "demand_reviews": "Google reviews of a typical one, for demand",
             "demand_against": "Google reviews of the typical one it is compared with",
             "reviewed_places": "places here with a review count", "priced_places": "places here with a known price",
             "rated_places": f"places here rated from {policy('market_mix')['rated_minimum_reviews']}+ reviews",
             "residents": "estimated residents", "residents_per_restaurant": "estimated residents per restaurant",
             "all_median_reviews": "Google reviews of a typical place of any kind",
             "restaurants": f"{_narrowed(rows) or 'restaurants'} in this area",
             "per_place": f"nearby places for each of its {_kind_plural(rows)}"}
    if rows[0]["analysis"] == "compare_areas":
        plain["places"] = "nearby places around its restaurants" if rows[0].get("mix_by") == "nearby" \
            else "matching places in this area"
    return [{plain.get(key, key): value for key, value in row.items() if key not in hidden
             and value not in (None, [], "")} for row in rows]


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
            "places_in_any_group_asked_about": f"{first['together_places']:,} of {first['area_restaurants']:,} "
                                               f"({_pct(first['together_share_pct'])})"
            if _focused(rows) and first.get("together_places") is not None else None,
            "share_in_any_group_asked_about_across_PJ": _pct(first["pj_together_share_pct"])
            if _focused(rows) and first.get("pj_together_share_pct") is not None else None,
            "competition_level_here": competition_level(rows) if _focused(rows) else None,
            "entry_decision": entry_decision(rows) if _focused(rows) else None,
            "too_few_recorded_here_to_compare_with_PJ": True if _focused(rows) and len(rows) == 1
            and first.get("area_name") and "compared_with_pj" not in first else None,
            "at_a_glance": glance or None,
            "price_points": pricing_points(rows) if kind == "pricing" else None,
            "places_priced": pool_words(rows).get("meaning") if kind == "pricing" else None,
            "top_opportunities_in_order": [row["group"] for row in rows if row.get("role") == "Top opportunity"]
            if kind == "what_to_open" else None,
            "areas_compared_on": _focus_text(rows) if kind == "compare_areas" else None,
            "share across all of PJ %": first.get("pj_share_pct") if kind == "compare_areas" else None,
            "what_stands_out_across_areas": compare_highlights(rows) if kind == "compare_areas" else None,
            "too_few_priced_competitors_for_a_firm_price": thin_pricing(rows),
            "comparison_the_app_opens_with": (density_verdict(rows) or None) if kind == "density" else None,
            "typical_PJ_area": response("analyst.density_middle", count=f"{first['pj_middle_per_km2']:,}")
            if kind == "density" and first.get("pj_middle_per_km2") is not None else None}


def mix_answer(user_query: str, rows: list[dict[str, Any]], note: str | None, conversation_context: str,
               deadline: float | None, on_answer: Callable[[str], None] | None, business: bool,
               places: tuple[str, ...] = ()) -> AnswerResult:
    rows = _for_reader(rows, business or rows[0]["analysis"] in ("what_to_open", "pricing"))
    # Market analyses always end with advice.
    business = True
    fallback = render_mix(rows, business=business)
    if note:
        fallback = lead_with(note, fallback)
    prompt = _earlier_chat(conversation_context) + f"Latest question: {user_query}\n\nSummary: " + \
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
            return AnswerResult(status="fallback", text=fallback, places=places)
    except TurnCancelled:
        raise
    except Exception as exc:
        kg_debug("Answer used the written-out fallback", {"reason": f"{type(exc).__name__}: {exc}"})
        return AnswerResult(status="fallback", text=fallback, places=places)
    answer = _without_markers(answer)
    return AnswerResult(status="success", text=lead_with(note, answer), used_llm=True,
                        places=places)
