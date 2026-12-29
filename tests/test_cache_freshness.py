"""No cache may serve data older than the last commit.

Covers cache_sync (which writes are noticed), view_cache (response caching) and the L1/L2
single-flight helper, including the races and the Redis outage they must survive.
"""
import threading
import time
from datetime import date, datetime

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, or_, text, update
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.pool import StaticPool

from app.db.database import Base, get_db
from app.models.allocation import Allocation
from app.models.daily_checkin import DailyCheckIn
from app.models.employee import Employee
from app.models.notification import Notification
from app.models.project import DailySheet
from app.models.user import User
from app.services import auth_service, cache_sync, checkin_pulse_service, project_cache, view_cache
from app.services.auth_service import get_current_user
from app.services.project_cache import InMemoryTTLCache, fetch_l1_l2_single_flight
from app.services.view_cache import cached_get


class FakeRedis:
    """The handful of commands the caches use, shared by every 'process' in a test."""

    def __init__(self):
        self.data = {}
        self.down = False

    def _check(self):
        if self.down:
            raise ConnectionError("redis is down")

    def get(self, key):
        self._check()
        return self.data.get(key)

    def mget(self, keys):
        self._check()
        return [self.data.get(k) for k in keys]

    def set(self, key, value, ex=None, nx=False):
        self._check()
        if nx and key in self.data:
            return None
        self.data[key] = str(value)
        return True

    def incr(self, key):
        self._check()
        self.data[key] = str(int(self.data.get(key, 0)) + 1)
        return int(self.data[key])

    def delete(self, *keys):
        self._check()
        for key in keys:
            self.data.pop(key, None)

    def scan_iter(self, _pattern):
        return iter(())

    def eval(self, _script, _n, key, token):
        if self.data.get(key) == token:
            del self.data[key]

    def pipeline(self, transaction=False):
        redis, calls = self, []

        class Pipe:
            def set(self, *a, **k):
                calls.append(lambda: redis.set(*a, **k))

            def incr(self, *a):
                calls.append(lambda: redis.incr(*a))

            def execute(self):
                return [call() for call in calls]

        return Pipe()


@pytest.fixture(autouse=True)
def clean_caches():
    view_cache._views.invalidate()
    cache_sync._versions.clear()
    cache_sync._local_bumps.clear()
    yield
    view_cache._views.invalidate()
    cache_sync._versions.clear()
    cache_sync._local_bumps.clear()


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(project_cache, "get_redis_client", lambda: fake)
    monkeypatch.setattr(project_cache, "mark_redis_unavailable", lambda: None)
    return fake


@pytest.fixture
def Local():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture
def db(Local):
    session = Local()
    yield session
    session.close()


def person(id, name="Asha"):
    return Employee(id=id, name=name, email=f"e{id}@x.com", status="active", employee_type="Full-time")


def version(table):
    return cache_sync.snapshot((table,))[table]


# ── Which writes are noticed ─────────────────────────────────────────────────
def test_create_update_and_delete_each_change_the_version(db):
    seen = {version("employees")}
    emp = person(1)
    db.add(emp)
    db.commit()
    seen.add(version("employees"))
    emp.name = "Renamed"
    db.commit()
    seen.add(version("employees"))
    db.delete(emp)
    db.commit()
    seen.add(version("employees"))
    assert len(seen) == 4


@pytest.mark.parametrize(
    "write",
    [
        lambda s: s.query(Employee).filter(Employee.id == 1).update({"name": "B"}),
        lambda s: s.execute(update(Employee).where(Employee.id == 1).values(name="B")),
        lambda s: s.execute(text("UPDATE employees SET name = 'B' WHERE id = 1")),
        lambda s: s.query(Employee).filter(Employee.id == 1).delete(),
        lambda s: s.execute(delete(Employee).where(Employee.id == 1)),
    ],
    ids=["query-update", "core-update", "raw-sql", "query-delete", "core-delete"],
)
def test_bulk_and_raw_writes_are_noticed(db, write):
    db.add(person(1))
    db.commit()
    before = version("employees")
    write(db)
    assert version("employees") == before, "must not change before the commit"
    db.commit()
    assert version("employees") != before


def test_rolled_back_write_changes_nothing(db):
    before = version("employees")
    db.add(person(1))
    db.flush()
    db.rollback()
    db.commit()
    assert version("employees") == before


def test_outer_write_survives_a_savepoint_rollback(db):
    """begin_nested() is used around optional steps; undoing one must not make the commit
    forget what the outer transaction wrote."""
    before = version("employees")
    db.add(person(1))
    db.flush()
    savepoint = db.begin_nested()
    db.add(DailySheet(id=1, name="P", client="C", project_type="Full", total_tasks=1,
                      estimated_time_per_task=1.0, start_date=date(2026, 1, 1)))
    db.flush()
    savepoint.rollback()
    db.commit()
    assert version("employees") != before


