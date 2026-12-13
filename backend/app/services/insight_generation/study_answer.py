import re
from collections import Counter
from typing import Any, Callable

from .answer_text import TIER_WORDS, _and, _sentence, _text_of, area_label, clean_opening
from ..shared.messages import response, wording
from .competition_landscape import settings as landscape_settings
from .market_mix import COMPARED
from .market_study import settings as market_settings
from .presentation import money_label, time_label

MIX_WORDS = {"casual_restaurant": "casual restaurants", "fast_food": "fast-food outlets", "bar_pub": "bars and pubs",
             "fine_dining": "fine-dining restaurants", "bakery": "bakeries", "hawker_stall": "hawker stalls"}
# Compared in code, because the model compares numbers unreliably.
STUDY_MEASURES = (("restaurants", max, "largest restaurant market"), ("reviews", max, "most Google reviews"),
                  ("competitor_share", min, "lowest competitor share"), ("competitors", min, "fewest direct competitors"),
                  ("competitors", max, "most direct competitors"),
                  ("competitor_rating", min, "weakest-rated competitors"),
                  ("competitor_rating", max, "strongest-rated competitors"),
                  ("competitor_reviews_avg", max, "busiest competitors"),
                  ("area_price", max, "highest average spending"), ("area_price", min, "lowest average spending"),
                  ("hotspot_density", max, "densest food hotspots"))


def _money(value: Any) -> str | None:
    return money_label(value, "MYR") if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _study_highlights(rows: list[dict[str, Any]]) -> list[list[str]]:
    highlights: list[list[str]] = [[] for _ in rows]
    for key, pick, label in STUDY_MEASURES:
        values = [(row[key], index) for index, row in enumerate(rows) if isinstance(row.get(key), (int, float))]
        if len(values) < 2 or len({value for value, _ in values}) == 1:
            continue
        best = pick(value for value, _ in values)
        highlights[next(index for value, index in values if value == best)].append(label)
    return highlights


def _mix(kinds: list[str]) -> str | None:
    words = [MIX_WORDS.get(kind, kind.replace("_", " ") + "s") for kind in kinds if kind and kind != "other"]
    return _and(words) or None


NEARBY_SHOWN = 3


def _nearby_customers(places: dict[str, int] | None) -> str | None:
    nearby = market_settings()["nearby"]
    kinds = sorted((kind for kind, count in (places or {}).items() if count and kind in nearby),
                   key=lambda kind: -places[kind])[:NEARBY_SHOWN]
    return _and([f"{places[kind]} {PLURALS.get(kind, kind + 's') if places[kind] > 1 else kind} "
                 f"({nearby[kind]['customers']})" for kind in kinds]) or None


def _against_pj(share: float | None, pj: float | None) -> str | None:
    if share is None or pj is None:
        return None
    return "about the same as PJ overall" if abs(share - pj) < 1 else (
        "lower than PJ overall" if share < pj else "higher than PJ overall")


# Price from the concept's competitors only. Fallback order: same positioning, the area's, then all of PJ.
def _benchmark_price(row: dict[str, Any]) -> float | None:
    if row["target_price"]:
        return row["target_price"]
    if row["price_position"] == "premium":
        return row["premium_competitor_price"] or row["competitor_price_high"] or row["pj"].get("competitor_price")
    if row["price_position"] == "budget":
        return row["budget_competitor_price"] or row["competitor_price_low"] or row["pj"].get("competitor_price")
    return row["competitor_price"] or row["pj"].get("competitor_price")


def _competitor_text(place: dict[str, Any]) -> str:
    facts = [f"{place['average_rating']:.1f}" if isinstance(place.get("average_rating"), (int, float)) else None,
             f"{place['review_count']:,} reviews" if isinstance(place.get("review_count"), int) else None,
             f"around {_money(place.get('average_price'))}" if _money(place.get("average_price")) else None]
    facts = [fact for fact in facts if fact]
    return place.get("restaurant_name", "") + (f" ({', '.join(facts)})" if facts else "")


