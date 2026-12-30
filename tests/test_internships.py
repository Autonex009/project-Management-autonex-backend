"""Internships: decisions, the daily job, reminders, access and the spreadsheet import."""
import io
from datetime import date, datetime, timedelta

import openpyxl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import employees, internships
from app.db.database import Base, get_db
from app.models.allocation import Allocation
from app.models.audit_log import AuditLog
from app.models.employee import Employee
from app.models.internship import Internship, InternshipDecision
from app.models.notification import Notification
from app.models.project import DailySheet
from app.models.user import User
from app.services import internship_service as svc, scheduler_service
from app.services.auth_service import get_current_user
from app.utils.business_time import today_ist
from scripts.import_internships import import_rows, parse_date

TODAY = today_ist()
ALL = [True, True, True]
NONE = [False, False, False]


def day(n):
    return TODAY + timedelta(days=n)


# id: (name, days until the end date, type, status)
INTERNS = {
    1: ("Overdue Long", -40, "Intern", "active"),
    2: ("Overdue Short", -3, "Intern", "active"),
    3: ("Ends Today", 0, "Intern", "active"),
    4: ("Ends In Seven", 7, "Trainee", "active"),
    5: ("Ends In Eight", 8, "Intern", "active"),
    6: ("Ends In Ninety", 90, "Intern", "active"),
    7: ("No Date", None, "Intern", "active"),
    8: ("Left Already", -5, "Intern", "archived"),
    9: ("Full Timer", 5, "Full-time", "active"),
}
MANAGER, LEAD = 20, 21


@pytest.fixture
def world(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    db = Session()
    for i, (name, left, kind, status) in INTERNS.items():
        email = f"p{i}@example.com"
        db.add(Employee(
            id=i, name=name, email=email, designation="Developer" if i == 1 else "Annotator", employee_type=kind,
            status=status, internship_end_date=None if left is None else day(left),
        ))
        db.add(User(id=i, name=name, email=email, password_hash="x", role="employee", employee_id=i, is_active=True))
    for i, name, title, role in ((MANAGER, "Mona Manager", "Program Manager", "pm"), (LEAD, "Lee Lead", "Team Lead", "team_lead")):
        db.add(Employee(id=i, name=name, email=f"p{i}@example.com", designation=title, employee_type="Full-time", status="active"))
        db.add(User(id=i, name=name, email=f"p{i}@example.com", password_hash="x", role=role, employee_id=i, is_active=True))
    db.add(User(id=99, name="Hana HR", email="hr@example.com", password_hash="x", role="hr", is_active=True))
    db.add(DailySheet(
        id=1, name="Walden", client="C", project_type="Annotation", total_tasks=1, estimated_time_per_task=1,
        start_date=day(-60), project_status="active", assigned_employee_ids=[MANAGER],
    ))
    db.flush()
    db.add(Allocation(employee_id=LEAD, sub_project_id=1, is_active=True, role_tags=["Team Lead"]))
    for i in (2, 5):
        db.add(Allocation(employee_id=i, sub_project_id=1, is_active=True, role_tags=["Annotator"]))
    db.commit()

    sent = []
    note = lambda kind: lambda *a, **k: sent.append((kind, a or k))  # noqa: E731
    for module in (employees, internships):
        monkeypatch.setattr(module, "_generate_letter", note("letter"))
        monkeypatch.setattr(module, "_notify_promoted_to_fulltime", note("promoted"))
    monkeypatch.setattr("app.services.email_service._send", note("email"))
    monkeypatch.setattr("app.services.slack_service._slack_request", lambda path, payload=None, **k: (
        sent.append(("slack", payload)) or {"ok": True, "channel": {"id": "D1"}, "user": {"id": "U1"}}
    ))
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr(scheduler_service, "SessionLocal", Session)

    who = {"user": User(id=99, name="Hana HR", email="hr@example.com", role="hr")}

    def session():
        with Session() as s:
            yield s

    app = FastAPI()
    app.include_router(employees.router)
    app.include_router(internships.router)
    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_current_user] = lambda: who["user"]

    class World:
        pass

    w = World()
    w.api, w.db, w.sent = TestClient(app), db, sent

    def act_as(role, employee_id=None):
        who["user"] = User(id=employee_id or 99, name=role, email=f"{role}@example.com", role=role, employee_id=employee_id)

    def decide(i, kind, n, steps, code=200):
        res = w.api.put(f"/api/internships/{i}/decision", json={"kind": kind, "date": day(n).isoformat(), "steps": steps})
        assert res.status_code == code, res.text
        db.expire_all()
        return res.json()

    def run_job():
        scheduler_service._check_internship_endings()
        db.expire_all()

    w.act_as, w.decide, w.run_job = act_as, decide, run_job
    w.person = lambda i: db.get(Employee, i)
    w.decisions = lambda i: (
        db.query(InternshipDecision).join(Internship, Internship.id == InternshipDecision.internship_id)
        .filter(Internship.employee_id == i).order_by(InternshipDecision.id).all()
    )
    w.list = lambda **p: w.api.get("/api/internships", params=p).json()
    yield w
    db.close()


