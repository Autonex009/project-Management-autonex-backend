import os
from cryptography.fernet import Fernet
os.environ["SALARY_KEY"] = Fernet.generate_key().decode()

import pytest
from datetime import date, datetime
from zoneinfo import ZoneInfo
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import database
from app.db.database import Base
from app.models.employee import Employee
from app.models.payroll import Salary, PayrollRun, PayrollBonus
from app.models.perf_eval import PerfEvaluation
from app.models.user import User
from app.services.salary_crypto import encrypt_salary
from app.api.perf_evals import router as perf_evals_router
from app.api.payroll import router as payroll_router
from app.services.auth_service import get_current_user
from app.constants.perf_params import PERF_PARAM_NAMES, LEGACY_PERF_PARAM_NAMES

# Register all models for metadata creation
import app.models.employee         # noqa: F401
import app.models.guideline        # noqa: F401
import app.models.leave            # noqa: F401
import app.models.notification     # noqa: F401
import app.models.parent_project   # noqa: F401
import app.models.payroll          # noqa: F401
import app.models.perf_eval        # noqa: F401
import app.models.project          # noqa: F401
import app.models.referral         # noqa: F401
import app.models.side_project     # noqa: F401
import app.models.signup_request   # noqa: F401
import app.models.skill            # noqa: F401
import app.models.sub_project      # noqa: F401
import app.models.user             # noqa: F401
import app.models.wfh              # noqa: F401


