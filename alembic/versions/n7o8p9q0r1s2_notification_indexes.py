"""index notifications for the unread badge and the newest-first list

Both are polled on every page, and each read previously fetched all of a user's
notifications to sort or filter them.

Revision ID: n7o8p9q0r1s2
Revises: m6n7o8p9q0r1
Create Date: 2026-12-29
"""
from typing import Sequence, Union

from alembic import op


revision: str = "n7o8p9q0r1s2"
down_revision: Union[str, Sequence[str], None] = "m6n7o8p9q0r1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # CONCURRENTLY, so writes are not blocked while it builds. It cannot run in a transaction.
    with op.get_context().autocommit_block():
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_notifications_user_created "
            "ON notifications (user_id, created_at DESC)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_notifications_user_unread "
            "ON notifications (user_id) WHERE NOT is_read"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_notifications_user_unread")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_notifications_user_created")
