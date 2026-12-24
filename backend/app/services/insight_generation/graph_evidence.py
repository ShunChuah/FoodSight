import re
from typing import Any

from ...contracts import EvidenceScope
from ..shared.config import policy
from ..shared.messages import response
from ..shared.neo4j import execute_cypher
from .graph_reads import _plain
from .opening_hours import weekday_today
from .presentation import hours_label, money_label

MAX_RESTAURANTS = 10
MAX_NODES = 80

RESTAURANT_SUBGRAPH = """
UNWIND range(0, size($ids) - 1) AS position
MATCH (r:Restaurant) WHERE r.restaurant_id = $ids[position]
CALL (r) {
  RETURN r AS a, null AS rel, null AS b
  UNION
  MATCH (r)-[rel:LOCATED_IN|PRICED_AT|HAS_RATING|HAS_PROFILE|HAS_HOURS|SERVES|HAS_FACILITY]->(b)
  RETURN r AS a, rel, b
  UNION
  MATCH (r)-[:LOCATED_IN]->(a:Location)-[rel:IN_AREA]->(b:Area)
  RETURN a, rel, b
  UNION
  MATCH (r)-[:LOCATED_IN]->(:Location)-[:IN_AREA]->(a:Area)-[rel:IN_CITY]->(b:City)
  RETURN a, rel, b
  UNION
  MATCH (r)-[rel:COMPETES_WITH]-(other:Restaurant) WHERE other.restaurant_id IN $anchors
  RETURN startNode(rel) AS a, rel, endNode(rel) AS b
}
RETURN elementId(a) AS source_id, labels(a)[0] AS source_label, properties(a) AS source_properties,
       type(rel) AS type,
       elementId(b) AS target_id, labels(b)[0] AS target_label, properties(b) AS target_properties
ORDER BY position, type, target_label, target_id
""".strip()

# The graph landmarks a search was around, linked to the restaurants NEAR them.
NEAR_LANDMARKS = """
MATCH (r:Restaurant)-[rel:NEAR]->(b:NearbyPlace)
WHERE r.restaurant_id IN $ids AND b.name IN $landmarks
RETURN elementId(r) AS source_id, labels(r)[0] AS source_label, properties(r) AS source_properties,
       type(rel) AS type,
       elementId(b) AS target_id, labels(b)[0] AS target_label, properties(b) AS target_properties
""".strip()

# Each area, its city and (for hotspot answers) its food clusters.
AREA_SUBGRAPH = """
UNWIND range(0, size($areas) - 1) AS position
MATCH (area:Area) WHERE area.name = $areas[position]
CALL (area) {
  OPTIONAL MATCH (area)-[rel:IN_CITY]->(city:City)
  RETURN area AS a, rel, city AS b, 0 AS weight
  UNION
  MATCH (cluster:Cluster)-[rel:SPANS]->(area) WHERE $hotspots
  RETURN cluster AS a, rel, area AS b, -rel.restaurant_count AS weight
}
RETURN elementId(a) AS source_id, labels(a)[0] AS source_label, properties(a) AS source_properties,
       type(rel) AS type,
       elementId(b) AS target_id, labels(b)[0] AS target_label, properties(b) AS target_properties
ORDER BY position, weight
""".strip()

