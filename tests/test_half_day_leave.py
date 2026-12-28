import os
os.environ.pop("SLACK_BOT_TOKEN", None)
os.environ.pop("RAZORPAY_API_ID", None)
os.environ.pop("RAZORPAY_API_KEY", None)

from cryptography.fernet import Fernet
os.environ["SALARY_KEY"] = Fernet.generate_key().decode()

import sys
from datetime import date, datetime, timezone, timedelta
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import app.db.database as database
from app.db.database import Base

import app.models.allocation       # noqa: F401
import app.models.employee         # noqa: F401
import app.models.guideline        # noqa: F401
import app.models.leave            # noqa: F401
import app.models.notification     # noqa: F401
import app.models.parent_project   # noqa: F401
import app.models.payroll          # noqa: F401
import app.models.project          # noqa: F401
import app.models.referral         # noqa: F401
import app.models.side_project     # noqa: F401
import app.models.signup_request   # noqa: F401
import app.models.skill            # noqa: F401
import app.models.sub_project      # noqa: F401
import app.models.user             # noqa: F401
import app.models.wfh              # noqa: F401

from app.models.employee import Employee
from app.models.leave import Leave
from app.models.user import User
from app.api.leaves import router as leave_router
from app.api.payroll import router as payroll_router
from app.services.salary_crypto import encrypt_salary
from app.api.wfh import router as wfh_router

