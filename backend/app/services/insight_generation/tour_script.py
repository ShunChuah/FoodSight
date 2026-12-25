# The map tour's words from the model; a step failing the checks is retried once, then uses the app's wording.

import hashlib
import json
import math
import re
import time
from typing import Any

from ..shared.config import policy
from ..shared.llm import LLMServiceError, call_llm, parse_json_object
from ..shared.messages import wording

MAX_STEPS = 20
MAX_FACILITIES = 15
MAX_ANSWER_CHARACTERS = 2500
LIMITS = {"title": 70, "caption": 170, "narration": 420}
STEP_ID = re.compile(r"^(areas|radius|places|finish|area:.{1,120}|place:restaurant:.{1,120})$")
SUMMARY_KINDS = {"closing", "places found", "areas compared"}
NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
PLACE_FACTS = (
    "cuisines", "restaurant_type", "venue_type", "average_rating", "review_count", "average_price", "price_tier",
    "distance_m", "area", "summary", "ambiance", "good_for", "service_style", "halal_status", "hours_today", "facilities",
    "why_it_matches",
)

INSTRUCTIONS = """You write the script for a short guided map tour that explains a food and drink answer in Petaling Jaya, Malaysia.
The tour shows the steps one by one on a map, with a title and caption on screen and a narration read aloud.

Rules:
- Tie every step to what the user asked. For each place, explain why it fits their request from that step's why_it_matches, compared and other facts, and the answer text.
- Use only the facts given, with figures exactly as written (times may be said in 12-hour form). Never invent ratings, prices, distances, hours, features, names or comparisons. If a fact is not given, leave it out.
- Places are shown from number 1 down to the last rank. In a picks tour, say that number 1 is the top pick and why.
- A market tour is for someone planning a food business: the places are the market they would enter. Say what each shows about that market (its pull in reviews, its rating, price or distance) and never call one a pick or suggest a visit. Its closing says what the map means for their plan.
- Each step has its own job. Never repeat a point an earlier step already made.
  - search circle: where the search was centred and how far it reached.
  - area or areas searched: which areas the search kept to. With several, say they were searched together and how the places spread across them.
  - areas compared: which areas were compared and what they were compared on.
  - places found: how many places matched and what the group has in common or how it varies (for example the price spread or opening hours). This is the only step that says the order, starting from number 1. Do not list the names or restate the question.
  - place: what this place is, then why it fits the request.
  - closing: help the user choose, by which place suits which need. Do not retell each place.
- When fix is given, write only those steps and correct the problem named for each. already_written has the kept steps.
- Write everything in English, whatever language the question is in."""

FIELDS = {
    "title": 'At most 60 characters. Only a place title starts with "#<rank> <name>", and a ranked area "#<rank> <area>". '
             'Any other title is a short heading without "#", such as "Five quiet cafes matched".',
    "caption": "Shown on screen: one or two short sentences, at most 150 characters, in everyday words. RM and km are "
               "fine. Times in 12-hour form, such as 9 am or 2:45 pm. The first step's caption is one short sentence.",
    "narration": "Read aloud, like a friendly local telling a friend: everyday words, short sentences with one idea each, "
                 "easy to follow on first hearing. Say what a fact means for the user (\"good for a long study session\"), "
                 "not how it is recorded: never \"described as\", \"listed as\", \"profile\", \"results\" or \"option\". "
                 "Call places by name, never \"the number one option\". Spoken forms: \"15 ringgit\", \"3 kilometres\", "
                 "\"number 2\", \"9 am\". No symbols, markdown, emoji, lists or semicolons. The first step is one sentence "
                 "of at most 15 words. A place is two calm sentences of about 25 to 40 words: what it is, then why it "
                 "fits the request. Other steps are one to three sentences, at most 50 words. Even tone, no exclamation "
                 "marks or hype words such as amazing or must-try, and not every step starting the same way. Claim a "
                 "comparison (highest rated, cheapest, closest) only when it is in a place's compared facts.",
}


