"""Prepare a new server process before it takes traffic.

The first request of each kind pays for compiling its SQL, opening a database connection and
filling the shared caches. After a deploy those costs land together on whoever opens the app
first, and because every request shares one Python process, light requests queue behind them.
"""
from __future__ import annotations

import asyncio
import gc
import logging
import os
import time
from datetime import timedelta
from urllib.parse import urlsplit

from fastapi.middleware.asyncexitstack import AsyncExitStackMiddleware

logger = logging.getLogger(__name__)

_CONCURRENCY = 4  # also the number of database connections opened ahead of time

_ADMIN_PAGES = (
    "/api/auth/me",
    "/api/sub-projects/kpi",
    "/api/sub-projects",
    "/api/sub-projects/paginated?page=1&limit=12&project_view=active",
    "/api/projects",
    "/api/employees/slim",
    "/api/allocations/slim",
    "/api/leaves/today-ids",
    "/api/wfh/today-ids",
    "/api/guidelines",
    "/api/signup-requests/counts",
    "/api/notifications/unread-summary",
    "/api/analytics/summary",
    "/api/analytics/autonex/kpis",
    "/api/analytics/autonex/overview",
    "/api/analytics/dashboard-kpis",
    "/api/checkins/pulse/overview",
    "/api/leaves",
    "/api/wfh",
    "/api/employees",
)
_EMPLOYEE_PAGES = (
    "/api/checkins/today",
    "/api/sub-projects/my-projects",
    "/api/leaves",
    "/api/leaves/balances",
    "/api/wfh",
    "/api/notifications",
)


async def _get(app, url: str, token: str) -> int:
    """Call one GET route in-process. Goes to the router directly, so warming up does not
    show in the request metrics."""
    parts = urlsplit(url)
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
        "scheme": "http", "path": parts.path, "raw_path": parts.path.encode(), "root_path": "",
        "query_string": parts.query.encode(), "client": ("127.0.0.1", 0), "server": ("127.0.0.1", 0),
        "headers": [(b"host", b"localhost"), (b"authorization", f"Bearer {token}".encode())],
        "app": app, "state": {},
    }
    status = 0

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]

    await AsyncExitStackMiddleware(app.router)(scope, receive, send)
    return status


def _tokens() -> list[tuple[str, tuple[str, ...]]]:
    """A one-minute token for one admin and one employee, used only inside this process."""
    from app.db.database import SessionLocal
    from app.models.user import User
    from app.services.auth_service import create_access_token

    out = []
    with SessionLocal() as db:
        for role, pages in (("admin", _ADMIN_PAGES), ("employee", _EMPLOYEE_PAGES)):
            row = (
                db.query(User.id, User.token_version)
                .filter(User.role == role, User.is_active == True, User.employee_id.isnot(None))  # noqa: E712
                .order_by(User.id)
                .first()
            )
            if row:
                claims = {"sub": str(row.id), "token_version": row.token_version}
                out.append((create_access_token(claims, timedelta(minutes=1)), pages))
    return out


async def warm_up(app) -> None:
    """Never raises and never takes longer than WARMUP_SECONDS (default 8, 0 turns it off)."""
    limit = float(os.getenv("WARMUP_SECONDS", "8"))
    if limit <= 0 or os.getenv("VERCEL"):
        return
    started = time.monotonic()
    failed: list[str] = []
    slots = asyncio.Semaphore(_CONCURRENCY)

    async def one(url: str, token: str) -> None:
        async with slots:
            try:
                await _get(app, url, token)
            except Exception as exc:
                failed.append(f"{url} ({type(exc).__name__})")

    async def run() -> None:
        jobs = [(url, token) for token, pages in await asyncio.to_thread(_tokens) for url in pages]
        await asyncio.gather(*(one(url, token) for url, token in jobs))

    try:
        await asyncio.wait_for(run(), timeout=limit)
    except Exception as exc:
        logger.warning("[startup] warm-up stopped early: %s", type(exc).__name__)
    logger.info("[startup] warm-up took %.1fs, failed: %s", time.monotonic() - started, failed or "none")


def tune_gc() -> None:
    """Exempt what startup loaded from garbage collection.

    A full collection walks every live object and stops all requests while it does. Nearly
    all of them are modules, models and routes that live until the process ends.
    """
    gc.collect()
    gc.freeze()
    gc.set_threshold(5000, 10, 10)
