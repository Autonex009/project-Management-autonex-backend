from datetime import date, datetime, time, timedelta
from typing import Optional, Any, Dict, Tuple, List

from sqlalchemy import or_
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from dateutil.relativedelta import relativedelta

from app.constants.badges_catalog import BADGE_CATALOG, VALID_BADGE_CODES
from app.models.employee_badge import EmployeeBadge, EmployeeBadgeLog


def _end_of_day(d: date) -> datetime:
    return datetime.combine(d, time(23, 59, 59))


def default_expires_at(
    badge_code: str,
    period_end: Optional[date],
) -> Optional[datetime]:
    """Compute expires_at from catalog rules when caller does not pass one."""
    info = BADGE_CATALOG.get(badge_code)
    if not info or not info["expires"]:
        return None
    if period_end is None:
        return None
    return _end_of_day(period_end)


def _write_log(
    db: Session,
    *,
    employee_badge_id: Optional[int],
    employee_id: int,
    badge_code: str,
    action: str,
    period_start: Optional[date],
    period_end: Optional[date],
    details: Optional[dict[str, Any]],
    actor_id: Optional[int],
) -> EmployeeBadgeLog:
    log = EmployeeBadgeLog(
        employee_badge_id=employee_badge_id,
        employee_id=employee_id,
        badge_code=badge_code,
        action=action,
        period_start=period_start,
        period_end=period_end,
        details=details,
        actor_id=actor_id,
    )
    db.add(log)
    return log


def award_badge(
    db: Session,
    *,
    employee_id: int,
    badge_code: str,
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    expires_at: Optional[datetime] = None,
    meta: Optional[dict[str, Any]] = None,
    actor_id: Optional[int] = None,
) -> Optional[EmployeeBadge]:
    """
    Award a badge if not already awarded for the same period.
    Returns the new row, or None if duplicate / invalid code.
    """
    if badge_code not in VALID_BADGE_CODES:
        return None

    if expires_at is None:
        expires_at = default_expires_at(badge_code, period_end)

    existing = (
        db.query(EmployeeBadge)
        .filter(
            EmployeeBadge.employee_id == employee_id,
            EmployeeBadge.badge_code == badge_code,
            EmployeeBadge.period_start == period_start,
            EmployeeBadge.period_end == period_end,
        )
        .first()
    )
    if existing:
        return None

    badge = EmployeeBadge(
        employee_id=employee_id,
        badge_code=badge_code,
        period_start=period_start,
        period_end=period_end,
        expires_at=expires_at,
        status="active",
        awarded_by=actor_id,
        meta=meta,
    )
    db.add(badge)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return None

    _write_log(
        db,
        employee_badge_id=badge.id,
        employee_id=employee_id,
        badge_code=badge_code,
        action="awarded",
        period_start=period_start,
        period_end=period_end,
        details=meta,
        actor_id=actor_id,
    )
    return badge


# =====================================================================
# Week / Month helpers  (unchanged)
# =====================================================================

def get_week_range(reference: date) -> Tuple[date, date]:
    """Return (monday, sunday) of the week containing reference."""
    start = reference - timedelta(days=reference.weekday())
    end = start + timedelta(days=6)
    return start, end


def get_previous_week_range(today: Optional[date] = None) -> Tuple[date, date]:
    today = today or date.today()
    this_monday, _ = get_week_range(today)
    prev_monday = this_monday - timedelta(days=7)
    prev_sunday = prev_monday + timedelta(days=6)
    return prev_monday, prev_sunday


def get_previous_month_range(today: Optional[date] = None) -> Tuple[date, date]:
    today = today or date.today()
    first_of_this_month = today.replace(day=1)
    last_of_prev_month = first_of_this_month - timedelta(days=1)
    first_of_prev_month = last_of_prev_month.replace(day=1)
    return first_of_prev_month, last_of_prev_month


# =====================================================================
# NEW / UPDATED expiry logic
# =====================================================================

# Codes that are week-scoped
WEEKLY_CODES = {
    "hrs_50_week",
    "weekly_top_1",
    "weekly_top_2",
    "weekly_top_3",
}

