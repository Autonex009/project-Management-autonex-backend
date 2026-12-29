"""WFH (Work From Home) request management API."""
import logging
from datetime import date, timedelta
from typing import List, Optional
from fastapi import BackgroundTasks, APIRouter, Depends, HTTPException, Query, Request
from app.services.auth_service import get_current_user, has_team_read, require_role
from app.services.view_cache import cached_get
from app.utils.after_response import after_response
from app.services import audit_service, project_scope
from sqlalchemy.orm import Session, load_only
from pydantic import BaseModel, Field, validator
from app.utils.business_time import today_ist
from app.db.database import get_db, release_connection
from app.models.wfh import WFHRequest
from app.models.employee import Employee
from app.models.user import User
from app.models.notification import Notification
from types import SimpleNamespace
from app.api.leaves import _get_pm_notification_targets, _get_admin_notification_targets
from app.services.slack_service import try_send_pm_wfh_request_message, try_send_wfh_status_message, get_wfh_balances_text, try_overwrite_deleted_message
from app.constants.leave_types import is_intern_or_contractor

from sqlalchemy import or_
from datetime import date as date_type

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/wfh", tags=["wfh"], dependencies=[Depends(get_current_user)])

def is_privileged_actor(user) -> bool:
    """Admin / HR / PM / Team Lead may backdate and bypass slot timing rules."""
    return getattr(user, "role", None) in ("admin", "hr", "pm", "team_lead")

@cached_get(router, "/today-ids")
def get_wfh_today_ids(db: Session = Depends(get_db, scope="function")):
    """Ultra-lightweight endpoint returning only employee IDs WFH today."""
    today = today_ist()
    wfh = db.query(WFHRequest.employee_id).filter(
        WFHRequest.status == "approved",
        WFHRequest.wfh_date == today
    ).all()
    return [w[0] for w in wfh if w[0]]


def check_wfh_access(wfh_employee_id: int, current_user: User, db: Session):
    if not has_team_read(current_user):
        is_self = current_user.employee_id == wfh_employee_id
        if not is_self:
            emp = db.query(Employee).filter(Employee.id == wfh_employee_id).first()
            if not emp or emp.email != current_user.email:
                raise HTTPException(status_code=403, detail="Access denied")


# ── Schemas ──────────────────────────────────────────────────────────────────

class WFHCreate(BaseModel):
    employee_id: int
    wfh_date: date          # start date
    end_date: Optional[date] = None   # defaults to wfh_date for single-day
    reason: str = Field(..., min_length=1)

    @validator("reason")
    def validate_reason(cls, v):
        if not v or not v.strip():
            raise ValueError("Reason cannot be empty or just whitespace.")
        return v.strip()


class WFHResponse(BaseModel):
    id: int
    employee_id: int
    wfh_date: date
    end_date: Optional[date] = None
    reason: Optional[str] = None
    status: str
    approved_by: Optional[int] = None
    # Display name for ``approved_by``, resolved server-side. Any manager or lead of a
    # project the employee is on may decide, so who did it is not inferable from the
    # employee — and ``approved_by`` is a users.id the client cannot resolve.
    approved_by_name: Optional[str] = None
    remark: Optional[str] = None
    employee_name: Optional[str] = None
    created_at: Optional[str] = None
    flagged: Optional[bool] = False

    class Config:
        from_attributes = True


class WFHApproveBody(BaseModel):
    remark: Optional[str] = None


def _push_notification(db: Session, user_id: int, title: str, message: str, notif_type: str):
    db.add(Notification(user_id=user_id, title=title, message=message, type=notif_type))


def _validate_wfh_limit(db: Session, employee: Employee, start_date: date, end_date: date, exclude_wfh_id: Optional[int] = None):
    # Collect proposed WFH working days (skip weekends)
    proposed_dates = []
    curr = start_date
    while curr <= end_date:
        if curr.weekday() < 5:  # Monday=0, Friday=4, Saturday=5, Sunday=6
            proposed_dates.append(curr)
        curr += timedelta(days=1)

    if not proposed_dates:
        return

    # Query existing active WFH requests for this employee (excluding the one being updated, if any)
    existing_wfh = db.query(WFHRequest).filter(
        WFHRequest.employee_id == employee.id,
        WFHRequest.status == "approved"
    )
    if exclude_wfh_id is not None:
        existing_wfh = existing_wfh.filter(WFHRequest.id != exclude_wfh_id)
    existing_requests = existing_wfh.all()

    existing_dates = set()
    for r in existing_requests:
        r_end = r.end_date or r.wfh_date
        curr_d = r.wfh_date
        while curr_d <= r_end:
            if curr_d.weekday() < 5:
                existing_dates.add(curr_d)
            curr_d += timedelta(days=1)

    # Check limits based on employee type
    flagged = False
    exceeds_msg = None

    if is_intern_or_contractor(employee.employee_type):
        # Limit: 2 WFH per calendar month
        month_counts = {}
        for d in existing_dates:
            key = (d.year, d.month)
            month_counts[key] = month_counts.get(key, 0) + 1
        
        exceeds_by = 0
        for d in proposed_dates:
            key = (d.year, d.month)
            new_count = month_counts.get(key, 0) + 1
            if new_count > 2:
                flagged = True
                exceeds_by += 1
            month_counts[key] = new_count
        if exceeds_by > 0:
            exceeds_msg = f"by {exceeds_by} days (monthly limit)"
    else:
        # Limit: 4 WFH per calendar month, 1 WFH per week
        month_counts = {}
        week_counts = {}
        for d in existing_dates:
            m_key = (d.year, d.month)
            month_counts[m_key] = month_counts.get(m_key, 0) + 1
            w_key = d - timedelta(days=d.weekday())
            week_counts[w_key] = week_counts.get(w_key, 0) + 1
            
        exceeds_monthly = 0
        exceeds_weekly = 0
        for d in proposed_dates:
            m_key = (d.year, d.month)
            new_m = month_counts.get(m_key, 0) + 1
            if new_m > 4:
                flagged = True
                exceeds_monthly += 1
            month_counts[m_key] = new_m

            w_key = d - timedelta(days=d.weekday())
            new_w = week_counts.get(w_key, 0) + 1
            if new_w > 1:
                flagged = True
                exceeds_weekly += 1
            week_counts[w_key] = new_w
            
        if exceeds_monthly and exceeds_weekly:
            exceeds_msg = f"by {exceeds_monthly} days (monthly limit) and {exceeds_weekly} days (weekly limit)"
        elif exceeds_monthly:
            exceeds_msg = f"by {exceeds_monthly} days (monthly limit)"
        elif exceeds_weekly:
            exceeds_msg = f"by {exceeds_weekly} days (weekly limit)"
    
    return (flagged, exceeds_msg)


