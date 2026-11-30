"""add clusters.purpose (both | training | assessment)

Revision ID: m6n7o8p9q0r1
Revises: l5m6n7o8p9q0
Create Date: 2026-11-27 13:30:00.000000
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


revision: str = "m6n7o8p9q0r1"
down_revision: Union[str, Sequence[str], None] = "l5m6n7o8p9q0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CONSTRAINT = "chk_clusters_purpose"


def upgrade() -> None:
    conn = op.get_bind()
    if conn is None or conn.__class__.__name__ == "MockConnection":
        return

    insp = sa.inspect(conn)
    if "clusters" not in set(insp.get_table_names()):
        return

    # Idempotent: some environments were built with create_all and already have the column.
    cols = {c["name"] for c in insp.get_columns("clusters")}
    if "purpose" not in cols:
        op.add_column(
            "clusters",
            sa.Column("purpose", sa.String(16), nullable=False, server_default="both"),
        )

    # SQLite can't ALTER ... ADD CONSTRAINT; the model's CheckConstraint covers it there.
    if conn.dialect.name != "sqlite":
        existing = {c.get("name") for c in insp.get_check_constraints("clusters")}
        if CONSTRAINT not in existing:
            op.create_check_constraint(
                CONSTRAINT, "clusters", "purpose IN ('both', 'training', 'assessment')"
            )

    # The existing "Testing" cohort only receives assessments.
    conn.execute(
        sa.text(
            "UPDATE clusters SET purpose = 'assessment' "
            "WHERE name = 'Testing' AND is_archived = false AND purpose = 'both'"
        )
    )


def downgrade() -> None:
    conn = op.get_bind()
    if conn is None or conn.__class__.__name__ == "MockConnection":
        return
    insp = sa.inspect(conn)
    if "clusters" not in set(insp.get_table_names()):
        return
    if conn.dialect.name != "sqlite":
        existing = {c.get("name") for c in insp.get_check_constraints("clusters")}
        if CONSTRAINT in existing:
            op.drop_constraint(CONSTRAINT, "clusters", type_="check")
    cols = {c["name"] for c in insp.get_columns("clusters")}
    if "purpose" in cols:
        op.drop_column("clusters", "purpose")
