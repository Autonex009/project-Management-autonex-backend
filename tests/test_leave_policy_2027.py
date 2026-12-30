"""
Verification of Autonex Leave Policy 2027 (effective 01/01/2027):
  - Full-time quotas: 15 Paid, 3 Sick (un-paused for 2027+), 2 Floater
  - 2027 proration: round(15 * remaining_months / 12)
  - 5 Fixed Holidays & 19 Floater Holidays for 2027 (disjoint; 2026 preserved)
  - 2026 -> 2027 Q1 grace period (up to 31 Mar 2027) & max 5-day carry-forward
  - 2027 -> 2028 max 5-day carry-forward (Sick & Floater lapse at year-end)
  - Intern / Trainee 1-day/month shared Paid+Floater allowance in 2027
"""
import os
import sys
from datetime import date, datetime, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.constants.leave_types import (
    FIXED_HOLIDAYS_2026,
    FIXED_HOLIDAYS_2027,
    FLOATER_DATES_2027,
    compute_prorated_paid_leave_quota,
    get_annual_leave_quotas_for_year,
    get_fixed_holidays_for_year,
    get_floater_dates_for_year,
    get_leave_quota,
    is_fixed_holiday,
    is_intern_or_contractor,
    is_valid_floater_date,
)
from app.api.payroll import _classify_year_leaves, compute_carry_forward_paid_balance
from app.schemas.leave import LeaveCreate, LeaveUpdate
from app.utils.business_time import calculate_business_days


class _Leave:
    def __init__(self, id, start, end, leave_type="paid", status="approved", is_half_day=False):
        self.id = id
        self.start_date = start
        self.end_date = end
        self.leave_type = leave_type
        self.status = status
        self.is_half_day = is_half_day


def test_annual_quotas_2026_vs_2027():
    assert get_annual_leave_quotas_for_year(2026) == {"paid": 12, "casual_sick": 6, "floater": 2}
    assert get_annual_leave_quotas_for_year(2027) == {"paid": 15, "casual_sick": 3, "floater": 2}
    assert get_leave_quota("paid", target_year=2027) == 15
    assert get_leave_quota("casual_sick", target_year=2027) == 3
    assert get_leave_quota("floater", target_year=2027) == 2
    assert get_leave_quota("casual_sick", target_year=2027, employee_type="Intern") == 0
    assert get_leave_quota("casual_sick", target_year=2027, employee_type="Trainee") == 0
    assert is_intern_or_contractor("Trainee") is True


def test_proration_2027_rounds_to_nearest_day():
    # July 2027 (6 months): 15 * 6 / 12 = 7.5 -> 8
    assert compute_prorated_paid_leave_quota(
        2027, "Full-time", date_of_joining=date(2027, 7, 1)
    ) == 8
    # Sep 2027 (4 months): 15 * 4 / 12 = 5
    assert compute_prorated_paid_leave_quota(
        2027, "Full-time", date_of_joining=date(2027, 9, 10)
    ) == 5
    # Pre-2027 employee gets full 15 in 2027
    assert compute_prorated_paid_leave_quota(
        2027, "Full-time", date_of_joining=date(2026, 7, 1)
    ) == 15
    # Trainee / Intern always 1/mo
    assert compute_prorated_paid_leave_quota(
        2027, "Trainee", date_of_joining=date(2027, 1, 1)
    ) == 1