# Codes that are month-scoped
MONTHLY_CODES = {
    "hrs_200_month",
    "monthly_top_1",
    "monthly_top_2",
    "monthly_top_3",
}

# Codes that never expire (tenure / yearly)
NEVER_EXPIRE_CODES = {
    "tenure_3_months",
    "tenure_6_months",
    "yearly_milestone",
}


def expire_due_badges(db: Session, now: Optional[datetime] = None) -> int:
    """
    1. Classic time-based expiry (expires_at <= now)
    2. Force-expire any week/month badge that does NOT belong to
       the *previous* week / *previous* month.

    Tenure & yearly badges are left untouched.
    Returns total number of badges that changed status to "expired".
    """
    now = now or datetime.utcnow()
    today = now.date()

    prev_week_start, prev_week_end = get_previous_week_range(today)
    prev_month_start, prev_month_end = get_previous_month_range(today)

    count = 0

    # ------------------------------------------------------------------
    # A. Classic expires_at based expiry
    # ------------------------------------------------------------------
    due = (
        db.query(EmployeeBadge)
        .filter(
            EmployeeBadge.status == "active",
            EmployeeBadge.expires_at.isnot(None),
            EmployeeBadge.expires_at <= now,
        )
        .all()
    )
    for badge in due:
        badge.status = "expired"
        _write_log(
            db,
            employee_badge_id=badge.id,
            employee_id=badge.employee_id,
            badge_code=badge.badge_code,
            action="expired",
            period_start=badge.period_start,
            period_end=badge.period_end,
            details={
                "reason": "expires_at_passed",
                "expires_at": badge.expires_at.isoformat() if badge.expires_at else None,
            },
            actor_id=None,
        )
        count += 1

    # ------------------------------------------------------------------
    # B. Force-expire week/month badges that are NOT the previous period
    # ------------------------------------------------------------------
    active_period_badges = (
        db.query(EmployeeBadge)
        .filter(
            EmployeeBadge.status == "active",
            EmployeeBadge.badge_code.in_(WEEKLY_CODES | MONTHLY_CODES),
        )
        .all()
    )

    for badge in active_period_badges:
        code = badge.badge_code
        p_start = badge.period_start
        p_end = badge.period_end

        should_expire = False
        reason = None

        if code in WEEKLY_CODES:
            if p_start != prev_week_start or p_end != prev_week_end:
                should_expire = True
                reason = "not_previous_week"

        elif code in MONTHLY_CODES:
            if p_start != prev_month_start or p_end != prev_month_end:
                should_expire = True
                reason = "not_previous_month"

        if should_expire:
            badge.status = "expired"
            _write_log(
                db,
                employee_badge_id=badge.id,
                employee_id=badge.employee_id,
                badge_code=badge.badge_code,
                action="expired",
                period_start=badge.period_start,
                period_end=badge.period_end,
                details={
                    "reason": reason,
                    "prev_week": f"{prev_week_start} → {prev_week_end}",
                    "prev_month": f"{prev_month_start} → {prev_month_end}",
                },
                actor_id=None,
            )
            count += 1

    return count


def revoke_badge(
    db: Session,
    badge: EmployeeBadge,
    *,
    actor_id: Optional[int] = None,
) -> EmployeeBadge:
    if badge.status == "revoked":
        return badge
    badge.status = "revoked"
    _write_log(
        db,
        employee_badge_id=badge.id,
        employee_id=badge.employee_id,
        badge_code=badge.badge_code,
        action="revoked",
        period_start=badge.period_start,
        period_end=badge.period_end,
        details=None,
        actor_id=actor_id,
    )
    return badge


# =====================================================================
# Weekly badges (50 hrs + top 1/2/3)
# =====================================================================

