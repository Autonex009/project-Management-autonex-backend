from datetime import date
import io

from fastapi.testclient import TestClient
import openpyxl
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.database import Base, get_db
from app.main import app
from app.models.employee import Employee
from app.models.payroll import PayrollRun
from app.models.project import DailySheet
from app.models.user import User
from app.models.weekly_compensation import WeeklyCompensationRecord
from app.services.auth_service import get_current_user


@pytest.fixture
def db_and_client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = TestingSessionLocal()

    admin_user = User(
        id=1,
        email="admin@autonex.test",
        name="Admin User",
        password_hash="x",
        role="admin",
        is_active=True,
    )
    db.add(admin_user)

    emp1 = Employee(
        id=10,
        name="Mohammad Khan",
        email="mohammad@autonex.test",
        employee_type="fulltime",
        designation="Annotator/ Reviewer",
    )
    emp2 = Employee(
        id=11,
        name="Devendra Kawade",
        email="devendra@autonex.test",
        employee_type="fulltime",
        designation="Team Lead",
    )
    proj1 = DailySheet(
        id=100,
        name="Walden_BOS",
        client="Walden",
        project_type="Annotation",
        total_tasks=100,
        estimated_time_per_task=1.0,
        start_date=date(2026, 12, 1),
    )
    proj2 = DailySheet(
        id=101,
        name="Walden_SF",
        client="Walden",
        project_type="Annotation",
        total_tasks=100,
        estimated_time_per_task=1.0,
        start_date=date(2026, 12, 1),
    )
    db.add_all([emp1, emp2, proj1, proj2])

    rec1 = WeeklyCompensationRecord(
        id=1,
        employee_id=10,
        project_id=100,
        work_date=date(2026, 12, 13),
        payroll_month="2026-12",
        week_number=50,
        is_weekend=True,
        portal_duration_seconds=7 * 3600 + 19 * 60,
        encord_duration_seconds=0,
        final_duration_seconds=26280,  # 7.3h
        hourly_rate=166.67,
        calculated_payout=1000.00,
        status="pending",
    )
    rec2 = WeeklyCompensationRecord(
        id=2,
        employee_id=11,
        project_id=101,
        work_date=date(2026, 12, 12),
        payroll_month="2026-12",
        week_number=50,
        is_weekend=True,
        portal_duration_seconds=None,
        encord_duration_seconds=3600,
        final_duration_seconds=3600,  # 1.0h
        hourly_rate=166.67,
        calculated_payout=166.67,
        edit_note="Verified via Encord",
        status="approved",
    )
    db.add_all([rec1, rec2])
    db.commit()

    def override_get_db():
        yield db

    def override_current_user():
        return admin_user

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_current_user

    try:
        with TestClient(app) as client:
            yield db, client
    finally:
        app.dependency_overrides.clear()
        db.close()
        Base.metadata.drop_all(bind=engine)


def test_export_weekly_compensation_excel_format(db_and_client):
    _, client = db_and_client
    resp = client.get("/api/weekly-compensation/export", params={"month": "2026-12"})
    assert resp.status_code == 200
    assert (
        resp.headers["content-type"]
        == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert "weekly_compensation_2026-12.xlsx" in resp.headers.get("content-disposition", "")

    wb = openpyxl.load_workbook(io.BytesIO(resp.content), data_only=True)
    ws = wb["Weekly Compensation"]

    rows = list(ws.iter_rows(values_only=True))
    assert rows[0] == (
        "Employee",
        "Designation",
        "Project",
        "Date & Day",
        "Check In – Out",
        "Encord Time",
        "Final Time",
        "Payout (INR)",
        "Audit Note",
        "Status",
    )
    # Ordered by work_date desc -> rec1 (Dec 13) then rec2 (Dec 12)
    assert rows[1] == (
        "Mohammad Khan",
        "Annotator/ Reviewer",
        "Walden_BOS",
        "Dec 13, Sun",
        "7h 19m",
        "—",
        "7.3h",
        1000.0,
        "—",
        "Pending",
    )
    assert rows[2] == (
        "Devendra Kawade",
        "Team Lead",
        "Walden_SF",
        "Dec 12, Sat",
        "Missed Out",
        "1h 00m",
        "1.0h",
        166.67,
        "Verified via Encord",
        "Approved",
    )


def test_export_weekly_compensation_respects_filters_and_payroll_lock(db_and_client):
    db, client = db_and_client
    db.add(PayrollRun(month="2026-12", status="finalized"))
    db.commit()

    resp = client.get(
        "/api/weekly-compensation/export",
        params={
            "month": "2026-12",
            "status": "approved",
            "project_id": 101,
            "start_date": "2026-12-12",
            "end_date": "2026-12-12",
            "search": "Devendra",
        },
    )
    assert resp.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(resp.content), data_only=True)
    ws = wb["Weekly Compensation"]
    rows = list(ws.iter_rows(values_only=True))

    assert len(rows) == 2
    assert rows[1][0] == "Devendra Kawade"
    assert rows[1][9] == "Payroll Locked"