def test_savepoint_release_does_not_publish_early(db):
    before = version("employees")
    with db.begin_nested():
        db.add(person(1))
    assert version("employees") == before
    db.commit()
    assert version("employees") != before


def test_database_level_cascades_are_included(db):
    """Deleting an employee makes Postgres delete their notes; no ORM event says so."""
    import app.models.employee_note  # noqa: F401

    db.add(person(1))
    db.commit()
    before = version("employee_notes")
    db.execute(delete(Employee).where(Employee.id == 1))
    db.commit()
    assert version("employee_notes") != before


def test_refreshing_the_attendance_view_is_noticed():
    match = cache_sync._DML_TABLE.match("REFRESH MATERIALIZED VIEW CONCURRENTLY historical_checkins_matrix")
    assert match.group(1) == "historical_checkins_matrix"
    assert "historical_checkins_matrix" in cache_sync.known_tables()


# ── Cached responses ─────────────────────────────────────────────────────────
@pytest.fixture
def app_env(Local):
    calls = {"n": 0}
    router = APIRouter()

    @cached_get(router, "/names")
    def names(q: str = "", db: Session = Depends(get_db, scope="function"), user: User = Depends(get_current_user)):
        calls["n"] += 1
        rows = db.query(Employee.name).order_by(Employee.id).all()
        return {"caller": user.id, "role": user.role, "q": q, "names": [r[0] for r in rows]}

    def session():
        s = Local()
        try:
            yield s
        finally:
            s.close()

    caller = {"user": User(id=1, email="a@x.com", role="admin")}
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_current_user] = lambda: caller["user"]
    return TestClient(app), calls, caller


def test_response_is_cached_until_something_it_read_changes(app_env, db):
    client, calls, _ = app_env
    db.add(person(1, "Asha"))
    db.commit()
    assert client.get("/names").json()["names"] == ["Asha"]
    client.get("/names")
    assert calls["n"] == 1

    db.get(Employee, 1).name = "Asha K"
    db.commit()
    assert client.get("/names").json()["names"] == ["Asha K"]
    db.add(person(2, "Ravi"))
    db.commit()
    assert client.get("/names").json()["names"] == ["Asha K", "Ravi"]
    db.query(Employee).filter(Employee.id == 1).delete()
    db.commit()
    assert client.get("/names").json()["names"] == ["Ravi"]


def test_unrelated_write_keeps_the_entry(app_env, db):
    client, calls, _ = app_env
    client.get("/names")
    db.add(DailySheet(id=9, name="P", client="C", project_type="Full", total_tasks=1,
                      estimated_time_per_task=1.0, start_date=date(2026, 1, 1)))
    db.commit()
    client.get("/names")
    assert calls["n"] == 1


def test_callers_roles_and_parameters_never_share_an_entry(app_env):
    client, _, caller = app_env
    assert client.get("/names").json()["caller"] == 1
    caller["user"] = User(id=2, email="b@x.com", role="employee")
    assert client.get("/names").json() == {"caller": 2, "role": "employee", "q": "", "names": []}
    # HR viewing as a PM keeps the same id with another role.
    caller["user"] = User(id=2, email="b@x.com", role="pm")
    assert client.get("/names").json()["role"] == "pm"
    assert client.get("/names?q=x").json()["q"] == "x"


def test_commit_during_the_computation_is_not_hidden(Local):
    """Reader queries, writer commits, reader stores. The stored copy predates the commit
    and must never be served."""
    router = APIRouter()
    writer = Local()
    first = {"pending": True}

    @cached_get(router, "/n")
    def n(db: Session = Depends(get_db, scope="function")):
        count = db.query(Employee.id).count()
        if first.pop("pending", None):
            writer.add(person(1))
            writer.commit()
        return count

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: Local()
    client = TestClient(app)
    assert client.get("/n").json() == 0
    assert client.get("/n").json() == 1
    writer.close()


# ── L1 + L2 ──────────────────────────────────────────────────────────────────
def fetch(l1, value, **kw):
    return fetch_l1_l2_single_flight(
        cache_key="cache:t:1", l1_cache=l1, fetch_fn=lambda: value, tables=("employees",), **kw
    )


def test_l1_and_l2_go_stale_together(redis, db):
    one, two = InMemoryTTLCache(), InMemoryTTLCache()  # two processes, one Redis
    assert fetch(one, "old") == "old"
    assert fetch(two, "unused") == "old", "second process should hit Redis"
    db.add(person(1))
    db.commit()
    assert fetch(one, "new") == "new"
    assert fetch(two, "unused") == "new"


