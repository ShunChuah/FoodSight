import atexit
import logging
import math
import os
from dataclasses import dataclass
from functools import lru_cache
from time import perf_counter, sleep
from typing import Any

from .cache import GRAPH_ROWS
from .config import policy
from .diagnostics import kg_debug, log_timing
from .messages import response

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CypherExecutionResult:
    records: list[dict[str, Any]]
    status: str
    message: str | None = None
    detail: str | None = None


def execution_enabled() -> bool:
    return os.getenv("NEO4J_EXECUTE_QUERIES", "false").strip().lower() == "true"


def execute_cypher(
    cypher: str,
    parameters: dict[str, Any] | None = None,
    *,
    timeout_seconds: float | None = None,
    cache: bool = True,
    purpose: str | None = None,
) -> CypherExecutionResult:
    started_at = perf_counter()
    if not execution_enabled():
        log_timing("neo4j.query", started_at, status="skipped_disabled", row_count=0, purpose=purpose)
        return CypherExecutionResult([], "skipped_disabled")

    uri = os.getenv("NEO4J_URI", "").strip()
    user = os.getenv("NEO4J_USER", "").strip()
    password = os.getenv("NEO4J_PASSWORD", "").strip()
    database = os.getenv("NEO4J_DATABASE", "neo4j").strip()
    if not uri or not user or not password:
        logger.warning("Neo4j connection settings are missing")
        kg_debug("Neo4j execution skipped", "Neo4j connection settings are missing")
        log_timing("neo4j.query", started_at, status="skipped_config", row_count=0, purpose=purpose)
        return CypherExecutionResult([], "skipped_config", response("errors.unavailable"))
    cached = GRAPH_ROWS.get(uri, database, cypher, parameters or {}) if cache else None
    if cached is not None:
        return CypherExecutionResult([dict(row) for row in cached], "success")

    rows: list[dict[str, Any]] = []
    execution_status = "success"
    configured_timeout = _query_timeout()
    effective_timeout = min(configured_timeout, timeout_seconds) if timeout_seconds is not None else configured_timeout
    error_code = None
    if effective_timeout <= 0:
        log_timing("neo4j.query", started_at, status="skipped_deadline", row_count=0, timeout_s=0, purpose=purpose)
        return CypherExecutionResult([], "error", response("errors.retrieval"))
    try:
        rows = _read(uri, user, password, database, cypher, parameters or {}, effective_timeout, purpose)
    except ImportError:
        logger.warning("Neo4j driver is unavailable")
        execution_status = "skipped_missing_driver"
        kg_debug("Neo4j execution skipped", "neo4j package is not installed")
        return CypherExecutionResult([], execution_status, response("errors.unavailable"))
    except Exception as exc:
        logger.warning("Neo4j execution failed: %s", exc)
        error_code = getattr(exc, "code", None) or type(exc).__name__
        execution_status = "timeout" if "TimedOut" in error_code or isinstance(exc, TimeoutError) else "error"
        kg_debug("Neo4j query execution failed", str(exc))
        return CypherExecutionResult([], execution_status, response("errors.retrieval"), str(exc)[:500])
    finally:
        log_timing(
            "neo4j.query",
            started_at,
            status=execution_status,
            row_count=len(rows),
            configured_timeout_s=configured_timeout,
            timeout_s=round(effective_timeout, 3),
            error_code=error_code,
            purpose=purpose,
        )
    if cache:
        GRAPH_ROWS.set(rows, uri, database, cypher, parameters or {})
    return CypherExecutionResult([dict(row) for row in rows], execution_status)


def _read(uri, user, password, database, cypher, parameters, budget, purpose) -> list[dict[str, Any]]:
    from neo4j import READ_ACCESS, Query

    settings = policy("graph_reads")
    attempts, floor = settings["attempts"], settings["min_attempt_seconds"]
    started_at = perf_counter()
    driver = _driver(uri, user, password)
    for attempt in range(attempts):
        left = budget - (perf_counter() - started_at)
        timeout = min(left, max(floor, left / (attempts - attempt)))
        try:
            # Read-only session: the database itself rejects writes, in addition to the query checks.
            with driver.session(database=database, default_access_mode=READ_ACCESS) as session:
                return [dict(record) for record in session.run(Query(cypher, timeout=timeout), parameters)]
        except Exception as exc:
            left = budget - (perf_counter() - started_at)
            if attempt + 1 >= attempts or left < floor or not _retryable(exc):
                raise
            logger.warning("Neo4j read retried after %s", getattr(exc, "code", None) or type(exc).__name__)
            log_timing("neo4j.retry", started_at, status="retry", purpose=purpose)
    return []


def _retryable(exc: Exception) -> bool:
    code = getattr(exc, "code", None) or ""
    is_retryable = getattr(exc, "is_retryable", None)
    return "TimedOut" in code or isinstance(exc, TimeoutError) or bool(callable(is_retryable) and is_retryable())


WARM_UP_QUERIES = (
    "MATCH (r:Restaurant)-[:LOCATED_IN]->(l:Location)-[:IN_AREA]->(a:Area) RETURN count(DISTINCT a) AS areas",
    "MATCH (r:Restaurant)-[:SERVES]->(c:Cuisine) RETURN count(c) AS cuisines",
    "MATCH (r:Restaurant)-[:HAS_RATING]->(rt:Rating) RETURN max(rt.total_reviews) AS reviews",
    "MATCH (r:Restaurant)-[:PRICED_AT]->(p:PriceRange) RETURN avg(p.avg_meal_price) AS price",
    "MATCH (r:Restaurant)-[:HAS_PROFILE]->(bp:BusinessProfile) RETURN count(bp.halal_status) AS profiles",
    "MATCH (r:Restaurant)-[:HAS_HOURS]->(h:OperatingHours) RETURN count(h) AS hours",
    "MATCH (r:Restaurant)-[:HAS_REVIEW]->(v:Review) RETURN count(v.text) AS reviews",
    "MATCH (r:Restaurant) RETURN count(r.name) AS names, count(r.brand) AS brands",
)


def warm_up() -> None:
    # Never cached: the point is to open the connection.
    for query in WARM_UP_QUERIES:
        execute_cypher(query, cache=False)


def keep_warm() -> None:
    while True:
        warm_up()
        interval = _keep_warm_interval()
        if not interval:
            return
        sleep(interval)


def _keep_warm_interval() -> float:
    try:
        interval = float(os.getenv("NEO4J_KEEP_WARM_SECONDS", "120").strip())
    except ValueError:
        return 120.0
    return max(30.0, interval) if math.isfinite(interval) and interval > 0 else 0.0


def _query_timeout() -> float:
    configured = os.getenv("NEO4J_QUERY_TIMEOUT_SECONDS", "10").strip()
    try:
        timeout = float(configured)
    except ValueError:
        timeout = 10.0
    return max(0.5, min(timeout, 60.0)) if math.isfinite(timeout) else 10.0


@lru_cache(maxsize=4)
def _driver(uri: str, user: str, password: str):
    from neo4j import GraphDatabase

    driver = GraphDatabase.driver(uri, auth=(user, password), connection_timeout=5, connection_acquisition_timeout=10,
                                  liveness_check_timeout=30)
    atexit.register(driver.close)
    return driver
