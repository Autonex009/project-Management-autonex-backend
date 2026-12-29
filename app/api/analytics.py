"""
Encord analytics — served entirely from our own `encord_daily_time_spent` table
(never queries Encord live).

Metrics:
- platform_hours = sum(time_spent_seconds)/3600
- active annotator (a day) = user with an annotator role whose summed seconds that day > 3600
- avg_hours_per_annotator = platform_hours / count(distinct active annotators)
"""
import copy
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, load_only

from app.db.database import get_db
from app.services.auth_service import require_role, get_current_user
from app.services.project_cache import (
    InMemoryTTLCache,
    fetch_l1_l2_single_flight,
    get_redis_client,
)
from app.services.cache_sync import token as cache_token
from app.services.view_cache import cached_get
from app.models.project import DailySheet
from app.models.parent_project import MainProject
from app.models.sub_project import SubProject
from app.models.allocation import Allocation
from app.models.encord_analytics import EncordDailyTimeSpent
from app.models.encord_activity import EncordDailyActivity
from app.models.employee import Employee
from app.models.user import User
from app.models.leave import Leave
from app.models.wfh import WFHRequest

router = APIRouter(prefix="/api/analytics", tags=["Analytics"], dependencies=[Depends(require_role("admin", "pm", "hr"))])

# What decides which projects a caller may see.
_SCOPE_TABLES = ("daily_sheets", "allocations", "employees", "main_projects", "sub_projects")
_ENCORD_TABLES = ("encord_daily_time_spent", "encord_daily_activity")
_ANALYTICS_TABLES = _ENCORD_TABLES + _SCOPE_TABLES
_DASHBOARD_TABLES = _SCOPE_TABLES + ("leaves", "wfh_requests")

_analytics_scope_cache = InMemoryTTLCache(ttl_seconds=60.0, max_size=500, tables=_SCOPE_TABLES)
_dashboard_kpis_cache = InMemoryTTLCache(ttl_seconds=20.0, max_size=500)  # key carries the table versions
_autonex_cache = InMemoryTTLCache(ttl_seconds=60.0, max_size=500)         # ditto
_leaderboard_l1_cache = InMemoryTTLCache(ttl_seconds=120.0, max_size=200)  # ditto

@router.get("/pm/{pm_id}/team-summary")
def get_pm_team_summary(pm_id: int, db: Session = Depends(get_db, scope="function")):
    """
    Returns a slimmed-down list of employees allocated to any project managed by this PM.
    Replaces the fat /api/allocations and /api/employees payloads for the PM dashboard.
    """
    # 1. Get all active projects to filter by PM
    all_projects = db.query(DailySheet).filter(
        DailySheet.project_status.in_(["active", "in-progress", "in progress", "poc"])
    ).all()
    
    pm_project_ids = []
    for p in all_projects:
        assigned = p.assigned_employee_ids or []
        # JSON arrays might store as strings or ints
        if str(pm_id) in [str(x) for x in assigned]:
            pm_project_ids.append(p.id)
            
    # 2. Get unique employees allocated to these projects
    if not pm_project_ids:
        return {"totalMembers": 0, "teamIds": [], "teamMembers": []}
        
    team_members = db.query(
        Employee.id, Employee.name, Employee.designation
    ).join(
        Allocation, Allocation.employee_id == Employee.id
    ).filter(
        Allocation.sub_project_id.in_(pm_project_ids),
        Allocation.is_active == True
    ).distinct().all()
    
    return {
        "totalMembers": len(team_members),
        "teamIds": [tm.id for tm in team_members],
        "teamMembers": [{"id": tm.id, "name": tm.name, "designation": tm.designation} for tm in team_members]
    }

