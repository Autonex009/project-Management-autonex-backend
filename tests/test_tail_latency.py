"""What keeps slow requests from holding up the light ones: see app/warmup.py and view_cache."""
import asyncio
import re
import threading
import time
from datetime import date, timedelta

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.testclient import TestClient
from starlette.routing import Match

from app import warmup
from app.api.projects import _working_days
from app.models.user import User
from app.services import view_cache
from app.services.auth_service import get_current_user
from app.services.view_cache import cached_get


@pytest.fixture
def site():
    """An app with one cached route. `site.user` is the caller, `site.runs` counts work done."""
    view_cache._views.invalidate()
    app, router = FastAPI(), APIRouter()
    app.runs, app.user = [], User(id=1, role="admin", email="a@x.com", name="A")

    @cached_get(router, "/list", shared=True, headers={"Cache-Control": "no-store"})
    def listing(size: int = 1, current_user: User = Depends(get_current_user)):
        app.runs.append(current_user.id)
        time.sleep(0.05)
        return ["row"] * size

    app.include_router(router)
    app.add_middleware(GZipMiddleware, minimum_size=1000)
    app.dependency_overrides[get_current_user] = lambda: app.user
    yield app
    view_cache._views.invalidate()


def test_stored_compression_is_sent_only_to_clients_that_accept_it(site):
    client = TestClient(site)
    for _ in range(2):  # computed, then cached
        zipped = client.get("/list?size=2000", headers={"Accept-Encoding": "gzip"})
        plain = client.get("/list?size=2000", headers={"Accept-Encoding": "identity"})
        assert zipped.headers["content-encoding"] == "gzip"
        assert "content-encoding" not in plain.headers
        assert zipped.json() == plain.json() == ["row"] * 2000
        assert int(plain.headers["content-length"]) == len(plain.content)
        for reply in (zipped, plain):
            assert "accept-encoding" in reply.headers["vary"].lower()
            assert reply.headers["cache-control"] == "no-store"
    small = client.get("/list", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in small.headers and small.json() == ["row"]
    assert len(site.runs) == 2


def test_only_full_access_roles_share_a_result(site):
    client = TestClient(site)
    for id, role in ((1, "admin"), (2, "admin"), (3, "hr"), (4, "pm"), (5, "pm")):
        site.user = User(id=id, role=role, email=f"{id}@x.com", name="N")
        assert client.get("/list").status_code == 200
    assert site.runs == [1, 3, 4, 5]


def test_a_named_role_shares_a_result_but_managers_never_do():
    def key(id, role, shared=("employee",)):
        return view_cache._key("projects", {"user": User(id=id, role=role, email=f"{id}@x.com", name="N")}, shared)

    assert key(1, "employee") == key(2, "employee")
    assert key(1, "employee", shared=True) != key(2, "employee", shared=True)
    assert key(1, "pm") != key(2, "pm") and key(1, "team_lead") != key(2, "team_lead")
    assert len({key(1, role) for role in ("employee", "admin", "hr", "pm")}) == 4


def test_identical_requests_at_once_are_computed_once(site):
    client = TestClient(site)
    replies = []
    threads = [threading.Thread(target=lambda: replies.append(client.get("/list").json())) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert replies == [["row"]] * 6
    assert len(site.runs) == 1


def test_a_changed_profile_is_not_served_from_the_old_key():
    old = User(id=1, role="pm", email="a@x.com", name="Old")
    new = User(id=1, role="pm", email="a@x.com", name="New")
    assert view_cache._key("me", {"user": old}, False) != view_cache._key("me", {"user": new}, False)


def test_warm_up_can_call_a_route_directly(site):
    assert asyncio.run(warmup._get(site, "/list?size=3", "token")) == 200
    assert TestClient(site).get("/list?size=3").json() == ["row"] * 3
    assert len(site.runs) == 1


def test_warm_up_pages_exist():
    from app.main import app

    def exists(url):
        scope = {"type": "http", "method": "GET", "path": url.partition("?")[0], "root_path": "", "headers": []}
        return any(route.matches(scope)[0] == Match.FULL for route in app.router.routes)

    assert exists("/api/auth/me") and not exists("/api/no-such-page")
    assert [url for url in warmup._ADMIN_PAGES + warmup._EMPLOYEE_PAGES if not exists(url)] == []


def test_no_route_is_hidden_by_another_router():
    """app/main.py orders routers by traffic, which is only safe while their URLs do not overlap."""
    from app.main import app

    routes = []
    for included in app.router.routes:
        contexts = getattr(included, "effective_route_contexts", None)
        routes += [(included, route) for route in (contexts() if contexts else [])]
    assert len(routes) > 300

    hidden = []
    for owner, route in routes:
        method = sorted(route.methods)[0]
        path = re.sub(r"{[^}]+}", "7", route.path)
        scope = {"type": "http", "method": method, "path": path, "root_path": "", "headers": []}
        for other, candidate in routes:
            if other is not owner and candidate.matches(dict(scope))[0] == Match.FULL:
                hidden.append(f"{method} {route.path} also matches {candidate.path}")
    assert hidden == []


def test_warm_up_never_blocks_startup(monkeypatch):
    def unreachable():
        raise ConnectionError("no database")

    monkeypatch.setattr(warmup, "_tokens", unreachable)
    asyncio.run(warmup.warm_up(FastAPI()))
    monkeypatch.setattr(warmup, "_tokens", lambda: time.sleep(0.5) or [])
    monkeypatch.setenv("WARMUP_SECONDS", "0.05")
    asyncio.run(warmup.warm_up(FastAPI()))


def test_working_days_match_counting_each_day():
    for offset in range(7):
        start = date(2026, 12, 28) + timedelta(days=offset)
        for length in range(-3, 40):
            days = [start + timedelta(days=i) for i in range(length + 1)]
            assert _working_days(start, start + timedelta(days=length)) == sum(d.weekday() < 5 for d in days)
