# Safety checks run on every generated Cypher query before execution (FR-53).

import re
from dataclasses import dataclass
from typing import Any

from ..shared.config import policy

READ_ONLY_CLAUSES = (
    "CALL", "CREATE", "DELETE", "DETACH", "DROP", "FOREACH", "LOAD CSV",
    "MERGE", "REMOVE", "SET", "UNION", "USE",
)


@dataclass(frozen=True)
class SchemaRelationship:
    source: str
    type: str
    target: str


@dataclass
class GraphSchema:
    nodes: dict[str, set[str]]
    relationships: list[SchemaRelationship]


def validate_cypher(
    cypher: str,
    schema: GraphSchema,
    parameters: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    if not cypher.strip():
        return False, "The generated query was empty."
    if not re.match(r"^\s*(OPTIONAL\s+)?MATCH\b", cypher, flags=re.IGNORECASE):
        return False, "The query must begin with MATCH or OPTIONAL MATCH."
    if not re.search(r"\bRETURN\b", cypher, flags=re.IGNORECASE):
        return False, "The query must contain a RETURN clause."
    if not _is_safe_read_query(cypher):
        return False, "The query contains a write or unsupported clause."
    if re.search(
        r"\b\w+\.(?:latitude|longitude)\s*=\s*-?\d+(?:\.\d+)?\b",
        cypher,
        flags=re.IGNORECASE,
    ):
        return (
            False,
            "Latitude and longitude must not be compared with exact equality. "
            "Use distance ranking or a radius filter.",
        )
    if ";" in cypher.rstrip(";"):
        return False, "Multiple Cypher statements are not allowed."
    limit_match = re.search(r"\bLIMIT\s+(\d+)\b", cypher, flags=re.IGNORECASE)
    is_count_query = bool(
        re.search(r"\bRETURN\s+COUNT\s*\(", cypher, flags=re.IGNORECASE)
    )
    if not limit_match and not is_count_query:
        return False, "The query must contain a LIMIT clause."
    maximum = policy("results")["maximum_limit"]
    if limit_match and int(limit_match.group(1)) > maximum:
        return False, f"The query result limit cannot exceed {maximum}."
    if len(cypher) > 9000 or len(re.findall(r"\bMATCH\b", cypher, re.IGNORECASE)) > 20:
        return False, "The query exceeds the allowed complexity."

    required_parameters = set(re.findall(r"\$([A-Za-z_]\w*)", cypher))
    supplied_parameters = set((parameters or {}).keys())
    missing_parameters = required_parameters - supplied_parameters
    if missing_parameters:
        return False, f"Missing parameters: {', '.join(sorted(missing_parameters))}."

    variable_labels = dict(
        re.findall(r"\(\s*([A-Za-z_]\w*)\s*:\s*([A-Za-z_]\w*)", cypher)
    )
    unknown_labels = set(variable_labels.values()) - set(schema.nodes)
    if unknown_labels:
        return False, f"Unknown node labels: {', '.join(sorted(unknown_labels))}."

    allowed_relationships = {item.type for item in schema.relationships}
    query_relationships = set(
        re.findall(r"\[\s*\w*\s*:\s*([A-Za-z_]\w*)", cypher)
    )
    unknown_relationships = query_relationships - allowed_relationships
    if unknown_relationships:
        return (
            False,
            f"Unknown relationship types: {', '.join(sorted(unknown_relationships))}.",
        )

    allowed_patterns = {
        (item.source, item.type, item.target) for item in schema.relationships
    }
    used_patterns = set(
        re.findall(
            (
                r"(?=\(\s*\w*\s*:\s*([A-Za-z_]\w*)[^)]*\)"
                r"\s*-\s*\[\s*\w*\s*:\s*([A-Za-z_]\w*)[^\]]*\]\s*->"
                r"\s*\(\s*\w*\s*:\s*([A-Za-z_]\w*)[^)]*\))"
            ),
            cypher,
        )
    )
    reverse_patterns = re.findall(
        (
            r"(?=\(\s*\w*\s*:\s*([A-Za-z_]\w*)[^)]*\)"
            r"\s*<-\s*\[\s*\w*\s*:\s*([A-Za-z_]\w*)[^\]]*\]\s*-"
            r"\s*\(\s*\w*\s*:\s*([A-Za-z_]\w*)[^)]*\))"
        ),
        cypher,
    )
    used_patterns.update(
        (source, relationship, target)
        for target, relationship, source in reverse_patterns
    )
    invalid_patterns = used_patterns - allowed_patterns
    if invalid_patterns:
        rendered = ", ".join(
            f"({source})-[:{relationship}]->({target})"
            for source, relationship, target in sorted(invalid_patterns)
        )
        return False, f"Invalid relationship patterns: {rendered}."

    unknown_properties = []
    property_accesses = re.findall(
        r"\b([A-Za-z_]\w*)\.([A-Za-z_]\w*)",
        cypher,
    )
    property_accesses += re.findall(r"properties\((\w+)\)\['(\w+)'\]", cypher)
    for variable, property_name in property_accesses:
        label = variable_labels.get(variable)
        if label and property_name not in schema.nodes.get(label, set()):
            unknown_properties.append(f"{label}.{property_name}")
    if unknown_properties:
        return (
            False,
            "Unknown properties: "
            + ", ".join(sorted(set(unknown_properties)))
            + ".",
        )
    whole_nodes = _returned_nodes(cypher, set(variable_labels))
    if whole_nodes:
        return (
            False,
            f"Do not return whole nodes ({', '.join(whole_nodes)}). Return values such as r.restaurant_id; "
            "for two groups, return one row per restaurant with a column naming its group.",
        )
    renamed = _renamed_restaurant_ids(cypher)
    if renamed:
        return (
            False,
            f"Return restaurants as r.restaurant_id AS restaurant_id, not as {', '.join(renamed)}, so the app can "
            "show them. For two groups (one cheap and one expensive place), return one row per restaurant with a "
            "column naming its group: WITH tier, collect(r)[0..1] AS picks UNWIND picks AS r "
            "RETURN r.restaurant_id AS restaurant_id, tier.",
        )
    if _searches_text_for_a_word(cypher, variable_labels):
        return False, STAND_IN_SEARCH
    doubled = _one_node_two_names(cypher, variable_labels)
    if doubled:
        return (
            False,
            f"One {variable_labels[doubled]} node has one name, so {doubled}.name cannot meet two separate conditions "
            f"(that query finds nothing). To require two {variable_labels[doubled]} values, collect them first: "
            f"OPTIONAL MATCH (r)-[:HAS_FACILITY]->(f:Facility) WITH r, collect(f.name) AS facilities "
            "WHERE any(name IN facilities WHERE name IN ['Free Parking Lot', 'Paid Parking Lot']) "
            "AND 'Good for Children' IN facilities.",
        )
    return True, None


STAND_IN_SEARCH = (
    "Do not search restaurant names or review text for a written word: that stands in for information the graph does "
    "not record (an award, a guide, a feature) and finds nothing. A place or dish the user names goes in a parameter "
    "($name_words, $places, $dish).")
TEXT_MATCH = r"\s*(?:CONTAINS|STARTS\s+WITH|ENDS\s+WITH|=~)\s*'[^']"


# "toLower(coalesce(r.name, '')) CONTAINS 'michelin'", or review text searched for it: free text matched against a
# word written into the query. Names and dishes the user gives always arrive as parameters, so a written word is a
# guessed stand-in for a fact the graph does not hold.
def _searches_text_for_a_word(cypher: str, variable_labels: dict[str, str]) -> bool:
    for variable, label in variable_labels.items():
        v = re.escape(variable)
        if label == "Restaurant" and re.search(rf"\b{v}\.(?:name|brand)\s*(?:,\s*''\s*)?\)*{TEXT_MATCH}", cypher,
                                               flags=re.IGNORECASE):
            return True
        if label == "Review" and re.search(rf"\b{v}\.text\b", cypher) and re.search(TEXT_MATCH, cypher,
                                                                                  flags=re.IGNORECASE):
            return True
    return False


# "f.name IN [parking...]" and later "'Good for Children' IN [f.name]" ask one node to have two names at once.
NAME_CONDITION = r"(?:\b{v}\.name\s*(?:IN\s*\[|=|<>|STARTS|CONTAINS|=~)|IN\s*\[\s*{v}\.name\s*\])"


def _one_node_two_names(cypher: str, variable_labels: dict[str, str]) -> str | None:
    # collect(...) and CASE ... END never ask one node for two names.
    outside_collect = re.sub(r"\bcollect\s*\([^)]*\)|\bCASE\b.*?\bEND\b", "", cypher, flags=re.IGNORECASE | re.DOTALL)
    for variable, label in variable_labels.items():
        if label not in ("Facility", "Cuisine"):
            continue
        found = [match.start() for match in re.finditer(NAME_CONDITION.format(v=re.escape(variable)), outside_collect,
                                                        flags=re.IGNORECASE)]
        found += [match.start() for match in re.finditer(rf"\(\s*{re.escape(variable)}\s*:\s*{label}\s*\{{[^}}]*\bname\s*:",
                                                         outside_collect)]
        if len(found) < 2:
            continue
        between = outside_collect[min(found):max(found)]
        # "f.name = 'A' OR f.name = 'B'" is one condition with two choices.
        if not re.search(r"\bOR\b", between, flags=re.IGNORECASE):
            return variable
    return None


# Restaurant ids returned under other names ("cheap_id") are not recognised as places to show.
def _renamed_restaurant_ids(cypher: str) -> list[str]:
    clause = re.split(r"\bRETURN\b", cypher, flags=re.IGNORECASE)[-1]
    if re.search(r"\bAS\s+restaurant_id\b", clause, re.IGNORECASE):
        return []
    return [alias for alias in re.findall(r"\b\w+\.restaurant_id\s+AS\s+(\w+)", clause, re.IGNORECASE)
            if alias.lower() != "anchor_id"]


def _returned_nodes(cypher: str, node_variables: set[str]) -> list[str]:
    for collected, source, alias in re.findall(
        r"(?:\bcollect\s*\(\s*(?:DISTINCT\s+)?([A-Za-z_]\w*)\s*\)(?:\s*\[[^\]]*\])?|(?<![\w.(])([A-Za-z_]\w*))"
        r"\s+AS\s+([A-Za-z_]\w*)", cypher, re.IGNORECASE
    ):
        if (collected or source) in node_variables:
            node_variables.add(alias)
    clause = re.split(r"\bRETURN\b", cypher, flags=re.IGNORECASE)[-1]
    clause = re.split(r"\b(?:ORDER\s+BY|SKIP|LIMIT)\b", clause, flags=re.IGNORECASE)[0]
    found = []
    for item in _top_level_items(clause):
        expression = re.split(r"\s+AS\s+", item, flags=re.IGNORECASE)[0].strip()
        match = re.fullmatch(
            r"(?:DISTINCT\s+)?(?:collect\s*\(\s*(?:DISTINCT\s+)?([A-Za-z_]\w*)\s*\)(?:\s*\[[^\]]*\])?|([A-Za-z_]\w*))",
            expression, re.IGNORECASE,
        )
        name = match and (match.group(1) or match.group(2))
        if name in node_variables:
            found.append(expression)
    return found


def _top_level_items(clause: str) -> list[str]:
    items, depth, current = [], 0, ""
    for char in clause:
        depth += char in "([{"
        depth -= char in ")]}"
        if char == "," and depth == 0:
            items.append(current.strip())
            current = ""
        else:
            current += char
    return [item for item in [*items, current.strip()] if item]


def _is_safe_read_query(cypher: str) -> bool:
    normalized = re.sub(r"\s+", " ", cypher).upper()
    return (
        bool(normalized.startswith(("MATCH ", "OPTIONAL MATCH ")))
        and "CYPHER |" not in normalized
        and not any(
            re.search(rf"\b{re.escape(clause)}\b", normalized)
            for clause in READ_ONLY_CLAUSES
        )
    )