@router.get("/dashboard-kpis")
def get_dashboard_kpis(
    request: Request,
    response: Response,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    from app.models.employee import Employee
    from app.models.project import DailySheet
    from app.models.leave import Leave
    from app.models.wfh import WFHRequest
    from app.models.allocation import Allocation
    from app.utils.business_time import today_ist
    from datetime import date
    from sqlalchemy import func
    import hashlib

    today = today_ist()
    allowed_ids = _get_pm_associated_sub_project_ids(db, current_user)

    # The ETag is built from table versions, so any committed change to the underlying data
    # yields a new one and an unchanged dashboard costs no queries. The minute bucket bounds
    # how long an edit made outside the app (e.g. in the SQL console) can stay hidden.
    role_scope = f"{current_user.id}:{','.join(map(str, sorted(allowed_ids))) if allowed_ids else ('none' if allowed_ids is not None else 'all')}"
    etag_raw = f"{role_scope}:{today}:{cache_token(*_DASHBOARD_TABLES)}:{int(time.time() // 60)}"
    current_etag = f'"{hashlib.md5(etag_raw.encode()).hexdigest()}"'

    if request.headers.get("if-none-match") == current_etag:
        return Response(status_code=304)

    response.headers["ETag"] = current_etag
    response.headers["Cache-Control"] = "no-cache"

    cached_kpis = _dashboard_kpis_cache.get(current_etag)
    if cached_kpis is not None:
        return copy.deepcopy(cached_kpis)

    redis_client = get_redis_client()
    redis_kpis_key = f"cache:dashboard_kpis:{current_etag}"
    if redis_client:
        try:
            import json
            raw = redis_client.get(redis_kpis_key)
            if raw is not None:
                parsed = json.loads(raw)
                _dashboard_kpis_cache.set(current_etag, copy.deepcopy(parsed))
                return parsed
        except Exception:
            pass
    
    pm_emp_ids = None
    if allowed_ids is not None:
        allocs = db.query(Allocation.employee_id).filter(
            Allocation.sub_project_id.in_(allowed_ids),
            Allocation.is_active == True
        ).distinct().all()
        pm_emp_ids = [r[0] for r in allocs if r[0]]

    # 1. Employee stats
    emp_query = db.query(Employee.status, func.count(Employee.id)).filter(Employee.status != "archived")
    if pm_emp_ids is not None:
        emp_query = emp_query.filter(Employee.id.in_(pm_emp_ids))
    emp_stats = emp_query.group_by(Employee.status).all()
    emp_dict = dict(emp_stats)

    allocated_employee_ids = db.query(Allocation.employee_id).filter(Allocation.is_active == True).distinct().all()
    allocated_employee_ids = [r[0] for r in allocated_employee_ids]

    on_leave_today_people_query = db.query(Leave.employee_id, Employee.name).join(Employee, Leave.employee_id == Employee.id).filter(
        Employee.status != "archived",
        Leave.start_date <= today,
        Leave.end_date >= today,
        Leave.status != "rejected"
    ).distinct()
    if pm_emp_ids is not None:
        on_leave_today_people_query = on_leave_today_people_query.filter(Leave.employee_id.in_(pm_emp_ids))
    on_leave_today_result = on_leave_today_people_query.all()
    on_leave_ids = [r[0] for r in on_leave_today_result]

    idle_query = db.query(Employee.id).filter(
        Employee.status != "archived",
        Employee.id.notin_(allocated_employee_ids),
        Employee.id.notin_(on_leave_ids) if on_leave_ids else True
    )
    if pm_emp_ids is not None:
        idle_query = idle_query.filter(Employee.id.in_(pm_emp_ids))
    idle_count = idle_query.count()

    # Employee Breakdown by Type & Designation
    emp_type_query = db.query(Employee.employee_type, func.count(Employee.id)).filter(Employee.status != "archived")
    if pm_emp_ids is not None:
        emp_type_query = emp_type_query.filter(Employee.id.in_(pm_emp_ids))
    emp_type_stats = emp_type_query.group_by(Employee.employee_type).all()
    by_type = {k: v for k, v in emp_type_stats if k}

    emp_desig_query = db.query(Employee.designation, func.count(Employee.id)).filter(Employee.status != "archived")
    if pm_emp_ids is not None:
        emp_desig_query = emp_desig_query.filter(Employee.id.in_(pm_emp_ids))
    emp_desig_stats = emp_desig_query.group_by(Employee.designation).all()
    by_designation = {k: v for k, v in emp_desig_stats if k}

    # 2. Leaves
    leave_query = db.query(Leave.status, func.count(Leave.id))
    if pm_emp_ids is not None:
        leave_query = leave_query.filter(Leave.employee_id.in_(pm_emp_ids))
    leave_stats = leave_query.group_by(Leave.status).all()
    leave_dict = dict(leave_stats)
    
    on_leave_today_count = len(on_leave_ids)
    on_leave_today_people = [{"id": r[0], "name": r[1]} for r in on_leave_today_result]

    pending_leaves_query = db.query(Leave.id, Leave.employee_id, Employee.name, Leave.start_date, Leave.end_date, Leave.is_emergency).join(Employee, Leave.employee_id == Employee.id).filter(Leave.status == "pending")
    if pm_emp_ids is not None:
        pending_leaves_query = pending_leaves_query.filter(Leave.employee_id.in_(pm_emp_ids))
    pending_leaves = pending_leaves_query.all()
    pending_leaves_list = [{
        "id": l.id,
        "employee_id": l.employee_id,
        "employee_name": l.name,
        "start_date": str(l.start_date),
        "end_date": str(l.end_date) if l.end_date else str(l.start_date),
        "is_emergency": l.is_emergency
    } for l in pending_leaves]

    # 3. WFH
    wfh_query = db.query(WFHRequest.status, func.count(WFHRequest.id))
    if pm_emp_ids is not None:
        wfh_query = wfh_query.filter(WFHRequest.employee_id.in_(pm_emp_ids))
    wfh_stats = wfh_query.group_by(WFHRequest.status).all()
    wfh_dict = dict(wfh_stats)

    on_wfh_today_query = db.query(WFHRequest.employee_id, Employee.name).join(Employee, WFHRequest.employee_id == Employee.id).filter(
        WFHRequest.wfh_date <= today,
        func.coalesce(WFHRequest.end_date, WFHRequest.wfh_date) >= today,
        WFHRequest.status == "approved"
    )
    if pm_emp_ids is not None:
        on_wfh_today_query = on_wfh_today_query.filter(WFHRequest.employee_id.in_(pm_emp_ids))
    on_wfh_today_result = on_wfh_today_query.all()
    on_wfh_today_count = len(on_wfh_today_result)
    on_wfh_today_people = [{"id": r[0], "name": r[1]} for r in on_wfh_today_result]

    pending_wfh_query = db.query(WFHRequest.id, WFHRequest.employee_id, Employee.name, WFHRequest.wfh_date, WFHRequest.end_date).join(Employee, WFHRequest.employee_id == Employee.id).filter(WFHRequest.status == "pending")
    if pm_emp_ids is not None:
        pending_wfh_query = pending_wfh_query.filter(WFHRequest.employee_id.in_(pm_emp_ids))
    pending_wfh = pending_wfh_query.all()
    pending_wfh_list = [{
        "id": w.id,
        "employee_id": w.employee_id,
        "employee_name": w.name,
        "start_date": str(w.wfh_date),
        "end_date": str(w.end_date) if w.end_date else str(w.wfh_date),
        "is_emergency": False
    } for w in pending_wfh]

    # 4. Projects
    project_query = db.query(DailySheet.project_status, func.count(DailySheet.id))
    if allowed_ids is not None:
        project_query = project_query.filter(DailySheet.id.in_(allowed_ids))
    project_stats = project_query.group_by(DailySheet.project_status).all()
    proj_dict = dict(project_stats)

    from app.models.parent_project import MainProject
    import json

    active_projects_query = db.query(DailySheet.project_status, DailySheet.workforce_vendors, DailySheet.client).filter(
        DailySheet.project_status.notin_(["completed", "on-hold", "cancelled"])
    )
    if allowed_ids is not None:
        active_projects_query = active_projects_query.filter(DailySheet.id.in_(allowed_ids))
    active_projects = active_projects_query.all()

    by_organisation = {}
    by_vendor = {}

    for _, vendors, client in active_projects:
        org_name = client or "Internal"
        by_organisation[org_name] = by_organisation.get(org_name, 0) + 1
        
        if vendors and isinstance(vendors, list):
            if len(vendors) == 0:
                by_vendor["Internal"] = by_vendor.get("Internal", 0) + 1
            else:
                for v in vendors:
                    v_name = v if isinstance(v, str) else v.get("name", "Unknown")
                    by_vendor[v_name] = by_vendor.get(v_name, 0) + 1
        else:
            by_vendor["Internal"] = by_vendor.get("Internal", 0) + 1

    org_list = [{"label": k, "value": v} for k, v in sorted(by_organisation.items(), key=lambda x: x[1], reverse=True)]
    vendor_list = [{"label": k, "value": v} for k, v in sorted(by_vendor.items(), key=lambda x: x[1], reverse=True)]

    payload = {
        "employees": {
            "total": sum(emp_dict.values()),
            "active": max(0, sum(emp_dict.values()) - on_leave_today_count - idle_count),
            "inactive": on_leave_today_count,
            "idle": idle_count,
            "by_type": by_type,
            "by_designation": by_designation,
            
        },
        "projects": {
            "total": sum(proj_dict.values()),
            "active": proj_dict.get("active", 0) + proj_dict.get("poc", 0) + proj_dict.get("in-progress", 0),
            "archived": proj_dict.get("completed", 0) + proj_dict.get("on-hold", 0) + proj_dict.get("cancelled", 0),
            "by_organisation": org_list,
            "by_vendor": vendor_list,
        },
        "leaves": {
            "to_review": leave_dict.get("pending", 0),
            "on_leave": on_leave_today_count,
            "today_people": on_leave_today_people,
            "pending_list": pending_leaves_list
        },
        "wfh": {
            "to_review": wfh_dict.get("pending", 0),
            "on_wfh": on_wfh_today_count,
            "today_people": on_wfh_today_people,
            "pending_list": pending_wfh_list
        }
    }
    _dashboard_kpis_cache.set(current_etag, copy.deepcopy(payload))
    if redis_client:
        try:
            import json
            redis_client.set(redis_kpis_key, json.dumps(payload), ex=120)
        except Exception:
            pass
    return payload

# Self-service router: any authenticated user, but every endpoint here is strictly
# scoped to the caller's OWN Encord activity (resolved from their employee record).
# It carries no admin/pm dependency so employees can see their own dashboard chart.
me_router = APIRouter(prefix="/api/analytics", tags=["Analytics"])

ANNOTATOR_ROLES = {"ANNOTATOR", "ANNOTATOR_REVIEWER"}
REVIEWER_ROLES = {"REVIEWER", "ANNOTATOR_REVIEWER"}
ACTIVE_THRESHOLD_SECONDS = 3600

# Autonex team and employees use Encord accounts with encord.com or .ai
AUTONEX_EMAIL_SUFFIX = "_theta@encord.ai"
AUTONEX_EMAIL_DOMAINS = ("encord.com", "encord.ai", ".ai")


def _get_pm_associated_sub_project_ids(db: Session, current_user: User) -> Optional[set[int]]:
    """Return set of sub-project (DailySheet) IDs accessible to the current user.

    Admins see everything (returns None).
    PMs (and HR) see projects where:
    - Their employee_id is in DailySheet.assigned_employee_ids
    - Or they are allocated to the sub-project in allocations
    - Or sub-project has no project-level PMs, but belongs to a parent MainProject
      where they are a program manager (program_manager_ids or program_manager_id).
    """
    if current_user.role in ("admin", "hr"):
        return None

    cache_key = (current_user.id, current_user.role, current_user.employee_id)
    cached = _analytics_scope_cache.get(cache_key)
    if cached is not None:
        return set(cached)

    emp_id = current_user.employee_id
    if not emp_id and current_user.email:
        emp = db.query(Employee.id).filter(Employee.email == current_user.email).first()
        if emp:
            emp_id = emp[0]

    if not emp_id:
        return set()

    # 1. Main projects managed by this PM (column-projected)
    all_parents = db.query(
        MainProject.id, MainProject.program_manager_id, MainProject.program_manager_ids
    ).all()
    managed_parent_ids = set()
    for mp_id, pm_id_val, pm_ids_val in all_parents:
        pm_ids = set(pm_ids_val or [])
        if pm_id_val:
            pm_ids.add(pm_id_val)
        if emp_id in pm_ids:
            managed_parent_ids.add(mp_id)

    # 2. Allocations for this PM
    allocated_sub_ids = {
        a[0] for a in db.query(Allocation.sub_project_id).filter(Allocation.employee_id == emp_id).all()
        if a[0]
    }

    # 3. SubProject (intermediate level) pm_id (column-projected)
    sub_project_intermediate_ids = {
        sp[0] for sp in db.query(SubProject.id).filter(SubProject.pm_id == emp_id).all()
    }

    # 4. Filter DailySheet rows (column-projected)
    daily_sheets = db.query(
        DailySheet.id, DailySheet.assigned_employee_ids, DailySheet.sub_project_id, DailySheet.main_project_id
    ).all()
    allowed_ids = set()
    for ds_id, assigned_ids, sp_id, mp_id in daily_sheets:
        project_pms = list(assigned_ids or [])
        directly_assigned = emp_id in project_pms
        directly_allocated = ds_id in allocated_sub_ids
        intermediate_match = sp_id in sub_project_intermediate_ids if sp_id else False

        has_project_pm = len(project_pms) > 0
        org_fallback = (not has_project_pm) and bool(mp_id) and (mp_id in managed_parent_ids)

        if directly_assigned or directly_allocated or intermediate_match or org_fallback:
            allowed_ids.add(ds_id)

    _analytics_scope_cache.set(cache_key, frozenset(allowed_ids))
    return allowed_ids


def is_autonex_email(email: str | None) -> bool:
    if not email:
        return False
    e = email.strip().lower()
    
    # Old logic commented out as per PM request to ONLY allow Theta:
    # # Must be an encord.ai email
    # if not e.endswith("@encord.ai"):
    #     return False
    #     
    # # 1. Allow our vendor (Theta)
    # if e.endswith("_theta@encord.ai"):
    #     return True
    #     
    # # 2. Block other vendors who use an underscore before the domain
    # # Example: annotator12_kappa@encord.ai will be blocked
    # if "_" in e.split("@")[0]: 
    #     return False
    #     
    # # 3. Allow direct employees
    # return True

    # strictly allow ONLY theta vendor
    return e.endswith("_theta@encord.ai")


def _maybe_autonex(column):
    """SQL prefilter for is_autonex_email: may let extra rows through, never drops one.

    Keeps other vendors' rows out of the transfer; callers still apply is_autonex_email.
    """
    return column.ilike("%theta@encord.ai%")


# Annotator / reviewer HEAD-COUNTS are classified by the Encord workflow stage the
# person actually worked in (not their permission role) — a user tagged TEAM_MANAGER
# who logs time in a "Review" stage is a reviewer for counting purposes. This is what
# makes the per-project counts reflect real work instead of showing 0 when everyone
# happens to hold a manager/admin role.
def _is_annotation_stage(stage: str | None) -> bool:
    return "annotate" in (stage or "").lower()


def _is_review_stage(stage: str | None) -> bool:
    return "review" in (stage or "").lower()


def _range_dates(
    range_key: str | None,
    today: date,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> tuple[date, date]:
    """Map a range key (1|7|30|custom) to an inclusive (start_date, end_date) pair."""
    key = str(range_key or "7")
    if key == "custom" and date_from:
        start = _parse_date(date_from, _month_start(today))
        end = _parse_date(date_to, today)
        return start, end
    days = {"1": 1, "7": 7, "30": 30}.get(key, 7)
    return today - timedelta(days=days - 1), today


def _range_start(range_key: str | None, today: date) -> date:
    """Map a range key (1|7|30) to an inclusive start date."""
    start, _ = _range_dates(range_key, today)
    return start


def _hours(seconds: int) -> float:
    return round((seconds or 0) / 3600.0, 2)


def _parse_date(s: Optional[str], default: date) -> date:
    if not s:
        return default
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid date '{s}', expected YYYY-MM-DD")


def _month_start(d: date) -> date:
    return d.replace(day=1)


# Whitespace an Encord id can pick up from a spreadsheet cell or a paste. Removed
# wholesale rather than trimmed at the edges: SQL ``trim`` strips spaces ONLY (in
# Postgres *and* SQLite), so a trailing \r\n from a copied cell survives it, and an
# id is an email address — it can never legitimately contain any of these anyway.
_ENCORD_WHITESPACE = (" ", "\t", "\n", "\r", "\v", "\f", " ")


def _norm_encord(value: Optional[str]) -> str:
    """Canonical form of an Encord account id, for comparing ours against theirs.

    A chunk of `employees.encord_id` was imported from a spreadsheet and carries
    stray whitespace (see the ``trim`` in api\\employees.py's search). An exact
    `encord_id == user_email` match silently misses those rows, and every caller
    here degrades the same way — it falls back to printing the raw Encord email,
    so a correctly-linked employee looks unlinked in the charts.
    """
    normalized = value or ""
    for ch in _ENCORD_WHITESPACE:
        normalized = normalized.replace(ch, "")
    return normalized.lower()


def _sql_norm_encord(column):
    """`_norm_encord` expressed in SQL, so the two sides agree exactly.

    Nested ``replace`` + ``lower``: the only whitespace-stripping shape portable to
    both Postgres and the SQLite fallback engine (regexp_replace exists in neither
    pair, and two-arg trim has no common signature). The characters ride along as
    bound parameters, so no dialect-specific char()/chr() either.
    """
    expr = column
    for ch in _ENCORD_WHITESPACE:
        expr = func.replace(expr, ch, "")
    return func.lower(expr)


def _encord_id_matches(emails):
    """SQL predicate: employees.encord_id equals any of `emails`, ignoring whitespace and case."""
    return _sql_norm_encord(Employee.encord_id).in_(
        sorted({_norm_encord(e) for e in emails if e})
    )


def _names_for(db: Session, emails) -> dict:
    """Map Encord account emails -> employee display name via employees.encord_id.

    Keyed by the email as the caller passed it (i.e. as stored in
    `encord_daily_time_spent`), so callers can look up with their own value.
    Falls back to the email itself for any Encord user not linked to an employee.
    """
    emails = {e for e in emails if e}
    if not emails:
        return {}
    rows = (
        db.query(Employee.encord_id, Employee.name)
        .filter(_encord_id_matches(emails))
        .all()
    )
    name_by_norm = {_norm_encord(enc): name for enc, name in rows if enc and name}
    return {
        email: name_by_norm[_norm_encord(email)]
        for email in emails
        if _norm_encord(email) in name_by_norm
    }


def _rows_for(db: Session, sp: DailySheet, start: date, end: date):
    """All time-spent rows for a project in [start, end] (inclusive)."""
    q = db.query(EncordDailyTimeSpent).filter(
        EncordDailyTimeSpent.metric_date >= start,
        EncordDailyTimeSpent.metric_date <= end,
    )
    if sp.encord_project_hash:
        q = q.filter(EncordDailyTimeSpent.encord_project_hash == sp.encord_project_hash)
    else:
        q = q.filter(EncordDailyTimeSpent.sub_project_id == sp.id)

    # Restrict data to *only* people who are currently allocated to the project
    # (or allow our vendor _theta explicitly, if they aren't in Allocation)
    allocated_emp_ids = db.query(Employee.encord_id).join(
        Allocation, Allocation.employee_id == Employee.id
    ).filter(
        Allocation.sub_project_id == sp.id,
        Allocation.is_active == True,
        Employee.encord_id.isnot(None)
    ).all()

    allocated_emails = [_norm_encord(r[0]) for r in allocated_emp_ids if r[0]]

    # Also include the _theta vendor since they might not be directly allocated in the Employee table
    from sqlalchemy import or_
    
    if allocated_emails:
        q = q.filter(
            or_(
                _sql_norm_encord(EncordDailyTimeSpent.user_email).in_(allocated_emails),
                EncordDailyTimeSpent.user_email.ilike("%_theta@encord.ai")
            )
        )
    else:
        q = q.filter(EncordDailyTimeSpent.user_email.ilike("%_theta@encord.ai"))

    return q.all()


@router.get("/project/{sub_project_id}")
def project_analytics(
    sub_project_id: int,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    allowed_ids = _get_pm_associated_sub_project_ids(db, current_user)
    if allowed_ids is not None and sub_project_id not in allowed_ids:
        raise HTTPException(status_code=403, detail="Access denied to this project's analytics")

    sp = db.query(DailySheet).filter(DailySheet.id == sub_project_id).first()
    if not sp:
        raise HTTPException(status_code=404, detail="Project not found")

    latest = db.query(func.max(EncordDailyTimeSpent.metric_date)).scalar()
    today = latest or date.today()
    start = _parse_date(date_from, _month_start(today))
    end = _parse_date(date_to, today)

    rows = _rows_for(db, sp, start, end)

    # Autonex team only (billing view). An "active annotator" on a day = an Autonex
    # user with >1h of annotation-stage work that day (same definition as the summary
    # table / KPIs), so counts stay consistent across the dashboard.
    du_ann_seconds: dict = defaultdict(int)   # (date, user) -> annotation-stage secs
    date_seconds: dict = defaultdict(int)      # date -> Autonex platform secs
    user_daily: dict = defaultdict(lambda: defaultdict(int))   # user -> date -> seconds
    user_role: dict = {}

    for r in rows:
        if not is_autonex_email(r.user_email):
            continue
        d, u = r.metric_date, r.user_email
        secs = r.time_spent_seconds or 0
        date_seconds[d] += secs
        user_daily[u][d] += secs
        if _is_annotation_stage(r.workflow_stage):
            du_ann_seconds[(d, u)] += secs
        if r.project_user_role:
            user_role.setdefault(u, r.project_user_role)

    def active_annotators_on(d: date) -> int:
        return sum(
            1 for (dd, u), secs in du_ann_seconds.items()
            if dd == d and secs > ACTIVE_THRESHOLD_SECONDS
        )

    daily = []
    for d in sorted(date_seconds.keys()):
        active = active_annotators_on(d)
        hours = _hours(date_seconds[d])
        daily.append({
            "date": d.isoformat(),
            "platform_hours": hours,
            "active_annotators": active,
            "avg_hours_per_annotator": round(hours / active, 2) if active else 0.0,
        })

    # month/range consolidated
    total_seconds = sum(date_seconds.values())
    # distinct active annotators over the whole range (any day > threshold)
    range_active_users = {
        u for (d, u), secs in du_ann_seconds.items()
        if secs > ACTIVE_THRESHOLD_SECONDS
    }
    people_count = len(user_daily)   # distinct Autonex people who logged any time
    total_hours = _hours(total_seconds)
    month = {
        "platform_hours": total_hours,
        "active_annotators_peak": max((x["active_annotators"] for x in daily), default=0),
        "active_annotators": len(range_active_users),
        # avg per active annotator (>1h annotation/day)
        "avg_hours_per_annotator": round(total_hours / len(range_active_users), 2) if range_active_users else 0.0,
        # avg across everyone who touched the project (matches the People count)
        "people": people_count,
        "avg_hours_per_person": round(total_hours / people_count, 2) if people_count else 0.0,
    }

    name_by_email = _names_for(db, user_daily.keys())
    annotators = []
    for u, days in user_daily.items():
        total = sum(days.values())
        annotators.append({
            "user_email": u,
            "employee_name": name_by_email.get(u),   # real name, or None if unlinked (UI falls back to user_email)
            "role": user_role.get(u),
            "total_hours": _hours(total),
            "daily": [{"date": d.isoformat(), "hours": _hours(s), "seconds": s} for d, s in sorted(days.items())],
        })
        
    # Append any active allocated team members who logged 0 hours
    from app.models.allocation import Allocation
    from app.models.employee import Employee
    
    # OPTIMIZATION: Targeted column query instead of loading full objects
    allocated_employees = (
        db.query(Employee.name, Employee.email, Employee.encord_id)
        .join(Allocation, Allocation.employee_id == Employee.id)
        .filter(Allocation.sub_project_id == sub_project_id, Allocation.is_active == True)
        .all()
    )
    
    # OPTIMIZATION: Normalize the keys to ensure case-insensitive matching O(1)
    existing_emails_normalized = {_norm_encord(k) for k in user_daily.keys()}
    
    for emp_name, emp_email_fallback, emp_encord_id in allocated_employees:
        email_to_use = emp_encord_id or emp_email_fallback
        if email_to_use and is_autonex_email(email_to_use) and _norm_encord(email_to_use) not in existing_emails_normalized:
            annotators.append({
                "user_email": email_to_use,
                "employee_name": emp_name,
                "role": "Allocated",
                "total_hours": 0.0,
                "daily": []
            })
            
    annotators.sort(key=lambda a: a["total_hours"], reverse=True)

    # Fixed reference windows (independent of the selected range), all ending today:
    # today (1d), last 7 days, last 30 days. Autonex-only, stage-based annotators.
    # One 30-day query, derived in Python for the shorter windows.
    win_rows = [
        (r.metric_date, r.user_email, r.time_spent_seconds or 0, r.workflow_stage)
        for r in _rows_for(db, sp, today - timedelta(days=29), today)
        if is_autonex_email(r.user_email)
    ]

    def _summarise(entries) -> dict:
        total = 0
        ann_day: dict = defaultdict(int)
        for d, u, secs, stage in entries:
            total += secs
            if _is_annotation_stage(stage):
                ann_day[(d, u)] += secs
        active = {u for (d, u), s in ann_day.items() if s > ACTIVE_THRESHOLD_SECONDS}
        n = len(active)
        hrs = _hours(total)
        return {
            "active_annotators": n,
            "platform_hours": hrs,
            "avg_hours_per_annotator": round(hrs / n, 2) if n else 0.0,
        }

    # "Today" = the latest day that actually has data. The sync runs ~23:30, so the
    # current day is usually empty until then — fall back to the most recent synced
    # day (typically yesterday) and report which date it is. Rolling 7/30-day figures
    # aren't computed here: the range toggle already drives the range-based cards.
    latest_date = max((e[0] for e in win_rows), default=None)
    day = _summarise([e for e in win_rows if e[0] == latest_date]) if latest_date else _summarise([])
    day["date"] = latest_date.isoformat() if latest_date else None

    fixed = {"today": day}

    # Project PM name(s): the project's own assigned PMs, falling back to the
    # organization's PMs when the project has none.
    pm_ids = list(sp.assigned_employee_ids or [])
    if not pm_ids and sp.main_project_id:
        org = db.query(MainProject).filter(MainProject.id == sp.main_project_id).first()
        if org:
            pm_ids = org.program_manager_ids or ([org.program_manager_id] if org.program_manager_id else [])
    pm_names = []
    if pm_ids:
        name_by_id = dict(
            db.query(Employee.id, Employee.name).filter(Employee.id.in_(pm_ids)).all()
        )
        pm_names = [name_by_id[i] for i in pm_ids if i in name_by_id]

    return {
        "project_id": sp.id,
        "name": sp.name,
        "client": sp.client,
        "pm_names": pm_names,
        "encord_project_hash": sp.encord_project_hash,
        "sentiment": sp.sentiment,
        "range": {"from": start.isoformat(), "to": end.isoformat()},
        "daily": daily,
        "month": month,
        "annotators": annotators,
        "fixed": fixed,
    }


@cached_get(router, "/summary", shared=True)
def summary(
    fields: Optional[str] = Query(None, description="Comma-separated list of fields to return"),
    range: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    return fetch_l1_l2_single_flight(
        cache_key=(
            f"cache:encord_summary:{current_user.id}:{current_user.role}:{date.today()}:"
            f"{range or ''}:{date_from or ''}:{date_to or ''}:{fields or ''}"
        ),
        l1_cache=_autonex_cache,
        fetch_fn=lambda: _build_summary(db, current_user, range, date_from, date_to, fields),
        l1_ttl=60.0,
        l2_ttl=300,
        tables=_ANALYTICS_TABLES,
    )


def _build_summary(
    db: Session,
    current_user: User,
    range_key: Optional[str],
    date_from: Optional[str],
    date_to: Optional[str],
    fields: Optional[str],
) -> list[dict]:
    latest = db.query(func.max(EncordDailyTimeSpent.metric_date)).scalar()
    today = latest or date.today()
    # Window follows the dashboard range toggle (1|7|30 days|custom). Falls back to
    # month-to-date when no range is given, preserving the old default.
    start, end = (
        _range_dates(range_key, today, date_from, date_to) if range_key else (_month_start(today), today)
    )
    allowed_ids = _get_pm_associated_sub_project_ids(db, current_user)
    query = (
        db.query(DailySheet)
        .options(
            load_only(
                DailySheet.id,
                DailySheet.name,
                DailySheet.client,
                DailySheet.project_status,
                DailySheet.encord_project_hash,
                DailySheet.sentiment,
            )
        )
        .filter(DailySheet.encord_project_hash.isnot(None))
        .filter(DailySheet.encord_project_hash != "")
    )
    if allowed_ids is not None:
        query = query.filter(DailySheet.id.in_(allowed_ids))
    projects = query.all()

    # Fast path for dashboard slim query to prevent N+1 bottleneck
    if fields == "project_id,autonex_platform_hours":
        rows = db.query(
            EncordDailyTimeSpent.encord_project_hash,
            func.sum(EncordDailyTimeSpent.time_spent_seconds)
        ).filter(
            EncordDailyTimeSpent.metric_date >= start,
            EncordDailyTimeSpent.metric_date <= end,
            EncordDailyTimeSpent.user_email.ilike("%_theta@encord.ai")
        ).group_by(EncordDailyTimeSpent.encord_project_hash).all()
        
        hours_map = {h: _hours(secs) for h, secs in rows if h}
        
        out = []
        for sp in projects:
            out.append({
                "project_id": sp.id,
                "autonex_platform_hours": hours_map.get(sp.encord_project_hash, 0)
            })
        out.sort(key=lambda p: p["autonex_platform_hours"], reverse=True)
        return out

    # One query for every visible project's rows, with the same visibility rule as
    # _rows_for: a row counts if its user is allocated to that project or is Theta.
    allocated: dict[int, set[str]] = defaultdict(set)
    for project_id, encord_id in (
        db.query(Allocation.sub_project_id, Employee.encord_id)
        .join(Employee, Allocation.employee_id == Employee.id)
        .filter(
            Allocation.sub_project_id.in_([sp.id for sp in projects]),
            Allocation.is_active == True,
            Employee.encord_id.isnot(None),
        )
    ):
        if encord_id:
            allocated[project_id].add(_norm_encord(encord_id))
    all_allocated = sorted(set().union(*allocated.values())) if allocated else []

    visible = EncordDailyTimeSpent.user_email.ilike("%_theta@encord.ai")
    is_theta = visible.label("is_theta")
    if all_allocated:
        visible = or_(visible, _sql_norm_encord(EncordDailyTimeSpent.user_email).in_(all_allocated))
    rows_by_hash: dict[str, list] = defaultdict(list)
    for r in db.query(
        EncordDailyTimeSpent.encord_project_hash,
        EncordDailyTimeSpent.metric_date,
        EncordDailyTimeSpent.user_email,
        EncordDailyTimeSpent.workflow_stage,
        EncordDailyTimeSpent.project_user_role,
        EncordDailyTimeSpent.time_spent_seconds,
        is_theta,
    ).filter(
        EncordDailyTimeSpent.metric_date >= start,
        EncordDailyTimeSpent.metric_date <= end,
        EncordDailyTimeSpent.encord_project_hash.in_({sp.encord_project_hash for sp in projects}),
        visible,
    ):
        rows_by_hash[r.encord_project_hash].append(r)

    # Pre-compute per-project metrics & collect all emails for ONE _names_for call
    per_project_data = []
    all_ax_emails: set[str] = set()
    for sp in projects:
        on_project = allocated.get(sp.id, ())
        rows = [
            r for r in rows_by_hash.get(sp.encord_project_hash, ())
            if r.is_theta or _norm_encord(r.user_email) in on_project
        ]
        total_seconds = 0
        du_seconds: dict = defaultdict(int)
        du_role: dict = {}
        people = set()
        ax_total = 0
        ax_people = set()
        ax_ann_day: dict = defaultdict(int)
        ax_rev_day: dict = defaultdict(int)
        for r in rows:
            secs = r.time_spent_seconds or 0
            total_seconds += secs
            people.add(r.user_email)
            du_seconds[(r.metric_date, r.user_email)] += secs
            if r.project_user_role:
                du_role[(r.metric_date, r.user_email)] = r.project_user_role
            if is_autonex_email(r.user_email):
                ax_total += secs
                ax_people.add(r.user_email)
                key = (r.metric_date, r.user_email)
                if _is_annotation_stage(r.workflow_stage):
                    ax_ann_day[key] += secs
                if _is_review_stage(r.workflow_stage):
                    ax_rev_day[key] += secs
        active_users = {
            u for (d, u), secs in du_seconds.items()
            if secs > ACTIVE_THRESHOLD_SECONDS and du_role.get((d, u)) in ANNOTATOR_ROLES
        }
        ax_annotators = {u for (d, u), s in ax_ann_day.items() if s > ACTIVE_THRESHOLD_SECONDS}
        ax_reviewers = {u for (d, u), s in ax_rev_day.items() if s > ACTIVE_THRESHOLD_SECONDS}
        all_ax_emails.update(ax_annotators | ax_reviewers)
        per_project_data.append((sp, total_seconds, active_users, people, ax_total, ax_people, ax_annotators, ax_reviewers))

    names_map = _names_for(db, all_ax_emails)
    disp = lambda emails: sorted(names_map.get(e, e) for e in emails)

    out = []
    for sp, total_seconds, active_users, people, ax_total, ax_people, ax_annotators, ax_reviewers in per_project_data:
        ax_both = ax_annotators & ax_reviewers
        ax_ann_only = ax_annotators - ax_reviewers
        ax_rev_only = ax_reviewers - ax_annotators
        item = {
            "project_id": sp.id,
            "name": sp.name,
            "client": sp.client,
            "status": sp.project_status,
            "encord_project_hash": sp.encord_project_hash,
            "month_platform_hours": _hours(total_seconds),
            "active_annotators": len(active_users),
            "people_involved": len(people),
            "autonex_platform_hours": _hours(ax_total),
            "autonex_active_annotators": len(ax_annotators),
            "autonex_active_reviewers": len(ax_reviewers),
            "autonex_annotator_only": len(ax_ann_only),
            "autonex_reviewer_only": len(ax_rev_only),
            "autonex_both": len(ax_both),
            "autonex_annotator_only_names": disp(ax_ann_only),
            "autonex_reviewer_only_names": disp(ax_rev_only),
            "autonex_both_names": disp(ax_both),
            "autonex_people": len(ax_people),
            "sentiment": sp.sentiment,
        }
        if fields:
            field_list = fields.split(",")
            item = {k: v for k, v in item.items() if k in field_list}
        out.append(item)
    out.sort(key=lambda p: p["autonex_platform_hours"], reverse=True)
    return out


# ── Autonex-only KPI helpers ─────────────────────────────────────────────────
def _autonex_kpis(db: Session, *, start: date, end: date, project_hash: str | None = None, allowed_hashes: set[str] | None = None) -> dict:
    """Compute the 6 Autonex-only KPIs + a daily time series for a date range.

    If project_hash is given, scope to that Encord project; otherwise global.
    """
    time_q = db.query(
        EncordDailyTimeSpent.metric_date,
        EncordDailyTimeSpent.user_email,
        EncordDailyTimeSpent.workflow_stage,
        func.sum(EncordDailyTimeSpent.time_spent_seconds).label("time_spent_seconds"),
    ).filter(
        EncordDailyTimeSpent.metric_date >= start,
        EncordDailyTimeSpent.metric_date <= end,
        _maybe_autonex(EncordDailyTimeSpent.user_email),
    ).group_by(
        EncordDailyTimeSpent.metric_date,
        EncordDailyTimeSpent.user_email,
        EncordDailyTimeSpent.workflow_stage,
    )
    act_q = db.query(
        EncordDailyActivity.user_email,
        func.sum(EncordDailyActivity.tasks_submitted).label("tasks_submitted"),
        func.sum(EncordDailyActivity.labels_created).label("labels_created"),
    ).filter(
        EncordDailyActivity.metric_date >= start,
        EncordDailyActivity.metric_date <= end,
        _maybe_autonex(EncordDailyActivity.user_email),
    ).group_by(EncordDailyActivity.user_email)
    if project_hash:
        time_q = time_q.filter(EncordDailyTimeSpent.encord_project_hash == project_hash)
        act_q = act_q.filter(EncordDailyActivity.encord_project_hash == project_hash)
    elif allowed_hashes is not None:
        time_q = time_q.filter(EncordDailyTimeSpent.encord_project_hash.in_(allowed_hashes))
        act_q = act_q.filter(EncordDailyActivity.encord_project_hash.in_(allowed_hashes))

    total_seconds = 0
    annotation_seconds = 0
    review_seconds = 0
    other_seconds = 0
    other_stages: dict = defaultdict(int)   # stage name -> secs (neither annotate nor review)
    daily_seconds: dict = defaultdict(int)
    people = set()
    ann_day: dict = defaultdict(int)   # (date, user) -> annotator-role secs that day
    rev_day: dict = defaultdict(int)   # (date, user) -> reviewer-role secs that day
    for r in time_q.all():
        if not is_autonex_email(r.user_email):
            continue
        secs = r.time_spent_seconds or 0
        total_seconds += secs
        daily_seconds[r.metric_date] += secs
        people.add(r.user_email)
        key = (r.metric_date, r.user_email)
        # Hours AND head-counts both keyed by workflow stage: a row's seconds only
        # count toward annotation_seconds if the row's own stage is an annotate stage,
        # and only toward review_seconds if the row's own stage is a review stage.
        # Anything else (Skipped Tasks, Agent Rejected, Consensus, ...) is "Other", so
        # annotation + review + other == platform hours exactly.
        is_ann = _is_annotation_stage(r.workflow_stage)
        is_rev = _is_review_stage(r.workflow_stage)
        if is_ann:
            annotation_seconds += secs
            ann_day[key] += secs
        if is_rev:
            review_seconds += secs
            rev_day[key] += secs
        if not is_ann and not is_rev:
            other_seconds += secs
            other_stages[r.workflow_stage or "(none)"] += secs

    # Distinct people, active = >1h of annotation- (or review-) stage work on a day.
    active_annotators = len({u for (d, u), s in ann_day.items() if s > ACTIVE_THRESHOLD_SECONDS})
    active_reviewers = len({u for (d, u), s in rev_day.items() if s > ACTIVE_THRESHOLD_SECONDS})

    tasks_submitted = 0
    labels_created = 0
    for a in act_q.all():
        if not is_autonex_email(a.user_email):
            continue
        tasks_submitted += a.tasks_submitted or 0
        labels_created += a.labels_created or 0

    avg_minutes_per_task = round((total_seconds / 60.0) / tasks_submitted, 1) if tasks_submitted else 0.0

    daily = [
        {"date": d.isoformat(), "hours": _hours(s)}
        for d, s in sorted(daily_seconds.items())
    ]

    return {
        "range": {"from": start.isoformat(), "to": end.isoformat()},
        "kpis": {
            "tasks_submitted": tasks_submitted,
            "total_hours": _hours(total_seconds),
            "annotation_hours": _hours(annotation_seconds),
            "labels_created": labels_created,
            "avg_minutes_per_task": avg_minutes_per_task,
            "review_hours": _hours(review_seconds),
            "other_hours": _hours(other_seconds),
            # per-stage breakdown of the "Other" bucket, for the hover tooltip
            "other_breakdown": [
                {"stage": s, "hours": _hours(sec)}
                for s, sec in sorted(other_stages.items(), key=lambda kv: kv[1], reverse=True)
            ],
            "active_annotators": active_annotators,
            "active_reviewers": active_reviewers,
            "people": len(people),
        },
        "daily": daily,
    }


@router.get("/autonex/project/{sub_project_id}")
def autonex_project_kpis(
    sub_project_id: int,
    range: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    """6 Autonex-only KPIs + daily time graph for one project, over the given range."""
    allowed_ids = _get_pm_associated_sub_project_ids(db, current_user)
    if allowed_ids is not None and sub_project_id not in allowed_ids:
        raise HTTPException(status_code=403, detail="Access denied to this project's analytics")

    sp = db.query(DailySheet).filter(DailySheet.id == sub_project_id).first()
    if not sp:
        raise HTTPException(status_code=404, detail="Project not found")
    latest = db.query(func.max(EncordDailyTimeSpent.metric_date)).scalar()
    today = latest or date.today()
    start, end = _range_dates(range, today, date_from, date_to) if range else (_month_start(today), today)
    result = _autonex_kpis(db, start=start, end=end, project_hash=sp.encord_project_hash)
    result["project_id"] = sp.id
    result["name"] = sp.name
    return result


@cached_get(router, "/autonex/kpis", shared=True)
def autonex_global_kpis(
    range: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    """6 Autonex-only KPIs + daily time graph across ALL mapped projects, over the range."""
    cache_key = (
        f"cache:autonex_kpis:{current_user.id}:{current_user.role}:{date.today()}:"
        f"{range or ''}:{date_from or ''}:{date_to or ''}"
    )

    def _compute():
        latest = db.query(func.max(EncordDailyTimeSpent.metric_date)).scalar()
        today = latest or date.today()
        start, end = _range_dates(range, today, date_from, date_to) if range else (_month_start(today), today)
        allowed_ids = _get_pm_associated_sub_project_ids(db, current_user)
        allowed_hashes = None
        if allowed_ids is not None:
            hashes = [
                h[0] for h in db.query(DailySheet.encord_project_hash).filter(DailySheet.id.in_(allowed_ids)).all() if h[0]
            ]
            allowed_hashes = set(hashes)
        return _autonex_kpis(db, start=start, end=end, project_hash=None, allowed_hashes=allowed_hashes)

    return fetch_l1_l2_single_flight(
        cache_key=cache_key,
        l1_cache=_autonex_cache,
        fetch_fn=_compute,
        l1_ttl=60.0,
        l2_ttl=300,
        tables=_ANALYTICS_TABLES,
    )


@cached_get(router, "/autonex/overview", shared=True)
def autonex_overview(
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    """Dashboard: most active Autonex user and most active project (by time), this month."""
    cache_key = f"cache:autonex_overview:{current_user.id}:{current_user.role}:{date.today()}"

    def _compute():
        latest = db.query(func.max(EncordDailyTimeSpent.metric_date)).scalar()
        today = latest or date.today()
        start = _month_start(today)

        allowed_ids = _get_pm_associated_sub_project_ids(db, current_user)
        allowed_hashes = None
        if allowed_ids is not None:
            hashes = [
                h[0] for h in db.query(DailySheet.encord_project_hash).filter(DailySheet.id.in_(allowed_ids)).all() if h[0]
            ]
            allowed_hashes = set(hashes)

        rows = db.query(
            EncordDailyTimeSpent.metric_date,
            EncordDailyTimeSpent.user_email,
            EncordDailyTimeSpent.workflow_stage,
            func.sum(EncordDailyTimeSpent.time_spent_seconds),
            EncordDailyTimeSpent.encord_project_hash,
        ).filter(
            EncordDailyTimeSpent.metric_date >= start,
            EncordDailyTimeSpent.metric_date <= today,
            _maybe_autonex(EncordDailyTimeSpent.user_email),
        ).group_by(
            EncordDailyTimeSpent.metric_date,
            EncordDailyTimeSpent.user_email,
            EncordDailyTimeSpent.workflow_stage,
            EncordDailyTimeSpent.encord_project_hash,
        ).all()

        user_seconds: dict = defaultdict(int)
        project_seconds: dict = defaultdict(int)
        ann_day: dict = defaultdict(int)   # (date, user) -> annotator-role secs that day
        rev_day: dict = defaultdict(int)   # (date, user) -> reviewer-role secs that day
        for metric_date, user_email, workflow_stage, time_spent_seconds, project_hash in rows:
            if not is_autonex_email(user_email):
                continue
            if allowed_hashes is not None and project_hash not in allowed_hashes:
                continue
            secs = time_spent_seconds or 0
            user_seconds[user_email] += secs
            project_seconds[project_hash] += secs
            key = (metric_date, user_email)
            if _is_annotation_stage(workflow_stage):
                ann_day[key] += secs
            if _is_review_stage(workflow_stage):
                rev_day[key] += secs

        active_annotators = {u for (d, u), s in ann_day.items() if s > ACTIVE_THRESHOLD_SECONDS}
        active_reviewers = {u for (d, u), s in rev_day.items() if s > ACTIVE_THRESHOLD_SECONDS}

        emails = {e for e in user_seconds.keys() if e}
        name_by_email = {}
        id_by_email = {}
        if emails:
            emp_rows = db.query(Employee.encord_id, Employee.id, Employee.name).filter(_encord_id_matches(emails)).all()
            by_norm = {_norm_encord(enc): (eid, name) for enc, eid, name in emp_rows if enc}
            for e in emails:
                hit = by_norm.get(_norm_encord(e))
                if hit:
                    id_by_email[e] = hit[0]
                    if hit[1]:
                        name_by_email[e] = hit[1]

        top_users = [
            {
                "user_email": u, 
                "employee_name": name_by_email.get(u), 
                "employee_id": id_by_email.get(u), 
                "hours": _hours(s)
            }
            for u, s in sorted(user_seconds.items(), key=lambda kv: kv[1], reverse=True)
        ][:5]

        hashes = [h for h in project_seconds.keys() if h]
        projects = (
            db.query(DailySheet.id, DailySheet.name, DailySheet.encord_project_hash)
            .filter(DailySheet.encord_project_hash.in_(hashes))
            .all()
        ) if hashes else []
        name_by_hash = {h: name for _, name, h in projects}
        id_by_hash = {h: pid for pid, _, h in projects}
        top_projects = [
            {"encord_project_hash": h, "project_id": id_by_hash.get(h), "name": name_by_hash.get(h, "Unmapped project"), "hours": _hours(s)}
            for h, s in sorted(project_seconds.items(), key=lambda kv: kv[1], reverse=True)
            if h
        ][:5]

        return {
            "range": {"from": start.isoformat(), "to": today.isoformat()},
            "autonex_total_hours": _hours(sum(user_seconds.values())),
            "active_annotators": len(active_annotators),
            "active_reviewers": len(active_reviewers),
            "autonex_people": len(user_seconds),
            "top_users": top_users,
            "top_projects": top_projects,
        }

    return fetch_l1_l2_single_flight(
        cache_key=cache_key,
        l1_cache=_autonex_cache,
        fetch_fn=_compute,
        l1_ttl=60.0,
        l2_ttl=300,
        tables=_ANALYTICS_TABLES,
    )


def _resolve_employee(db: Session, current_user: User) -> Employee | None:
    """Find the Employee record for the signed-in user (by employee_id, else email)."""
    emp = None
    if current_user.employee_id:
        emp = db.query(Employee).filter(Employee.id == current_user.employee_id).first()
    if not emp and current_user.email:
        emp = db.query(Employee).filter(Employee.email == current_user.email).first()
    return emp


@cached_get(me_router, "/me/encord-activity")
def my_encord_activity(
    days: int = 7,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    sub_project_id: Optional[int] = None,
    employee_id: Optional[int] = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    """The signed-in user's OWN Encord platform hours per day (last `days` days or date range).

    Resolves the caller's Encord account via employees.encord_id, then reads their
    daily time from `encord_daily_time_spent`. Optionally scoped to one sub-project
    (the employee's current project) — which yields a per-day team average so
    the dashboard can compare the individual against their project's teammates.

    Returns `{ total_hours, daily: [{date, employee_hours, team_avg_hours}], ... }`.
    An unmapped employee (no encord_id) returns an empty, `mapped: false` payload
    rather than an error, so the dashboard renders cleanly.
    """
    days = max(1, min(int(days or 7), 90))

    if employee_id and current_user.role in ("admin", "pm", "hr", "team_lead"):
        emp = (
            db.query(Employee)
            .options(load_only(Employee.id, Employee.encord_id))
            .filter(Employee.id == employee_id)
            .first()
        )
    else:
        emp = _resolve_employee(db, current_user)
    encord_id = (emp.encord_id or "").strip() if emp else ""

    # Window: If date_from and/or date_to are provided, respect them.
    # Otherwise, default to the last `days` days ending on the latest synced date.
    latest = db.query(func.max(EncordDailyTimeSpent.metric_date)).scalar()
    end = latest or date.today()
    start = end - timedelta(days=days - 1)

    if date_from:
        start = _parse_date(date_from, start)
    if date_to:
        end = _parse_date(date_to, end)
    if date_from or date_to:
        days = max(1, (end - start).days + 1)

    empty = {
        "mapped": bool(encord_id),
        "encord_id": encord_id or None,
        "range": {"from": start.isoformat(), "to": end.isoformat(), "days": days},
        "total_hours": 0.0,
        "daily": [],
    }
    if not encord_id:
        return empty

    # Optional project scoping for team baseline.
    # Prefer the Encord hash (rows are keyed by hash); fall back to the sub_project_id.
    sp = (
        db.query(DailySheet)
        .options(load_only(DailySheet.id, DailySheet.name, DailySheet.encord_project_hash))
        .filter(DailySheet.id == sub_project_id)
        .first()
    ) if sub_project_id else None
    project_hash = sp.encord_project_hash if sp else None

    # 1. Employee's OWN hours across all projects in the date range (column-projected).
    norm_encord_id = _norm_encord(encord_id)
    my_rows = db.query(
        EncordDailyTimeSpent.metric_date,
        EncordDailyTimeSpent.time_spent_seconds,
    ).filter(
        EncordDailyTimeSpent.metric_date >= start,
        EncordDailyTimeSpent.metric_date <= end,
        func.trim(func.lower(EncordDailyTimeSpent.user_email)) == norm_encord_id,
    ).all()

    mine_by_day: dict[date, int] = defaultdict(int)
    for metric_date, secs in my_rows:
        mine_by_day[metric_date] += int(secs or 0)

    # 2. Team average (column-projected + L1 cached 60s).
    team_cache_key = (
        "team_avg", start.isoformat(), end.isoformat(), sp.id if sp else None, project_hash,
        cache_token("encord_daily_time_spent"),
    )
    cached_team = _autonex_cache.get(team_cache_key)
    if cached_team is not None:
        team_avg_by_day = cached_team
    else:
        team_base = db.query(
            EncordDailyTimeSpent.metric_date,
            EncordDailyTimeSpent.user_email,
            func.sum(EncordDailyTimeSpent.time_spent_seconds),
        ).filter(
            EncordDailyTimeSpent.metric_date >= start,
            EncordDailyTimeSpent.metric_date <= end,
            _maybe_autonex(EncordDailyTimeSpent.user_email),
        ).group_by(EncordDailyTimeSpent.metric_date, EncordDailyTimeSpent.user_email)
        if sp is not None:
            team_base = team_base.filter(
                EncordDailyTimeSpent.encord_project_hash == project_hash
            ) if project_hash else team_base.filter(EncordDailyTimeSpent.sub_project_id == sp.id)

        team_rows = team_base.all()
        team_secs_by_day: dict[date, int] = defaultdict(int)
        team_users_by_day: dict[date, set] = defaultdict(set)
        for metric_date, user_email, secs in team_rows:
            if is_autonex_email(user_email):
                team_secs_by_day[metric_date] += int(secs or 0)
                team_users_by_day[metric_date].add(user_email)
        team_avg_by_day = {
            d: _hours(team_secs_by_day[d] / len(team_users_by_day[d]))
            for d in team_users_by_day
            if team_users_by_day[d]
        }
        _autonex_cache.set(team_cache_key, team_avg_by_day)

    daily = []
    for i in range(days):
        d = start + timedelta(days=i)
        daily.append({
            "date": d.isoformat(),
            "employee_hours": _hours(mine_by_day.get(d, 0)),
            "team_avg_hours": team_avg_by_day.get(d, 0.0),
        })

    return {
        "mapped": True,
        "encord_id": encord_id,
        "sub_project_id": sp.id if sp else None,
        "sub_project_name": sp.name if sp else None,
        "range": {"from": start.isoformat(), "to": end.isoformat(), "days": days},
        "total_hours": _hours(sum(mine_by_day.values())),
        "daily": daily,
    }

@cached_get(me_router, "/leaderboard")
def get_leaderboard(
    range: Optional[str] = "month",
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    """Admin leaderboard: rank Autonex team members by platform hours over preset windows or custom dates."""
    start, end = _leaderboard_window(range, date_from, date_to)
    # The same board for everyone, so one computation serves all callers.
    return fetch_l1_l2_single_flight(
        cache_key=f"cache:leaderboard:{start}:{end}",
        l1_cache=_leaderboard_l1_cache,
        fetch_fn=lambda: _build_leaderboard(db, start, end),
        l1_ttl=120.0,
        l2_ttl=600,
        tables=_ENCORD_TABLES + ("employees", "daily_sheets"),
    )


def _leaderboard_window(range_key: Optional[str], date_from=None, date_to=None) -> tuple[date, date]:
    today = date.today()
    if range_key == "custom" and date_from:
        return _parse_date(date_from, _month_start(today)), _parse_date(date_to, today)
    if range_key == "day":
        yesterday = today - timedelta(days=1)
        return yesterday, yesterday
    if range_key == "week":
        return today - timedelta(days=6), today
    if range_key in ("year", "overall"):
        return date(today.year, 1, 1), today
    return _month_start(today), today  # "month" or default


def _by_time_spent(seconds_by_user: dict) -> list[tuple[str, int]]:
    """Ranking order. Ties break on email so a rank never flickers between requests, and
    so the leaderboard and my-ranks always agree."""
    return sorted(seconds_by_user.items(), key=lambda kv: (-kv[1], kv[0]))


def _build_leaderboard(db: Session, start: date, end: date) -> dict:
    # Summed in Postgres: a year is ~230k rows but only a few thousand groups.
    time_rows = db.query(
        EncordDailyTimeSpent.user_email,
        EncordDailyTimeSpent.workflow_stage,
        EncordDailyTimeSpent.sub_project_id,
        EncordDailyTimeSpent.encord_project_hash,
        func.sum(EncordDailyTimeSpent.time_spent_seconds).label("time_spent_seconds"),
    ).filter(
        EncordDailyTimeSpent.metric_date >= start,
        EncordDailyTimeSpent.metric_date <= end,
        _maybe_autonex(EncordDailyTimeSpent.user_email),
    ).group_by(
        EncordDailyTimeSpent.user_email,
        EncordDailyTimeSpent.workflow_stage,
        EncordDailyTimeSpent.sub_project_id,
        EncordDailyTimeSpent.encord_project_hash,
    ).all()

    act_rows = db.query(
        EncordDailyActivity.user_email,
        func.sum(EncordDailyActivity.tasks_submitted).label("tasks_submitted"),
        func.sum(EncordDailyActivity.labels_created).label("labels_created"),
    ).filter(
        EncordDailyActivity.metric_date >= start,
        EncordDailyActivity.metric_date <= end,
        _maybe_autonex(EncordDailyActivity.user_email),
    ).group_by(EncordDailyActivity.user_email).all()

    user_seconds: dict = defaultdict(int)
    annotation_seconds: dict = defaultdict(int)
    review_seconds: dict = defaultdict(int)
    tasks_submitted_by_user: dict = defaultdict(int)
    labels_created_by_user: dict = defaultdict(int)

    user_project_seconds = defaultdict(lambda: defaultdict(int))

    for r in time_rows:
        if not is_autonex_email(r.user_email):
            continue
        secs = r.time_spent_seconds or 0
        u = r.user_email
        user_seconds[u] += secs
        if _is_annotation_stage(r.workflow_stage):
            annotation_seconds[u] += secs
        if _is_review_stage(r.workflow_stage):
            review_seconds[u] += secs

        if r.sub_project_id:
            user_project_seconds[u][("id", r.sub_project_id)] += secs
        elif r.encord_project_hash:
            user_project_seconds[u][("hash", r.encord_project_hash)] += secs

    for a in act_rows:
        if not is_autonex_email(a.user_email):
            continue
        u = a.user_email
        tasks_submitted_by_user[u] += a.tasks_submitted or 0
        labels_created_by_user[u] += a.labels_created or 0

    total_team_seconds = sum(user_seconds.values())
    name_by_email = _names_for(db, user_seconds.keys())

    # Map project IDs and hashes to project names from DailySheet
    all_p_ids = {pid for pmap in user_project_seconds.values() for ptype, pid in pmap.keys() if ptype == "id"}
    all_p_hashes = {phash for pmap in user_project_seconds.values() for ptype, phash in pmap.keys() if ptype == "hash"}

    proj_name_by_id = {}
    proj_name_by_hash = {}
    if all_p_ids:
        for ds in db.query(DailySheet.id, DailySheet.name).filter(DailySheet.id.in_(all_p_ids)).all():
            proj_name_by_id[ds.id] = ds.name
    if all_p_hashes:
        for ds in db.query(DailySheet.encord_project_hash, DailySheet.name).filter(DailySheet.encord_project_hash.in_(all_p_hashes)).all():
            if ds.encord_project_hash and ds.name:
                proj_name_by_hash[ds.encord_project_hash] = ds.name

    # Pre-fetch all sheet assignments once to completely eliminate the N+1 loop query
    emp_assigned_sheet = {}
    assigned_sheets = db.query(DailySheet.name, DailySheet.assigned_employee_ids).filter(DailySheet.assigned_employee_ids.isnot(None)).all()
    for s_name, a_ids in assigned_sheets:
        if a_ids and isinstance(a_ids, list):
            for eid in a_ids:
                if eid not in emp_assigned_sheet:
                    emp_assigned_sheet[eid] = s_name

    emails = [e for e in user_seconds.keys() if e]
    # Normalized on both sides, like _names_for — otherwise a whitespace-padded
    # encord_id costs the row its avatar and designation as well as its name.
    emp_rows = db.query(Employee.encord_id, Employee.email, Employee.designation, Employee.id, Employee.avatar_url).filter(
        _encord_id_matches(emails)
        | _sql_norm_encord(Employee.email).in_(sorted({_norm_encord(e) for e in emails}))
    ).all() if emails else []

    emp_map = {}
    for enc_id, email, desig, emp_id, avatar in emp_rows:
        info = (desig, emp_id, avatar)
        if enc_id:
            emp_map[_norm_encord(enc_id)] = info
        if email:
            emp_map.setdefault(_norm_encord(email), info)

    leaderboard = []
    sorted_users = _by_time_spent(user_seconds)
    for rank, (u, secs) in enumerate(sorted_users, 1):
        hrs = _hours(secs)
        ann_hrs = _hours(annotation_seconds[u])
        rev_hrs = _hours(review_seconds[u])
        desig, emp_id, avatar_url = emp_map.get(_norm_encord(u), (None, None, None))
        pct = round((secs / total_team_seconds) * 100, 1) if total_team_seconds else 0.0

        # Determine user's primary project name
        top_proj_name = None
        if u in user_project_seconds and user_project_seconds[u]:
            sorted_projs = sorted(user_project_seconds[u].items(), key=lambda kv: kv[1], reverse=True)
            for (ptype, pval), _ in sorted_projs:
                pname = proj_name_by_id.get(pval) if ptype == "id" else proj_name_by_hash.get(pval)
                if pname:
                    top_proj_name = pname
                    break

        if not top_proj_name and emp_id:
            # Look up from pre-fetched map in O(1) time
            top_proj_name = emp_assigned_sheet.get(emp_id)

        leaderboard.append({
            "rank": rank,
            "user_email": u,
            "employee_name": name_by_email.get(u),
            "employee_id": emp_id,
            "avatar_url": avatar_url,
            "designation": desig or "Annotator / Reviewer",
            "project_name": top_proj_name or "General",
            "total_hours": hrs,
            "annotation_hours": ann_hrs,
            "review_hours": rev_hrs,
            "tasks_submitted": tasks_submitted_by_user[u],
            "labels_created": labels_created_by_user[u],
            "share_percentage": pct,
        })

    top_performer = leaderboard[0] if leaderboard else None

    result = {
        "range": {"from": start.isoformat(), "to": end.isoformat()},
        "team_summary": {
            "total_hours": _hours(total_team_seconds),
            "active_users": len(user_seconds),
            "total_tasks": sum(tasks_submitted_by_user.values()),
            "top_performer": {
                "name": (top_performer["employee_name"] or top_performer["user_email"]) if top_performer else "—",
                "hours": top_performer["total_hours"] if top_performer else 0.0,
            } if top_performer else None,
        },
        "leaderboard": leaderboard,
    }

    return result


@cached_get(me_router, "/my-ranks")
def get_my_ranks(
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    """Ultra-lightweight endpoint returning only the logged-in user's daily, weekly, and monthly ranks."""
    emp = None
    if current_user.employee_id:
        emp = db.query(Employee.encord_id, Employee.email).filter(Employee.id == current_user.employee_id).first()
    if not emp and current_user.email:
        emp = db.query(Employee.encord_id, Employee.email).filter(Employee.email == current_user.email).first()

    my_id = (emp.encord_id or "").strip().lower() if emp and emp.encord_id else (current_user.email or "").strip().lower()

    def rank(range_key: str) -> Optional[int]:
        return _rank_by_email(db, *_leaderboard_window(range_key)).get(my_id) if my_id else None

    return {"daily_rank": rank("day"), "weekly_rank": rank("week"), "monthly_rank": rank("month")}


def _rank_by_email(db: Session, start: date, end: date) -> dict[str, int]:
    """Leaderboard position of every Autonex user, without building the board itself."""

    def compute() -> dict[str, int]:
        totals = {
            email: int(seconds or 0)
            for email, seconds in db.query(
                EncordDailyTimeSpent.user_email, func.sum(EncordDailyTimeSpent.time_spent_seconds)
            ).filter(
                EncordDailyTimeSpent.metric_date >= start,
                EncordDailyTimeSpent.metric_date <= end,
                _maybe_autonex(EncordDailyTimeSpent.user_email),
            ).group_by(EncordDailyTimeSpent.user_email)
            if is_autonex_email(email)
        }
        ranks: dict[str, int] = {}
        for position, (email, _) in enumerate(_by_time_spent(totals), 1):
            ranks.setdefault(email.strip().lower(), position)
        return ranks

    return fetch_l1_l2_single_flight(
        cache_key=f"cache:leaderboard_ranks:{start}:{end}",
        l1_cache=_leaderboard_l1_cache,
        fetch_fn=compute,
        l1_ttl=120.0,
        l2_ttl=600,
        tables=("encord_daily_time_spent",),
    )