def test_2027_holidays_and_floaters():
    fixed_2027 = get_fixed_holidays_for_year(2027)
    floaters_2027 = get_floater_dates_for_year(2027)

    assert len(fixed_2027) == 5
    assert fixed_2027 == {
        date(2027, 1, 1),
        date(2027, 1, 26),
        date(2027, 3, 10),
        date(2027, 9, 14),
        date(2027, 10, 29),
    }
    assert len(floaters_2027) == 19
    assert fixed_2027.isdisjoint(floaters_2027)

    # 2026-only fixed holidays are NOT fixed in 2027
    assert is_fixed_holiday(date(2026, 12, 25)) is True
    assert is_fixed_holiday(date(2027, 12, 25)) is False
    assert is_fixed_holiday(date(2027, 3, 10)) is True
    assert is_valid_floater_date(date(2027, 3, 22)) is True  # Holi in 2027 is floater
    assert is_valid_floater_date(date(2027, 3, 10)) is False  # Ramzan Eid is fixed

    # calculate_business_days skips 2027 fixed holidays (Jan 1 Fri, Jan 26 Tue)
    assert calculate_business_days(date(2026, 12, 31), 1) == date(2027, 1, 4)
    assert calculate_business_days(date(2027, 1, 25), 1) == date(2027, 1, 27)
    assert len(FIXED_HOLIDAYS_2026) == 9
    assert len(FIXED_HOLIDAYS_2027) == 5
    assert len(FLOATER_DATES_2027) == 19


def test_sick_leave_paused_in_2026_and_enabled_in_2027():
    # 2026 sick leave still rejected
    with pytest.raises(ValidationError):
        LeaveCreate(
            employee_id=1,
            start_date=date(2026, 12, 20),
            end_date=date(2026, 12, 20),
            leave_type="casual_sick",
            reason="Fever",
        )

    # 2027 sick leave allowed via LeaveCreate and LeaveUpdate (no proof upload blocking)
    lc = LeaveCreate(
        employee_id=1,
        start_date=date(2027, 1, 5),
        end_date=date(2027, 1, 5),
        leave_type="sick",
        reason="Fever with doctor note",
    )
    assert lc.leave_type == "casual_sick"

    lu = LeaveUpdate(
        employee_id=1,
        start_date=date(2027, 2, 10),
        end_date=date(2027, 2, 10),
        leave_type="casual_sick",
        reason="Migraine",
    )
    assert lu.leave_type == "casual_sick"


def test_2027_sick_leave_quota_is_3_days():
    leaves = [
        _Leave(1, date(2027, 1, 4), date(2027, 1, 6), "casual_sick"),   # 3 working days
        _Leave(2, date(2027, 2, 2), date(2027, 2, 2), "casual_sick"),   # 4th day -> unpaid
    ]
    cls, balances = _classify_year_leaves(leaves, 2027, intern=False)
    assert len(cls[1]["paid_dates"]) == 3
    assert len(cls[1]["unpaid_dates"]) == 0
    assert len(cls[2]["paid_dates"]) == 0
    assert len(cls[2]["unpaid_dates"]) == 1
    assert balances["casual_sick"]["quota"] == 3
    assert balances["casual_sick"]["used"] == 4.0
    assert balances["casual_sick"]["remaining"] == 0.0


