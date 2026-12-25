# Finds the one requirement that emptied a search; where the user looked is never lifted.

import re
from dataclasses import dataclass, replace
from datetime import datetime
from time import perf_counter
from typing import Any

from ...contracts import QueryPlan
from ..query_generation.cypher_generation import (DEFAULT_MIN_REVIEWS, DEFAULT_RADIUS, load_ontology,
                                                   load_vocabulary, returns_restaurants, translate_cuisines,
                                                   vocabulary_bindings)
from ..query_generation.cypher_validation import _depths
from ..shared.config import policy
from ..shared.diagnostics import note_turn
from ..shared.messages import response, wording
from ..shared.neo4j import execute_cypher
from .graph_reads import detail_column, open_at
from .presentation import money_label

CLAUSE = re.compile(r"\b(OPTIONAL\s+MATCH|MATCH|WHERE|WITH|RETURN|UNWIND|ORDER\s+BY|LIMIT|SKIP|CALL|UNION)\b",
                    re.IGNORECASE)
QUOTED = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"")
# (r)-[:HAS_PROFILE]->(:BusinessProfile {...})
HOP = re.compile(r"^\s*\(\s*(\w+)\s*(:\s*Restaurant\b[^)]*)?\)\s*-\s*\[\s*\w*\s*:\s*(\w+)\s*\]\s*->\s*"
                 r"\(\s*(\w*)\s*:\s*(\w+)\s*(\{[^{}]*\})?\s*\)\s*$")
COMPARED = re.compile(r"^(\w+)\.(\w+)\s*(<=|>=|<>|=|<|>)\s*(.+)$", re.DOTALL)
LISTED = re.compile(r"^(\w+)\.(\w+)\s+IN\s+(.+)$", re.IGNORECASE | re.DOTALL)
HELD = re.compile(r"^(.+?)\s+IN\s+(?:coalesce\(\s*)?(\w+)\.(\w+)\s*(?:,\s*\[\s*\]\s*\))?$", re.IGNORECASE | re.DOTALL)
FLAG = re.compile(r"^(\w+)\.(\w+)$")
AND = re.compile(r"\s+AND\s+", re.IGNORECASE)
COMMA = re.compile(r",")
EXISTS = re.compile(r"EXISTS\s*\{\s*MATCH\s+", re.IGNORECASE)
INNER_WHERE = re.compile(r"\bWHERE\b", re.IGNORECASE)
NUMERIC = ("FLOAT", "INTEGER")
OPEN_IDS = "why_open"


@dataclass(frozen=True)
class Requirement:
    key: str
    relationship: str
    label: str
    prop: str
    operator: str
    values: tuple
    lifted: str


@dataclass(frozen=True)
class Blocked:
    requirement: Requirement
    total: int
    rows: tuple


def settings() -> dict[str, Any]:
    return policy("why_empty")


def why_empty(plan: QueryPlan, deadline: float | None, shown: bool = False,
              wanted: datetime | None = None) -> str | None:
    block = blocked(plan, deadline, wanted)
    return explained(block, shown) if block else None


def explained(block: Blocked, shown: bool = False) -> str:
    return _message(block.requirement, block.total, list(block.rows), shown)


def blocked(plan: QueryPlan, deadline: float | None, wanted: datetime | None = None) -> Blocked | None:
    if not returns_restaurants(plan.cypher):
        return None
    values = settings()
    stop = min(perf_counter() + values["time_budget_seconds"], deadline if deadline is not None else float("inf"))
    parameters = {**plan.parameters, **({DEFAULT_MIN_REVIEWS: 0} if DEFAULT_MIN_REVIEWS in plan.parameters else {})}
    anchor = _anchor(plan.cypher)
    for requirement in list(reversed(requirements(plan.cypher, plan.parameters)))[:values["max_lifts"]]:
        left = stop - perf_counter()
        if left < values["min_query_seconds"]:
            break
        query = _stats_query(requirement, anchor, open_only=wanted is not None)
        if not query:
            continue
        scope = parameters
        if wanted is not None:
            opened = _open_then(_head(requirement, anchor), anchor, parameters, wanted, left)
            left = stop - perf_counter()
            if not opened or left < values["min_query_seconds"]:
                continue
            scope = {**parameters, OPEN_IDS: opened}
        found = execute_cypher(*translate_cuisines(query, scope), timeout_seconds=left,
                               purpose="why nothing matched")
        if found.status != "success" or not found.records:
            continue
        total = sum(row.get("places") or 0 for row in found.records)
        if total:
            note_turn(why_empty=requirement.key, places_without_it=total)
            return Blocked(requirement, total, tuple(found.records))
    return None


