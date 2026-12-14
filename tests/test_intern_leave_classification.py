"""
Verification: intern paid-leave entitlement (1 paid leave/month, resets monthly)
================================================================================
Interns accrue PAID leave monthly: the first paid working-day in a calendar
month is PAID; further paid days that month are UNPAID; the allowance resets at
the start of each month. casual_sick / floater and ALL employee behaviour stay
on the existing annual-quota logic.

Tests the payroll classifier _classify_year_leaves(leaves, year, intern).
"""
import os
import sys
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.api.payroll import _classify_year_leaves, scope_intern_monthly_balances


class _Leave:
    def __init__(self, id, start, end, leave_type, status="approved"):
        self.id = id
        self.start_date = start
        self.end_date = end
        self.leave_type = leave_type
        self.status = status


def _paid(cls, leave_id):
    return set(cls[leave_id]["paid_dates"].keys())


def _unpaid(cls, leave_id):
    return set(cls[leave_id]["unpaid_dates"].keys())


def test_intern_first_paid_rest_unpaid_and_monthly_reset():
    # Three single-day paid leaves in Jan 2026 (all weekdays, not holidays) + one in Feb.
    leaves = [
        _Leave(1, date(2026, 1, 5), date(2026, 1, 5), "paid"),   # Mon
        _Leave(2, date(2026, 1, 6), date(2026, 1, 6), "paid"),   # Tue
        _Leave(3, date(2026, 1, 7), date(2026, 1, 7), "paid"),   # Wed
        _Leave(4, date(2026, 2, 2), date(2026, 2, 2), "paid"),   # Mon (new month)
    ]
    cls, balances = _classify_year_leaves(leaves, 2026, intern=True)

    # First leave of January -> PAID
    assert _paid(cls, 1) == {date(2026, 1, 5)} and not _unpaid(cls, 1)
    # Additional January leaves -> UNPAID
    assert not _paid(cls, 2) and _unpaid(cls, 2) == {date(2026, 1, 6)}
    assert not _paid(cls, 3) and _unpaid(cls, 3) == {date(2026, 1, 7)}
    # February resets the allowance -> PAID again
    assert _paid(cls, 4) == {date(2026, 2, 2)} and not _unpaid(cls, 4)

    assert balances["paid"]["period"] == "month"
    assert balances["paid"]["quota"] == 1


def test_intern_multiday_paid_leave_splits_first_day_paid():
    # A single 3-working-day paid leave: only the first working day is paid.
    leaves = [_Leave(10, date(2026, 3, 9), date(2026, 3, 11), "paid")]  # Mon–Wed
    cls, _ = _classify_year_leaves(leaves, 2026, intern=True)
    assert _paid(cls, 10) == {date(2026, 3, 9)}
    assert _unpaid(cls, 10) == {date(2026, 3, 10), date(2026, 3, 11)}


def test_intern_casual_sick_quota_is_zero():
    # casual_sick is 0 for interns/contractors — any day is unpaid.
    leaves = [
        _Leave(20, date(2026, 4, 6), date(2026, 4, 6), "casual_sick"),
        _Leave(21, date(2026, 4, 7), date(2026, 4, 7), "casual_sick"),
    ]
    cls, balances = _classify_year_leaves(leaves, 2026, intern=True)
    assert not _paid(cls, 20) and _unpaid(cls, 20) == {date(2026, 4, 6)}
    assert not _paid(cls, 21) and _unpaid(cls, 21) == {date(2026, 4, 7)}
    assert balances["casual_sick"]["quota"] == 0
    assert balances["casual_sick"]["period"] == "year"


def test_employee_paid_is_annual_not_monthly():
    # Employees are unaffected: two paid leaves in the same month are BOTH paid
    # (annual quota 12), unlike interns.
    leaves = [
        _Leave(30, date(2026, 1, 5), date(2026, 1, 5), "paid"),
        _Leave(31, date(2026, 1, 6), date(2026, 1, 6), "paid"),
    ]
    cls, balances = _classify_year_leaves(leaves, 2026, intern=False)
    assert _paid(cls, 30) and not _unpaid(cls, 30)
    assert _paid(cls, 31) and not _unpaid(cls, 31)
    assert balances["paid"]["quota"] == 12
    assert balances["paid"]["period"] == "year"