@pytest.fixture()
def client_and_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(leave_router)
    app.include_router(payroll_router)
    app.include_router(wfh_router)
    from app.services.auth_service import get_current_user
    def override_get_current_user():
        return User(id=1, email="admin@x.com", name="Admin Boss", role="admin", is_active=True)

    app.dependency_overrides[database.get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user

    import app.db.database as database_module
    original_session_local = database_module.SessionLocal
    database_module.SessionLocal = TestingSessionLocal

    db = TestingSessionLocal()
    try:
        yield TestClient(app), db
    finally:
        database_module.SessionLocal = original_session_local
        db.close()
        Base.metadata.drop_all(bind=engine)


def _seed_employee(db):
    emp = Employee(name="Karan Dev", email="karan@x.com", status="active",
                   employee_type="employee", base_salary_enc=encrypt_salary(30000.0),
                   razorpay_email="karan@x.com", date_of_joining=date(2026, 1, 1))
    db.add(emp)
    db.commit()
    db.refresh(emp)
    
    from app.models.payroll import Salary
    db.add(Salary(
        id=1,
        full_name="Karan Dev",
        status="active",
        base_pay_monthly=encrypt_salary(30000.0),
        opt_bonus_monthly=encrypt_salary(0.0)
    ))
    db.commit()
    
    # Create admin user to approve leaves and access payroll
    admin = User(email="admin@x.com", password_hash="x", name="Admin Boss", role="admin", is_active=True)
    db.add(admin)
    db.commit()
    db.refresh(admin)
    
    return emp, admin


def test_create_half_day_leave_validation_errors(client_and_db):
    client, db = client_and_db
    emp, admin = _seed_employee(db)

    # Error: start_date != end_date for a half-day leave
    payload = {
        "employee_id": emp.id,
        "leave_type": "paid",
        "start_date": "2026-06-22",
        "end_date": "2026-06-23",
        "is_half_day": True,
        "half_day_slot": "first_half",
        "reason": "Doctor visit"
    }
    resp = client.post("/api/leaves", json=payload)
    assert resp.status_code == 422
    assert "end_date must be equal to start_date for half-day leaves" in resp.text

    # Error: missing slot for half-day
    payload["end_date"] = "2026-06-22"
    payload["half_day_slot"] = None
    resp = client.post("/api/leaves", json=payload)
    assert resp.status_code == 422
    assert "half_day_slot must be 'first_half' or 'second_half' when is_half_day is True" in resp.text

    # Error: invalid slot value
    payload["half_day_slot"] = "evening_half"
    resp = client.post("/api/leaves", json=payload)
    assert resp.status_code == 422

def test_first_half_leave_timing_rules(client_and_db):
    client, db = client_and_db
    emp, admin = _seed_employee(db)

    # Normal employee (non-privileged)
    employee_user = User(
        id=99,
        email=emp.email,
        name=emp.name,
        role="employee",
        employee_id=emp.id,
        is_active=True,
        password_hash="x",
    )
    db.add(employee_user)
    db.commit()

    from app.services.auth_service import get_current_user
    original_override = client.app.dependency_overrides.get(get_current_user)

    def override_as_employee():
        return employee_user

    client.app.dependency_overrides[get_current_user] = override_as_employee

    try:
        ist_tz = timezone(timedelta(hours=5, minutes=30))
        mocked_dt = datetime(2026, 6, 16, 10, 0, tzinfo=ist_tz)
        mocked_today = mocked_dt.date()   # 2026-06-16

        with patch("app.api.leaves.get_current_ist_datetime", return_value=mocked_dt), \
             patch("app.api.leaves.today_ist", return_value=mocked_today):

            # 1. Tomorrow first_half → SUCCEED
            payload = {
                "employee_id": emp.id,
                "leave_type": "first_half",
                "start_date": "2026-06-17",
                "end_date": "2026-06-17",
                "reason": "Appointment"
            }
            resp = client.post("/api/leaves", json=payload)
            assert resp.status_code == 201

            # 2. Today first_half → FAIL (must be 1 day in advance)
            payload = {
                "employee_id": emp.id,
                "leave_type": "first_half",
                "start_date": "2026-06-16",
                "end_date": "2026-06-16",
                "reason": "Appointment"
            }
            resp = client.post("/api/leaves", json=payload)
            assert resp.status_code == 400
            assert "First-half leaves must be applied at least one day in advance" in resp.json()["detail"]
    finally:
        if original_override is not None:
            client.app.dependency_overrides[get_current_user] = original_override
        else:
            client.app.dependency_overrides.pop(get_current_user, None)


def test_second_half_leave_timing_rules(client_and_db):
    client, db = client_and_db
    emp, admin = _seed_employee(db)

    employee_user = User(
        id=99,
        email=emp.email,
        name=emp.name,
        role="employee",
        employee_id=emp.id,
        is_active=True,
        password_hash="x",
    )
    db.add(employee_user)
    db.commit()

    from app.services.auth_service import get_current_user
    original_override = client.app.dependency_overrides.get(get_current_user)

    def override_as_employee():
        return employee_user

    client.app.dependency_overrides[get_current_user] = override_as_employee

    try:
        ist_tz = timezone(timedelta(hours=5, minutes=30))

        # Case 1: before 14:00 → SUCCEED
        mocked_dt_before = datetime(2026, 6, 16, 13, 59, tzinfo=ist_tz)
        mocked_today = mocked_dt_before.date()

        with patch("app.api.leaves.get_current_ist_datetime", return_value=mocked_dt_before), \
             patch("app.api.leaves.today_ist", return_value=mocked_today):
            payload = {
                "employee_id": emp.id,
                "leave_type": "second_half",
                "start_date": "2026-06-16",
                "end_date": "2026-06-16",
                "reason": "Personal work"
            }
            resp = client.post("/api/leaves", json=payload)
            assert resp.status_code == 201

        # Clear so the second request is not blocked by overlap
        db.query(Leave).delete()
        db.commit()

        # Case 2: after 14:00 → FAIL
        mocked_dt_after = datetime(2026, 6, 16, 14, 1, tzinfo=ist_tz)

        with patch("app.api.leaves.get_current_ist_datetime", return_value=mocked_dt_after), \
             patch("app.api.leaves.today_ist", return_value=mocked_today):
            payload = {
                "employee_id": emp.id,
                "leave_type": "second_half",
                "start_date": "2026-06-16",
                "end_date": "2026-06-16",
                "reason": "Personal work"
            }
            resp = client.post("/api/leaves", json=payload)
            assert resp.status_code == 400
            assert "Second-half leaves must be applied before 2:00 PM on the same day" in resp.json()["detail"]
    finally:
        if original_override is not None:
            client.app.dependency_overrides[get_current_user] = original_override
        else:
            client.app.dependency_overrides.pop(get_current_user, None)


def test_leave_overlaps_logic(client_and_db):
    client, db = client_and_db
    emp, admin = _seed_employee(db)

    ist_tz = timezone(timedelta(hours=5, minutes=30))
    mocked_dt = datetime(2026, 6, 16, 10, 0, tzinfo=ist_tz)
    with patch("app.api.leaves.get_current_ist_datetime", return_value=mocked_dt):
        # Seed an approved half-day leave on 2026-06-22 (Monday)
        db.add(Leave(employee_id=emp.id, leave_type="first_half",
                     start_date=date(2026, 6, 22), end_date=date(2026, 6, 22),
                     status="approved", is_half_day=True, half_day_slot="first_half"))
        db.commit()

        # Reject trying to apply for another half-day leave on same date
        payload = {
            "employee_id": emp.id,
            "leave_type": "second_half",
            "start_date": "2026-06-22",
            "end_date": "2026-06-22",
            "reason": "Overlap test"
        }
        resp = client.post("/api/leaves", json=payload)
        assert resp.status_code == 409
        assert "A leave already exists for this period" in resp.json()["detail"]

        # Reject trying to apply for a full-day leave overlapping same date
        payload = {
            "employee_id": emp.id,
            "leave_type": "paid",
            "start_date": "2026-06-19",
            "end_date": "2026-06-23",
            "is_half_day": False,
            "reason": "Overlap test full"
        }
        resp = client.post("/api/leaves", json=payload)
        assert resp.status_code == 409


def test_payroll_preview_and_direct_unpaid_calculation(client_and_db):
    client, db = client_and_db
    emp, admin = _seed_employee(db)

    # Add 1 approved half-day leave in Jan 2026 (Jan 5 is a Monday)
    db.add(Leave(employee_id=emp.id, leave_type="first_half",
                 start_date=date(2026, 1, 5), end_date=date(2026, 1, 5),
                 status="approved", is_half_day=True, half_day_slot="first_half"))
    db.commit()

    # Access preview payroll endpoint
    resp = client.get("/api/payroll/preview", params={"month": "2026-01"})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    row = next(r for r in data["employees"] if r["employee_id"] == emp.id)

    # Within 12-day quota: half-day is 0.5 paid days, 0 deducted days
    assert row["total_leave_days"] == 0.5
    assert row["total_paid_days"] == 0.5
    assert row["total_deducted_days"] == 0.0
    assert row["payable_days"] == data["working_days"]
    assert row["total_deduction"] == 0.0
    assert row["final_salary"] == 30000.0

    # Paid balance consumed 0.5 day
    paid_bal = row["leave_balances"]["paid"]
    assert paid_bal["quota"] == 12
    assert paid_bal["used"] == 0.5
    assert paid_bal["remaining"] == 11.5


def test_half_day_bypasses_razorpay_sync(client_and_db):
    client, db = client_and_db
    emp, admin = _seed_employee(db)

    # Create an approved half-day leave
    leave = Leave(employee_id=emp.id, leave_type="first_half",
                  start_date=date(2026, 6, 25), end_date=date(2026, 6, 25),
                  status="approved", is_half_day=True, half_day_slot="first_half")
    db.add(leave)
    db.commit()

    # Manual apply to Razorpay should raise 400 bad request error for half-day leaves
    resp = client.post(f"/api/leaves/{leave.id}/apply-to-razorpay")
    assert resp.status_code == 400
    assert "Half-day leaves do not sync to Razorpay" in resp.json()["detail"]


def test_consecutive_leaves_blocking_basic(client_and_db):
    client, db = client_and_db
    emp, admin = _seed_employee(db)

    # 4 consecutive working days (Monday 2026-06-15 to Thursday 2026-06-18) -> Should SUCCEED
    payload_4 = {
        "employee_id": emp.id,
        "leave_type": "paid",
        "start_date": "2026-06-15",
        "end_date": "2026-06-18",
        "reason": "4 consecutive days"
    }
    resp = client.post("/api/leaves", json=payload_4)
    assert resp.status_code == 201

    # Clear database
    db.query(Leave).delete()
    db.commit()

    # 5 consecutive working days (Monday 2026-06-15 to Friday 2026-06-19) -> Should SUCCEED
    payload_5 = {
        "employee_id": emp.id,
        "leave_type": "paid",
        "start_date": "2026-06-15",
        "end_date": "2026-06-19",
        "reason": "5 consecutive days"
    }
    resp = client.post("/api/leaves", json=payload_5)
    assert resp.status_code == 201

    # Clear database
    db.query(Leave).delete()
    db.commit()

    # 6 consecutive working days (Monday 2026-06-15 to Monday 2026-06-22) -> Should FAIL
    payload_6 = {
        "employee_id": emp.id,
        "leave_type": "paid",
        "start_date": "2026-06-15",
        "end_date": "2026-06-22",
        "reason": "6 consecutive days"
    }
    resp = client.post("/api/leaves", json=payload_6)
    assert resp.status_code == 400
    assert "Safe guard triggered" in resp.json()["detail"]


def test_consecutive_leaves_across_weekend_split(client_and_db):
    client, db = client_and_db
    emp, admin = _seed_employee(db)

    # Apply for Friday (2026-06-19) -> Should SUCCEED
    db.add(Leave(employee_id=emp.id, leave_type="paid",
                 start_date=date(2026, 6, 19), end_date=date(2026, 6, 19),
                 status="approved"))
    db.commit()

    # Now apply for Monday (2026-06-22) to Wednesday (2026-06-24) -> Should SUCCEED (4 total days: Fri + Mon-Wed)
    payload_4 = {
        "employee_id": emp.id,
        "leave_type": "paid",
        "start_date": "2026-06-22",
        "end_date": "2026-06-24",
        "reason": "4 days total bridging weekend"
    }
    resp = client.post("/api/leaves", json=payload_4)
    assert resp.status_code == 201

    # Clear database to test block
    db.query(Leave).delete()
    db.commit()

    # Re-apply Friday
    db.add(Leave(employee_id=emp.id, leave_type="paid",
                 start_date=date(2026, 6, 19), end_date=date(2026, 6, 19),
                 status="approved"))
    db.commit()

    # Now apply for Monday (2026-06-22) to Thursday (2026-06-25) -> Should SUCCEED (5 total days: Fri + Mon-Thu)
    payload_5 = {
        "employee_id": emp.id,
        "leave_type": "paid",
        "start_date": "2026-06-22",
        "end_date": "2026-06-25",
        "reason": "5 days total bridging weekend"
    }
    resp = client.post("/api/leaves", json=payload_5)
    assert resp.status_code == 201

    # Clear database to test block
    db.query(Leave).delete()
    db.commit()

    # Re-apply Friday
    db.add(Leave(employee_id=emp.id, leave_type="paid",
                 start_date=date(2026, 6, 19), end_date=date(2026, 6, 19),
                 status="approved"))
    db.commit()

    # Now apply for Monday (2026-06-22) to Monday (2026-06-29) -> Should FAIL (6 total days: Fri + Mon-Thu + Mon)
    payload_6 = {
        "employee_id": emp.id,
        "leave_type": "paid",
        "start_date": "2026-06-22",
        "end_date": "2026-06-29",
        "reason": "6 days total bridging weekend and holiday"
    }
    resp = client.post("/api/leaves", json=payload_6)
    assert resp.status_code == 400
    assert "Safe guard triggered" in resp.json()["detail"]


def test_consecutive_leaves_half_days_ignored(client_and_db):
    client, db = client_and_db
    emp, admin = _seed_employee(db)

    # India time is mocked to 2026-06-16 10:00:00 IST
    ist_tz = timezone(timedelta(hours=5, minutes=30))
    mocked_dt = datetime(2026, 6, 16, 10, 0, tzinfo=ist_tz)
    
    with patch("app.api.leaves.get_current_ist_datetime", return_value=mocked_dt):
        # 1. Existing half-day on Friday (2026-06-19)
        db.add(Leave(employee_id=emp.id, leave_type="first_half",
                     start_date=date(2026, 6, 19), end_date=date(2026, 6, 19),
                     status="approved", is_half_day=True, half_day_slot="first_half"))
        db.commit()

        # Apply for Monday (2026-06-22) to Thursday (2026-06-25) (4 days)
        # Friday is half-day, so it shouldn't bridge/count towards the consecutive block.
        # Total full days = 4. Should SUCCEED.
        payload = {
            "employee_id": emp.id,
            "leave_type": "paid",
            "start_date": "2026-06-22",
            "end_date": "2026-06-25",
            "reason": "Full leaves after half-day"
        }
        resp = client.post("/api/leaves", json=payload)
        assert resp.status_code == 201

        # Clear leaves for next check
        db.query(Leave).delete()
        db.commit()

        # 2. Applying for a half-day itself should always succeed, even with adjacent leaves forming a block.
        # Wednesday (2026-06-17) full, Thursday (2026-06-18) full, Monday (2026-06-22) full, Tuesday (2026-06-23) full, Wednesday (2026-06-24) full
        db.add(Leave(employee_id=emp.id, leave_type="paid",
                     start_date=date(2026, 6, 17), end_date=date(2026, 6, 18),
                     status="approved"))
        db.add(Leave(employee_id=emp.id, leave_type="paid",
                     start_date=date(2026, 6, 22), end_date=date(2026, 6, 24),
                     status="approved"))
        db.commit()

        # Request Friday (2026-06-19) as first_half -> Should SUCCEED (even though adjacent working days are leave)
        payload_half = {
            "employee_id": emp.id,
            "leave_type": "first_half",
            "start_date": "2026-06-19",
            "end_date": "2026-06-19",
            "reason": "Half-day in between"
        }
        resp = client.post("/api/leaves", json=payload_half)
        assert resp.status_code == 201


def test_consecutive_leaves_fixed_holiday_ignored(client_and_db):
    client, db = client_and_db
    emp, admin = _seed_employee(db)

    # Ganesh Chaturthi is Sept 14, 2026 (Monday) - a fixed holiday.
    # Apply for Wednesday (2026-09-09) to Friday (2026-09-11) -> 3 days.
    db.add(Leave(employee_id=emp.id, leave_type="paid",
                 start_date=date(2026, 9, 9), end_date=date(2026, 9, 11),
                 status="approved"))
    db.commit()

    # Now apply for Tuesday (2026-09-15) -> 1 day.
    # Wed-Fri (3 days) + Sat/Sun (Weekend, skipped) + Mon (Holiday, skipped) + Tue (1 day) = 4 days
    # This should SUCCEED now because threshold is 5.
    payload_4 = {
        "employee_id": emp.id,
        "leave_type": "paid",
        "start_date": "2026-09-15",
        "end_date": "2026-09-15",
        "reason": "Split bridging weekend and holiday (4 days total)"
    }
    resp = client.post("/api/leaves", json=payload_4)
    assert resp.status_code == 201

    # Clear leaves for next check
    db.query(Leave).delete()
    db.commit()

    # Re-apply Wednesday to Friday (3 days)
    db.add(Leave(employee_id=emp.id, leave_type="paid",
                 start_date=date(2026, 9, 9), end_date=date(2026, 9, 11),
                 status="approved"))
    db.commit()

    # Now apply for Tuesday (2026-09-15) to Wednesday (2026-09-16) -> 2 days.
    # Wed-Fri (3 days) + Sat/Sun (Weekend, skipped) + Mon (Holiday, skipped) + Tue-Wed (2 days) = 5 days
    # This should SUCCEED
    payload_5 = {
        "employee_id": emp.id,
        "leave_type": "paid",
        "start_date": "2026-09-15",
        "end_date": "2026-09-16",
        "reason": "Split bridging weekend and holiday (5 days total)"
    }
    resp = client.post("/api/leaves", json=payload_5)
    assert resp.status_code == 201

    # Clear leaves for next check
    db.query(Leave).delete()
    db.commit()

    # Re-apply Wednesday to Friday (3 days)
    db.add(Leave(employee_id=emp.id, leave_type="paid",
                 start_date=date(2026, 9, 9), end_date=date(2026, 9, 11),
                 status="approved"))
    db.commit()

    # Now apply for Tuesday (2026-09-15) to Thursday (2026-09-17) -> 3 days.
    # Wed-Fri (3 days) + Sat/Sun (Weekend, skipped) + Mon (Holiday, skipped) + Tue-Thu (3 days) = 6 days
    # This should FAIL
    payload_6 = {
        "employee_id": emp.id,
        "leave_type": "paid",
        "start_date": "2026-09-15",
        "end_date": "2026-09-17",
        "reason": "Split bridging weekend and holiday (6 days total)"
    }
    resp = client.post("/api/leaves", json=payload_6)
    assert resp.status_code == 400
    assert "Safe guard triggered" in resp.json()["detail"]


def test_leave_reason_validation(client_and_db):
    client, db = client_and_db
    emp, admin = _seed_employee(db)

    # Test 1: missing reason
    payload = {
        "employee_id": emp.id,
        "leave_type": "paid",
        "start_date": "2026-06-22",
        "end_date": "2026-06-22",
    }
    resp = client.post("/api/leaves", json=payload)
    assert resp.status_code == 422
    assert "reason" in resp.text

    # Test 2: empty reason
    payload["reason"] = ""
    resp = client.post("/api/leaves", json=payload)
    assert resp.status_code == 422
    assert "reason" in resp.text

    # Test 3: whitespace only reason
    payload["reason"] = "   "
    resp = client.post("/api/leaves", json=payload)
    assert resp.status_code == 422
    assert "reason" in resp.text

    # Test 4: valid reason
    payload["reason"] = "My reason"
    resp = client.post("/api/leaves", json=payload)
    assert resp.status_code == 201


def test_wfh_reason_validation(client_and_db):
    client, db = client_and_db
    emp, admin = _seed_employee(db)

    # Test 1: missing reason
    payload = {
        "employee_id": emp.id,
        "wfh_date": "2026-06-23",
    }
    resp = client.post("/api/wfh", json=payload)
    assert resp.status_code == 422
    assert "reason" in resp.text

    # Test 2: empty reason
    payload["reason"] = ""
    resp = client.post("/api/wfh", json=payload)
    assert resp.status_code == 422
    assert "reason" in resp.text

    # Test 3: whitespace only reason
    payload["reason"] = "   "
    resp = client.post("/api/wfh", json=payload)
    assert resp.status_code == 422
    assert "reason" in resp.text

    # Test 4: valid reason
    payload["reason"] = "WFH reason"
    resp = client.post("/api/wfh", json=payload)
    assert resp.status_code == 201


def test_leaves_date_filtering(client_and_db):
    client, db = client_and_db
    emp, admin = _seed_employee(db)

    # Add three leaves in different months
    db.add(Leave(employee_id=emp.id, leave_type="paid",
                 start_date=date(2026, 5, 10), end_date=date(2026, 5, 12),
                 status="approved", reason="May leave"))
    db.add(Leave(employee_id=emp.id, leave_type="paid",
                 start_date=date(2026, 6, 15), end_date=date(2026, 6, 18),
                 status="approved", reason="June leave"))
    db.add(Leave(employee_id=emp.id, leave_type="paid",
                 start_date=date(2026, 7, 20), end_date=date(2026, 7, 22),
                 status="approved", reason="July leave"))
    db.commit()

    # Get all leaves (unfiltered)
    resp = client.get("/api/leaves")
    assert resp.status_code == 200
    assert len(resp.json()) == 3

    # Filter for June leaves (start_date=2026-06-01, end_date=2026-06-30)
    resp = client.get("/api/leaves", params={"start_date": "2026-06-01", "end_date": "2026-06-30"})
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 1
    assert data[0]["reason"] == "June leave"

    # Filter for leaves after June 1st (start_date=2026-06-01)
    resp = client.get("/api/leaves", params={"start_date": "2026-06-01"})
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 2
    reasons = {x["reason"] for x in data}
    assert reasons == {"June leave", "July leave"}

    # Filter for leaves before June 30th (end_date=2026-06-30)
    resp = client.get("/api/leaves", params={"end_date": "2026-06-30"})
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 2
    reasons = {x["reason"] for x in data}
    assert reasons == {"May leave", "June leave"}


def test_special_case_consecutive_leave_bypass(client_and_db):
    from unittest.mock import patch
    from datetime import date
    client, db = client_and_db
    emp, admin = _seed_employee(db)

    with patch("app.api.leaves.today_ist", return_value=date(2026, 6, 1)):
        # 1. 10 consecutive working days with is_special_case=True applied by Admin -> Should SUCCEED (201)
        payload_10 = {
            "employee_id": emp.id,
            "leave_type": "paid",
            "start_date": "2026-06-15",
            "end_date": "2026-06-26",
            "reason": "10 consecutive days approved by CEO",
            "is_special_case": True
        }
        resp = client.post("/api/leaves", json=payload_10)
        assert resp.status_code == 201
        created = resp.json()
        assert created["is_special_case"] is True

        # 2. Regular employee attempting to bypass via is_special_case=True -> Should return 403 Forbidden
        from app.services.auth_service import get_current_user
        employee_user = User(
            id=99, email=emp.email, name=emp.name, role="employee",
            employee_id=emp.id, is_active=True, password_hash="x"
        )
        db.add(employee_user)
        db.commit()

        client.app.dependency_overrides[get_current_user] = lambda: employee_user
        payload_emp = {
            "employee_id": emp.id,
            "leave_type": "paid",
            "start_date": "2026-07-06",
            "end_date": "2026-07-17",
            "reason": "10 consecutive days unapproved",
            "is_special_case": True
        }
        resp_unauth = client.post("/api/leaves", json=payload_emp)
        assert resp_unauth.status_code == 403
        assert "Only privileged users" in resp_unauth.json()["detail"]

        # Restore admin
        client.app.dependency_overrides[get_current_user] = lambda: admin

        # 3. Subsequent normal leave in adjacent window is not blocked by the 10-day special-case leave
        payload_after = {
            "employee_id": emp.id,
            "leave_type": "paid",
            "start_date": "2026-06-29",
            "end_date": "2026-07-01",
            "reason": "Normal 3-day leave",
            "is_special_case": False
        }
        resp_after = client.post("/api/leaves", json=payload_after)
        assert resp_after.status_code == 201


def test_consecutive_leaves_across_month_year_boundary(client_and_db):
    client, db = client_and_db
    emp, admin = _seed_employee(db)

    # Approved leave on 2026-12-31 (1 working day in Dec 2026)
    db.add(Leave(employee_id=emp.id, leave_type="paid",
                 start_date=date(2026, 12, 31), end_date=date(2026, 12, 31),
                 status="approved"))
    db.commit()

    # Applying 2027-01-04 to 2027-01-08 (5 working days in Jan 2027) -> Should SUCCEED
    # because Dec 2026 (1 day) and Jan 2027 (5 days) are in different months/years.
    ist_tz = timezone(timedelta(hours=5, minutes=30))
    mocked_dt = datetime(2026, 12, 28, 10, 0, tzinfo=ist_tz)
    with patch("app.api.leaves.get_current_ist_datetime", return_value=mocked_dt):
        resp_ok = client.post("/api/leaves", json={
            "employee_id": emp.id,
            "leave_type": "paid",
            "start_date": "2027-01-04",
            "end_date": "2027-01-08",
            "reason": "5 working days in Jan 2027 after Dec 31 leave"
        })
        assert resp_ok.status_code == 201

        # Adding 2027-01-11 (6th consecutive working day in Jan 2027) -> Should FAIL
        resp_fail = client.post("/api/leaves", json={
            "employee_id": emp.id,
            "leave_type": "paid",
            "start_date": "2027-01-11",
            "end_date": "2027-01-11",
            "reason": "6th consecutive working day in Jan 2027"
        })
        assert resp_fail.status_code == 400
        assert "Safe guard triggered" in resp_fail.json()["detail"]

