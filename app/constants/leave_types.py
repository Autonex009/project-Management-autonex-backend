from datetime import date, timedelta, datetime, timezone

LEAVE_TYPE_CHOICES = ("paid", "casual_sick", "floater", "half_day", "first_half", "second_half")

LEAVE_TYPE_LABELS = {
    "paid": "Paid Leave",
    "casual_sick": "Casual/Sick Leave",
    "floater": "Floater Leave",
    "half_day": "Half-Day Leave",
    "first_half": "First Half-Day Leave",
    "second_half": "Second Half-Day Leave",
}

# Legacy values are still accepted so existing records continue to sync safely.
LEGACY_LEAVE_TYPE_ALIASES = {
    "vacation": "paid",
    "casual": "casual_sick",
    "sick": "casual_sick",
    "personal": "floater",
    "emergency": "floater",
    "half_day": "paid",
    "first_half": "paid",
    "second_half": "paid",
}

RAZORPAY_LEAVE_TYPE_IDS = {
    "paid": 0,
    "casual_sick": 1,
    "floater": 2,
}


# ── Annual paid-leave entitlement (per employee, per calendar year) ─────────
# Razorpay exposes no leave-balance API, so the entitlement is defined here and
# the remaining balance is computed locally as: quota − working-days already used
# (from approved leaves). A leave consumes its own type's balance; once a type's
# balance for the year is exhausted, further days of that type are treated as
# UNPAID leave (salary is deducted per working day).
#
# 2026 Policy: 12 Paid, 6 Casual/Sick (combined), 2 Floater.
# 2027 Policy (Effective 01/01/2027): 15 Paid, 3 Sick, 2 Floater.
ANNUAL_LEAVE_QUOTA_2026 = {
    "paid": 12,
    "casual_sick": 6,
    "floater": 2,
}

ANNUAL_LEAVE_QUOTA_2027 = {
    "paid": 15,
    "casual_sick": 3,
    "floater": 2,
}

# Legacy default mapping (2026 baseline) retained for backwards-compatible
# callers that do not pass a target year.
ANNUAL_LEAVE_QUOTA = ANNUAL_LEAVE_QUOTA_2026

ANNUAL_LEAVE_QUOTA_BY_YEAR: dict[int, dict[str, int]] = {
    2026: ANNUAL_LEAVE_QUOTA_2026,
    2027: ANNUAL_LEAVE_QUOTA_2027,
}

# ── Carry-forward & 2026 Grace Period Rules (2027 Policy Section 3) ────────
# • Up to 5 unused Annual Paid Leave days may carry forward to the next year.
# • One-time 2026 grace period: eligible unused 2026 Annual Paid Leave may be
#   utilised up to 31 March 2027; after that, max 5 remaining 2026 days carry
#   forward into 2027 and any excess lapses.
# • Sick Leave and Floater Leave never carry forward and lapse at year-end.
MAX_CARRY_FORWARD_DAYS = 5
GRACE_PERIOD_2026_END = date(2027, 3, 31)
SICK_LEAVE_2027_START = date(2027, 1, 1)


def get_annual_leave_quotas_for_year(year: int | None = None) -> dict[str, int]:
    """Return the annual leave quota dictionary applicable to `year`."""
    if year is None:
        return ANNUAL_LEAVE_QUOTA
    if year in ANNUAL_LEAVE_QUOTA_BY_YEAR:
        return ANNUAL_LEAVE_QUOTA_BY_YEAR[year]
    if year >= 2027:
        return ANNUAL_LEAVE_QUOTA_2027
    return ANNUAL_LEAVE_QUOTA_2026


# ── Intern / Trainee paid-leave entitlement ──────────────────────────
# Interns/Trainees accrue paid leave MONTHLY, not annually: 1 paid working-day per
# calendar month (resets each month), shared across BOTH Paid Leave and
# Floater Leave. Taking 1 Paid OR 1 Floater as paid consumes the month's
# allowance; any further days (Paid or Floater) in the same month become
# UNPAID. Casual/Sick leave quota is 0 (always UNPAID).
INTERN_EMPLOYEE_TYPE = "Intern"
INTERN_MONTHLY_PAID_QUOTA = 1