SHAPE_PROPERTIES = ("_geojson", "pin")
# Quoted values in the query, e.g. 'Korean'.
QUERY_LITERALS = re.compile(r"'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"")


class GraphEvidenceError(RuntimeError):
    pass


# The graph behind an answer: its restaurants, or its areas if it has none. landmarks: the graph's NearbyPlace names
# the search was around, linked to the restaurants NEAR them.
def build_graph_evidence(records: list[dict[str, Any]], scope: EvidenceScope | None = None, cypher: str = "",
                         parameters: dict | None = None, answer: str = "",
                         landmarks: tuple[str, ...] = ()) -> dict | None:
    rows = [row for row in records[:MAX_RESTAURANTS] if isinstance(row, dict)]
    if scope:
        ids, anchors, areas = list(dict.fromkeys(scope.restaurant_ids))[:MAX_RESTAURANTS], [], list(scope.areas)
    else:
        ids = list(dict.fromkeys(row["restaurant_id"] for row in rows if row.get("restaurant_id") is not None))
        anchors = list(dict.fromkeys(row["anchor_id"] for row in rows
                                     if row.get("competitor_of") and row.get("anchor_id") is not None))
        areas = [] if ids else list(dict.fromkeys(str(row["area_name"]) for row in rows if row.get("area_name")))
    # Areas first, so the node limit keeps them.
    reads = ([(AREA_SUBGRAPH, {"areas": areas, "hotspots": bool(scope and scope.hotspots)})] if areas else []) + \
        ([(RESTAURANT_SUBGRAPH, {"ids": ids, "anchors": anchors})] if ids else []) + \
        ([(NEAR_LANDMARKS, {"ids": ids, "landmarks": list(landmarks)})] if ids and landmarks else [])
    found = []
    for query, query_parameters in reads:
        result = execute_cypher(query, query_parameters)
        if result.status == "skipped_disabled":
            return None
        if result.status != "success":
            raise GraphEvidenceError(f"Neo4j {result.status}: {result.detail or result.message}")
        found += result.records

    asked = _asked_values(cypher, parameters) | {area.casefold() for area in areas if scope}
    asked |= {value.casefold() for value in (scope.matched if scope else ())}
    asked |= _asked_patterns(cypher, parameters)
    found, parts = _fold_details(found, asked) if len(ids) > 1 else (found, {})
    nodes: dict[str, dict] = {}
    edges: dict[tuple[str, str, str], dict] = {}

    def add(node_id: str | None, label: str | None, properties: dict | None) -> bool:
        if not node_id:
            return False
        if node_id not in nodes:
            if len(nodes) >= MAX_NODES:
                return False
            nodes[node_id] = _node(node_id, label, properties, asked)
            if parts.get(node_id):
                nodes[node_id]["details"] = parts[node_id]
        return True

    for row in found:
        source = add(row["source_id"], row["source_label"], row["source_properties"])
        target = add(row["target_id"], row["target_label"], row["target_properties"])
        if source and target and row["type"]:
            key = (row["source_id"], row["target_id"], row["type"])
            edges.setdefault(key, {"source": row["source_id"], "target": row["target_id"], "type": row["type"]})
    if not nodes:
        return None
    _mark_picks(list(nodes.values()), answer)
    return {"nodes": list(nodes.values()), "edges": list(edges.values())}


def _node(node_id: str, label: str | None, properties: dict | None, asked: set) -> dict:
    properties = _readable(properties)
    node = {"id": node_id, "label": label, "name": _caption(label, properties), "properties": properties}
    if label != "Restaurant" and any(isinstance(value, str) and _asked_for(value, asked)
                                     for value in properties.values()):
        node["matched"] = True
    return node


def _asked_for(value: str, asked: set) -> bool:
    return any(value.casefold() == item if isinstance(item, str) else item.fullmatch(value) for item in asked)


# Regex filters (=~), matched whole like Neo4j.
def _asked_patterns(cypher: str, parameters: dict | None) -> set:
    sources = [(parameters or {}).get(name) for name in re.findall(r"=~\s*\$(\w+)", cypher or "")]
    sources += [single or double for single, double in re.findall(r"=~\s*(?:'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\")",
                                                                   cypher or "")]
    patterns = set()
    for source in sources:
        if isinstance(source, str):
            try:
                patterns.add(re.compile(source.replace("(?i)", ""), re.IGNORECASE))
            except re.error:
                continue
    return patterns


# Map shapes are not shown on the graph.
def _readable(properties: dict | None) -> dict:
    return {key: value for key, value in _plain(properties or {}).items() if not key.endswith(SHAPE_PROPERTIES)}


def _asked_values(cypher: str, parameters: dict | None) -> set[str]:
    values = [single or double for single, double in QUERY_LITERALS.findall(cypher or "")]

    def walk(value: Any) -> None:
        if isinstance(value, str):
            values.append(value)
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                walk(item)
    for value in (parameters or {}).values():
        walk(value)
    return {value.strip().casefold() for value in values if value.strip()}


# With several restaurants, each one's own nodes (price, rating, facilities...) open on click.
# Nodes the question matched stay on the graph.
def _fold_details(rows: list[dict], asked: set[str]) -> tuple[list[dict], dict[str, list[dict]]]:
    owners: dict[str, list[str]] = {}
    parts: dict[str, dict[str, dict]] = {}
    for row in rows:
        if row["source_label"] != "Restaurant" or not row["target_id"] or row["target_label"] == "Restaurant":
            continue
        node = _node(row["target_id"], row["target_label"], row["target_properties"], asked)
        if node.get("matched"):
            continue
        if row["source_id"] not in owners.setdefault(row["target_id"], []):
            owners[row["target_id"]].append(row["source_id"])
        parts.setdefault(row["source_id"], {}).setdefault(row["target_id"], {**node, "type": row["type"]})
    restaurants = {row["source_id"]: row["source_properties"] for row in rows if row["source_label"] == "Restaurant"}
    kept = []
    for row in rows:
        if row["target_id"] in owners and row["source_label"] == "Restaurant":
            # Keep the restaurant itself.
            kept.append({**row, "type": None, "target_id": None, "target_label": None, "target_properties": None})
            continue
        if row["source_id"] in owners:
            kept += [{**row, "source_id": owner, "source_label": "Restaurant", "source_properties": restaurants[owner]}
                     for owner in owners[row["source_id"]]]
        else:
            kept.append(row)
    return kept, {restaurant: list(found.values())[:MAX_NODES] for restaurant, found in parts.items()}


# Restaurants named in the answer's last paragraph are its picks.
def _mark_picks(nodes: list[dict], answer: str) -> None:
    restaurants = [node for node in nodes if node["label"] == "Restaurant"]
    paragraphs = [part.strip() for part in (answer or "").split("\n\n") if part.strip()]
    closing = paragraphs[-1].casefold() if len(paragraphs) > 1 else ""
    if len(restaurants) < 2 or not closing or closing.lstrip("*").startswith(("- ", "* ")):
        return
    for node in restaurants:
        names = {node["name"], node["properties"].get("brand")}
        if any(isinstance(name, str) and name.strip() and name.casefold() in closing for name in names):
            node["pick"] = True


def _words(value: Any) -> str:
    text = str(value).replace("_", " ").strip()
    return text[:1].upper() + text[1:]


def _caption(label: str | None, properties: dict) -> str:
    if properties.get("name") not in (None, ""):
        return str(properties["name"])
    value = None
    if label == "Cluster" and properties.get("restaurant_count") is not None:
        value = response("graph.hotspot", count=properties["restaurant_count"])
    elif label == "Rating" and isinstance(properties.get("rating_score"), (int, float)):
        value = response("graph.rating", score=f"{properties['rating_score']:.1f}")
    elif label == "PriceRange" and properties.get("tier"):
        price = money_label(properties.get("avg_meal_price"), policy("price_matching")["default_currency"])
        value = response("graph.price", tier=_words(properties["tier"]), price=price) if price \
            else _words(properties["tier"])
    elif label == "Location" and properties.get("postcode"):
        value = response("graph.postcode", postcode=properties["postcode"])
    elif label == "OperatingHours" and hours_label(properties.get(weekday_today())):
        value = response("graph.hours", hours=hours_label(properties.get(weekday_today())))
    elif label == "BusinessProfile" and properties.get("service_style"):
        value = _words(properties["service_style"])
    return value or ""  # the app shows the type name