# Names the script's rules, so a saved script written under older rules is written again.
def script_version() -> str:
    rules = [INSTRUCTIONS, FIELDS, policy("tour_script")["compare"], wording("tour_compared")]
    return hashlib.sha256(json.dumps(rules, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def _schema(step_ids: list[str]) -> dict:
    entry = {"type": "object", "additionalProperties": False, "required": ["id", *FIELDS],
             "properties": {"id": {"type": "string", "enum": step_ids, "description": "The step this entry is for."},
                            **{key: {"type": "string", "description": text} for key, text in FIELDS.items()}}}
    return {"type": "object", "additionalProperties": False, "required": ["steps"],
            "properties": {"steps": {"type": "array", "items": entry, "description": "One entry for every step id given."}}}


def _feature_steps(map_data: dict) -> dict[str, dict]:
    # Matches the app's place ids (mapPlaces.js): only drawable points count, ranked in their map order.
    features = [feature for feature in ((map_data.get("feature_collection") or {}).get("features") or [])
                if _drawable(feature)]
    steps = {}
    for index, feature in enumerate(features):
        properties = feature.get("properties") or {}
        facts = {"rank": index + 1, "name": properties.get("label")}
        for key in PLACE_FACTS:
            value = properties.get(key)
            if value in (None, "", [], {}):
                continue
            facts[key] = value[:MAX_FACILITIES] if key == "facilities" and isinstance(value, list) else value
        steps[f"place:restaurant:{feature.get('id') if feature.get('id') is not None else index}"] = facts
    return steps


def _drawable(feature: Any) -> bool:
    geometry = feature.get("geometry") if isinstance(feature, dict) else None
    coordinates = (geometry or {}).get("coordinates")
    return (isinstance(geometry, dict) and geometry.get("type") == "Point" and isinstance(coordinates, list)
            and len(coordinates) >= 2 and all(isinstance(value, (int, float)) and math.isfinite(value) for value in coordinates[:2])
            and abs(coordinates[0]) <= 180 and abs(coordinates[1]) <= 90)


def tour_kind(map_data: dict | None) -> str | None:
    # Maps saved before tours had a kind were all treated as picks.
    return map_data.get("tour", "picks") if isinstance(map_data, dict) else None


def tour_steps(map_data: dict | None, step_ids: list[str]) -> list[dict]:
    if not tour_kind(map_data):
        return []
    places = _feature_steps(map_data)
    overlays = {overlay.get("id"): overlay for overlay in map_data.get("overlays") or [] if isinstance(overlay, dict)}
    # The all-of-PJ region is only a backdrop, never a tour step (as in cinematicScript.js).
    areas = [overlay for overlay in overlays.values() if overlay.get("kind") == "area" and not (overlay.get("properties") or {}).get("whole")]
    ranked = [area for area in areas if isinstance((area.get("properties") or {}).get("rank"), int)]
    searched = [area for area in areas if not (area.get("properties") or {}).get("alternative")]
    # A place's area by its map name, so the tour names it as the map does.
    for facts in places.values():
        area = overlays.get(f"area:{facts.get('area')}")
        if area and area.get("label"):
            facts["area"] = area["label"]
    # Landmarks the places are near are not where the search started (as in cinematicScript.js).
    circles = [overlay for overlay in overlays.values()
               if overlay.get("kind") == "radius" and not (overlay.get("properties") or {}).get("reference")]
    radius = next((overlay for overlay in circles if (overlay.get("properties") or {}).get("radius_m")),
                  circles[0] if circles else None)
    steps = []
    for step_id in dict.fromkeys(step_ids):
        if not isinstance(step_id, str) or not STEP_ID.match(step_id):
            continue
        if step_id in places:
            steps.append({"id": step_id, "kind": "place", "facts": places[step_id]})
        elif step_id.startswith("area:") and step_id[5:] in overlays:
            overlay = overlays[step_id[5:]]
            steps.append({"id": step_id, "kind": "area", "facts": {"name": overlay.get("label"), **(overlay.get("properties") or {})}})
        elif step_id == "radius" and radius:
            steps.append({"id": step_id, "kind": "search circle",
                          "facts": {"centre": radius.get("label"), **(radius.get("properties") or {}),
                                    **({"places": [circle.get("label") for circle in circles]} if len(circles) > 1 else {})}})
        elif step_id == "areas" and len(ranked) > 1:
            steps.append({"id": step_id, "kind": "areas compared", "facts": {"areas": [area.get("label") for area in ranked]}})
        elif step_id == "areas" and searched:
            labels = [area.get("label") for area in searched]
            spread = {label: sum(facts.get("area") == label for facts in places.values()) for label in labels}
            steps.append({"id": step_id, "kind": "areas searched",
                          "facts": {"areas": labels, **({"places_per_area": spread} if places else {})}})
        elif step_id == "places" and places:
            steps.append({"id": step_id, "kind": "places found", "facts": {"places": len(places),
                                                                           "shown": sum(step in places for step in step_ids)}})
        elif step_id == "finish":
            steps.append({"id": step_id, "kind": "closing", "facts": {}})
        if len(steps) >= MAX_STEPS:
            break
    _compare([step["facts"] for step in steps if step["kind"] == "place"])
    return steps


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# What each toured place leads in among the others, worked out here so the model never judges it.
def _compare(places: list[dict]) -> None:
    labels = wording("tour_compared")
    for fact, ends in policy("tour_script")["compare"].items():
        known = [facts for facts in places if _is_number(facts.get(fact))]
        if len(known) < 2 or len({facts[fact] for facts in known}) < 2:
            continue
        for end in ends:
            best = (max if end == "highest" else min)(facts[fact] for facts in known)
            for facts in known:
                if facts[fact] == best:
                    facts.setdefault("compared", []).append(labels[fact][end])


def _numbers(value: Any) -> set[str]:
    found = set()
    for match in NUMBER.findall(json.dumps(value, ensure_ascii=False)):
        number = match.replace(",", "")
        found.add(number)
        try:
            amount = float(number)
        except ValueError:
            continue
        # The same figure said another way: 3000 m is 3 km, 15.0 is 15, 4.65 rounds to 4.7.
        for figure in (amount, amount / 1000, round(amount), round(amount, 1)):
            found.add(f"{figure:g}")
        if amount.is_integer() and 0 <= amount <= 24:
            found.add(str(int(amount) % 12 or 12))  # 22:00 may be said as 10 pm
    return found | {"5"}  # a rating "out of 5"


# A 24-hour time; one already followed by am or pm is left alone.
CLOCK = r"\b([01]?\d|2[0-3]):([0-5]\d)\b(?!\s*[aApP]\.?[mM]\b)"
CLOCK_RANGE = re.compile(CLOCK + r"(?:\s*[-–]\s*" + CLOCK + ")?")


def _clock(hour: str, minute: str) -> str:
    hour_number = int(hour)
    return f"{hour_number % 12 or 12}{'' if minute == '00' else ':' + minute} {'am' if hour_number < 12 else 'pm'}"


# 24-hour times from the data become 12-hour ones: "09:00-14:45" reads "9 am–2:45 pm", or "9 am to 2:45 pm" aloud.
def twelve_hour(text: str, spoken: bool = False) -> str:
    def convert(match: re.Match) -> str:
        first = _clock(match.group(1), match.group(2))
        if match.group(3) is None:
            return first
        return first + (" to " if spoken else "–") + _clock(match.group(3), match.group(4))

    return CLOCK_RANGE.sub(convert, text)


def _tidy(text: str, limit: int, key: str = "caption") -> str:
    text = " ".join(text.replace("**", "").split())
    text = twelve_hour(text, spoken=key == "narration")
    if key == "title":
        text = re.sub(r"^#(?!\d)\S*\s*", "", text)  # "#closing tour complete" -> "tour complete"
        text = text[:1].upper() + text[1:]
    text = re.sub(r";\s*(\w)", lambda match: ". " + match.group(1).upper(), text)
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",")
    return cut + ("" if cut.endswith((".", "!", "?")) else "…")


def _entries(reply: dict | None) -> dict[str, dict]:
    written = (reply or {}).get("steps")
    if isinstance(written, list):
        return {item["id"]: item for item in written if isinstance(item, dict) and isinstance(item.get("id"), str)}
    return written if isinstance(written, dict) else {}


def checked_script(reply: dict | None, steps: list[dict], context: str) -> dict[str, dict]:
    return _checked(_entries(reply), steps, context)[0]


def _checked(written: dict[str, dict], steps: list[dict], context: str) -> tuple[dict[str, dict], dict[str, str]]:
    shared = _numbers(context) | {str(number) for number in range(1, len(steps) + 1)}
    every_fact = _numbers([step["facts"] for step in steps])
    script, summaries, problems = {}, {}, {}
    for step in steps:
        entry = written.get(step["id"])
        lines = {key: _tidy(entry[key], LIMITS[key], key) for key in LIMITS
                 if isinstance(entry, dict) and isinstance(entry.get(key), str) and entry[key].strip()}
        if len(lines) < 3:
            problems[step["id"]] = "missing its title, caption or narration"
            continue
        # The overview and closing sum up the whole tour, so they may use any step's facts.
        allowed = shared | (every_fact if step["kind"] in SUMMARY_KINDS else _numbers(step["facts"]))
        stated = {number.replace(",", "") for line in lines.values() for number in NUMBER.findall(line)}
        if not stated <= allowed:
            problems[step["id"]] = f"uses numbers not in its facts: {', '.join(sorted(stated - allowed))}"
            continue
        repeated = next((earlier for earlier, words in summaries.items()
                         if step["kind"] in SUMMARY_KINDS and _overlap(_content_words(lines["narration"]), words) >= REPEAT_OVERLAP), None)
        if repeated:
            problems[step["id"]] = f"repeats step {repeated}"
            continue
        if step["kind"] in SUMMARY_KINDS:
            summaries[step["id"]] = _content_words(lines["narration"])
        script[step["id"]] = lines
    return script, problems


# The overview and closing each have their own job; one that mostly repeats the other is dropped,
# and the app's own wording plays for it instead.
REPEAT_OVERLAP = 0.35  # a real repeat scored 0.41; separate summary lines scored 0.21 or less
FILLER = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "from", "with", "that", "this", "these", "is", "are",
    "it", "its", "i", "you", "your", "will", "be", "as", "at", "by", "up", "each", "which", "why", "how", "what", "so",
    "here", "there", "they", "we", "my", "me", "can", "may", "go", "through", "show", "number",
}