def test_another_process_notices_a_commit_within_the_refresh_window(redis, monkeypatch):
    monkeypatch.setattr(cache_sync, "VERSION_REFRESH_SECONDS", 0.05)
    before = version("employees")
    redis.set("tblver:employees", 10**15)  # what another process's INCR looks like from here
    time.sleep(0.06)
    assert version("employees") != before


def test_commit_while_redis_is_down_does_not_resurrect_old_entries(redis, db, monkeypatch):
    monkeypatch.setattr(cache_sync, "VERSION_REFRESH_SECONDS", 0)
    l1 = InMemoryTTLCache()
    assert fetch(l1, "old") == "old"
    redis.down = True
    db.add(person(1))
    db.commit()  # must not raise
    assert fetch(l1, "new") == "new"
    redis.down = False
    assert fetch(l1, "newer") != "old"
    assert fetch(InMemoryTTLCache(), "newer") != "old", "L2 must not hand out the old copy"


def test_cached_value_cannot_be_modified_by_a_caller(redis):
    l1 = InMemoryTTLCache()
    fetch(l1, {"rows": [1]})["rows"].append(2)
    assert fetch(l1, None) == {"rows": [1]}


def test_concurrent_misses_compute_once():
    l1, runs, results = InMemoryTTLCache(), [], []

    def compute():
        runs.append(1)
        time.sleep(0.05)
        return "value"

    def go():
        results.append(fetch_l1_l2_single_flight(
            cache_key="cache:stampede:1", l1_cache=l1, fetch_fn=compute, tables=("employees",)))

    threads = [threading.Thread(target=go) for _ in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results == ["value"] * 12
    assert len(runs) == 1


def test_revoked_allocation_stops_granting_scope_at_once(db):
    from app.services import project_scope

    db.add_all([
        person(1), person(2),
        DailySheet(id=5, name="P", client="C", project_type="Full", total_tasks=1,
                   estimated_time_per_task=1.0, start_date=date(2026, 1, 1), assigned_employee_ids=[1]),
        Allocation(id=7, employee_id=2, sub_project_id=5, total_daily_hours=8, is_active=True),
    ])
    db.commit()
    pm = User(id=1, email="e1@x.com", role="pm", employee_id=1)
    assert 5 in project_scope.get_authorized_project_ids(db, pm)
    db.get(DailySheet, 5).assigned_employee_ids = []
    db.commit()
    assert 5 not in (project_scope.get_authorized_project_ids(db, pm) or set())


# ── A write clears only what it can have changed ─────────────────────────────
def note(user_id, id=None):
    return Notification(id=id, user_id=user_id, title="t", message="m", type="info", is_read=False)


def mine(table, owner):
    return cache_sync.snapshot(cache_sync.owned(table, owner))


def test_saving_without_a_change_clears_nothing(db):
    emp = person(1)
    db.add(emp)
    db.commit()
    before = version("employees")
    emp.name = str(emp.name)
    emp.status = "active"
    db.commit()
    assert version("employees") == before


def test_in_place_json_edit_is_a_change(db):
    user = User(id=1, email="a@x.com", password_hash="x", name="A", role="employee", skills=["a"])
    db.add(user)
    db.commit()
    before = version("users")
    user.skills.append("b")
    flag_modified(user, "skills")
    db.commit()
    assert version("users") != before


@pytest.mark.parametrize("bulk", [True, False])
def test_logout_reaches_the_sign_in_cache_but_not_the_pages(db, bulk):
    db.add_all([User(id=i, email=f"u{i}@x.com", password_hash="x", name="U", role="employee") for i in (1, 2)])
    db.commit()
    pages, own, other = version("users"), mine("users", 1), mine("users", 2)
    if bulk:
        db.query(User).filter(User.id == 1).update(
            {User.token_version: User.token_version + 1}, synchronize_session=False
        )
    else:
        db.get(User, 1).token_version = 2
    db.commit()
    assert version("users") == pages
    assert mine("users", 1) != own
    assert mine("users", 2) == other
    # Anything visible still clears the pages.
    db.query(User).filter(User.id == 1).update({"token_version": 5, "role": "pm"})
    db.commit()
    assert version("users") != pages


def test_only_the_owner_of_a_row_is_affected(db):
    db.add_all([note(1, 1), note(2, 2)])
    db.commit()
    one, two = mine("notifications", 1), mine("notifications", 2)
    db.get(Notification, 1).is_read = True
    db.commit()
    assert mine("notifications", 1) != one and mine("notifications", 2) == two

    one = mine("notifications", 1)
    db.query(Notification).filter(Notification.user_id == 1, Notification.is_read == True).delete()  # noqa: E712
    db.commit()
    assert mine("notifications", 1) != one and mine("notifications", 2) == two

    # A row changing hands concerns both people.
    one = mine("notifications", 1)
    db.get(Notification, 2).user_id = 1
    db.commit()
    assert mine("notifications", 1) != one and mine("notifications", 2) != two


@pytest.mark.parametrize(
    "write",
    [
        lambda s: s.query(Notification).filter(Notification.id == 1).update({"is_read": True}),
        lambda s: s.query(Notification).filter(
            or_(Notification.user_id == 1, Notification.id > 0)).update({"is_read": True}),
        lambda s: s.query(Notification).filter(Notification.user_id != 1).delete(),
        lambda s: s.execute(text("UPDATE notifications SET is_read = 1 WHERE user_id = 1")),
        lambda s: s.execute(update(Notification), [{"id": 1, "is_read": True}]),
    ],
)
def test_a_write_of_unknown_extent_affects_every_owner(db, write):
    db.add_all([note(1, 1), note(2, 2)])
    db.commit()
    one, two = mine("notifications", 1), mine("notifications", 2)
    write(db)
    db.commit()
    assert mine("notifications", 1) != one and mine("notifications", 2) != two


def test_owner_scoped_response(app_env, db):
    router, runs = APIRouter(), []

    @cached_get(router, "/inbox/{person_id}", owners={"notifications": lambda args: args["person_id"]})
    def inbox(person_id: int, db: Session = Depends(get_db)):
        runs.append(person_id)
        return db.query(Notification.id).filter(Notification.user_id == person_id).count()

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app)
    assert [client.get(f"/inbox/{i}").json() for i in (1, 2, 1, 2)] == [0, 0, 0, 0]
    db.add(note(1))
    db.commit()
    assert [client.get(f"/inbox/{i}").json() for i in (1, 2)] == [1, 0]
    assert runs == [1, 2, 1]