def _approver_names(db: Session, requests) -> dict:
    """Map ``approved_by`` -> approver name for a batch of requests.

    ``approved_by`` holds a **users.id**, not an employees.id, so it resolves against the
    User table. Batched into one query because this feeds a full table of rows.
    """
    ids = {req.approved_by for req in requests if req.approved_by}
    if not ids:
        return {}
    rows = db.query(User.id, User.name).filter(User.id.in_(ids)).all()
    return {row[0]: row[1] for row in rows}


def _build_response(req: WFHRequest, db: Session = None, employee_name: str = None, approver_name: str = None) -> WFHResponse:
    if employee_name is None and db is not None:
        employee = db.query(Employee).filter(Employee.id == req.employee_id).first()
        employee_name = employee.name if employee else None
    if approver_name is None and db is not None and req.approved_by:
        approver_name = db.query(User.name).filter(User.id == req.approved_by).scalar()
        
    return WFHResponse(
        id=req.id,
        employee_id=req.employee_id,
        wfh_date=req.wfh_date,
        end_date=req.end_date or req.wfh_date,
        reason=req.reason,
        status=req.status,
        approved_by=req.approved_by,
        approved_by_name=approver_name,
        remark=req.remark,
        employee_name=employee_name,
        created_at=req.created_at.isoformat() if req.created_at else None,
        flagged=getattr(req, "flagged", False),
    )



def _apply_wfh_privacy_query_filter(query, current_user: User, db: Session, exclude_self: bool = False):
    """Applies privacy rules directly to the SQLAlchemy query to prevent N+1."""
    if current_user.role in ("pm", "team_lead") and not project_scope.has_full_access(current_user):
        manageable = project_scope.get_manageable_employee_ids(db, current_user, exclude_self=exclude_self)
        if manageable is not None:
            if not manageable:
                from app.models.wfh import WFHRequest
                return query.filter(WFHRequest.id == -1)
            from app.models.wfh import WFHRequest
            return query.filter(WFHRequest.employee_id.in_(manageable))
    return query

def _apply_wfh_privacy_filter(requests, current_user: User, db: Session, exclude_self: bool = False):
    """Identical privacy filter used by get_wfh_requests."""
    if current_user.role in ("pm", "team_lead") and not project_scope.has_full_access(current_user):
        manageable_cache = {current_user.employee_id: not exclude_self}
        filtered = []
        for req in requests:
            if req.employee_id not in manageable_cache:
                manageable_cache[req.employee_id] = project_scope.can_manage_employee(
                    db, current_user, req.employee_id
                )
            if manageable_cache.get(req.employee_id, False):
                filtered.append(req)
        return filtered
    return requests