def _stem(word: str) -> str:
    # Rough, so "cafes" meets "cafe" and "studying" meets "study".
    for ending in ("ing", "ies", "ed", "es", "s", "y"):
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            return word[: -len(ending)]
    return word


def _content_words(text: str) -> set[str]:
    return {_stem(word) for word in re.findall(r"[a-z0-9']+", text.lower()) if word not in FILLER}


def _overlap(first: set[str], second: set[str]) -> float:
    return len(first & second) / min(len(first), len(second)) if first and second else 0.0


def write_tour_script(questions: list[str], answer: str, steps: list[dict], timeout_seconds: float = 25.0,
                      tour: str = "picks") -> dict[str, dict]:
    if not steps:
        return {}
    question = questions[-1] if questions else ""
    payload = {
        "tour": tour,
        "question": question,
        "earlier_questions": questions[:-1],
        "answer_shown_to_the_user": answer[:MAX_ANSWER_CHARACTERS],
        "steps": steps,
    }
    settings, deadline = policy("tour_script"), time.monotonic() + timeout_seconds
    context, written, script = " ".join([*questions, answer]), {}, {}
    for attempt in range(1 + settings["retries"]):
        try:
            reply = call_llm(json.dumps(payload, ensure_ascii=False, default=str), INSTRUCTIONS, task="response",
                             timeout_seconds=deadline - time.monotonic(), schema_name="tour_script",
                             response_schema=_schema([step["id"] for step in payload["steps"]]))
        except LLMServiceError as exc:
            print(f"Tour script not written: {exc.user_message}", flush=True)
            break
        written.update(_entries(parse_json_object(reply)))
        script, problems = _checked(written, steps, context)
        if not problems:
            break
        print(f"Tour steps failed check {attempt + 1}: {problems}", flush=True)
        if deadline - time.monotonic() < settings["retry_min_seconds"]:
            break
        payload = {**payload, "steps": [step for step in steps if step["id"] in problems], "fix": problems,
                   "already_written": {step_id: lines["narration"] for step_id, lines in script.items()}}
    return script
