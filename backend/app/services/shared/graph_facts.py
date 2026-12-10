# Figures about PJ as a whole, read from Neo4j so they follow the data. execute_cypher caches each read for a
# few minutes, so these cost one small query now and then.

from typing import Any

from .neo4j import execute_cypher

RATING_RANGE = """
MATCH (:Restaurant {counted_as_open: true})-[:HAS_RATING]->(rt:Rating)
WHERE rt.total_reviews >= $minimum AND rt.rating_score IS NOT NULL
RETURN percentileCont(rt.rating_score, 0.05) AS low, percentileCont(rt.rating_score, 0.95) AS high
""".strip()
LARGEST_AREAS = """
MATCH (r:Restaurant {counted_as_open: true})-[:LOCATED_IN]->(:Location)-[:IN_AREA]->(a:Area)
RETURN a.name AS name, count(r) AS restaurants
ORDER BY restaurants DESC, name
LIMIT $limit
""".strip()


# The usual spread of established places' ratings (5th to 95th percentile); None when it cannot be read.
def rating_range(minimum_reviews: int, timeout_seconds: float | None = None) -> tuple[float, float] | None:
    found = execute_cypher(RATING_RANGE, {"minimum": minimum_reviews}, timeout_seconds=timeout_seconds,
                           purpose="rating range")
    row: dict[str, Any] = found.records[0] if found.status == "success" and found.records else {}
    low, high = row.get("low"), row.get("high")
    return (float(low), float(high)) if isinstance(low, (int, float)) and isinstance(high, (int, float)) \
        and high > low else None


# The areas with the most open restaurants, largest first; [] when they cannot be read.
def largest_areas(limit: int, timeout_seconds: float | None = None) -> list[str]:
    found = execute_cypher(LARGEST_AREAS, {"limit": limit}, timeout_seconds=timeout_seconds, purpose="largest areas")
    return [row["name"] for row in found.records if row.get("name")] if found.status == "success" else []


# The landmark a "near 1 Utama" question means: of the places of that kind whose name has all the words, the one most
# of the given restaurants are NEAR (any restaurant when ids is None), so a shared word never picks another mall.
LANDMARK = """
MATCH (r:Restaurant {counted_as_open: true})-[:NEAR]->(np:NearbyPlace {kind: $kind})
WHERE ($ids IS NULL OR r.restaurant_id IN $ids) AND np.latitude IS NOT NULL AND np.longitude IS NOT NULL
  AND all(word IN $words WHERE replace(replace(toLower(np.name), ' ', ''), "'", '') CONTAINS word)
RETURN np.name AS name, np.latitude AS latitude, np.longitude AS longitude, count(DISTINCT r) AS restaurants
ORDER BY restaurants DESC
LIMIT 1
""".strip()


# {name, latitude, longitude} of the landmark the intent names (near.which "named"), or None.
def landmark(near: dict[str, Any] | None, ids: list[Any] | None = None,
             timeout_seconds: float | None = None) -> dict[str, Any] | None:
    near = near or {}
    words = [word.replace("'", "") for word in str(near.get("name") or "").lower().split()]
    if near.get("which") != "named" or not near.get("kind") or not words:
        return None
    found = execute_cypher(LANDMARK, {"kind": near["kind"], "ids": ids or None, "words": words},
                           timeout_seconds=timeout_seconds, purpose="landmark")
    row = found.records[0] if found.status == "success" and found.records else None
    return row if row and isinstance(row.get("latitude"), (int, float)) else None


# Each area's food clusters (DBSCAN hotspots, from the clusters that reach into it): how many, how many of its places
# sit in them, the largest, and their density. Cluster.density_score is restaurants per km2 inside the cluster's outline;
# an area's density weights each cluster by how many of the area's places it holds (FR-35).
AREA_DENSITY = """
MATCH (c:Cluster)-[s:SPANS]->(a:Area)
RETURN a.name AS area_name, count(c) AS clusters, sum(s.restaurant_count) AS clustered,
       max(c.restaurant_count) AS largest, max(c.density_score) AS densest,
       sum(s.restaurant_count * c.density_score) / sum(s.restaurant_count) AS density
""".strip()


# {area name: its cluster figures}; an area with no cluster is absent. None when the graph cannot be read.
def area_density(timeout_seconds: float | None = None) -> dict[str, dict[str, float]] | None:
    found = execute_cypher(AREA_DENSITY, {}, timeout_seconds=timeout_seconds, purpose="restaurant density")
    if found.status != "success":
        return None
    return {row["area_name"]: {"clusters": int(row["clusters"]), "clustered": int(row["clustered"] or 0),
                               "largest": int(row["largest"] or 0), "densest": round(float(row["densest"] or 0), 1),
                               "density": round(float(row["density"] or 0), 1)}
            for row in found.records if row.get("area_name")}