def names(result):
    return [r["name"] for r in result["items"]]


# ── Page ─────────────────────────────────────────────────────────────────────
def test_lists_active_interns_by_end_date_with_missing_dates_last(world):
    result = world.list()
    assert names(result) == [v[0] for k, v in INTERNS.items() if k <= 7]
    assert [r["state"] for r in result["items"]] == ["due", "due", "due_soon", "due_soon", "on_track", "on_track", "no_date"]
    assert result["total"] == 7
    assert names(world.list(order="desc"))[-1] == "No Date"


def test_filters_search_and_pages(world):
    assert names(world.list(state="due")) == ["Overdue Long", "Overdue Short"]
    assert names(world.list(designation="Developer")) == ["Overdue Long"]
    assert names(world.list(search="SEVEN")) == ["Ends In Seven"]
    assert names(world.list(search="Ends Seven")) == ["Ends In Seven"]  # first and last name
    assert world.list(search="%")["total"] == 0
    second = world.list(page=2, page_size=5)
    assert (len(second["items"]), second["total"]) == (2, 7)
    beyond = world.list(page=9, page_size=5)
    assert (beyond["items"], beyond["total"]) == ([], 7)


def test_summary_counts_match_the_list(world):
    s = world.api.get("/api/internships/summary").json()
    assert (s["total"], s["due"], s["due_soon"], s["on_track"], s["no_date"]) == (7, 2, 2, 2, 1)
    assert s["overdue"] == {"over_30": 1, "up_to_30": 1}
    assert s["ahead"] == {"8_15": 1, "16_30": 0, "31_60": 0, "over_60": 1}
    assert s["next_end_date"] == TODAY.isoformat()
    assert s["designations"] == ["Annotator", "Developer"]


def test_export_has_the_same_people(world):
    res = world.api.get("/api/internships/export", params={"state": "due"})
    rows = list(openpyxl.load_workbook(io.BytesIO(res.content)).active.values)
    assert [r[0] for r in rows] == ["Employee", "Overdue Long", "Overdue Short"]
    assert rows[1][7] == -40


# ── Access ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("role,person", [("pm", MANAGER), ("team_lead", LEAD)])
def test_managers_see_their_own_interns_and_change_nothing(world, role, person):
    world.act_as(role, person)
    assert names(world.list()) == ["Overdue Short", "Ends In Eight"]
    assert world.api.get("/api/internships/summary").json()["total"] == 2
    world.decide(2, "extend", 30, NONE, code=403)
    assert world.api.delete("/api/internships/2/decision").status_code == 403
    assert world.api.get("/api/internships/reminders").status_code == 403
    assert world.api.put("/api/employees/2", json={"internship_end_date": day(9).isoformat()}).status_code == 403
    # An unchanged date may be sent back with other edits.
    assert world.api.put("/api/employees/2", json={"internship_end_date": day(-3).isoformat(), "phone": "1"}).status_code == 200


def test_employees_have_no_access(world):
    world.act_as("employee", 2)
    assert world.api.get("/api/internships").status_code == 403


