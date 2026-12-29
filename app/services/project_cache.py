
"""
Thread-safe in-memory TTL caching service for Project and Employee Portal views.
Zero Redis dependency. Safe for AnyIO / multi-worker thread pools.
Complies with skilss.md Law 3 & Law 10 (Memory Leak and Connection Pool protection).
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional, Union

from app.cache_metrics import CACHE_REQUESTS, REDIS_SECONDS, cache_label

logger = logging.getLogger(__name__)


class InMemoryTTLCache:
    """Thread-safe in-memory cache with configurable TTL and max-size eviction.
    Protects the 14-connection Supabase pool by serving burst views from RAM.
    Supports both instance-level and optional per-item TTL overrides.

    Pass `tables` to tie entries to the database: an entry is dropped as soon as a
    commit touches any of those tables (see app/services/cache_sync.py). It may be a
    function of the key, for entries that depend on one person's rows only. Without it,
    entries live until their TTL or an explicit invalidate().
    """

    def __init__(
        self,
        ttl_seconds: float = 60.0,
        max_size: int = 1000,
        tables: Union[tuple[str, ...], Callable[[Any], tuple[str, ...]]] = (),
    ) -> None:
        self.ttl = ttl_seconds
        self.tables = tables
        self._misses = threading.local()
        self.max_size = max_size
        self._cache: dict[Any, tuple] = {}
        self._lock = threading.Lock()

    def get(self, key: Any) -> Optional[Any]:
        """Fetch item if present and within TTL."""
        now = time.time()
        version = self._version(key)
        with self._lock:
            if key in self._cache:
                entry = self._cache[key]
                ts = entry[0]
                val = entry[1]
                effective_ttl = entry[2] if len(entry) > 2 else self.ttl
                fresh = len(entry) < 4 or entry[3] == version
                if fresh and now - ts < effective_ttl:
                    return val
                # Expired or out of date - remove immediately
                del self._cache[key]
        if self.tables:
            # The caller is about to query. Remember the version from before that query,
            # so a commit landing in between cannot be stored as if it were included.
            self._misses.last = (key, version)
        return None

    def _version(self, key: Any) -> Optional[str]:
        if not self.tables:
            return None
        from app.services import cache_sync

        return cache_sync.token(*(self.tables(key) if callable(self.tables) else self.tables))

    def set(self, key: Any, value: Any, ttl: Optional[float] = None) -> None:
        """Store item with current timestamp, self-pruning expired or excess entries."""
        now = time.time()
        item_ttl = ttl if ttl is not None else self.ttl
        missed_key, version = getattr(self._misses, "last", (None, None))
        if missed_key == key and version is not None:
            self._misses.last = (None, None)
        else:
            version = self._version(key)
        with self._lock:
            # Self-prune expired keys if cache reaches or exceeds max_size
            if len(self._cache) >= self.max_size:
                expired = [
                    k for k, entry in self._cache.items()
                    if now - entry[0] >= (entry[2] if len(entry) > 2 else self.ttl)
                ]
                for k in expired:
                    del self._cache[k]
                # If still over capacity after pruning expired, pop oldest (FIFO)
                while len(self._cache) >= self.max_size:
                    self._cache.pop(next(iter(self._cache)), None)

            self._cache[key] = (now, value, item_ttl, version)

    def invalidate(self, key: Optional[Any] = None) -> None:
        """Invalidate cache for a specific key, or clear all entries if key is None."""
        with self._lock:
            if key is not None:
                self._cache.pop(key, None)
            else:
                self._cache.clear()

    def size(self) -> int:
        """Return the current number of cached entries."""
        with self._lock:
            return len(self._cache)


def _my_projects_tables(employee_id: int) -> tuple[str, ...]:
    from app.services.cache_sync import owned

    # Only this employee's check-ins: everyone else's would clear the entry all morning.
    return (
        "allocations", "daily_sheets", "employees", "guidelines", "main_projects", "sub_projects",
        *owned("daily_checkins", employee_id),
    )


# Global singleton instance for Employee Portal "My Projects" endpoint
my_projects_cache = InMemoryTTLCache(
    ttl_seconds=60.0,
    max_size=1000,
    tables=_my_projects_tables,
)

# L1 In-Memory Caches for Project Metadata & Active Allocations
project_name_l1_cache = InMemoryTTLCache(ttl_seconds=300.0, max_size=2000, tables=("daily_sheets",))
allocation_l1_cache = InMemoryTTLCache(ttl_seconds=60.0, max_size=1000, tables=("allocations", "daily_sheets"))
employee_profile_l1_cache = InMemoryTTLCache(
    ttl_seconds=300.0, max_size=1000, tables=("employees", "users", "allocations", "daily_sheets")
)

_redis_client: Optional[Any] = None
_last_redis_try: float = 0.0
_redis_lock = threading.Lock()


def mark_redis_unavailable() -> None:
    """Drop the client after a failed call so requests skip Redis for the retry cooldown,
    instead of each one waiting out a socket timeout."""
    global _redis_client, _last_redis_try
    with _redis_lock:
        _redis_client = None
        _last_redis_try = time.time()


def get_redis_client() -> Optional[Any]:
    """Thread-safe lazy initialization of Redis client with resilient 15s retry cooldown."""
    global _redis_client, _last_redis_try
    if _redis_client is not None:
        return _redis_client

    now = time.time()
    # Retry every 15 seconds if previously failed, rather than giving up permanently
    if now - _last_redis_try < 15.0:
        return None

    with _redis_lock:
        if _redis_client is not None:
            return _redis_client
        _last_redis_try = now

        import os
        from dotenv import load_dotenv
        load_dotenv()
        redis_url = os.getenv("REDIS_URL")
        if not redis_url:
            return None

        try:
            import redis
            client = redis.from_url(
                redis_url,
                socket_timeout=0.5,            # 500ms is plenty for Railway internal mesh (<1ms)
                socket_connect_timeout=0.5,
                decode_responses=True,
                health_check_interval=30,       # Proactively drops dead sockets
            )
            client.ping()
            _redis_client = client
            logger.info("project_cache: Connected to Redis L2 layer successfully.")
            return _redis_client
        except Exception as exc:
            logger.warning("project_cache: Redis connection failed (%s), will retry in 15s.", exc)
            _redis_client = None
            return None


def get_project_names_batch(db: Any, project_ids: list[int | str]) -> dict[int, str]:
    """Dual-tier L1 (RAM) + L2 (Redis) + L3 (PostgreSQL) lookup for project names.
    Guarantees zero N+1 queries and protects the 14-slot Supabase connection pool.
    """
    if not project_ids:
        return {}

    # Defensive parsing: convert strings, deduplicate, filter out non-integers
    valid_pids: list[int] = []
    seen = set()
    for p in project_ids:
        try:
            pid_int = int(p)
            if pid_int not in seen:
                seen.add(pid_int)
                valid_pids.append(pid_int)
        except (ValueError, TypeError):
            continue

    if not valid_pids:
        return {}

    missing_ids: list[int] = []
    result: dict[int, str] = {}

    # 1. Tier 1: Check L1 RAM (< 0.001 ms)
    for pid in valid_pids:
        cached_name = project_name_l1_cache.get(pid)
        if cached_name:
            result[pid] = cached_name
        else:
            missing_ids.append(pid)

    if not missing_ids:
        return result

    # 2. Tier 2: Check L2 Redis (~0.8 ms). Keyed by table version, so a rename is visible at once.
    from app.services.cache_sync import token
    names_key = f"cache:project_names:{token('daily_sheets')}"
    redis_client = get_redis_client()
    if redis_client:
        try:
            raw_vals = redis_client.hmget(names_key, [str(pid) for pid in missing_ids])
            still_missing = []
            for pid, val in zip(missing_ids, raw_vals):
                if val:
                    result[pid] = val
                    project_name_l1_cache.set(pid, val)
                else:
                    still_missing.append(pid)
            missing_ids = still_missing
        except Exception as exc:
            logger.debug("project_cache: Redis L2 read failed, falling back to L3: %s", exc)

    # 3. Tier 3: PostgreSQL Database Fallback (Single batch query for remaining missing IDs only)
    if missing_ids:
        try:
            import app.models.parent_project  # Required to prevent SQLAlchemy mapper Initialization errors
            import app.models.sub_project
            from app.models.project import DailySheet

            rows = db.query(DailySheet.id, DailySheet.name).filter(DailySheet.id.in_(missing_ids)).all()
            fetched_map = {r[0]: r[1] for r in rows}

            # Backfill L1 RAM and L2 Redis
            for pid, name in fetched_map.items():
                result[pid] = name
                project_name_l1_cache.set(pid, name)

            if redis_client and fetched_map:
                try:
                    redis_client.hset(names_key, mapping={str(k): v for k, v in fetched_map.items()})
                    redis_client.expire(names_key, 3600)
                except Exception as exc:
                    logger.debug("project_cache: Redis L2 write failed: %s", exc)
        except Exception as exc:
            logger.warning("project_cache: Error querying project names from DB: %s", exc)

    return result


def get_active_allocations_cached(db: Any, employee_id: int) -> set[int]:
    """Dual-tier L1 (RAM) + L2 (Redis) + L3 (PostgreSQL) lookup for employee active project IDs.
    Returns set of sub_project_ids the employee is officially allocated to.
    """
    # 1. Tier 1: Check L1 RAM (< 0.001 ms)
    cached_allocs = allocation_l1_cache.get(employee_id)
    if cached_allocs is not None:
        return cached_allocs

    # 2. Tier 2: Check L2 Redis (~0.8 ms)
    from app.services.cache_sync import token
    cache_key = f"alloc:active:{employee_id}:{token('allocations', 'daily_sheets')}"
    redis_client = get_redis_client()
    if redis_client:
        try:
            members = redis_client.smembers(cache_key)
            if members:
                # Handle sentinel for unassigned/bench employees with zero allocations
                if "__empty__" in members:
                    alloc_set = set()
                else:
                    alloc_set = {int(m) for m in members if m.isdigit()}
                allocation_l1_cache.set(employee_id, alloc_set)
                return alloc_set
        except Exception as exc:
            logger.debug("project_cache: Redis allocation read failed: %s", exc)

    # 3. Tier 3: PostgreSQL Database Fallback (Single index scan on ix_allocations_employee_active)
    from app.models.allocation import Allocation
    rows = (
        db.query(Allocation.sub_project_id)
        .filter(Allocation.employee_id == employee_id, Allocation.is_active == True)
        .all()
    )
    alloc_set = {r[0] for r in rows if r[0] is not None}

    # Backfill L1 and L2
    allocation_l1_cache.set(employee_id, alloc_set)
    if redis_client:
        try:
            redis_client.delete(cache_key)
            if alloc_set:
                redis_client.sadd(cache_key, *[str(pid) for pid in alloc_set])
            else:
                redis_client.sadd(cache_key, "__empty__")
            redis_client.expire(cache_key, 600)  # 10 Minutes TTL
        except Exception as exc:
            logger.debug("project_cache: Redis allocation write failed: %s", exc)

    return alloc_set


def invalidate_allocation_cache(employee_id: Optional[int] = None) -> None:
    """Drop allocation entries from RAM. Endpoints need not call this: the commit does it."""
    allocation_l1_cache.invalidate(employee_id)


def invalidate_my_projects_cache(employee_id: Optional[int] = None) -> None:
    """Drop 'My Projects' entries from RAM. Endpoints need not call this: the commit does it."""
    my_projects_cache.invalidate(employee_id)
    invalidate_allocation_cache(employee_id)
    if employee_id is not None:
        logger.info("Invalidated my_projects_cache and allocation_cache for employee_id=%s", employee_id)
    else:
        logger.info("Cleared all my_projects_cache and allocation_cache")


# L1 In-Memory Cache for Projects Dropdown list (1 minute TTL)
dropdown_l1_cache = InMemoryTTLCache(ttl_seconds=60.0, max_size=10, tables=("daily_sheets",))



def get_cached_projects_dropdown(db: Optional[Any] = None) -> list[dict]:
    """Fetch full active unarchived project dropdown items using Dual-Tier L1 (RAM) + L2 (Redis).
    Avoids hitting PostgreSQL for dropdown lists during active user sessions.
    """
    # 1. Tier 1: Check L1 RAM (< 0.001 ms)
    cached = dropdown_l1_cache.get("all")
    if cached is not None:
        return cached

    # 2. Tier 2: Check L2 Redis (~0.8 ms)
    from app.services.cache_sync import token
    cache_key = f"cache:projects_dropdown:{token('daily_sheets')}"
    redis_client = get_redis_client()
    if redis_client:
        try:
            raw_data = redis_client.get(cache_key)
            if raw_data:
                import json
                items = json.loads(raw_data)
                dropdown_l1_cache.set("all", items)
                return items
        except Exception as exc:
            logger.debug("project_cache: Redis dropdown read failed: %s", exc)

    # 3. Tier 3: PostgreSQL Database Fallback
    need_close = False
    session = db
    if session is None:
        from app.db.database import SessionLocal
        session = SessionLocal()
        need_close = True

    try:
        import app.models.parent_project
        import app.models.sub_project
        from sqlalchemy import func
        from app.models.project import DailySheet as Project

        from app.constants.project_constants import ARCHIVED_STATUSES
        rows = (
            session.query(
                Project.id,
                Project.name,
                Project.required_manpower,
                Project.required_expertise,
                Project.project_status,
            )
            .filter(
                (Project.project_status == None) |
                (~func.lower(Project.project_status).in_(ARCHIVED_STATUSES))
            )
            .order_by(Project.name.asc())
            .all()
        )
        items = [
            {
                "id": r[0],
                "name": r[1],
                "required_manpower": r[2] or 0,
                "required_expertise": r[3] or [],
                "project_status": r[4] or "active",
            }
            for r in rows
        ]

        # Backfill L1 RAM and L2 Redis
        dropdown_l1_cache.set("all", items)
        if redis_client:
            try:
                import json
                redis_client.set(cache_key, json.dumps(items), ex=300)
            except Exception as exc:
                logger.debug("project_cache: Redis dropdown write failed: %s", exc)

        return items
    finally:
        if need_close and session is not None:
            session.close()


# ============================================================================
# Generalized Dual-Tier (L1 RAM + L2 Redis) Single-Flight & Atomic Versioning
# ============================================================================

_local_flight_locks: dict[str, Any] = {}
_local_flight_locks_guard = threading.Lock()


def _get_local_flight_lock(key: str) -> threading.Lock:
    with _local_flight_locks_guard:
        if len(_local_flight_locks) > 2000:
            _local_flight_locks.clear()
        lock = _local_flight_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _local_flight_locks[key] = lock
        return lock


def fetch_l1_l2_single_flight(
    *,
    cache_key: str,
    l1_cache: InMemoryTTLCache,
    fetch_fn: Any,
    l1_ttl: Optional[float] = None,
    l2_ttl: int = 300,
    lock_timeout_seconds: int = 5,
    tables: tuple[str, ...] = (),
) -> Any:
    """Dual-Tier L1 (RAM) -> L2 (Redis) -> L3 (PostgreSQL) with dual-level single-flight
    mutex protection and copy-safe return values.

    Protects the 8-14 slot database pool from thundering herd stampedes while failing
    open if Redis is temporarily unreachable.

    `tables` ties the entry to those tables: any commit touching them makes it unreachable
    in both tiers. Always pass it; without it the entry is only as fresh as its TTL.
    """
    import copy
    import json
    import uuid

    if tables:
        from app.services.cache_sync import token

        cache_key = f"{cache_key}:{token(*tables)}"

    label = cache_label(cache_key)
    # 1. Fast-Path: L1 RAM (< 0.001 ms)
    val = l1_cache.get(cache_key)
    if val is not None:
        CACHE_REQUESTS.labels(label, "hit").inc()
        return copy.deepcopy(val)

    # 2. Fast-Path: L2 Redis (< 1 ms on Railway private mesh)
    redis_client = get_redis_client()
    if redis_client:
        try:
            with REDIS_SECONDS.labels("get").time():
                raw = redis_client.get(cache_key)
            if raw is not None:
                parsed = json.loads(raw)
                l1_cache.set(cache_key, copy.deepcopy(parsed), ttl=l1_ttl)
                CACHE_REQUESTS.labels(label, "l2_hit").inc()
                return parsed
        except Exception as exc:
            logger.debug("project_cache: L2 read error on %s: %s", cache_key, exc)

    # 3. Cache Miss: Level 1 in-process single-flight lock (coalesces threads in this pod)
    # Bounded wait: a waiter may already hold a pooled DB connection the leader needs, so
    # waiting forever could deadlock the pool. After the timeout it simply computes too.
    local_lock = _get_local_flight_lock(cache_key)
    got_local = local_lock.acquire(timeout=lock_timeout_seconds)
    try:
        # Re-check L1 after acquiring local lock
        val = l1_cache.get(cache_key)
        if val is not None:
            return copy.deepcopy(val)

        # Level 2 distributed lock (coalesces across pods/workers)
        lock_key = f"lock:{cache_key}"
        lock_token = str(uuid.uuid4())
        acquired_dist = False

        if redis_client:
            try:
                acquired_dist = bool(
                    redis_client.set(lock_key, lock_token, ex=lock_timeout_seconds, nx=True)
                )
            except Exception as exc:
                logger.debug("project_cache: Redis lock error on %s: %s", lock_key, exc)
                acquired_dist = True  # Circuit breaker

            if not acquired_dist:
                # Another worker is computing it — wait briefly and read L2
                for _ in range(15):  # up to 300ms (15 x 20ms)
                    time.sleep(0.020)
                    try:
                        raw = redis_client.get(cache_key)
                        if raw is not None:
                            parsed = json.loads(raw)
                            l1_cache.set(cache_key, copy.deepcopy(parsed), ttl=l1_ttl)
                            return parsed
                    except Exception:
                        break

        try:
            CACHE_REQUESTS.labels(label, "miss").inc()
            data = fetch_fn()
            l1_cache.set(cache_key, copy.deepcopy(data), ttl=l1_ttl)
            if redis_client:
                try:
                    redis_client.set(cache_key, json.dumps(data), ex=l2_ttl)
                except Exception as exc:
                    logger.debug("project_cache: L2 write error on %s: %s", cache_key, exc)
            return data
        finally:
            if redis_client and acquired_dist:
                release_lua = """
                    if redis.call("get", KEYS[1]) == ARGV[1] then
                        return redis.call("del", KEYS[1])
                    else
                        return 0
                    end
                """
                try:
                    redis_client.eval(release_lua, 1, lock_key, lock_token)
                except Exception:
                    pass
    finally:
        if got_local:
            local_lock.release()