@cached_get(router, "/page", shared=True)
def get_wfh_page(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    search: Optional[str] = Query(None, max_length=200),
    status: Optional[str] = Query("all"),
    today_only: bool = Query(False),
    sort: Optional[str] = Query("", description="'' | 'asc' | 'desc'  (wfh_date)"),
    employee_id: Optional[int] = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    """
    Paginated WFH list. Same filters + privacy rules the frontend applies today.
    Existing GET /api/wfh is unchanged.
    """
    if not has_team_read(current_user):
        if employee_id is None:
            employee_id = current_user.employee_id
            if employee_id is None:
                emp = db.query(Employee).filter(Employee.email == current_user.email).first()
                if emp:
                    employee_id = emp.id
                else:
                    raise HTTPException(status_code=403, detail="Access denied")
        else:
            is_self = current_user.employee_id == employee_id
            if not is_self:
                emp = db.query(Employee).filter(Employee.id == employee_id).first()
                if not emp or emp.email != current_user.email:
                    raise HTTPException(status_code=403, detail="Access denied")

    q = db.query(WFHRequest)

    if employee_id:
        q = q.filter(WFHRequest.employee_id == employee_id)

    if status and status != "all":
        q = q.filter(WFHRequest.status == status)

    if today_only:
        today = today_ist()
        q = q.filter(WFHRequest.wfh_date == today)

    if search and search.strip():
        term = f"%{search.strip()}%"
        q = q.outerjoin(Employee, Employee.id == WFHRequest.employee_id).filter(
            or_(
                Employee.name.ilike(term),
                WFHRequest.reason.ilike(term),
            )
        )

    exclude_self_flag = (employee_id is None) and current_user.role in ('pm', 'team_lead')
    q = _apply_wfh_privacy_query_filter(q, current_user, db, exclude_self=exclude_self_flag)
    by_date = WFHRequest.wfh_date.asc() if sort == "asc" else WFHRequest.wfh_date.desc()
    # id breaks ties, so a row can't appear on two pages or on none.
    page_items = q.order_by(by_date, WFHRequest.id.desc()).offset((page - 1) * page_size).limit(page_size).all()
    if page == 1 and len(page_items) < page_size:
        total = len(page_items)
    else:
        total = q.count()

    emp_ids = list({r.employee_id for r in page_items})
    employees = {
        e.id: e for e in db.query(Employee.id, Employee.name).filter(Employee.id.in_(emp_ids)).all()
    }
    approver_names = _approver_names(db, page_items)

    items = [
        _build_response(
            req, 
            employee_name=employees[req.employee_id].name if req.employee_id in employees else "Unknown",
            approver_name=approver_names.get(req.approved_by)
        ) 
        for req in page_items
    ]

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": (total + page_size - 1) // page_size if page_size else 0,
    }
# ── Endpoints ─────────────────────────────────────────────────────────────────