# ── Decisions ────────────────────────────────────────────────────────────────
def test_extension_changes_the_date_only_when_all_formalities_are_done(world):
    world.decide(1, "extend", 60, [True, False, False])
    assert world.person(1).internship_end_date == day(-40)
    row = world.list(state="due")["items"][0]
    assert row["decision"] == {"kind": "extend", "date": day(60).isoformat(), "steps": [True, False, False]}
    first_tick = world.decisions(1)[0].step1_done_at

    assert world.decide(1, "extend", 60, ALL)["status"] == "done"
    assert world.person(1).internship_end_date == day(60)
    [d] = world.decisions(1)
    assert (d.old_end_date, d.new_date, d.decided_by, d.step1_done_at) == (day(-40), day(60), 99, first_tick)
    row = next(r for r in world.list()["items"] if r["employee_id"] == 1)
    assert (row["first_end_date"], row["end_date"], row["extended"], row["decision"]) == (day(-40).isoformat(), day(60).isoformat(), True, None)
    assert world.db.query(AuditLog).filter(AuditLog.action == "internship.extended").count() == 1


def test_can_be_extended_again(world):
    world.decide(1, "extend", 10, ALL)
    world.decide(1, "extend", 40, ALL)
    assert [d.old_end_date for d in world.decisions(1)] == [day(-40), day(10)]
    assert world.api.get("/api/internships/summary").json()["extended"] == 1


@pytest.mark.parametrize("person,n", [(1, 0), (6, 90), (6, 30)])
def test_extension_must_be_after_today_and_the_old_end(world, person, n):
    world.decide(person, "extend", n, NONE, code=400)
    assert world.decisions(person) == []


def test_changing_your_mind_keeps_one_open_decision(world):
    world.decide(2, "extend", 30, [True, False, False])
    world.decide(2, "end", 5, NONE)
    assert [(d.kind, d.status) for d in world.decisions(2)] == [("extend", "cancelled"), ("end", "open")]
    assert world.api.delete("/api/internships/2/decision").status_code == 200
    assert world.api.delete("/api/internships/2/decision").status_code == 404
    assert world.list(search="overdue short")["items"][0]["decision"] is None


def test_database_allows_only_one_open_decision(world):
    world.decide(2, "extend", 30, NONE)
    row = world.db.query(Internship).filter_by(employee_id=2).one()
    world.db.add(InternshipDecision(internship_id=row.id, kind="end", new_date=TODAY))
    with pytest.raises(IntegrityError):
        world.db.commit()
    world.db.rollback()


def test_full_time_waits_for_its_date(world):
    world.decide(1, "full_time", 3, ALL)
    assert world.person(1).employee_type == "Intern"
    assert world.list(search="overdue long")["items"][0]["state"] == "on_track"
    world.run_job()
    assert world.person(1).employee_type == "Intern"

    world.decide(1, "full_time", 0, ALL)
    person = world.person(1)
    assert (person.employee_type, person.converted_to_fulltime_at.date(), person.converted_by) == ("Full-time", TODAY, 99)
    assert ("letter", (1, "fulltime_offer_letter", 99, None)) in world.sent
    assert "Overdue Long" not in names(world.list())


def test_job_converts_on_the_day_for_the_person_who_decided(world):
    world.decide(1, "full_time", 1, ALL)
    d = world.decisions(1)[0]
    d.new_date = TODAY
    world.db.commit()
    world.run_job()
    assert (world.person(1).employee_type, world.person(1).converted_by) == ("Full-time", 99)
    assert world.decisions(1)[0].status == "done"
    assert [s for s in world.sent if s[0] in ("letter", "promoted")] == [
        ("letter", (1, "fulltime_offer_letter", 99, None)), ("promoted", (1, "Overdue Long", "Developer")),
    ]


def test_access_stays_open_through_the_last_working_day(world):
    world.decide(2, "end", 0, ALL)
    world.run_job()
    assert world.person(2).status == "active"
    d = world.decisions(2)[0]
    d.new_date = day(-1)
    world.db.commit()
    world.run_job()
    person = world.person(2)
    assert (person.status, person.internship_end_date) == ("archived", day(-1))
    assert world.db.get(User, 2).is_active is False
    assert world.db.query(Allocation).filter_by(employee_id=2, is_active=True).count() == 0


def test_experience_letter_is_made_once_after_the_exit_talk(world):
    letters = lambda: [s[1] for s in world.sent if s[0] == "letter"]  # noqa: E731
    world.decide(2, "end", 5, NONE)
    assert letters() == []
    world.decide(2, "end", 5, [True, False, False])
    world.decide(2, "end", 5, [True, True, False])
    assert [(l[0], l[1]) for l in letters()] == [(2, "experience_letter")]
    world.decide(2, "end", 6, [True, True, False])
    assert len(letters()) == 2


