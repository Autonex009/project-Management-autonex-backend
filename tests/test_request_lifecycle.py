"""A pooled connection belongs to the endpoint, not to the response or background work."""
import asyncio
import inspect
import threading

from fastapi import BackgroundTasks, Depends, FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

import app.api.checkins as checkins
from app.db import database, deps
from app.db.database import get_db


def _dependants(dependant):
    for child in dependant.dependencies:
        yield child
        yield from _dependants(child)


def _api_routes(routes):
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        nested = getattr(route, "routes", None) or getattr(getattr(route, "original_router", None), "routes", None)
        if nested:
            yield from _api_routes(nested)


def test_every_route_releases_its_session_before_responding():
    from app.main import app

    routes = list(_api_routes(app.routes))
    uses = [(r.path, d.scope) for r in routes for d in _dependants(r.dependant) if d.call is get_db]
    assert len(uses) > 200, "route discovery is broken"
    assert not {path for path, scope in uses if scope != "function"}


def test_there_is_only_one_get_db():
    assert deps.get_db is database.get_db


def test_connection_is_back_in_the_pool_during_background_work(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path}/t.db", poolclass=QueuePool, pool_size=1, max_overflow=0)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    held = {}
    api = FastAPI()

    @api.get("/x")
    def x(tasks: BackgroundTasks, db=Depends(get_db, scope="function")):
        db.execute(text("select 1"))
        held["endpoint"] = engine.pool.checkedout()
        tasks.add_task(lambda: held.update(background=engine.pool.checkedout()))
        return {}

    assert TestClient(api).get("/x").status_code == 200
    assert held == {"endpoint": 1, "background": 0}
    engine.dispose()


def test_connection_is_returned_when_the_endpoint_fails(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path}/t.db", poolclass=QueuePool, pool_size=1, max_overflow=0)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    api = FastAPI()

    @api.get("/x")
    def x(db=Depends(get_db, scope="function")):
        db.execute(text("select 1"))
        raise RuntimeError("boom")

    client = TestClient(api, raise_server_exceptions=False)
    for _ in range(3):  # a leak would time out on the second call: the pool holds one
        assert client.get("/x").status_code == 500
    assert engine.pool.checkedout() == 0
    engine.dispose()


def _pooled_session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/r.db", poolclass=QueuePool, pool_size=1, max_overflow=0)
    database.Base.metadata.create_all(engine)
    return engine, sessionmaker(autocommit=False, autoflush=False, bind=engine)()


def test_release_connection_keeps_objects_usable(tmp_path):
    from app.models.employee import Employee

    engine, db = _pooled_session(tmp_path)
    db.add(Employee(id=1, name="Asha", email="a@x.com", status="active", employee_type="Full-time"))
    db.commit()
    emp = db.get(Employee, 1)
    assert engine.pool.checkedout() == 1
    database.release_connection(db)
    assert emp.name == "Asha"
    assert engine.pool.checkedout() == 0, "reading a loaded object must not reconnect"
    emp.name = "Asha K"
    db.commit()
    assert db.query(Employee.name).scalar() == "Asha K"
    db.close()
    engine.dispose()


def test_release_connection_never_commits_half_a_request(tmp_path):
    from app.models.employee import Employee

    engine, db = _pooled_session(tmp_path)
    db.add(Employee(id=1, name="Asha", email="a@x.com", status="active", employee_type="Full-time"))
    database.release_connection(db)  # unsaved
    db.flush()
    database.release_connection(db)  # written, not committed
    db.rollback()
    assert db.query(Employee).count() == 0
    db.close()
    engine.dispose()


def test_leave_approval_holds_no_connection_during_razorpay(tmp_path, monkeypatch):
    from datetime import date

    import app.api.leaves as leaves
    from app.models.employee import Employee
    from app.models.leave import Leave
    from app.models.user import User

    engine, db = _pooled_session(tmp_path)
    db.add_all([
        Employee(id=1, name="Asha", email="a@x.com", status="active", employee_type="Full-time"),
        User(id=9, name="Admin", email="admin@x.com", password_hash="x", role="admin", is_active=True),
        Leave(id=5, employee_id=1, start_date=date(2026, 12, 29), end_date=date(2026, 12, 30),
              leave_type="paid", status="pending"),
    ])
    db.commit()
    held = []
    monkeypatch.setattr(leaves, "sync_leave_to_razorpay", lambda *_: held.append(engine.pool.checkedout()))
    monkeypatch.setattr(leaves, "try_get_or_cache_employee_slack_user_id", lambda *_: None)
    monkeypatch.setattr(leaves, "try_send_leave_status_message", lambda **_: True)
    monkeypatch.setattr(leaves, "trigger_leave_revalidation", lambda *_: None)
    api = FastAPI()
    api.include_router(leaves.router)
    admin = User(id=9, name="Admin", email="admin@x.com", role="admin", is_active=True)
    api.dependency_overrides[get_db] = lambda: db
    from app.services.auth_service import get_current_user
    api.dependency_overrides[get_current_user] = lambda: admin

    body = TestClient(api).patch("/api/leaves/5/approve", json={}).json()
    assert held == [0]
    assert body["status"] == "approved" and body["razorpay_applied"] is True
    db.expire_all()
    saved = db.get(Leave, 5)
    assert (saved.status, saved.razorpay_applied, saved.approved_by) == ("approved", True, 9)
    db.close()
    engine.dispose()


def test_checkin_notifier_never_touches_the_database_on_the_event_loop(monkeypatch):
    """With the pool exhausted a checkout waits up to DB_POOL_TIMEOUT. On the event loop that
    froze every request, including those holding the connections it was waiting for."""
    loop_thread = threading.get_ident()
    used_on = []

    class Session:
        def query(self, *_):
            used_on.append(threading.get_ident())
            raise RuntimeError("stop here")

        def close(self):
            pass

    monkeypatch.setattr(database, "SessionLocal", Session)
    asyncio.run(checkins._notify_checkin_on_slack(1, "WFO", "10:00 AM"))
    assert used_on and loop_thread not in used_on


def test_file_uploads_do_not_run_on_the_event_loop():
    from app.api.employee_documents import upload_employee_document
    from app.api.employees import upload_employee_avatar
    from app.api.guidelines import upload_guideline
    from app.api.onboarding import import_quiz_questions

    for endpoint in (upload_employee_avatar, upload_employee_document, upload_guideline, import_quiz_questions):
        assert not inspect.iscoroutinefunction(endpoint), endpoint.__name__
