"""GET /api/checkins/my-month returns only the caller's own days, for one month."""
from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import checkins
from app.db.database import get_db
from app.models.daily_checkin import DailyCheckIn
from app.models.user import User
from app.services.auth_service import get_current_user

ROWS = [
    (1, 7, date(2026, 12, 1), "WFO"),
    (2, 7, date(2026, 12, 31), "WFH"),
    (3, 7, date(2026, 11, 30), "WFO"),
    (4, 7, date(2027, 1, 1), "WFO"),
    (5, 8, date(2026, 12, 2), "WFO"),
]


@pytest.fixture
def client():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    DailyCheckIn.__table__.create(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        db.add_all(DailyCheckIn(id=i, employee_id=e, checkin_date=d, work_mode=m) for i, e, d, m in ROWS)
        db.commit()

    def session():
        with Session() as db:
            yield db

    app = FastAPI()
    app.include_router(checkins.router)
    app.dependency_overrides[get_db] = session
    with TestClient(app) as test_client:
        test_client.app = app
        yield test_client


def sign_in(client, employee_id):
    user = User(id=70 + (employee_id or 0), email="t@example.com", role="employee", employee_id=employee_id)
    client.app.dependency_overrides[get_current_user] = lambda: user


def get(client, month):
    return client.get("/api/checkins/my-month", params={"month_year": month})


def test_returns_only_own_days_of_that_month(client):
    sign_in(client, 7)
    res = get(client, "2026-12")
    assert res.status_code == 200
    assert res.json() == {
        "month_year": "2026-12",
        "days": [
            {"date": "2026-12-01", "work_mode": "WFO"},
            {"date": "2026-12-31", "work_mode": "WFH"},
        ],
    }


def test_another_person_never_gets_a_cached_copy(client):
    sign_in(client, 7)
    get(client, "2026-12")
    sign_in(client, 8)
    assert [d["date"] for d in get(client, "2026-12").json()["days"]] == ["2026-12-02"]


def test_month_without_checkins_is_empty(client):
    sign_in(client, 7)
    assert get(client, "2026-02").json()["days"] == []


@pytest.mark.parametrize("month", ["2026-13", "december", "", "2026-12-01"])
def test_bad_month_is_refused(client, month):
    sign_in(client, 7)
    assert get(client, month).status_code == 400


def test_account_without_employee_record_is_refused(client):
    sign_in(client, None)
    assert get(client, "2026-12").status_code == 400
