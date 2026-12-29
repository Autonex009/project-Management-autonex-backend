from sqlalchemy import Column, Index, Integer, String, Text, Boolean, TIMESTAMP, ForeignKey
from sqlalchemy.sql import func, text

from app.db.database import Base


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        Index("ix_notifications_user_created", "user_id", text("created_at DESC")),
        Index(
            "ix_notifications_user_unread", "user_id",
            postgresql_where=text("NOT is_read"), sqlite_where=text("NOT is_read"),
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    title = Column(String(255), nullable=False)
    message = Column(Text, nullable=False)
    type = Column(String(50), nullable=False)  # leave_applied, leave_approved, leave_rejected
    is_read = Column(Boolean, default=False, nullable=False)
    created_at = Column(TIMESTAMP, server_default=func.now())
