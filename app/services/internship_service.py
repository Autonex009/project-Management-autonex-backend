"""Internship end dates, decisions and reminders.

Every write to `internships` and `internship_decisions` goes through here, together with
`employees.internship_end_date`, so the three cannot drift apart. Nothing in this module
commits except the daily job; callers own the transaction.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Optional

from fastapi import HTTPException
from sqlalchemy import and_, case, exists, func, or_
from sqlalchemy.orm import Session

from app.models.allocation import Allocation
from app.models.company_settings import CompanySetting
from app.models.employee import Employee
from app.models.internship import Internship, InternshipDecision
from app.models.notification import Notification
from app.models.project import DailySheet
from app.models.user import User
from app.services import audit_service
from app.services.project_scope import (
    PM_ONLY_SUBJECT_DESIGNATIONS, TEAM_LEAD_TAGS, _as_int_set, _normalise,
)
from app.utils.business_time import today_ist

logger = logging.getLogger(__name__)

DUE_SOON_DAYS = 7
KIND_LABELS = {"extend": "Extend", "full_time": "Make full-time", "end": "End internship"}
FORMALITIES = {
    "extend": ("Talk with the manager", "Send extension letter", "Get it signed"),
    "full_time": ("Talk with the manager", "Send offer letter", "Get it signed"),
    "end": ("Exit talk", "Give experience letter", "Close portal access"),
}
_STEPS = ("step1_done_at", "step2_done_at", "step3_done_at")

REMINDER_KEY = "internship_reminders"
REMINDER_DEFAULTS = {
    "days": [30, 15, 7],
    "repeat": True,
    "recipients": ["hr", "manager"],
    "channels": ["portal", "email"],
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def nice_date(value: Optional[date]) -> str:
    return f"{value.day} {value.strftime('%b %Y')}" if value else "not set"


def days_words(days: int) -> str:
    if days == 0:
        return "ends today"
    if days < 0:
        return f"ended {-days} day{'s' if days != -1 else ''} ago"
    return f"ends in {days} day{'s' if days != 1 else ''}"


# ── Reading ──────────────────────────────────────────────────────────────────
def active_intern():
    """Condition for people the Internships page covers."""
    return and_(
        func.lower(Employee.employee_type).in_(("intern", "trainee")),
        func.lower(func.coalesce(Employee.status, "active")).notin_(("archived", "inactive")),
    )


def _all_steps_done():
    return and_(*(getattr(InternshipDecision, step).isnot(None) for step in _STEPS))


def _leaving_internship():
    """An open full-time or exit decision with nothing left to do but wait for its date."""
    return and_(
        InternshipDecision.id.isnot(None),
        InternshipDecision.kind.in_(("full_time", "end")),
        _all_steps_done(),
    )


def state_column(today: date):
    """due, due_soon, on_track or no_date. Worked out from the dates, never stored."""
    end = Employee.internship_end_date
    return case(
        (_leaving_internship(), "on_track"),
        (end.is_(None), "no_date"),
        (end < today, "due"),
        (end <= today + timedelta(days=DUE_SOON_DAYS), "due_soon"),
        else_="on_track",
    )


def was_extended():
    past = InternshipDecision.__table__.alias("past_extension")
    return exists().where(
        past.c.internship_id == Internship.id, past.c.kind == "extend", past.c.status == "done"
    ).correlate(Internship)


def with_open_decision(query):
    return query.outerjoin(Internship, Internship.employee_id == Employee.id).outerjoin(
        InternshipDecision,
        and_(InternshipDecision.internship_id == Internship.id, InternshipDecision.status == "open"),
    )


def steps_of(decision: InternshipDecision) -> list[bool]:
    return [getattr(decision, step) is not None for step in _STEPS]


# ── Dates ────────────────────────────────────────────────────────────────────
def get_or_create(db: Session, employee: Employee) -> Internship:
    row = (
        db.query(Internship).filter(Internship.employee_id == employee.id).with_for_update().first()
    )
    if row is None:
        row = Internship(employee_id=employee.id, end_date=employee.internship_end_date)
        db.add(row)
        db.flush()
    return row


def _last_extension(db: Session, internship_id: int) -> Optional[InternshipDecision]:
    return (
        db.query(InternshipDecision)
        .filter(
            InternshipDecision.internship_id == internship_id,
            InternshipDecision.kind == "extend",
            InternshipDecision.status == "done",
        )
        .order_by(InternshipDecision.new_date.desc(), InternshipDecision.id.desc())
        .first()
    )


def set_end_date(db: Session, employee: Employee, end_date: Optional[date]) -> None:
    """Correct the end date by hand, without a decision."""
    row = get_or_create(db, employee)
    extension = _last_extension(db, row.id)
    if extension is None:
        row.end_date = end_date
    elif end_date is not None:
        extension.new_date = end_date
    employee.internship_end_date = end_date
    db.flush()


# ── Decisions ────────────────────────────────────────────────────────────────
@dataclass
class Outcome:
    """What a saved decision did, so the caller can send letters once it has committed."""

    decision: Optional[InternshipDecision] = None
    took_effect: bool = False
    # (doc_type, values for the letter)
    letters: list[tuple[str, Optional[dict]]] = field(default_factory=list)


def _open_decision(db: Session, internship_id: int) -> Optional[InternshipDecision]:
    return (
        db.query(InternshipDecision)
        .filter(InternshipDecision.internship_id == internship_id, InternshipDecision.status == "open")
        .first()
    )


def _audit(db, actor, employee, action, details, summary, request, action_type="Updated"):
    audit_service.record(
        db, actor=actor, action=action, category="Employees", action_type=action_type,
        entity_type="employee", entity_id=employee.id, entity_name=employee.name,
        subject_employee_id=employee.id, subject_name=employee.name,
        details=audit_service.changes(*details), summary=summary, request=request,
    )


def _experience_letter(internship: Internship, employee: Employee, last_day: date) -> tuple[str, dict]:
    from app.services.document_service import _fmt_date

    # The template's own default is the day the portal record was created.
    values = {"end_date": _fmt_date(last_day)}
    start = internship.start_date or employee.date_of_joining
    if start:
        values["start_date"] = _fmt_date(start)
    return "experience_letter", values


def save_decision(
    db: Session, employee: Employee, *, kind: str, new_date: date, steps: list[bool],
    actor: User, request=None,
) -> Outcome:
    today = today_ist()
    if not db.query(Employee.id).filter(Employee.id == employee.id, active_intern()).first():
        raise HTTPException(400, f"{employee.name} is not an active intern.")
    current_end = employee.internship_end_date
    if kind == "extend" and (new_date <= today or (current_end and new_date <= current_end)):
        raise HTTPException(400, "The new date must be later than today and the old end date.")
    if kind == "full_time" and employee.date_of_joining and new_date < employee.date_of_joining:
        raise HTTPException(400, "The full-time date cannot be before the date of joining.")

    internship = get_or_create(db, employee)
    decision = _open_decision(db, internship.id)
    was = (decision.kind, decision.new_date, steps_of(decision)) if decision else (None, None, [False] * 3)
    if decision is not None and decision.kind != kind:
        decision.status = "cancelled"
        # Before the new row: only one open decision per internship is allowed.
        db.flush()
        decision = None
    if decision is None:
        decision = InternshipDecision(internship_id=internship.id, kind=kind, status="open")
        db.add(decision)
    decision.new_date = new_date
    decision.old_end_date = current_end
    decision.decided_by = actor.id
    for step, ticked in zip(_STEPS, steps):
        if not ticked:
            setattr(decision, step, None)
        elif getattr(decision, step) is None:
            setattr(decision, step, _utcnow())
    db.flush()

    done = [name for name, ticked in zip(FORMALITIES[kind], steps) if ticked]
    before = [n for n, t in zip(FORMALITIES[was[0]], was[2]) if t] if was[0] else []
    details = [
        audit_service.field_diff("Next step", KIND_LABELS.get(was[0]), KIND_LABELS[kind]),
        audit_service.field_diff("Date", was[1], new_date),
        audit_service.field_diff("Formalities done", ", ".join(before) or None, ", ".join(done) or None),
    ]
    if any(details):
        _audit(
            db, actor, employee, "internship.decided", details,
            f"{KIND_LABELS[kind]}: {employee.name}, {nice_date(new_date)}, {len(done)} of 3 formalities done",
            request,
        )

    outcome = Outcome(decision=decision)
    if kind == "end" and steps[0]:
        already = was[0] == "end" and was[2][0] and was[1] == new_date
        if not already:
            outcome.letters.append(_experience_letter(internship, employee, new_date))
    if all(steps):
        _take_effect(db, employee, decision, today, actor, request, outcome)
    return outcome


def _take_effect(db, employee, decision, today, actor, request, outcome: Outcome) -> None:
    """Carry out a decision whose formalities are all done, if its date has come."""
    from app.api import employees as employees_api  # imports this module

    if decision.kind == "extend":
        decision.old_end_date = employee.internship_end_date
        employee.internship_end_date = decision.new_date
        _audit(
            db, actor, employee, "internship.extended",
            [audit_service.field_diff("Internship end date", decision.old_end_date, decision.new_date)],
            f"Extended {employee.name}'s internship to {nice_date(decision.new_date)}", request,
        )
    elif decision.kind == "full_time":
        if decision.new_date > today:
            return
        employees_api.promote_to_fulltime(
            db, employee, actor=actor, request=request,
            converted_by=decision.decided_by,
            effective=datetime.combine(decision.new_date, time.min),
        )
        outcome.letters.append(("fulltime_offer_letter", None))
    else:
        # The last working day is still worked, so access closes once it is over.
        if decision.new_date >= today:
            return
        employee.internship_end_date = decision.new_date
        employees_api.archive_employee(db, employee, actor=actor, request=request)
    decision.status = "done"
    outcome.took_effect = True
    db.flush()


def clear_decision(db: Session, employee: Employee, *, actor: User, request=None) -> bool:
    row = db.query(Internship).filter(Internship.employee_id == employee.id).with_for_update().first()
    decision = _open_decision(db, row.id) if row else None
    if decision is None:
        return False
    decision.status = "cancelled"
    _audit(
        db, actor, employee, "internship.decision_cleared",
        [audit_service.field_diff("Next step", KIND_LABELS[decision.kind], "Not decided")],
        f"Cleared the internship decision for {employee.name}", request,
    )
    db.flush()
    return True


# ── Reminder settings ────────────────────────────────────────────────────────
def reminder_settings(db: Session) -> dict:
    raw = db.query(CompanySetting.value).filter(CompanySetting.key == REMINDER_KEY).scalar()
    try:
        saved = json.loads(raw) if raw else {}
    except ValueError:
        logger.error("Setting %s is not valid JSON; using the defaults", REMINDER_KEY)
        saved = {}
    return {key: saved.get(key, default) for key, default in REMINDER_DEFAULTS.items()}


def save_reminder_settings(db: Session, values: dict, *, actor: User, request=None) -> None:
    row = db.query(CompanySetting).filter(CompanySetting.key == REMINDER_KEY).first()
    before = reminder_settings(db)
    if row is None:
        row = CompanySetting(key=REMINDER_KEY)
        db.add(row)
    row.value = json.dumps(values)
    row.updated_by = actor.id
    db.flush()

    def words(value):
        return ", ".join(map(str, value)) if isinstance(value, list) else ("on" if value else "off")

    labels = {
        "days": "Days before", "repeat": "Every Monday after the end date",
        "recipients": "Who gets it", "channels": "How",
    }
    audit_service.record(
        db, actor=actor, action="internship.reminders_updated", category="Settings",
        action_type="Updated", entity_type="company_setting", entity_id=row.id,
        entity_name="Internship reminders",
        details=audit_service.changes(
            *(audit_service.field_diff(labels[k], words(before[k]), words(values[k])) for k in labels)
        ),
        summary="Updated the internship reminders", request=request,
    )


# ── Daily job ────────────────────────────────────────────────────────────────
def reminder_due(
    end: date, today: date, last: Optional[date], days: Iterable[int], repeat: bool
) -> bool:
    """Whether an internship should be in today's reminder.

    Compares with the last reminder instead of looking for an exact day, so a day on which
    the server was down is made up for on the next run.
    """
    left = (end - today).days
    if left >= 0:
        passed = [d for d in days if d >= left]
        return bool(passed) and (last is None or last < end - timedelta(days=min(passed)))
    monday = today - timedelta(days=today.weekday())
    return repeat and monday > end and (last is None or last < monday)


def _managers_and_leads(db: Session, intern_ids: list[int]) -> tuple[dict, dict]:
    """employee id -> ids of the managers, and of the leads, of the projects they are on now."""
    managers: dict[int, set[int]] = {i: set() for i in intern_ids}
    leads: dict[int, set[int]] = {i: set() for i in intern_ids}
    on = (
        db.query(Allocation.employee_id, Allocation.sub_project_id)
        .filter(Allocation.employee_id.in_(intern_ids), Allocation.is_active == True)  # noqa: E712
        .all()
    )
    project_ids = {p for _, p in on if p}
    if not project_ids:
        return managers, leads
    assigned = {
        pid: _as_int_set(ids)
        for pid, ids in db.query(DailySheet.id, DailySheet.assigned_employee_ids).filter(
            DailySheet.id.in_(project_ids)
        )
    }
    lead_designation = {
        r[0] for r in db.query(Employee.id).filter(
            func.lower(func.trim(Employee.designation)).in_(PM_ONLY_SUBJECT_DESIGNATIONS)
        )
    }
    project_leads: dict[int, set[int]] = {}
    for pid, eid, tags in db.query(
        Allocation.sub_project_id, Allocation.employee_id, Allocation.role_tags
    ).filter(Allocation.sub_project_id.in_(project_ids), Allocation.is_active == True):  # noqa: E712
        tagged = any(_normalise(tag) in TEAM_LEAD_TAGS for tag in (tags or []))
        if eid and (tagged or (not tags and eid in lead_designation)):
            project_leads.setdefault(pid, set()).add(eid)
    for eid, pid in on:
        slot = assigned.get(pid, set())
        managers[eid] |= slot - lead_designation - {eid}
        leads[eid] |= (project_leads.get(pid, set()) | (slot & lead_designation)) - {eid}
    return managers, leads


@dataclass
class Reminder:
    user_id: int
    name: str
    email: str
    role: str
    slack_user_id: Optional[str]
    # (intern's name, end date, days left), soonest first
    interns: list[tuple[str, date, int]]
    own: bool = False

    @property
    def title(self) -> str:
        if self.own:
            return "Your internship is ending"
        if len(self.interns) == 1:
            return "An internship needs a decision"
        return f"{len(self.interns)} internships need a decision"

    @property
    def text(self) -> str:
        if self.own:
            _, end, left = self.interns[0]
            return f"Your internship {days_words(left)}, on {nice_date(end)}. HR will tell you the next step."
        if len(self.interns) == 1:
            name, _, left = self.interns[0]
            return f"{name}'s internship {days_words(left)}. Decide the next step."
        shown = ", ".join(f"{name} ({days_words(left)})" for name, _, left in self.interns[:5])
        more = len(self.interns) - 5
        return f"{shown}{f' and {more} more' if more > 0 else ''}. Decide the next step."


def collect_reminders(db: Session, today: date, settings: dict) -> list[Reminder]:
    """Today's reminders, one per person, and mark those interns as reminded."""
    if not settings["days"] and not settings["repeat"]:
        return []
    latest = today + timedelta(days=max(settings["days"], default=0))
    rows = (
        with_open_decision(db.query(Employee, Internship))
        .filter(
            active_intern(),
            Employee.internship_end_date <= latest,
            or_(InternshipDecision.id.is_(None), ~_leaving_internship()),
        )
        .order_by(Employee.internship_end_date, Employee.name)
        .all()
    )
    due = [
        (emp, row) for emp, row in rows
        if reminder_due(
            emp.internship_end_date, today, row.last_reminded_on if row else None,
            settings["days"], settings["repeat"],
        )
    ]
    if not due:
        return []

    recipients = set(settings["recipients"])
    ids = [emp.id for emp, _ in due]
    managers, leads = ({}, {})
    if recipients & {"manager", "lead"}:
        managers, leads = _managers_and_leads(db, ids)

    # employee id of the recipient -> interns they should hear about
    wanted: dict[int, set[int]] = {}
    for eid in ids:
        for group, people in (("manager", managers), ("lead", leads)):
            if group in recipients:
                for person in people.get(eid, ()):
                    wanted.setdefault(person, set()).add(eid)

    conditions = []
    if "hr" in recipients:
        conditions.append(User.role == "hr")
    linked = set(wanted) | (set(ids) if "intern" in recipients else set())
    if linked:
        conditions.append(User.employee_id.in_(linked))
    users = (
        db.query(User, Employee.slack_user_id)
        .outerjoin(Employee, Employee.id == User.employee_id)
        .filter(User.is_active == True, or_(*conditions))  # noqa: E712
        .order_by(User.id)
        .all()
        if conditions else []
    )

    facts = [
        (emp.id, (emp.name, emp.internship_end_date, (emp.internship_end_date - today).days))
        for emp, _ in due
    ]
    result = []
    for user, slack_id in users:
        def message(interns, own=False):
            return Reminder(user.id, user.name or user.email, user.email, user.role, slack_id, interns, own)

        everything = "hr" in recipients and user.role == "hr"
        mine = [f for eid, f in facts if everything or eid in wanted.get(user.employee_id, ())]
        if mine:
            result.append(message(mine))
        if "intern" in recipients:
            result += [message([f], own=True) for eid, f in facts if eid == user.employee_id and f[2] >= 0]

    if result:
        for emp, row in due:
            (row or get_or_create(db, emp)).last_reminded_on = today
        if "portal" in settings["channels"]:
            db.add_all(
                Notification(user_id=r.user_id, title=r.title, message=r.text, type="internship_ending")
                for r in result
            )
    return result