def award_weekly_badges(
    db: Session,
    week_start: date,
    week_end: date,
    ranked_hours: List[dict],
    target_employee_id: Optional[int] = None,
) -> int:
    """
    Award hrs_50_week + weekly_top_1/2/3 using the *true* global ranking.

    With `target_employee_id`, only that person's hours badge is considered. Ranks belong to
    the scheduled job: awarding them again after one person's sync could give two a "top 1".
    """
    # Expire everything that is no longer the previous week *before* awarding
    expire_due_badges(db)

    next_week_end = week_end + timedelta(days=7)
    expires_at = _end_of_day(next_week_end)
    awarded = 0

    # 50-hour threshold
    for entry in ranked_hours:
        emp_id = entry.get("employee_id")
        hours = entry.get("hours", 0)
        if target_employee_id is not None and emp_id != target_employee_id:
            continue
        if emp_id and hours >= 50:
            if award_badge(
                db,
                employee_id=emp_id,
                badge_code="hrs_50_week",
                period_start=week_start,
                period_end=week_end,
                expires_at=expires_at,
                meta={
                    "hours": hours,
                    "user_email": entry.get("user_email"),
                },
            ):
                awarded += 1

    if target_employee_id is not None:
        return awarded

    # True top 1 / 2 / 3
    for rank, entry in enumerate(ranked_hours[:3], start=1):
        emp_id = entry.get("employee_id")
        if not emp_id:
            continue
        if award_badge(
            db,
            employee_id=emp_id,
            badge_code=f"weekly_top_{rank}",
            period_start=week_start,
            period_end=week_end,
            expires_at=expires_at,
            meta={
                "hours": entry.get("hours"),
                "rank": rank,
                "user_email": entry.get("user_email"),
            },
        ):
            awarded += 1

    return awarded


# =====================================================================
# Monthly badges (200 hrs + top 1/2/3)
# =====================================================================

def award_monthly_badges(
    db: Session,
    month_start: date,
    month_end: date,
    ranked_hours: List[dict],
    target_employee_id: Optional[int] = None,
) -> int:
    """
    Award hrs_200_month + monthly_top_1/2/3 using the *true* global ranking.

    With `target_employee_id`, only that person's hours badge is considered. Ranks belong to
    the scheduled job: awarding them again after one person's sync could give two a "top 1".
    """
    # Expire everything that is no longer the previous month *before* awarding
    expire_due_badges(db)

    next_month_start = month_end + timedelta(days=1)
    if next_month_start.month == 12:
        next_month_end = date(next_month_start.year + 1, 1, 1) - timedelta(days=1)
    else:
        next_month_end = (
            date(next_month_start.year, next_month_start.month + 1, 1) - timedelta(days=1)
        )

    expires_at = _end_of_day(next_month_end)
    awarded = 0

    # 200-hour threshold
    for entry in ranked_hours:
        emp_id = entry.get("employee_id")
        hours = entry.get("hours", 0)
        if target_employee_id is not None and emp_id != target_employee_id:
            continue
        if emp_id and hours >= 200:
            if award_badge(
                db,
                employee_id=emp_id,
                badge_code="hrs_200_month",
                period_start=month_start,
                period_end=month_end,
                expires_at=expires_at,
                meta={
                    "hours": hours,
                    "user_email": entry.get("user_email"),
                },
            ):
                awarded += 1

    if target_employee_id is not None:
        return awarded

    # True top 1 / 2 / 3
    for rank, entry in enumerate(ranked_hours[:3], start=1):
        emp_id = entry.get("employee_id")
        if not emp_id:
            continue
        if award_badge(
            db,
            employee_id=emp_id,
            badge_code=f"monthly_top_{rank}",
            period_start=month_start,
            period_end=month_end,
            expires_at=expires_at,
            meta={
                "hours": entry.get("hours"),
                "rank": rank,
                "user_email": entry.get("user_email"),
            },
        ):
            awarded += 1

    return awarded


# =====================================================================
# Tenure badges (3 months / 6 months) – STRICTLY based on date_of_joining
# =====================================================================