@cached_get(router, "", shared=True, response_model=List[WFHResponse])
def get_wfh_requests(
    employee_id: Optional[int] = Query(None),
    month: Optional[str] = Query(None, description="YYYY-MM"),
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    """Get WFH requests. Filter by employee_id and/or month (YYYY-MM)."""
    if not has_team_read(current_user):
        if employee_id is None:
            employee_id = current_user.employee_id
            if employee_id is None:
                emp = db.query(Employee).filter(Employee.email == current_user.email).first()
                if emp:
                    employee_id = emp.id
                else:
                    raise HTTPException(status_code=403, detail="Access denied")
        else:
            is_self = current_user.employee_id == employee_id
            if not is_self:
                emp = db.query(Employee).filter(Employee.id == employee_id).first()
                if not emp or emp.email != current_user.email:
                    raise HTTPException(status_code=403, detail="Access denied")
    q = db.query(*WFHRequest.__table__.columns)  # plain rows, as in get_all_leaves
    if employee_id:
        q = q.filter(WFHRequest.employee_id == employee_id)
    if month:
        try:
            year, mo = int(month[:4]), int(month[5:7])
            from datetime import date as dt
            start = dt(year, mo, 1)
            end_mo = mo + 1 if mo < 12 else 1
            end_yr = year if mo < 12 else year + 1
            end = dt(end_yr, end_mo, 1)
            q = q.filter(WFHRequest.wfh_date >= start, WFHRequest.wfh_date < end)
        except Exception:
            pass
    exclude_self_flag = (employee_id is None) and current_user.role in ('pm', 'team_lead')
    q = _apply_wfh_privacy_query_filter(q, current_user, db, exclude_self=exclude_self_flag)
    requests = q.order_by(WFHRequest.wfh_date.desc()).all()

    emp_ids = list({r.employee_id for r in requests if r.employee_id})
    employees = (
        {
            e.id: e
            for e in db.query(Employee)
            .options(load_only(Employee.id, Employee.name))
            .filter(Employee.id.in_(emp_ids))
            .all()
        }
        if emp_ids else {}
    )
    # Batched rather than per-row: this builds a whole table, and _build_response's
    # single lookup would become one query per request.
    approver_names = _approver_names(db, requests)
    result = []
    for req in requests:
        emp = employees.get(req.employee_id)
        result.append(WFHResponse(
            id=req.id,
            employee_id=req.employee_id,
            wfh_date=req.wfh_date,
            end_date=req.end_date or req.wfh_date,
            reason=req.reason,
            status=req.status,
            approved_by=req.approved_by,
            approved_by_name=approver_names.get(req.approved_by),
            remark=req.remark,
            employee_name=emp.name if emp else None,
            created_at=req.created_at.isoformat() if req.created_at else None,
            flagged=getattr(req, "flagged", False),
        ))
    return result


def _send_wfh_request_to_pms(wfh_id: int, messages: list[dict]) -> None:
    """Background: DM each manager, then remember the messages so later changes can edit them."""
    from app.db.database import SessionLocal

    sent = [try_send_pm_wfh_request_message(**message) for message in messages]
    sent = [(ts, channel) for ts, channel in sent if ts and channel]
    if not sent:
        return
    db = SessionLocal()
    try:
        db.query(WFHRequest).filter(WFHRequest.id == wfh_id).update({
            "slack_pm_message_ts": ",".join(ts for ts, _ in sent),
            "slack_pm_channel_id": ",".join(channel for _, channel in sent),
        })
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning("Could not store Slack message ids for WFH %s: %s", wfh_id, exc)
    finally:
        db.close()


@router.post("", response_model=WFHResponse, status_code=201)
def create_wfh_request(
    payload: WFHCreate,
    http_request: Request,
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    """Submit a WFH request."""
    check_wfh_access(payload.employee_id, current_user, db)
    employee = db.query(Employee).filter(Employee.id == payload.employee_id).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    end_date = payload.end_date or payload.wfh_date
    if end_date < payload.wfh_date:
        raise HTTPException(status_code=400, detail="End date cannot be before start date")

    if not is_privileged_actor(current_user):
        today = today_ist()
        if payload.wfh_date < today:
            raise HTTPException(
                status_code=400,
                detail="Cannot apply WFH for a past date.",
            )

    # Check for overlap with existing non-rejected WFH requests
    overlap = db.query(WFHRequest).filter(
        WFHRequest.employee_id == payload.employee_id,
        WFHRequest.status != "rejected",
        WFHRequest.wfh_date <= end_date,
        (WFHRequest.end_date >= payload.wfh_date) | (WFHRequest.wfh_date >= payload.wfh_date),
    ).first()
    if overlap:
        overlap_end = overlap.end_date or overlap.wfh_date
        raise HTTPException(
            status_code=409,
            detail=f"A WFH request already exists overlapping this period ({overlap.wfh_date} – {overlap_end}).",
        )

    # Validate WFH limit
    is_flagged, exceeds_msg = _validate_wfh_limit(db, employee, payload.wfh_date, end_date)

    req = WFHRequest(
        employee_id=payload.employee_id,
        wfh_date=payload.wfh_date,
        end_date=end_date,
        reason=payload.reason,
        status="pending",
        flagged=is_flagged,
    )
    db.add(req)
    db.commit()
    db.refresh(req)
    req._exceeds_msg = exceeds_msg

    wfh_period = (
        f"{req.wfh_date} → {req.end_date}"
        if req.end_date and req.end_date != req.wfh_date
        else str(req.wfh_date)
    )
    audit_service.record(
        db,
        actor=current_user,
        action="wfh.applied",
        category="WFH",
        action_type="Applied",
        entity_type="wfh_request",
        entity_id=req.id,
        entity_name=employee.name,
        subject_employee_id=employee.id,
        subject_name=employee.name,
        details=audit_service.changes(
            audit_service.field_diff("Dates", None, wfh_period),
            audit_service.field_diff("Reason", None, req.reason),
            audit_service.field_diff("Status", None, req.status),
            audit_service.field_diff("Over WFH limit", None, True if is_flagged else None),
        ),
        summary=(
            "Applied for WFH"
            + (
                f" on behalf of {employee.name}"
                if current_user.employee_id != employee.id
                else ""
            )
            + f" ({wfh_period})"
        ),
        request=http_request,
    )

    # Notify employee (in-app)
    emp_user = db.query(User).filter(User.employee_id == employee.id).first()
    if emp_user:
        _push_notification(db, emp_user.id, "WFH request submitted",
            f"Your WFH request for {req.wfh_date} has been submitted and is pending approval.",
            "wfh_applied")
        db.commit()

    # WFH PM & Admin Notification Routing:
    dummy_leave = SimpleNamespace(start_date=req.wfh_date, end_date=end_date)
    # Tiers as on the leave path (see services/project_scope.py): a manager's own request
    # goes to Admin alone, a team lead's goes to their PM *and* Admin, everyone else's goes
    # to the PM(s) and lead(s) of their projects with Admin as the fallback.
    escalates_to_admin = project_scope.escalates_to_admin(db, employee.id)
    escalates_to_pm = project_scope.escalates_to_pm(db, employee.id)
    pm_targets = (
        [] if escalates_to_admin
        else _get_pm_notification_targets(db, employee, dummy_leave)
    )
    notify_admins = escalates_to_admin or escalates_to_pm or not pm_targets

    notified_user_ids: set[int] = set()
    duration_days = sum(1 for i in range((end_date - req.wfh_date).days + 1) if (req.wfh_date + timedelta(days=i)).weekday() < 5)
    messages: list[dict] = []
    balances_text = get_wfh_balances_text(db, employee) if pm_targets else ""

    for target in pm_targets:
        # In-app notification for PM
        pm_emp_id = getattr(target["pm_employee"], "id", None)
        if pm_emp_id:
            pm_user = db.query(User).filter(User.employee_id == pm_emp_id).first()
            if pm_user and pm_user.id not in notified_user_ids:
                notified_user_ids.add(pm_user.id)
                _push_notification(
                    db, pm_user.id,
                    f"New WFH request from {employee.name}",
                    f"{employee.name} has requested WFH on {req.wfh_date}.",
                    "wfh_applied",
                )

        # Slack DM for PM
        pm_slack_id = target.get("pm_slack_user_id")
        if pm_slack_id:
            messages.append(dict(
                pm_slack_user_id=pm_slack_id,
                pm_name=getattr(target["pm_employee"], "name", "PM"),
                employee_name=employee.name,
                employee_email=employee.email,
                employee_designation=employee.designation,
                start_date=req.wfh_date.isoformat(),
                end_date=end_date.isoformat(),
                duration_days=duration_days,
                reason=req.reason,
                impacted_projects=target.get("impacted_projects", []),
                wfh_id=req.id,
                exceeds_limit=req.flagged or False,
                wfh_balances_text=balances_text,
                exceeds_limit_text=f"{req._exceeds_msg} (Approval requires a mandatory remark)." if getattr(req, '_exceeds_msg', None) else None,
            ))

    # Admins: as a fallback when nobody else resolved, and additionally for a team lead's
    # own request, which is theirs to countersign alongside the program manager.
    if notify_admins:
        # FUTURE: To expand this to HR/Admins, simply uncomment this block:
        # admin_targets = _get_admin_notification_targets(db)
        # for target in admin_targets:
        #     admin_slack_id = target.get("pm_slack_user_id")
        #     if admin_slack_id:
        #         try_send_pm_wfh_request_message(
        #             pm_slack_user_id=admin_slack_id,
        #             pm_name=getattr(target["pm_employee"], "name", "Admin"),
        #             employee_name=employee.name,
        #             employee_email=employee.email,
        #             employee_designation=employee.designation,
        #             start_date=req.wfh_date.isoformat(),
        #             end_date=end_date.isoformat(),
        #             duration_days=duration_days,
        #             reason=req.reason,
        #             impacted_projects=target.get("impacted_projects", []),
        #             wfh_id=req.id,
        #         )

        for admin_user in db.query(User).filter(User.role == "admin", User.is_active == True).all():
            if admin_user.id not in notified_user_ids:
                notified_user_ids.add(admin_user.id)
                _push_notification(
                    db, admin_user.id,
                    f"WFH request from {employee.name}",
                    f"{employee.name} has requested WFH on {req.wfh_date}.",
                    "wfh_applied",
                )
    db.commit()
    if messages:
        after_response(background_tasks, _send_wfh_request_to_pms, req.id, messages)

    return _build_response(req, db)


@router.patch("/{wfh_id}/approve")
def approve_wfh(
    wfh_id: int,
    http_request: Request,
    approved_by: int = Query(0, deprecated=True),
    body: WFHApproveBody = WFHApproveBody(),
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "pm")),
):
    """Approve a WFH request. Approver comes from the session; ``approved_by`` is ignored."""
    req = db.query(WFHRequest).filter(WFHRequest.id == wfh_id).first()
    if not req:
        raise HTTPException(status_code=404, detail="WFH request not found")

    # Authorise before validating, so a caller outside this employee's projects gets a
    # 403 rather than a hint that supplying a remark would have worked.
    project_scope.require_employee_scope(
        db, current_user, req.employee_id, action="approve WFH"
    )

    if getattr(req, "flagged", False) and not (body.remark and body.remark.strip()):
        raise HTTPException(
            status_code=400,
            detail="Flagged WFH requests (exceeding limits) require a remark to be approved."
        )

    employee = db.query(Employee).filter(Employee.id == req.employee_id).first()
    approver_name = current_user.name or "Admin"

    previous_status = req.status
    previous_remark = req.remark
    req.status = "approved"
    req.approved_by = current_user.id
    req.remark = body.remark

    audit_service.record(
        db,
        actor=current_user,
        action="wfh.approved",
        category="WFH",
        action_type="Approved",
        entity_type="wfh_request",
        entity_id=req.id,
        entity_name=employee.name if employee else None,
        subject_employee_id=req.employee_id,
        subject_name=employee.name if employee else None,
        details=audit_service.changes(
            audit_service.field_diff("Status", previous_status, "approved"),
            audit_service.field_diff("Remark", previous_remark, req.remark),
        ),
        summary=(
            f"Approved WFH for {employee.name if employee else 'employee'} "
            f"({req.wfh_date}{f' → {req.end_date}' if req.end_date and req.end_date != req.wfh_date else ''})"
        ),
        request=http_request,
    )
    db.commit()

    emp_user = db.query(User).filter(User.employee_id == req.employee_id).first()
    if emp_user:
        _push_notification(db, emp_user.id, "WFH approved",
            f"Your WFH request for {req.wfh_date} has been approved by {approver_name}.",
            "wfh_approved")
        db.commit()

    after_response(
        background_tasks,
        try_send_wfh_status_message,
        employee_email=employee.email if employee else "unknown",
        employee_name=employee.name if employee else "unknown",
        start_date=req.wfh_date.isoformat(),
        end_date=req.end_date.isoformat() if req.end_date else req.wfh_date.isoformat(),
        pm_name=approver_name,
        approved=True,
    )

    trigger_wfh_revalidation(employee.id if employee else req.employee_id)
    return {"message": "WFH request approved", "wfh_id": wfh_id, "status": "approved"}


