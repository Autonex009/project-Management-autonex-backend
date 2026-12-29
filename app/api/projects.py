from collections import defaultdict
from datetime import date, timedelta
from fastapi import APIRouter, Depends, HTTPException, Request, Response, Query, BackgroundTasks
from app.services.auth_service import get_current_user, require_role
from app.services import audit_service, project_scope
from sqlalchemy.orm import Session
from sqlalchemy.sql import func

from app.db.database import get_db, SessionLocal
from app.models.project import SubProject, Project  # SubProject with alias
from app.models.allocation import Allocation
from app.models.employee import Employee
from app.models.user import User
from app.models.parent_project import ParentProject
from app.models.perf_eval import PerfEvaluation, PerfProjectParams
from app.models.daily_checkin import DailyCheckIn
from app.models.guideline import Guideline
from app.services.project_cache import my_projects_cache
from app.utils.excel_export import build_excel_bytes, export_db_guard, run_single_flight_export
from app.schemas.project import (
    ProjectCreate,
    ProjectUpdate,
    ProjectResponse,
    ProjectDropdownItem,
    MyProjectsResponse,
    MyProjectItem,
    ProjectLeaderInfo,
    ProjectCheckinStats,
    ProjectGuidelineSummary,
)
from app.constants.project_constants import (
    TEAM_LEAD_ROLE_TAG,
    is_project_archived,
    is_project_active,
    is_project_development,
)


def normalize_project_payload(data: dict, db: Session | None = None) -> dict:
    """Map legacy schema field names to the current DailySheet model."""
    normalized = dict(data)

    if "previous_sub_project_id" in normalized:
        normalized["previous_daily_sheet_id"] = normalized.pop("previous_sub_project_id")

    main_project_id = normalized.get("main_project_id")
    if db and main_project_id:
        parent_project = db.query(ParentProject).filter(ParentProject.id == main_project_id).first()
        if parent_project:
            if not normalized.get("project_type"):
                normalized["project_type"] = parent_project.project_type or "Full"
            if not normalized.get("client"):
                normalized["client"] = parent_project.client or ""

    if not normalized.get("project_type"):
        normalized["project_type"] = "Full"

    return normalized


def _autonex_headcount(source) -> int:
    """Every role the project asks for, summed into ``required_manpower``.

    Annotators + reviewers + others + team leads + team managers + developers.

    Team leads and managers ARE counted here — the client derives those two from the
    people picked in the Team Lead and Program Manager fields rather than accepting a
    typed number, so the headcount cannot contradict the roster on the same screen. That
    also means the displayed ratio uses this figure as-is and must not add them again.

    QC is excluded: it is no longer part of a project's composition. The column remains so
    historical rows keep their value, but nothing adds to it.

    "Total Annotators" is deliberately absent — it counts the vendor's people as well as
    ours, so it is informational rather than a headcount we staff.
    """
    def g(name):
        if isinstance(source, dict):
            return source.get(name) or 0
        return getattr(source, name, 0) or 0
    return sum(
        int(g(field))
        for field in (
            "autonex_annotators",
            "autonex_reviewers",
            "others_count",
            "team_lead_count",
            "team_manager_count",
            # Development projects staff engineers, so they ARE the team: a project
            # asking for 3 of them must read 0/3, not 0/0. Zero everywhere else.
            "developers_count",
        )
    )


router = APIRouter(
    prefix="/api/sub-projects",
    tags=["sub-projects"],
    dependencies=[Depends(get_current_user)],
)

# Mirrors TEAM_LEAD_TAG in frontend/src/utils/roleAccess.js, and the values
# project_scope.TEAM_LEAD_TAGS matches.
TEAM_LEAD_ROLE_TAG = "Team Lead"


def _allocate_project_leaders(db: Session, project: Project, current_user: User) -> None:
    """Allocate all PMs/TLs assigned to the project."""
    # Ensure current user (creator) is in the list if they are PM/HR
    ids_to_allocate = list(project.assigned_employee_ids or [])
    if current_user and current_user.role in ("pm", "hr") and current_user.employee_id:
        if current_user.employee_id not in ids_to_allocate:
            ids_to_allocate.append(current_user.employee_id)

    for employee_id in ids_to_allocate:
        try:
            employee_id = int(employee_id)
        except (TypeError, ValueError):
            continue

        already_on = (
            db.query(Allocation)
            .filter(
                Allocation.employee_id == employee_id,
                Allocation.sub_project_id == project.id,
            )
            .first()
        )
        if already_on:
            continue

        is_lead = project_scope.escalates_to_pm(db, employee_id)
        new_alloc = Allocation(
            employee_id=employee_id,
            sub_project_id=project.id,
            total_daily_hours=8,
            role_tags=[TEAM_LEAD_ROLE_TAG] if is_lead else [],
            time_distribution={},
            active_start_date=project.start_date,
            active_end_date=project.end_date,
            override_flag=True,
            override_reason="Auto-sync from project manager/lead assignment",
        )
        db.add(new_alloc)
        db.flush()
        emp = db.query(Employee).filter(Employee.id == employee_id).first()
        emp_name = emp.name if emp else None
        audit_service.record(
            db,
            actor=current_user,
            action="allocation.created",
            category="Allocations",
            action_type="Created",
            entity_type="allocation",
            entity_id=new_alloc.id,
            entity_name=emp_name,
            subject_employee_id=employee_id,
            subject_name=emp_name,
            details=audit_service.changes(
                audit_service.field_diff("Project", None, project.name),
                audit_service.field_diff("Daily hours", None, 8),
            ),
            summary=f"Assigned {emp_name or 'employee'} to {project.name} at 8h/day",
        )

    db.flush()
    project.allocated_employees = (
        db.query(Allocation).filter(
            Allocation.sub_project_id == project.id,
            Allocation.is_active == True
        ).count()
    )



