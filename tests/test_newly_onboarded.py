"""GET /api/onboarding/newly-onboarded lists only people who never worked on a project."""
from datetime import date, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import onboarding
from app.db.database import get_db
from app.models.allocation import Allocation
from app.models.daily_checkin import DailyCheckIn
from app.models.employee import Employee
from app.models.project import DailySheet
from app.models.user import User
from app.services.auth_service import get_current_user

TODAY = date.today()
LAST_MONTH = TODAY - timedelta(days=30)
YESTERDAY = TODAY - timedelta(days=2)
REAL, TRAINING = 1, 2
PEOPLE = ["Brand New", "Ended Project", "Removed From Project", "Only Trained", "Working Now"]


def project(project_id, name, project_type):
    return DailySheet(
        id=project_id, name=name, client="Client", project_type=project_type,
        total_tasks=1, estimated_time_per_task=1, start_date=LAST_MONTH,
    )


@pytest.fixture
def client(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for model in (User, Employee, DailySheet, Allocation, DailyCheckIn):
        model.__table__.create(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        db.add_all([project(REAL, "Walden", "Annotation"), project(TRAINING, "Week 1 Training", "Training")])
        for i, name in enumerate(PEOPLE, start=1):
            email = f"person{i}@example.com"
            db.add(Employee(id=i, name=name, email=email, designation="Annotator", employee_type="Full-time", status="active"))
            db.add(User(id=i, name=name, email=email, password_hash="x", role="employee", employee_id=i, is_active=True))
        db.add_all([
            Allocation(employee_id=2, sub_project_id=REAL, active_start_date=LAST_MONTH, active_end_date=YESTERDAY),
            DailyCheckIn(id=1, employee_id=3, checkin_date=YESTERDAY, work_mode="WFO", project_ids=[REAL]),
            Allocation(employee_id=4, sub_project_id=TRAINING, active_start_date=LAST_MONTH, active_end_date=YESTERDAY),
            DailyCheckIn(id=2, employee_id=4, checkin_date=YESTERDAY, work_mode="WFO", project_ids=[TRAINING]),
            Allocation(employee_id=5, sub_project_id=REAL, active_start_date=LAST_MONTH),
            DailyCheckIn(id=3, employee_id=1, checkin_date=YESTERDAY, work_mode="WFO", project_ids=[]),
        ])
        db.commit()

    # Progress and quiz numbers have their own tables; only who is listed matters here.
    monkeypatch.setattr(
        onboarding,
        "fetch_onboarding_reports_data",
        lambda db, candidates=None: [{"name": c.name, "employeeId": c.employee_id} for c in candidates],
    )

    def session():
        with Session() as db:
            yield db

    app = FastAPI()
    app.include_router(onboarding.router)
    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_current_user] = lambda: User(id=99, email="hr@example.com", role="hr")
    with TestClient(app) as test_client:
        yield test_client


def names(client, **params):
    res = client.get("/api/onboarding/newly-onboarded", params=params)
    assert res.status_code == 200
    return sorted(r["name"] for r in res.json())


def test_leaves_out_anyone_who_has_worked_on_a_project(client):
    assert names(client) == ["Brand New", "Only Trained"]


def test_include_idle_keeps_people_whose_project_ended(client):
    assert names(client, include_idle=True) == ["Brand New", "Ended Project", "Only Trained", "Removed From Project"]