def test_someone_who_is_not_an_intern_cannot_be_decided_on(world):
    world.decide(9, "extend", 30, NONE, code=400)
    world.decide(8, "extend", 30, NONE, code=400)
    world.decide(500, "extend", 30, NONE, code=404)


def test_decisions_about_people_converted_elsewhere_are_closed(world):
    world.decide(1, "full_time", 20, NONE)
    world.decide(2, "extend", 20, NONE)
    assert world.api.post("/api/employees/1/convert-to-fulltime", json={}).status_code == 200
    assert world.api.delete("/api/employees/2").status_code == 200
    world.run_job()
    assert (world.decisions(1)[0].status, world.decisions(2)[0].status) == ("done", "cancelled")


# ── Editing the date by hand ─────────────────────────────────────────────────
def test_editing_the_employee_keeps_the_internship_in_step(world):
    put = lambda i, d: world.api.put(f"/api/employees/{i}", json={"internship_end_date": d and d.isoformat()})  # noqa: E731
    res = put(7, day(20))
    assert res.status_code == 200 and res.json()["internship_end_date"] == day(20).isoformat()
    assert world.db.query(Internship).filter_by(employee_id=7).one().end_date == day(20)

    world.decide(1, "extend", 30, ALL)
    put(1, day(45))
    assert world.decisions(1)[0].new_date == day(45)
    row = world.db.query(Internship).filter_by(employee_id=1).one()
    world.db.refresh(row)
    assert row.end_date == day(-40)
    assert put(7, None).json()["internship_end_date"] is None


# ── Reminders ────────────────────────────────────────────────────────────────
MON = date(2027, 1, 4)


@pytest.mark.parametrize("end,today,last,expected", [
    (date(2027, 2, 3), MON, None, True),                      # exactly 30 days
    (date(2027, 2, 4), MON, None, False),                     # 31 days
    (date(2027, 2, 3), date(2027, 1, 5), MON, False),         # sent yesterday
    (date(2027, 2, 3), date(2027, 1, 6), None, True),         # the 30-day run was missed
    (date(2027, 2, 3), date(2027, 1, 19), MON, True),         # 15 days
    (date(2027, 1, 6), date(2027, 1, 6), date(2026, 12, 30), False),  # ends today, 7-day one was sent
    (date(2027, 1, 6), date(2027, 1, 8), date(2026, 12, 30), False),  # over, Monday not here yet
    (date(2027, 1, 6), date(2027, 1, 11), date(2026, 12, 30), True),  # first Monday after
    (date(2027, 1, 6), date(2027, 1, 12), date(2027, 1, 11), False),
    (date(2027, 1, 6), date(2027, 1, 18), date(2027, 1, 11), True),
])
def test_when_a_reminder_is_due(end, today, last, expected):
    assert svc.reminder_due(end, today, last, [30, 15, 7], True) is expected


def test_no_mondays_when_repeat_is_off():
    assert not svc.reminder_due(date(2027, 1, 6), date(2027, 1, 11), None, [7], False)


def test_each_person_gets_one_summary_and_only_once_a_day(world):
    world.db.get(Employee, 1).internship_end_date = day(-40)
    world.run_job()
    notes = {n.user_id: n for n in world.db.query(Notification)}
    assert set(notes) == {99, MANAGER}
    assert "Overdue Long" in notes[99].message and "Ends In Ninety" not in notes[99].message
    # The manager hears about interns 2 and 5 only (2 waits for a Monday when it just ended).
    assert "Ends In Eight" in notes[MANAGER].message and "Overdue Long" not in notes[MANAGER].message
    assert sorted(k["to_email"] for kind, k in world.sent if kind == "email") == ["hr@example.com", f"p{MANAGER}@example.com"]
    world.run_job()
    assert world.db.query(Notification).count() == 2