def is_intern(employee_type: str | None) -> bool:
    """True if the employee_type denotes an intern or trainee (case/space-insensitive)."""
    return (employee_type or "").strip().lower() in ("intern", "trainee")


def is_contractor(employee_type: str | None) -> bool:
    """True if the employee_type denotes a contractor/contract employee (case/space-insensitive)."""
    val = (employee_type or "").strip().lower()
    return val in ("contractor", "contract")


def is_intern_or_contractor(employee_type: str | None) -> bool:
    """True if the employee_type denotes an intern or a contractor."""
    return is_intern(employee_type) or is_contractor(employee_type)


def normalize_leave_type(leave_type: str) -> str:
    normalized = (leave_type or "").strip().lower().replace("-", "_").replace(" ", "_")
    return LEGACY_LEAVE_TYPE_ALIASES.get(normalized, normalized)


def get_leave_type_label(leave_type: str) -> str:
    raw = (leave_type or "").strip().lower().replace("-", "_").replace(" ", "_")
    if raw in LEAVE_TYPE_LABELS:
        return LEAVE_TYPE_LABELS[raw]
    normalized = normalize_leave_type(leave_type)
    return LEAVE_TYPE_LABELS.get(normalized, normalized.replace("_", " ").title())


def compute_prorated_paid_leave_quota(
    target_year: int,
    employee_type: str | None,
    converted_to_fulltime_at: datetime | date | str | None = None,
    date_of_joining: date | datetime | str | None = None,
    created_at: datetime | date | str | None = None,
) -> int:
    """
    Computes authoritative annual paid leave quota for an employee in target_year.

    Entitlement Rules:
      1. Interns / Trainees / Contractors accrue monthly (1 leave / month).
      2. Full-time employees:
         • Priority 1: converted_to_fulltime_at (promoted interns)
         • Priority 2: date_of_joining (direct full-time hires)
         • Priority 3: created_at (backup from signup acceptance)
      3. Multi-year Safety:
         • Base annual quota is 12 for 2026 and 15 for 2027+.
         • start_year < target_year  -> full annual quota for target_year
         • start_year == target_year -> round(annual_quota * remaining_months / 12), min 1
         • start_year > target_year  -> 0 days (future employee)
    """
    if is_intern_or_contractor(employee_type):
        return INTERN_MONTHLY_PAID_QUOTA

    annual_paid_quota = get_annual_leave_quotas_for_year(target_year).get("paid", 12)

    def _parse_to_ist_date(val: datetime | date | str | None) -> date | None:
        if val is None:
            return None
        if isinstance(val, str):
            clean = val.split("T")[0].strip()
            if not clean or clean.lower() in ("none", "null", ""):
                return None
            try:
                return date.fromisoformat(clean)
            except Exception:
                return None
        if isinstance(val, datetime):
            ist = timezone(timedelta(hours=5, minutes=30))
            if val.tzinfo is None:
                val = val.replace(tzinfo=timezone.utc)
            return val.astimezone(ist).date()
        if isinstance(val, date):
            return val
        return None

    effective_start = (
        _parse_to_ist_date(converted_to_fulltime_at)
        or _parse_to_ist_date(date_of_joining)
        or _parse_to_ist_date(created_at)
    )

    if not effective_start:
        return annual_paid_quota

    if effective_start.year < target_year:
        return annual_paid_quota
    elif effective_start.year == target_year:
        remaining_months = 12 - effective_start.month + 1
        prorated = round(annual_paid_quota * remaining_months / 12)
        return max(1, min(annual_paid_quota, prorated))
    else:
        return 0


