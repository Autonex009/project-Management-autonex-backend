"""Kept for existing imports. Must be the same function everywhere, or a request that uses
both opens two sessions and holds two pooled connections."""
from app.db.database import get_db  # noqa: F401
