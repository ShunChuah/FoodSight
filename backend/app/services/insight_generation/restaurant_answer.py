import re
from collections import Counter
from typing import Any

from ..query_generation.coverage import short_area
from ..shared.messages import response, wording
from .answer_prompts import CARD_FIELDS
from .answer_text import _sentence, _without_markers, _without_technical, area_label, clean_opening
from .presentation import distance_phrase, hours_label, money_label
from .restaurant_card import _profile_card

BRANCH_ONLY = ("area", "address", "nearest_station", "station", "station_type", "station_distance_m", "hours",
               "hours_today", "open_now", "opens_at", "weekly_hours", "facilities", "phone", "website", "brand_figures")


def _key_words(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9]+", text.casefold()) if len(word) >= 4 or any(c.isdigit() for c in word)}


def _beyond_note(introduction: str, note: str) -> str:
    said = _key_words(note)
    kept = [sentence for sentence in re.split(r"(?<=[.!?])\s+", introduction.strip())
            if not _key_words(sentence) <= said]
    return " ".join(kept)


def _render_model_answer(payload: dict | None, rows: list[dict[str, Any]], card: bool = False,
                         question: str = "", compare: bool = False, note: str = "") -> str:
    # An opening removed by the checks gets a default, unless the app's note is shown.
    if not payload or not isinstance(payload.get("introduction"), str):
        raise ValueError("invalid_response_json")
    if note:
        payload = {**payload, "introduction": _beyond_note(payload["introduction"], note)}
    descriptions = {}
    for item in payload.get("restaurants") or []:
        text = item.get("best_for" if compare else "description") if isinstance(item, dict) else None
        if isinstance(text, str):
            match = re.fullmatch(r"R(\d+)", str(item.get("record_id", "")))
            if match and 1 <= int(match.group(1)) <= len(rows):
                descriptions[int(match.group(1))] = _named(text, rows)
    conclusion = _named(payload.get("conclusion") if isinstance(payload.get("conclusion"), str) else "", rows)
    if card:
        introduction = _direct_answer(clean_opening(payload["introduction"].strip()), question)
        default = "" if note else response("answer_intro.card", name=rows[0]["restaurant_name"])
        introduction = _without_technical(introduction, default) or default
        conclusion = _without_sources(conclusion)
        fields = _card_fields(payload.get("fields"))
        return render_restaurants(rows, introduction, descriptions, conclusion, card, fields, question=question)
    conclusion = _without_sources(conclusion)
    if compare:
        introduction = clean_opening(_without_sources(payload["introduction"].strip()))
        introduction = _without_technical(introduction, response("answer_intro.compare"))
        return render_restaurants(rows, introduction, descriptions, conclusion, compare=True)
    default = "" if note else response("answer_intro.list", count=len(rows))
    introduction = clean_opening(_without_sources(payload["introduction"].strip()), default) or default
    return render_restaurants(rows, introduction, descriptions, conclusion)


RECORD = re.compile(r"\[?\bR(\d+)\b\]?")


# The model names its picks by record id, so the names shown are always places in the list.
# Branches sharing a name are told apart by their area.
def _named(text: str, rows: list[dict[str, Any]]) -> str:
    shared = Counter(row.get("restaurant_name") for row in rows)

    def name(row: dict[str, Any]) -> str:
        area = row.get("area")
        if shared[row.get("restaurant_name")] > 1 and isinstance(area, str) and area:
            return response("answer_closing.branch", name=row["restaurant_name"], area=short_area(area))
        return str(row["restaurant_name"])

    sentences = [sentence for sentence in re.split(r"(?<=[.!?])\s+", text)
                 if all(1 <= int(number) <= len(rows) for number in RECORD.findall(sentence))]
    return " ".join(RECORD.sub(lambda match: name(rows[int(match[1]) - 1]), sentence) for sentence in sentences)


def render_restaurants(rows: list[dict[str, Any]], introduction: str, descriptions: dict[int, str],
                       conclusion: str = "", card: bool = False, fields: tuple[str, ...] | None = None,
                       compare: bool = False, question: str = "") -> str:
    if card:
        body = _profile_card(rows[0], fields, question)
        keep = conclusion and conclusion.strip() and not _repeats_card(conclusion, rows[0])
        conclusion = _sentence(conclusion) if keep else ""
        if fields is None:
            sections = body.partition("\n")[2]
            ending = _labelled(response("answer_closing.card"), conclusion, rows) if conclusion else ""
            parts = [_without_markers(introduction), sections.strip(), _without_markers(ending)]
            return "\n\n".join(part for part in parts if part and part.strip())
        body = _not_in(body, introduction).partition("\n")[2]
    elif compare:
        body = "\n\n".join(_compare_entry(row, descriptions.get(index)) for index, row in enumerate(rows, 1))
        conclusion = _labelled(response("answer_closing.compare"), conclusion, rows) if conclusion.strip() else ""
    else:
        body = "\n".join(_list_entry(row, descriptions.get(index)) for index, row in enumerate(rows, 1))
        conclusion = _labelled(response("answer_closing.list"), conclusion, rows) if conclusion.strip() else ""
    parts = [_without_markers(introduction), body, _without_markers(conclusion or "")]
    return "\n\n".join(part for part in parts if part and part.strip())