def award_tenure_badges(
    db: Session,
    today: Optional[date] = None,
    target_employee_id: Optional[int] = None,
) -> int:
    """
    Award tenure_3_months and tenure_6_months based STRICTLY on employee.date_of_joining.
    If date_of_joining is None, no tenure badge is awarded (ZERO fallback to created_at).
    These are one-time and never expire.
    """
    from app.models.employee import Employee

    today = today or date.today()
    awarded = 0

    query = db.query(Employee).filter(Employee.date_of_joining.isnot(None))
    if target_employee_id is not None:
        query = query.filter(Employee.id == target_employee_id)

    employees = query.all()

    for emp in employees:
        join = emp.date_of_joining
        if not join:
            continue

        months = (today.year - join.year) * 12 + (today.month - join.month)
        if today.day < join.day:
            months -= 1

        if months >= 3:
            if award_badge(
                db,
                employee_id=emp.id,
                badge_code="tenure_3_months",
                period_start=None,
                period_end=None,
                expires_at=None,
                meta={
                    "based_on": "date_of_joining",
                    "join_date": join.isoformat(),
                    "months": months,
                },
            ):
                awarded += 1

        if months >= 6:
            if award_badge(
                db,
                employee_id=emp.id,
                badge_code="tenure_6_months",
                period_start=None,
                period_end=None,
                expires_at=None,
                meta={
                    "based_on": "date_of_joining",
                    "join_date": join.isoformat(),
                    "months": months,
                },
            ):
                awarded += 1

    return awarded


# =====================================================================
# Yearly milestone – one badge per completed year (STRICTLY date_of_joining)
# =====================================================================

def award_yearly_milestones(
    db: Session,
    today: Optional[date] = None,
    target_employee_id: Optional[int] = None,
) -> int:
    """
    Award one 'yearly_milestone' badge for every completed year
    based STRICTLY on employee.date_of_joining.
    If date_of_joining is None, no yearly milestone badge is awarded (ZERO fallback to created_at).
    """
    from app.models.employee import Employee

    today = today or date.today()
    awarded = 0

    query = db.query(Employee).filter(Employee.date_of_joining.isnot(None))
    if target_employee_id is not None:
        query = query.filter(Employee.id == target_employee_id)

    employees = query.all()

    for emp in employees:
        join = emp.date_of_joining
        if not join:
            continue

        years = today.year - join.year
        if (today.month, today.day) < (join.month, join.day):
            years -= 1

        if years <= 0:
            continue

        # Award one badge per completed year (idempotent via unique constraint)
        for y in range(1, years + 1):
            anniversary = join.replace(year=join.year + y)
            if award_badge(
                db,
                employee_id=emp.id,
                badge_code="yearly_milestone",
                period_start=anniversary,
                period_end=anniversary,
                expires_at=None,          # never expires
                meta={
                    "based_on": "date_of_joining",
                    "year_number": y,
                    "join_date": join.isoformat(),
                },
            ):
                awarded += 1

    return awarded


def recalculate_employee_milestones_async(employee_id: int) -> None:
    """Async background task to re-evaluate tenure and yearly milestone badges for a single employee using a fresh DB session."""
    from app.db.database import SessionLocal
    from app.utils.business_time import today_ist
    from app.models.employee import Employee
    from app.models.employee_badge import EmployeeBadge
    import logging

    logger = logging.getLogger(__name__)
    db = SessionLocal()
    try:
        emp = db.query(Employee).filter(Employee.id == employee_id).first()
        if not emp or not emp.date_of_joining:
            # Purge any old tenure/milestone badges if employee has NO date_of_joining
            db.query(EmployeeBadge).filter(
                EmployeeBadge.employee_id == employee_id,
                EmployeeBadge.badge_code.in_(NEVER_EXPIRE_CODES),
            ).delete(synchronize_session=False)
            db.commit()
            return

        # Purge existing tenure badges to cleanly recalculate according to new date_of_joining
        db.query(EmployeeBadge).filter(
            EmployeeBadge.employee_id == employee_id,
            EmployeeBadge.badge_code.in_(NEVER_EXPIRE_CODES),
        ).delete(synchronize_session=False)
        db.commit()

        today = today_ist()
        award_tenure_badges(db, today=today, target_employee_id=employee_id)
        award_yearly_milestones(db, today=today, target_employee_id=employee_id)
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning(
            "Async milestone badge recalculation failed for employee %s: %s",
            employee_id,
            exc,
        )
    finally:
        db.close()