def apply_due_decisions(db: Session, today: date) -> list[tuple[Employee, Outcome]]:
    """Convert or close the people whose decided date has come. Commits one at a time, so a
    failure stops only that person."""
    ready = (
        db.query(InternshipDecision.id, Internship.employee_id)
        .join(Internship, Internship.id == InternshipDecision.internship_id)
        .filter(
            InternshipDecision.status == "open",
            _all_steps_done(),
            or_(
                and_(InternshipDecision.kind == "full_time", InternshipDecision.new_date <= today),
                and_(InternshipDecision.kind == "end", InternshipDecision.new_date < today),
            ),
        )
        .all()
    )
    applied = []
    for decision_id, employee_id in ready:
        try:
            employee = db.query(Employee).filter(Employee.id == employee_id, active_intern()).first()
            decision = (
                db.query(InternshipDecision)
                .filter(InternshipDecision.id == decision_id, InternshipDecision.status == "open")
                .with_for_update().first()
            )
            if employee is None or decision is None:
                continue
            outcome = Outcome(decision=decision)
            _take_effect(db, employee, decision, today, None, None, outcome)
            db.commit()
            applied.append((employee, outcome))
        except Exception:
            db.rollback()
            logger.exception("Internship decision %s could not take effect", decision_id)
    return applied


def close_stale_decisions(db: Session) -> None:
    """Close decisions about people who were converted or archived some other way."""
    rows = (
        db.query(InternshipDecision, Employee)
        .join(Internship, Internship.id == InternshipDecision.internship_id)
        .join(Employee, Employee.id == Internship.employee_id)
        .filter(InternshipDecision.status == "open", ~active_intern())
        .all()
    )
    for decision, employee in rows:
        archived = _normalise(employee.status) == "archived"
        happened = archived if decision.kind == "end" else (decision.kind == "full_time" and not archived)
        decision.status = "done" if happened else "cancelled"
    db.commit()