def get_leave_quota(
    leave_type: str,
    target_year: int | None = None,
    employee_type: str | None = None,
    converted_to_fulltime_at: datetime | date | str | None = None,
    date_of_joining: date | datetime | str | None = None,
    created_at: datetime | date | str | None = None,
    custom_paid_quota: int | None = None,
) -> int:
    """
    Unified authoritative source of truth for ALL leave quotas across the system.

    Entitlement Logic:
      1. Paid Leave:
         • If custom_paid_quota is explicitly provided, respect it.
         • Interns / trainees / contractors get INTERN_MONTHLY_PAID_QUOTA (1/month).
         • If target_year is provided, computes dynamic prorated quota based on
           precedence: converted_to_fulltime_at > date_of_joining > created_at.
         • Otherwise, returns base annual quota for target_year (12 in 2026, 15 in 2027+).
      2. Casual/Sick Leave:
         • Interns / trainees / contractors get 0.
         • Full-time employees get 6 in 2026, 3 in 2027+.
      3. Floater Leave:
         • Interns / trainees / contractors share INTERN_MONTHLY_PAID_QUOTA (1/month) with Paid Leave.
         • Full-time employees get standard annual quota (2).
      4. Unknown / Other:
         • 0 (always unpaid).
    """
    norm = normalize_leave_type(leave_type)
    year_quotas = get_annual_leave_quotas_for_year(target_year)

    if norm == "paid":
        if custom_paid_quota is not None:
            return custom_paid_quota
        if is_intern_or_contractor(employee_type):
            return INTERN_MONTHLY_PAID_QUOTA
        if target_year is not None:
            return compute_prorated_paid_leave_quota(
                target_year=target_year,
                employee_type=employee_type,
                converted_to_fulltime_at=converted_to_fulltime_at,
                date_of_joining=date_of_joining,
                created_at=created_at,
            )
        return year_quotas.get("paid", 12)

    if norm == "floater" and is_intern_or_contractor(employee_type):
        return INTERN_MONTHLY_PAID_QUOTA

    if norm == "casual_sick" and is_intern_or_contractor(employee_type):
        return 0

    return year_quotas.get(norm, 0)


# ── Approved floater holiday dates (2026 & 2027) ────────────────────
# Employees may only apply Floater Leave on these specific dates.
FLOATER_DATE_NAMES_2026: dict[date, str] = {
    date(2026, 1, 14): "Pongal / Makar Sankranti",
    date(2026, 1, 23): "Vasant Panchami",
    date(2026, 2, 15): "Maha Shivratri",
    date(2026, 2, 19): "Shivaji Jayanti",
    date(2026, 3, 19): "Ugadi / Gudi Padwa",
    date(2026, 3, 21): "Ramzan Eid",
    date(2026, 3, 31): "Mahavir Jayanti",
    date(2026, 4, 3): "Good Friday",
    date(2026, 4, 14): "Ambedkar Jayanti",
    date(2026, 5, 27): "Bakrid",
    date(2026, 8, 15): "Independence Day",
    date(2026, 8, 26): "Onam",
    date(2026, 8, 28): "Raksha Bandhan",
    date(2026, 9, 4): "Janmashtami",
    date(2026, 10, 20): "Dussehra",
    date(2026, 11, 8): "Diwali",
    date(2026, 11, 11): "Bhai Duj",
    date(2026, 11, 24): "Guru Nanak Jayanti",
    date(2026, 12, 23): "Hazarat Ali's Birthday",
}

FLOATER_DATE_NAMES_2027: dict[date, str] = {
    date(2027, 1, 14): "Makar Sankranti",
    date(2027, 1, 15): "Pongal",
    date(2027, 2, 11): "Vasant Panchami",
    date(2027, 2, 19): "Chhatrapati Shivaji Maharaj Jayanti",
    date(2027, 3, 6): "Maha Shivratri",
    date(2027, 3, 22): "Holi",
    date(2027, 3, 26): "Good Friday",
    date(2027, 4, 7): "Gudi Padwa",
    date(2027, 4, 14): "Dr. Babasaheb Ambedkar Jayanti",
    date(2027, 4, 19): "Mahavir Jayanti",
    date(2027, 5, 17): "Bakrid / Eid al-Adha",
    date(2027, 6, 16): "Muharram / Ashura",
    date(2027, 8, 17): "Raksha Bandhan",
    date(2027, 8, 25): "Janmashtami",
    date(2027, 9, 12): "Onam",
    date(2027, 10, 9): "Dussehra",
    date(2027, 10, 31): "Bhai Dooj",
    date(2027, 11, 14): "Guru Nanak Jayanti",
    date(2027, 12, 12): "Hazarat Ali's Birthday",
}