def graded(requirement: Requirement) -> dict[str, float] | None:
    return policy("near_misses")["graded"].get(requirement.key) if requirement.operator != "=" else None


def near_miss_plan(plan: QueryPlan, block: Blocked) -> QueryPlan | None:
    shown = policy("near_misses")["shown"]
    near = _near_query(plan, block.requirement, shown)
    return replace(plan, cypher=near[0], parameters=near[1], result_limit=min(plan.result_limit, shown)) if near else None


# Places past the user's limit but within its tolerance, closest first, as (restaurant_id, value).
def past_limit(plan: QueryPlan, requirement: Requirement, most: int, timeout_seconds: float | None) -> list[tuple]:
    near = _near_query(plan, requirement, most, with_value=True)
    if not near:
        return []
    found = execute_cypher(*translate_cuisines(*near), timeout_seconds=timeout_seconds, purpose="past the limit")
    return [(row["restaurant_id"], row["value"]) for row in found.records] if found.status == "success" else []


def _near_query(plan: QueryPlan, requirement: Requirement, shown: int,
                with_value: bool = False) -> tuple[str, dict[str, Any]] | None:
    tolerance = graded(requirement)
    anchor = _anchor(plan.cypher)
    head = _head(requirement, anchor) if tolerance else None
    limit = requirement.values[0] if requirement.values else None
    if not head or not isinstance(limit, (int, float)) or isinstance(limit, bool):
        return None
    slack = limit * tolerance["ratio"] if "ratio" in tolerance else tolerance["points"]
    below = requirement.operator in ("<", "<=")
    field = f"near_value.{requirement.prop}"
    value = ", near_found AS value" if with_value else ""
    cypher = (head + f"WITH DISTINCT {anchor}\n"
              f"MATCH ({anchor})-[:{requirement.relationship}]->(near_value:{requirement.label})\n"
              f"WHERE {field} {'<=' if below else '>='} $near_bound\n"
              f"WITH DISTINCT {anchor}, abs({field} - $near_limit) AS near_gap, {field} AS near_found\n"
              f"RETURN {anchor}.restaurant_id AS restaurant_id{value} ORDER BY near_gap LIMIT {shown}")
    parameters = {**plan.parameters, "near_bound": round(limit + slack if below else limit - slack, 6),
                  "near_limit": limit, **({DEFAULT_MIN_REVIEWS: 0} if DEFAULT_MIN_REVIEWS in plan.parameters else {})}
    return cypher, parameters


def near_note(block: Blocked, shown: list[dict[str, Any]]) -> str:
    key = "why_empty.near_one" if block.total == 1 else "why_empty.near_many"
    return response("why_empty.no_exact") + " " + response(
        key, count=f"{block.total:,}", shown=len(shown), requirement=unmet_phrase(block.requirement, block.total),
        found=closest_found(block.requirement, block.total, shown)
        or _found(block.requirement, list(block.rows), block.total))


# " (the highest is 4.3)": the value of the places shown that comes closest to the limit.
def closest_found(requirement: Requirement, total: int, shown: list[dict[str, Any]]) -> str:
    column = detail_column(requirement.label, requirement.prop)
    numbers = [value for value in (row.get(column) for row in shown)
               if isinstance(value, (int, float)) and not isinstance(value, bool)]
    best = (min if requirement.operator in ("<", "<=") else max)(numbers) if numbers else None
    return _found(requirement, [{"value": best}], total) if best is not None else ""


