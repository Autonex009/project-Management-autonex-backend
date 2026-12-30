"""add internships and internship_decisions

Only adds tables. employees.internship_end_date already exists and stays the end date in force.

Revision ID: o8p9q0r1s2t3
Revises: n7o8p9q0r1s2
Create Date: 2026-12-30
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "o8p9q0r1s2t3"
down_revision: Union[str, Sequence[str], None] = "n7o8p9q0r1s2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Databases built with create_all (CI) already have both tables.
    existing = set(sa.inspect(op.get_bind()).get_table_names())

    if "internships" not in existing:
        op.create_table(
            "internships",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "employee_id", sa.Integer(),
                sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, unique=True,
            ),
            sa.Column("start_date", sa.Date(), nullable=True),
            sa.Column("end_date", sa.Date(), nullable=True),
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column("last_reminded_on", sa.Date(), nullable=True),
            sa.Column("created_at", sa.TIMESTAMP(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.TIMESTAMP(), server_default=sa.func.now(), nullable=False),
        )

    if "internship_decisions" not in existing:
        op.create_table(
            "internship_decisions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "internship_id", sa.Integer(),
                sa.ForeignKey("internships.id", ondelete="CASCADE"), nullable=False,
            ),
            sa.Column("kind", sa.String(16), nullable=False),
            sa.Column("old_end_date", sa.Date(), nullable=True),
            sa.Column("new_date", sa.Date(), nullable=False),
            sa.Column("step1_done_at", sa.TIMESTAMP(), nullable=True),
            sa.Column("step2_done_at", sa.TIMESTAMP(), nullable=True),
            sa.Column("step3_done_at", sa.TIMESTAMP(), nullable=True),
            sa.Column("status", sa.String(16), server_default="open", nullable=False),
            sa.Column(
                "decided_by", sa.Integer(),
                sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
            ),
            sa.Column("created_at", sa.TIMESTAMP(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.TIMESTAMP(), server_default=sa.func.now(), nullable=False),
            sa.CheckConstraint("kind IN ('extend', 'full_time', 'end')", name="chk_internship_decisions_kind"),
            sa.CheckConstraint("status IN ('open', 'done', 'cancelled')", name="chk_internship_decisions_status"),
        )
        op.create_index(
            "ix_internship_decisions_internship_id", "internship_decisions", ["internship_id"]
        )
        # At most one undecided decision per internship, enforced by the database.
        op.create_index(
            "uq_internship_decisions_open", "internship_decisions", ["internship_id"],
            unique=True, postgresql_where=sa.text("status = 'open'"),
        )

    if op.get_bind().dialect.name == "postgresql":
        # Supabase publishes tables in `public` through its own API. Row level security with no
        # policy closes that door; the backend connects as the owner and is not affected.
        op.execute("ALTER TABLE internships ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE internship_decisions ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.drop_table("internship_decisions")
    op.drop_table("internships")
