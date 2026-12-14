from datetime import date, datetime, timezone
import io

from fastapi.testclient import TestClient
import openpyxl
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.database import Base, get_db
from app.main import app
from app.models.allocation import Allocation
from app.models.daily_checkin import DailyCheckIn
from app.models.employee import Employee
from app.models.perf_eval import PerfEvaluation
from app.models.project import DailySheet
from app.models.user import User
from app.services.auth_service import get_current_user
from app.utils.business_time import today_ist


@pytest.fixture
def export_client():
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

    pm_emp = Employee(
        id=1,
        name="Chirag Rao",
        email="chirag@autonex.test",
        employee_type="Full-time",
        designation="Program Manager",
        work_model="WFO",
        status="active",
    )
    emp1 = Employee(
        id=10,
        name="Mohammad Khan",
        email="mohammad@autonex.test",
        employee_type="Full-time",
        designation="Annotator/ Reviewer",
        work_model="WFO",
        date_of_joining=date(2026, 5, 1),
        status="active",
    )
    emp2 = Employee(
        id=11,
        name="Nandini Tiwari",
        email="nandini@autonex.test",
        employee_type="Intern",
        designation="Annotator/ Reviewer",
        work_model="WFH",
        date_of_joining=date(2026, 9, 10),
        status="active",
    )
    db.add_all([pm_emp, emp1, emp2])

    proj1 = DailySheet(
        id=100,
        name="Walden_BOS",
        client="Walden",
        project_type="Annotation",
        project_status="active",
        priority="P0",
        sentiment="GOOD",
        total_tasks=500,
        estimated_time_per_task=1.0,
        start_date=date(2026, 12, 1),
        assigned_employee_ids=[1],
        required_manpower=5,
        allocated_employees=1,
        autonex_annotators=4,
        autonex_reviewers=1,
    )
    proj2 = DailySheet(
        id=101,
        name="Internal_Tool",
        client="Autonex",
        project_type="Development",
        project_types={"Development": "Web"},
        project_status="completed",
        priority="P2",
        total_tasks=100,
        estimated_time_per_task=1.0,
        start_date=date(2026, 10, 1),
        assigned_employee_ids=[1],
    )
    db.add_all([proj1, proj2])

    alloc1 = Allocation(
        id=1,
        employee_id=10,
        sub_project_id=100,
        total_daily_hours=8.0,
        is_active=True,
    )
    db.add(alloc1)

    today = today_ist()
    chk1 = DailyCheckIn(
        id=1,
        employee_id=10,
        checkin_date=today,
        work_mode="WFO",
        project_ids=[100],
        mood="great",
        office_floor="15",
        checked_in_at=datetime(today.year, today.month, today.day, 4, 0, tzinfo=timezone.utc),
    )
    db.add(chk1)

    eval1 = PerfEvaluation(
        id=1,
        project_id=100,
        employee_id=10,
        period="2026-12",
        parameter_values={"Quality": {"rating": 4}},
        overall_comment="Consistent quality",
        employee_overall_rating=4.0,
        overall_rating=4.5,
        bonus_suggested=True,
        bonus_note="Top performer",
        status="reviewed",
    )
    eval2 = PerfEvaluation(
        id=2,
        project_id=100,
        employee_id=11,
        period="2026-12",
        parameter_values={"Quality": {"rating": 3}},
        overall_comment="Needs speed",
        employee_overall_rating=3.0,
        status="submitted",
    )
    db.add_all([eval1, eval2])
    db.commit()

    def override_get_db():
        yield db

    def override_current_user():
        return admin_user

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_current_user

    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()
        db.close()
        Base.metadata.drop_all(bind=engine)


def _read_xlsx(resp):
    assert resp.status_code == 200
    assert (
        resp.headers["content-type"]
        == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    wb = openpyxl.load_workbook(io.BytesIO(resp.content), data_only=True)
    return list(wb.active.iter_rows(values_only=True))


def test_employees_export_with_filters(export_client):
    rows = _read_xlsx(
        export_client.get(
            "/api/employees/export",
            params={"col_type": "Intern", "col_work_model": "WFH"},
        )
    )
    assert rows[0][0] == "Employee"
    assert len(rows) == 2
    assert rows[1][0] == "Nandini Tiwari"
    assert rows[1][3] == "Intern"
    assert rows[1][5] == "WFH"
    assert rows[1][8] == "Idle"


def test_projects_export_with_filters(export_client):
    rows = _read_xlsx(
        export_client.get(
            "/api/sub-projects/export",
            params={"project_view": "active", "priority": "P0"},
        )
    )
    assert rows[0][:5] == ("Project Name", "Organization", "Priority", "Status", "Sentiment")
    assert len(rows) == 2
    assert rows[1][0] == "Walden_BOS"
    assert rows[1][1] == "Walden"
    assert rows[1][2] == "P0"
    assert rows[1][3] == "In Progress"
    assert rows[1][4] == "Good"
    assert rows[1][5] == "Chirag Rao"


def test_checkins_admin_export_with_filters(export_client):
    rows = _read_xlsx(
        export_client.get(
            "/api/checkins/admin/export",
            params={"status": "checked_in", "office_floor": "15"},
        )
    )
    assert rows[0] == (
        "Employee",
        "Designation",
        "Projects",
        "Status",
        "Mode",
        "Sentiment",
        "Floor",
        "Checked in",
        "Confirmed by PM",
    )
    assert len(rows) == 2
    assert rows[1][0] == "Mohammad Khan"
    assert rows[1][2] == "Walden_BOS"
    assert rows[1][3] == "Checked in"
    assert rows[1][4] == "WFO"
    assert rows[1][5] == "Great"
    assert rows[1][6] == "15"


def test_perf_evals_export_with_filters(export_client):
    rows = _read_xlsx(
        export_client.get(
            "/api/perf-evals/export",
            params={"period": "2026-12", "status": "reviewed"},
        )
    )
    assert rows[0] == (
        "Employee",
        "Project",
        "Period",
        "Program Manager",
        "Submitted",
        "Status",
        "Bonus Suggested",
        "Rating",
        "Comment",
    )
    assert len(rows) == 2
    assert rows[1][0] == "Mohammad Khan"
    assert rows[1][1] == "Walden_BOS"
    assert rows[1][2] == "December 2026"
    assert rows[1][3] == "Chirag Rao"
    assert rows[1][5] == "Reviewed"
    assert rows[1][6] == "Yes"
    assert rows[1][7] == 4.5


def test_export_db_guard_closes_db_before_excel_build_and_coalesces_concurrent_requests():
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import MagicMock
    from app.utils.excel_export import build_excel_bytes, export_db_guard, run_single_flight_export

    call_count = 0
    db_closed_before_build = False

    def make_export():
        nonlocal call_count, db_closed_before_build
        mock_db = MagicMock()
        with export_db_guard(mock_db):
            call_count += 1
            rows = [["Alice", 100.0]]
        db_closed_before_build = mock_db.close.called
        content = build_excel_bytes("Test", ["Name", "Amount"], rows, number_formats={2: "₹#,##0.##"})
        return content, "test.xlsx"

    # Run 8 simultaneous identical exports — single-flight coalesces them into 1 execution
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [
            pool.submit(run_single_flight_export, ("test_flight", "all"), make_export)
            for _ in range(8)
        ]
        responses = [f.result() for f in futures]

    assert db_closed_before_build is True
    assert call_count == 1
    assert all(r.status_code == 200 for r in responses)
    assert len({r.body for r in responses}) == 1