# The smallest change to the user's limit that finds a place: "places up to RM35".
def anyway_offer(block: Blocked) -> str | None:
    return offer_places(block.requirement, block.rows[0].get("value") if block.rows else None)


def offer_places(requirement: Requirement, value: Any) -> str | None:
    offers = wording("why_empty")["anyway"].get(requirement.key) if graded(requirement) else None
    if not offers or not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    side = "below" if requirement.operator in ("<", "<=") else "above"
    return offers[side].format(value=_shown(requirement, value))


def requirements(cypher: str, parameters: dict[str, Any]) -> list[Requirement]:
    blank = _blank(cypher)
    clauses = _clauses(blank)
    anchor, found = _anchor(cypher), []
    if not anchor:
        return []
    phrases = wording("why_empty")["requirements"]
    for index, (keyword, start, body, end) in enumerate(clauses):
        if keyword == "WHERE":
            for low, high in _parts(blank, body, end, AND):
                found += _exists_requirements(cypher, blank, (low, high), anchor, parameters, phrases)
            continue
        hop = HOP.match(blank[body:end]) if keyword == "MATCH" else None
        if not hop or hop[1] != anchor or hop[5] == "Restaurant" or hop[5] in settings()["where"]:
            continue
        where = clauses[index + 1] if index + 1 < len(clauses) and clauses[index + 1][0] == "WHERE" else None
        entries = _parts(blank, body + hop.start(6) + 1, body + hop.end(6) - 1, COMMA) if hop[6] else []
        conjuncts = _parts(blank, where[2], where[3], AND) if where else []
        # Lifting the only condition leaves the hop optional.
        optional = len(entries) + len(conjuncts) == 1
        opened = ([(start, body, "OPTIONAL MATCH")] if not hop[2] else
                  [(body + hop.end(2) + 1, body + hop.end(2) + 1, f"\nOPTIONAL MATCH ({anchor})")]) if optional else []
        for low, high in entries:
            parsed = _entry(cypher[low:high], parameters)
            if parsed:
                kept = [cypher[a:b].strip() for a, b in entries if (a, b) != (low, high)]
                edit = (body + hop.start(6), body + hop.end(6), f"{{{', '.join(kept)}}}") if kept else \
                    (body + hop.end(5), body + hop.end(6), "")
                found.append(_requirement(hop, parsed, _edited(cypher, [*opened, edit]), phrases))
        for low, high in conjuncts:
            parsed = _condition(cypher[low:high].strip(), hop[4], parameters)
            if parsed:
                found.append(_requirement(hop, parsed, _edited(cypher, [*opened, (low, high, "true")]), phrases))
    return [requirement for requirement in found if requirement]


def places_meeting(ids: list[Any], wanted: list[Requirement], timeout_seconds: float | None) -> set[Any] | None:
    tests, parameters = [], {"ids": ids}
    for index, requirement in enumerate(wanted):
        name, field = f"need{index}", f"need{index}.{requirement.prop}"
        if requirement.operator == "=":
            listed = str(_property(requirement.label, requirement.prop).get("type", "")).startswith("LIST")
            test = f"any(item IN ${name} WHERE item IN {field})" if listed else f"{field} IN ${name}"
            parameters[name] = list(requirement.values)
        else:
            test, parameters[name] = f"{field} {requirement.operator} ${name}", requirement.values[0]
        tests.append(f"EXISTS {{ MATCH (r)-[:{requirement.relationship}]->({name}:{requirement.label}) WHERE {test} }}")
    query = "MATCH (r:Restaurant) WHERE r.restaurant_id IN $ids" + "".join(f"\n  AND {test}" for test in tests) + \
        "\nRETURN r.restaurant_id AS restaurant_id"
    found = execute_cypher(query, parameters, timeout_seconds=timeout_seconds, purpose="other requirements")
    return {row["restaurant_id"] for row in found.records} if found.status == "success" else None