@router.patch("/{wfh_id}/reject")
def reject_wfh(
    wfh_id: int,
    http_request: Request,
    approved_by: int = Query(0, deprecated=True),
    body: WFHApproveBody = WFHApproveBody(),
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "pm")),
):
    """Reject a WFH request. Rejecter comes from the session; ``approved_by`` is ignored."""
    req = db.query(WFHRequest).filter(WFHRequest.id == wfh_id).first()
    if not req:
        raise HTTPException(status_code=404, detail="WFH request not found")

    project_scope.require_employee_scope(
        db, current_user, req.employee_id, action="reject WFH"
    )

    approver_name = current_user.name or "Admin"
    employee = db.query(Employee).filter(Employee.id == req.employee_id).first()

    previous_status = req.status
    req.status = "rejected"
    req.approved_by = current_user.id
    req.remark = body.remark

    audit_service.record(
        db,
        actor=current_user,
        action="wfh.rejected",
        category="WFH",
        action_type="Rejected",
        entity_type="wfh_request",
        entity_id=req.id,
        entity_name=employee.name if employee else None,
        subject_employee_id=req.employee_id,
        subject_name=employee.name if employee else None,
        details=audit_service.changes(
            audit_service.field_diff("Status", previous_status, "rejected"),
            audit_service.field_diff("Remark", None, req.remark),
        ),
        summary=(
            f"Rejected WFH for {employee.name if employee else 'employee'} "
            f"({req.wfh_date})"
        ),
        request=http_request,
    )
    db.commit()

    emp_user = db.query(User).filter(User.employee_id == req.employee_id).first()
    if emp_user:
        _push_notification(db, emp_user.id, "WFH request declined",
            f"Your WFH request for {req.wfh_date} was declined by {approver_name}.",
            "wfh_rejected")
        db.commit()

    after_response(
        background_tasks,
        try_send_wfh_status_message,
        employee_email=employee.email if employee else "unknown",
        employee_name=employee.name if employee else "unknown",
        start_date=req.wfh_date.isoformat(),
        end_date=req.end_date.isoformat() if req.end_date else req.wfh_date.isoformat(),
        pm_name=approver_name,
        approved=False,
    )

    return {"message": "WFH request rejected", "wfh_id": wfh_id, "status": "rejected"}


