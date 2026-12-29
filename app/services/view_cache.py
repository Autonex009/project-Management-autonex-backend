"""Cached GET routes that cannot serve data older than the last commit.

`cached_get` replaces `router.get` on read-only endpoints. It stores the serialised
response, so a hit skips the queries, the ORM and response serialisation. The tables
the endpoint read are recorded while it runs, and the entry is ignored as soon as any
of them changes (see cache_sync). Dependencies are observed, not declared, so adding a
query to an endpoint cannot silently leave its cache stale.

Only use it on endpoints that
  * are pure functions of the caller, their parameters, today's date and the database;
  * do not write, set response headers, or read request headers.
"""
from __future__ import annotations

import functools
import inspect
import json
from typing import Any, Callable, Optional

from fastapi import Response
from fastapi.encoders import jsonable_encoder
from pydantic import TypeAdapter
from sqlalchemy.orm import Session

from app.cache_metrics import CACHE_REQUESTS
from app.models.user import User
from app.services import cache_sync
from app.services.project_cache import InMemoryTTLCache
from app.utils.business_time import today_ist

_views = InMemoryTTLCache(ttl_seconds=60.0, max_size=5000)
_MAX_CACHED_BYTES = 2_000_000

# Identity comes from these whether or not the endpoint queries them itself.
_ALWAYS = frozenset({"users", "employees"})


def _key(name: str, kwargs: dict) -> tuple:
    parts: list[Any] = [name, today_ist()]
    for arg, value in sorted(kwargs.items()):
        if isinstance(value, Session):
            continue
        if isinstance(value, User):
            value = (value.id, value.role, value.employee_id, value.email)
        elif isinstance(value, list):
            value = tuple(value)
        parts.append((arg, value))
    return tuple(parts)


def cached_get(
    router,
    path: str,
    *,
    ttl: float = 60.0,
    owners: Optional[dict[str, Callable[[dict], Optional[int]]]] = None,
    response_model: Any = None,
    **route_kwargs,
):
    """`@router.get` with a commit-fresh response cache.

    `owners` narrows what clears an entry: {table: arguments -> person} promises that EVERY
    query the endpoint makes on `table` is filtered to that person's rows (see
    cache_sync.owned). Unlike the tables, this cannot be observed, so leave it out if unsure.

    The undecorated function is returned, so other code and tests calling it directly
    still get plain Python objects.
    """
    adapter = TypeAdapter(response_model) if response_model is not None else None

    def render(result: Any) -> bytes:
        if adapter is not None:
            return adapter.dump_json(adapter.validate_python(result, from_attributes=True), by_alias=True)
        return json.dumps(
            jsonable_encoder(result), ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")

    def decorate(fn):
        name = f"{fn.__module__}.{fn.__qualname__}"
        label = f"view:{fn.__module__.rsplit('.', 1)[-1]}.{fn.__name__}"

        @functools.wraps(fn)
        def endpoint(**kwargs):
            key = _key(name, kwargs)
            entry = _views.get(key)
            if entry is not None:
                body, versions = entry
                if cache_sync.snapshot(versions) == versions:
                    CACHE_REQUESTS.labels(label, "hit").inc()
                    return Response(content=body, media_type="application/json")

            CACHE_REQUESTS.labels(label, "miss" if entry is None else "stale").inc()
            tables = cache_sync.known_tables()
            narrowed = {t: cache_sync.owned(t, owner(kwargs)) for t, owner in (owners or {}).items()}
            before = cache_sync.snapshot(tables.union(*narrowed.values()))
            with cache_sync.track_reads() as reads:
                result = fn(**kwargs)
                if isinstance(result, Response):
                    return result
                body = render(result)
            used = {n for t in (reads & tables) | _ALWAYS for n in narrowed.get(t, (t,))}
            if len(body) <= _MAX_CACHED_BYTES:
                _views.set(key, (body, {t: before[t] for t in used if t in before}), ttl=ttl)
            return Response(content=body, media_type="application/json")

        if inspect.iscoroutinefunction(fn):
            raise TypeError(f"cached_get does not support async endpoints: {name}")
        router.add_api_route(path, endpoint, methods=["GET"], response_model=response_model, **route_kwargs)
        return fn

    return decorate