# EXISTS { MATCH (r)-[:SERVES]->(:Cuisine {name: 'Korean'}) }
def _exists_requirements(cypher: str, blank: str, span: tuple[int, int], anchor: str, parameters: dict[str, Any],
                         phrases: dict) -> list[Requirement | None]:
    low, high = span
    opened = EXISTS.match(blank, low, high)
    if not opened or blank[high - 1] != "}":
        return []
    inner, close = opened.end(), high - 1
    depths = _depths(blank[inner:close])
    where = next((found for found in INNER_WHERE.finditer(blank, inner, close) if depths[found.start() - inner] == 0),
                 None)
    hop = HOP.match(blank[inner:where.start() if where else close])
    if not hop or hop[1] != anchor or hop[5] == "Restaurant" or hop[5] in settings()["where"]:
        return []
    entries = _parts(blank, inner + hop.start(6) + 1, inner + hop.end(6) - 1, COMMA) if hop[6] else []
    conditions = _parts(blank, where.end(), close, AND) if where else []
    whole = len(entries) + len(conditions) == 1
    found = []
    for a, b in entries:
        parsed = _entry(cypher[a:b], parameters)
        if parsed:
            kept = [cypher[x:y].strip() for x, y in entries if (x, y) != (a, b)]
            edit = (low, high, "true") if whole else \
                (inner + hop.start(6), inner + hop.end(6), f"{{{', '.join(kept)}}}" if kept else "")
            found.append(_requirement(hop, parsed, _edited(cypher, [edit]), phrases))
    for a, b in conditions:
        parsed = _condition(cypher[a:b].strip(), hop[4], parameters)
        if parsed:
            found.append(_requirement(hop, parsed, _edited(cypher, [(low, high, "true") if whole else (a, b, "true")]),
                                      phrases))
    return found


def _requirement(hop: re.Match, parsed: tuple[str, str, tuple], lifted: str, phrases: dict) -> Requirement | None:
    prop, operator, values = parsed
    label = hop[5]
    key = vocabulary_bindings().get((label, prop)) or f"{label}.{prop}"
    kind = _property(label, prop).get("type")
    if key not in phrases or not kind or (operator != "=" and kind not in NUMERIC) or not values \
            or (kind == "BOOLEAN" and values != (True,)):
        return None
    return Requirement(key, hop[3], label, prop, operator, values, lifted)


def _property(label: str, prop: str) -> dict[str, Any]:
    return ((load_ontology()["nodes"].get(label) or {}).get("properties", {}).get(prop)) or {}


def _anchor(cypher: str) -> str | None:
    for keyword, _, body, end in _clauses(_blank(cypher)):
        found = re.search(r"\(\s*(\w+)\s*:\s*Restaurant\b", cypher[body:end]) if keyword == "MATCH" else None
        if found:
            return found[1]
    return None


def _blank(cypher: str) -> str:
    return QUOTED.sub(lambda quoted: quoted[0][0] + " " * (len(quoted[0]) - 2) + quoted[0][-1], cypher)


def _clauses(blank: str) -> list[tuple[str, int, int, int]]:
    depths = _depths(blank)
    marks = [found for found in CLAUSE.finditer(blank) if depths[found.start()] == 0]
    return [(" ".join(found[1].upper().split()), found.start(), found.end(),
             marks[index + 1].start() if index + 1 < len(marks) else len(blank)) for index, found in enumerate(marks)]


def _parts(blank: str, start: int, end: int, separator: re.Pattern) -> list[tuple[int, int]]:
    depths = _depths(blank[start:end])
    cuts = [found for found in separator.finditer(blank[start:end]) if depths[found.start()] == 0]
    edges = [0, *[edge for found in cuts for edge in (found.start(), found.end())], end - start]
    return [_unwrapped(blank, start + low, start + high) for low, high in zip(edges[::2], edges[1::2])
            if blank[start + low:start + high].strip()]


