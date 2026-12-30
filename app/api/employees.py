import copy
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from uuid import uuid4
import logging
import os
from app.utils.business_time import IST, today_ist
from app.utils.excel_export import build_excel_bytes, export_db_guard, run_single_flight_export
from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Query, Request, UploadFile

import hmac
import hashlib
import random
import string
from datetime import datetime, timezone, timedelta
from app.models.email_otp import EmailOtpVerification
from app.services.email_service import try_send_otp_email
from pydantic import BaseModel, EmailStr
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, load_only
from app.services.project_cache import InMemoryTTLCache

_admin_names_cache = InMemoryTTLCache(ttl_seconds=60.0, max_size=10, tables=("employees",))
from sqlalchemy.exc import SQLAlchemyError

from app.db.database import get_db, release_connection
from app.utils.after_response import after_response
from app.services.view_cache import cached_get
from app.constants.leave_types import is_intern, is_intern_or_contractor
from app.services.salary_crypto import encrypt_salary
from app.models.allocation import Allocation
from app.models.onboarding_pipeline import OnboardingPipeline
from app.models.employee import Employee
from app.models.leave import Leave
from app.models.notification import Notification
from app.models.side_project import SideProject
from app.models.user import User
from app.models.wfh import WFHRequest
from app.models.payroll import Salary
from app.models.daily_checkin import DailyCheckIn
from app.schemas.employee import (
    EmployeeCreate,
    EmployeeUpdate,
    EmployeeResponse,
)
from app.services.auth_service import (
    get_current_user,
    has_team_read,
    hash_password,
    require_role,
)
from app.services.email_service import try_send_email_changed_email
from app.services.identity_validator import check_duplicate_identity
from app.services import audit_service
from app.services import document_service as _doc_svc
from app.services import internship_service

# Column → display name for audit diffs. Anything unmapped falls back to a humanised
# column name, so a new field still shows up rather than being silently dropped.
# Keys must be real Employee columns — see app/models/employee.py.
EMPLOYEE_FIELD_LABELS = {
    "name": "Name",
    "email": "Email",
    "phone": "Phone",
    "designation": "Designation",
    "employee_type": "Employee type",
    "work_model": "Work model",
    "status": "Status",
    "working_hours_per_day": "Working hours/day",
    "weekly_availability": "Weekly availability",
    "productivity_baseline": "Productivity baseline",
    "skills": "Skills",
    "encord_id": "Encord ID",
    "razorpay_email": "Razorpay email",
    "slack_user_id": "Slack user ID",
    "date_of_joining": "Date of joining",
    "converted_to_fulltime_at": "Full-time start date",
    "internship_end_date": "Internship end date",
    "mentor_id": "Mentor",
}


from app.services.slack_service import (
    try_get_or_cache_employee_slack_user_id,
    try_lookup_employee_avatar,
    try_lookup_user_avatar_by_email,
    try_notify_employee_promoted_fulltime,
)

# Avatars live in Supabase Storage, never on disk. The host filesystem is
# ephemeral on both Railway and Vercel, so a locally-written file is gone by the
# next deploy while employees.avatar_url still points at it — the picture then
# 404s and the UI silently falls back to initials, which reads as data loss.
from app.services.storage_service import (
    AVATAR_BUCKET,
    delete_from_bucket,
    is_supabase_configured,
    upload_to_bucket,
)

# Extension -> the Content-Type Supabase should serve the object with. Doubles as
# the allowlist, so the two can never disagree.
AVATAR_CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
ALLOWED_AVATAR_EXTENSIONS = set(AVATAR_CONTENT_TYPES)
MAX_AVATAR_BYTES = 5 * 1024 * 1024  # 5 MB

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/employees",
    tags=["Employees"],
    dependencies=[Depends(get_current_user)],
)