@router.patch("/{wfh_id}/undo-reject")
def undo_reject_wfh(
    wfh_id: int,
    http_request: Request,
    approved_by: int = Query(0, deprecated=True),
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "pm")),
):
    """Reopen a rejected WFH request back to pending. ``approved_by`` is ignored."""
    req = db.query(WFHRequest).filter(WFHRequest.id == wfh_id).first()
    if not req:
        raise HTTPException(status_code=404, detail="WFH request not found")

    project_scope.require_employee_scope(
        db, current_user, req.employee_id, action="reopen a rejected WFH request"
    )

    if req.status != "rejected":
        raise HTTPException(status_code=400, detail=f"WFH request is not rejected (status: {req.status})")

    end_date = req.end_date or req.wfh_date
    # Re-check overlap since another non-rejected WFH request may have been created in this
    # window while this one was rejected (rejected requests don't block new ones).
    overlap = db.query(WFHRequest).filter(
        WFHRequest.employee_id == req.employee_id,
        WFHRequest.id != wfh_id,
        WFHRequest.status != "rejected",
        WFHRequest.wfh_date <= end_date,
        (WFHRequest.end_date >= req.wfh_date) | (WFHRequest.wfh_date >= req.wfh_date),
    ).first()
    if overlap:
        overlap_end = overlap.end_date or overlap.wfh_date
        raise HTTPException(
            status_code=409,
            detail=f"Cannot reopen — it now overlaps another active WFH request ({overlap.wfh_date} – {overlap_end}).",
        )

    previous_status = req.status
    req.status = "pending"
    req.approved_by = current_user.id

    reopened_employee = db.query(Employee).filter(Employee.id == req.employee_id).first()
    audit_service.record(
        db,
        actor=current_user,
        action="wfh.reject_undone",
        category="WFH",
        action_type="Restored",
        entity_type="wfh_request",
        entity_id=req.id,
        entity_name=reopened_employee.name if reopened_employee else None,
        subject_employee_id=req.employee_id,
        subject_name=reopened_employee.name if reopened_employee else None,
        details=audit_service.changes(
            audit_service.field_diff("Status", previous_status, "pending"),
        ),
        summary=(
            f"Reopened a rejected WFH request for "
            f"{reopened_employee.name if reopened_employee else 'employee'} "
            f"({req.wfh_date}) — back to pending"
        ),
        request=http_request,
    )
    db.commit()

    emp_user = db.query(User).filter(User.employee_id == req.employee_id).first()
    if emp_user:
        _push_notification(db, emp_user.id, "WFH request reopened",
            f"Your WFH request for {req.wfh_date} has been reopened and is pending approval.",
            "wfh_applied")
        db.commit()

    return {"message": "WFH request reopened", "wfh_id": wfh_id, "status": "pending"}


@router.patch("/{wfh_id}/undo-approve")
def undo_approve_wfh(
    wfh_id: int,
    http_request: Request,
    approved_by: int = Query(0, deprecated=True),
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "pm")),
):
    """Revoke an approval, reverting the WFH request back to pending. ``approved_by`` ignored."""
    req = db.query(WFHRequest).filter(WFHRequest.id == wfh_id).first()
    if not req:
        raise HTTPException(status_code=404, detail="WFH request not found")

    project_scope.require_employee_scope(
        db, current_user, req.employee_id, action="revoke a WFH approval"
    )

    if req.status != "approved":
        raise HTTPException(status_code=400, detail=f"WFH request is not approved (status: {req.status})")

    previous_status = req.status
    req.status = "pending"
    req.approved_by = current_user.id

    revoked_employee = db.query(Employee).filter(Employee.id == req.employee_id).first()
    audit_service.record(
        db,
        actor=current_user,
        action="wfh.approval_revoked",
        category="WFH",
        action_type="Restored",
        entity_type="wfh_request",
        entity_id=req.id,
        entity_name=revoked_employee.name if revoked_employee else None,
        subject_employee_id=req.employee_id,
        subject_name=revoked_employee.name if revoked_employee else None,
        details=audit_service.changes(
            audit_service.field_diff("Status", previous_status, "pending"),
        ),
        summary=(
            f"Revoked WFH approval for "
            f"{revoked_employee.name if revoked_employee else 'employee'} "
            f"({req.wfh_date}) — back to pending"
        ),
        request=http_request,
    )
    db.commit()

    emp_user = db.query(User).filter(User.employee_id == req.employee_id).first()
    if emp_user:
        _push_notification(db, emp_user.id, "WFH approval revoked",
            f"Your WFH request for {req.wfh_date} is back to pending — approval was revoked.",
            "wfh_applied")
        db.commit()

    return {"message": "WFH approval revoked, reverted to pending", "wfh_id": wfh_id, "status": "pending"}


