from datetime import date, datetime, timezone
from unittest.mock import patch
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.database import Base
from app.models.employee import Employee
from app.models.daily_checkin import DailyCheckIn
from app.models.leave import Leave
from app.models.wfh import WFHRequest
from app.api.checkins import _get_matrix_data


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(
        bind=engine,
        tables=[
            Employee.__table__,
            DailyCheckIn.__table__,
            Leave.__table__,
            WFHRequest.__table__,
        ],
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


def _seed_employee(db, emp_id: int, name: str, doj: date | None = date(2026, 1, 1)):
    emp = Employee(
        id=emp_id,
        name=name,
        email=f"emp{emp_id}@example.com",
        designation="Engineer",
        status="active",
        employee_type="Full-time",
        date_of_joining=doj,
        skills=[],
    )
    db.add(emp)
    db.flush()
    return emp


def test_matrix_server_side_pagination_and_search(db):
    _seed_employee(db, 1, "Charlie")
    _seed_employee(db, 2, "Alice")
    _seed_employee(db, 3, "Bob")
    _seed_employee(db, 4, "Aarav")
    db.commit()

    with patch("app.api.checkins._get_ist_today", return_value=date(2026, 12, 28)):
        page1 = _get_matrix_data(db, "2026-12", None, page=1, limit=2)
        assert page1.total == 4
        assert page1.page == 1
        assert page1.limit == 2
        assert page1.total_pages == 2
        assert [r.name for r in page1.rows] == ["Aarav", "Alice"]

        page2 = _get_matrix_data(db, "2026-12", None, page=2, limit=2)
        assert page2.total == 4
        assert page2.page == 2
        assert [r.name for r in page2.rows] == ["Bob", "Charlie"]

        filtered = _get_matrix_data(db, "2026-12", None, page=1, limit=10, search="al")
        assert filtered.total == 1
        assert [r.name for r in filtered.rows] == ["Alice"]


def test_matrix_cell_statuses_leave_wfh_missed_and_anomalies(db):
    # Employee 1: Aadit - checked in normally on 23, checked in on approved leave on 22,
    # checked in WFO on approved WFH on 21, missed checkin on 24
    _seed_employee(db, 1, "Aadit")
    # Employee 2: Ayush - approved leave on 23 (no checkin), pending leave on 24 (no checkin)
    _seed_employee(db, 2, "Ayush")

    # Dec 21 (Mon): Aadit has approved WFH but checked in WFO
    db.add(
        WFHRequest(
            id=1,
            employee_id=1,
            wfh_date=date(2026, 12, 21),
            end_date=date(2026, 12, 21),
            status="approved",
            reason="Internet issue resolved",
        )
    )
    db.add(
        DailyCheckIn(
            id=1,
            employee_id=1,
            checkin_date=date(2026, 12, 21),
            work_mode="WFO",
            project_ids=[],
            checked_in_at=datetime(2026, 12, 21, 4, 30, tzinfo=timezone.utc),  # 10:00 IST
        )
    )

    # Dec 22 (Tue): Aadit has pending leave AND still checked in WFH
    db.add(
        Leave(
            id=1,
            employee_id=1,
            leave_type="casual_sick",
            start_date=date(2026, 12, 22),
            end_date=date(2026, 12, 22),
            status="pending",
            reason="Feeling unwell",
        )
    )
    db.add(
        DailyCheckIn(
            id=2,
            employee_id=1,
            checkin_date=date(2026, 12, 22),
            work_mode="WFH",
            project_ids=[],
            checked_in_at=datetime(2026, 12, 22, 4, 45, tzinfo=timezone.utc),  # 10:15 IST
        )
    )

    # Dec 23 (Wed): Aadit checked in WFO normally; Ayush has approved leave and no checkin
    db.add(
        DailyCheckIn(
            id=3,
            employee_id=1,
            checkin_date=date(2026, 12, 23),
            work_mode="WFO",
            project_ids=[],
            checked_in_at=datetime(2026, 12, 23, 4, 36, tzinfo=timezone.utc),  # 10:06 IST
        )
    )
    db.add(
        Leave(
            id=2,
            employee_id=2,
            leave_type="paid",
            start_date=date(2026, 12, 23),
            end_date=date(2026, 12, 23),
            status="approved",
            reason="Family event",
        )
    )
    # Dec 24 (Thu): Ayush has pending leave and no checkin; Aadit has no leave and no checkin -> missed
    db.add(
        Leave(
            id=3,
            employee_id=2,
            leave_type="casual_sick",
            start_date=date(2026, 12, 24),
            end_date=date(2026, 12, 24),
            status="pending",
            reason="Doctor visit",
        )
    )
    db.commit()

    with patch("app.api.checkins._get_ist_today", return_value=date(2026, 12, 28)):
        res = _get_matrix_data(db, "2026-12", None, page=1, limit=50)

    assert len(res.rows) == 2
    aadit, ayush = res.rows[0], res.rows[1]

    # Dec 21: WFO on WFH request
    c21 = aadit.checkins["21"]
    assert c21["status"] == "wfo_on_wfh_request"
    assert c21["wfo_on_wfh_request"] is True
    assert c21["mode"] == "WFO"
    assert c21["time"] == "10:00"
    assert c21["wfh_status"] == "approved"
    assert "despite approved WFH request" in c21["detail"]

    # Dec 22: Checked in on leave
    c22 = aadit.checkins["22"]
    assert c22["status"] == "checked_in_on_leave"
    assert c22["checked_in_on_leave"] is True
    assert c22["mode"] == "WFH"
    assert c22["time"] == "10:15"
    assert c22["leave_status"] == "pending"
    assert "while on pending" in c22["detail"]

    # Dec 23: Normal check-in for Aadit; Approved leave for Ayush
    assert aadit.checkins["23"]["status"] == "checked_in"
    assert aadit.checkins["23"]["time"] == "10:06"
    assert ayush.checkins["23"]["status"] == "leave_approved"
    assert ayush.checkins["23"]["leave_status"] == "approved"
    assert "Family event" in ayush.checkins["23"]["detail"]

    # Dec 24: Missed check-in for Aadit; Pending leave for Ayush
    assert aadit.checkins["24"]["status"] == "missed_checkin"
    assert "Missed check-in" in aadit.checkins["24"]["detail"]
    assert ayush.checkins["24"]["status"] == "leave_pending"
    assert ayush.checkins["24"]["leave_status"] == "pending"

    # Dec 25 (Christmas): Fixed holiday, not missed check-in
    assert aadit.checkins["25"]["status"] == "holiday"
    assert aadit.checkins["25"]["holiday_name"] == "Christmas"

    # Dec 26 (Sat) & Dec 27 (Sun): Weekend omitted
    assert "26" not in aadit.checkins
    assert "27" not in aadit.checkins

    # Dec 29 (Future): Omitted
    assert "29" not in aadit.checkins
