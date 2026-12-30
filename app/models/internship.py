"""Internship dates and the decisions taken when an internship is about to end.

`employees.internship_end_date` holds the end date in force today, because letters and the
employee list read it. These tables hold what led to it: the originally agreed dates, and
every extension, conversion or exit. app/services/internship_service.py is the only code
that writes them, and it updates both sides in one transaction.
"""
from sqlalchemy import (
    CheckConstraint, Column, Date, ForeignKey, Index, Integer, String, Text, TIMESTAMP,
)
from sqlalchemy.sql import func, text

from app.db.database import Base

# Created by Alembic only, never by create_all at server start. See app/main.py.
MIGRATION_ONLY = {"migration_only": True}


class Internship(Base):
    __tablename__ = "internships"
    __table_args__ = {"info": MIGRATION_ONLY}

    id = Column(Integer, primary_key=True)
    employee_id = Column(
        Integer, ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    start_date = Column(Date, nullable=True)
    # As first agreed. Extensions never change it.
    end_date = Column(Date, nullable=True)
    note = Column(Text, nullable=True)
    last_reminded_on = Column(Date, nullable=True)
    created_at = Column(TIMESTAMP, server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP, server_default=func.now(), onupdate=func.now(), nullable=False)


class InternshipDecision(Base):
    """One extension, full-time offer or exit.

    `open` until its three formalities are done and its date has arrived, `done` once it has
    taken effect, `cancelled` if it was withdrawn.
    """

    __tablename__ = "internship_decisions"
    __table_args__ = (
        CheckConstraint("kind IN ('extend', 'full_time', 'end')", name="chk_internship_decisions_kind"),
        CheckConstraint("status IN ('open', 'done', 'cancelled')", name="chk_internship_decisions_status"),
        Index(
            "uq_internship_decisions_open", "internship_id", unique=True,
            postgresql_where=text("status = 'open'"), sqlite_where=text("status = 'open'"),
        ),
        {"info": MIGRATION_ONLY},
    )

    id = Column(Integer, primary_key=True)
    internship_id = Column(
        Integer, ForeignKey("internships.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind = Column(String(16), nullable=False)
    old_end_date = Column(Date, nullable=True)
    # The new end date, the full-time start date or the last working day, depending on `kind`.
    new_date = Column(Date, nullable=False)
    step1_done_at = Column(TIMESTAMP, nullable=True)
    step2_done_at = Column(TIMESTAMP, nullable=True)
    step3_done_at = Column(TIMESTAMP, nullable=True)
    status = Column(String(16), nullable=False, server_default="open", default="open")
    # Empty for extensions imported from HR's spreadsheet.
    decided_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(TIMESTAMP, server_default=func.now(), nullable=False)
    updated_at = Column(TIMESTAMP, server_default=func.now(), onupdate=func.now(), nullable=False)
