"""
Payroll Calculation API
-----------------------
GET  /api/payroll/preview?month=YYYY-MM      — compute salary for all employees (no save)
POST /api/payroll/save                        — save / finalize a payroll run
POST /api/payroll/reopen                      — UNDO a finalize: unlock back to draft, keep all numbers
DELETE /api/payroll/run?month=YYYY-MM        — discard a run entirely (start over from auto figures)
GET  /api/payroll/saved?month=YYYY-MM        — retrieve a saved run with final numbers
PATCH /api/employees/{id}/salary             — update employee base salary

Pay (ground-truth salary records) — the source data the Monthly Pay calc derives from:
GET  /api/payroll/salaries                    — list employees with their base monthly salary
PUT  /api/payroll/salaries/{employee_id}      — set an employee's base monthly salary

All endpoints are admin-only (checked by role in request context via query param for now;
caller must pass current_user_id which maps to a user with role=admin).
"""
import io
import csv
import os
import json
import hmac
import hashlib
from types import SimpleNamespace
from calendar import monthrange
from datetime import date as date_type, datetime, timedelta
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Header
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy import func

from app.db.database import get_db
from app.models.employee import Employee
from app.models.leave import Leave
from app.models.payroll import PayrollLeaveAdjustment, PayrollRun, PayrollBonus, PayrollAdditionalPayment, Salary
from app.models.weekly_compensation import WeeklyCompensationRecord
from app.models.perf_eval import PerfEvaluation
from app.models.user import User
from app.constants.leave_types import (
    is_non_working_day,
    normalize_leave_type,
    get_leave_quota,
    get_annual_leave_quotas_for_year,
    ANNUAL_LEAVE_QUOTA,
    INTERN_MONTHLY_PAID_QUOTA,
    MAX_CARRY_FORWARD_DAYS,
    GRACE_PERIOD_2026_END,
    is_intern,
    is_intern_or_contractor,
    get_leave_type_label,
)
from app.services.salary_crypto import decrypt_salary, encrypt_salary, encryption_enabled