def test_reminders_follow_the_saved_settings(world):
    settings = {"days": [7, 1, 7], "repeat": False, "recipients": ["lead", "intern"], "channels": ["portal", "slack"]}
    res = world.api.put("/api/internships/reminders", json=settings)
    assert res.json()["days"] == [7, 1]
    assert world.api.get("/api/internships/reminders").json() == res.json()
    world.db.get(Employee, 5).internship_end_date = day(6)
    world.db.commit()
    world.run_job()
    notes = {n.user_id: n.message for n in world.db.query(Notification)}
    assert set(notes) == {3, 4, 5, LEAD}
    assert notes[LEAD].startswith("Ends In Eight's internship ends in 6 days")
    assert notes[4].startswith("Your internship ends in 7 days")
    kinds = {kind for kind, _ in world.sent}
    assert "slack" in kinds and "email" not in kinds


def test_decided_internships_are_not_reminded(world):
    for i in (1, 2, 3, 4, 5):
        world.decide(i, "full_time", 3, ALL)
    world.run_job()
    assert world.db.query(Notification).count() == 0


def test_settings_need_at_least_one_of_each(world):
    good = {"days": [7], "repeat": True, "recipients": ["hr"], "channels": ["portal"]}
    assert world.api.get("/api/internships/reminders").json() == svc.REMINDER_DEFAULTS
    for key in ("days", "recipients", "channels"):
        assert world.api.put("/api/internships/reminders", json={**good, key: []}).status_code == 422


# ── Spreadsheet import ───────────────────────────────────────────────────────
@pytest.mark.parametrize("text,expected", [
    ("5 Jan 2027", date(2027, 1, 5)), ("12Oct 2026", date(2026, 10, 12)), ("30 Sept 2026", date(2026, 9, 30)),
    ("-", None), ("", None), ("30 April", None), ("29n may 2026", None), ("ppo", None), ("31 Feb 2026", None),
])
def test_sheet_dates(text, expected):
    assert parse_date(text) == expected


def test_import_copies_dates_and_can_be_repeated(world):
    sheet = [
        {"Email": " P1@Example.com ", "Start Date": "1 Jul 2026", "End Date": "1 Oct 2026", "Extension End Date": "1 Dec 2026", "Effective End Date": "1 Dec 2026"},
        {"Email": "p2@example.com", "Start Date": "30 April", "End Date": "1 Oct 2025", "Extension End Date": "ppo", "Effective End Date": "1 Oct 2025"},
        {"Email": "p7@example.com", "Start Date": "2 Jul 2026", "End Date": "-", "Extension End Date": "-", "Effective End Date": ""},
        {"Email": "nobody@example.com", "Start Date": "", "End Date": "", "Extension End Date": "", "Effective End Date": ""},
    ]
    result = import_rows(world.db, sheet)
    world.db.commit()
    assert (result["added"], result["with_end_date"], result["extended"]) == (3, 2, 1)
    assert result["not_found"] == ["nobody@example.com"]
    assert world.person(1).internship_end_date == date(2026, 12, 1)
    [d] = world.decisions(1)
    assert (d.old_end_date, d.new_date, d.status, d.decided_by) == (date(2026, 10, 1), date(2026, 12, 1), "done", None)
    row = world.db.query(Internship).filter_by(employee_id=2).one()
    assert (row.start_date, row.end_date) == (None, date(2025, 10, 1))
    assert row.note == 'Start Date in the sheet: "30 April"; Extension End Date in the sheet: "ppo"'
    assert world.person(1).date_of_joining is None

    world.person(1).internship_end_date = day(50)
    world.db.commit()
    assert import_rows(world.db, sheet)["added"] == 0
    assert world.person(1).internship_end_date == day(50)


def test_employee_list_page_matches_the_list(world):
    """The page opened from an intern's name is the page of the employee list they are on."""
    world.act_as("hr")
    seen = 0
    for page in range(1, 20):
        items = world.api.get("/api/employees/paginated", params={"page": page, "limit": 2}).json()["items"]
        if not items:
            break
        for item in items:
            assert world.api.get(f"/api/employees/{item['id']}/list-page", params={"limit": 2}).json() == {"page": page}
            seen += 1
    assert seen > 4
    archived = next(i for i, row in INTERNS.items() if row[3] == "archived")
    assert world.api.get(f"/api/employees/{archived}/list-page").status_code == 404
    world.act_as("employee", 1)
    assert world.api.get("/api/employees/2/list-page").status_code == 403
