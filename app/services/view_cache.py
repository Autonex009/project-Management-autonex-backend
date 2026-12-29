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
import gzip
import inspect
import json
from typing import Any, Callable, Optional, Union

from fastapi import Response
from fastapi.encoders import jsonable_encoder
from pydantic import TypeAdapter
from sqlalchemy.orm import Session
from starlette.datastructures import Headers

from app.cache_metrics import CACHE_REQUESTS
from app.models.user import User
from app.services import cache_sync
from app.services.project_cache import InMemoryTTLCache, _get_local_flight_lock
from app.services.project_scope import has_full_access
from app.utils.business_time import today_ist

_views = InMemoryTTLCache(ttl_seconds=60.0, max_size=5000)
_MAX_CACHED_BYTES = 2_000_000

# Identity comes from these whether or not the endpoint queries them itself.
_ALWAYS = frozenset({"users", "employees"})


class _Body:
    """A rendered response, compressed once here rather than again for every reader."""

    __slots__ = ("plain", "zipped")

    def __init__(self, plain: bytes) -> None:
        self.plain = plain
        self.zipped = gzip.compress(plain, 5, mtime=0) if len(plain) >= 1000 else None


class _JSON(Response):
    """Sends the stored gzip bytes to clients that accept them. GZipMiddleware leaves a
    response that already has a Content-Encoding alone."""

    media_type = "application/json"

    def __init__(self, body: _Body, headers: Optional[dict] = None) -> None:
        super().__init__(content=body.plain, headers=headers)
        self._zipped = body.zipped

    async def __call__(self, scope, receive, send) -> None:
        if self._zipped is not None:
            self.headers.add_vary_header("Accept-Encoding")
            if "gzip" in Headers(scope=scope).get("accept-encoding", ""):
                self.body = self._zipped
                self.headers["Content-Encoding"] = "gzip"
                self.headers["Content-Length"] = str(len(self._zipped))
        await super().__call__(scope, receive, send)


def _key(name: str, kwargs: dict, shared: Union[bool, tuple[str, ...]]) -> tuple:
    parts: list[Any] = [name, today_ist()]
    for arg, value in sorted(kwargs.items()):
        if isinstance(value, Session):
            continue
        if isinstance(value, User):
            if shared and (has_full_access(value) or (shared is not True and value.role in shared)):
                value = value.role
            else:
                # Everything an endpoint may copy from the caller. The caller was loaded before
                # the versions are read, so a change in between must lead to a different key.
                value = (
                    value.id, value.role, value.employee_id, value.email, value.name,
                    value.must_change_password, value.razorpay_email, repr(value.skills),
                )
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
    shared: Union[bool, tuple[str, ...]] = False,
    headers: Optional[dict[str, str]] = None,
    response_model: Any = None,
    **route_kwargs,
):
    """`@router.get` with a commit-fresh response cache.

    `owners` narrows what clears an entry: {table: arguments -> person} promises that EVERY
    query the endpoint makes on `table` is filtered to that person's rows (see
    cache_sync.owned). Unlike the tables, this cannot be observed, so leave it out if unsure.

    `shared` promises that people with full access (admin, HR) get the same answer as
    everyone else with their role, so one computed result serves them all. A tuple of role
    names promises the same for those roles too. Other roles always get their own result.
    `headers` are sent with every response.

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
            key = _key(name, kwargs, shared)

            def cached() -> tuple[Optional[_Body], str]:
                entry = _views.get(key)
                if entry is None:
                    return None, "miss"
                body, versions = entry
                return (body, "hit") if cache_sync.snapshot(versions) == versions else (None, "stale")

            body, outcome = cached()
            if body is None:
                # A page often asks for the same thing several times at once: compute it once.
                # The wait is bounded, because a waiter may hold a connection the first needs.
                lock = _get_local_flight_lock(repr(key))
                held = lock.acquire(timeout=5)
                try:
                    body = cached()[0] if held else None
                    if body is None:
                        body = compute(key, kwargs)
                        if isinstance(body, Response):
                            return body
                    else:
                        outcome = "hit"
                finally:
                    if held:
                        lock.release()
            CACHE_REQUESTS.labels(label, outcome).inc()
            return _JSON(body, headers)

        def compute(key: tuple, kwargs: dict):
            tables = cache_sync.known_tables()
            narrowed = {t: cache_sync.owned(t, owner(kwargs)) for t, owner in (owners or {}).items()}
            before = cache_sync.snapshot(tables.union(*narrowed.values()))
            with cache_sync.track_reads() as reads:
                result = fn(**kwargs)
                if isinstance(result, Response):
                    return result
                body = _Body(render(result))
            used = {n for t in (reads & tables) | _ALWAYS for n in narrowed.get(t, (t,))}
            if len(body.plain) <= _MAX_CACHED_BYTES:
                _views.set(key, (body, {t: before[t] for t in used if t in before}), ttl=ttl)
            return body

        if inspect.iscoroutinefunction(fn):
            raise TypeError(f"cached_get does not support async endpoints: {name}")
        router.add_api_route(path, endpoint, methods=["GET"], response_model=response_model, **route_kwargs)
        return fn

    return decorate