def test_2026_grace_period_and_5_day_carry_forward():
    # Employee used 4 of 12 paid days in 2026 -> 8 eligible unused 2026 days
    leaves_2026 = [
        _Leave(10, date(2026, 5, 4), date(2026, 5, 7), "paid"),        # 4 working days
        _Leave(11, date(2026, 6, 1), date(2026, 6, 2), "casual_sick"), # does NOT carry forward
        _Leave(12, date(2026, 4, 3), date(2026, 4, 3), "floater"),     # does NOT carry forward
    ]
    cf = compute_carry_forward_paid_balance(leaves_2026, target_year=2027, employee_type="Full-time")
    assert cf == 8.0

    # Scenario A: 0 leaves in Q1 2027 -> after Mar 31, 3 days lapse, 5 carry forward -> 20 paid days
    _, bal_q1 = _classify_year_leaves(
        [], 2027, intern=False, carry_forward_paid=cf, as_of_date=date(2027, 2, 28)
    )
    assert bal_q1["paid"]["grace_2026_remaining"] == 8.0
    assert bal_q1["paid"]["quota"] == 23.0  # 15 + 8 available during Q1
    assert bal_q1["paid"]["remaining"] == 23.0

    _, bal_q2 = _classify_year_leaves(
        [], 2027, intern=False, carry_forward_paid=cf, as_of_date=date(2027, 4, 30)
    )
    assert bal_q2["paid"]["carry_forward"] == 5.0
    assert bal_q2["paid"]["grace_2026_lapsed"] == 3.0
    assert bal_q2["paid"]["quota"] == 20.0  # 15 + 5 after Mar 31
    assert bal_q2["paid"]["remaining"] == 20.0

    # Scenario B: 2 days in Feb 2027 (from grace), 16 days in May 2027
    # -> 2 grace used, 6 left at Mar 31 -> 1 lapses, 5 carry forward -> 15+5 = 20 post-grace -> 16 paid, 4 left!
    leaves_2027_b = [
        _Leave(20, date(2027, 2, 1), date(2027, 2, 2), "paid"),   # 2 days
        _Leave(21, date(2027, 5, 3), date(2027, 5, 7), "paid"),   # 5 days
        _Leave(22, date(2027, 5, 10), date(2027, 5, 14), "paid"), # 5 days
        _Leave(23, date(2027, 5, 17), date(2027, 5, 21), "paid"), # 5 days
        _Leave(24, date(2027, 5, 24), date(2027, 5, 24), "paid"), # 1 day
    ]
    cls_b, bal_b = _classify_year_leaves(
        leaves_2027_b, 2027, intern=False, carry_forward_paid=cf, as_of_date=date(2027, 5, 31)
    )
    for lid in (20, 21, 22, 23, 24):
        assert not cls_b[lid]["unpaid_dates"]
    assert bal_b["paid"]["grace_2026_used"] == 2.0
    assert bal_b["paid"]["grace_2026_lapsed"] == 1.0
    assert bal_b["paid"]["carry_forward"] == 5.0
    assert bal_b["paid"]["remaining"] == 4.0

    # Scenario C: All 8 grace days used in Q1 (Jan-Mar 2027) -> all 15 earned 2027 days remain!
    leaves_2027_c = [
        _Leave(30, date(2027, 1, 4), date(2027, 1, 8), "paid"),   # 5 days
        _Leave(31, date(2027, 2, 1), date(2027, 2, 3), "paid"),   # 3 days
    ]
    cls_c, bal_c = _classify_year_leaves(
        leaves_2027_c, 2027, intern=False, carry_forward_paid=cf, as_of_date=date(2027, 4, 30)
    )
    assert not cls_c[30]["unpaid_dates"] and not cls_c[31]["unpaid_dates"]
    assert bal_c["paid"]["grace_2026_used"] == 8.0
    assert bal_c["paid"]["grace_2026_lapsed"] == 0.0
    assert bal_c["paid"]["carry_forward"] == 0.0
    assert bal_c["paid"]["remaining"] == 15.0

    # Scenario D: 21st post-grace day (with 0 Q1 leaves) is UNPAID
    leaves_2027_d = [
        _Leave(40, date(2027, 4, 5), date(2027, 4, 9), "paid"),    # 5
        _Leave(41, date(2027, 5, 3), date(2027, 5, 7), "paid"),    # 5
        _Leave(42, date(2027, 6, 7), date(2027, 6, 11), "paid"),   # 5
        _Leave(43, date(2027, 7, 5), date(2027, 7, 9), "paid"),    # 5
        _Leave(44, date(2027, 8, 2), date(2027, 8, 2), "paid"),    # 1 -> 21st -> UNPAID
    ]
    cls_d, bal_d = _classify_year_leaves(
        leaves_2027_d, 2027, intern=False, carry_forward_paid=cf
    )
    assert len(cls_d[44]["paid_dates"]) == 0
    assert cls_d[44]["unpaid_dates"] == {date(2027, 8, 2): 1.0}
    assert bal_d["paid"]["remaining"] == 0.0


def test_intern_2026_has_zero_carry_forward_and_2028_caps_at_5():
    # Intern in 2026 has 0 carry forward
    assert compute_carry_forward_paid_balance([], target_year=2027, employee_type="Intern") == 0.0
    # Intern promoted in 2027 was still an intern in 2026 -> 0 carry forward
    assert (
        compute_carry_forward_paid_balance(
            [],
            target_year=2027,
            employee_type="Full-time",
            converted_to_fulltime_at=datetime(2027, 3, 1, tzinfo=timezone.utc),
        )
        == 0.0
    )
    # 2027 -> 2028 carries forward max 5 days (15 unused in 2027 -> 5 in 2028)
    cf_2028 = compute_carry_forward_paid_balance([], target_year=2028, employee_type="Full-time")
    assert cf_2028 == 5.0
    _, bal_2028 = _classify_year_leaves([], 2028, intern=False, carry_forward_paid=cf_2028)
    assert bal_2028["paid"]["quota"] == 20.0  # 15 + 5