@cached_get(router, "/slim")
def get_employees_slim(
    status: Optional[str] = None,
    team_only: bool = False,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    """Ultra-lightweight endpoint for dropdowns."""
    query = db.query(
        Employee.id, Employee.name, Employee.designation, 
        Employee.status, Employee.employee_type, Employee.skills, Employee.email, Employee.avatar_url
    )

    if status:
        query = query.filter(Employee.status == status)

    from app.services import project_scope
    if team_only and current_user.role in ("pm", "team_lead") and not project_scope.has_full_access(current_user):
        manageable = project_scope.get_manageable_employee_ids(db, current_user)
        if manageable is not None:
            if not manageable:
                return []
            query = query.filter(Employee.id.in_(manageable))

    emps = query.all()
    return [{"id": e[0], "name": e[1], "designation": e[2], "status": e[3], "employee_type": e[4], "skills": e[5], "email": e[6], "avatar_url": e[7]} for e in emps]


@router.get("/{employee_id}/active-projects")
def get_employee_active_projects(
    employee_id: int,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    """Fetches the active projects a specific employee (Team Lead or PM) leads or manages.
    Optimized for Supabase 14-connection pool:
    - Zero column bloat: strictly projects DailySheet.id and DailySheet.name (Law 2)
    - Adheres to Law 7: derives project scoping strictly from daily_sheets and allocations (no ghost projects)
    - Total execution time: < 15ms
    """
    from app.models.allocation import Allocation
    from app.models.project import DailySheet
    from app.services.project_scope import _as_int_set

    # 1. Active worker/lead allocations (strict single-column projection)
    alloc_pids = {
        r[0]
        for r in db.query(Allocation.sub_project_id)
        .filter(
            Allocation.employee_id == employee_id,
            Allocation.is_active == True,
            Allocation.sub_project_id.isnot(None),
        )
        .all()
    }

    # 2. Daily sheets where employee is in assigned_employee_ids (direct PM slot)
    # Strictly filter out inactive/archived statuses: completed, on-hold, cancelled, archived
    # Also exclude the internal Week 1 Training daily sheet so candidates aren't assigned training as target project
    INACTIVE_STATUSES = {"completed", "on-hold", "cancelled", "archived"}
    direct_sheets = (
        db.query(DailySheet.id, DailySheet.name, DailySheet.assigned_employee_ids)
        .filter(
            DailySheet.project_status.isnot(None),
            ~func.lower(DailySheet.project_status).in_(INACTIVE_STATUSES),
            ~DailySheet.name.ilike("%Week 1 training%"),
            ~DailySheet.project_type.ilike("training"),
        )
        .all()
    )

    matching_projects = []
    for sheet_id, sheet_name, assigned_ids in direct_sheets:
        if sheet_id in alloc_pids or employee_id in _as_int_set(assigned_ids):
            matching_projects.append({"id": sheet_id, "name": sheet_name})

    matching_projects.sort(key=lambda x: x["name"])
    return matching_projects

import secrets
from app.services.email_service import try_send_signup_approved_email
from app.schemas.employee import EmployeeCreateResponse

def _gen_temp_password(length: int = 8) -> str:
    """Generate a URL-safe random temporary password."""
    return secrets.token_urlsafe(length)

# Self-service email changes are confined to the company domain — an employee can
# move their login onto their real work address, but not onto an arbitrary one.
COMPANY_EMAIL_DOMAIN = os.getenv("COMPANY_EMAIL_DOMAIN", "autonexai360.com").strip().lower().lstrip("@")
EMPLOYEE_PORTAL_URL = os.getenv("EMPLOYEE_PORTAL_URL", "https://pmportal.autonexai360.com/login/employee")
from app.constants.designations import DESIGNATION_ROLE_MAP


def get_user_role_from_designation(designation: str | None) -> str:
    return DESIGNATION_ROLE_MAP.get(designation, "employee")


def _sync_employee_to_salary(
    db: Session,
    employee: Employee,
    old_name: Optional[str] = None,
    name_changed: bool = False,
    type_changed: bool = False,
    status_changed: bool = False,
) -> Optional[Salary]:
    """Atomically synchronize employee profile changes (name, employment type, status)
    to the corresponding record in the `salary` table.
    Matches by employee_id first, falling back to normalized name (old_name first, then current name).
    Prevents duplicate salary account creation and ensures immediate UI reflection in the Payroll tab.
    """
    try:
        from app.models.payroll import Salary

        salary_record = None
        # 1. Match by employee_id first if column exists and is set
        if hasattr(Salary, "employee_id"):
            salary_record = db.query(Salary).filter(Salary.employee_id == employee.id).first()

        # 2. Fall back to normalized name matching (column-projected, single-row load)
        if not salary_record:
            all_salaries = db.query(Salary.id, Salary.full_name).all()
            norm_old = " ".join((old_name or "").lower().split()) if old_name else None
            norm_curr = " ".join((employee.name or "").lower().split()) if employee.name else None
            matched_sid = None

            if norm_old:
                for sid, sname in all_salaries:
                    if sname and " ".join(sname.lower().split()) == norm_old:
                        matched_sid = sid
                        break

            if matched_sid is None and norm_curr:
                for sid, sname in all_salaries:
                    if sname and " ".join(sname.lower().split()) == norm_curr:
                        matched_sid = sid
                        break

            if matched_sid is not None:
                salary_record = db.query(Salary).filter(Salary.id == matched_sid).first()

        if salary_record:
            # Bind foreign key
            if hasattr(Salary, "employee_id"):
                salary_record.employee_id = employee.id

            # Sync name
            if name_changed or (old_name and salary_record.full_name != employee.name):
                salary_record.full_name = employee.name

            # Sync employment type
            if type_changed or salary_record.employment_type != employee.employee_type:
                salary_record.employment_type = employee.employee_type

            # Sync active/inactive status
            if status_changed:
                salary_record.status = "Inactive" if employee.status == "archived" else "Active"

        return salary_record
    except Exception as exc:
        logger.warning("[_sync_employee_to_salary] Failed to sync Salary: %s", exc)
        return None


def _sync_employee_leadership_across_projects(db: Session, employee: Employee) -> None:
    """When an employee's designation changes (e.g. to/from Team Lead or PM),
    automatically sync leadership counts and assigned_employee_ids across all projects they are on.
    """
    from app.models.allocation import Allocation
    from app.models.project import Project
    from app.services import project_scope
    from app.api.allocations import sync_project_allocations, _is_team_lead

    # 1. Find all projects the employee is actively allocated to
    alloc_project_ids = [
        a.sub_project_id for a in db.query(Allocation.sub_project_id).filter(
            Allocation.employee_id == employee.id,
            Allocation.is_active == True,
        ).all() if a.sub_project_id
    ]
    affected_project_ids = set(alloc_project_ids)

    # 2. Also find all projects where employee is in assigned_employee_ids (column-projected)
    all_candidate_projects = db.query(Project.id, Project.assigned_employee_ids).filter(
        Project.assigned_employee_ids.isnot(None)
    ).all()
    for pid, assigned_raw in all_candidate_projects:
        assigned_list = [int(x) for x in (assigned_raw or []) if str(x).isdigit()]
        if employee.id in assigned_list:
            affected_project_ids.add(pid)

    norm_desig = project_scope._normalise(employee.designation)
    is_pm_desig = (
        norm_desig in project_scope.ADMIN_ONLY_SUBJECT_DESIGNATIONS
        or any(k in (employee.designation or "").lower() for k in ("manager", "admin", "hr", "pm"))
    )
    is_tl_desig = _is_team_lead(employee)

    # Sync role_tags on employee's active allocations
    active_allocs = db.query(Allocation).filter(
        Allocation.employee_id == employee.id,
        Allocation.is_active == True,
    ).all()
    for a in active_allocs:
        tags = [t for t in (a.role_tags or []) if t.strip().lower() not in ("team lead", "team_lead", "tl", "pm", "project manager", "program manager")]
        if is_tl_desig:
            tags.append("Team Lead")
        elif is_pm_desig:
            tags.append("PM")
        a.role_tags = tags

    affected = db.query(Project).filter(Project.id.in_(affected_project_ids)).all() if affected_project_ids else []
    for proj in affected:
        pid = proj.id
        cur_assigned = [int(x) for x in (proj.assigned_employee_ids or []) if str(x).isdigit()]

        if is_pm_desig and pid in alloc_project_ids and employee.id not in cur_assigned:
            cur_assigned.append(employee.id)
            proj.assigned_employee_ids = cur_assigned
            from sqlalchemy.orm.attributes import flag_modified
            flag_modified(proj, "assigned_employee_ids")
        elif not is_pm_desig and employee.id in cur_assigned:
            proj.assigned_employee_ids = [x for x in cur_assigned if x != employee.id]
            from sqlalchemy.orm.attributes import flag_modified
            flag_modified(proj, "assigned_employee_ids")

        # Dynamically sync lead and manager counts and manpower
        sync_project_allocations(db, pid)



def check_employee_access(employee: Employee, current_user: User):
    if has_team_read(current_user):
        return
    is_self = (current_user.employee_id == employee.id) or (current_user.email == employee.email)
    if not is_self:
        raise HTTPException(status_code=403, detail="Access denied")


def _generate_letter(
    employee_id: int, doc_type: str, uploaded_by: Optional[int], values: Optional[dict] = None
) -> None:
    """Background: create an offer letter. Opens its own session; the request's is closed."""
    from app.db.database import SessionLocal

    db = SessionLocal()
    try:
        _doc_svc.generate_document(
            employee_id=employee_id, doc_type=doc_type, db=db, uploaded_by=uploaded_by,
            dynamic_data=values,
        )
    except Exception as exc:
        db.rollback()
        logger.warning("Auto-generation of %s failed for employee %s: %s", doc_type, employee_id, exc)
    finally:
        db.close()


def _notify_promoted_to_fulltime(employee_id: int, name: str, designation: Optional[str]) -> None:
    """Background: Slack DM to a newly full-time employee, with no connection held meanwhile."""
    from app.db.database import SessionLocal

    db = SessionLocal()
    try:
        employee = db.query(Employee).filter(Employee.id == employee_id).first()
        slack_uid = employee and (
            employee.slack_user_id or try_get_or_cache_employee_slack_user_id(db, employee)
        )
        release_connection(db)
        try_notify_employee_promoted_fulltime(
            employee_slack_user_id=slack_uid, employee_name=name, designation=designation
        )
    except Exception as exc:
        logger.warning("Promotion Slack message failed for employee %s: %s", employee_id, exc)
    finally:
        db.close()


# ✅ CREATE EMPLOYEE
@router.post("", response_model=EmployeeCreateResponse)
def create_employee(
    payload: EmployeeCreate,
    http_request: Request,
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "pm")),
):
    # Enforce unique physical identity check
    check_duplicate_identity(db, email=payload.email, phone=payload.phone)

    if payload.internship_end_date and current_user.role not in ("admin", "hr"):
        raise HTTPException(status_code=403, detail="Only Admin or HR can set the internship end date.")

    data = payload.dict()
    # Salary is encrypted at rest — never store the plaintext column.
    plain_salary = data.pop("base_salary", None)
    employee = Employee(**data)
    if employee.employee_type == "Full-time" and not employee.converted_to_fulltime_at:
        from datetime import timezone
        employee.converted_to_fulltime_at = datetime.now(timezone.utc).replace(tzinfo=None)
    if plain_salary is not None:
        employee.base_salary_enc = encrypt_salary(plain_salary)
    db.add(employee)
    db.flush()
    if employee.internship_end_date:
        internship_service.set_end_date(db, employee, employee.internship_end_date)

    temp_password = _gen_temp_password()
    user = User(
        email=employee.email,
        password_hash=hash_password(temp_password),
        name=employee.name,
        role=get_user_role_from_designation(employee.designation),
        employee_id=employee.id,
        skills=employee.skills or [],
        is_active=True,
        must_change_password=True,
        razorpay_email=employee.razorpay_email,
    )
    db.add(user)

    audit_service.record(
        db,
        actor=current_user,
        action="employee.created",
        category="Employees",
        action_type="Created",
        entity_type="employee",
        entity_id=employee.id,
        entity_name=employee.name,
        subject_employee_id=employee.id,
        subject_name=employee.name,
        details=audit_service.changes(
            audit_service.field_diff("Designation", None, employee.designation),
            audit_service.field_diff("Employee type", None, employee.employee_type),
            audit_service.field_diff("Email", None, employee.email),
            audit_service.field_diff("Login role", None, user.role),
            # Deliberately records only *whether* a salary was set, never the figure —
            # the plaintext lives nowhere and the audit log must not become the one place
            # it does.
            audit_service.field_diff(
                "Salary", None, "set" if plain_salary is not None else None
            ),
        ),
        summary=(
            f"Created employee {employee.name} ({employee.designation or 'no designation'})"
            f" with a {user.role} login"
        ),
        request=http_request,
    )

    db.commit()
    db.refresh(employee)

    # Letter and email run after the response: building a PDF, uploading it and sending mail
    # take seconds, and none of it changes what the caller gets back.
    if is_intern_or_contractor(employee.employee_type):
        after_response(
            background_tasks, _generate_letter, employee.id, "internship_offer_letter", current_user.id
        )

    # Deliver welcome email with credentials to employee
    portal_url = (
        "https://pmportal.autonexai360.com/login/admin" if user.role in ("admin", "hr")
        else "https://pmportal.autonexai360.com/login/pm" if user.role in ("pm", "team_lead")
        else EMPLOYEE_PORTAL_URL
    )
    after_response(
        background_tasks,
        try_send_signup_approved_email,
        to_email=employee.email,
        to_name=employee.name,
        temp_password=temp_password,
        portal_url=portal_url,
    )

    # ── Non-blocking dynamic cluster sync ─────────────────────────────────────────
    try:
        from app.services.cluster_service import sync_dynamic_clusters_for_employee
        with db.begin_nested():
            sync_dynamic_clusters_for_employee(db, employee.id)
        db.commit()
    except Exception as _c_exc:
        db.rollback()
        logging.getLogger(__name__).warning(
            "Non-blocking dynamic cluster sync failed for employee %s: %s",
            employee.id,
            _c_exc,
        )

    response_data = EmployeeCreateResponse.model_validate(employee)
    response_data.temp_password = temp_password
    response_data.portal_url = portal_url
    return response_data