@router.put("/{wfh_id}", response_model=WFHResponse)
def update_wfh_request(
    wfh_id: int,
    payload: WFHCreate,
    http_request: Request,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    """Edit a WFH request. Only allowed before the WFH date."""
    req = db.query(WFHRequest).filter(WFHRequest.id == wfh_id).first()
    if not req:
        raise HTTPException(status_code=404, detail="WFH request not found")
    check_wfh_access(req.employee_id, current_user, db)
    check_wfh_access(payload.employee_id, current_user, db)
    end_date = payload.end_date or payload.wfh_date
    if end_date < payload.wfh_date:
        raise HTTPException(status_code=400, detail="End date cannot be before start date")

    # Check for overlap with other non-rejected WFH requests (excluding this one)
    overlap = db.query(WFHRequest).filter(
        WFHRequest.employee_id == req.employee_id,
        WFHRequest.id != wfh_id,
        WFHRequest.status != "rejected",
        WFHRequest.wfh_date <= end_date,
        (WFHRequest.end_date >= payload.wfh_date) | (WFHRequest.wfh_date >= payload.wfh_date),
    ).first()
    if overlap:
        overlap_end = overlap.end_date or overlap.wfh_date
        raise HTTPException(
            status_code=409,
            detail=f"A WFH request already exists overlapping this period ({overlap.wfh_date} – {overlap_end}).",
        )

    employee = db.query(Employee).filter(Employee.id == req.employee_id).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    # Validate WFH limit
    is_flagged, exceeds_msg = _validate_wfh_limit(db, employee, payload.wfh_date, end_date, exclude_wfh_id=wfh_id)

    before = audit_service.snapshot(req, ["wfh_date", "end_date", "reason", "status", "flagged"])

    req.wfh_date = payload.wfh_date
    req.end_date = end_date
    req.reason = payload.reason
    req.status = "pending"  # reset so manager re-reviews
    req.flagged = is_flagged
    req._exceeds_msg = exceeds_msg

    audit_service.record(
        db,
        actor=current_user,
        action="wfh.updated",
        category="WFH",
        action_type="Updated",
        entity_type="wfh_request",
        entity_id=req.id,
        entity_name=employee.name,
        subject_employee_id=req.employee_id,
        subject_name=employee.name,
        details=audit_service.diff_all(
            before,
            req,
            {
                "wfh_date": "Start date",
                "end_date": "End date",
                "reason": "Reason",
                "status": "Status",
                "flagged": "Over WFH limit",
            },
        ),
        summary=(
            f"Edited WFH request for {employee.name} ({req.wfh_date}) — "
            f"reset to pending for re-approval"
        ),
        request=http_request,
    )
    db.commit()
    db.refresh(req)
    return _build_response(req, db)


@router.delete("/{wfh_id}")
def delete_wfh(
    wfh_id: int,
    http_request: Request,
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user)
):
    req = db.query(WFHRequest).filter(WFHRequest.id == wfh_id).first()
    if not req:
        raise HTTPException(status_code=404, detail="WFH request not found")
    check_wfh_access(req.employee_id, current_user, db)
    
    if req.status and req.status != "pending":
        if current_user.role not in ["admin", "hr", "pm", "team_lead"]:
            raise HTTPException(status_code=400, detail="Cannot delete a WFH request that has already been approved or rejected.")
    if req.wfh_date <= date.today() and current_user.role not in ["admin", "hr", "pm", "team_lead"]:
        raise HTTPException(status_code=400, detail="Cannot delete a WFH request on or after its date")

    deleted_employee = db.query(Employee).filter(Employee.id == req.employee_id).first()
    deleted_name = deleted_employee.name if deleted_employee else None
    audit_service.record(
        db,
        actor=current_user,
        action="wfh.deleted",
        category="WFH",
        action_type="Deleted",
        entity_type="wfh_request",
        entity_id=req.id,
        entity_name=deleted_name,
        subject_employee_id=req.employee_id,
        subject_name=deleted_name,
        details=audit_service.changes(
            audit_service.field_diff("Dates", f"{req.wfh_date} → {req.end_date or req.wfh_date}", None),
            audit_service.field_diff("Status at deletion", req.status, None),
        ),
        summary=(
            f"Deleted WFH request for {deleted_name or 'employee'} "
            f"({req.wfh_date}), was {req.status}"
        ),
        request=http_request,
    )

    if req.slack_pm_message_ts and req.slack_pm_channel_id:
        tss = req.slack_pm_message_ts.split(",")
        chs = req.slack_pm_channel_id.split(",")
        for ts, ch in zip(tss, chs):
            after_response(background_tasks, try_overwrite_deleted_message, ch, ts)

    db.delete(req)
    db.commit()
    return {"message": "WFH request deleted"}