def test_employee_paid_exceeds_annual_quota_becomes_unpaid():
    # 13 separate single-day paid leaves across the year: first 12 paid, 13th unpaid.
    # Use the first weekday of 13 distinct months? Only 12 months — use 13 weekdays.
    days = [
        date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7), date(2026, 1, 8),
        date(2026, 1, 9), date(2026, 1, 12), date(2026, 1, 13), date(2026, 1, 14),
        date(2026, 1, 15), date(2026, 1, 16), date(2026, 1, 19), date(2026, 1, 20),
        date(2026, 1, 21),  # 13th
    ]
    leaves = [_Leave(40 + i, d, d, "paid") for i, d in enumerate(days)]
    cls, balances = _classify_year_leaves(leaves, 2026, intern=False)
    paid_total = sum(len(c["paid_dates"]) for c in cls.values())
    unpaid_total = sum(len(c["unpaid_dates"]) for c in cls.values())
    assert paid_total == 12
    assert unpaid_total == 1
    assert balances["paid"]["remaining"] == 0


def test_contractor_leave_classification():
    from app.constants.leave_types import is_intern_or_contractor
    assert is_intern_or_contractor("Contractor") is True
    assert is_intern_or_contractor("Contract") is True
    assert is_intern_or_contractor("Full-time") is False


def test_intern_paid_then_paid_then_floater_same_month():
    # Exact scenario from screenshot: Dec 21 paid, Dec 22 paid, Dec 23 floater.
    # Only the 1st day (Dec 21) is paid; Dec 22 and Dec 23 (floater) are unpaid.
    leaves = [
        _Leave(50, date(2026, 12, 21), date(2026, 12, 21), "paid"),
        _Leave(51, date(2026, 12, 22), date(2026, 12, 22), "paid"),
        _Leave(52, date(2026, 12, 23), date(2026, 12, 23), "floater"),
    ]
    cls, balances = _classify_year_leaves(leaves, 2026, intern=True)
    scope_intern_monthly_balances(balances, cls, date(2026, 12, 1), date(2026, 12, 31))

    assert _paid(cls, 50) == {date(2026, 12, 21)} and not _unpaid(cls, 50)
    assert not _paid(cls, 51) and _unpaid(cls, 51) == {date(2026, 12, 22)}
    assert not _paid(cls, 52) and _unpaid(cls, 52) == {date(2026, 12, 23)}

    assert balances["paid"] == {"quota": 1, "used": 1.0, "remaining": 0.0, "period": "month"}
    assert balances["floater"] == {"quota": 1, "used": 1.0, "remaining": 0.0, "period": "month"}


def test_intern_floater_first_then_paid_same_month():
    # 1 floater (paid) + 1 normal paid in the same month = 1 paid, 1 unpaid.
    leaves = [
        _Leave(60, date(2026, 3, 19), date(2026, 3, 19), "floater"),
        _Leave(61, date(2026, 3, 20), date(2026, 3, 20), "paid"),
    ]
    cls, balances = _classify_year_leaves(leaves, 2026, intern=True)
    scope_intern_monthly_balances(balances, cls, date(2026, 3, 1), date(2026, 3, 31))

    assert _paid(cls, 60) == {date(2026, 3, 19)} and not _unpaid(cls, 60)
    assert not _paid(cls, 61) and _unpaid(cls, 61) == {date(2026, 3, 20)}
    assert balances["paid"]["remaining"] == 0.0
    assert balances["floater"]["remaining"] == 0.0


def test_intern_only_floater_is_paid_and_resets_monthly():
    # An intern can take 1 floater as paid if no other paid leave was taken that month,
    # and two floaters in the same month result in 1 paid + 1 unpaid.
    leaves = [
        _Leave(70, date(2026, 3, 19), date(2026, 3, 19), "floater"),
        _Leave(71, date(2026, 3, 31), date(2026, 3, 31), "floater"),
        _Leave(72, date(2026, 4, 3), date(2026, 4, 3), "floater"),
    ]
    cls, balances = _classify_year_leaves(leaves, 2026, intern=True)

    assert _paid(cls, 70) == {date(2026, 3, 19)} and not _unpaid(cls, 70)
    assert not _paid(cls, 71) and _unpaid(cls, 71) == {date(2026, 3, 31)}
    assert _paid(cls, 72) == {date(2026, 4, 3)} and not _unpaid(cls, 72)

    scope_intern_monthly_balances(balances, cls, date(2026, 5, 1), date(2026, 5, 31))
    assert balances["paid"]["remaining"] == 1.0
    assert balances["floater"]["remaining"] == 1.0