# ✅ LIST EMPLOYEES
@cached_get(router, "", response_model=list[EmployeeResponse], dependencies=[Depends(require_role("admin", "pm", "team_lead"))])
def list_employees(
    status: str = None,
    include_archived: bool = False,
    search: Optional[str] = Query(
        default=None,
        max_length=200,
        description="Substring match on name, email or Encord ID (case-insensitive).",
    ),
    team_only: bool = False,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    query = db.query(Employee)

    if team_only:
        from app.services import project_scope
        manageable = project_scope.get_manageable_employee_ids(db, current_user)
        if manageable is not None:
            if not manageable:
                return []
            query = query.filter(Employee.id.in_(manageable))

    from app.models.leave import Leave
    today = today_ist()
    on_leave_ids = db.query(Leave.employee_id).filter(
        Leave.start_date <= today,
        Leave.end_date >= today,
        Leave.status != "rejected"
    ).distinct()

    allocated_employee_ids = db.query(Allocation.employee_id).filter(
        Allocation.is_active == True,
        Allocation.employee_id.isnot(None)
    ).distinct()

    if status == "idle":
        query = query.filter(
            Employee.status != "archived",
            Employee.id.notin_(allocated_employee_ids),
            Employee.id.notin_(on_leave_ids)
        )
    elif status == "inactive":
        query = query.filter(
            Employee.status != "archived",
            Employee.id.in_(on_leave_ids)
        )
    elif status == "active":
        query = query.filter(
            Employee.status != "archived",
            Employee.id.notin_(on_leave_ids),
            Employee.id.in_(allocated_employee_ids)
        )
    elif status == "archived":
        query = query.filter(Employee.status == "archived")
    elif not include_archived:
        query = query.filter(Employee.status != "archived")
    if search and search.strip():
        # Encord IDs (annotator247_theta@encord.ai) are the reason this filter exists
        # server-side: they are only worth typing in full, and a chunk of the roster
        # has none, so the client cannot reliably answer "who owns this ID?".
        # ``trim`` on the column because some stored IDs carry leading whitespace
        # from the sheet they were imported from — without it those never match.
        term = f"%{search.strip()}%"
        query = query.filter(
            or_(
                Employee.name.ilike(term),
                Employee.email.ilike(term),
                func.trim(Employee.encord_id).ilike(term),
            )
        )
    return query.order_by(Employee.id.desc()).all()
def _build_filtered_employees_query(
    db: Session,
    current_user: User,
    status: Optional[str] = None,
    include_archived: bool = False,
    search: Optional[str] = None,
    col_type: Optional[str] = None,
    col_designation: Optional[str] = None,
    skill: Optional[str] = None,
    designation: Optional[str] = None,
    sort_by: Optional[str] = None,
    time_filter: Optional[str] = None,
    time_from: Optional[str] = None,
    time_to: Optional[str] = None,
    office_floor: Optional[str] = None,
    col_work_model: Optional[str] = None,
    team_only: bool = False,
):
    query = db.query(Employee)

    if team_only:
        from app.services.project_scope import get_authorized_project_ids, has_full_access

        if not has_full_access(current_user):
            scoped_project_ids = get_authorized_project_ids(db, current_user)
            if scoped_project_ids:
                alloc_subq = (
                    db.query(Allocation.employee_id)
                    .filter(
                        Allocation.sub_project_id.in_(scoped_project_ids),
                        Allocation.is_active == True,
                    )
                    .subquery()
                )
                query = query.filter(Employee.id.in_(alloc_subq))
            else:
                query = query.filter(Employee.id == -1)

    if search and search.strip():
        from app.models.project import DailySheet
        from app.models.parent_project import MainProject
        from app.models.sub_project import SubProject as HierarchySubProject
        from sqlalchemy.orm import aliased

        MainProjectManager = aliased(Employee)
        HierarchyManager = aliased(Employee)

        query = query.outerjoin(
            Allocation, (Allocation.employee_id == Employee.id) & (Allocation.is_active == True)
        ).outerjoin(
            DailySheet, Allocation.sub_project_id == DailySheet.id
        ).outerjoin(
            MainProject, DailySheet.main_project_id == MainProject.id
        ).outerjoin(
            HierarchySubProject, DailySheet.sub_project_id == HierarchySubProject.id
        ).outerjoin(
            MainProjectManager, MainProject.program_manager_id == MainProjectManager.id
        ).outerjoin(
            HierarchyManager, HierarchySubProject.pm_id == HierarchyManager.id
        )

        term = f"%{search.strip()}%"
        query = query.filter(
            or_(
                Employee.name.ilike(term),
                Employee.email.ilike(term),
                func.trim(Employee.encord_id).ilike(term),
                DailySheet.name.ilike(term),
                MainProject.name.ilike(term),
                HierarchySubProject.name.ilike(term),
            )
        )
        query = query.distinct(Employee.id)

    if col_type:
        type_conditions = []
        for t in [x.strip().lower() for x in col_type.split(",")]:
            if t == "full-time":
                type_conditions.append(Employee.employee_type.ilike("%full%"))
            elif t == "intern":
                type_conditions.append(Employee.employee_type.ilike("%intern%"))
            elif t == "contract":
                type_conditions.append(or_(Employee.employee_type.ilike("%contract%"), Employee.employee_type.ilike("%part%")))
            else:
                type_conditions.append(func.lower(Employee.employee_type) == t)
        if type_conditions:
            query = query.filter(or_(*type_conditions))

    if col_designation:
        desig_conditions = []
        for d in [x.strip().lower() for x in col_designation.split(",")]:
            if d == "manager":
                desig_conditions.append(or_(Employee.designation.ilike("%manager%"), Employee.designation.ilike("%pm%"), Employee.designation.ilike("%admin%")))
            elif d == "annotator":
                desig_conditions.append(or_(Employee.designation.ilike("%annotator%"), Employee.designation.ilike("%reviewer%")))
            elif d == "tl":
                desig_conditions.append(or_(Employee.designation.ilike("%lead%"), Employee.designation.ilike("%tl%"), Employee.designation.ilike("%admin%")))
            else:
                desig_conditions.append(func.lower(Employee.designation) == d)
        if desig_conditions:
            query = query.filter(or_(*desig_conditions))

    if col_work_model:
        wm_conditions = [func.upper(Employee.work_model) == wm for wm in [x.strip().upper() for x in col_work_model.split(",")]]
        if wm_conditions:
            query = query.filter(or_(*wm_conditions))

    if designation:
        desigs = [d.strip() for d in designation.split(",")]
        query = query.filter(Employee.designation.in_(desigs))

    if skill:
        from sqlalchemy import cast, String
        skill_conditions = [
            cast(Employee.skills, String).ilike(f'%"{s}"%')
            for s in [x.strip() for x in skill.split(",")]
        ]
        if skill_conditions:
            query = query.filter(or_(*skill_conditions))

    if time_filter or time_from or time_to or office_floor:
        from app.api.checkins import _apply_time_filter
        today = today_ist()
        checkin_q = db.query(DailyCheckIn.employee_id).filter(DailyCheckIn.checkin_date == today)
        if office_floor:
            floors = [f.strip() for f in office_floor.split(",") if f.strip()]
            if floors:
                checkin_q = checkin_q.filter(DailyCheckIn.office_floor.in_(floors))
        if time_filter or time_from or time_to:
            checkin_q = _apply_time_filter(checkin_q, time_filter, time_from, time_to, today)
        matching_emp_ids = [r[0] for r in checkin_q.all() if r[0]]
        query = query.filter(Employee.id.in_(matching_emp_ids if matching_emp_ids else [-1]))

    today = today_ist()
    on_leave_ids = db.query(Leave.employee_id).filter(
        Leave.start_date <= today,
        Leave.end_date >= today,
        Leave.status != "rejected",
    ).distinct()

    allocated_employee_ids = db.query(Allocation.employee_id).filter(
        Allocation.is_active == True,
        Allocation.employee_id.isnot(None),
    ).distinct()

    if status == "idle":
        query = query.filter(
            Employee.status != "archived",
            Employee.id.notin_(allocated_employee_ids),
            Employee.id.notin_(on_leave_ids),
        )
    elif status == "inactive":
        query = query.filter(
            Employee.status != "archived",
            Employee.id.in_(on_leave_ids),
        )
    elif status == "active":
        query = query.filter(
            Employee.status != "archived",
            Employee.id.notin_(on_leave_ids),
            Employee.id.in_(allocated_employee_ids),
        )
    elif status == "archived":
        query = query.filter(Employee.status == "archived")
    elif not include_archived:
        query = query.filter(Employee.status != "archived")

    if sort_by == "name-asc":
        query = query.order_by(Employee.name.asc())
    elif sort_by == "name-desc":
        query = query.order_by(Employee.name.desc())
    else:
        query = query.order_by(Employee.id.desc())

    return query, on_leave_ids


def _hydrate_employee_items(
    db: Session,
    items: list[Employee],
    on_leave_ids,
    include_full_schema: bool = True,
) -> list[dict]:
    emp_ids = [e.id for e in items]
    if include_full_schema:
        emp_dict = {e.id: EmployeeResponse.model_validate(e).model_dump(mode="json") for e in items}
    else:
        emp_dict = {
            e.id: {
                "id": e.id,
                "name": e.name,
                "email": e.email,
                "designation": e.designation,
                "employee_type": e.employee_type,
                "date_of_joining": e.date_of_joining.isoformat() if e.date_of_joining else None,
                "work_model": e.work_model,
                "status": e.status,
            }
            for e in items
        }

    if emp_ids:
        from app.models.project import DailySheet

        allocations = (
            db.query(Allocation)
            .filter(Allocation.employee_id.in_(emp_ids), Allocation.is_active == True)
            .all()
        )
        ds_ids = list({a.sub_project_id for a in allocations if a.sub_project_id})
        daily_sheets = (
            db.query(DailySheet.id, DailySheet.name, DailySheet.assigned_employee_ids)
            .filter(DailySheet.id.in_(ds_ids))
            .all()
            if ds_ids
            else []
        )
        ds_by_id = {ds.id: ds for ds in daily_sheets}

        all_ds_ids = [ds.id for ds in daily_sheets]
        project_alloc_rows = (
            db.query(Allocation.sub_project_id, Allocation.employee_id, Allocation.role_tags)
            .filter(Allocation.sub_project_id.in_(all_ds_ids), Allocation.is_active == True)
            .all()
        ) if all_ds_ids else []

        candidate_emp_ids = set()
        for ds in daily_sheets:
            for raw_id in (ds.assigned_employee_ids or []):
                try:
                    candidate_emp_ids.add(int(raw_id))
                except (TypeError, ValueError):
                    pass

        LEAD_TAG_TERMS = {"team lead", "lead", "tl"}
        company_lead_ids = {
            r[0] for r in db.query(Employee.id).filter(
                func.lower(Employee.designation).in_(["team lead", "lead", "tl"])
            ).all()
        }

        for _, a_emp_id, role_tags in project_alloc_rows:
            if a_emp_id:
                is_tagged_lead = any((t or "").strip().lower() in LEAD_TAG_TERMS for t in (role_tags or []))
                if is_tagged_lead or (a_emp_id in company_lead_ids):
                    candidate_emp_ids.add(a_emp_id)

        emp_meta = {}
        if candidate_emp_ids:
            records = db.query(Employee.id, Employee.name, Employee.designation).filter(
                Employee.id.in_(candidate_emp_ids)
            ).all()
            emp_meta = {
                e.id: {
                    "name": e.name,
                    "designation": (e.designation or "").strip().lower(),
                }
                for e in records
            }

        ds_pm_ids = {}
        ds_lead_ids = {}
        all_resolved_mgr_ids = set()

        for ds in daily_sheets:
            assigned_ids = set()
            for raw_id in (ds.assigned_employee_ids or []):
                try:
                    assigned_ids.add(int(raw_id))
                except (TypeError, ValueError):
                    pass

            pm_ids = {i for i in assigned_ids if emp_meta.get(i, {}).get("designation") not in LEAD_TAG_TERMS}
            lead_ids = {i for i in assigned_ids if emp_meta.get(i, {}).get("designation") in LEAD_TAG_TERMS}
            for sub_id, a_emp_id, role_tags in project_alloc_rows:
                if sub_id == ds.id and a_emp_id:
                    is_lead_tag = any((t or "").strip().lower() in LEAD_TAG_TERMS for t in (role_tags or []))
                    is_lead_desig = emp_meta.get(a_emp_id, {}).get("designation") in LEAD_TAG_TERMS
                    if is_lead_tag or is_lead_desig:
                        lead_ids.add(a_emp_id)

            ds_pm_ids[ds.id] = pm_ids
            ds_lead_ids[ds.id] = lead_ids
            all_resolved_mgr_ids.update(pm_ids | lead_ids)

        mgr_by_id = {eid: emp_meta[eid]["name"] for eid in all_resolved_mgr_ids if eid in emp_meta}

        emp_pms = {e.id: set() for e in items}
        emp_leads = {e.id: set() for e in items}
        emp_projects = {e.id: [] for e in items}

        for alloc in allocations:
            ds = ds_by_id.get(alloc.sub_project_id)
            if not ds:
                continue

            proj_name = ds.name
            if proj_name not in emp_projects[alloc.employee_id]:
                emp_projects[alloc.employee_id].append(proj_name)

            for pid in ds_pm_ids.get(ds.id, set()):
                if pid in mgr_by_id:
                    emp_pms[alloc.employee_id].add(mgr_by_id[pid])
            for lid in ds_lead_ids.get(ds.id, set()):
                if lid in mgr_by_id:
                    emp_leads[alloc.employee_id].add(mgr_by_id[lid])

        for e in items:
            eid = e.id
            e_dict = emp_dict[eid]
            e_dict["assigned_projects"] = emp_projects.get(eid, [])

            pms_for_emp = emp_pms.get(eid, set())
            leads_for_emp = emp_leads.get(eid, set())

            if pms_for_emp:
                e_dict["managers"] = sorted(list(pms_for_emp))
            elif leads_for_emp:
                e_dict["managers"] = sorted(list(leads_for_emp))
            elif e_dict["assigned_projects"]:
                e_dict["managers"] = ["Unassigned"]
            else:
                e_dict["managers"] = []

        admin_names = _admin_names_cache.get("active_admins")
        if admin_names is None:
            admin_names = [
                r[0]
                for r in db.query(Employee.name)
                .filter(Employee.designation.ilike("Admin"), Employee.status == "active")
                .all()
            ]
            _admin_names_cache.set("active_admins", admin_names)

        for eid, e_dict in emp_dict.items():
            desig = (e_dict.get("designation") or "").lower()
            if desig in ("admin", "hr"):
                e_dict["managers"] = []
            elif "program manager" in desig or desig == "pm":
                e_dict["managers"] = admin_names.copy()

        today = today_ist()
        today_checkins = (
            db.query(DailyCheckIn)
            .options(
                load_only(
                    DailyCheckIn.employee_id,
                    DailyCheckIn.checked_in_at,
                    DailyCheckIn.office_floor,
                    DailyCheckIn.work_mode,
                )
            )
            .filter(
                DailyCheckIn.employee_id.in_(emp_ids),
                DailyCheckIn.checkin_date == today,
            )
            .all()
        )
        checkin_by_emp = {c.employee_id: c for c in today_checkins}
        on_leave_set = {r[0] for r in on_leave_ids.all()}

        for eid, e_dict in emp_dict.items():
            chk = checkin_by_emp.get(eid)
            e_dict["is_on_leave"] = eid in on_leave_set
            if chk:
                e_dict["today_checked_in_at"] = (
                    chk.checked_in_at.isoformat() if chk.checked_in_at else None
                )
                e_dict["today_office_floor"] = chk.office_floor
                e_dict["today_work_mode"] = chk.work_mode
            else:
                e_dict["today_checked_in_at"] = None
                e_dict["today_office_floor"] = None
                e_dict["today_work_mode"] = None

    return [emp_dict[e.id] for e in items]


def _format_employee_date(val) -> str:
    if not val:
        return "—"
    try:
        d = date.fromisoformat(str(val)[:10])
        return f"{d.strftime('%b')} {d.day}, {d.year}"
    except Exception:
        return str(val)


def _format_employee_checkin(row: dict) -> str:
    if row.get("is_on_leave"):
        return "On Leave"
    checked_in_at = row.get("today_checked_in_at")
    if not checked_in_at:
        return "—"
    try:
        dt = datetime.fromisoformat(str(checked_in_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        time_str = dt.astimezone(IST).strftime("%I:%M %p").lstrip("0")
    except Exception:
        time_str = str(checked_in_at)
    work_mode = row.get("today_work_mode")
    floor = row.get("today_office_floor")
    if work_mode == "WFO" and floor:
        return f"{time_str} · Floor {floor}"
    if work_mode:
        return f"{time_str} · {work_mode}"
    return time_str


@router.get("/export", dependencies=[Depends(require_role("admin", "pm"))])
def export_employees_excel(
    status: str = None,
    include_archived: bool = False,
    search: Optional[str] = Query(default=None, max_length=200),
    col_type: Optional[str] = None,
    col_designation: Optional[str] = None,
    skill: Optional[str] = None,
    designation: Optional[str] = None,
    sort_by: Optional[str] = None,
    time_filter: Optional[str] = None,
    time_from: Optional[str] = None,
    time_to: Optional[str] = None,
    office_floor: Optional[str] = None,
    col_work_model: Optional[str] = None,
    team_only: bool = False,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    """Export filtered employees to Excel (.xlsx) matching the Employees table."""
    scope_key = f"user:{current_user.id}" if team_only else "all"
    flight_key = (
        "employees",
        scope_key,
        status,
        include_archived,
        search,
        col_type,
        col_designation,
        skill,
        designation,
        sort_by,
        time_filter,
        time_from,
        time_to,
        office_floor,
        col_work_model,
        team_only,
    )

    headers = [
        "Employee",
        "Email",
        "Designation",
        "Type",
        "Date of Joining",
        "Work Model",
        "Reporting Manager",
        "Today's Check-in",
        "Assigned Projects",
        "Status",
    ]

    def _produce():
        with export_db_guard(db):
            query, on_leave_ids = _build_filtered_employees_query(
                db=db,
                current_user=current_user,
                status=status,
                include_archived=include_archived,
                search=search,
                col_type=col_type,
                col_designation=col_designation,
                skill=skill,
                designation=designation,
                sort_by=sort_by,
                time_filter=time_filter,
                time_from=time_from,
                time_to=time_to,
                office_floor=office_floor,
                col_work_model=col_work_model,
                team_only=team_only,
            )
            items = query.all()
            rows_data = _hydrate_employee_items(db, items, on_leave_ids, include_full_schema=False)

        excel_rows = []
        for row in rows_data:
            managers = row.get("managers") or []
            assigned_projects = row.get("assigned_projects") or []
            row_status = (row.get("status") or "").lower()
            if row_status == "inactive":
                proj_display = "—"
            elif not assigned_projects:
                proj_display = "Idle"
            else:
                proj_display = ", ".join(assigned_projects)

            excel_rows.append([
                row.get("name") or "—",
                row.get("email") or "—",
                row.get("designation") or "—",
                row.get("employee_type") or "—",
                _format_employee_date(row.get("date_of_joining")),
                row.get("work_model") or "WFO",
                ", ".join(managers) if managers else "—",
                _format_employee_checkin(row),
                proj_display,
                (row.get("status") or "active").title(),
            ])

        filename = f"employees_{status}.xlsx" if status else "employees.xlsx"
        return build_excel_bytes("Employees", headers, excel_rows), filename

    return run_single_flight_export(flight_key, _produce)


@cached_get(router, "/paginated", response_model=dict, dependencies=[Depends(require_role("admin", "pm"))])
def list_employees_paginated(
    page: int = Query(1, ge=1),
    limit: int = Query(10, ge=1, le=100),
    status: str = None,
    include_archived: bool = False,
    search: Optional[str] = Query(
        default=None,
        max_length=200,
        description="Substring match on name, email or Encord ID (case-insensitive).",
    ),
    col_type: Optional[str] = None,
    col_designation: Optional[str] = None,
    skill: Optional[str] = None,
    designation: Optional[str] = None,
    sort_by: Optional[str] = None,
    time_filter: Optional[str] = None,
    time_from: Optional[str] = None,
    time_to: Optional[str] = None,
    office_floor: Optional[str] = None,
    col_work_model: Optional[str] = None,
    team_only: bool = False,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    query, on_leave_ids = _build_filtered_employees_query(
        db=db,
        current_user=current_user,
        status=status,
        include_archived=include_archived,
        search=search,
        col_type=col_type,
        col_designation=col_designation,
        skill=skill,
        designation=designation,
        sort_by=sort_by,
        time_filter=time_filter,
        time_from=time_from,
        time_to=time_to,
        office_floor=office_floor,
        col_work_model=col_work_model,
        team_only=team_only,
    )
    if page == 1:
        peek = query.limit(limit + 1).all()
        if len(peek) <= limit:
            items = peek
            total = len(items)
        else:
            items = peek[:limit]
            total = query.count()
    else:
        total = query.count()
        items = query.offset((page - 1) * limit).limit(limit).all()
    final_items = _hydrate_employee_items(db, items, on_leave_ids)

    return {
        "items": final_items,
        "total": total,
        "page": page,
        "limit": limit
    }


@router.get("/{employee_id}/list-page", dependencies=[Depends(require_role("admin", "pm"))])
def employee_list_page(
    employee_id: int,
    limit: int = Query(10, ge=1, le=100),
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    """Which page of the unfiltered `/paginated` list (newest first) this person is on."""
    listed, _ = _build_filtered_employees_query(db=db, current_user=current_user)
    if not listed.filter(Employee.id == employee_id).count():
        raise HTTPException(status_code=404, detail="This person is not in the employee list")
    return {"page": listed.filter(Employee.id > employee_id).count() // limit + 1}


@router.get("/status/active", response_model=list[EmployeeResponse], dependencies=[Depends(require_role("admin", "pm"))])
def get_active_employees(db: Session = Depends(get_db, scope="function")):
    return db.query(Employee).filter(Employee.status == "active").all()


@router.get("/status/inactive", response_model=list[EmployeeResponse], dependencies=[Depends(require_role("admin", "pm"))])
def get_inactive_employees(db: Session = Depends(get_db, scope="function")):
    return db.query(Employee).filter(Employee.status == "inactive").all()


@router.get("/status/idle", response_model=list[EmployeeResponse], dependencies=[Depends(require_role("admin", "pm"))])
def get_idle_employees(db: Session = Depends(get_db, scope="function")):
    allocated_employee_ids = db.query(Allocation.employee_id).filter(Allocation.is_active == True).distinct()
    return db.query(Employee).filter(
        Employee.status == "active",
        Employee.id.notin_(allocated_employee_ids)
    ).all()

# ✅ GET EMPLOYEE STATS
@cached_get(router, "/stats", dependencies=[Depends(require_role("admin", "pm"))])
def employee_stats(db: Session = Depends(get_db, scope="function")):
    by_designation = db.query(Employee.designation, func.count(Employee.id)).filter(Employee.status != "archived").group_by(Employee.designation).all()
    by_type = db.query(Employee.employee_type, func.count(Employee.id)).filter(Employee.status != "archived").group_by(Employee.employee_type).all()
    by_type_active = db.query(Employee.employee_type, func.count(Employee.id)).filter(Employee.status == "active").group_by(Employee.employee_type).all()
    
    today = today_ist()
    on_leave_ids = {r[0] for r in db.query(Leave.employee_id).filter(
        Leave.start_date <= today,
        Leave.end_date >= today,
        Leave.status != "rejected"
    ).distinct().all()}
    
    allocated_ids = {r[0] for r in db.query(Allocation.employee_id).filter(Allocation.is_active == True).distinct().all()}
    
    roster = db.query(Employee.id, Employee.status).all()
    active_roster_ids = [eid for eid, status in roster if status is not None and status != "archived"]
    
    leave_count = sum(1 for eid in active_roster_ids if eid in on_leave_ids)
    idle_count = sum(1 for eid in active_roster_ids if eid not in on_leave_ids and eid not in allocated_ids)
    
    total_roster = len(active_roster_ids)
    active_count = total_roster - leave_count - idle_count
    archived_count = sum(1 for _, status in roster if status == "archived")

    by_status_dict = {
        "active": active_count,
        "inactive": leave_count,
        "idle": idle_count,
        "archived": archived_count
    }

    by_work_model_raw = db.query(
        func.coalesce(Employee.work_model, "WFO"),
        func.count(Employee.id)
    ).filter(Employee.status != "archived").group_by(func.coalesce(Employee.work_model, "WFO")).all()
    by_work_model = {str(row[0]).upper(): row[1] for row in by_work_model_raw}

    return {
        "by_designation": dict(by_designation),
        "by_status": by_status_dict,
        "by_type": dict(by_type),
        "by_type_active": dict(by_type_active),
        "by_work_model": by_work_model,
        "total": total_roster
    }

# ✅ GET EMPLOYEE BY ID
@cached_get(router, "/team-kpi", response_model=dict, dependencies=[Depends(require_role("pm", "team_lead"))])
def get_team_kpis(
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    from app.models.allocation import Allocation
    from app.models.project import DailySheet
    from app.models.leave import Leave
    from app.services.project_scope import filter_actionable_projects

    # 1. Get scoped projects
    all_projects = db.query(DailySheet.id, DailySheet.project_status, DailySheet.assigned_employee_ids).all()
    scoped_projects = filter_actionable_projects(db, current_user, all_projects)

    scoped_project_ids = [p.id for p in scoped_projects]
    
    # Project Health
    active_projects = sum(1 for p in scoped_projects if (p.project_status or "active").lower().strip() == "active")
    on_hold_projects = sum(1 for p in scoped_projects if (p.project_status or "").lower().strip() == "on-hold")
    completed_projects = sum(1 for p in scoped_projects if (p.project_status or "").lower().strip() == "completed")
    
    # 2. Get scoped employees & allocations
    if not scoped_project_ids:
        return {
            "capacity": {"optimal": 0, "over": 0, "unassigned": 0},
            "projects": {"active": active_projects, "on_hold": on_hold_projects, "completed": completed_projects},
            "attendance": {"wfo": 0, "wfh": 0, "leave": 0},
            "roles": {"tl": 0, "annotator": 0}
        }
        
    allocations = db.query(Allocation.employee_id, Allocation.total_daily_hours).filter(
        Allocation.sub_project_id.in_(scoped_project_ids),
        Allocation.is_active == True
    ).all()
    
    emp_hours = {}
    emp_ids = set()
    for a in allocations:
        if a.employee_id:
            emp_ids.add(a.employee_id)
            emp_hours[a.employee_id] = emp_hours.get(a.employee_id, 0) + (a.total_daily_hours or 0)
            
    optimal = sum(1 for h in emp_hours.values() if 6 <= h <= 8)
    over = sum(1 for h in emp_hours.values() if h > 8)
    unassigned = sum(1 for h in emp_hours.values() if h == 0)
    
    # 3. Attendance
    today = today_ist()
    leaves = db.query(Leave.employee_id).filter(
        Leave.employee_id.in_(emp_ids),
        Leave.start_date <= today,
        Leave.end_date >= today,
        Leave.status == "approved"
    ).all()
    on_leave_ids = {l.employee_id for l in leaves}
    
    employees = db.query(Employee.id, Employee.work_model, Employee.designation).filter(Employee.id.in_(emp_ids)).all()
    wfo = 0
    wfh = 0
    for e in employees:
        if e.id in on_leave_ids:
            continue
        wm = (e.work_model or "WFO").upper()
        if "WFO" in wm or "OFFICE" in wm:
            wfo += 1
        else:
            wfh += 1
            
    # 4. Roles
    tl_count = sum(1 for e in employees if "lead" in (e.designation or "").lower() or "tl" in (e.designation or "").lower())
    annotator_count = sum(1 for e in employees if "annotator" in (e.designation or "").lower() or "reviewer" in (e.designation or "").lower())
    
    return {
        "capacity": {"optimal": optimal, "over": over, "unassigned": unassigned},
        "projects": {"active": active_projects, "on_hold": on_hold_projects, "completed": completed_projects},
        "attendance": {"wfo": wfo, "wfh": wfh, "leave": len(on_leave_ids)},
        "roles": {"tl": tl_count, "annotator": annotator_count}
    }


@cached_get(router, "/team-data", response_model=dict, dependencies=[Depends(require_role("pm", "team_lead"))])
def get_team_data(
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    from app.models.allocation import Allocation
    from app.models.project import DailySheet
    from app.models.parent_project import MainProject
    from app.schemas.employee import EmployeeResponse
    from app.services.project_scope import has_full_access

    all_projects = db.query(
        DailySheet.id, DailySheet.name, DailySheet.client, DailySheet.project_status,
        DailySheet.main_project_id, DailySheet.assigned_employee_ids,
    ).all()
    if has_full_access(current_user):
        scoped_projects = all_projects
    else:
        actor_id = getattr(current_user, "employee_id", None)
        if not actor_id:
            scoped_projects = []
        else:
            main_pm_rows = db.query(MainProject.id, MainProject.program_manager_ids, MainProject.program_manager_id).all()
            actor_main_proj_ids = set()
            for m in main_pm_rows:
                pm_ids = m.program_manager_ids or []
                if str(actor_id) in [str(x) for x in pm_ids]:
                    actor_main_proj_ids.add(m.id)
                elif str(actor_id) == str(m.program_manager_id):
                    actor_main_proj_ids.add(m.id)
            
            actor_allocations = db.query(Allocation.sub_project_id).filter(
                Allocation.employee_id == actor_id
            ).all()
            actor_alloc_proj_ids = {r[0] for r in actor_allocations if r[0]}
            
            scoped_projects = []
            for p in all_projects:
                assigned = p.assigned_employee_ids or []
                if str(actor_id) in [str(x) for x in assigned]:
                    scoped_projects.append(p)
                    continue
                if p.main_project_id in actor_main_proj_ids:
                    scoped_projects.append(p)
                    continue
                if p.id in actor_alloc_proj_ids:
                    scoped_projects.append(p)
        
    scoped_project_ids = [p.id for p in scoped_projects]
    
    if not scoped_project_ids:
        return {"projects": [], "allocations": [], "employees": []}
        
    allocations = db.query(
        Allocation.id, Allocation.employee_id, Allocation.sub_project_id, Allocation.total_daily_hours
    ).filter(
        Allocation.sub_project_id.in_(scoped_project_ids),
        Allocation.is_active == True
    ).all()
    
    emp_ids = list(set([a.employee_id for a in allocations if a.employee_id]))
    
    employees = db.query(
        Employee.id, Employee.name, Employee.email, Employee.slack_user_id, Employee.status,
        Employee.designation, Employee.phone, Employee.skills, Employee.employee_type,
    ).filter(Employee.id.in_(emp_ids)).all()
    
    # We only return the specific fields the frontend needs to avoid sending huge payloads
    return {
        "projects": [
            {
                "id": p.id,
                "name": p.name,
                "client": p.client,
                "project_status": p.project_status,
                "main_project_id": p.main_project_id
            } for p in scoped_projects
        ],
        "allocations": [
            {
                "id": a.id,
                "employee_id": a.employee_id,
                "sub_project_id": a.sub_project_id,
                "total_daily_hours": a.total_daily_hours
            } for a in allocations
        ],
        "employees": [
            {
                "id": e.id,
                "name": e.name,
                "email": e.email,
                "slack_user_id": e.slack_user_id,
                "status": e.status,
                "designation": e.designation,
                "phone": e.phone,
                "skills": e.skills,
                "employee_type": e.employee_type
            } for e in employees
        ]
    }


@router.get("/{employee_id}", response_model=EmployeeResponse)
def get_employee(
    employee_id: int,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    from app.services.project_cache import employee_profile_l1_cache
    cached = employee_profile_l1_cache.get(employee_id)
    if cached is not None:
        if not (has_team_read(current_user) or current_user.employee_id == employee_id or current_user.email == cached.get("email")):
            raise HTTPException(status_code=403, detail="Access denied")
        return cached

    employee = db.query(Employee).filter(Employee.id == employee_id).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")
    check_employee_access(employee, current_user)

    resp_data = EmployeeResponse.model_validate(employee).model_dump()
    employee_profile_l1_cache.set(employee_id, resp_data)
    return resp_data


# ✅ UPDATE EMPLOYEE
@router.put("/{employee_id}", response_model=EmployeeResponse)
def update_employee(
    employee_id: int,
    payload: EmployeeUpdate,
    http_request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    employee = db.query(Employee).filter(Employee.id == employee_id).first()
    
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")
    
    check_employee_access(employee, current_user)
    
    requested_fields = set(payload.dict(exclude_unset=True).keys())

    # Self-Service RBAC Guard for date_of_joining:
    # Employees may populate date_of_joining once if it is currently NULL.
    # Once populated, only Admin or HR may alter or overwrite it.
    if "date_of_joining" in requested_fields:
        if employee.date_of_joining is not None and current_user.role not in ["admin", "hr"]:
            raise HTTPException(
                status_code=403,
                detail="Date of joining is already recorded and locked. Please contact Admin or HR to modify it."
            )

    # The date decides when HR is reminded and when an internship counts as over. Sending it
    # back unchanged is fine, so other fields can still be saved.
    end_date_changed = (
        "internship_end_date" in requested_fields
        and payload.internship_end_date != employee.internship_end_date
    )
    if end_date_changed and current_user.role not in ("admin", "hr"):
        raise HTTPException(status_code=403, detail="Only Admin or HR can change the internship end date.")

    # Deliberately NOT has_team_read: this restricts *writing*, and a team lead reads
    # everything without being allowed to change designations, salary or status. Adding
    # "team_lead" here would let a view-only role rewrite these fields.
    if current_user.role not in ["admin", "pm", "hr"]:
        # `email` is here so the OTP verification requirement on POST /{id}/email/request can't be
        # sidestepped by patching the field directly — self-service email changes
        # must go through that endpoint, which sends an OTP and notifies.
        admin_only_fields = {
            "email",
            "employee_type", "designation", "working_hours_per_day",
            "weekly_availability", "productivity_baseline", "status", "base_salary",
            "converted_to_fulltime_at"
        }
        blocked = requested_fields.intersection(admin_only_fields)
        if blocked:
            raise HTTPException(status_code=403, detail=f"Cannot update administrative fields: {', '.join(blocked)}")
    
    # Ensure update doesn't introduce duplicate email or phone for another person
    if payload.email or payload.phone:
        check_duplicate_identity(
            db,
            email=payload.email if payload.email is not None else employee.email,
            phone=payload.phone if payload.phone is not None else employee.phone,
            exclude_employee_id=employee_id
        )
    
    update_data = payload.dict(exclude_unset=True)

    # Cross-field Chronological Guard: full-time start date cannot precede date of joining
    effective_doj = update_data.get("date_of_joining", employee.date_of_joining)
    effective_ft = update_data.get("converted_to_fulltime_at", employee.converted_to_fulltime_at)
    if effective_doj and effective_ft:
        ft_date = effective_ft.date() if isinstance(effective_ft, datetime) else effective_ft
        doj_date = effective_doj.date() if isinstance(effective_doj, datetime) else effective_doj
        if ft_date < doj_date:
            raise HTTPException(status_code=400, detail="Full-time start date cannot precede date of joining.")

    # Handle implicit promotions/demotions via employee_type change
    is_promoted_to_fulltime = False
    if "employee_type" in update_data:
        raw_new_type = (update_data["employee_type"] or "").strip()
        old_type = (employee.employee_type or "").strip()
        
        # Robust case-insensitive Full-time detection and canonicalization
        is_new_fulltime = raw_new_type.lower() in ("full-time", "full time", "fulltime")
        is_old_fulltime = old_type.lower() in ("full-time", "full time", "fulltime")

        if is_new_fulltime:
            update_data["employee_type"] = "Full-time"
            new_type = "Full-time"
        else:
            new_type = raw_new_type

        if old_type.lower() != new_type.lower():
            if is_new_fulltime and not is_old_fulltime:
                is_promoted_to_fulltime = True
                update_data["converted_to_fulltime_at"] = (
                    update_data.get("converted_to_fulltime_at")
                    or datetime.now(timezone.utc).replace(tzinfo=None)
                )
                update_data["previous_employee_type"] = old_type
                update_data["converted_by"] = current_user.id
            elif is_old_fulltime and not is_new_fulltime:
                update_data["converted_to_fulltime_at"] = None
                update_data["previous_employee_type"] = None
                update_data["converted_by"] = None

    # Salary is encrypted at rest — divert it to the encrypted column and keep
    # the plaintext column NULL.
    salary_changed = "base_salary" in update_data
    if salary_changed:
        employee.base_salary_enc = encrypt_salary(update_data.pop("base_salary"))
        employee.base_salary = None

    # Snapshot before the writes land, so each diff has a real "from" side.
    before = audit_service.snapshot(employee, update_data.keys())

    # Pre-fetch linked user once (eliminates redundant second query)
    linked_user = db.query(User).filter(User.employee_id == employee.id).first()
    old_role = linked_user.role if linked_user else None

    old_employee_name = employee.name
    if end_date_changed:
        internship_service.set_end_date(db, employee, update_data["internship_end_date"])
    for key, value in update_data.items():
        setattr(employee, key, value)

    if linked_user:
        linked_user.email = employee.email
        linked_user.name = employee.name
        if "razorpay_email" in update_data:
            linked_user.razorpay_email = employee.razorpay_email
        if "designation" in update_data:
            linked_user.role = get_user_role_from_designation(employee.designation)
        elif linked_user.role not in ("admin", "hr"):
            linked_user.role = get_user_role_from_designation(employee.designation)
        linked_user.skills = employee.skills or []

        # Sync employment_type to User login profile
        if "employee_type" in update_data:
            linked_user.employment_type = update_data["employee_type"]
            
            # Send notification if upgraded to Full-time
            if is_promoted_to_fulltime:
                db.add(Notification(
                    user_id=linked_user.id,
                    title="Converted to Full-time",
                    message=(
                        f"Your employment type has been updated to Full-time"
                        f"{f' ({employee.designation})' if employee.designation else ''}. "
                        "Full-time leave entitlements now apply."
                    ),
                    type="employee_converted",
                ))
                after_response(
                    background_tasks,
                    _notify_promoted_to_fulltime,
                    employee.id,
                    employee.name,
                    employee.designation,
                )

    # Keep corresponding salary record in sync with name, employment_type, and status
    _sync_employee_to_salary(
        db,
        employee,
        old_name=old_employee_name,
        name_changed="name" in update_data,
        type_changed="employee_type" in update_data,
        status_changed="status" in update_data,
    )

    # Sync dynamic cluster membership if role, type, status, or join date changed
    if any(k in update_data for k in ("designation", "employee_type", "status", "date_of_joining")):
        try:
            from app.services.cluster_service import sync_dynamic_clusters_for_employee
            with db.begin_nested():
                sync_dynamic_clusters_for_employee(db, employee.id)
        except Exception as _c_exc:
            logger.warning("[update_employee] Dynamic cluster sync failed: %s", _c_exc)

    details = audit_service.diff_all(before, employee, EMPLOYEE_FIELD_LABELS)
    # A designation change silently rewrites the login role, which is a permissions
    # change — surface it explicitly rather than leaving it implied by "Designation".
    if linked_user and old_role != linked_user.role:
        details += audit_service.changes(
            audit_service.field_diff("Login role", old_role, linked_user.role)
        )
    if salary_changed:
        details += audit_service.changes(
            audit_service.field_diff("Salary", "(encrypted)", "changed")
        )

    if details:
        audit_service.record(
            db,
            actor=current_user,
            action="employee.updated",
            category="Employees",
            action_type="Updated",
            entity_type="employee",
            entity_id=employee.id,
            entity_name=employee.name,
            subject_employee_id=employee.id,
            subject_name=employee.name,
            details=details,
            summary=(
                f"Updated {employee.name} — "
                + ", ".join(d["field"] for d in details[:4])
                + (f" and {len(details) - 4} more" if len(details) > 4 else "")
            ),
            request=http_request,
        )

    if "designation" in update_data:
        old_desig = (before.get("designation") or "").strip()
        new_desig = (employee.designation or "").strip()
        if old_desig.lower() != new_desig.lower():
            _sync_employee_leadership_across_projects(db, employee)

    db.commit()
    db.refresh(employee)

    # The commit already clears this; stated here so it also holds for a mocked session.
    from app.services.project_cache import employee_profile_l1_cache
    employee_profile_l1_cache.invalidate(employee.id)


    # If date_of_joining was updated, offload scoped badge recalculation to BackgroundTasks
    if "date_of_joining" in update_data:
        from app.services.badge_service import recalculate_employee_milestones_async
        background_tasks.add_task(recalculate_employee_milestones_async, employee.id)

    return employee



class RequestEmailChangeBody(BaseModel):
    new_email: EmailStr

@router.post("/{employee_id}/email/request")
def request_employee_email_change(
    employee_id: int,
    body: RequestEmailChangeBody,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    employee = db.query(Employee).filter(Employee.id == employee_id).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    check_employee_access(employee, current_user)

    new_email = (body.new_email or "").strip().lower()
    old_email = employee.email or ""

    if new_email == old_email.strip().lower():
        raise HTTPException(status_code=400, detail="That is already your current email address.")


    linked_user = db.query(User).filter(User.employee_id == employee.id).first()
    check_duplicate_identity(
        db,
        email=new_email,
        exclude_employee_id=employee.id,
        exclude_user_id=linked_user.id if linked_user else None,
    )

    # Clean up old OTP requests for this user
    db.query(EmailOtpVerification).filter(EmailOtpVerification.employee_id == employee.id).delete()

    otp = ''.join(random.choices(string.digits, k=6))
    
    secret_key = os.getenv("OTP_SECRET_KEY")
    if not secret_key:
        raise HTTPException(status_code=500, detail="Server misconfiguration: Missing OTP_SECRET_KEY")
    encrypted_otp = hmac.new(secret_key.encode('utf-8'), otp.encode('utf-8'), hashlib.sha256).hexdigest()

    expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)

    otp_record = EmailOtpVerification(
        employee_id=employee.id,
        new_email=new_email,
        encrypted_otp=encrypted_otp,
        expires_at=expires_at
    )
    db.add(otp_record)
    db.commit()

    sent = try_send_otp_email(to_email=new_email, to_name=employee.name or new_email, otp=otp)
    if not sent:
        raise HTTPException(status_code=500, detail="Failed to send OTP email.")

    return {"status": "success"}

class VerifyEmailChangeBody(BaseModel):
    otp: str

@router.post("/{employee_id}/email/verify", response_model=EmployeeResponse)
def verify_employee_email_change(
    employee_id: int,
    body: VerifyEmailChangeBody,
    http_request: Request,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    employee = db.query(Employee).filter(Employee.id == employee_id).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    check_employee_access(employee, current_user)

    secret_key = os.getenv("OTP_SECRET_KEY")
    if not secret_key:
        raise HTTPException(status_code=500, detail="Server misconfiguration: Missing OTP_SECRET_KEY")
    provided_hash = hmac.new(secret_key.encode('utf-8'), body.otp.encode('utf-8'), hashlib.sha256).hexdigest()

    otp_record = db.query(EmailOtpVerification).filter(
        EmailOtpVerification.employee_id == employee.id
    ).first()

    if not otp_record:
        raise HTTPException(status_code=400, detail="No pending email change request found.")

    if otp_record.expires_at.replace(tzinfo=timezone.utc) < datetime.now(timezone.utc):
        db.delete(otp_record)
        db.commit()
        raise HTTPException(status_code=400, detail="Invalid or expired OTP.")

    if otp_record.encrypted_otp != provided_hash:
        otp_record.attempts += 1
        if otp_record.attempts >= 3:
            db.delete(otp_record)
            db.commit()
            raise HTTPException(status_code=400, detail="Maximum verification attempts reached. Request a new OTP.")
        db.commit()
        raise HTTPException(status_code=400, detail="Invalid or expired OTP.")

    old_email = employee.email or ""
    new_email = otp_record.new_email

    employee.email = new_email
    linked_user = db.query(User).filter(User.employee_id == employee.id).first()
    if linked_user:
        linked_user.email = new_email

    audit_service.record(
        db,
        actor=current_user,
        action="employee.email_changed",
        category="Employees",
        action_type="Updated",
        entity_type="employee",
        entity_id=employee.id,
        entity_name=employee.name,
        subject_employee_id=employee.id,
        subject_name=employee.name,
        details=audit_service.changes(
            audit_service.field_diff("Login email", old_email, new_email),
        ),
        summary=(
            f"Changed login email for {employee.name}: {old_email} → {new_email} (Verified with OTP)"
            + ("" if current_user.employee_id == employee.id else " (changed by an admin)")
        ),
        request=http_request,
    )

    db.delete(otp_record)
    db.commit()
    db.refresh(employee)
    

    return employee

class ConvertToFulltimeBody(BaseModel):
    converted_by: Optional[int] = None   # user_id of the admin performing the promotion
    designation: Optional[str] = None    # optionally update designation on promotion


def promote_to_fulltime(
    db: Session,
    employee: Employee,
    *,
    actor: Optional[User],
    designation: Optional[str] = None,
    converted_by: Optional[int] = None,
    effective: Optional[datetime] = None,
    request: Optional[Request] = None,
) -> None:
    """Turn an intern into a full-time employee in place. Does not commit.

    `actor` is None when the daily job carries out an earlier decision; `converted_by` then
    says whose decision it was.
    """
    old_type = employee.employee_type
    old_designation = employee.designation

    employee.previous_employee_type = employee.employee_type
    employee.employee_type = "Full-time"
    employee.converted_to_fulltime_at = effective or datetime.now(timezone.utc).replace(tzinfo=None)
    employee.converted_by = actor.id if actor else converted_by
    if designation:
        employee.designation = designation

    # Keep the linked auth user's role and employment type in sync (designation may have changed).
    linked_user = db.query(User).filter(User.employee_id == employee.id).first()
    old_login_role = linked_user.role if linked_user else None
    if linked_user:
        if designation:
            linked_user.role = get_user_role_from_designation(employee.designation)
        elif linked_user.role not in ("admin", "hr"):
            linked_user.role = get_user_role_from_designation(employee.designation)
        linked_user.employment_type = "Full-time"
        # In-app audit/notification for the employee.
        db.add(Notification(
            user_id=linked_user.id,
            title="Converted to Full-time",
            message=(
                f"Your employment type has been updated to Full-time"
                f"{f' ({employee.designation})' if employee.designation else ''}. "
                "Full-time leave entitlements now apply."
            ),
            type="employee_converted",
        ))

    # Keep corresponding salary record in sync
    _sync_employee_to_salary(db, employee, type_changed=True)
    audit_service.record(
        db,
        actor=actor,
        action="employee.promoted_fulltime",
        category="Employees",
        action_type="Promoted",
        entity_type="employee",
        entity_id=employee.id,
        entity_name=employee.name,
        subject_employee_id=employee.id,
        subject_name=employee.name,
        details=audit_service.changes(
            audit_service.field_diff("Employee type", old_type, employee.employee_type),
            audit_service.field_diff("Designation", old_designation, employee.designation),
            audit_service.field_diff(
                "Login role", old_login_role, linked_user.role if linked_user else None
            ),
        ),
        summary=(
            f"Promoted {employee.name} from {old_type} to Full-time"
            + (f" as {employee.designation}" if designation else "")
            + " — full-time leave entitlements now apply"
        ),
        request=request,
    )

    if designation:
        old_desig = (old_designation or "").strip()
        new_desig = (employee.designation or "").strip()
        if old_desig.lower() != new_desig.lower():
            _sync_employee_leadership_across_projects(db, employee)

    # Sync dynamic cluster membership (full_time & designation cohorts) inside savepoint
    try:
        from app.services.cluster_service import sync_dynamic_clusters_for_employee
        with db.begin_nested():
            sync_dynamic_clusters_for_employee(db, employee.id)
    except Exception as _c_exc:
        logger.warning("[convert_to_fulltime] Dynamic cluster sync failed: %s", _c_exc)


# ✅ CONVERT INTERN → FULL-TIME (in place — preserves all linked history)
@router.post("/{employee_id}/convert-to-fulltime", response_model=EmployeeResponse)
def convert_to_fulltime(
    employee_id: int,
    http_request: Request,
    background_tasks: BackgroundTasks = None,
    body: ConvertToFulltimeBody = ConvertToFulltimeBody(),
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "pm")),
):
    """Promote an intern to a full-time employee WITHOUT creating a new record.

    The same employee row is updated in place, so every linked record (leaves,
    WFH, payroll, performance, allocations, documents, …) is preserved unchanged.
    Only employment type (and optionally designation) changes; full-time leave
    policy then applies automatically via employee_type. The promotion is audited
    via converted_to_fulltime_at / converted_by / previous_employee_type.
    """
    employee = db.query(Employee).filter(Employee.id == employee_id).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    if not is_intern_or_contractor(employee.employee_type):
        raise HTTPException(
            status_code=400,
            detail=f"Only interns or contractors can be converted to full-time (current type: {employee.employee_type}).",
        )

    # Promoter comes from the session. body.converted_by is client-supplied and
    # therefore not trustworthy for a record of who made the decision.
    promote_to_fulltime(
        db, employee, actor=current_user, designation=body.designation, request=http_request
    )

    db.commit()
    db.refresh(employee)


    after_response(
        background_tasks, _generate_letter, employee.id, "fulltime_offer_letter", current_user.id
    )
    after_response(
        background_tasks, _notify_promoted_to_fulltime, employee.id, employee.name, employee.designation
    )

    return employee


def archive_employee(
    db: Session, employee: Employee, *, actor: Optional[User], request: Optional[Request] = None
) -> None:
    """Archive an employee and close their portal access. Does not commit."""
    old_status = employee.status
    employee.status = "archived"

    # Deactivate associated user account
    linked_user = db.query(User).filter(User.employee_id == employee.id).first()
    if not linked_user:
        linked_user = db.query(User).filter(User.email == employee.email).first()
    if linked_user:
        linked_user.is_active = False

    # Clear allocations for this employee — counted before the delete so the entry
    # can say how many project assignments this silently removed.
    removed_allocations = db.query(Allocation).filter(
        Allocation.employee_id == employee.id,
        Allocation.is_active == True
    ).count()
    db.query(Allocation).filter(Allocation.employee_id == employee.id).update(
        {"is_active": False, "deactivated_reason": "Employee archived"},
        synchronize_session=False
    )

    # Cancel any active onboarding pipeline for this candidate
    cand_user_id = linked_user.id if linked_user else db.query(User.id).filter(User.employee_id == employee.id).scalar()
    if cand_user_id:
        active_pipes = db.query(OnboardingPipeline).filter(
            OnboardingPipeline.candidate_id == cand_user_id,
            OnboardingPipeline.status.in_(["pending_confirmation", "in_progress", "day_5_pending"]),
        ).all()
        for pipe in active_pipes:
            pipe.status = "cancelled"

    # Remove from dynamic cluster memberships and cancel unstarted assessments
    try:
        from app.services.cluster_service import sync_dynamic_clusters_for_employee
        with db.begin_nested():
            sync_dynamic_clusters_for_employee(db, employee.id)
    except Exception as _c_exc:
        logger.warning("[archive_employee] Dynamic cluster cleanup failed for employee %s: %s", employee.id, _c_exc)

    db.flush()

    audit_service.record(
        db,
        actor=actor,
        action="employee.archived",
        category="Employees",
        action_type="Archived",
        entity_type="employee",
        entity_id=employee.id,
        entity_name=employee.name,
        subject_employee_id=employee.id,
        subject_name=employee.name,
        details=audit_service.changes(
            audit_service.field_diff("Status", old_status, "archived"),
            audit_service.field_diff(
                "Login access", "active", "disabled" if linked_user else None
            ),
            audit_service.field_diff(
                "Project allocations removed", None, removed_allocations or None
            ),
        ),
        summary=(
            f"Archived {employee.name} — login disabled"
            + (
                f" and {removed_allocations} project allocation"
                f"{'s' if removed_allocations != 1 else ''} removed"
                if removed_allocations
                else ""
            )
        ),
        request=request,
    )


# ✅ DELETE EMPLOYEE (SOFT-ARCHIVE)
@router.delete("/{employee_id}")
def delete_employee(
    employee_id: int,
    http_request: Request,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "pm")),
):
    employee = db.query(Employee).filter(Employee.id == employee_id).first()

    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    try:
        archive_employee(db, employee, actor=current_user, request=http_request)
        db.commit()
        return {"message": "Employee archived successfully"}
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(status_code=500, detail="Failed to archive employee")


# ✅ RESTORE ARCHIVED EMPLOYEE
@router.post("/{employee_id}/restore", response_model=EmployeeResponse)
def restore_employee(
    employee_id: int,
    http_request: Request,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "pm")),
):
    employee = db.query(Employee).filter(Employee.id == employee_id).first()

    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    try:
        old_status = employee.status
        employee.status = "active"

        # Reactivate associated user account
        linked_user = db.query(User).filter(User.employee_id == employee.id).first()
        if not linked_user:
            linked_user = db.query(User).filter(User.email == employee.email).first()
        if linked_user:
            linked_user.is_active = True

        # Re-enroll restored employee into matching dynamic smart clusters
        try:
            from app.services.cluster_service import sync_dynamic_clusters_for_employee
            with db.begin_nested():
                sync_dynamic_clusters_for_employee(db, employee.id)
        except Exception as _c_exc:
            logger.warning("[restore_employee] Dynamic cluster sync failed for employee %s: %s", employee.id, _c_exc)

        audit_service.record(
            db,
            actor=current_user,
            action="employee.restored",
            category="Employees",
            action_type="Restored",
            entity_type="employee",
            entity_id=employee.id,
            entity_name=employee.name,
            subject_employee_id=employee.id,
            subject_name=employee.name,
            details=audit_service.changes(
                audit_service.field_diff("Status", old_status, "active"),
                audit_service.field_diff(
                    "Login access", "disabled", "active" if linked_user else None
                ),
            ),
            summary=(
                f"Restored {employee.name} from archived — login re-enabled. "
                f"Previous project allocations are not restored."
            ),
            request=http_request,
        )

        db.commit()
        db.refresh(employee)
        return employee
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(status_code=500, detail="Failed to restore employee")


# ✅ EMPLOYEE AVAILABILITY (±30 days)
@router.get("/{employee_id}/availability", dependencies=[Depends(require_role("admin", "pm"))])
def get_employee_availability(employee_id: int, db: Session = Depends(get_db, scope="function")):
    employee = db.query(Employee).filter(Employee.id == employee_id).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    today = today_ist()
    next_30 = today + timedelta(days=30)
    past_30 = today - timedelta(days=30)

    upcoming_leaves = (
        db.query(Leave)
        .filter(
            Leave.employee_id == employee_id,
            Leave.status != "rejected",
            Leave.end_date >= today,
            Leave.start_date <= next_30,
        )
        .order_by(Leave.start_date)
        .all()
    )

    past_leaves = (
        db.query(Leave)
        .filter(
            Leave.employee_id == employee_id,
            Leave.status != "rejected",
            Leave.end_date >= past_30,
            Leave.end_date < today,
        )
        .order_by(Leave.start_date.desc())
        .all()
    )

    upcoming_wfh = (
        db.query(WFHRequest)
        .filter(
            WFHRequest.employee_id == employee_id,
            WFHRequest.status != "rejected",
            WFHRequest.wfh_date >= today,
            WFHRequest.wfh_date <= next_30,
        )
        .order_by(WFHRequest.wfh_date)
        .all()
    )

    past_wfh = (
        db.query(WFHRequest)
        .filter(
            WFHRequest.employee_id == employee_id,
            WFHRequest.status != "rejected",
            WFHRequest.wfh_date >= past_30,
            WFHRequest.wfh_date < today,
        )
        .order_by(WFHRequest.wfh_date.desc())
        .all()
    )

    def expand_leave(leave):
        days = []
        d = leave.start_date
        while d <= leave.end_date:
            if d >= today:
                days.append(d.isoformat())
            d += timedelta(days=1)
        return {
            "leave_id": leave.id,
            "start_date": leave.start_date.isoformat(),
            "end_date": leave.end_date.isoformat(),
            "leave_type": leave.leave_type,
            "status": leave.status,
            "reason": leave.reason,
            "days": days,
        }

    def format_past_leave(leave):
        return {
            "leave_id": leave.id,
            "start_date": leave.start_date.isoformat(),
            "end_date": leave.end_date.isoformat(),
            "leave_type": leave.leave_type,
            "status": leave.status,
            "reason": leave.reason,
        }

    upcoming_leave_items = [expand_leave(l) for l in upcoming_leaves]

    return {
        "employee_id": employee.id,
        "employee_name": employee.name,
        "employee_email": employee.email,
        "designation": employee.designation,
        "status": employee.status,
        "today": today.isoformat(),
        "available_next_30_days": len(upcoming_leave_items) == 0,
        "upcoming_leaves": upcoming_leave_items,
        "upcoming_wfh": [
            {"id": w.id, "date": w.wfh_date.isoformat(), "status": w.status, "reason": w.reason}
            for w in upcoming_wfh
        ],
        "past_leaves": [format_past_leave(l) for l in past_leaves],
        "past_wfh": [
            {"id": w.id, "date": w.wfh_date.isoformat(), "status": w.status, "reason": w.reason}
            for w in past_wfh
        ],
    }


# ✅ SLACK DM DEEP-LINK (resolve/cache the employee's Slack user id on demand)
@router.get("/{employee_id}/slack-link", dependencies=[Depends(require_role("admin", "pm"))])
def get_employee_slack_link(employee_id: int, db: Session = Depends(get_db, scope="function")):
    """Return a browser deep-link that opens a Slack DM with the employee.

    The Slack user id is resolved (and cached) on demand from the employee's
    email when it isn't already stored. Returns 404 when the employee can't be
    matched to a Slack account.
    """
    employee = db.query(Employee).filter(Employee.id == employee_id).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    release_connection(db)
    slack_user_id = try_get_or_cache_employee_slack_user_id(db, employee)
    if not slack_user_id:
        raise HTTPException(
            status_code=404,
            detail="No Slack account found for this employee",
        )

    # app_redirect opens the conversation in the browser (or the desktop app if
    # installed) without needing the workspace/team id.
    return {
        "employee_id": employee.id,
        "slack_user_id": slack_user_id,
        "url": f"https://slack.com/app_redirect?channel={slack_user_id}",
    }


# ── Profile picture (avatar) ────────────────────────────────────────
@router.post("/{employee_id}/avatar", response_model=EmployeeResponse)
def upload_employee_avatar(
    employee_id: int,
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    """Upload a profile picture for an employee and store its public URL."""
    employee = db.query(Employee).filter(Employee.id == employee_id).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    check_employee_access(employee, current_user)

    original_name = Path(file.filename or "").name
    suffix = Path(original_name).suffix.lower()
    if suffix not in ALLOWED_AVATAR_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail="Unsupported image type. Use JPG, PNG, GIF or WEBP.",
        )

    if not is_supabase_configured():
        raise HTTPException(
            status_code=503,
            detail=(
                "Image storage is not configured. Set SUPABASE_URL and "
                "SUPABASE_SERVICE_ROLE_KEY on the server."
            ),
        )

    file_bytes = file.file.read()
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")
    if len(file_bytes) > MAX_AVATAR_BYTES:
        raise HTTPException(status_code=400, detail="Image is too large (max 5 MB)")

    stored_name = f"{uuid4().hex}{suffix}"
    release_connection(db)
    try:
        public_url = upload_to_bucket(
            AVATAR_BUCKET, file_bytes, stored_name, AVATAR_CONTENT_TYPES[suffix]
        )
    except RuntimeError as exc:
        logger.warning("Avatar upload failed for employee %s: %s", employee_id, exc)
        raise HTTPException(
            status_code=502, detail="Could not store the image. Please try again."
        ) from exc

    # Cleared only once the new URL is safely committed — losing the old picture
    # on a failed save would leave the employee with no avatar at all.
    old_url = employee.avatar_url or ""
    employee.avatar_url = public_url
    try:
        # Deliberately thin — the image URL itself is noise, so only the fact of the
        # upload is recorded, plus a note when an admin changed someone else's picture.
        audit_service.record(
            db,
            actor=current_user,
            action="employee.avatar_uploaded",
            category="Employees",
            action_type="Updated",
            entity_type="employee",
            entity_id=employee.id,
            entity_name=employee.name,
            subject_employee_id=employee.id,
            subject_name=employee.name,
            # "via computer" distinguishes this from the Slack import below. The
            # two are indistinguishable afterwards — both leave a URL on the row —
            # so where a picture came from only survives if the log says so.
            summary=(
                f"Uploaded a new profile picture via computer for {employee.name}"
                + (
                    ""
                    if current_user.employee_id == employee.id
                    else " (done by an admin)"
                )
            ),
            request=request,
        )
        db.commit()
        db.refresh(employee)
    except SQLAlchemyError as exc:
        db.rollback()
        # The row never took the new URL, so the object we just pushed is an
        # orphan. Drop it rather than leave it billing storage forever.
        delete_from_bucket(AVATAR_BUCKET, public_url)
        raise HTTPException(status_code=500, detail="Failed to save avatar") from exc

    # Best-effort, and after the commit: a failure here costs a stray object, not
    # the employee's picture. Legacy /uploads/avatars/ URLs simply do not match.
    delete_from_bucket(AVATAR_BUCKET, old_url)
    return employee


@router.post("/{employee_id}/avatar/from-slack", response_model=EmployeeResponse)
def set_employee_avatar_from_slack(
    employee_id: int,
    request: Request,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    """Fetch the employee's Slack profile photo and store it as their avatar."""
    employee = db.query(Employee).filter(Employee.id == employee_id).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    check_employee_access(employee, current_user)

    release_connection(db)
    avatar_url = try_lookup_employee_avatar(employee)
    if not avatar_url:
        raise HTTPException(
            status_code=404,
            detail="No Slack profile photo found for this employee",
        )

    employee.avatar_url = avatar_url
    # Recorded like the upload above, and worded to say where the picture came
    # from. This path used to write silently, so the log showed a picture arriving
    # by upload and nothing at all when one was pulled from Slack.
    audit_service.record(
        db,
        actor=current_user,
        action="employee.avatar_from_slack",
        category="Employees",
        action_type="Updated",
        entity_type="employee",
        entity_id=employee.id,
        entity_name=employee.name,
        subject_employee_id=employee.id,
        subject_name=employee.name,
        summary=(
            f"Uploaded a new profile picture via Slack for {employee.name}"
            + (
                ""
                if current_user.employee_id == employee.id
                else " (done by an admin)"
            )
        ),
        request=request,
    )
    db.commit()
    db.refresh(employee)
    return employee


@router.delete("/{employee_id}/avatar", response_model=EmployeeResponse)
def delete_employee_avatar(
    employee_id: int,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    """Remove an employee's profile picture."""
    employee = db.query(Employee).filter(Employee.id == employee_id).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    check_employee_access(employee, current_user)

    old_url = employee.avatar_url or ""
    employee.avatar_url = None
    db.commit()
    db.refresh(employee)
    # After the commit: the row is what the UI reads, so clearing it is the part
    # that must succeed. A Slack URL or a legacy /uploads/ one is not ours to
    # delete and is skipped.
    delete_from_bucket(AVATAR_BUCKET, old_url)
    return employee


# ✅ ENCORD HISTORICAL SYNC
class SyncPayload(BaseModel):
    period: str  # "current_month", "last_month", "custom"
    month: Optional[str] = None  # "YYYY-MM" if period is custom

@router.post("/{employee_id}/encord-sync")
async def trigger_encord_sync(
    employee_id: int,
    payload: SyncPayload,
    request: Request,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "pm"))
):
    from app.models.encord_analytics import EncordSyncLog
    from app.services.encord_sync_service import get_period_dates
    import uuid
    import asyncio
    
    # 1. Check if an active sync is already running
    active_sync = db.query(EncordSyncLog).filter_by(
        employee_id=employee_id, status="in_progress"
    ).first()
    if active_sync:
        raise HTTPException(status_code=400, detail="A sync is already in progress for this user.")

    try:
        start_dt, end_dt = get_period_dates(payload.period, payload.month)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
        
    date_range_str = f"{payload.period.replace('_', ' ').title()}"
    if payload.month:
        date_range_str += f" ({payload.month})"

    # 2. Create the log
    log_id = str(uuid.uuid4())
    sync_log = EncordSyncLog(
        id=log_id,
        employee_id=employee_id,
        synced_by_id=current_user.employee_id or current_user.id,
        status="in_progress",
        date_range=date_range_str
    )
    db.add(sync_log)
    db.commit()

    redis = getattr(request.app.state, "redis_pool", None)
    
    # 3. Queue job or run inline
    if redis:
        job = await redis.enqueue_job("run_user_sync_task", log_id, employee_id, start_dt, end_dt)
        if not job:
            sync_log.status = "failed"
            db.commit()
            raise HTTPException(status_code=500, detail="Failed to enqueue job.")
        return {"message": "Sync enqueued", "job_id": job.job_id, "log_id": log_id}
    else:
        # Fallback to inline if no redis
        from app.services.encord_sync_service import run_user_sync
        def _inline():
            from app.db.database import SessionLocal
            db_inline = SessionLocal()
            try:
                return run_user_sync(db_inline, log_id, employee_id, start_dt, end_dt)
            finally:
                db_inline.close()
        
        # We MUST release the HTTP route's DB connection BEFORE waiting on the background thread.
        # Otherwise, 1 user consumes 2 database connections simultaneously (Double-Booking).
        db.close()
        
        try:
            result = await asyncio.to_thread(_inline)
            return {"status": "complete", "result": result}
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc))


@router.get("/{employee_id}/encord-sync/status/{job_id}")
async def check_sync_status(
    employee_id: int, 
    job_id: str, 
    request: Request,
    current_user: User = Depends(require_role("admin", "pm"))
):
    from arq.jobs import Job, JobStatus
    redis = getattr(request.app.state, "redis_pool", None)
    if not redis:
        raise HTTPException(status_code=503, detail="Queue unavailable.")
        
    job = Job(job_id, redis)
    status = await job.status()
    if status == JobStatus.not_found:
        raise HTTPException(status_code=404, detail="Job not found")
        
    response = {"job_id": job_id, "status": status.value}
    if status == JobStatus.complete:
        info = await job.info()
        if info:
            response["success"] = info.success
            response["result"] = info.result
    return response


@router.get("/{employee_id}/encord-sync-logs")
def get_sync_logs(
    employee_id: int,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "pm"))
):
    from app.models.encord_analytics import EncordSyncLog
    logs = db.query(EncordSyncLog).filter_by(employee_id=employee_id).order_by(EncordSyncLog.created_at.desc()).limit(20).all()
    
    return [
        {
            "id": log.id,
            "status": log.status,
            "date_range": log.date_range,
            "records_upserted": log.records_upserted,
            "created_at": log.created_at.isoformat() if log.created_at else None,
            "completed_at": log.completed_at.isoformat() if log.completed_at else None,
        }
        for log in logs
    ]