def _revalidate_pending_wfh_background(employee_id: int, db: Session):
    try:
        from app.services.slack_service import try_update_pm_wfh_request_message
        from datetime import timedelta
        
        employee = db.query(Employee).filter(Employee.id == employee_id).first()
        if not employee: return
        
        # Determine limits
        monthly_limit = 2 if is_intern_or_contractor(employee.employee_type) else 4
        weekly_limit = None if is_intern_or_contractor(employee.employee_type) else 1
        
        # Get all pending WFH
        pending_wfh = db.query(WFHRequest).filter(
            WFHRequest.employee_id == employee_id,
            WFHRequest.status == "pending"
        ).order_by(WFHRequest.wfh_date.asc(), WFHRequest.id.asc()).all()
        
        if not pending_wfh:
            return

        def _get_start_of_week(dt):
            return dt - timedelta(days=dt.weekday())

        def calc_days(start_date, end_date):
            return sum(1 for i in range((end_date - start_date).days + 1) if (start_date + timedelta(days=i)).weekday() < 5)

        for p_req in pending_wfh:
            month_start = p_req.wfh_date.replace(day=1)
            next_month = month_start.replace(day=28) + timedelta(days=4)
            month_end = next_month.replace(day=1)
            
            end_date = p_req.end_date or p_req.wfh_date
            req_days = calc_days(p_req.wfh_date, end_date)
            
            approved_month = db.query(WFHRequest).filter(
                WFHRequest.employee_id == employee_id,
                WFHRequest.status == "approved",
                WFHRequest.wfh_date >= month_start,
                WFHRequest.wfh_date < month_end,
            ).all()
            used_this_month = sum(calc_days(r.wfh_date, r.end_date or r.wfh_date) for r in approved_month)
            
            flagged = False
            exceeds_msg_parts = []
            
            if used_this_month + req_days > monthly_limit:
                flagged = True
                exceeded = (used_this_month + req_days) - monthly_limit
                exceeds_msg_parts.append(f"{exceeded} days (monthly limit)")
                
            if weekly_limit is not None:
                week_start = _get_start_of_week(p_req.wfh_date)
                week_end = week_start + timedelta(days=7)
                approved_week = db.query(WFHRequest).filter(
                    WFHRequest.employee_id == employee_id,
                    WFHRequest.status == "approved",
                    WFHRequest.wfh_date >= week_start,
                    WFHRequest.wfh_date < week_end,
                ).all()
                used_this_week = sum(calc_days(r.wfh_date, r.end_date or r.wfh_date) for r in approved_week)
                
                if used_this_week + req_days > weekly_limit:
                    flagged = True
                    exceeded = (used_this_week + req_days) - weekly_limit
                    exceeds_msg_parts.append(f"{exceeded} days (weekly limit)")
                    
            if flagged and not p_req.flagged:
                p_req.flagged = True
                db.commit()
                
                if p_req.slack_pm_message_ts and p_req.slack_pm_channel_id:
                    tss = p_req.slack_pm_message_ts.split(",")
                    chs = p_req.slack_pm_channel_id.split(",")
                    
                    escalates_to_admin = project_scope.escalates_to_admin(db, employee.id)
                    dummy_leave = SimpleNamespace(start_date=p_req.wfh_date, end_date=end_date)
                    pm_targets = ([] if escalates_to_admin else _get_pm_notification_targets(db, employee, dummy_leave))
                    if escalates_to_admin or not pm_targets:
                        targets = _get_admin_notification_targets(db)
                    else:
                        targets = pm_targets
                        
                    t = targets[0] if targets else {}
                    
                    exceeds_msg = "by " + " and ".join(exceeds_msg_parts)
                    
                    balances_text = get_wfh_balances_text(db, employee)
                    release_connection(db)
                    for ts, ch in zip(tss, chs):
                        try_update_pm_wfh_request_message(
                            ts=ts,
                            channel_id=ch,
                            pm_name=getattr(t.get("pm_employee"), "name", "PM"),
                            employee_name=employee.name,
                            employee_email=employee.email,
                            employee_designation=employee.designation,
                            start_date=p_req.wfh_date.isoformat(),
                            end_date=end_date.isoformat(),
                            duration_days=req_days,
                            reason=p_req.reason,
                            impacted_projects=t.get("impacted_projects", []),
                            wfh_id=p_req.id,
                            exceeds_limit=True,
                            wfh_balances_text=balances_text,
                            exceeds_limit_text=f"{exceeds_msg} (Approval requires a mandatory remark)."
                        )
    except Exception as e:
        import traceback
        print(f"Error in background pending WFH revalidation: {e}")
        traceback.print_exc()

def trigger_wfh_revalidation(employee_id: int):
    import threading


    from app.db.database import SessionLocal
    def worker():
        db = SessionLocal()
        try:
            _revalidate_pending_wfh_background(employee_id, db)
        finally:
            db.close()
    
    t = threading.Thread(target=worker)
    t.daemon = True
    t.start()