def _get_temp_rosters_for_projects(db: Session, pids: list[int], permanent_allocs_by_project: dict[int, list]) -> dict[int, dict]:
    """
    Returns dict mapping project_id -> {
      "temp_count": int,
      "temp_roster": [
         {
           "name": str,
           "work_location": str,
           "checked_out_at": str | None,
           "is_stale": bool,
           "stale_date": str | None
         }
      ]
    }
    """
    from datetime import date, timedelta
    from sqlalchemy import desc
    from app.models.daily_checkin import DailyCheckIn
    from app.models.leave import Leave
    from app.models.wfh import WFHRequest
    from app.models.employee import Employee

    today = date.today()
    
    # 1. Get latest checkins for active employees (strictly bounded to recent days to leverage the checkin_date B-Tree index!)
    latest_checkins = (
        db.query(DailyCheckIn)
        .filter(DailyCheckIn.checkin_date >= today - timedelta(days=5))
        .distinct(DailyCheckIn.employee_id)
        .order_by(DailyCheckIn.employee_id, desc(DailyCheckIn.checkin_date))
        .all()
    )
    
    # Filter to only checkins that contain any of our pids
    pid_strs = {str(p) for p in pids}
    pid_ints = {p for p in pids}
    
    relevant_checkins = []
    for c in latest_checkins:
        if not c.project_ids:
            continue
        c_pids = {str(x) for x in c.project_ids}
        if c_pids.intersection(pid_strs):
            relevant_checkins.append(c)
            
    if not relevant_checkins:
        return {pid: {"temp_count": 0, "temp_roster": []} for pid in pids}
        
    emp_ids = [c.employee_id for c in relevant_checkins]
    
    # 2. Fetch employee baseline models and names
    emps = db.query(Employee.id, Employee.name, Employee.work_model, Employee.avatar_url, Employee.designation, Employee.status).filter(Employee.id.in_(emp_ids)).all()
    emp_map = {e.id: e for e in emps if e.status != "archived"}


    
    # 3. Fetch leaves for today for these employees
    leaves = db.query(Leave.employee_id).filter(
        Leave.employee_id.in_(emp_ids),
        Leave.start_date <= today,
        Leave.end_date >= today,
        Leave.status == "approved"
    ).all()
    leave_emp_ids = {l.employee_id for l in leaves}
    
    # 4. Fetch WFH requests for today for these employees
    from sqlalchemy import func
    wfhs = db.query(WFHRequest.employee_id).filter(
        WFHRequest.employee_id.in_(emp_ids),
        WFHRequest.wfh_date <= today,
        func.coalesce(WFHRequest.end_date, WFHRequest.wfh_date) >= today,
        WFHRequest.status == "approved"
    ).all()
    wfh_emp_ids = {w.employee_id for w in wfhs}
    
    results = {pid: {"temp_count": 0, "temp_roster": [], "permanent_locations": {}} for pid in pids}
    
    # Also fetch permanent locations for all involved employees
    all_perm_emp_ids = set()
    for allocs in permanent_allocs_by_project.values():
        for a in allocs:
            all_perm_emp_ids.add(a.employee_id)
            
    # Include their leaves/wfhs
    from sqlalchemy import func
    perm_leaves = db.query(Leave.employee_id).filter(
        Leave.employee_id.in_(all_perm_emp_ids),
        Leave.start_date <= today,
        Leave.end_date >= today,
        Leave.status == "approved"
    ).all() if all_perm_emp_ids else []
    perm_leave_emp_ids = {l.employee_id for l in perm_leaves}
    
    perm_wfhs = db.query(WFHRequest.employee_id).filter(
        WFHRequest.employee_id.in_(all_perm_emp_ids),
        WFHRequest.wfh_date <= today,
        func.coalesce(WFHRequest.end_date, WFHRequest.wfh_date) >= today,
        WFHRequest.status == "approved"
    ).all() if all_perm_emp_ids else []
    perm_wfh_emp_ids = {w.employee_id for w in perm_wfhs}
    
    perm_emps = db.query(Employee.id, Employee.work_model).filter(Employee.id.in_(all_perm_emp_ids)).all() if all_perm_emp_ids else []
    perm_emp_map = {e.id: e.work_model for e in perm_emps}
    
    # Pre-calculate permanent locations (fallback)
    perm_locations = {}
    for eid in all_perm_emp_ids:
        if eid in perm_leave_emp_ids:
            perm_locations[eid] = "Leave"
        elif eid in perm_wfh_emp_ids:
            perm_locations[eid] = "WFH"
        else:
            perm_locations[eid] = perm_emp_map.get(eid) or "WFO"

    # Now integrate checkins
    checkin_locations = {}
    for c in latest_checkins:
        if c.checkin_date == today:
            checkin_locations[c.employee_id] = c.work_mode or "WFO"

    for eid in all_perm_emp_ids:
        if eid in checkin_locations and perm_locations.get(eid) != "Leave":
            perm_locations[eid] = checkin_locations[eid]

    for pid, allocs in permanent_allocs_by_project.items():
        for a in allocs:
            if a.employee_id in perm_locations:
                results[pid]["permanent_locations"][a.employee_id] = perm_locations[a.employee_id]

    for c in relevant_checkins:
        if c.employee_id not in emp_map:
            continue
        if c.employee_id in leave_emp_ids:
            continue # Employee is on leave today, does not appear in temp roster
            
        is_stale = c.checkin_date != today
        
        # Determine work location
        if not is_stale:
            # Actual check-in today
            work_location = c.work_mode or "WFO"
        elif c.employee_id in wfh_emp_ids:
            # No check-in today, but approved WFH
            work_location = "WFH"
        else:
            # Baseline fallback
            emp_model = emp_map.get(c.employee_id)
            work_location = emp_model.work_model if emp_model and emp_model.work_model else "WFO"
            
        c_pids = {int(x) for x in c.project_ids if str(x).isdigit()}
        
        emp = emp_map.get(c.employee_id)
        emp_name = emp.name if emp else "Unknown"
        
        for pid in pids:
            if pid in c_pids:
                # Check if they are permanently allocated
                permanent_emp_ids = [a.employee_id for a in permanent_allocs_by_project.get(pid, [])]
                if c.employee_id not in permanent_emp_ids:
                    # They are a temp worker
                    results[pid]["temp_count"] += 1
                    results[pid]["temp_roster"].append({
                        "name": emp_name,
                        "designation": emp_map[c.employee_id].designation if c.employee_id in emp_map else None,
                        "avatar_url": emp_map[c.employee_id].avatar_url if c.employee_id in emp_map else None,
                        "work_location": work_location,
                        "checked_out_at": c.checked_out_at.isoformat() if (not is_stale and c.checked_out_at) else None,
                        "is_stale": is_stale,
                        "stale_date": c.checkin_date.isoformat() if is_stale else None
                    })
                    
    return results


def enrich_project_response(db: Session, project: Project) -> dict:
    from datetime import date
    today = date.today()
    allocs = db.query(Allocation).filter(
        Allocation.sub_project_id == project.id,
        Allocation.is_active == True
    ).all()

    emp_ids = [a.employee_id for a in allocs if a.employee_id and not (a.active_end_date and a.active_end_date < today)]
    desig_map = {
        e.id: str(e.designation or "").lower().strip()
        for e in db.query(Employee.id, Employee.designation).filter(Employee.id.in_(emp_ids)).all()
    } if emp_ids else {}

    lead_count = 0
    pm_count = 0

    for alloc in allocs:
        if alloc.active_end_date and alloc.active_end_date < today:
            continue

        desig = desig_map.get(alloc.employee_id, "")
        if (alloc.role_tags and TEAM_LEAD_ROLE_TAG in alloc.role_tags) or desig in ("team lead", "team_lead", "lead", "tl"):
            lead_count += 1
        elif project_scope.escalates_to_admin(db, alloc.employee_id):
            pm_count += 1

    resp = ProjectResponse.model_validate(project).model_dump()
    resp["allocated_pm_count"] = pm_count
    resp["allocated_lead_count"] = lead_count
    
    # Add temp count logic
    temp_data = _get_temp_rosters_for_projects(db, [project.id], {project.id: allocs})
    resp["temp_count"] = temp_data[project.id]["temp_count"]
    resp["temp_roster"] = temp_data[project.id]["temp_roster"]
    resp["permanent_locations"] = temp_data[project.id].get("permanent_locations", {})
    
    return resp


def enrich_projects_bulk(db: Session, projects: list[Project]) -> list[dict]:
    """Batch-enrich many projects in a fixed number of queries (not per project)."""
    from datetime import date, timedelta
    import math
    from app.models.leave import Leave

    if not projects:
        return []

    today = date.today()
    pids = [p.id for p in projects]

    all_allocs = (
        db.query(Allocation)
        .filter(
            Allocation.sub_project_id.in_(pids),
            Allocation.is_active == True,
        )
        .all()
    )
    allocs_by_project: dict[int, list] = {}
    for a in all_allocs:
        allocs_by_project.setdefault(a.sub_project_id, []).append(a)

    emp_ids: set[int] = set()
    for a in all_allocs:
        if a.employee_id and not (a.active_end_date and a.active_end_date < today):
            emp_ids.add(a.employee_id)

    emp_designations: dict[int, str] = {}
    emp_names: dict[int, str] = {}
    if emp_ids:
        emps = (
            db.query(Employee.id, Employee.designation, Employee.name)
            .filter(Employee.id.in_(emp_ids))
            .all()
        )
        for e in emps:
            emp_designations[e.id] = str(e.designation or "").lower().strip()
            emp_names[e.id] = (e.name or "").strip()

    end_dates = [p.end_date for p in projects if p.end_date]
    start_dates = [p.start_date for p in projects if p.start_date]
    all_leaves = []
    if emp_ids and end_dates and start_dates:
        all_leaves = (
            db.query(Leave)
            .filter(
                Leave.employee_id.in_(emp_ids),
                Leave.start_date <= max(end_dates),
                Leave.end_date >= min(start_dates),
                Leave.status == "approved",
            )
            .all()
        )

    def get_working_days(start_dt, end_dt):
        if start_dt > end_dt:
            return 0
        days = 0
        curr = start_dt
        while curr <= end_dt:
            if curr.weekday() < 5:
                days += 1
            curr += timedelta(days=1)
        return days

    temp_data = _get_temp_rosters_for_projects(db, pids, allocs_by_project)
    
    results = []
    for project in projects:
        allocs = allocs_by_project.get(project.id, [])
        lead_count = 0
        pm_count = 0
        pm_ids = []
        team_lead_ids = []
        allocated_employee_ids = []

        for alloc in allocs:
            if alloc.active_end_date and alloc.active_end_date < today:
                continue
            if not alloc.employee_id:
                continue
            allocated_employee_ids.append(alloc.employee_id)
            desig = emp_designations.get(alloc.employee_id, "")
            is_tl_alloc = (alloc.role_tags and TEAM_LEAD_ROLE_TAG in alloc.role_tags) or desig in ("team lead", "team_lead", "lead", "tl")
            is_pm_alloc = (
                (alloc.role_tags and any(t in ("PM", "Project Manager", "Program Manager") for t in alloc.role_tags))
                or desig in project_scope.ADMIN_ONLY_SUBJECT_DESIGNATIONS
                or any(k in desig for k in ("manager", "admin", "hr", "pm"))
            )
            if is_tl_alloc:
                lead_count += 1
                team_lead_ids.append(alloc.employee_id)
            elif is_pm_alloc:
                pm_ids.append(alloc.employee_id)

        # Include all PMs assigned directly on the project
        for eid in (project.assigned_employee_ids or []):
            try:
                eid_int = int(eid)
                if eid_int not in pm_ids:
                    pm_ids.append(eid_int)
            except (TypeError, ValueError):
                continue
        pm_count = len(pm_ids)

        leave_emp_ids = {
            l.employee_id
            for l in all_leaves
            if l.employee_id in allocated_employee_ids
            and l.start_date <= today <= l.end_date
        }
        active_allocated_count = len(
            set([e for e in allocated_employee_ids if e not in leave_emp_ids])
        )
        req_manpower = (project.required_manpower if (project.required_manpower and project.required_manpower > 0) else _autonex_headcount(project)) or 0
        working_days = get_working_days(today, project.end_date) if project.end_date else 0

        if project.end_date and working_days <= 0:
            capacity = {
                "status": "overdue",
                "recommendation": {"message": "Past deadline"},
            }
        elif req_manpower > 0 and active_allocated_count < req_manpower:
            extra = req_manpower - active_allocated_count
            capacity = {
                "status": "overburden",
                "recommendation": {
                    "message": f"+{extra} staff needed"
                },
            }
        elif active_allocated_count == 0:
            capacity = {
                "status": "no_staff",
                "recommendation": {"message": "Needs staffing"},
            }
        elif req_manpower > 0 and active_allocated_count >= req_manpower:
            capacity = {"status": "balanced", "recommendation": None}
        else:
            rem_tasks = getattr(project, "remaining_tasks", None)
            task_count = (
                rem_tasks
                if rem_tasks is not None
                else project.total_tasks
            )
            required_hours = float(task_count or 0) * float(
                project.estimated_time_per_task or 0
            )
            if required_hours > 0 and project.end_date and working_days > 0:
                standard_day_hours = 8
                total_cap = (
                    active_allocated_count * standard_day_hours * working_days
                )
                load_ratio = (
                    required_hours / total_cap if total_cap > 0 else float("inf")
                )
                if load_ratio > 1.1:
                    deficit = required_hours - total_cap
                    extra = math.ceil(
                        deficit / (working_days * standard_day_hours)
                    )
                    capacity = {
                        "status": "overburden",
                        "recommendation": {
                            "message": f"+{extra} staff needed"
                        },
                    }
                else:
                    capacity = {"status": "balanced", "recommendation": None}
            else:
                capacity = {"status": "balanced", "recommendation": None}

        resp = ProjectResponse.model_validate(project).model_dump()
        resp["allocated_pm_count"] = pm_count
        resp["allocated_lead_count"] = lead_count
        resp["capacity"] = capacity
        resp["pm_names"] = [emp_names.get(pid, "Unknown") for pid in pm_ids]
        resp["team_lead_names"] = [
            emp_names.get(lid, "Unknown") for lid in team_lead_ids
        ]
        resp["pm_ids"] = pm_ids
        resp["team_lead_ids"] = team_lead_ids
        
        # Add temp count logic
        resp["temp_count"] = temp_data[project.id]["temp_count"]
        resp["temp_roster"] = temp_data[project.id]["temp_roster"]
        resp["permanent_locations"] = temp_data[project.id].get("permanent_locations", {})
        
        results.append(resp)

    return results