@pytest.fixture()
def client_and_db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(perf_evals_router)
    app.include_router(payroll_router)

    current_user_state = {"user": None}

    def override_get_current_user():
        return current_user_state["user"]

    app.dependency_overrides[database.get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user
    db = TestingSessionLocal()
    yield TestClient(app), db, current_user_state
    db.close()
    Base.metadata.drop_all(bind=engine)


def test_submission_window_before_20th_rejected(client_and_db):
    client, db, auth_state = client_and_db
    emp = Employee(id=1, name="Alice", email="alice@x.com", employee_type="Full-time", status="active")
    user = User(id=1, email="alice@x.com", password_hash="hash", name="Alice", role="employee", employee_id=1, is_active=True)
    auth_state["user"] = user
    db.add_all([emp, user])
    db.commit()

    # Mock IST date to 19th September 2026
    fake_now = datetime(2026, 9, 19, 14, 30, tzinfo=ZoneInfo("Asia/Kolkata"))
    with patch("app.api.perf_evals.datetime") as mock_dt:
        mock_dt.now.return_value = fake_now
        payload = {
            "project_id": 1,
            "employee_id": 1,
            "period": "2026-09",
            "parameter_values": [{"name": p, "employee_rating": 4} for p in PERF_PARAM_NAMES],
            "overall_comment": "Monthly review"
        }
        resp = client.post("/api/perf-evals", json=payload)
        assert resp.status_code == 403
        assert "between the 20th and 24th" in resp.json()["detail"]


def test_submission_window_after_24th_rejected(client_and_db):
    client, db, auth_state = client_and_db
    emp = Employee(id=1, name="Alice", email="alice@x.com", employee_type="Full-time", status="active")
    user = User(id=1, email="alice@x.com", password_hash="hash", name="Alice", role="employee", employee_id=1, is_active=True)
    auth_state["user"] = user
    db.add_all([emp, user])
    db.commit()

    # Mock IST date to 25th September 2026
    fake_now = datetime(2026, 9, 25, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    with patch("app.api.perf_evals.datetime") as mock_dt:
        mock_dt.now.return_value = fake_now
        payload = {
            "project_id": 1,
            "employee_id": 1,
            "period": "2026-09",
            "parameter_values": [{"name": p, "employee_rating": 4} for p in PERF_PARAM_NAMES],
            "overall_comment": "Late submission"
        }
        resp = client.post("/api/perf-evals", json=payload)
        assert resp.status_code == 403
        assert "between the 20th and 24th" in resp.json()["detail"]


def test_submission_window_between_20th_and_24th_accepted(client_and_db):
    client, db, auth_state = client_and_db
    emp = Employee(id=1, name="Alice", email="alice@x.com", employee_type="Full-time", status="active")
    user = User(id=1, email="alice@x.com", password_hash="hash", name="Alice", role="employee", employee_id=1, is_active=True)
    auth_state["user"] = user
    db.add_all([emp, user])
    db.commit()

    # Mock IST date to 23rd September 2026
    fake_now = datetime(2026, 9, 23, 11, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    with patch("app.api.perf_evals.datetime") as mock_dt:
        mock_dt.now.return_value = fake_now
        payload = {
            "project_id": 1,
            "employee_id": 1,
            "period": "2026-09",
            "parameter_values": [{"name": p, "employee_rating": 4} for p in PERF_PARAM_NAMES],
            "overall_comment": "On-time review"
        }
        resp = client.post("/api/perf-evals", json=payload)
        assert resp.status_code == 201
        data = resp.json()
        assert data["status"] == "submitted"
        assert data["period"] == "2026-09"

        # Duplicate submission in the same period is rejected (409)
        resp_dup = client.post("/api/perf-evals", json=payload)
        assert resp_dup.status_code == 409


def test_payroll_bonus_eligibility_tied_to_self_evaluation(client_and_db):
    client, db, auth_state = client_and_db
    admin_user = User(id=99, email="admin@x.com", password_hash="hash", name="Admin", role="admin", is_active=True)
    auth_state["user"] = admin_user
    db.add(admin_user)

    # Two employees with monthly bonus limit in salary
    emp1 = Employee(id=1, name="Bob Submitter", email="bob@x.com", employee_type="Full-time", status="active")
    emp2 = Employee(id=2, name="Charlie Missing", email="charlie@x.com", employee_type="Full-time", status="active")
    db.add_all([emp1, emp2])

    sal1 = Salary(id=1, full_name="Bob Submitter", status="active",
                  base_pay_monthly=encrypt_salary(50000.0), opt_bonus_monthly=encrypt_salary(5000.0))
    sal2 = Salary(id=2, full_name="Charlie Missing", status="active",
                  base_pay_monthly=encrypt_salary(50000.0), opt_bonus_monthly=encrypt_salary(5000.0))
    db.add_all([sal1, sal2])

    # Only Bob submitted self-evaluation for 2026-09
    eval_bob = PerfEvaluation(
        project_id=1,
        employee_id=1,
        period="2026-09",
        parameter_values=[],
        status="submitted",
        submitted_by=1,
    )
    db.add(eval_bob)
    db.commit()

    # Preview payroll for 2026-09
    resp = client.get("/api/payroll/preview", params={"month": "2026-09"})
    assert resp.status_code == 200
    rows = {r["employee_id"]: r for r in resp.json()["employees"]}

    # Bob submitted -> bonus eligible
    assert rows[1]["bonus_eligible"] is True
    assert rows[1]["bonus_limit"] == 5000.0
    assert rows[1]["bonus_ineligible_reason"] is None

    # Charlie missed -> bonus ineligible
    assert rows[2]["bonus_eligible"] is False
    assert rows[2]["bonus"] == 0.0
    assert "Self-evaluation not completed" in rows[2]["bonus_ineligible_reason"]

    # Saving payroll ignores bonus for ineligible employee
    save_payload = {
        "month": "2026-09",
        "status": "draft",
        "adjustments": [],
        "bonuses": [
            {"employee_id": 1, "amount": 4000.0},
            {"employee_id": 2, "amount": 4000.0},  # should be skipped because Charlie is ineligible
        ],
        "additional_payments": []
    }
    save_resp = client.post("/api/payroll/save", json=save_payload)
    assert save_resp.status_code == 200

    saved_run = db.query(PayrollRun).filter(PayrollRun.month == "2026-09").first()
    assert saved_run is not None
    saved_bonuses = db.query(PayrollBonus).filter(PayrollBonus.payroll_run_id == saved_run.id).all()
    # Only Bob's bonus is persisted
    assert len(saved_bonuses) == 1
    assert saved_bonuses[0].employee_id == 1
    assert saved_bonuses[0].amount == 4000.0


@pytest.mark.parametrize(
    "designation,role,uses_legacy",
    [
        ("HR", "hr", True),
        ("Developer", "employee", True),
        ("Software Developer", "employee", True),
        ("Project Manager", "pm", True),
        ("Program Manager", "pm", True),
        ("Team Lead", "team_lead", False),
        ("Annotator/ Reviewer", "employee", False),
        ("Quality Analyst", "employee", False),
    ],
)
def test_self_eval_form_by_designation(client_and_db, designation, role, uses_legacy):
    client, db, auth_state = client_and_db
    emp = Employee(
        id=10,
        name="Test User",
        email="testuser@x.com",
        employee_type="Full-time",
        designation=designation,
        status="active",
    )
    user = User(
        id=10,
        email="testuser@x.com",
        password_hash="hash",
        name="Test User",
        role=role,
        employee_id=10,
        is_active=True,
    )
    auth_state["user"] = user
    db.add_all([emp, user])
    db.commit()

    expected_params = LEGACY_PERF_PARAM_NAMES if uses_legacy else PERF_PARAM_NAMES
    wrong_params = PERF_PARAM_NAMES if uses_legacy else LEGACY_PERF_PARAM_NAMES

    fake_now = datetime(2026, 9, 22, 11, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    with patch("app.api.perf_evals.datetime") as mock_dt:
        mock_dt.now.return_value = fake_now

        wrong_resp = client.post(
            "/api/perf-evals",
            json={
                "project_id": 0 if role in ("hr", "pm") else 1,
                "employee_id": 10,
                "period": "2026-09",
                "parameter_values": [{"name": p, "employee_rating": 4} for p in wrong_params],
                "overall_comment": "Wrong form test",
            },
        )
        assert wrong_resp.status_code == 400

        ok_resp = client.post(
            "/api/perf-evals",
            json={
                "project_id": 0 if role in ("hr", "pm") else 1,
                "employee_id": 10,
                "period": "2026-09",
                "parameter_values": [
                    {"name": p, "employee_rating": 5 if idx == 0 else 4}
                    for idx, p in enumerate(expected_params)
                ],
                "overall_comment": "Expected form test",
            },
        )
        assert ok_resp.status_code == 201
        data = ok_resp.json()
        assert [p["name"] for p in data["parameter_values"]] == expected_params
        if uses_legacy:
            # Arithmetic mean of [5, 4, 4, 4, 4] = 4.2
            assert data["employee_overall_rating"] == 4.2
        else:
            # Weighted sum: 5*0.25 + 4*0.75 = 4.25
            assert data["employee_overall_rating"] == 4.25


def test_review_eval_rejects_mismatched_parameter_set(client_and_db):
    client, db, auth_state = client_and_db
    admin_user = User(id=99, email="admin@x.com", password_hash="hash", name="Admin", role="admin", is_active=True)
    dev_emp = Employee(
        id=20,
        name="Dev User",
        email="dev@x.com",
        employee_type="Full-time",
        designation="Developer",
        status="active",
    )
    eval_row = PerfEvaluation(
        id=50,
        project_id=1,
        employee_id=20,
        period="2026-09",
        parameter_values=[
            {"name": p, "employee_rating": 4, "pm_rating": None, "approved": None, "feedback": None}
            for p in LEGACY_PERF_PARAM_NAMES
        ],
        employee_overall_rating=4.0,
        status="submitted",
        submitted_by=20,
    )
    auth_state["user"] = admin_user
    db.add_all([admin_user, dev_emp, eval_row])
    db.commit()

    # Sending 7-parameter review ratings for a 5-parameter submission must fail with 400
    # and must NOT mutate overall_rating or status.
    wrong_review_resp = client.patch(
        "/api/perf-evals/50/review",
        json={
            "parameter_values": [
                {"name": p, "pm_rating": 5, "approved": True} for p in PERF_PARAM_NAMES
            ],
            "bonus_suggested": False,
        },
    )
    assert wrong_review_resp.status_code == 400

    db.refresh(eval_row)
    assert eval_row.status == "submitted"
    assert eval_row.overall_rating is None

    # Matching 5-parameter review succeeds and computes arithmetic mean
    ok_review_resp = client.patch(
        "/api/perf-evals/50/review",
        json={
            "parameter_values": [
                {"name": p, "pm_rating": 5 if idx == 0 else 4, "approved": True}
                for idx, p in enumerate(LEGACY_PERF_PARAM_NAMES)
            ],
            "bonus_suggested": False,
        },
    )
    assert ok_review_resp.status_code == 200
    assert ok_review_resp.json()["overall_rating"] == 4.2


def test_admin_filing_without_designation_uses_target_user_role(client_and_db):
    client, db, auth_state = client_and_db
    admin_user = User(id=99, email="admin@x.com", password_hash="hash", name="Admin", role="admin", is_active=True)
    pm_emp = Employee(
        id=30,
        name="PM No Desig",
        email="pmnodesig@x.com",
        employee_type="Full-time",
        designation=None,
        status="active",
    )
    pm_user = User(
        id=30,
        email="pmnodesig@x.com",
        password_hash="hash",
        name="PM No Desig",
        role="pm",
        employee_id=30,
        is_active=True,
    )
    auth_state["user"] = admin_user
    db.add_all([admin_user, pm_emp, pm_user])
    db.commit()
    # Employee.designation has Column(default="Annotator"), so clear it explicitly to simulate NULL designation
    db.query(Employee).filter(Employee.id == 30).update({"designation": None})
    db.commit()

    # Admin filing 7-param for a designation-less PM user should be rejected (400)
    resp_wrong = client.post(
        "/api/perf-evals",
        json={
            "project_id": 0,
            "employee_id": 30,
            "period": "2026-09",
            "parameter_values": [{"name": p, "employee_rating": 4} for p in PERF_PARAM_NAMES],
        },
    )
    assert resp_wrong.status_code == 400

    resp_ok = client.post(
        "/api/perf-evals",
        json={
            "project_id": 0,
            "employee_id": 30,
            "period": "2026-09",
            "parameter_values": [{"name": p, "employee_rating": 4} for p in LEGACY_PERF_PARAM_NAMES],
        },
    )
    assert resp_ok.status_code == 201


def test_uses_legacy_self_eval_parity_with_frontend():
    import json
    import subprocess
    from pathlib import Path
    from app.constants.designations import uses_legacy_self_eval

    cases = [
        ("HR", "hr"),
        ("Human Resources", "hr"),
        ("Developer", "employee"),
        ("Software Developer", "employee"),
        ("Project Manager", "pm"),
        ("Program Manager", "pm"),
        ("PM", "pm"),
        ("Team Lead", "team_lead"),
        ("Annotator/ Reviewer", "employee"),
        ("Quality Analyst", "employee"),
        ("Reviewer", "employee"),
        (None, "pm"),
        (None, "hr"),
        (None, "team_lead"),
        (None, "employee"),
    ]
    role_access_js = Path(r"C:\Users\Kisan\Desktop\Projects\frontend\src\utils\roleAccess.js")
    if role_access_js.exists():
        js_script = (
            f"import({json.dumps(role_access_js.as_uri())}).then(({{ usesLegacySelfEval }}) => {{"
            f"const cases = {json.dumps(cases)};"
            "console.log(JSON.stringify(cases.map(([d, r]) => usesLegacySelfEval({ designation: d, role: r }))));"
            "});"
        )
        proc = subprocess.run(["node", "-e", js_script], capture_output=True, text=True, check=True)
        js_results = json.loads(proc.stdout.strip())
        py_results = [uses_legacy_self_eval(d, r) for d, r in cases]
        assert py_results == js_results