def _study_evidence(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    evidence = []
    for row, highlights in zip(rows, _study_highlights(rows)):
        pj = row["pj"]
        prices = (f"{_money(row['competitor_price_low'])} to {_money(row['competitor_price_high'])}, around "
                  f"{_money(row['competitor_price'])} on average" if row["competitor_price"] is not None else None)
        item = {
            "area": area_label(row["area_name"]), "role": row["role"],
            "opportunity score out of 100": row["score"] if row["show_score"] else None,
            "user's objective": row["objective"], "user's price position": row["price_position"],
            "user's target price": _money(row["target_price"]),
            "restaurants": row["restaurants"], "Google reviews": row["reviews"],
            "reviews per restaurant": row["reviews_per_restaurant"], "restaurant mix": _mix(row["restaurant_mix"]),
            "estimated residents": row.get("residents"),
            "estimated residents per restaurant": row.get("residents_per_restaurant"),
            "PJ estimated residents per restaurant": pj.get("residents_per_restaurant"),
            "likely customers (AI-inferred)": _and(row["customers"]) or None,
            "nearby places and who they could bring": _nearby_customers(row["nearby_places"]),
            "food hotspots (restaurants packed within 200 m)": _hotspot_text(row["clusters"])
            if row.get("clusters") else "none recorded",
            "direct competitors": row["competitors"], "competitor share %": row["competitor_share"],
            "PJ competitor share %": pj["competitor_share"],
            "areas with the most direct competitors across PJ": _and([f"{count} in {area_label(area)}"
                                                                     for area, count in pj.get("competitors_most_in") or []]) or None,
            "competition compared with PJ": _level(row) or _against_pj(row["competitor_share"], pj["competitor_share"]),
            **_landscape_evidence(row),
            "average competitor rating": row["competitor_rating"],
            "competitor reviews in total": row["competitor_reviews"],
            "average reviews per competitor": row["competitor_reviews_avg"],
            "competitor prices (estimates)": prices,
            "area average price (estimate)": _money(row["area_price"]),
            "price benchmark for a new outlet": _money(_benchmark_price(row)),
            "premium competitors' average price": _money(row["premium_competitor_price"]),
            "budget competitors' average price": _money(row["budget_competitor_price"]),
            "competitor price tiers": {TIER_WORDS.get(tier, tier): count
                                       for tier, count in row["competitor_tiers"].items()} or None,
            "main competitors": [_competitor_text(place) for place in row["main_competitors"]] or None,
            "highest-rated competitor": _competitor_text(row["top_rated"]) if row["top_rated"] else None,
            "lowest-rated competitor": _competitor_text(row["lowest_rated"]) if row["lowest_rated"] else None,
            "negative share of sampled competitor reviews %": row["negative_share"],
            "sampled competitor reviews": row["sentiment_sample"] if row["negative_share"] is not None else None,
            "stands out for": highlights or None,
        }
        evidence.append({key: value for key, value in item.items() if value not in (None, "", [], {})})
    return evidence


# Every figure is written here, never by the model.
def render_area_analysis(rows: list[dict[str, Any]], payload: dict | None = None, partial: bool = False) -> str:
    if payload is not None and not _text_of(payload.get("answer")):
        raise ValueError("invalid_response_json")
    payload = payload or {}
    notes: dict[int, dict] = {}
    for item in payload.get("areas") or []:
        match = re.fullmatch(r"A(\d+)", str(item.get("record_id", ""))) if isinstance(item, dict) else None
        if match and 1 <= int(match[1]) <= len(rows):
            notes[int(match[1])] = item
    payload = _measured(payload)
    answer = _text_of(payload.get("answer"))
    # Keep the briefing's standard opening; clean_opening would strip it.
    if not answer.lower().startswith("based on the available market data"):
        answer = clean_opening(answer)
    lines = []
    lines.append(_bold_area(_sentence(answer), rows[0]) if answer else _study_summary(rows))
    shown = rows[:max(notes, default=0)] if partial else rows
    # One named area is an assessment of it, not a list of recommended locations.
    single = len(rows) == 1
    if shown and not single:
        lines += ["", "**Recommended locations**"]
    for index, row in enumerate(shown, 1):
        note = notes.get(index, {})
        lines += ["", f"**{'' if single else f'{index}. '}{area_label(row['area_name'])} — {row['role']}**"]
        if _text_of(note.get("summary")):
            lines.append(_sentence(_text_of(note["summary"])))
        lines += [f"- **{name}:** {value}." for name, value in _study_bullets(row, in_table=len(rows) > 1)]
        if _text_of(note.get("closing")):
            lines += ["", _sentence(_text_of(note["closing"]))]
        missing = _missing_concepts(row)
        if missing:
            lines += ["", f"**What {area_label(row['area_name'])} lacks{_among(row)}**", *missing]
        if single and row.get("landscape"):
            lines += ["", f"**{response('analyst.landscape_title', where=area_label(row['area_name']))}**", "",
                      *_landscape_table(row), "", _stands(row)]
    done = not partial or "recommendation" in payload
    # One area's figures are already in its bullets; a table only adds a comparison.
    if done and len(rows) > 1:
        lines += ["", "**Overall comparison**", "", *_study_table(rows)]
    others = _others(rows[0]) if done and rows else []
    if others:
        lines += ["", f"**{response('analyst.landscape_others')}**", "", *others]
    most_in = rows[0]["pj"].get("competitors_most_in") if done and rows else None
    if most_in:
        lines += ["", response("analyst.competitors_across_pj", count=f"{rows[0]['pj']['competitors']:,}",
                               names=_and([f"{count} in {area_label(area)}" for area, count in most_in]))]
    if done and _text_of(payload.get("recommendation")):
        lines += ["", "**My recommendation**", _sentence(_text_of(payload["recommendation"]))]
    elif done and not payload:
        lines += ["", STUDY_NEXT_STEP]
    return "\n".join(lines)


EXPOSURE_CLAIMS = (
    (re.compile(r"\bmaximi[sz]e (?:its |your |the )?(?:exposure|visibility)\b", re.IGNORECASE),
     "reach a larger existing market"),
    (re.compile(r"\bmaximum (?:existing )?(?:market )?(?:exposure|visibility)\b", re.IGNORECASE),
     "a larger existing market"),
    (re.compile(r"\bhigh[- ]exposure\b", re.IGNORECASE), "larger-market"),
    (re.compile(r"\b(?:choice|pick|option) for exposure\b", re.IGNORECASE), "choice for a larger existing market"),
)


# Tones down overclaiming wording, e.g. "maximum exposure" -> "a larger existing market".
def _measured(payload: Any) -> Any:
    if isinstance(payload, dict):
        return {key: value if key == "record_id" else _measured(value) for key, value in payload.items()}
    if isinstance(payload, list):
        return [_measured(item) for item in payload]
    if isinstance(payload, str):
        for pattern, plain in EXPOSURE_CLAIMS:
            payload = pattern.sub(plain, payload)
    return payload


STUDY_NEXT_STEP = ("**Next step:** check rents, pedestrian traffic, visibility and competitor locations at specific "
                   "sites before deciding.")


# Without the answer model: what the figures themselves show, worked out here.
def _study_summary(rows: list[dict[str, Any]]) -> str:
    name = lambda row: area_label(row["area_name"])  # noqa: E731
    if len(rows) == 1:
        return f"Here is how {name(rows[0])} compares with Petaling Jaya overall, based on the available figures."
    largest = max(rows, key=lambda row: row["restaurants"])
    shares = [row for row in rows if row["competitor_share"] is not None]
    lowest = min(shares, key=lambda row: row["competitor_share"]) if shares else None
    text = f"Based on the available figures, {name(largest)} has the largest restaurant market among the areas compared"
    if lowest and lowest is not largest:
        text += f", while {name(lowest)} has the lowest share of direct competitors"
    return text + "."


def _bold_area(answer: str, row: dict[str, Any]) -> str:
    if "**" in answer:
        return answer
    name = str(row.get("area_name") or "")
    for candidate in dict.fromkeys(filter(None, [area_label(name), name.split(" (")[0], _area_place(name)])):
        found = re.search(rf"(?<!\w){re.escape(candidate)}(?!\w)", answer)
        if found:
            return answer[:found.start()] + f"**{found[0]}**" + answer[found.end():]
    return answer


def _area_place(name: str) -> str | None:
    match = re.fullmatch(r"(.+?)\s*\((.+)\)", name)
    return match[2].split(",")[0].strip() if match else None


# Which facts lead depends on what the user is after; at most STUDY_FACTS of them, the main competitors last.
STUDY_FACTS = 5
FACT_ORDER = {
    "balanced": ("market", "competition", "competitor_price", "hotspots", "rating"),
    "exposure": ("market", "hotspots", "competition", "competitor_price", "rating"),
    "low_competition": ("competition", "market", "competitor_price", "hotspots", "rating"),
    "price": ("area_price", "competitor_prices", "competition", "market", "hotspots"),
    "strongest_market": ("competition", "competitor_reviews", "rating", "market", "hotspots"),
}


# "49 places in 3 food clusters at about 140 restaurants per km²".
def _hotspot_text(clusters: dict[str, Any], density: bool = True) -> str:
    count = f"{clusters['clusters']} food cluster{'s' if clusters['clusters'] != 1 else ''}"
    at = f" at about {clusters['density']:,.0f} restaurants per km²" if density else ""
    return f"{clusters['clustered']:,} places in {count}{at}"


# For a single named area: the concepts of the kind asked about that it lacks, from the what-to-open analysis.
def _missing_concepts(row: dict[str, Any]) -> list[str]:
    lines = []
    for gap in row.get("concept_gaps") or []:
        here = "none here yet" if not gap["places"] else f"{gap['places']} here ({gap['share_pct']:g}%)"
        kind = row.get("concept_kind") or "places"
        lines.append(f"- **{gap['group']}:** {here}, against {gap['pj_share_pct']:g}% of {kind} across PJ; a typical "
                     f"one across PJ has {gap['pj_median_reviews']:,} Google reviews.")
    return lines


def _among(row: dict[str, Any]) -> str:
    return f" among {row['concept_kind']}" if row.get("concept_kind") else ""


# Facts the comparison table already shows are left out of each area's bullets when areas are compared.
IN_TABLE = ("market", "competition", "area_price")


def _study_bullets(row: dict[str, Any], in_table: bool = False) -> list[tuple[str, str]]:
    pj, competitors = row["pj"], row["competitors"]
    facts: dict[str, tuple[str, str] | None] = {
        "market": ("Market size", f"{row['restaurants']} restaurants and {row['reviews']:,} Google reviews"),
        "competition": ("Competition", (
            f"{competitors} direct competitor{'s' if competitors != 1 else ''}, {row['competitor_share']:g}% of local "
            "restaurants" + (f" (PJ: {pj['competitor_share']:g}%)" if pj.get("competitor_share") is not None else "")
            + (f", {_level(row)}" if _level(row) else "")
        ) if competitors else "No matching direct competitors are currently recorded in this area"),
        "competitor_price": ("Average competitor price", f"{_money(row['competitor_price'])} per person (estimated)")
        if row["competitor_price"] is not None else
        ("Average area price", f"{_money(row['area_price'])} per person (estimated)")
        if row["area_price"] is not None else None,
        "area_price": ("Average area price", f"{_money(row['area_price'])} per person (estimated)")
        if row["area_price"] is not None else None,
        "competitor_prices": ("Competitor prices", (
            f"{_money(row['competitor_price_low'])} to {_money(row['competitor_price_high'])}, around "
            f"{_money(row['competitor_price'])} on average (estimated)"
            if row["competitor_price_low"] != row["competitor_price_high"]
            else f"around {_money(row['competitor_price'])} (estimated)")) if row["competitor_price"] is not None else None,
        "rating": (("Average rating", f"{row['competitor_rating']:.1f} among {row['rated_competitors']} competitors "
                                      "with rating data") if row["rated_competitors"] != 1
                   else ("Competitor rating", f"{row['competitor_rating']:.1f}"))
        if row["competitor_rating"] is not None else None,
        "competitor_reviews": ("Competitor reviews", f"{row['competitor_reviews']:,} in total")
        if row["competitor_reviews"] is not None else None,
        "nearby": ("Nearby", _nearby_customers(row["nearby_places"]))
        if row.get("customer_focus") and row["nearby_places"] else None,
        # The comparison table carries the density, so a compared area's bullet leaves it out.
        "hotspots": ("Food hotspots", _hotspot_text(row["clusters"], density=not in_table))
        if row.get("clusters") else None,
    }
    goal = "price" if row["price_position"] in ("premium", "budget") or row["target_price"] else row["objective"]
    order = ("nearby", *FACT_ORDER.get(goal, FACT_ORDER["balanced"])) if row.get("customer_focus") \
        else FACT_ORDER.get(goal, FACT_ORDER["balanced"])
    shown = [facts[key] for key in order if facts.get(key) and not (in_table and key in IN_TABLE)][:STUDY_FACTS - 1]
    # Branches of one name read as one competitor with a count ("Mixue (2 branches)"), never "Mixue and Mixue".
    branches = Counter(place["restaurant_name"] for place in row["main_competitors"])
    rivals = [f"{name} ({count} branches)" if count > 1 else name for name, count in branches.items()]
    if rivals:
        shown.append(("Main competitors" if len(rivals) > 1 else "Main competitor", _and(rivals)))
    return shown


def _study_table(rows: list[dict[str, Any]]) -> list[str]:
    def cell(value: Any, text: Callable[[Any], str]) -> str:
        return text(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else "N/A"

    measures = [
        ("Restaurants", lambda row: cell(row.get("restaurants"), lambda value: f"{value:,}")),
        ("Direct competitors", lambda row: cell(row.get("competitors"), lambda value: f"{value:,}")),
        ("Competitor share", lambda row: cell(row.get("competitor_share"), lambda value: f"{value:g}%")),
        ("Total Google reviews", lambda row: cell(row.get("reviews"), lambda value: f"{value:,}")),
        ("Average area price", lambda row: cell(row.get("area_price"), _money)),
        ("Hotspot density (per km²)", lambda row: cell(row.get("hotspot_density"), lambda value: f"{value:,.0f}")),
        *_landscape_measures(),
    ]
    # The same name as each area's card above, so the reader can match them.
    names = [area_label(row["area_name"]) for row in rows]
    table = ["| Criteria | " + " | ".join(names) + " |", "|---|" + "---:|" * len(rows)]
    return table + ["| " + name + " | " + " | ".join(value(row) for row in rows) + " |" for name, value in measures
                    if any(value(row) != "N/A" for row in rows)]


PLURALS = {"university": "universities"}


# --- competition and demand against PJ (competition_landscape) ----------------------------------------------------

def _level(row: dict[str, Any]) -> str | None:
    compared = (row.get("landscape") or {}).get("competition")
    return wording("landscape")["levels"][COMPARED.index(compared)] if compared in COMPARED else None


def _clock(text: str) -> str:
    hour, minute = text.split(":")
    return time_label(int(hour), int(minute))


def _pct(value: Any) -> str | None:
    return f"{value:g}%" if isinstance(value, (int, float)) else None


def _demand_word(row: dict[str, Any], capital: bool = False) -> str | None:
    word = wording("landscape")["demand"].get((row.get("landscape") or {}).get("demand"))
    return word[:1].upper() + word[1:] if word and capital else word


def _group(row: dict[str, Any]) -> dict[str, str] | None:
    name = (row.get("landscape") or {}).get("group")
    return wording("landscape")["groups"].get(name) if name else None


# The named area's figures beside all of PJ: diner traffic, demand, trading hours and parking.
def _landscape_table(row: dict[str, Any]) -> list[str]:
    facts, pj = row["landscape"], row["pj_landscape"]["pj"]
    words, values = wording("landscape"), landscape_settings()
    late, lunch = _clock(values["late_time"]), _clock(values["lunch_time"])
    count = lambda value: f"{value:,.0f}" if isinstance(value, (int, float)) else None  # noqa: E731
    measures = [
        (words["measures"]["reviews_per_restaurant"], count(facts["reviews_per_restaurant"]),
         count(pj["reviews_per_restaurant"])),
        (words["measures"]["residents_per_restaurant"], count(facts.get("residents_per_restaurant")),
         count(pj.get("residents_per_restaurant"))),
        (words["measures"]["demand_ratio"], _demand_word(row, capital=True), None),
        (words["measures"]["late_share"].format(time=late), _pct(facts["late_share"]), _pct(pj["late_share"])),
        (words["measures"]["lunch_share"].format(time=lunch), _pct(facts["lunch_share"]), _pct(pj["lunch_share"])),
        (words["measures"]["parking_share"], _pct(facts["parking_share"]), _pct(pj["parking_share"])),
        (words["measures"]["competitors_late"].format(time=late),
         f"{facts['competitors_late']} of {facts['competitors']}" if facts["competitors"] else None, None),
    ]
    head = [f"| {words['columns']['measure']} | {area_label(row['area_name'])} | {words['columns']['typical']} |",
            "|---|---:|---:|"]
    return head + [f"| {name} | {here} | {other or '–'} |" for name, here, other in measures if here is not None]


def _stands(row: dict[str, Any]) -> str:
    group, where = _group(row), area_label(row["area_name"])
    if group:
        return response("analyst.landscape_stands", where=where, group=group["label"], meaning=group["meaning"])
    return response("analyst.landscape_between", where=where, compared=_level(row) or "",
                    meaning=_demand_word(row) or "")


# Other areas worth a look (the best groups, most demand first), in one short table.
def _others(row: dict[str, Any]) -> list[str]:
    found = (row.get("pj_landscape") or {}).get("others") or []
    if not found:
        return []
    words = wording("landscape")
    columns = words["columns"]
    # Every suggested area is busy (policy suggested_groups), so the verdict says it and demand needs no column.
    lines = [f"| {columns['area']} | {columns['competitors']} | {columns['verdict']} |", "|---|---:|---|"]
    for area in found:
        group = words["groups"][area["group"]]
        lines.append(f"| {area_label(area['area_name'])} | {area['competitors']} | {group['label']}: {group['meaning']} |")
    return lines


def _landscape_measures() -> list[tuple[str, Callable[[dict[str, Any]], str]]]:
    words, values = wording("landscape")["measures"], landscape_settings()
    pick = lambda key: lambda row: _pct((row.get("landscape") or {}).get(key)) or "N/A"  # noqa: E731
    return [(words["competition"], lambda row: _level(row) or "N/A"),
            (words["demand_ratio"], lambda row: _demand_word(row, capital=True) or "N/A"),
            (words["late_share"].format(time=_clock(values["late_time"])), pick("late_share")),
            (words["parking_share"], pick("parking_share"))]


def _landscape_evidence(row: dict[str, Any]) -> dict[str, Any]:
    facts = row.get("landscape")
    if not facts:
        return {}
    pj, values, group = row["pj_landscape"]["pj"], landscape_settings(), _group(row)
    late, lunch = _clock(values["late_time"]), _clock(values["lunch_time"])
    both = lambda here, whole: f"{here} (all of PJ: {whole})" if here and whole else here  # noqa: E731
    others = (row["pj_landscape"].get("others") or [])
    return {
        "verdict on competition and demand": f"{group['label']}: {group['meaning']}" if group else None,
        "demand (reviews per place, nearby places and residents per place)": _demand_word(row),
        "Google reviews per place": both(facts["reviews_per_restaurant"], pj["reviews_per_restaurant"]),
        f"places open after {late}": both(_pct(facts["late_share"]), _pct(pj["late_share"])),
        f"places open at {lunch}": both(_pct(facts["lunch_share"]), _pct(pj["lunch_share"])),
        "places listing parking on Google": both(_pct(facts["parking_share"]), _pct(pj["parking_share"])),
        f"direct competitors open after {late}": f"{facts['competitors_late']} of {facts['competitors']}"
        if facts["competitors"] else None,
        "other areas worth a look": [f"{area_label(area['area_name'])} "
                                     f"({wording('landscape')['groups'][area['group']]['label']})" for area in others]
        or None,
    }