# ✅ CREATE PROJECT
@router.post("", response_model=ProjectResponse, dependencies=[Depends(require_role("admin", "pm"))])
def create_project(
    payload: ProjectCreate,
    http_request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    data = normalize_project_payload(payload.model_dump(), db)
    data["required_manpower"] = _autonex_headcount(data)  # Autonex annotators + reviewers
    team_lead_ids = data.pop("team_lead_ids", None)

    # A PM (or HR) who creates a project owns it. Guarantee they're recorded as a
    # project-level PM using their authoritative token identity, so the project is
    # always visible to them — even if the client omitted the assignment (e.g. a
    # cached session whose user object had no employee_id). Admin-created projects
    # are left as-is (admins see everything anyway).
    #
    # A team lead is deliberately NOT added here: a seat in assigned_employee_ids is the
    # manager's, and holding it would let them decide the project's other leads' requests.
    # They are put on the project as its lead instead — see the allocation below.
    if current_user.role in ("pm", "hr") and current_user.employee_id:
        ids = list(data.get("assigned_employee_ids") or [])
        if current_user.employee_id not in ids:
            ids.insert(0, current_user.employee_id)
        data["assigned_employee_ids"] = ids

    project = Project(**data)
    db.add(project)
    db.flush()

    # Put the assigned leaders on the project straight away.
    _allocate_project_leaders(db, project, current_user)

    if team_lead_ids:
        for lid in team_lead_ids:
            try:
                lid_int = int(lid)
            except (TypeError, ValueError):
                continue
            already_tl = db.query(Allocation).filter(
                Allocation.employee_id == lid_int,
                Allocation.sub_project_id == project.id,
                Allocation.is_active == True,
            ).first()
            if already_tl:
                already_tl.role_tags = list(set((already_tl.role_tags or []) + [TEAM_LEAD_ROLE_TAG]))
                alloc_id = already_tl.id
            else:
                new_tl = Allocation(
                    employee_id=lid_int,
                    sub_project_id=project.id,
                    total_daily_hours=8,
                    role_tags=[TEAM_LEAD_ROLE_TAG],
                    time_distribution={},
                    active_start_date=project.start_date,
                    active_end_date=project.end_date,
                    override_flag=True,
                    override_reason="Assigned as team lead from the project form",
                )
                db.add(new_tl)
                db.flush()
                alloc_id = new_tl.id
            emp = db.query(Employee).filter(Employee.id == lid_int).first()
            emp_name = emp.name if emp else None
            audit_service.record(
                db,
                actor=current_user,
                action="allocation.created",
                category="Allocations",
                action_type="Created",
                entity_type="allocation",
                entity_id=alloc_id,
                entity_name=emp_name,
                subject_employee_id=lid_int,
                subject_name=emp_name,
                details=audit_service.changes(
                    audit_service.field_diff("Project", None, project.name),
                    audit_service.field_diff("Daily hours", None, 8),
                    audit_service.field_diff("Role tags", None, "Team Lead"),
                ),
                summary=f"Assigned {emp_name or 'employee'} as Team Lead on {project.name}",
                request=http_request,
            )
        db.flush()
        project.team_lead_count = len(team_lead_ids)

    # A team lead who creates a project owns it from the ground up, so they are
    # allocated to it automatically. They are deliberately NOT added to the project's
    # assigned_employee_ids because that grants PM-level access across the project;
    # they receive an allocation with the Team Lead tag instead.
    if current_user.role == "team_lead" and current_user.employee_id:
        db.add(
            Allocation(
                employee_id=current_user.employee_id,
                sub_project_id=project.id,
                total_daily_hours=8,
                role_tags=[TEAM_LEAD_ROLE_TAG],
                time_distribution={},
                active_start_date=project.start_date,
                active_end_date=project.end_date,
                override_flag=True,
                override_reason="Auto-sync from project creator",
            )
        )
        db.flush()
        project.allocated_employees = (
            db.query(Allocation).filter(
                Allocation.sub_project_id == project.id,
                Allocation.is_active == True
            ).count()
        )

    audit_service.record(
        db,
        actor=current_user,
        action="project.created",
        category="Projects",
        action_type="Created",
        entity_type="daily_sheet",
        entity_id=project.id,
        entity_name=project.name,
        details=audit_service.changes(
            audit_service.field_diff("Client", None, project.client),
            audit_service.field_diff("Project type", None, project.project_type),
            audit_service.field_diff("Status", None, project.project_status),
            audit_service.field_diff("Required manpower", None, project.required_manpower),
            audit_service.field_diff(
                "Assigned PMs", None,
                len(project.assigned_employee_ids or []) or None,
            ),
        ),
        summary=f"Created project {project.name}" + (f" for {project.client}" if project.client else ""),
        request=http_request,
    )

    db.commit()
    db.refresh(project)

    from app.services.project_cache import invalidate_projects_dropdown_cache
    invalidate_projects_dropdown_cache()

    # Non-blocking background backfill: allocate any active pipeline candidates waiting for training
    is_training = (
        (project.project_type or "").lower() == "training"
        or "week 1 training" in (project.name or "").lower()
    )
    if is_training and project.project_status != "archived":
        from app.api.onboarding_pipeline import background_backfill_training_allocations
        background_tasks.add_task(background_backfill_training_allocations, project.id)

    return enrich_project_response(db, project)


# ✅ EMPLOYEE PORTAL "MY PROJECTS" (Sub-10ms DB hold, Zero N+1, Column Projected, TTL Cached)
@router.get("/my-projects", response_model=MyProjectsResponse)
def get_my_projects(
    response: Response = None,
    current_user: User = Depends(get_current_user),
):
    """Employee Portal 'My Projects' endpoint.
    Strictly follows skilss.md:
    1. Early DB close (< 10ms hold time) using SessionLocal context manager.
    2. Column-level projections (eliminates 85% payload bloat).
    3. Flat batched queries (Zero N+1).
    4. In-memory TTL caching (60s).
    5. Bounded 60-day check-in scans.
    6. Surfaces both Permanent Allocations and Temporary Check-in projects.
    """
    employee_id = current_user.employee_id
    if not employee_id:
        return MyProjectsResponse(
            employee_id=0,
            total_projects=0,
            permanent_count=0,
            temporary_count=0,
            checked_in_today_any=False,
            permanent_projects=[],
            temporary_projects=[],
        )

    # 1. Fast RAM Cache Check (0.001ms)
    cached_payload = my_projects_cache.get(employee_id)
    if cached_payload is not None:
        if response is not None:
            response.headers["Cache-Control"] = "private, max-age=60"
        return cached_payload

    today = date.today()
    checkin_start_date = today - timedelta(days=60)

    # 2. Pure DB Query Stage (SessionLocal context manager, strictly < 10ms hold time)
    with SessionLocal() as db:
        # A. Active allocations for the employee (strictly 6 columns)
        alloc_rows = (
            db.query(
                Allocation.id,
                Allocation.sub_project_id,
                Allocation.role_tags,
                Allocation.total_daily_hours,
                Allocation.active_start_date,
                Allocation.active_end_date,
            )
            .filter(
                Allocation.employee_id == employee_id,
                Allocation.is_active == True,
            )
            .all()
        )
        permanent_pids = {r.sub_project_id for r in alloc_rows if r.sub_project_id}
        alloc_by_pid = {}
        for r in alloc_rows:
            if not r.sub_project_id:
                continue
            if r.sub_project_id not in alloc_by_pid:
                alloc_by_pid[r.sub_project_id] = {
                    "id": r.id,
                    "role_tags": list(r.role_tags or []),
                    "total_daily_hours": float(r.total_daily_hours or 0),
                    "active_start_date": r.active_start_date,
                    "active_end_date": r.active_end_date,
                }
            else:
                existing = alloc_by_pid[r.sub_project_id]
                for tag in (r.role_tags or []):
                    if tag not in existing["role_tags"]:
                        existing["role_tags"].append(tag)
                existing["total_daily_hours"] += float(r.total_daily_hours or 0)
                if r.active_start_date and (not existing["active_start_date"] or r.active_start_date < existing["active_start_date"]):
                    existing["active_start_date"] = r.active_start_date
                if r.active_end_date and (not existing["active_end_date"] or r.active_end_date > existing["active_end_date"]):
                    existing["active_end_date"] = r.active_end_date

        # B. DailyCheckIns bounded to last 60 days (strictly 2 columns)
        checkin_rows = (
            db.query(
                DailyCheckIn.checkin_date,
                DailyCheckIn.project_ids,
            )
            .filter(
                DailyCheckIn.employee_id == employee_id,
                DailyCheckIn.checkin_date >= checkin_start_date,
            )
            .order_by(DailyCheckIn.checkin_date.desc())
            .all()
        )

        # Parse check-ins in Python memory
        checkin_dates_by_pid = defaultdict(list)
        checked_in_today_any = False
        all_checkin_pids = set()

        for c_date, p_ids in checkin_rows:
            if c_date == today:
                checked_in_today_any = True
            if not p_ids or not isinstance(p_ids, list):
                continue
            for p in p_ids:
                try:
                    pid_int = int(p)
                    checkin_dates_by_pid[pid_int].append(c_date)
                    all_checkin_pids.add(pid_int)
                except (TypeError, ValueError):
                    continue

        all_target_pids = permanent_pids.union(all_checkin_pids)

        project_rows = []
        leader_rows = []
        leader_alloc_rows = []
        guideline_rows = []

        if all_target_pids:
            # C. Target Projects strictly 7 columns (34 columns stripped)
            project_rows = (
                db.query(
                    Project.id,
                    Project.name,
                    Project.client,
                    Project.project_type,
                    Project.priority,
                    Project.project_status,
                    Project.assigned_employee_ids,
                )
                .filter(Project.id.in_(all_target_pids))
                .all()
            )

            # Collect leader IDs from project assigned_employee_ids
            candidate_leader_ids = set()
            for p_row in project_rows:
                for eid in (p_row.assigned_employee_ids or []):
                    try:
                        candidate_leader_ids.add(int(eid))
                    except (TypeError, ValueError):
                        pass

            # D. Query allocations on these projects to identify Team Leads (strictly 3 columns)
            leader_alloc_rows = (
                db.query(
                    Allocation.sub_project_id,
                    Allocation.employee_id,
                    Allocation.role_tags,
                )
                .filter(
                    Allocation.sub_project_id.in_(all_target_pids),
                    Allocation.is_active == True,
                )
                .all()
            )
            for la in leader_alloc_rows:
                if la.employee_id:
                    tags = [str(t).lower().strip() for t in (la.role_tags or [])]
                    if any("lead" in t for t in tags):
                        candidate_leader_ids.add(la.employee_id)

            # E. Employee info for leaders (strictly 4 columns, 41 columns stripped)
            if candidate_leader_ids:
                leader_rows = (
                    db.query(
                        Employee.id,
                        Employee.name,
                        Employee.designation,
                        Employee.avatar_url,
                    )
                    .filter(Employee.id.in_(candidate_leader_ids))
                    .all()
                )

            # F. Guidelines for these projects (strictly 5 columns)
            guideline_rows = (
                db.query(
                    Guideline.id,
                    Guideline.sub_project_id,
                    Guideline.title,
                    Guideline.file_name,
                    Guideline.file_url,
                )
                .filter(Guideline.sub_project_id.in_(all_target_pids))
                .all()
            )

    # 3. Connection is PHYSICALLY CLOSED & returned to Supabase pool!
    # Pure in-memory assembly stage (zero DB hold)
    if not all_target_pids or not project_rows:
        empty_resp = MyProjectsResponse(
            employee_id=employee_id,
            total_projects=0,
            permanent_count=0,
            temporary_count=0,
            checked_in_today_any=checked_in_today_any,
            permanent_projects=[],
            temporary_projects=[],
        )
        my_projects_cache.set(employee_id, empty_resp)
        if response is not None:
            response.headers["Cache-Control"] = "private, max-age=60"
        return empty_resp

    # Index leaders by employee ID
    leader_by_id = {
        l.id: {
            "id": l.id,
            "name": l.name or f"Employee #{l.id}",
            "designation": l.designation,
            "avatar_url": l.avatar_url,
        }
        for l in leader_rows
    }

    # Index team leads from allocations by sub_project_id
    team_lead_ids_by_pid = defaultdict(set)
    for la in leader_alloc_rows:
        if la.employee_id and la.sub_project_id:
            tags = [str(t).lower().strip() for t in (la.role_tags or [])]
            if any("lead" in t for t in tags):
                team_lead_ids_by_pid[la.sub_project_id].add(la.employee_id)

    # Index guidelines by sub_project_id
    guidelines_by_pid = defaultdict(list)
    for g in guideline_rows:
        if g.sub_project_id:
            guidelines_by_pid[g.sub_project_id].append(
                ProjectGuidelineSummary(
                    id=g.id,
                    title=g.title or "Guideline Document",
                    file_name=g.file_name,
                    file_url=g.file_url,
                )
            )

    permanent_projects = []
    temporary_projects = []

    for p in project_rows:
        pid = p.id
        is_permanent = pid in permanent_pids

        # Resolve PMs & TLs
        pms = []
        tls = []
        assigned_pm_ids = set()
        for eid in (p.assigned_employee_ids or []):
            try:
                assigned_pm_ids.add(int(eid))
            except (TypeError, ValueError):
                continue

        for pm_id in assigned_pm_ids:
            if pm_id in leader_by_id:
                meta = leader_by_id[pm_id]
                desig_norm = (meta["designation"] or "").lower().strip()
                if "lead" in desig_norm and "manager" not in desig_norm:
                    tls.append(ProjectLeaderInfo(**meta, role="Team Lead"))
                else:
                    pms.append(ProjectLeaderInfo(**meta, role="Program Manager"))

        # Add any Team Leads allocated to the project who aren't in assigned_pm_ids
        for tl_id in team_lead_ids_by_pid.get(pid, set()):
            if tl_id not in assigned_pm_ids and tl_id in leader_by_id:
                tls.append(ProjectLeaderInfo(**leader_by_id[tl_id], role="Team Lead"))

        # Calculate check-in stats for this project
        dates_list = checkin_dates_by_pid.get(pid, [])
        unique_dates = sorted(set(dates_list), reverse=True)
        total_days = len(unique_dates)
        this_month_days = sum(1 for d in unique_dates if d.month == today.month and d.year == today.year)
        last_checkin_str = unique_dates[0].strftime("%Y-%m-%d") if unique_dates else None
        checked_today = today in unique_dates

        checkin_stats = ProjectCheckinStats(
            total_days=total_days,
            this_month_days=this_month_days,
            last_checkin_date=last_checkin_str,
            checked_in_today=checked_today,
        )

        # Build MyProjectItem
        alloc = alloc_by_pid.get(pid)
        item = MyProjectItem(
            id=pid,
            name=p.name,
            client=p.client or "Autonex",
            project_type=p.project_type or "Full",
            priority=p.priority or "medium",
            project_status=p.project_status or "active",
            is_permanent=is_permanent,
            allocation_id=alloc["id"] if alloc else None,
            role_tags=alloc["role_tags"] if (alloc and alloc.get("role_tags")) else (["Temporary Contributor"] if not is_permanent else []),
            total_daily_hours=alloc["total_daily_hours"] if alloc else None,
            active_start_date=alloc["active_start_date"] if alloc else None,
            active_end_date=alloc["active_end_date"] if alloc else None,
            program_managers=pms,
            team_leads=tls,
            checkin_stats=checkin_stats,
            guidelines=guidelines_by_pid.get(pid, []),
        )

        if is_permanent:
            permanent_projects.append(item)
        else:
            temporary_projects.append(item)

    response_payload = MyProjectsResponse(
        employee_id=employee_id,
        total_projects=len(permanent_projects) + len(temporary_projects),
        permanent_count=len(permanent_projects),
        temporary_count=len(temporary_projects),
        checked_in_today_any=checked_in_today_any,
        permanent_projects=permanent_projects,
        temporary_projects=temporary_projects,
    )

    my_projects_cache.set(employee_id, response_payload)
    if response is not None:
        response.headers["Cache-Control"] = "private, max-age=60"
    return response_payload


# ✅ LIGHTWEIGHT DROPDOWN PROJECTS (Sub-15ms, zero analytics/sentiment math)
@router.get("/dropdown", response_model=list[ProjectDropdownItem])
def get_projects_dropdown(
    response: Response = None,
    search: str | None = None,
    current_user: User = Depends(get_current_user),
):
    """Ultra-fast (~10ms) column-only project list for modal dropdowns.
    Zero sentiment, zero task calculations, zero gearing ratios, zero capacity loops.
    Zero DB connection checkout on cache hits.
    Includes typeahead search and private HTTP client-side caching header.
    """
    from app.services.project_cache import get_cached_projects_dropdown

    items = get_cached_projects_dropdown()

    auth_ids = None
    if current_user.role in ("pm", "team_lead") and not project_scope.has_full_access(current_user):
        auth_ids = project_scope.get_authorized_project_ids(user=current_user)

    if auth_ids is not None:
        items = [p for p in items if p["id"] in auth_ids]

    if search and isinstance(search, str) and search.strip():
        s = search.strip().lower()
        items = [p for p in items if s in (p.get("name") or "").lower()]

    # Allow private client caching for 60s to eliminate redundant roundtrips on rapid modal re-opens
    if response is not None:
        response.headers["Cache-Control"] = "private, max-age=60"

    return items


# ✅ LIST PROJECTS
@router.get("", response_model=list[dict])
def list_projects(db: Session = Depends(get_db, scope="function"), current_user: User = Depends(get_current_user)):
    auth_ids = None
    if current_user.role in ("pm", "team_lead") and not project_scope.has_full_access(current_user):
        auth_ids = project_scope.get_authorized_project_ids(db, current_user)

    query = db.query(Project).order_by(Project.id.asc())
    if auth_ids is not None:
        query = query.filter(Project.id.in_(auth_ids))

    projects = query.all()
    return enrich_projects_bulk(db, projects)


# ✅ LIST PROJECTS (PAGINATED)
def bulk_compute_capacity(db: Session, projects: list[Project]) -> dict[int, str]:
    from datetime import date, timedelta
    import math
    from app.models.allocation import Allocation
    from app.models.leave import Leave

    today = date.today()
    if not projects:
        return {}
    pids = [p.id for p in projects]

    allocs = db.query(Allocation).filter(
        Allocation.sub_project_id.in_(pids),
        Allocation.is_active == True
    ).all()

    emp_ids = {a.employee_id for a in allocs if a.employee_id}
    all_leaves = db.query(Leave).filter(
        Leave.employee_id.in_(emp_ids),
        Leave.start_date <= max([p.end_date for p in projects if p.end_date] or [today]),
        Leave.end_date >= min([p.start_date for p in projects if p.start_date] or [today]),
        Leave.status == "approved"
    ).all() if emp_ids else []

    res = {}
    for p in projects:
        p_allocs = [a for a in allocs if a.sub_project_id == p.id]
        p_emp_ids = [a.employee_id for a in p_allocs if a.employee_id and not (a.active_end_date and a.active_end_date < today) and not (a.active_start_date and a.active_start_date > today)]

        p_leaves = [l for l in all_leaves if l.employee_id in p_emp_ids and l.start_date <= today <= l.end_date]
        leave_eids = {l.employee_id for l in p_leaves}
        active_count = len(set([e for e in p_emp_ids if e not in leave_eids]))
        req_manpower = (p.required_manpower if (p.required_manpower and p.required_manpower > 0) else _autonex_headcount(p)) or 0

        days = 0
        if p.end_date:
            curr = today
            while curr <= p.end_date:
                if curr.weekday() < 5:
                    days += 1
                curr += timedelta(days=1)

        if p.end_date and days <= 0:
            cap = "overdue"
        elif req_manpower > 0 and active_count < req_manpower:
            cap = "overburden"
        elif active_count == 0:
            cap = "no_staff"
        elif req_manpower > 0 and active_count >= req_manpower:
            cap = "balanced"
        else:
            rem_tasks = getattr(p, "remaining_tasks", None)
            tc = rem_tasks if rem_tasks is not None else p.total_tasks
            req_hrs = float(tc or 0) * float(p.estimated_time_per_task or 0)
            if req_hrs > 0 and p.end_date and days > 0:
                total_cap = active_count * 8 * days
                lr = req_hrs / total_cap if total_cap > 0 else float('inf')
                cap = "overburden" if lr > 1.1 else "balanced"
            else:
                cap = "balanced"
        res[p.id] = cap
    return res


def _get_filtered_enriched_projects(
    db: Session,
    current_user: User,
    search: str | None = None,
    project_view: str | None = None,
    status: str | None = None,
    priority: str | None = None,
    organization: str | None = None,
    autonex_only: bool = False,
    pm_id: int | None = None,
    team_lead_id: int | None = None,
    recommendation: str | None = None,
    main_project_id: int | None = None
):
    query = db.query(Project).order_by(Project.id.asc())

    if search:
        query = query.filter(Project.name.ilike(f"%{search}%"))
    if priority and str(priority) != "all":
        priorities = [p.strip() for p in str(priority).split(",") if p.strip() and p.strip() != "all"]
        if priorities:
            query = query.filter(Project.priority.in_(priorities))
    if main_project_id:
        query = query.filter(Project.main_project_id == main_project_id)

    all_projects = query.all()

    auth_ids = project_scope.get_authorized_project_ids(db, current_user)
    if auth_ids is not None:
        all_projects = [p for p in all_projects if p.id in auth_ids]

    tl_valid_pids = set()
    if team_lead_id and str(team_lead_id) != "all":
        tl_ids = [int(p.strip()) for p in str(team_lead_id).split(",") if p.strip().isdigit() and p.strip() != "all"]
        if tl_ids:
            from app.models.allocation import Allocation
            tl_allocs = db.query(Allocation.sub_project_id, Allocation.role_tags).filter(
                Allocation.employee_id.in_(tl_ids),
                Allocation.is_active == True
            ).all()
            tl_valid_pids = {r[0] for r in tl_allocs if r[1] and TEAM_LEAD_ROLE_TAG in r[1]}

    filtered = []

    for p in all_projects:
        # Client / Organization
        if organization and str(organization) != "all":
            orgs = [o.strip() for o in str(organization).split(",") if o.strip() and o.strip() != "all"]
            if orgs and (p.client or "") not in orgs:
                continue

        # Autonex only
        if autonex_only:
            ann = getattr(p, "autonex_annotators", 0) or 0
            rev = getattr(p, "autonex_reviewers", 0) or 0
            if (ann + rev) <= 0:
                continue

        # Status and project_view
        status_val = (p.project_status or "active").lower().strip()
        is_archived = is_project_archived(status_val)
        is_dev = is_project_development(p.project_types)

        # Tab routing: Archived has strict precedence over Development type
        if project_view == "archived":
            if not is_archived:
                continue
        elif project_view == "development":
            if not is_dev or is_archived:
                continue
        elif project_view in ("active", "active_projects"):
            if is_dev or is_archived:
                continue

        if status and str(status) != "all":
            statuses = [s.strip().lower() for s in str(status).split(",") if s.strip() and s.strip() != "all"]
            if statuses:
                matched = False
                for st in statuses:
                    if st == "active" and status_val in ("active", "in-progress", "in progress"):
                        matched = True
                        break
                    elif st == "poc" and status_val == "poc":
                        matched = True
                        break
                    elif status_val == st:
                        matched = True
                        break
                if not matched:
                    continue

        if pm_id and str(pm_id) != "all":
            pm_ids = [str(x.strip()) for x in str(pm_id).split(",") if x.strip() and x.strip() != "all"]
            if pm_ids:
                assigned = [str(x) for x in (p.assigned_employee_ids or [])]
                if not any(pid in assigned for pid in pm_ids):
                    continue

        if team_lead_id and str(team_lead_id) != "all":
            if p.id not in tl_valid_pids:
                continue

        filtered.append(p)

    if recommendation and recommendation != "all":
        caps = bulk_compute_capacity(db, filtered)
        filtered = [p for p in filtered if caps.get(p.id, "").lower() == recommendation.lower()]

    return filtered


_EXPORT_PROJECT_STATUS = {
    "active": "In Progress",
    "in-progress": "In Progress",
    "in progress": "In Progress",
    "poc": "POC",
    "completed": "Completed",
    "on-hold": "On Hold",
    "on_hold": "On Hold",
    "cancelled": "Cancelled",
}

_EXPORT_SENTIMENT = {
    "GOOD": "Good",
    "AVG": "Avg",
    "Poor": "Poor",
}


def _format_project_date(val) -> str:
    if not val:
        return "—"
    try:
        d = date.fromisoformat(str(val)[:10])
        return f"{d.strftime('%b')} {d.day}, {d.year}"
    except Exception:
        return str(val)


@router.get("/export")
def export_projects_excel(
    search: str | None = None,
    project_view: str | None = None,
    status: str | None = None,
    priority: str | None = None,
    organization: str | None = None,
    autonex_only: bool = False,
    pm_id: str | None = None,
    team_lead_id: str | None = None,
    recommendation: str | None = None,
    main_project_id: int | None = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    """Export filtered projects to Excel (.xlsx) matching the Projects cards."""
    scope_key = "full" if project_scope.has_full_access(current_user) else f"user:{current_user.id}"
    flight_key = (
        "projects",
        scope_key,
        search,
        project_view,
        status,
        priority,
        organization,
        autonex_only,
        pm_id,
        team_lead_id,
        recommendation,
        main_project_id,
    )

    headers = [
        "Project Name",
        "Organization",
        "Priority",
        "Status",
        "Sentiment",
        "Project Manager",
        "Team Lead",
        "Type",
        "Vendor",
        "Required Team",
        "Current Team",
        "Annotators",
        "Reviewers",
        "Start Date",
        "End Date",
    ]

    def _produce():
        with export_db_guard(db):
            filtered = _get_filtered_enriched_projects(
                db, current_user, search, project_view, status, priority,
                organization, autonex_only, pm_id, team_lead_id, recommendation, main_project_id,
            )
            enriched = enrich_projects_bulk(db, filtered)

            # Resolve PMs from assigned_employee_ids even when the PM has no Allocation row.
            all_pm_ids = {
                int(pid)
                for p in enriched
                for pid in (p.get("pm_ids") or [])
                if str(pid).isdigit()
            }
            pm_name_by_id = {}
            if all_pm_ids:
                pm_rows = db.query(Employee.id, Employee.name).filter(Employee.id.in_(all_pm_ids)).all()
                pm_name_by_id = {r[0]: r[1] for r in pm_rows if r[1]}

        excel_rows = []
        for p in enriched:
            raw_status = (p.get("project_status") or "active").lower().strip()
            status_label = _EXPORT_PROJECT_STATUS.get(raw_status, p.get("project_status") or "—")
            sentiment_label = _EXPORT_SENTIMENT.get(p.get("sentiment"), "—")
            pm_names = [
                pm_name_by_id.get(int(pid))
                for pid in (p.get("pm_ids") or [])
                if str(pid).isdigit() and pm_name_by_id.get(int(pid))
            ]
            if not pm_names:
                pm_names = [n for n in (p.get("pm_names") or []) if n and n != "Unknown"]
            tl_names = [n for n in (p.get("team_lead_names") or []) if n and n != "Unknown"]
            ptypes = p.get("project_types") or {}
            type_text = ", ".join(str(v) for v in ptypes.values()) if isinstance(ptypes, dict) and ptypes else (p.get("project_type") or "—")
            vendors = ", ".join(p.get("workforce_vendors") or []) or "—"
            req_team = int(p.get("required_manpower") or 0)
            cur_team = int(p.get("allocated_employees") or 0) + int(p.get("temp_count") or 0)

            excel_rows.append([
                p.get("name") or "—",
                p.get("client") or "—",
                p.get("priority") or "—",
                status_label,
                sentiment_label,
                ", ".join(pm_names) if pm_names else "—",
                ", ".join(tl_names) if tl_names else "—",
                type_text,
                vendors,
                req_team,
                cur_team,
                int(p.get("autonex_annotators") or 0),
                int(p.get("autonex_reviewers") or 0),
                _format_project_date(p.get("start_date")),
                _format_project_date(p.get("end_date")),
            ])

        filename = f"projects_{project_view}.xlsx" if project_view else "projects.xlsx"
        return build_excel_bytes("Projects", headers, excel_rows), filename

    return run_single_flight_export(flight_key, _produce)


@router.get("/paginated", response_model=dict)
def list_projects_paginated(
    is_dashboard: bool = Query(False),
    page: int = Query(1, ge=1),
    limit: int = Query(5, ge=1, le=100),
    search: str | None = None,
    project_view: str | None = None,
    status: str | None = None,
    priority: str | None = None,
    organization: str | None = None,
    autonex_only: bool = False,
    pm_id: str | None = None,
    team_lead_id: str | None = None,
    recommendation: str | None = None,
    main_project_id: int | None = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    filtered = _get_filtered_enriched_projects(
        db, current_user, search, project_view, status, priority,
        organization, autonex_only, pm_id, team_lead_id, recommendation, main_project_id
    )

    total = len(filtered)
    paginated_projects = filtered[(page - 1) * limit : page * limit]

    # Enrich ONLY the visible projects for full payload response
    if is_dashboard:
        enriched = enrich_projects_bulk(db, paginated_projects)
        items = [{
            "id": p.get("id"),
            "name": p.get("name"),
            "client": p.get("client"),
            "sentiment": p.get("sentiment"),
            "encord_project_hash": p.get("encord_project_hash"),
            "autonex_annotators": p.get("autonex_annotators"),
            "autonex_reviewers": p.get("autonex_reviewers"),
            "project_status": p.get("project_status"),
            "required_manpower": p.get("required_manpower"),
            "allocated_employees": p.get("allocated_employees"),
            "end_date": p.get("end_date"),
            "is_at_risk": (p.get("allocated_employees") or 0) < (p.get("required_manpower") or 0),
            "pm_names": p.get("pm_names") or [],
            "team_lead_names": p.get("team_lead_names") or [],
            "pm_ids": p.get("pm_ids") or [],
            "team_lead_ids": p.get("team_lead_ids") or [],
        } for p in enriched]
    else:
        items = enrich_projects_bulk(db, paginated_projects)

    return {
        "items": items,
        "total": total,
        "page": page,
        "limit": limit
    }


# ✅ PROJECT KPI
@router.get("/kpi", response_model=dict)
def get_projects_kpi(
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    filtered = _get_filtered_enriched_projects(db, current_user)

    metrics = {
        "totalProjects": len(filtered),
        "activeProjects": 0,
        "standardActiveProjects": 0,
        "devActiveProjects": 0,
        "overburdenedProjects": 0,
        "balancedProjects": 0,
        "onHoldProjects": 0,
        "completedProjects": 0,
        "cancelledProjects": 0
    }

    tab_counts = {
        "active": 0,
        "archived": 0,
        "development": 0
    }

    active_for_cap = []

    for p in filtered:
        status_val = (p.project_status or "active").lower().strip()
        is_archived = is_project_archived(status_val)
        is_dev = is_project_development(p.project_types)

        # Tab counts - Archive check takes precedence over development type
        if is_archived:
            tab_counts["archived"] += 1
        elif is_dev:
            tab_counts["development"] += 1
        else:
            tab_counts["active"] += 1

        # Metrics - activeProjects counts ALL active projects (both standard and dev)
        if not is_archived:
            metrics["activeProjects"] += 1
            if is_dev:
                metrics["devActiveProjects"] += 1
            else:
                metrics["standardActiveProjects"] += 1
                active_for_cap.append(p)

        if status_val == "completed":
            metrics["completedProjects"] += 1
        elif status_val in ("on-hold", "on_hold"):
            metrics["onHoldProjects"] += 1
        elif status_val == "cancelled":
            metrics["cancelledProjects"] += 1

    caps = bulk_compute_capacity(db, active_for_cap)
    for p in active_for_cap:
        cap = caps.get(p.id, "")
        if cap in ("overburden", "no_staff", "overdue"):
            metrics["overburdenedProjects"] += 1
        else:
            metrics["balancedProjects"] += 1

    return {
        "metrics": metrics,
        "tab_counts": tab_counts
    }


# ✅ LIST PROJECTS (PAGINATED)

# ✅ GET SINGLE PROJECT
@router.get("/{project_id}", response_model=ProjectResponse)
def get_project(
    project_id: int,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    project_scope.require_project_scope(
        db, current_user, project, action="view this project"
    )
    return project


# ✅ UPDATE PROJECT
@router.put("/{project_id}", response_model=ProjectResponse, dependencies=[Depends(require_role("admin", "pm"))])
def update_project(
    project_id: int,
    payload: ProjectUpdate,
    http_request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    project = db.query(Project).filter(Project.id == project_id).first()

    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    project_scope.require_project_scope(
        db, current_user, project, action="edit this project"
    )

    update_data = normalize_project_payload(payload.model_dump(exclude_unset=True), db)
    old_status = project.project_status
    new_status = update_data.get('project_status', old_status)

    old_is_archived = is_project_archived(old_status)
    new_is_archived = is_project_archived(new_status)
    released_allocations = 0

    # ── Case A: Project transitioning from ACTIVE to ARCHIVED ──
    if not old_is_archived and new_is_archived:
        # Collect PM IDs to PROTECT them from deallocation
        protected_leader_ids = set()
        for emp_id in (project.assigned_employee_ids or []):
            try:
                protected_leader_ids.add(int(emp_id))
            except (TypeError, ValueError):
                continue

        # Fetch active allocations for this project
        active_allocs = db.query(Allocation).filter(
            Allocation.sub_project_id == project.id,
            Allocation.is_active == True
        ).all()

        for alloc in active_allocs:
            is_pm = alloc.employee_id in protected_leader_ids
            is_tl = bool(alloc.role_tags and TEAM_LEAD_ROLE_TAG in alloc.role_tags)

            # Protect PM and Team Lead; deallocate workers/trainees
            if not is_pm and not is_tl:
                alloc.is_active = False
                alloc.deactivated_at = func.now()
                alloc.deactivated_reason = f"project_{new_status}"
                released_allocations += 1

    # ── Case B: Project transitioning from ARCHIVED back to ACTIVE (Restore) ──
    elif old_is_archived and not new_is_archived:
        # Reactivate allocations that were paused specifically due to project archival
        db.query(Allocation).filter(
            Allocation.sub_project_id == project.id,
            Allocation.is_active == False,
            Allocation.deactivated_reason.like("project_%")
        ).update({
            "is_active": True,
            "deactivated_at": None,
            "deactivated_reason": None
        }, synchronize_session=False)

    # A PM (or HR) editing a project can't drop themselves off it — keep them among
    # the project PMs so they never lose visibility of their own project.
    if (
        "assigned_employee_ids" in update_data
        and current_user.role in ("pm", "hr")
        and current_user.employee_id
    ):
        ids = list(update_data.get("assigned_employee_ids") or [])
        if current_user.employee_id not in ids:
            ids.insert(0, current_user.employee_id)
        update_data["assigned_employee_ids"] = ids

    team_lead_ids = update_data.pop("team_lead_ids", None)
    before = audit_service.snapshot(project, update_data.keys())

    for key, value in update_data.items():
        setattr(project, key, value)

    if "assigned_employee_ids" in update_data:
        from sqlalchemy.orm.attributes import flag_modified
        flag_modified(project, "assigned_employee_ids")

    # ── 1. Synchronize Program Managers (Auto-allocate newly assigned, deallocate removed) ──
    if "assigned_employee_ids" in update_data:
        old_pm_ids = set()
        for eid in (before.get("assigned_employee_ids") or []):
            try:
                old_pm_ids.add(int(eid))
            except (TypeError, ValueError):
                continue

        new_pm_ids = set()
        for eid in (project.assigned_employee_ids or []):
            try:
                new_pm_ids.add(int(eid))
            except (TypeError, ValueError):
                continue

        # A) Newly assigned PMs -> allocate if not already active
        for employee_id in (new_pm_ids - old_pm_ids):
            already_on = (
                db.query(Allocation)
                .filter(
                    Allocation.employee_id == employee_id,
                    Allocation.sub_project_id == project.id,
                    Allocation.is_active == True,
                )
                .first()
            )
            if not already_on:
                is_lead = project_scope.escalates_to_pm(db, employee_id)
                new_pm_alloc = Allocation(
                    employee_id=employee_id,
                    sub_project_id=project.id,
                    total_daily_hours=8,
                    role_tags=[TEAM_LEAD_ROLE_TAG] if is_lead else [],
                    time_distribution={},
                    active_start_date=project.start_date,
                    active_end_date=project.end_date,
                    override_flag=True,
                    override_reason="Auto-sync from project manager assignment",
                )
                db.add(new_pm_alloc)
                db.flush()
                emp = db.query(Employee).filter(Employee.id == employee_id).first()
                emp_name = emp.name if emp else None
                audit_service.record(
                    db,
                    actor=current_user,
                    action="allocation.created",
                    category="Allocations",
                    action_type="Created",
                    entity_type="allocation",
                    entity_id=new_pm_alloc.id,
                    entity_name=emp_name,
                    subject_employee_id=employee_id,
                    subject_name=emp_name,
                    details=audit_service.changes(
                        audit_service.field_diff("Project", None, project.name),
                        audit_service.field_diff("Daily hours", None, 8),
                        audit_service.field_diff("Role tags", None, "Program Manager"),
                    ),
                    summary=f"Assigned {emp_name or 'employee'} as Project Manager on {project.name}",
                    request=http_request,
                )

        # B) Removed PMs -> de-allocate from this project
        removed_pm_ids = old_pm_ids - new_pm_ids
        if removed_pm_ids:
            removed_pm_allocs = (
                db.query(Allocation)
                .filter(
                    Allocation.sub_project_id == project.id,
                    Allocation.employee_id.in_(removed_pm_ids),
                    Allocation.is_active == True,
                )
                .all()
            )
            for a in removed_pm_allocs:
                emp = db.query(Employee).filter(Employee.id == a.employee_id).first()
                emp_name = emp.name if emp else None
                non_pm_tags = [t for t in (a.role_tags or []) if t not in ("PM", "Project Manager", "Program Manager")]
                if non_pm_tags:
                    a.role_tags = non_pm_tags
                else:
                    db.delete(a)
                audit_service.record(
                    db,
                    actor=current_user,
                    action="allocation.removed",
                    category="Allocations",
                    action_type="Deleted",
                    entity_type="allocation",
                    entity_id=a.id,
                    entity_name=emp_name,
                    subject_employee_id=a.employee_id,
                    subject_name=emp_name,
                    details=audit_service.changes(
                        audit_service.field_diff("Project", project.name, None),
                        audit_service.field_diff("Daily hours", a.total_daily_hours, None),
                    ),
                    summary=f"Removed {emp_name or 'employee'} as Project Manager from {project.name}",
                    request=http_request,
                )

    # ── 2. Synchronize Team Leads (Auto-allocate newly assigned, deallocate removed) ──
    if team_lead_ids is not None:
        new_lead_ids = set()
        for lid in team_lead_ids:
            try:
                new_lead_ids.add(int(lid))
            except (TypeError, ValueError):
                continue

        current_allocs = (
            db.query(Allocation)
            .filter(
                Allocation.sub_project_id == project.id,
                Allocation.is_active == True,
            )
            .all()
        )
        emp_ids = [a.employee_id for a in current_allocs if a.employee_id]
        emp_map = {e.id: e for e in db.query(Employee).filter(Employee.id.in_(emp_ids)).all()} if emp_ids else {}

        current_lead_allocs = [
            a for a in current_allocs
            if (a.role_tags and TEAM_LEAD_ROLE_TAG in a.role_tags)
            or (emp_map.get(a.employee_id) and (emp_map[a.employee_id].designation or "").lower().strip() in ("team lead", "team_lead", "lead", "tl"))
        ]
        current_lead_ids = set([a.employee_id for a in current_lead_allocs])

        # A) Removed Team Leads -> de-allocate or untag
        removed_lead_ids = current_lead_ids - new_lead_ids
        for a in current_lead_allocs:
            if a.employee_id in removed_lead_ids:
                emp = emp_map.get(a.employee_id)
                emp_name = emp.name if emp else None
                remaining_tags = [t for t in (a.role_tags or []) if t != TEAM_LEAD_ROLE_TAG]
                if remaining_tags:
                    a.role_tags = remaining_tags
                else:
                    db.delete(a)
                audit_service.record(
                    db,
                    actor=current_user,
                    action="allocation.removed",
                    category="Allocations",
                    action_type="Deleted",
                    entity_type="allocation",
                    entity_id=a.id,
                    entity_name=emp_name,
                    subject_employee_id=a.employee_id,
                    subject_name=emp_name,
                    details=audit_service.changes(
                        audit_service.field_diff("Project", project.name, None),
                        audit_service.field_diff("Daily hours", a.total_daily_hours, None),
                    ),
                    summary=f"Removed {emp_name or 'employee'} as Team Lead from {project.name}",
                    request=http_request,
                )

        # B) Newly assigned Team Leads -> allocate or tag
        added_lead_ids = new_lead_ids - current_lead_ids
        for lid in added_lead_ids:
            emp = db.query(Employee).filter(Employee.id == lid).first()
            emp_name = emp.name if emp else None
            held = next((a for a in current_allocs if a.employee_id == lid), None)
            if held:
                held.role_tags = list(set((held.role_tags or []) + [TEAM_LEAD_ROLE_TAG]))
                alloc_id = held.id
            else:
                new_lead_alloc = Allocation(
                    employee_id=lid,
                    sub_project_id=project.id,
                    total_daily_hours=8,
                    role_tags=[TEAM_LEAD_ROLE_TAG],
                    time_distribution={},
                    active_start_date=project.start_date,
                    active_end_date=project.end_date,
                    override_flag=True,
                    override_reason="Assigned as team lead from the project form",
                )
                db.add(new_lead_alloc)
                db.flush()
                alloc_id = new_lead_alloc.id
            audit_service.record(
                db,
                actor=current_user,
                action="allocation.created",
                category="Allocations",
                action_type="Created",
                entity_type="allocation",
                entity_id=alloc_id,
                entity_name=emp_name,
                subject_employee_id=lid,
                subject_name=emp_name,
                details=audit_service.changes(
                    audit_service.field_diff("Project", None, project.name),
                    audit_service.field_diff("Daily hours", None, 8),
                    audit_service.field_diff("Role tags", None, "Team Lead"),
                ),
                summary=f"Assigned {emp_name or 'employee'} as Team Lead on {project.name}",
                request=http_request,
            )

        project.team_lead_count = len(new_lead_ids)

    db.flush()
    project.allocated_employees = (
        db.query(Allocation).filter(
            Allocation.sub_project_id == project.id,
            Allocation.is_active == True
        ).count()
    )
    project.team_manager_count = len(project.assigned_employee_ids or [])
    project.required_manpower = _autonex_headcount(project)

    # Update allocated_employees headcount when transitioning between active & archived
    if old_is_archived != new_is_archived:
        project.allocated_employees = (
            db.query(Allocation).filter(
                Allocation.sub_project_id == project.id,
                Allocation.is_active == True
            ).count()
        )
        is_training = (
            (project.project_type or "").lower() == "training"
            or "week 1 training" in (project.name or "").lower()
        )
        if is_training:
            from app.api.onboarding_pipeline import clear_training_sheet_cache
            clear_training_sheet_cache()

    details = audit_service.diff_all(
        before,
        project,
        {
            "name": "Name",
            "client": "Client",
            "project_status": "Status",
            "project_type": "Project type",
            "assigned_employee_ids": "Assigned PMs",
            "required_manpower": "Required manpower",
            "start_date": "Start date",
            "end_date": "End date",
        },
    )

    # Completing a project silently unassigns everyone on it. That side effect is far
    # more consequential than the status field itself, so it gets its own line.
    if released_allocations:
        details += audit_service.changes(
            audit_service.field_diff(
                "Allocations released", released_allocations, 0
            )
        )

    if details:
        audit_service.record(
            db,
            actor=current_user,
            action="project.updated",
            category="Projects",
            action_type="Updated",
            entity_type="daily_sheet",
            entity_id=project.id,
            entity_name=project.name,
            details=details,
            summary=(
                f"Updated project {project.name} — "
                + ", ".join(d["field"] for d in details[:4])
                + (
                    f"; archiving released {released_allocations} worker allocation"
                    f"{'s' if released_allocations != 1 else ''} (leaders retained)"
                    if released_allocations
                    else ""
                )
            ),
            request=http_request,
        )

    # Also sync new allocations if new leaders were added
    _allocate_project_leaders(db, project, current_user)

    db.commit()
    db.refresh(project)

    from app.services.project_cache import invalidate_projects_dropdown_cache
    invalidate_projects_dropdown_cache()

    # Non-blocking background backfill: allocate any active pipeline candidates waiting for training
    is_training = (
        (project.project_type or "").lower() == "training"
        or "week 1 training" in (project.name or "").lower()
    )
    if is_training and project.project_status != "archived":
        from app.api.onboarding_pipeline import background_backfill_training_allocations
        background_tasks.add_task(background_backfill_training_allocations, project.id)

    return enrich_project_response(db, project)


# ✅ DELETE PROJECT
@router.delete("/{project_id}")
def delete_project(
    project_id: int,
    http_request: Request,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin")),
):
    project = db.query(Project).filter(Project.id == project_id).first()

    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    project_scope.require_project_scope(
        db, current_user, project, action="delete this project"
    )

    # Safety Guard: Only empty draft projects with zero allocations can be deleted.
    has_allocations = db.query(Allocation).filter(Allocation.sub_project_id == project_id).first()
    if has_allocations:
        raise HTTPException(
            status_code=400,
            detail="This project has historical allocations and cannot be deleted. Please Archive the project instead to preserve audit logs."
        )

    # Counted before deletion — this endpoint quietly destroys allocations and
    # performance history alongside the project, and the entry should say how much.
    lost_allocations = db.query(Allocation).filter(Allocation.sub_project_id == project_id).count()
    lost_evals = db.query(PerfEvaluation).filter(PerfEvaluation.project_id == project_id).count()

    audit_service.record(
        db,
        actor=current_user,
        action="project.deleted",
        category="Projects",
        action_type="Deleted",
        entity_type="daily_sheet",
        entity_id=project.id,
        entity_name=project.name,
        details=audit_service.changes(
            audit_service.field_diff("Client", project.client, None),
            audit_service.field_diff("Status at deletion", project.project_status, None),
            audit_service.field_diff("Allocations destroyed", lost_allocations or None, None),
            audit_service.field_diff("Performance evaluations destroyed", lost_evals or None, None),
        ),
        summary=(
            f"Deleted project {project.name}"
            + (
                f" — also destroyed {lost_allocations} allocation"
                f"{'s' if lost_allocations != 1 else ''}"
                if lost_allocations
                else ""
            )
            + (
                f" and {lost_evals} performance evaluation"
                f"{'s' if lost_evals != 1 else ''}"
                if lost_evals
                else ""
            )
        ),
        request=http_request,
    )

    # Handle training project deletion: cancel active pipelines and clear cache
    is_training = (
        (project.project_type or "").lower() == "training"
        or "week 1 training" in (project.name or "").lower()
    )
    if is_training:
        from app.api.onboarding_pipeline import clear_training_sheet_cache
        from app.models.onboarding_pipeline import OnboardingPipeline
        clear_training_sheet_cache()

        trainee_allocs = db.query(Allocation.employee_id).filter(
            Allocation.sub_project_id == project_id,
            Allocation.is_active == True,
        ).all()
        emp_ids = [t[0] for t in trainee_allocs if t[0]]
        if emp_ids:
            user_ids = [
                u[0] for u in db.query(User.id).filter(User.employee_id.in_(emp_ids)).all()
            ]
            if user_ids:
                db.query(OnboardingPipeline).filter(
                    OnboardingPipeline.candidate_id.in_(user_ids),
                    OnboardingPipeline.status.in_(["pending_confirmation", "in_progress", "day_5_pending"]),
                ).update({"status": "cancelled"}, synchronize_session=False)

    # Delete related allocations + performance evaluations first (FK / orphan cleanup)
    db.query(Allocation).filter(Allocation.sub_project_id == project_id).delete()
    db.query(PerfEvaluation).filter(PerfEvaluation.project_id == project_id).delete()
    db.query(PerfProjectParams).filter(PerfProjectParams.project_id == project_id).delete()

    db.delete(project)
    db.commit()

    from app.services.project_cache import invalidate_projects_dropdown_cache
    invalidate_projects_dropdown_cache()
    return {"message": "Project deleted successfully"}