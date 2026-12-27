import re
from typing import Any

from ..query_generation.coverage import area_parts

TIER_WORDS = {"budget": "budget", "mid": "mid-range", "upscale": "upscale", "luxury": "luxury"}


TECHNICAL_WORDS = re.compile(
    r"\b(?:graph|vocabular\w*|schema|cypher|node|field|column)s?\b|\b[A-Z]\w+\.[A-Z_]\w*\b|\$\w+"
    r"|\b[a-z]+_[a-z_]+\b",
    re.IGNORECASE)
SEARCH_MECHANICS = re.compile(
    r"\b(?:pattern|fuzzy|amenity_type|section(?: code)?|area names?|as the area|starting with|"
    r"radius you|filters?|quer(?:y|ied)|database|dataset|operational|(?:business|operating) status|results?|"
    r"returned|required|"
    r"search(?:ed|ing)?|no area filter|whole city|treated|(?:options|info|information) (?:I|we) have|"
    r"I (?:picked|chose|selected|pulled|included|highlighted|focused on))\b", re.IGNORECASE)


SEARCH_OPENING = re.compile(
    r"^(?:Assuming|I took|I treated|I assumed|I interpreted|I matched|I searched|I limited|I used|I returned|"
    r"I(?:'m| am) (?:treating|assuming)|Based on|Using)\b[^,;:.—–]*(?:[,;:—–]|\.(?:\s|$))\s*"
    r"(?:(?:and|so|but)\s+)?", re.IGNORECASE)


def clean_opening(text: str, fallback: str | None = None) -> str:
    match = SEARCH_OPENING.match(text)
    if match:
        rest = text[match.end():].lstrip()
        text = rest[:1].upper() + rest[1:] if rest else text
    if fallback is None:
        return text
    kept = [sentence for sentence in re.split(r"(?<=[.!?])\s+", text.strip())
            if not (SEARCH_MECHANICS.search(sentence) or TECHNICAL_WORDS.search(sentence))]
    return " ".join(kept) or fallback


LAID_OUT = re.compile(r"[-*|#>]|\d+\.\s")


# The note and the opening share one paragraph; a list or table stays apart, and the note's question ends the answer.
def lead_with(note: str | None, text: str | None) -> str | None:
    if not note or not text:
        return note or text
    said = re.split(r"(?<=[.!?])\s+", note.strip())
    ask = said.pop() if said[-1].endswith("?") else ""
    note = " ".join(said)
    first, gap, rest = text.partition("\n\n")
    if LAID_OUT.match(first.lstrip()):
        text = f"{note}\n\n{text}" if note else text
    else:
        text = " ".join(part for part in (note, first.strip()) if part) + gap + rest
    return text if not ask else f"{text}\n\n{ask}" if "\n\n" in text else f"{text} {ask}"


def _and(items: list[str]) -> str:
    return ", ".join(items[:-1]) + " and " + items[-1] if len(items) > 1 else items[0] if items else ""


def _earlier_chat(conversation_context: str) -> str:
    if conversation_context and conversation_context != "No previous conversation.":
        return f"Earlier in this chat (background only; answer the latest question, not these):\n{conversation_context[-1500:]}\n\n"
    return ""


def _text_of(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


# Shows the neighbourhood the user named, else the first.
def area_label(area: Any, named: tuple[str, ...] = ()) -> Any:
    if not isinstance(area, str) or " (" not in area:
        return area
    code, parts = area_parts(area)
    wanted = {" ".join(name.split()).casefold() for name in named}
    first = next((part for part in parts if part.casefold() in wanted), parts[0] if parts else None)
    return f"{code} ({first})" if first else code


def place_area(row: dict[str, Any]) -> Any:
    return row.get("area_label") or area_label(row.get("area"))


# At the start of a heading or table cell ("The 1 km around The Curve").
def area_title(area: Any) -> Any:
    label = area_label(area)
    return label[:1].upper() + label[1:] if isinstance(label, str) else label


def _without_technical(text: str, fallback: str) -> str:
    kept = [sentence for sentence in re.split(r"(?<=[.!?])\s+", text) if not TECHNICAL_WORDS.search(sentence)]
    return " ".join(kept).strip() or fallback


# Recommendation, next steps and risk.
def advice_lines(advice: str, payload: dict | None) -> list[str]:
    from ..shared.messages import response

    if not advice:
        return []
    payload = payload or {}
    steps = [_sentence(step) for step in payload.get("next_steps") or [] if _text_of(step)]
    risk = _text_of(payload.get("risk"))
    lines = ["", f"**{response('analyst.recommendation')}**", advice]
    if steps:
        lines += ["", f"**{response('analyst.next_steps')}**", *(f"{index}. {step}" for index, step in enumerate(steps, 1))]
    if risk:
        lines += ["", f"**{response('analyst.risk')}** {_sentence(risk)}"]
    return lines


def _sentence(text: str) -> str:
    text = _without_markers(" ".join(text.split()).replace("**", ""))
    return text if text.endswith((".", "!", "?")) else text + "."


def _without_markers(answer: str) -> str:
    cleaned = re.sub(r"\s*\[R\d+\]", "", answer)
    cleaned = re.sub(r"\s+([.,;:])", r"\1", cleaned).strip()
    return re.sub(r";\s+([a-z])", lambda match: ". " + match[1].upper(), cleaned)