def require_payroll_passcode(
    x_payroll_passcode: Optional[str] = Header(default=None),
    passcode: Optional[str] = Query(default=None),  # query fallback for the CSV download link
):
    """Gate every payroll endpoint behind a shared passcode.

    Only the SHA-256 HASH of the passcode is stored (in the PAYROLL_PASSCODE_HASH
    env var, a sensitive secret on the production deployment) — never the passcode
    itself, so the stored value can't be reversed. Requests supply the plaintext
    passcode via the X-Payroll-Passcode header (or ?passcode= for downloads); the
    server hashes it and compares in constant time. If the hash env var is unset,
    the gate is DISABLED (dev convenience — local DBs hold no real salaries).
    """
    expected_hash = (os.getenv("PAYROLL_PASSCODE_HASH") or "").strip().lower()
    if not expected_hash:
        return
    provided = x_payroll_passcode or passcode or ""
    provided_hash = hashlib.sha256(provided.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(provided_hash, expected_hash):
        raise HTTPException(status_code=401, detail="Invalid or missing payroll passcode")


from app.services.auth_service import require_role, get_current_user
from app.services import audit_service

# Role gate + passcode applies to ALL routes on this router.
# require_role("admin") ensures identity + admin role; passcode ensures elevated authorization.
router = APIRouter(
    prefix="/api/payroll",
    tags=["payroll"],
    dependencies=[Depends(require_role("admin")), Depends(require_payroll_passcode)],
)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _working_days_in_month(month_start: date_type, month_end: date_type) -> int:
    """Count working days in the month — excludes weekends and fixed holidays."""
    count = 0
    d = month_start
    while d <= month_end:
        if not is_non_working_day(d):
            count += 1
        d += timedelta(days=1)
    return count


def _working_days_in_month_overlap(start: date_type, end: date_type, month_start: date_type, month_end: date_type) -> int:
    """Count working days (excl. weekends & fixed holidays) a leave overlaps within the month."""
    effective_start = max(start, month_start)
    effective_end = min(end, month_end)
    count = 0
    d = effective_start
    while d <= effective_end:
        if not is_non_working_day(d):
            count += 1
        d += timedelta(days=1)
    return count


def _working_dates(start: date_type, end: date_type, year: int):
    """Yield each working date (excl. weekends & fixed holidays) in [start, end] within `year`."""
    d = start
    while d <= end:
        if d.year == year and not is_non_working_day(d):
            yield d
        d += timedelta(days=1)


def _leaves_overlapping_year(leaves: list, target_year: int) -> list:
    """Return leaves whose date range touches `target_year` (excluding NULL-date placeholders)."""
    y_start = date_type(target_year, 1, 1)
    y_end = date_type(target_year, 12, 31)
    return [
        lv for lv in leaves
        if lv.start_date is not None and lv.end_date is not None
        and lv.start_date <= y_end and lv.end_date >= y_start
    ]


def compute_carry_forward_paid_balance(
    historical_leaves: list,
    target_year: int,
    employee_type: str | None = None,
    converted_to_fulltime_at=None,
    date_of_joining=None,
    created_at=None,
    prev_year_paid_quota_override: int | float | None = None,
) -> float:
    """
    Compute eligible unused Annual Paid Leave carried into `target_year` from prior years.

    Policy rules:
      • For 2027: Returns the full eligible unused 2026 Annual Paid Leave balance
        (usable during the Q1 grace period up to 31 March 2027; capped at 5 days
        afterward inside `_classify_year_leaves`).
      • For 2028+: Returns `min(unused_prev_year_paid, 5)` per Section 3.3.
      • Interns/trainees/contractors (including employees still in intern status at the
        end of `target_year - 1`) accrue monthly and have 0 carry-forward.
    """
    if target_year < 2027:
        return 0.0

    prev_year = target_year - 1
    if is_intern_or_contractor(employee_type):
        return 0.0

    intern_until = None
    if converted_to_fulltime_at is not None:
        intern_until = (
            converted_to_fulltime_at.date()
            if hasattr(converted_to_fulltime_at, "date")
            else converted_to_fulltime_at
        )
    # Still an intern for the entire prev_year -> no annual paid leave balance in prev_year
    if intern_until is not None and intern_until > date_type(prev_year, 12, 31):
        return 0.0

    prev_carry = 0.0
    if prev_year >= 2027:
        prev_carry = compute_carry_forward_paid_balance(
            historical_leaves=historical_leaves,
            target_year=prev_year,
            employee_type=employee_type,
            converted_to_fulltime_at=converted_to_fulltime_at,
            date_of_joining=date_of_joining,
            created_at=created_at,
        )

    prev_paid_quota = (
        prev_year_paid_quota_override
        if prev_year_paid_quota_override is not None
        else get_leave_quota(
            "paid",
            target_year=prev_year,
            employee_type=employee_type,
            converted_to_fulltime_at=converted_to_fulltime_at,
            date_of_joining=date_of_joining,
            created_at=created_at,
        )
    )
    prev_leaves = _leaves_overlapping_year(historical_leaves, prev_year)
    _, prev_balances = _classify_year_leaves(
        prev_leaves,
        prev_year,
        intern=False,
        intern_until=intern_until,
        paid_quota_override=prev_paid_quota,
        carry_forward_paid=prev_carry,
    )
    unused_prev = float(prev_balances.get("paid", {}).get("remaining", 0.0))
    if target_year == 2027:
        return max(0.0, unused_prev)
    return min(max(0.0, unused_prev), float(MAX_CARRY_FORWARD_DAYS))


def _classify_year_leaves(
    leaves: list,
    year: int,
    intern: bool = False,
    intern_until: date_type | None = None,
    paid_quota_override: int | float | None = None,
    carry_forward_paid: float = 0.0,
    as_of_date: date_type | None = None,
):
    """
    Apply the paid-leave entitlement to one employee's approved leaves for a calendar year.

    Walks leaves chronologically; each working day consumes its leave type's quota.
    Days within quota are PAID (no salary impact); days beyond it are UNPAID (deducted).
    A single leave may straddle the boundary (part paid, part unpaid).

    Entitlement differs by employee type & year:
      • Employees: year-aware annual quota per leave type (2026: 12/6/2; 2027+: 15/3/2),
                   plus eligible carry-forward (for 2027: 2026 unused paid balance is
                   usable during Jan 1 – Mar 31, 2027 grace period, then capped at 5 days).
      • Interns:   PAID and FLOATER leaves share a single MONTHLY allowance
                   (INTERN_MONTHLY_PAID_QUOTA = 1 working day per calendar month,
                   resetting each month); casual_sick has 0 quota (always unpaid).

    `intern_until` preserves history across an intern→full-time promotion: when set,
    PAID/FLOATER days BEFORE that date use the monthly intern rule and days ON/AFTER it
    use the annual quota — so a promotion never retroactively reclassifies leave already taken.

    Returns:
      classification: {leave_id: {"paid_dates": dict, "unpaid_dates": dict, "type": str}}
      balances:       {leave_type: {"quota": float, "used": float, "remaining": float, "period": str, ...}}
                      For interns the "paid" and "floater" balances are monthly;
                      scope_intern_monthly_balances scopes them to the month being run.
    """
    year_quotas = get_annual_leave_quotas_for_year(year)
    base_paid_quota = float(
        paid_quota_override
        if paid_quota_override is not None
        else year_quotas.get("paid", 12)
    )

    # 2026 -> 2027 one-time grace period (up to Mar 31, 2027) vs 2028+ standard carry-forward (cap 5)
    has_2026_grace = (year == 2027 and not intern and carry_forward_paid > 0)
    grace_initial = float(carry_forward_paid) if has_2026_grace else 0.0
    grace_pool = grace_initial
    grace_used = 0.0
    carried_after_grace: float | None = None
    lapsed_grace = 0.0

    # For 2028+, up to MAX_CARRY_FORWARD_DAYS carries directly into the year's paid quota
    direct_carry_forward = (
        min(float(carry_forward_paid), float(MAX_CARRY_FORWARD_DAYS))
        if (year >= 2028 and not intern and carry_forward_paid > 0)
        else 0.0
    )

    def _settle_grace_if_needed(current_day: date_type) -> None:
        nonlocal grace_pool, carried_after_grace, lapsed_grace
        if has_2026_grace and carried_after_grace is None and current_day > GRACE_PERIOD_2026_END:
            carried_after_grace = min(grace_pool, float(MAX_CARRY_FORWARD_DAYS))
            lapsed_grace = max(0.0, grace_pool - carried_after_grace)
            grace_pool = 0.0

    used: dict[str, float] = {}                       # annual usage (employees; post-promotion)
    used_paid_by_month: dict[tuple, float] = {}       # (year, month) -> intern paid+floater days used
    classification: dict[int, dict] = {}

    for leave in sorted(leaves, key=lambda lv: (lv.start_date or date_type.min, lv.id)):
        ltype = normalize_leave_type(leave.leave_type)
        paid_dates, unpaid_dates = {}, {}

        # Bypass branch for sheet-synced placeholder leaves with NULL dates
        is_half = (
            getattr(leave, "is_half_day", False)
            or getattr(leave, "leave_type", "") in ("first_half", "second_half", "half_day")
        )
        if leave.start_date is None or leave.end_date is None:
            duration = 0.5 if is_half else 1.0
            used[ltype] = used.get(ltype, 0.0) + duration
            classification[leave.id] = {"paid_dates": {}, "unpaid_dates": {}, "type": ltype}
            continue

        weight = 0.5 if is_half else 1.0
        for wd in _working_dates(leave.start_date, leave.end_date, year):
            is_intern_for_date = intern or (intern_until is not None and wd < intern_until)
            use_monthly = is_intern_for_date and ltype in ("paid", "floater")
            if use_monthly:
                # Monthly entitlement that resets each calendar month; paid and floater
                # share the single 1-day/month paid allowance for interns.
                key = (wd.year, wd.month)
                used_paid_by_month[key] = used_paid_by_month.get(key, 0.0) + weight
                excess = used_paid_by_month[key] - INTERN_MONTHLY_PAID_QUOTA
                if excess <= 0:
                    paid_dates[wd] = weight
                elif excess < weight:
                    paid_dates[wd] = weight - excess
                    unpaid_dates[wd] = excess
                else:
                    unpaid_dates[wd] = weight
            elif is_intern_for_date and ltype == "casual_sick":
                unpaid_dates[wd] = weight
            elif ltype == "paid" and has_2026_grace:
                _settle_grace_if_needed(wd)
                from_grace = 0.0
                if wd <= GRACE_PERIOD_2026_END and grace_pool > 0:
                    from_grace = min(weight, grace_pool)
                    grace_pool -= from_grace
                    grace_used += from_grace

                rem_weight = weight - from_grace
                if from_grace > 0:
                    paid_dates[wd] = paid_dates.get(wd, 0.0) + from_grace

                if rem_weight > 0:
                    effective_quota = base_paid_quota + (carried_after_grace or 0.0)
                    used["paid"] = used.get("paid", 0.0) + rem_weight
                    excess = used["paid"] - effective_quota
                    if excess <= 0:
                        paid_dates[wd] = paid_dates.get(wd, 0.0) + rem_weight
                    elif excess < rem_weight:
                        paid_dates[wd] = paid_dates.get(wd, 0.0) + (rem_weight - excess)
                        unpaid_dates[wd] = excess
                    else:
                        unpaid_dates[wd] = rem_weight
            else:
                if ltype == "paid":
                    quota = base_paid_quota + direct_carry_forward
                else:
                    quota = get_leave_quota(ltype, target_year=year)
                used[ltype] = used.get(ltype, 0.0) + weight
                excess = used[ltype] - quota
                if excess <= 0:
                    paid_dates[wd] = weight
                elif excess < weight:
                    paid_dates[wd] = weight - excess
                    unpaid_dates[wd] = excess
                else:
                    unpaid_dates[wd] = weight
        classification[leave.id] = {"paid_dates": paid_dates, "unpaid_dates": unpaid_dates, "type": ltype}

    eval_date = as_of_date or date_type(year, 12, 31)
    if has_2026_grace and eval_date > GRACE_PERIOD_2026_END:
        _settle_grace_if_needed(eval_date)

    balances = {}
    for ltype, quota in year_quotas.items():
        if intern and ltype in ("paid", "floater"):
            # Monthly shared entitlement — month-scoped figures are filled in by
            # scope_intern_monthly_balances().
            balances[ltype] = {
                "quota": INTERN_MONTHLY_PAID_QUOTA,
                "used": 0.0,
                "remaining": INTERN_MONTHLY_PAID_QUOTA,
                "period": "month",
            }
            continue

        if intern and ltype == "casual_sick":
            balances[ltype] = {
                "quota": 0.0,
                "used": used.get(ltype, 0.0),
                "remaining": 0.0,
                "period": "year",
            }
            continue

        if ltype == "paid" and has_2026_grace:
            if carried_after_grace is not None:
                total_quota = base_paid_quota + grace_used + carried_after_grace
                total_used = grace_used + used.get("paid", 0.0)
                balances[ltype] = {
                    "quota": total_quota,
                    "used": total_used,
                    "remaining": max(total_quota - total_used, 0.0),
                    "period": "year",
                    "base_quota": base_paid_quota,
                    "carry_forward": carried_after_grace,
                    "grace_2026_initial": grace_initial,
                    "grace_2026_used": grace_used,
                    "grace_2026_remaining": 0.0,
                    "grace_2026_lapsed": lapsed_grace,
                }
            else:
                # Still inside Q1 2027 grace period (on or before 31 March 2027)
                total_quota = base_paid_quota + grace_initial
                total_used = grace_used + used.get("paid", 0.0)
                balances[ltype] = {
                    "quota": total_quota,
                    "used": total_used,
                    "remaining": max(total_quota - total_used, 0.0),
                    "period": "year",
                    "base_quota": base_paid_quota,
                    "carry_forward": min(grace_pool, float(MAX_CARRY_FORWARD_DAYS)),
                    "grace_2026_initial": grace_initial,
                    "grace_2026_used": grace_used,
                    "grace_2026_remaining": grace_pool,
                    "grace_2026_lapsed": 0.0,
                }
            continue

        if ltype == "paid":
            effective_quota = base_paid_quota + direct_carry_forward
            used_days = used.get("paid", 0.0)
            entry = {
                "quota": effective_quota,
                "used": used_days,
                "remaining": max(effective_quota - used_days, 0.0),
                "period": "year",
            }
            if direct_carry_forward > 0:
                entry["base_quota"] = base_paid_quota
                entry["carry_forward"] = direct_carry_forward
            balances[ltype] = entry
            continue

        used_days = used.get(ltype, 0.0)
        balances[ltype] = {
            "quota": quota,
            "used": used_days,
            "remaining": max(quota - used_days, 0.0),
            "period": "year",
        }
    return classification, balances


def scope_intern_monthly_balances(
    balances: dict,
    classification: dict,
    month_start: date_type,
    month_end: date_type,
) -> None:
    """Populate month-scoped paid & floater balances for interns from the shared monthly pool."""
    paid_used_month = sum(
        weight
        for cls in classification.values()
        if cls["type"] in ("paid", "floater")
        for d, weight in cls["paid_dates"].items()
        if month_start <= d <= month_end
    )
    monthly_balance = {
        "quota": INTERN_MONTHLY_PAID_QUOTA,
        "used": paid_used_month,
        "remaining": max(INTERN_MONTHLY_PAID_QUOTA - paid_used_month, 0.0),
        "period": "month",
    }
    if "paid" in balances:
        balances["paid"] = dict(monthly_balance)
    if "floater" in balances:
        balances["floater"] = dict(monthly_balance)


def _month_bounds(month: str):
    """Return (month_start, month_end_inclusive) for a YYYY-MM string."""
    try:
        year, mo = int(month[:4]), int(month[5:7])
    except Exception:
        raise HTTPException(status_code=400, detail="month must be YYYY-MM")
    last_day = monthrange(year, mo)[1]
    return date_type(year, mo, 1), date_type(year, mo, last_day)


def _utc_iso(stamp) -> Optional[str]:
    """Serialize a naive UTC timestamp with an explicit 'Z'.

    The audit columns are TIMESTAMP WITHOUT TIME ZONE holding datetime.utcnow(),
    so a bare isoformat() has no offset and browsers would read it as local time
    (5h30m off in IST). The suffix makes the UTC intent unambiguous.
    """
    if stamp is None:
        return None
    return f"{stamp.isoformat()}Z"


def _normalize_name(name: Optional[str]) -> str:
    """Lower-case, collapse whitespace — used to match employees to salary rows by name."""
    return " ".join((name or "").lower().split())


def _parse_money(text: Optional[str]) -> Optional[float]:
    """Parse a stored pay string like '₹100,000' into a float. None/empty → None."""
    if text is None:
        return None
    # If it's a Fernet token that failed decryption, don't parse its digits
    if str(text).startswith("gAAAAAB"):
        return None
    cleaned = "".join(ch for ch in str(text) if ch.isdigit() or ch == ".")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _format_money(amount: Optional[float]) -> Optional[str]:
    """Format a number back into the stored '₹100,000' text form. None → None."""
    if amount is None:
        return None
    return f"₹{int(round(amount)):,}"


def _read_pay(stored: Optional[str]) -> Optional[float]:
    """Read a salary-table pay value as a float, transparently handling encryption.

    Values are encrypted at rest (Fernet, keyed by SALARY_KEY) so a raw DB SELECT
    only ever shows ciphertext. We first try to decrypt; if that fails we fall back
    to parsing legacy plaintext like '₹100,000' — this keeps reads working both
    before and during the one-time migration. With no key configured, encrypted
    values can't be read and return None (intentional).
    """
    if not stored:
        return None
    decrypted = decrypt_salary(stored)
    if decrypted is not None:
        return decrypted
    return _parse_money(stored)


def _build_employee_row(emp: Employee, approved_leaves: list, working_days: int,
                        balances: dict, saved_adjustments: dict = None,
                        base_salary: Optional[float] = None,
                        bonus_limit: float = 0.0, bonus: float = 0.0,
                        additional_payment: float = 0.0,
                        bonus_eligible: bool = True,
                        bonus_ineligible_reason: Optional[str] = None,
                        weekly_compensation: float = 0.0) -> dict:
    """
    Each leave in `approved_leaves` carries `auto_unpaid_days` (from the annual-quota
    classifier) and `days_in_month` (working days within the month).

    saved_adjustments: {leave_id: {"deduct": bool, "unpaid_days": int|None,
    "unpaid_dates": list[str]|None}} — a finalized run's snapshot / admin override.
    When present it wins over the auto classification (unpaid_dates is the most
    precise: the exact dates the admin marked unpaid). When None (live preview),
    the auto classification is used.

    base_salary: the monthly base pay to use for this employee. Passed in from the
    `salary` table (the Pay tab's source of truth). None means no salary on record.
    """
    base = base_salary or 0.0
    per_day = round(base / working_days, 2) if working_days > 0 else 0.0

    leave_rows = []
    total_deducted_days = 0

    for leave in approved_leaves:
        leave_id = leave["leave_id"]
        days = leave["days_in_month"]
        is_half_day = leave.get("is_half_day", False)
        weight = 0.5 if is_half_day else 1.0
        date_entries = leave.get("dates", [])            # [{"date", "auto_unpaid"}] for the month
        ordered_dates = [d["date"] for d in date_entries]
        auto_unpaid_set = {d["date"] for d in date_entries if d["auto_unpaid"]}

        # Resolve which specific dates are unpaid, most-precise override first.
        snap = saved_adjustments.get(leave_id) if saved_adjustments is not None else None
        if snap is not None and snap.get("unpaid_dates") is not None:
            saved_set = set(snap["unpaid_dates"])
            unpaid_set = {dt for dt in ordered_dates if dt in saved_set}
            source = "manual"
        elif snap is not None and snap.get("unpaid_days") is not None:
            # Legacy count-only override → mark the first N working days unpaid.
            val = float(snap["unpaid_days"])
            count = int(round(val / weight))
            n = max(0, min(count, len(ordered_dates)))
            unpaid_set = set(ordered_dates[:n])
            source = "manual"
        elif snap is not None:
            # Legacy boolean-only row.
            unpaid_set = set(ordered_dates) if snap.get("deduct", True) else set()
            source = "manual"
        else:
            unpaid_set = set(auto_unpaid_set)
            source = "auto"

        unpaid_days = len(unpaid_set) * weight
        paid_days = days - unpaid_days
        deduct = unpaid_days > 0
        deduction_amount = round(unpaid_days * per_day, 2)
        if unpaid_days >= days and days > 0:
            classification = "unpaid"
        elif unpaid_days == 0:
            classification = "paid"
        else:
            classification = "partial"
        total_deducted_days += unpaid_days

        # Per-date breakdown for the UI: auto suggestion + the effective choice.
        dates_out = [
            {"date": d["date"], "auto_unpaid": d["auto_unpaid"], "unpaid": d["date"] in unpaid_set}
            for d in date_entries
        ]

        leave_rows.append({
            **leave,
            "deduct": deduct,
            "paid_days": paid_days,
            "unpaid_days": unpaid_days,
            "classification": classification,
            "source": source,
            "deduction_amount": deduction_amount,
            "dates": dates_out,
        })

    total_deduction = round(total_deducted_days * per_day, 2)
    payable_days = working_days - total_deducted_days
    # Bonus is discretionary and capped at the employee's limit; additional
    # payments are free-form. Both add on top of the post-deduction salary.
    bonus_amount = round(max(0.0, min(bonus or 0.0, bonus_limit or 0.0)), 2) if bonus_eligible else 0.0
    additional_amount = round(max(0.0, additional_payment or 0.0), 2)
    weekly_comp_amount = round(max(0.0, weekly_compensation or 0.0), 2)
    final_salary = round(max(base - total_deduction, 0) + bonus_amount + additional_amount + weekly_comp_amount, 2)

    return {
        "employee_id": emp.id,
        "employee_name": emp.name,
        "avatar_url": getattr(emp, "avatar_url", None),
        "designation": emp.designation,
        "employee_type": emp.employee_type,
        "base_salary": base,
        "working_days": working_days,
        "per_day_rate": per_day,
        "leaves": leave_rows,
        "leave_balances": balances,
        "total_leave_days": sum(l["days_in_month"] for l in approved_leaves),
        "total_paid_days": sum(l["paid_days"] for l in leave_rows),
        "total_deducted_days": total_deducted_days,
        "total_deduction": total_deduction,
        "payable_days": payable_days,
        "bonus_limit": round(bonus_limit or 0.0, 2),
        "bonus": bonus_amount,
        "bonus_eligible": bonus_eligible,
        "bonus_ineligible_reason": bonus_ineligible_reason,
        "additional_payment": additional_amount,
        "weekly_compensation": weekly_comp_amount,
        "final_salary": final_salary,
    }


# ── Routes ────────────────────────────────────────────────────────────────────

@router.get("/preview")
def preview_payroll(
    month: str = Query(..., description="YYYY-MM"),
    db: Session = Depends(get_db, scope="function"),
):
    """
    Compute salary for the month from the `salary` table (the Pay tab), for every
    row there that matches an active employee. Approved leaves default to deduct=True.
    """
    month_start, month_end = _month_bounds(month)
    working_days = _working_days_in_month(month_start, month_end)
    year = month_start.year
    year_start, year_end = date_type(year, 1, 1), date_type(year, 12, 31)

    employees_by_id = {
        e.id: e
        for e in db.query(Employee).all()
    }
    employees_by_name = {
        _normalize_name(e.name): e
        for e in db.query(Employee).all()
    }

    # Monthly Pay is driven entirely from the `salary` table (the Pay tab's source
    # of truth) — an employee only reaches this run once they have a row there.
    # Rows marked Inactive there are excluded from the run.
    salary_rows = [
        s for s in db.query(Salary).order_by(Salary.id).all()
        if (s.status or "").strip().lower() != "inactive"
    ]

    # Fetch approved leaves for the calendar year (and from 2026 onward when
    # year >= 2027 so carry-forward & the 2026 Q1 grace period are computed in
    # one bulk query with zero N+1).
    fetch_start = date_type(2026, 1, 1) if year >= 2027 else year_start
    all_relevant_leaves = db.query(Leave).filter(
        Leave.status == "approved",
        (
            ((Leave.start_date <= year_end) & (Leave.end_date >= fetch_start)) |
            Leave.start_date.is_(None)
        )
    ).all()

    leaves_by_emp = {}
    hist_leaves_by_emp = {}
    for leave in all_relevant_leaves:
        if leave.start_date is not None and leave.end_date is not None:
            hist_leaves_by_emp.setdefault(leave.employee_id, []).append(leave)
            if leave.start_date <= year_end and leave.end_date >= year_start:
                leaves_by_emp.setdefault(leave.employee_id, []).append(leave)
        else:
            leaves_by_emp.setdefault(leave.employee_id, []).append(leave)

    # Check if a finalized run exists for this month
    existing_run = db.query(PayrollRun).filter(PayrollRun.month == month).first()
    saved_adjustments = {}
    if existing_run:
        adjs = db.query(PayrollLeaveAdjustment).filter(
            PayrollLeaveAdjustment.payroll_run_id == existing_run.id
        ).all()
        saved_adjustments = {
            a.leave_id: {
                "deduct": a.deduct,
                "unpaid_days": a.unpaid_days,
                "unpaid_dates": json.loads(a.unpaid_dates) if a.unpaid_dates else None,
            }
            for a in adjs
        }

    # Discretionary bonuses persisted on this run (employee_id -> amount).
    saved_bonuses = {}
    saved_additional = {}
    if existing_run:
        saved_bonuses = {
            b.employee_id: b.amount
            for b in db.query(PayrollBonus).filter(PayrollBonus.payroll_run_id == existing_run.id).all()
        }
        saved_additional = {
            a.employee_id: a.amount
            for a in db.query(PayrollAdditionalPayment).filter(PayrollAdditionalPayment.payroll_run_id == existing_run.id).all()
        }

    # Aggregated approved weekly compensation for this payroll month
    weekly_comp_query = (
        db.query(
            WeeklyCompensationRecord.employee_id,
            func.sum(
                func.coalesce(
                    WeeklyCompensationRecord.override_payout,
                    WeeklyCompensationRecord.calculated_payout
                )
            ).label("total_comp")
        )
        .filter(WeeklyCompensationRecord.payroll_month == month)
    )

    if existing_run and existing_run.status == "finalized":
        # Finalized runs only count records specifically locked to this run
        weekly_comp_query = weekly_comp_query.filter(
            WeeklyCompensationRecord.payroll_run_id == existing_run.id,
            WeeklyCompensationRecord.status == "payroll_locked",
        )
    else:
        weekly_comp_query = weekly_comp_query.filter(
            WeeklyCompensationRecord.status.in_(["approved", "payroll_locked"])
        )

    weekly_comp_rows = weekly_comp_query.group_by(WeeklyCompensationRecord.employee_id).all()
    weekly_comp_by_emp = {row.employee_id: float(row.total_comp or 0.0) for row in weekly_comp_rows}

    # Self-evaluations submitted for this payroll month (employees eligible for bonus)
    submitted_eval_emp_ids = {
        row[0]
        for row in db.query(PerfEvaluation.employee_id)
        .filter(PerfEvaluation.period == month)
        .all()
    }

    rows = []
    for salary_row in salary_rows:
        # Resolve matching active employee by employee_id first, then normalized name
        emp = None
        if getattr(salary_row, "employee_id", None):
            emp = employees_by_id.get(salary_row.employee_id)
        if emp is None:
            emp = employees_by_name.get(_normalize_name(salary_row.full_name))
            if emp and hasattr(salary_row, "employee_id") and not getattr(salary_row, "employee_id", None):
                salary_row.employee_id = emp.id
        if emp is None:
            # Orphan salary row: an Active row whose name matches no employee.
            # Show it in the run anyway (base pay decrypts to its real number,
            # or 0 if it can't be decrypted) with no leaves or bonuses. A negative
            # sentinel id keeps it distinct on the frontend and can never collide
            # with a real employee id. To drop it from the run, an admin marks the
            # row Inactive on the Pay tab (Inactive rows are excluded above).
            orphan_base = _read_pay(salary_row.base_pay_monthly) or 0.0
            orphan_emp = SimpleNamespace(
                id=-(salary_row.id),
                name=salary_row.full_name or "(unnamed salary row)",
                designation=None,
                employee_type=salary_row.employment_type,
            )
            orphan_row = _build_employee_row(
                orphan_emp, [], working_days, {},
                None, base_salary=orphan_base,
                bonus_limit=0.0, bonus=0.0, additional_payment=0.0,
                bonus_eligible=False,
                bonus_ineligible_reason="No employee record",
            )
            orphan_row["salary_missing"] = False
            orphan_row["is_orphan"] = True
            rows.append(orphan_row)
            continue
        emp_base_salary = _read_pay(salary_row.base_pay_monthly)
        if emp_base_salary is None:
            emp_base_salary = 0.0
        # Bonus cap comes from the salary table; the granted amount (if any) is saved on the run.
        emp_bonus_limit = _read_pay(salary_row.opt_bonus_monthly) or 0.0
        emp_bonus = saved_bonuses.get(emp.id, 0.0)
        emp_additional = saved_additional.get(emp.id, 0.0)

        emp_year_leaves = leaves_by_emp.get(emp.id, [])
        emp_hist_leaves = hist_leaves_by_emp.get(emp.id, [])
        emp_is_intern = is_intern_or_contractor(emp.employee_type)
        # A promoted intern keeps the monthly rule for leave taken before the promotion.
        intern_until = emp.converted_to_fulltime_at.date() if emp.converted_to_fulltime_at else None
        emp_paid_quota = get_leave_quota(
            "paid",
            target_year=year,
            employee_type=emp.employee_type,
            converted_to_fulltime_at=emp.converted_to_fulltime_at,
            date_of_joining=getattr(emp, "date_of_joining", None),
            created_at=getattr(emp, "created_at", None),
        )
        emp_carry_forward = (
            compute_carry_forward_paid_balance(
                historical_leaves=emp_hist_leaves,
                target_year=year,
                employee_type=emp.employee_type,
                converted_to_fulltime_at=emp.converted_to_fulltime_at,
                date_of_joining=getattr(emp, "date_of_joining", None),
                created_at=getattr(emp, "created_at", None),
            )
            if year >= 2027 and not emp_is_intern
            else 0.0
        )
        classification, balances = _classify_year_leaves(
            emp_year_leaves,
            year,
            emp_is_intern,
            intern_until,
            paid_quota_override=emp_paid_quota,
            carry_forward_paid=emp_carry_forward,
            as_of_date=month_end,
        )

        # Interns' paid & floater leaves share a single monthly 1-day paid quota.
        if emp_is_intern:
            scope_intern_monthly_balances(balances, classification, month_start, month_end)

        # Build rows only for leaves that touch THIS month, scoping the auto
        # paid/unpaid day counts to the month being run.
        month_leaves = []
        for leave in sorted(emp_year_leaves, key=lambda lv: (lv.start_date or date_type.min, lv.id)):
            if leave.start_date is None or leave.end_date is None:
                continue
            if leave.start_date > month_end or leave.end_date < month_start:
                continue
            cls = classification.get(leave.id, {"paid_dates": {}, "unpaid_dates": {}})
            month_paid = [d for d in cls["paid_dates"] if month_start <= d <= month_end]
            month_unpaid = [d for d in cls["unpaid_dates"] if month_start <= d <= month_end]
            days_in_month = sum(cls["paid_dates"][d] for d in month_paid) + sum(cls["unpaid_dates"][d] for d in month_unpaid)
            if days_in_month <= 0:
                continue
            unpaid_set = set(month_unpaid)
            # Every working date of this leave within the month, with its auto paid/unpaid.
            date_entries = [
                {"date": d.isoformat(), "auto_unpaid": d in unpaid_set}
                for d in sorted(month_paid + month_unpaid)
            ]
            month_leaves.append({
                "leave_id": leave.id,
                "leave_type": leave.leave_type,
                "leave_type_label": get_leave_type_label(leave.leave_type),
                "start_date": leave.start_date.isoformat(),
                "end_date": leave.end_date.isoformat(),
                "days_in_month": days_in_month,
                "auto_unpaid_days": sum(cls["unpaid_dates"][d] for d in month_unpaid),
                "is_half_day": getattr(leave, "is_half_day", False) or leave.leave_type in ("first_half", "second_half", "half_day"),
                "dates": date_entries,
                "reason": leave.reason or "",
            })

        has_completed_eval = emp.id in submitted_eval_emp_ids
        bonus_eligible = has_completed_eval and (emp_bonus_limit > 0)
        bonus_ineligible_reason = None
        if emp_bonus_limit <= 0:
            bonus_ineligible_reason = "No bonus limit configured in salary"
        elif not has_completed_eval:
            bonus_ineligible_reason = "Self-evaluation not completed by 25th deadline"

        row = _build_employee_row(
            emp, month_leaves, working_days, balances,
            saved_adjustments if existing_run else None,
            base_salary=emp_base_salary,
            bonus_limit=emp_bonus_limit, bonus=emp_bonus,
            additional_payment=emp_additional,
            bonus_eligible=bonus_eligible,
            bonus_ineligible_reason=bonus_ineligible_reason,
            weekly_compensation=weekly_comp_by_emp.get(emp.id, 0.0),
        )
        row["salary_missing"] = emp_base_salary is None
        rows.append(row)

    # Salary-driven iteration is no longer name-sorted; restore alphabetical order.
    rows.sort(key=lambda r: (r["employee_name"] or "").lower())

    return {
        "month": month,
        "working_days": working_days,
        "annual_leave_quota": get_annual_leave_quotas_for_year(year),
        "run_status": existing_run.status if existing_run else None,
        "run_id": existing_run.id if existing_run else None,
        # Lock/unlock audit so the UI can say "finalized on X · reopened on Y".
        # A run in draft WITH a finalized_at is one that was finalized then undone.
        "finalized_at": _utc_iso(existing_run.finalized_at) if existing_run else None,
        "reopened_at": _utc_iso(existing_run.reopened_at) if existing_run else None,
        "employees": rows,
    }


class LeaveAdjustmentIn(BaseModel):
    employee_id: int
    leave_id: int
    deduct: bool
    unpaid_days: Optional[float] = None   # snapshot of unpaid working-days; preserves partial classifications
    unpaid_dates: Optional[List[str]] = None   # exact unpaid working-dates (ISO) the admin chose


class BonusIn(BaseModel):
    employee_id: int
    amount: float


class AdditionalPaymentIn(BaseModel):
    employee_id: int
    amount: float


class SavePayrollBody(BaseModel):
    month: str
    status: str = "draft"          # "draft" or "finalized"
    notes: Optional[str] = None
    adjustments: List[LeaveAdjustmentIn]
    bonuses: List[BonusIn] = []
    additional_payments: List[AdditionalPaymentIn] = []


@router.post("/save")
def save_payroll(
    body: SavePayrollBody,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    """
    Upsert a payroll run and its leave adjustments.
    Calling with status='finalized' locks the run.

    A finalized run can't be written back to draft here — that's deliberate, so a
    stray Save Draft can't silently unlock a month. Use POST /reopen to undo the
    finalize; it unlocks the run and keeps every saved figure intact.
    """
    if body.status not in ("draft", "finalized"):
        raise HTTPException(status_code=422, detail="status must be 'draft' or 'finalized'")

    month_start, month_end = _month_bounds(body.month)
    working_days = _working_days_in_month(month_start, month_end)

    run = db.query(PayrollRun).filter(PayrollRun.month == body.month).first()
    if run:
        if run.status == "finalized" and body.status != "finalized":
            raise HTTPException(
                status_code=400,
                detail="Payroll is finalized for this month. Use Undo (reopen) to unlock it before saving a draft.",
            )
        run.status = body.status
        run.working_days = working_days
        run.notes = body.notes
        run.processed_by = current_user.id
        # Delete existing adjustments + bonuses and re-insert
        db.query(PayrollLeaveAdjustment).filter(
            PayrollLeaveAdjustment.payroll_run_id == run.id
        ).delete()
        db.query(PayrollBonus).filter(
            PayrollBonus.payroll_run_id == run.id
        ).delete()
        db.query(PayrollAdditionalPayment).filter(
            PayrollAdditionalPayment.payroll_run_id == run.id
        ).delete()
    else:
        run = PayrollRun(
            month=body.month,
            status=body.status,
            working_days=working_days,
            notes=body.notes,
            processed_by=current_user.id,
        )
        db.add(run)
        db.flush()

    # Stamp the lock. Finalizing (or re-finalizing) records who locked it and clears
    # any earlier reopen marker, so the audit fields always describe the CURRENT state.
    if body.status == "finalized":
        run.finalized_at = datetime.utcnow()
        run.finalized_by = current_user.id
        run.reopened_at = None
        run.reopened_by = None

        # Lock all approved weekly compensation records for this month
        db.query(WeeklyCompensationRecord).filter(
            WeeklyCompensationRecord.payroll_month == run.month,
            WeeklyCompensationRecord.status == "approved"
        ).update({
            "is_locked": True,
            "status": "payroll_locked",
            "payroll_run_id": run.id
        }, synchronize_session=False)

    for adj in body.adjustments:
        db.add(PayrollLeaveAdjustment(
            payroll_run_id=run.id,
            employee_id=adj.employee_id,
            leave_id=adj.leave_id,
            deduct=adj.deduct,
            unpaid_days=adj.unpaid_days,
            unpaid_dates=json.dumps(adj.unpaid_dates) if adj.unpaid_dates is not None else None,
        ))

    # Persist bonuses, clamped server-side to each employee's limit (the salary
    # table's opt_bonus_monthly), matched by name. Amounts of 0 are skipped.
    emp_name_by_id = {e.id: e.name for e in db.query(Employee).all()}
    bonus_limit_by_name = {
        _normalize_name(s.full_name): (_read_pay(s.opt_bonus_monthly) or 0.0)
        for s in db.query(Salary).all()
    }
    submitted_eval_emp_ids = {
        row[0]
        for row in db.query(PerfEvaluation.employee_id)
        .filter(PerfEvaluation.period == run.month)
        .all()
    }
    for b in body.bonuses:
        if b.employee_id not in submitted_eval_emp_ids:
            continue
        limit = bonus_limit_by_name.get(_normalize_name(emp_name_by_id.get(b.employee_id, "")), 0.0)
        amount = max(0.0, min(b.amount or 0.0, limit))
        if amount <= 0:
            continue
        db.add(PayrollBonus(
            payroll_run_id=run.id,
            employee_id=b.employee_id,
            amount=round(amount, 2),
        ))

    # Persist additional payments — free-form, just clamped to be non-negative.
    for ap in body.additional_payments:
        amount = max(0.0, ap.amount or 0.0)
        if amount <= 0:
            continue
        # Orphan salary rows surface in the run with a negative sentinel id and no
        # real employee — skip any payment aimed at one so we never hit an FK error.
        if ap.employee_id not in emp_name_by_id:
            continue
        db.add(PayrollAdditionalPayment(
            payroll_run_id=run.id,
            employee_id=ap.employee_id,
            amount=round(amount, 2),
        ))

    audit_service.record(
        db,
        actor=current_user,
        action="payroll.save",
        category="Payroll",
        action_type="Updated",
        entity_type="payroll_run",
        entity_id=run.id,
        entity_name=run.month,
        summary=f"Saved payroll run for {body.month} as {body.status}",
    )

    db.commit()
    db.refresh(run)
    return {"message": f"Payroll {body.status} for {body.month}", "run_id": run.id, "status": run.status}


class ReopenPayrollBody(BaseModel):
    month: str


@router.post("/reopen")
def reopen_payroll(
    body: ReopenPayrollBody,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    """Undo a finalize: unlock the month back to draft, changing NO figures.

    This is deliberately the *only* thing it does. Every PayrollLeaveAdjustment,
    PayrollBonus and PayrollAdditionalPayment row is left exactly as saved, so the
    next Generate returns the same numbers the finalized run showed — the admin
    edits on top of them and re-finalizes. Nothing is deleted, so this is safe to
    click and safe to repeat.

    To instead throw the run away and go back to the auto-computed figures, use
    DELETE /run — that one is destructive.
    """
    run = db.query(PayrollRun).filter(PayrollRun.month == body.month).first()
    if not run:
        raise HTTPException(status_code=404, detail="No payroll run found for this month")
    if run.status != "finalized":
        raise HTTPException(
            status_code=400,
            detail=f"Payroll for {body.month} is not finalized (status: {run.status}); nothing to undo.",
        )

    run.status = "draft"
    run.reopened_at = datetime.utcnow()
    run.reopened_by = current_user.id

    # Unlock associated weekly compensation records back to approved
    db.query(WeeklyCompensationRecord).filter(
        WeeklyCompensationRecord.payroll_month == body.month,
        WeeklyCompensationRecord.is_locked == True
    ).update({
        "is_locked": False,
        "status": "approved"
    }, synchronize_session=False)
    
    audit_service.record(
        db,
        actor=current_user,
        action="payroll.reopen",
        category="Payroll",
        action_type="Updated",
        entity_type="payroll_run",
        entity_id=run.id,
        entity_name=run.month,
        summary=f"Reopened (undid finalize) payroll run for {body.month}",
    )

    db.commit()
    db.refresh(run)
    return {
        "message": f"Payroll for {body.month} reopened — adjustments kept, you can edit and re-finalize.",
        "run_id": run.id,
        "status": run.status,
        "finalized_at": _utc_iso(run.finalized_at),
        "reopened_at": _utc_iso(run.reopened_at),
    }


@router.delete("/run")
def discard_payroll_run(
    month: str = Query(..., description="YYYY-MM"),
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    """Discard a payroll run entirely — DESTRUCTIVE, and not the undo.

    Deletes the run and every adjustment / bonus / additional payment attached to
    it, so the next Generate recomputes the month purely from the auto leave
    classification and the salary table. Use this only to start a month over; use
    POST /reopen to merely unlock a finalized month.

    Children are deleted explicitly rather than trusting ON DELETE CASCADE, since
    the FK may not carry it on databases whose tables predate the current models.
    """
    run = db.query(PayrollRun).filter(PayrollRun.month == month).first()
    if not run:
        raise HTTPException(status_code=404, detail="No payroll run found for this month")

    previous_status = run.status
    deleted = {
        "adjustments": db.query(PayrollLeaveAdjustment).filter(
            PayrollLeaveAdjustment.payroll_run_id == run.id
        ).delete(),
        "bonuses": db.query(PayrollBonus).filter(
            PayrollBonus.payroll_run_id == run.id
        ).delete(),
        "additional_payments": db.query(PayrollAdditionalPayment).filter(
            PayrollAdditionalPayment.payroll_run_id == run.id
        ).delete(),
    }
    # Decouple and unlock weekly compensation records (work records are NEVER deleted)
    db.query(WeeklyCompensationRecord).filter(
        WeeklyCompensationRecord.payroll_month == month
    ).update({
        "payroll_run_id": None,
        "is_locked": False,
        "status": "approved"
    }, synchronize_session=False)

    db.delete(run)

    audit_service.record(
        db,
        actor=current_user,
        action="payroll.discard",
        category="Payroll",
        action_type="Deleted",
        entity_type="payroll_run",
        entity_id=run.id,
        entity_name=run.month,
        summary=f"Discarded payroll run for {month}",
    )

    db.commit()
    return {
        "message": f"Payroll run for {month} discarded — the month will recompute from scratch.",
        "month": month,
        "previous_status": previous_status,
        "deleted": deleted,
    }


@router.get("/runs")
def list_payroll_runs(db: Session = Depends(get_db, scope="function")):
    """List all historical payroll runs."""
    runs = db.query(PayrollRun).order_by(PayrollRun.month.desc()).all()
    return {
        "runs": [
            {
                "id": r.id,
                "month": r.month,
                "status": r.status,
                "working_days": r.working_days,
                "notes": r.notes,
                "processed_by": r.processed_by,
                "finalized_at": _utc_iso(r.finalized_at),
                "reopened_at": _utc_iso(r.reopened_at),
            }
            for r in runs
        ]
    }


@router.get("/saved")
def get_saved_payroll(
    month: str = Query(..., description="YYYY-MM"),
    db: Session = Depends(get_db, scope="function"),
):
    """Retrieve a saved/finalized payroll run with full calculations."""
    run = db.query(PayrollRun).filter(PayrollRun.month == month).first()
    if not run:
        raise HTTPException(status_code=404, detail="No payroll run found for this month")

    # Reuse preview logic with saved adjustments
    return preview_payroll(month=month, db=db)


@router.get("/export.csv")
def export_payroll_csv(
    month: str = Query(..., description="YYYY-MM"),
    db: Session = Depends(get_db, scope="function"),
):
    """Download the payroll summary as a CSV file."""
    data = preview_payroll(month=month, db=db)

    output = io.StringIO()
    output.write('\ufeff')  # UTF-8 BOM for Excel
    writer = csv.writer(output)
    writer.writerow([
        "Employee", "Designation", "Type",
        "Base Salary (₹)", f"Per Day (₹, ÷{data['working_days']})",
        "Leave Days", "Paid Days", "Unpaid (Deducted) Days", "Deduction (₹)", "Bonus (₹)", "Additional Payments (₹)", "Weekly Comp (₹)", "Final Salary (₹)", "Notes"
    ])
    for row in data["employees"]:
        writer.writerow([
            row["employee_name"],
            row["designation"] or "",
            row["employee_type"],
            row["base_salary"],
            row["per_day_rate"],
            row["total_leave_days"],
            row.get("total_paid_days", 0),
            row["total_deducted_days"],
            row["total_deduction"],
            row.get("bonus", 0),
            row.get("additional_payment", 0),
            row.get("weekly_compensation", 0),
            row["final_salary"],
            "Salary not set" if row.get("salary_missing") else "",
        ])

    output.seek(0)
    filename = f"payroll_{month}.csv"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# ── Pay: ground-truth salary records ────────────────────────────────────────────
# The "Pay" tab manages the SOURCE salary data (each employee's monthly base
# salary). Monthly Pay derives every calculation from this same value
# (Employee.base_salary_enc), so there is a single source of truth — editing a
# salary here is exactly what the Monthly Pay preview reads. Salaries are stored
# encrypted at rest; see services/salary_crypto.py.

def _salary_record(emp: Employee) -> dict:
    base = decrypt_salary(emp.base_salary_enc)
    return {
        "employee_id": emp.id,
        "employee_name": emp.name,
        "designation": emp.designation,
        "employee_type": emp.employee_type,
        "status": emp.status,
        "currency": "INR",
        "base_salary": base,
        "salary_missing": base is None,
    }


@router.get("/salaries")
def list_salaries(db: Session = Depends(get_db, scope="function")):
    """List active employees with their ground-truth monthly base salary.

    `encryption_enabled` tells the UI whether the server can persist salaries
    (SALARY_KEY configured). When False, writes are silently dropped by design,
    so the UI can warn instead of pretending a save succeeded.
    """
    employees = (
        db.query(Employee)
        .filter(Employee.status != "archived")
        .order_by(Employee.name)
        .all()
    )
    return {
        "encryption_enabled": encryption_enabled(),
        "employees": [_salary_record(emp) for emp in employees],
    }


class SalaryUpdateIn(BaseModel):
    base_salary: float


@router.put("/salaries/{employee_id}")
def update_salary(
    employee_id: int, 
    body: SalaryUpdateIn, 
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    """Set an employee's monthly base salary (the ground-truth Pay record).

    Mirrors the employee API's salary handling: the value is encrypted into
    base_salary_enc and the legacy plaintext column is left NULL.
    """
    if body.base_salary <= 0:
        raise HTTPException(status_code=422, detail="base_salary must be a positive amount")

    emp = db.query(Employee).filter(Employee.id == employee_id).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")

    if not encryption_enabled():
        # No SALARY_KEY → encrypt_salary would drop the value silently. Fail loudly.
        raise HTTPException(
            status_code=503,
            detail="Salary encryption is not configured on the server (SALARY_KEY unset); cannot store salary.",
        )

    emp.base_salary_enc = encrypt_salary(body.base_salary)
    emp.base_salary = None

    # Keep corresponding Salary table row in sync
    salary_row = None
    if getattr(Salary, "employee_id", None) is not None:
        salary_row = db.query(Salary).filter(Salary.employee_id == emp.id).first()
    if not salary_row:
        salary_row = db.query(Salary).filter(func.lower(Salary.full_name) == func.lower(emp.name)).first()
    if salary_row:
        if hasattr(salary_row, "employee_id"):
            salary_row.employee_id = emp.id
        salary_row.base_pay_monthly = emp.base_salary_enc
        salary_row.base_pay_annual = encrypt_salary(body.base_salary * 12)

    db.commit()
    db.refresh(emp)
    return _salary_record(emp)


# ── Salary table (read-only) ────────────────────────────────────────────────────
# The Pay tab surfaces the externally-managed `salary` table, which holds each
# person's actual pay (stored as text, e.g. "₹100,000"). The tab can edit a row's
# monthly pay and toggle its Active/Inactive status; Inactive rows are excluded
# from the Monthly Pay run. The masked mirror (`masked_salaries`) is left untouched.

def _salary_table_record(row: Salary) -> dict:
    # Pay columns are encrypted at rest — decrypt and re-format for display so the
    # UI shows real "₹100,000" values while the DB only ever holds ciphertext.
    return {
        "id": row.id,
        "full_name": row.full_name,
        "status": row.status,
        "employment_type": row.employment_type,
        "base_pay_annual": _format_money(_read_pay(row.base_pay_annual)),
        "optional_bonus_annual": _format_money(_read_pay(row.optional_bonus_annual)),
        "base_pay_monthly": _format_money(_read_pay(row.base_pay_monthly)),
        "opt_bonus_monthly": _format_money(_read_pay(row.opt_bonus_monthly)),
    }


def _ensure_salary_rows_for_active_employees(db: Session) -> int:
    """Back-fill a `salary` row for every active employee that lacks one.

    Monthly Pay only ever includes people who already have a salary row, so a
    newly-added employee stays invisible there until someone sets their pay. To
    avoid that, each time the Payroll page loads we make sure every active
    employee has a row, seeding it with a base monthly pay of 0 (the minimum) —
    enough to make them appear in the run; an admin then edits the real figure.

    Also self-heals duplicate rows created by legacy name changes and links employee_id.
    """
    if not encryption_enabled():
        return 0

    all_salaries = db.query(Salary).all()
    active_employees = db.query(Employee).filter(Employee.status != "archived").all()

    # 1. Deduplication / Self-healing pass:
    # If an employee has multiple salary rows, keep the row with non-zero pay and purge empty duplicates
    dedup_needed = False
    by_key = {}
    for s in all_salaries:
        key = f"id_{s.employee_id}" if getattr(s, "employee_id", None) else f"name_{_normalize_name(s.full_name)}"
        by_key.setdefault(key, []).append(s)

    for key, group in by_key.items():
        if len(group) > 1:
            def _has_pay(r):
                val = _read_pay(r.base_pay_monthly)
                return val is not None and val > 0
            group.sort(key=lambda r: (1 if _has_pay(r) else 0, r.id), reverse=True)
            for dup in group[1:]:
                if not _has_pay(dup):
                    db.delete(dup)
                    dedup_needed = True

    if dedup_needed:
        db.commit()
        all_salaries = db.query(Salary).all()

    # 2. Check for missing salary records
    existing_emp_ids = {s.employee_id for s in all_salaries if getattr(s, "employee_id", None)}
    existing_names = {_normalize_name(s.full_name) for s in all_salaries if s.full_name}

    missing = []
    for emp in active_employees:
        if emp.id in existing_emp_ids:
            continue
        if _normalize_name(emp.name) in existing_names:
            continue
        missing.append(emp)

    if not missing:
        return 0

    next_id = (db.query(func.max(Salary.id)).scalar() or 0) + 1
    zero = encrypt_salary(0)  # valid ciphertext for 0.0; decrypts back to 0.0
    seen = set()
    created = 0
    for emp in missing:
        key = _normalize_name(emp.name)
        if key in seen or emp.id in existing_emp_ids:
            continue
        seen.add(key)
        db.add(Salary(
            id=next_id,
            employee_id=emp.id,
            full_name=emp.name,
            status="Active",
            employment_type=emp.employee_type,
            base_pay_monthly=zero,
            base_pay_annual=zero,
            opt_bonus_monthly=None,
            optional_bonus_annual=None,
        ))
        next_id += 1
        created += 1

    if created:
        db.commit()
    return created


@router.get("/salary-records")
def list_salary_records(db: Session = Depends(get_db, scope="function")):
    """List every active employee, matched to their salary row where one exists.

    Matches by employee_id first, falling back to normalized name.
    Authoritatively sets employment_type and status from the Employee record.
    """
    _ensure_salary_rows_for_active_employees(db)

    employees = db.query(Employee).filter(Employee.status != "archived").order_by(Employee.name).all()
    all_salaries = db.query(Salary).order_by(Salary.id).all()

    salary_by_emp_id = {}
    salary_by_name = {}
    for s in all_salaries:
        if getattr(s, "employee_id", None):
            salary_by_emp_id[s.employee_id] = s
        if s.full_name:
            salary_by_name[_normalize_name(s.full_name)] = s

    records = []
    matched_salary_ids = set()
    for emp in employees:
        row = salary_by_emp_id.get(emp.id)
        if row is None:
            row = salary_by_name.get(_normalize_name(emp.name))

        if row is not None:
            matched_salary_ids.add(row.id)
            if hasattr(row, "employee_id") and getattr(row, "employee_id", None) != emp.id:
                row.employee_id = emp.id

            record = _salary_table_record(row)
            record["employee_id"] = emp.id
            record["avatar_url"] = emp.avatar_url
            # Authoritative HR System of Record
            record["employment_type"] = emp.employee_type
            # Payroll Active/Inactive is owned by the salary row (toggled via
            # PATCH /salary-records/{id}/status); archiving the employee forces Inactive.
            record["status"] = (
                "Inactive"
                if emp.status == "archived" or (row.status or "").strip().lower() == "inactive"
                else "Active"
            )

            # Auto-heal database record in-place
            if row.employment_type != emp.employee_type:
                row.employment_type = emp.employee_type
            if emp.status == "archived" and row.status != "Inactive":
                row.status = "Inactive"
        else:
            record = {
                "id": None,
                "employee_id": emp.id,
                "full_name": emp.name,
                "status": "Active",
                "employment_type": emp.employee_type,
                "base_pay_annual": None,
                "optional_bonus_annual": None,
                "base_pay_monthly": None,
                "opt_bonus_monthly": None,
                "avatar_url": emp.avatar_url,
            }
        records.append(record)

    for row in all_salaries:
        if row.id not in matched_salary_ids:
            orphan = _salary_table_record(row)
            orphan["employee_id"] = None
            records.append(orphan)

    return {"salaries": records}


class SalaryRecordCreateIn(BaseModel):
    employee_id: int
    base_pay_monthly: float
    opt_bonus_monthly: Optional[float] = None


@router.post("/salary-records")
def create_salary_record(
    body: SalaryRecordCreateIn, 
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    """Create a salary row for an active employee who doesn't have one yet.

    Only needed for employees the Pay tab surfaces as "unset" (no matching row
    in `salary`) — existing rows are edited via PUT below.
    """
    if body.base_pay_monthly <= 0:
        raise HTTPException(status_code=422, detail="base_pay_monthly must be a positive amount")

    if not encryption_enabled():
        raise HTTPException(
            status_code=503,
            detail="Salary encryption is not configured on the server (SALARY_KEY unset); cannot store salary.",
        )

    emp = db.query(Employee).filter(Employee.id == body.employee_id).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")

    existing_emp_ids = {s.employee_id for s in db.query(Salary).all() if getattr(s, "employee_id", None)}
    existing_names = {_normalize_name(s.full_name) for s in db.query(Salary).all() if s.full_name}
    if emp.id in existing_emp_ids or _normalize_name(emp.name) in existing_names:
        raise HTTPException(status_code=409, detail="A salary record already exists for this employee")

    max_id = db.query(func.max(Salary.id)).scalar()
    next_id = (max_id or 0) + 1

    row = Salary(
        id=next_id,
        employee_id=emp.id,
        full_name=emp.name,
        status="Active",
        employment_type=emp.employee_type,
        base_pay_monthly=encrypt_salary(body.base_pay_monthly),
        opt_bonus_monthly=encrypt_salary(body.opt_bonus_monthly) if body.opt_bonus_monthly else None,
        base_pay_annual=encrypt_salary(body.base_pay_monthly * 12),
        optional_bonus_annual=encrypt_salary(body.opt_bonus_monthly * 12) if body.opt_bonus_monthly else None,
    )
    db.add(row)

    audit_service.record(
        db,
        actor=current_user,
        action="salary_record.created",
        category="Payroll",
        action_type="Created",
        entity_type="salary",
        entity_id=row.id,
        entity_name=row.full_name,
        subject_employee_id=emp.id,
        subject_name=emp.name,
        summary=f"Created salary record for {emp.name}",
    )

    db.commit()
    db.refresh(row)
    record = _salary_table_record(row)
    record["employee_id"] = emp.id
    return record


class SalaryRecordUpdateIn(BaseModel):
    base_pay_monthly: float
    opt_bonus_monthly: Optional[float] = None


@router.put("/salary-records/{record_id}")
def update_salary_record(
    record_id: int, 
    body: SalaryRecordUpdateIn, 
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    """Edit a salary row's monthly base pay (and optional bonus).

    Amounts come in as plain numbers and are stored ENCRYPTED at rest (Fernet),
    so the DB never holds plaintext pay. A non-positive base pay is rejected;
    bonus of 0/None clears it. Requires SALARY_KEY to be configured.
    """
    if body.base_pay_monthly <= 0:
        raise HTTPException(status_code=422, detail="base_pay_monthly must be a positive amount")

    if not encryption_enabled():
        # No SALARY_KEY → encrypt_salary would silently drop the value. Fail loudly.
        raise HTTPException(
            status_code=503,
            detail="Salary encryption is not configured on the server (SALARY_KEY unset); cannot store salary.",
        )

    row = db.query(Salary).filter(Salary.id == record_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Salary record not found")

    row.base_pay_monthly = encrypt_salary(body.base_pay_monthly)
    row.opt_bonus_monthly = encrypt_salary(body.opt_bonus_monthly) if body.opt_bonus_monthly else None
    row.base_pay_annual = encrypt_salary(body.base_pay_monthly * 12)
    row.optional_bonus_annual = encrypt_salary(body.opt_bonus_monthly * 12) if body.opt_bonus_monthly else None

    # Keep Employee.base_salary_enc in sync if linked
    target_emp = None
    if getattr(row, "employee_id", None):
        target_emp = db.query(Employee).filter(Employee.id == row.employee_id).first()
    if not target_emp and row.full_name:
        target_emp = db.query(Employee).filter(func.lower(Employee.name) == func.lower(row.full_name)).first()
        if target_emp and hasattr(row, "employee_id"):
            row.employee_id = target_emp.id
    if target_emp:
        target_emp.base_salary_enc = row.base_pay_monthly

    db.commit()
    db.refresh(row)
    return _salary_table_record(row)


class SalaryStatusIn(BaseModel):
    status: str   # "Active" or "Inactive"


@router.patch("/salary-records/{record_id}/status")
def set_salary_record_status(
    record_id: int, 
    body: SalaryStatusIn, 
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    """Toggle a salary row Active/Inactive. Inactive rows drop out of Monthly Pay."""
    normalized = (body.status or "").strip().lower()
    if normalized not in ("active", "inactive"):
        raise HTTPException(status_code=422, detail="status must be 'Active' or 'Inactive'")

    row = db.query(Salary).filter(Salary.id == record_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Salary record not found")

    row.status = "Active" if normalized == "active" else "Inactive"
    
    audit_service.record(
        db,
        actor=current_user,
        action="salary_record.status_updated",
        category="Payroll",
        action_type="Updated",
        entity_type="salary",
        entity_id=row.id,
        entity_name=row.full_name,
        summary=f"Changed salary record status to {row.status} for {row.full_name}",
    )

    db.commit()
    db.refresh(row)
    return _salary_table_record(row)