# "(rt.total_reviews > $min_reviews)": brackets around a whole part are not part of it.
def _unwrapped(blank: str, low: int, high: int) -> tuple[int, int]:
    while True:
        text = blank[low:high]
        low, high = low + len(text) - len(text.lstrip()), high - (len(text) - len(text.rstrip()))
        if not (high - low > 1 and blank[low] == "(" and blank[high - 1] == ")"
                and min(_depths(blank[low:high])[1:-1], default=1) >= 1):
            return low, high
        low, high = low + 1, high - 1


def _edited(cypher: str, edits: list[tuple[int, int, str]]) -> str:
    for low, high, text in sorted(edits, key=lambda edit: -edit[0]):
        cypher = cypher[:low] + text + cypher[high:]
    return cypher


def _entry(text: str, parameters: dict[str, Any]) -> tuple[str, str, tuple] | None:
    key, colon, value = text.partition(":")
    values = _values(value, parameters) if colon else None
    return (key.strip(), "=", values) if values and re.fullmatch(r"\w+", key.strip()) else None


def _condition(text: str, variable: str, parameters: dict[str, Any]) -> tuple[str, str, tuple] | None:
    if not variable:
        return None
    compared, listed = COMPARED.match(text), LISTED.match(text)
    held, flag = HELD.match(text), FLAG.match(text)
    if listed and listed[1] == variable:
        values = _values(listed[3], parameters)
        return (listed[2], "=", values) if values else None
    if compared and compared[1] == variable and compared[3] != "<>":
        values = _values(compared[4], parameters)
        return (compared[2], compared[3], values) if values and len(values) == 1 else None
    if held and held[2] == variable:
        values = _values(held[1], parameters)
        return (held[3], "=", values) if values else None
    if flag and flag[1] == variable:
        return flag[2], "=", (True,)
    return None


# The app's own defaults are not the user's requirements.
def _values(text: str, parameters: dict[str, Any]) -> tuple | None:
    text = text.strip()
    if text.startswith("$"):
        name = text[1:]
        value = parameters.get(name) if name not in (DEFAULT_MIN_REVIEWS, DEFAULT_RADIUS) else None
        items = value if isinstance(value, list) else [value] if value is not None else []
        return tuple(items) or None
    if text.startswith("[") and text.endswith("]"):
        blank = _blank(text)
        items = [_values(text[low:high], parameters) for low, high in _parts(blank, 1, len(text) - 1, COMMA)]
        return tuple(value for item in items if item for value in item) or None
    if QUOTED.fullmatch(text):
        return (text[1:-1],)
    if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        return (float(text) if "." in text else int(text),)
    if text.lower() in ("true", "false"):
        return (text.lower() == "true",)
    return None


def _open_then(head: str, anchor: str, parameters: dict[str, Any], wanted: datetime, timeout: float) -> list[Any]:
    started = perf_counter()
    found = execute_cypher(*translate_cuisines(head + f"RETURN DISTINCT {anchor}.restaurant_id AS restaurant_id",
                                               parameters), timeout_seconds=timeout, purpose="why nothing matched")
    ids = [row["restaurant_id"] for row in found.records] if found.status == "success" else []
    left = timeout - (perf_counter() - started)
    return (open_at(ids, wanted, left) or []) if ids and left > 0 else []


def _head(requirement: Requirement, anchor: str | None) -> str | None:
    blank = _blank(requirement.lifted)
    clauses = _clauses(blank)
    returns = [start for keyword, start, _, _ in clauses if keyword == "RETURN"]
    if not anchor or not returns or any(keyword == "UNION" for keyword, *_ in clauses):
        return None
    for keyword, start, body, end in clauses:
        items = [re.sub(r"^DISTINCT\s+", "", blank[low:high], flags=re.IGNORECASE)
                 for low, high in _parts(blank, body, end, COMMA)] if keyword == "WITH" and start < returns[-1] else None
        if items is not None and not any(re.fullmatch(rf"{anchor}(?:\s+AS\s+{anchor})?", item) for item in items):
            return None
    return requirement.lifted[:returns[-1]].rstrip() + "\n"