# "Mixue or Chagee?" keeps each brand's most-reviewed branch, in the order named.
# "Mixue SS2 or Mixue PJU 10" names branches, so every branch stays.
def _brand_branches(rows: list[dict[str, Any]], places: list[list[str]] | None = None) -> list[dict[str, Any]]:
    places = places or []
    leads = [words[0].casefold() for words in places if words]
    if len(leads) != len(set(leads)):
        return rows

    def brand(row: dict[str, Any]) -> str:
        label = f"{row.get('restaurant_name') or ''} {row.get('brand') or ''}".casefold()
        named = next((index for index, words in enumerate(places)
                      if all(word.casefold() in label for word in words)), None)
        return f"named:{named}" if named is not None else \
            str(row.get("restaurant_name") or "").split(" - ")[0].strip().casefold()

    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(brand(row), []).append(row)
    picked = []
    for branches in groups.values():
        best = max(branches, key=lambda row: row.get("review_count") or 0)
        # Most-reviewed of the branches this search found (in the area asked), not of every branch in PJ.
        picked.append({**best, "most_reviewed_branch": len(branches)} if len(branches) > 1 else best)
    return picked


def brand_view(row: dict[str, Any]) -> dict[str, Any]:
    figures = row.get("brand_figures")
    if not figures:
        return row
    count, halal = figures["branches"], figures.get("halal") or {}
    own = isinstance(row.get("average_rating"), (int, float)) and isinstance(row.get("review_count"), int)
    return {**{key: value for key, value in row.items() if key not in BRANCH_ONLY},
            "average_rating": figures["average_rating"], "review_count": figures["review_count"],
            "average_price": figures["average_price"],
            "branches": response("brand.branches", count=count, where=figures["where"]),
            "figures_cover_all_branches": True,
            "halal_status": next(iter(halal)) if len(halal) == 1
            else ", ".join(f"{status} at {number} of {count} branches" for status, number in halal.items()) or None,
            "facilities_across_branches": [f"{name} ({number} of {count} branches)"
                                           for name, number in (figures.get("facilities") or {}).items()] or None,
            "top_branch": response("brand.top_branch", area=area_label(row.get("area")) or row["restaurant_name"],
                                   rating=f"{row['average_rating']:.1f}", reviews=f"{row['review_count']:,}")
            if own else None,
            "top_branch_details": {key: row[key] for key in ("area", "address", "hours_today", "open_now", "opens_at")
                                   if row.get(key) not in (None, "", [])} or None}


WORDS = re.compile(r"[a-z0-9]+")
SAME_FACT_SHARE = 0.8


# The card lines the opening has not already said: "where is it" answers with the address, so the card's Address line
# would only repeat it. A line is said when most of its words are in the opening; no line left drops the card.
def _not_in(body: str, introduction: str) -> str:
    said = set(WORDS.findall(introduction.lower()))
    heading, *lines = body.split("\n")
    kept = []
    for line in lines:
        value = line.split(":", 1)[-1]
        words = WORDS.findall(value.lower())
        if not words or sum(word in said for word in words) / len(words) < SAME_FACT_SHARE:
            kept.append(line)
    return "\n".join([heading, *kept]) if any(line.strip() for line in kept) else ""


# After the label, a lead-in such as "So" reads as a fragment ("My picks: So Fong Lye ...").
def _labelled(label: str, text: str, rows: list[dict[str, Any]] = ()) -> str:
    text = re.sub(rf"^{re.escape(label)}\s*:?\s*", "", _sentence(text), flags=re.IGNORECASE)
    names = [str(row["restaurant_name"]).lower() for row in rows if row.get("restaurant_name")]
    if not any(text.lower().startswith(name) for name in names):
        fillers = "|".join(re.escape(word) for word in wording("answer_closing")["fillers"])
        text = re.sub(rf"^(?:{fillers})\b,?\s+", "", text, flags=re.IGNORECASE)
    return f"**{label}:** {text[:1].upper() + text[1:]}"


