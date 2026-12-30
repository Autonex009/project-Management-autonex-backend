"""Internships page: who is ending when, what HR decided, and the reminder settings.

Admin and HR decide. Managers and leads see the interns they manage and change nothing.
"""
from datetime import date
from typing import Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.employees import _generate_letter, _notify_promoted_to_fulltime
from app.db.database import get_db
from app.models.employee import Employee
from app.models.internship import Internship, InternshipDecision
from app.models.user import User
from app.services import internship_service as svc
from app.services.auth_service import require_role
from app.services.project_scope import get_manageable_employee_ids
from app.services.view_cache import cached_get
from app.utils.after_response import after_response
from app.utils.business_time import today_ist
from app.utils.excel_export import build_excel_response

router = APIRouter(prefix="/api/internships", tags=["Internships"])

can_view = require_role("admin", "pm")
can_decide = require_role("admin", "hr")

State = Literal["due", "due_soon", "on_track", "no_date"]
STATE_LABELS = {"due": "Send extension", "due_soon": "Due soon", "on_track": "On track", "no_date": "No end date"}


def _interns(db: Session, user: User, *columns):
    query = svc.with_open_decision(db.query(*columns).select_from(Employee)).filter(svc.active_intern())
    ids = get_manageable_employee_ids(db, user, exclude_self=True)
    return query if ids is None else query.filter(Employee.id.in_(ids))


def _rows(db, user, state, search, designation, order, *extra):
    current = svc.state_column(today_ist())
    query = _interns(
        db, user,
        Employee.id, Employee.name, Employee.email, Employee.avatar_url, Employee.designation,
        Employee.status, Employee.date_of_joining, Employee.internship_end_date,
        Internship.start_date, Internship.end_date.label("first_end_date"), Internship.note,
        svc.was_extended().label("extended"), current.label("state"), InternshipDecision, *extra,
    )
    if state:
        query = query.filter(current == state)
    if designation:
        query = query.filter(Employee.designation == designation)
    # Word by word: the page shows first and last name, the stored name can have more between them.
    for word in (search or "").split():
        text = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.filter(or_(
            *(col.ilike(f"%{text}%", escape="\\") for col in (Employee.name, Employee.email, Employee.designation))
        ))
    end = Employee.internship_end_date
    # Missing dates stay last in both directions.
    return query.order_by(end.is_(None), end.desc() if order == "desc" else end.asc(), Employee.name, Employee.id)


def _as_dict(row) -> dict:
    decision = row.InternshipDecision
    return {
        "employee_id": row.id,
        "name": row.name,
        "email": row.email,
        "avatar_url": row.avatar_url,
        "designation": row.designation,
        "status": row.status,
        "start_date": row.start_date or row.date_of_joining,
        # Without an extension the date in force is also the original one.
        "first_end_date": row.first_end_date if row.extended else row.internship_end_date,
        "end_date": row.internship_end_date,
        "extended": row.extended,
        "note": row.note,
        "state": row.state,
        "decision": decision and {
            "kind": decision.kind,
            "date": decision.new_date,
            "steps": svc.steps_of(decision),
        },
    }


@cached_get(router, "", shared=True)
def list_internships(
    state: Optional[State] = None,
    search: Optional[str] = Query(None, max_length=100),
    designation: Optional[str] = Query(None, max_length=100),
    order: Literal["asc", "desc"] = "asc",
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(can_view),
):
    query = _rows(db, current_user, state, search, designation, order, func.count().over().label("total"))
    rows = query.offset((page - 1) * page_size).limit(page_size).all()
    if rows:
        total = rows[0].total
    else:
        total = query.order_by(None).count() if page > 1 else 0
    return {"items": [_as_dict(r) for r in rows], "total": total, "page": page, "page_size": page_size}


@cached_get(router, "/summary", shared=True)
def internship_summary(
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(can_view),
):
    """Counts for the tabs and cards. Not affected by search or filters."""
    today = today_ist()
    rows = _interns(
        db, current_user,
        Employee.designation, Employee.internship_end_date.label("end"),
        svc.state_column(today).label("state"), svc.was_extended().label("extended"),
        InternshipDecision.id.isnot(None).label("decided"),
    ).all()
    counts = {"due": 0, "due_soon": 0, "on_track": 0, "no_date": 0}
    overdue = {"over_30": 0, "up_to_30": 0}
    ahead = {"8_15": 0, "16_30": 0, "31_60": 0, "over_60": 0}
    for row in rows:
        counts[row.state] += 1
        left = (row.end - today).days if row.end else None
        if row.state == "due":
            overdue["over_30" if left < -30 else "up_to_30"] += 1
        elif row.state == "on_track" and left is not None and left > svc.DUE_SOON_DAYS:
            ahead["8_15" if left <= 15 else "16_30" if left <= 30 else "31_60" if left <= 60 else "over_60"] += 1
    return {
        "total": len(rows),
        **counts,
        "overdue": overdue,
        "ahead": ahead,
        "next_end_date": min((r.end for r in rows if r.state == "due_soon"), default=None),
        "extended": sum(1 for r in rows if r.extended),
        "designations": sorted({r.designation for r in rows if r.designation}),
    }