FLOATER_DATES_2026: frozenset[date] = frozenset(FLOATER_DATE_NAMES_2026.keys())
FLOATER_DATES_2027: frozenset[date] = frozenset(FLOATER_DATE_NAMES_2027.keys())

# Fixed public holidays (2026 & 2027) — not leave, just informational
FIXED_HOLIDAY_NAMES_2026: dict[date, str] = {
    date(2026, 1, 1): "New Year's Day",
    date(2026, 1, 26): "Republic Day",
    date(2026, 3, 4): "Holi",
    date(2026, 5, 1): "Maharashtra Day",
    date(2026, 6, 26): "Muharram",
    date(2026, 9, 14): "Ganesh Chaturthi",
    date(2026, 10, 2): "Mahatma Gandhi Jayanti",
    date(2026, 11, 9): "Govardhan Puja",
    date(2026, 12, 25): "Christmas",
}

FIXED_HOLIDAY_NAMES_2027: dict[date, str] = {
    date(2027, 1, 1): "New Year's Day",
    date(2027, 1, 26): "Republic Day",
    date(2027, 3, 10): "Ramzan Eid / Id-ul-Fitr",
    date(2027, 9, 14): "Ganesh Visarjan / Anant Chaturdashi",
    date(2027, 10, 29): "Diwali (Lakshmi Puja)",
}

FIXED_HOLIDAYS_2026: frozenset[date] = frozenset(FIXED_HOLIDAY_NAMES_2026.keys())
FIXED_HOLIDAYS_2027: frozenset[date] = frozenset(FIXED_HOLIDAY_NAMES_2027.keys())

FLOATER_DATES_BY_YEAR: dict[int, frozenset[date]] = {
    2026: FLOATER_DATES_2026,
    2027: FLOATER_DATES_2027,
}

FIXED_HOLIDAYS_BY_YEAR: dict[int, frozenset[date]] = {
    2026: FIXED_HOLIDAYS_2026,
    2027: FIXED_HOLIDAYS_2027,
}

FIXED_HOLIDAY_NAMES: dict[date, str] = {
    **FIXED_HOLIDAY_NAMES_2026,
    **FIXED_HOLIDAY_NAMES_2027,
}

FLOATER_DATE_NAMES: dict[date, str] = {
    **FLOATER_DATE_NAMES_2026,
    **FLOATER_DATE_NAMES_2027,
}


def get_fixed_holiday_name(d: date) -> str:
    return FIXED_HOLIDAY_NAMES.get(d, f"Holiday ({d.isoformat()})")


def get_floater_date_name(d: date) -> str:
    return FLOATER_DATE_NAMES.get(d, f"Floater ({d.isoformat()})")


def get_floater_dates_for_year(year: int) -> frozenset[date]:
    return FLOATER_DATES_BY_YEAR.get(year, frozenset())


def is_valid_floater_date(d: date) -> bool:
    return d in get_floater_dates_for_year(d.year)


def get_fixed_holidays_for_year(year: int) -> frozenset[date]:
    return FIXED_HOLIDAYS_BY_YEAR.get(year, frozenset())


def is_fixed_holiday(d: date) -> bool:
    return d in get_fixed_holidays_for_year(d.year)


def is_weekend(d: date) -> bool:
    return d.weekday() >= 5  # 5 = Saturday, 6 = Sunday


def is_non_working_day(d: date) -> bool:
    # Payroll treats fixed public holidays as WORKING days (they are paid days, not
    # days off the salary divisor), so only weekends are non-working here. Leave-day
    # counting in app/api/leaves.py still excludes holidays separately.
    return is_weekend(d)


def get_working_days_count(start_date: date, end_date: date, is_half_day: bool = False) -> int | float:
    """Calculate the number of working days in [start_date, end_date], excluding weekends and fixed public holidays."""
    if not start_date or not end_date or end_date < start_date:
        return 0
    count = 0
    curr = start_date
    while curr <= end_date:
        if not is_weekend(curr) and not is_fixed_holiday(curr):
            count += 1
        curr += timedelta(days=1)
    if is_half_day:
        return 0.5 if count > 0 else 0
    return count