def _compare_entry(row: dict[str, Any], best_for: str | None) -> str:
    area = area_label(row.get("area"))
    lines = [f"**{row['restaurant_name']}" + (f" — {area}" if area else "") + "**"
             + (f" *(most-reviewed of {row['most_reviewed_branch']} branches found)*"
                if row.get("most_reviewed_branch") else "")
             + (f" *({row['branches']})*" if row.get("branches") else "")]
    if isinstance(row.get("average_rating"), (int, float)):
        reviews = f" ({row['review_count']:,} Google reviews)" if isinstance(row.get("review_count"), int) else ""
        lines.append("- **Rating:** " + (response("brand.rating", rating=f"{row['average_rating']:.1f}",
                                                    reviews=f"{row['review_count']:,}")
                                           if row.get("branches") and reviews else f"{row['average_rating']:.1f}/5{reviews}"))
    if isinstance(row.get("average_price"), (int, float)):
        lines.append(f"- **Estimated price:** around {money_label(row['average_price'], 'MYR')} per person")
    if row.get("top_branch"):
        lines.append(f"- **{response('brand.top_branch_label')}:** {row['top_branch']}")
    if distance_phrase(row):
        lines.append(f"- **Distance:** {distance_phrase(row)}")
    if best_for and best_for.strip():
        text = best_for.strip().rstrip(".")
        lines.append(f"- **Best for:** {text[:1].upper() + text[1:]}")
    return "\n".join(lines)


def _list_entry(row: dict[str, Any], description: str | None) -> str:
    area = area_label(row.get("area"))
    label = f"{row['restaurant_name']} — {area}" if area else row["restaurant_name"]
    label += " (alternative pick)." if row.get("alternative") else "."
    text = _sentence(description) if description and description.strip() else _fact_sentence(row)
    return f"- **{label}** {text}".rstrip()


def _fact_sentence(row: dict[str, Any]) -> str:
    facts = []
    if isinstance(row.get("average_rating"), (int, float)):
        reviews = f" from {row['review_count']:,} reviews" if isinstance(row.get("review_count"), int) else ""
        facts.append(f"rated {row['average_rating']:.1f}{reviews}")
    if isinstance(row.get("average_price"), (int, float)):
        facts.append(f"around {money_label(row['average_price'], 'MYR')} per person")
    if distance_phrase(row):
        facts.append(distance_phrase(row))
    if not facts:
        return ""
    return "It's " + (", ".join(facts[:-1]) + " and " + facts[-1] if len(facts) > 1 else facts[0]) + "."


YES_NO_QUESTION = re.compile(r"^\W*(?:is|are|am|can|could|do|does|did|will|would|should|has|have|any|may)\b", re.IGNORECASE)
LEADING_YES_NO = re.compile(r"^(?:yes|no)\b\s*[,—–:-]?\s*", re.IGNORECASE)
SOURCE_PHRASES = re.compile(r"\s*\b(?:from|in|based on|according to) (?:the|my) (?:(?:available|provided) )?"
                            r"(?:evidence|data|details|information|info)"
                            r"(?: I have)?\b", re.IGNORECASE)


def _without_sources(text: str) -> str:
    text = SOURCE_PHRASES.sub("", text or "")
    return re.sub(r",\s*(?=[.;:!?,]|$)", "", text)


def _direct_answer(text: str, question: str) -> str:
    text = _without_sources(text)
    if not YES_NO_QUESTION.match(question or "") and LEADING_YES_NO.match(text):
        rest = LEADING_YES_NO.sub("", text, count=1)
        text = rest[:1].upper() + rest[1:] if rest else text
    return text


# The details the answer model chose to show under its answer; None shows the whole card.
def _card_fields(chosen: Any) -> tuple[str, ...] | None:
    if isinstance(chosen, list):
        if any(str(item).strip().casefold() == "all" for item in chosen):
            return None
        valid = tuple(dict.fromkeys(item for item in chosen if item in CARD_FIELDS))
        if valid:
            return valid
    return None


def _repeats_card(tip: str, row: dict[str, Any]) -> bool:
    text = tip.casefold()
    hours = str(hours_label(row.get("hours_today")) or "").casefold()
    price = money_label(row["average_price"], "MYR") if isinstance(row.get("average_price"), (int, float)) else None
    repeated = [
        bool(hours) and any(part.strip() in text for part in re.split(r"[-–,]", hours) if part.strip()),
        bool(price) and price.casefold() in text,
        isinstance(row.get("average_rating"), (int, float)) and f"{row['average_rating']:g}" in text,
        sum(str(name).casefold() in text for name in row.get("facilities") or []) >= 2,
    ]
    return any(repeated)


def _restaurant_fallback(rows: list[dict[str, Any]], card: bool, question: str = "", compare: bool = False) -> str:
    introduction = (response("answer_intro.card", name=rows[0]["restaurant_name"]) if card
                    else response("answer_intro.compare") if compare else response("answer_intro.list", count=len(rows)))
    return render_restaurants(rows, introduction, {}, card=card, compare=compare, question=question)