def _stats_query(requirement: Requirement, anchor: str | None, open_only: bool = False) -> str | None:
    head = _head(requirement, anchor)
    if not head:
        return None
    if open_only:
        head += f"WITH DISTINCT {anchor} WHERE {anchor}.restaurant_id IN ${OPEN_IDS}\n"
    node = f"OPTIONAL MATCH ({anchor})-[:{requirement.relationship}]->(why_value:{requirement.label})\n"
    shape = _shape(requirement)
    if shape == "breakdown":
        return head + node + f"RETURN why_value.{requirement.prop} AS value, count(DISTINCT {anchor}) AS places"
    if shape == "closest":
        pick = "min" if requirement.operator in ("<", "<=") else "max"
        return head + node + f"RETURN {pick}(why_value.{requirement.prop}) AS value, count(DISTINCT {anchor}) AS places"
    return head + f"RETURN count(DISTINCT {anchor}) AS places"


def _shape(requirement: Requirement) -> str:
    column = load_vocabulary()["columns"].get(requirement.key) or {}
    kind = _property(requirement.label, requirement.prop).get("type")
    if kind == "STRING" and column.get("pick") == "one":
        return "breakdown"
    return "closest" if kind in NUMERIC and requirement.operator != "=" else "count"


def _message(requirement: Requirement, total: int, rows: list[dict[str, Any]], shown: bool) -> str:
    key = ("why_empty.shown_one" if total == 1 else "why_empty.shown_many") if shown else \
        ("why_empty.one" if total == 1 else "why_empty.many")
    return response(key, count=f"{total:,}", requirement=unmet_phrase(requirement, total),
                    found=_found(requirement, rows, total))


def unmet_phrase(requirement: Requirement, total: int) -> str:
    texts = wording("why_empty")
    none_of_them, not_this_one = texts["requirements"][requirement.key]
    asked = " or ".join(_shown(requirement, value) for value in requirement.values)
    if requirement.operator != "=":
        asked = texts["limits"][requirement.operator].format(value=asked)
    return (not_this_one if total == 1 else none_of_them).format(values=asked)


def _found(requirement: Requirement, rows: list[dict[str, Any]], total: int) -> str:
    texts, shape = wording("why_empty")["found"], _shape(requirement)
    if shape == "closest" and rows and rows[0].get("value") is not None:
        side = "lowest" if requirement.operator in ("<", "<=") else "highest"
        return texts[side].format(value=_shown(requirement, rows[0]["value"]))
    if shape != "breakdown":
        return ""
    held = sorted(((row["value"], row["places"]) for row in rows
                   if row.get("value") is not None and row["value"] not in requirement.values and row.get("places")),
                  key=lambda item: -item[1])[:settings()["breakdown_values"]]
    if not held:
        return ""
    # "3 with no halal status recorded", not "3 not recorded".
    what = requirement.prop.replace("_", " ")
    items = [texts["unrecorded"].format(count="" if total == 1 else f"{count:,} with ", what=what).strip()
             if str(value).casefold() == "unknown" else _shown(requirement, value) if total == 1
             else f"{count:,} {_shown(requirement, value)}" for value, count in held]
    return texts["breakdown"].format(values=", ".join(items))


def _shown(requirement: Requirement, value: Any) -> str:
    if isinstance(value, bool):
        return ""
    if str(value).casefold() == "unknown":
        return wording("why_empty")["found"]["unknown"]
    if isinstance(value, (int, float)):
        currency = (_property(requirement.label, requirement.prop).get("unit") or "").split(" ", 1)[0]
        if re.fullmatch(r"[A-Z]{3}", currency):
            return money_label(value, currency)
        return f"{value:,.2f}".rstrip("0").rstrip(".") if isinstance(value, float) else f"{value:,}"
    return str(value).replace("_", " ")