def test_chat_slack_and_api_holidays_2027():
    from app.db.database import Base
    from app.models.employee import Employee
    from app.models.leave import Leave
    from app.services.chat_tools import get_holidays, get_leave_balance, prepare_apply_leave
    from app.services.slack_service import get_leave_balances_text
    from app.api.leaves import get_holidays_and_policy

    # Holidays endpoint & chat tool
    api_h = get_holidays_and_policy(year=2027)
    assert api_h["annual_quotas"] == {"paid": 15, "casual_sick": 3, "floater": 2}
    assert len(api_h["fixed_holidays"]) == 5
    assert len(api_h["floater_dates"]) == 19
    assert api_h["grace_period_2026_end"] == "2027-03-31"

    chat_h = get_holidays(year=2027)
    assert chat_h["total_fixed"] == 5
    assert chat_h["total_floaters"] == 19
    assert any(h["date"] == "2027-09-14" and "Ganesh Visarjan" in h["name"] for h in chat_h["fixed_holidays"])

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        emp = Employee(
            name="Asha",
            email="asha@x.com",
            employee_type="Full-time",
            status="active",
            date_of_joining=date(2025, 1, 1),
        )
        db.add(emp)
        db.commit()
        db.refresh(emp)

        # Used 4 days in 2026 -> 8 days eligible grace in 2027
        db.add(Leave(employee_id=emp.id, leave_type="paid", start_date=date(2026, 5, 4), end_date=date(2026, 5, 7), status="approved"))
        db.commit()

        chat_bal = get_leave_balance(emp.id, db, year=2027)
        assert chat_bal["balance"]["paid"]["quota"] == 23.0
        assert chat_bal["balance"]["casual_sick"]["quota"] == 3
        assert chat_bal["balance"]["floater"]["quota"] == 2

        slack_txt = get_leave_balances_text(db, emp, target_year=2027)
        assert "23 / 23 days left" in slack_txt
        assert "*Sick Leave:* 3 / 3 days left" in slack_txt
        assert "*Floater Leave:* 2 / 2 days left" in slack_txt

        # prepare_apply_leave allows 2027 sick leave, blocks 2026 sick leave
        res_2026 = prepare_apply_leave(emp.id, "sick", "2026-12-22", "2026-12-22", "Fever", db)
        assert "error" in res_2026
        res_2027 = prepare_apply_leave(emp.id, "sick", "2027-01-11", "2027-01-11", "Fever", db)
        assert res_2027.get("requires_confirmation") is True
        assert res_2027["details"]["leave_type"] == "casual_sick"
        assert res_2027["details"]["current_balance"] == 3
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def test_plan_leave_moves_a_past_month_to_next_year(monkeypatch):
    from app.db.database import Base
    from app.models.employee import Employee
    from app.services import chat_tools

    monkeypatch.setattr(chat_tools, "today_ist", lambda: date(2026, 12, 30))
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    try:
        emp = Employee(name="Asha", email="asha@x.com", employee_type="Full-time", status="active", date_of_joining=date(2025, 1, 1))
        db.add(emp)
        db.commit()

        august = chat_tools.plan_leave(emp.id, 5, 8, db)
        assert august["target_year"] == 2027
        assert august["suggestions"] and all(s["start_date"].startswith("2027-08") for s in august["suggestions"])

        # No month given in December means January, not a December that is ending.
        assert chat_tools.plan_leave(emp.id, 3, None, db)["target_month"] == 1
        # The month we are in stays in this year.
        assert chat_tools.plan_leave(emp.id, 1, 12, db)["target_year"] == 2026
    finally:
        db.close()
        engine.dispose()
