"""Counters for the caches and slow queries, exported on /metrics with the rest.

Kept free of app imports so the cache and database modules can use it without cycles.
"""
import logging
import os
import time

from prometheus_client import Counter, Histogram
from sqlalchemy import event
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)

# result: "hit" (RAM), "l2_hit" (Redis), "stale" (present but outdated by a commit), "miss"
CACHE_REQUESTS = Counter("app_cache_requests_total", "Cache lookups by outcome", ["cache", "result"])
REDIS_SECONDS = Histogram(
    "app_cache_redis_seconds",
    "Round-trip time of cache calls to Redis",
    ["op"],
    buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 1.0),
)
SLOW_QUERIES = Counter("app_db_slow_queries_total", "Queries slower than SLOW_QUERY_MS")

SLOW_QUERY_SECONDS = float(os.getenv("SLOW_QUERY_MS") or 1000) / 1000


def cache_label(cache_key: str) -> str:
    """'cache:leaderboard:2026-12-01:...' -> 'leaderboard'. Never includes ids or dates."""
    parts = str(cache_key).split(":")
    return parts[1] if len(parts) > 1 else parts[0]


@event.listens_for(Engine, "before_cursor_execute")
def _start_timer(_conn, _cursor, _statement, _params, context, _many) -> None:
    if context is not None:
        context._app_started = time.perf_counter()


@event.listens_for(Engine, "after_cursor_execute")
def _log_if_slow(_conn, _cursor, statement, _params, context, _many) -> None:
    started = getattr(context, "_app_started", None)
    if started is None:
        return
    elapsed = time.perf_counter() - started
    if elapsed >= SLOW_QUERY_SECONDS:
        SLOW_QUERIES.inc()
        # Parameters are left out on purpose: they hold names, emails and salaries.
        logger.warning("slow query: %.0f ms: %s", elapsed * 1000, " ".join(statement.split())[:500])
