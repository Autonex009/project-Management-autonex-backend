"""Fill the internship tables from HR's spreadsheet, once.

Export the "Employees" tab as CSV, then:

  .venv/Scripts/python scripts/import_internships.py sheet.csv            # shows what it would do
  .venv/Scripts/python scripts/import_internships.py sheet.csv --apply    # saves it

Dates are copied exactly as written. A cell that is not a full date is left empty and its
text is kept in `internships.note`. People are matched by email. Anyone who already has an
internship row is skipped, so running it twice, or after HR has made changes, is safe.
The joining date in the portal is not touched.
"""
import argparse
import csv
import os
import re
import sys
from datetime import date, datetime

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

COLUMNS = ("Email", "Start Date", "End Date", "Extension End Date", "Effective End Date")


def parse_date(value: str) -> date | None:
    """'5 Jan 2027', '12Oct 2026', '30 Sept 2026'. Anything else is None."""
    text = (value or "").strip().lower().replace("sept", "sep")
    match = re.fullmatch(r"(\d{1,2})\s*([a-z]+)\s+(\d{4})", text)
    if not match:
        return None
    try:
        return datetime.strptime(f"{match[1]} {match[2][:3]} {match[3]}", "%d %b %Y").date()
    except ValueError:
        return None


def read_row(row: dict) -> dict:
    notes = []

    def cell(column):
        raw = (row.get(column) or "").strip()
        value = parse_date(raw)
        if value is None and raw not in ("", "-"):
            notes.append(f'{column} in the sheet: "{raw}"')
        return value

    values = {
        "start": cell("Start Date"), "end": cell("End Date"),
        "extension": cell("Extension End Date"), "current": cell("Effective End Date"),
    }
    return {**values, "note": "; ".join(notes) or None}


def import_rows(db, rows: list[dict]) -> dict:
    """Adds everything to `db` without committing."""
    from sqlalchemy import func

    from app.models.employee import Employee
    from app.models.internship import Internship, InternshipDecision
    from app.services import audit_service
    from app.services.internship_service import active_intern

    interns = {
        (e.email or "").strip().lower(): e for e in db.query(Employee).filter(active_intern())
    }
    existing = {i for (i,) in db.query(Internship.employee_id)}
    result = {"added": 0, "with_end_date": 0, "extended": 0, "notes": [], "skipped": [], "not_found": []}
    pending = []
    for row in rows:
        email = (row.get("Email") or "").strip().lower()
        if not email:
            continue
        employee = interns.get(email)
        if employee is None:
            result["not_found"].append(email)
            continue
        if employee.id in existing:
            result["skipped"].append(employee.name)
            continue
        existing.add(employee.id)
        values = read_row(row)
        internship = Internship(
            employee_id=employee.id, start_date=values["start"], end_date=values["end"], note=values["note"]
        )
        db.add(internship)
        pending.append((internship, values))
        employee.internship_end_date = values["current"]
        result["added"] += 1
        result["with_end_date"] += values["current"] is not None
        if values["note"]:
            result["notes"].append((employee.name, values["note"]))
    db.flush()
    for internship, values in pending:
        if values["extension"]:
            db.add(InternshipDecision(
                internship_id=internship.id, kind="extend", old_end_date=values["end"],
                new_date=values["extension"], status="done",
            ))
            result["extended"] += 1
    if pending:
        audit_service.record(
            db, actor=None, action="internship.imported", category="Employees", action_type="Created",
            entity_type="internship", entity_name="Internships",
            summary=f"Imported internship dates for {result['added']} interns from HR's spreadsheet",
        )
    db.flush()
    result["interns_without_row"] = (
        db.query(func.count(Employee.id))
        .filter(active_intern(), ~Employee.id.in_(db.query(Internship.employee_id))).scalar()
    )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("csv_file")
    parser.add_argument("--apply", action="store_true", help="save the changes (default: only show them)")
    args = parser.parse_args()

    with open(args.csv_file, encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    missing = [c for c in COLUMNS if not rows or c not in rows[0]]
    if missing:
        print(f"Missing columns: {', '.join(missing)}")
        return 1

    from app.db.database import SessionLocal, engine
    import app.main  # noqa: F401  registers every model

    print(f"Database: {engine.url.render_as_string(hide_password=True)}")
    db = SessionLocal()
    try:
        result = import_rows(db, rows)
        print(f"{result['added']} interns added, {result['with_end_date']} with an end date, "
              f"{result['extended']} with an extension")
        print(f"{result['interns_without_row']} active interns are not in the sheet")
        for label, key in (("Kept as a note", "notes"), ("Already imported", "skipped"), ("No active intern", "not_found")):
            if result[key]:
                print(f"{label}: {len(result[key])}")
                for item in result[key]:
                    print("  ", *(item if isinstance(item, tuple) else (item,)))
        if args.apply:
            db.commit()
            print("Saved.")
        else:
            db.rollback()
            print("Nothing was saved. Run again with --apply to save.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