def test_bump_made_during_a_push_is_not_forgotten(redis, monkeypatch):
    """Thread B marks a change while thread A is sending its own, and B's send then fails."""
    version("employees")
    build = redis.pipeline

    def pipeline(transaction=False):
        with cache_sync._lock:
            cache_sync._local_bumps["employees"] += 1
        return build()

    monkeypatch.setattr(redis, "pipeline", pipeline)
    cache_sync.bump("employees")
    assert cache_sync._local_bumps["employees"] == 1
    assert version("employees") != redis.data["tblver:employees"]


def test_versions_known_only_locally_are_never_shared(redis):
    """Two processes that both missed Redis must not produce the same key."""
    version("employees")
    redis.down = True
    cache_sync.bump("employees")
    assert version("employees").endswith(cache_sync._PROCESS)


def test_sign_in_cache_follows_the_users_row(redis, db, monkeypatch):
    monkeypatch.setattr(auth_service, "get_redis_client", lambda: redis)
    db.add(User(id=1, email="a@x.com", password_hash="x", name="A", role="pm", is_active=True))
    db.commit()
    auth_service.cache_authenticated_user(db.get(User, 1))
    assert auth_service._user_auth_cache.get(1).role == "pm"
    assert auth_service._get_user_from_redis(1).role == "pm"
    db.get(User, 1).role = "employee"
    db.commit()
    assert auth_service._user_auth_cache.get(1) is None
    assert auth_service._get_user_from_redis(1) is None


def test_my_projects_follows_own_check_ins_only(db):
    cache = project_cache.my_projects_cache
    today = date.today()
    row = DailyCheckIn(id=1, employee_id=1, checkin_date=today, work_mode="WFO", project_ids=[])
    db.add(row)
    db.commit()
    cache.set(1, "one")
    cache.set(2, "two")
    row.checked_out_at = datetime.now()  # the check-out endpoint used to leave this stale
    db.commit()
    assert cache.get(1) is None
    assert cache.get(2) == "two"


def test_attention_tab_notices_check_ins_and_reminders(db):
    pulse = checkin_pulse_service._pulse_l1_cache
    today = checkin_pulse_service._get_ist_today()
    key = f"{checkin_pulse_service.PULSE_REDIS_KEY_PREFIX}:attention:all:{today.isoformat()}"
    pulse.set(key, {"unaccounted": [1]})
    db.add(DailyCheckIn(id=1, employee_id=1, checkin_date=today, work_mode="WFO", project_ids=[]))
    db.commit()
    assert pulse.get(key) is None

    pulse.set(key, {"unaccounted": [2]})
    checkin_pulse_service.record_employee_nudged_today(2, today)
    assert pulse.get(key) is None