@router.get("/export")
def export_internships(
    state: Optional[State] = None,
    search: Optional[str] = Query(None, max_length=100),
    designation: Optional[str] = Query(None, max_length=100),
    order: Literal["asc", "desc"] = "asc",
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(can_view),
):
    today = today_ist()
    lines = []
    for row in map(_as_dict, _rows(db, current_user, state, search, designation, order).all()):
        end, decision = row["end_date"], row["decision"]
        lines.append([
            row["name"], row["email"], row["designation"], row["start_date"], row["first_end_date"],
            end if row["extended"] else None, end, (end - today).days if end else None,
            STATE_LABELS[row["state"]],
            svc.KIND_LABELS[decision["kind"]] if decision else "Not decided",
            f"{sum(decision['steps'])} of 3" if decision else None,
            row["note"],
        ])
    dates = {column: "DD MMM YYYY" for column in (4, 5, 6, 7)}
    return build_excel_response(
        "Internships",
        ["Employee", "Email", "Designation", "Start date", "End date", "Extended to", "Ends on",
         "Days left", "Reminder", "Next step", "Formalities done", "Note"],
        lines, f"internships_{today.isoformat()}.xlsx", number_formats=dates,
    )


# ── Reminder settings ────────────────────────────────────────────────────────
class ReminderSettings(BaseModel):
    days: list[Literal[60, 30, 15, 7, 1]] = Field(min_length=1)
    repeat: bool
    recipients: list[Literal["hr", "manager", "lead", "intern"]] = Field(min_length=1)
    channels: list[Literal["portal", "email", "slack"]] = Field(min_length=1)

    @field_validator("days")
    @classmethod
    def _tidy_days(cls, value):
        return sorted(set(value), reverse=True)

    @field_validator("recipients", "channels")
    @classmethod
    def _no_repeats(cls, value):
        return list(dict.fromkeys(value))


@router.get("/reminders", response_model=ReminderSettings)
def get_reminders(
    db: Session = Depends(get_db, scope="function"), current_user: User = Depends(can_decide)
):
    return svc.reminder_settings(db)


@router.put("/reminders", response_model=ReminderSettings)
def put_reminders(
    payload: ReminderSettings,
    http_request: Request,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(can_decide),
):
    svc.save_reminder_settings(db, payload.model_dump(), actor=current_user, request=http_request)
    db.commit()
    return payload


# ── Decisions ────────────────────────────────────────────────────────────────
class DecisionBody(BaseModel):
    kind: Literal["extend", "full_time", "end"]
    date: date
    steps: list[bool] = Field(min_length=3, max_length=3)


def _employee_or_404(db: Session, employee_id: int) -> Employee:
    employee = db.query(Employee).filter(Employee.id == employee_id).first()
    if employee is None:
        raise HTTPException(404, "Employee not found")
    return employee


@router.put("/{employee_id}/decision")
def put_decision(
    employee_id: int,
    payload: DecisionBody,
    http_request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(can_decide),
):
    employee = _employee_or_404(db, employee_id)
    try:
        outcome = svc.save_decision(
            db, employee, kind=payload.kind, new_date=payload.date, steps=payload.steps,
            actor=current_user, request=http_request,
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Someone else just changed this internship. Reload the page and try again.")
    for doc_type, values in outcome.letters:
        after_response(background_tasks, _generate_letter, employee.id, doc_type, current_user.id, values)
    if outcome.took_effect and payload.kind == "full_time":
        after_response(
            background_tasks, _notify_promoted_to_fulltime, employee.id, employee.name, employee.designation
        )
    return {
        "status": outcome.decision.status,
        "end_date": employee.internship_end_date,
        "letters": [doc_type for doc_type, _ in outcome.letters],
    }


@router.delete("/{employee_id}/decision")
def delete_decision(
    employee_id: int,
    http_request: Request,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(can_decide),
):
    employee = _employee_or_404(db, employee_id)
    if not svc.clear_decision(db, employee, actor=current_user, request=http_request):
        raise HTTPException(404, "There is no open decision for this internship.")
    db.commit()
    return {"status": "cancelled"}