def test_intern_half_day_paid_and_floater_same_month():
    class _HalfLeave(_Leave):
        def __init__(self, id, start, end, leave_type, is_half_day=False):
            super().__init__(id, start, end, leave_type)
            self.is_half_day = is_half_day

    leaves = [
        _HalfLeave(80, date(2026, 3, 10), date(2026, 3, 10), "paid", is_half_day=True),
        _HalfLeave(81, date(2026, 3, 19), date(2026, 3, 19), "floater", is_half_day=False),
    ]
    cls, _ = _classify_year_leaves(leaves, 2026, intern=True)
    assert cls[80]["paid_dates"] == {date(2026, 3, 10): 0.5}
    assert cls[81]["paid_dates"] == {date(2026, 3, 19): 0.5}
    assert cls[81]["unpaid_dates"] == {date(2026, 3, 19): 0.5}


def test_employee_floater_and_paid_same_month_both_paid():
    leaves = [
        _Leave(90, date(2026, 12, 21), date(2026, 12, 21), "paid"),
        _Leave(91, date(2026, 12, 23), date(2026, 12, 23), "floater"),
    ]
    cls, balances = _classify_year_leaves(leaves, 2026, intern=False)
    assert _paid(cls, 90) == {date(2026, 12, 21)} and not _unpaid(cls, 90)
    assert _paid(cls, 91) == {date(2026, 12, 23)} and not _unpaid(cls, 91)
    assert balances["floater"]["quota"] == 2
    assert balances["floater"]["remaining"] == 1.0


def test_promoted_intern_pre_promotion_floater_does_not_consume_fulltime_floater_quota():
    leaves = [
        _Leave(100, date(2026, 3, 19), date(2026, 3, 19), "floater"),   # pre-promotion
        _Leave(101, date(2026, 11, 11), date(2026, 11, 11), "floater"), # post-promotion
        _Leave(102, date(2026, 12, 23), date(2026, 12, 23), "floater"), # post-promotion
    ]
    cls, balances = _classify_year_leaves(
        leaves, 2026, intern=False, intern_until=date(2026, 6, 1)
    )
    assert _paid(cls, 100) and not _unpaid(cls, 100)
    assert _paid(cls, 101) and not _unpaid(cls, 101)
    assert _paid(cls, 102) and not _unpaid(cls, 102)
    assert balances["floater"]["used"] == 2.0
    assert balances["floater"]["remaining"] == 0.0


def test_intern_floater_quota_and_flagging_and_slack_and_chat_balance():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.db.database import Base
    from app.models.employee import Employee
    from app.models.leave import Leave
    from app.constants.leave_types import get_leave_quota
    from app.api.leaves import _check_intern_monthly_limit
    from app.services.slack_service import get_leave_balances_text
    from app.services.chat_tools import get_leave_balance

    assert get_leave_quota("floater", employee_type="Intern") == 1
    assert get_leave_quota("floater", employee_type="Full-time") == 2

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        intern = Employee(name="Pallavi", email="pallavi@x.com", employee_type="Intern", status="active")
        db.add(intern)
        db.commit()
        db.refresh(intern)

        today = date.today()
        # Use current year/month for chat_tools & slack_service checks
        d1 = today.replace(day=1)
        # Ensure d1 is a weekday for working day counting
        while d1.weekday() >= 5:
            d1 = d1.replace(day=d1.day + 1)

        db.add(Leave(employee_id=intern.id, leave_type="paid", start_date=d1, end_date=d1, status="approved"))
        db.commit()

        # Applying for a floater in the same month must flag as exceeding the shared 1/mo limit
        d2 = date(today.year, today.month, min(28, d1.day + 1))
        while d2.weekday() >= 5:
            d2 = date(today.year, today.month, d2.day + 1)
        flagged, exceeds_by, _ = _check_intern_monthly_limit(db, intern.id, d2, d2, False)
        assert flagged is True
        assert exceeds_by == 1

        # Slack balance text combines Paid + Floater
        slack_txt = get_leave_balances_text(db, intern)
        assert "0 / 1 left this month (1 used)" in slack_txt
        assert "2 / 2" not in slack_txt

        # Chat tool balance shows 0 remaining for both paid and floater
        chat_bal = get_leave_balance(intern.id, db)
        assert chat_bal["balance"]["paid"]["remaining"] == 0
        assert chat_bal["balance"]["floater"]["remaining"] == 0
        assert chat_bal["balance"]["floater"]["quota"] == 1
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)

