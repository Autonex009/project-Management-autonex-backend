"""Background jobs fail quietly, so a broken import in one is only seen in the logs."""
import ast
import importlib
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import employee_documents
from app.db import database
from app.db.database import Base
from app.models.employee import Employee
from app.models.employee_badge import EmployeeBadge
from app.models.encord_analytics import EncordDailyTimeSpent
from app.services import audit_service, badge_award_jobs
from app.services.badge_service import get_previous_week_range

APP = Path(__file__).parent.parent / "app"
OPTIONAL = {"app.db.database_local"}  # developer override, may not exist


def test_every_import_inside_the_app_resolves():
    broken = []
    for path in APP.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.ImportFrom) or not (node.module or "").startswith("app."):
                continue
            if node.module in OPTIONAL:
                continue
            for name in (alias.name for alias in node.names):
                try:
                    if name == "*" or hasattr(importlib.import_module(node.module), name):
                        continue
                    importlib.import_module(f"{node.module}.{name}")
                except ModuleNotFoundError as exc:
                    if (exc.name or "").startswith("app"):
                        broken.append(f"{path.relative_to(APP)}:{node.lineno} {node.module}.{name}")
    assert broken == []


@pytest.fixture
def Local(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    maker = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(badge_award_jobs, "SessionLocal", maker)
    return maker


def test_user_sync_awards_only_that_persons_hours_badge(Local):
    first, last = get_previous_week_range()
    with Local() as db:
        for i, hours in ((1, 60), (2, 55), (3, 10)):
            email = f"e{i}_theta@encord.ai"  # the only accounts that count, see is_autonex_email
            db.add(Employee(id=i, name=f"E{i}", email=email, encord_id=email, status="active", employee_type="Full-time"))
            db.add(EncordDailyTimeSpent(
                id=i, metric_date=first, user_email=email, time_spent_seconds=hours * 3600,
                encord_project_hash="p", sub_project_id=1,
            ))
        db.commit()

    def badges():
        with Local() as db:
            return sorted(
                (b.employee_id, b.badge_code) for b in db.query(EmployeeBadge).filter(EmployeeBadge.period_start == first)
                if b.badge_code.endswith("week") or "top" in b.badge_code
            )

    run = badge_award_jobs.award_badges_after_user_sync
    run(2, first - timedelta(days=60), first - timedelta(days=50))
    assert badges() == []  # the synced days are outside the periods that count
    run(2, first, last)
    run(2, first, last)
    run(3, first, last)
    assert [b for b in badges() if "month" not in b[1]] == [(2, "hrs_50_week")]


def test_bulk_generation_creates_every_document(Local, monkeypatch):
    made = []

    def generate(employee_id, doc_type, db, uploaded_by):
        made.append(doc_type)
        return type("Doc", (), {"id": len(made), "version": 1})()

    monkeypatch.setattr(database, "SessionLocal", Local)
    monkeypatch.setattr(employee_documents, "generate_document", generate)
    monkeypatch.setattr(audit_service, "log", lambda **kwargs: None)
    employee_documents._bg_bulk_generate_docs(1, 1)
    assert len(made) == 5
