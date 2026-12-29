"""Commit-driven cache freshness.

The rule this module enforces: once a write commits, no cache may serve data built
before it. TTLs only bound memory and out-of-band edits; they are not what keeps
data correct.

Every table has a version number, shared between processes through Redis. SQLAlchemy
session events note which tables a transaction wrote and bump their versions right
after the commit, before the request returns. Cached entries record the versions they
were built from, so a write makes every dependent entry unreachable without the
endpoint having to know which caches exist.

* Versions are read *before* the database is, so a commit landing mid-computation
  leaves the result under the old version, where nobody will look for it.
* The process that wrote sees its own bump immediately. Other processes notice within
  VERSION_REFRESH_SECONDS.
* If Redis is down, versions continue locally and missed bumps are replayed when it
  returns, so stale shared entries are not resurrected.
* A write clears only what it can have changed. Tables whose rows belong to one person
  also have versions per owner (see owned()), changes to columns no response contains do
  not count (_PRIVATE), and saving a row without changing it counts as no write at all.
* Edits made outside the application (e.g. the Supabase SQL console) raise no event and
  become visible when the entry's TTL runs out. Keep TTLs short for that reason.
"""
from __future__ import annotations

import contextvars
import functools
import logging
import re
import threading
import time
import uuid
from typing import Iterable, Iterator, Optional
from contextlib import contextmanager

from sqlalchemy import event, inspect
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from sqlalchemy.sql import operators

from app.cache_metrics import REDIS_SECONDS

logger = logging.getLogger(__name__)

VERSION_REFRESH_SECONDS = 2.0
_KEY_PREFIX = "tblver:"

_lock = threading.Lock()
_versions: dict[str, int] = {}       # last version seen in Redis
_local_bumps: dict[str, int] = {}    # bumps Redis has not accepted yet
_last_refresh = 0.0
# Marks versions only this process knows, so they can never match another process's entries.
_PROCESS = uuid.uuid4().hex[:8]

_DML_TABLE = re.compile(
    r"^\s*(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|REFRESH\s+MATERIALIZED\s+VIEW(?:\s+CONCURRENTLY)?)\s+(?:ONLY\s+)?\"?(?:\w+\"?\.\"?)?(\w+)", re.I
)
_WORD = re.compile(r"\w+")
_reads: contextvars.ContextVar[Optional[set]] = contextvars.ContextVar("cache_reads", default=None)


# ── Versions ─────────────────────────────────────────────────────────────────
def _redis():
    from app.services.project_cache import get_redis_client

    return get_redis_client()


def _redis_failed(exc: Exception) -> None:
    from app.services.project_cache import mark_redis_unavailable

    logger.warning("cache_sync: Redis unavailable (%s); using local versions", exc)
    mark_redis_unavailable()


def _push(client, tables: Iterable[str]) -> None:
    """INCR each table's version. Seeded from the clock, so a version lost to eviction
    can never restart low and match an old entry again."""
    tables = sorted(tables)
    with _lock:
        sent = {t: _local_bumps.get(t, 0) for t in tables}
    seed = int(time.time() * 1000)
    pipe = client.pipeline(transaction=False)
    for table in tables:
        pipe.set(_KEY_PREFIX + table, seed, nx=True)
        pipe.incr(_KEY_PREFIX + table)
    with REDIS_SECONDS.labels("bump").time():
        results = pipe.execute()
    with _lock:
        for table, version in zip(tables, results[1::2]):
            _versions[table] = max(_versions.get(table, 0), int(version))
            # Another thread may have added a bump since `sent`; its own push may yet fail.
            left = _local_bumps.get(table, 0) - sent[table]
            if left > 0:
                _local_bumps[table] = left
            else:
                _local_bumps.pop(table, None)


def _refresh(tables: Iterable[str]) -> None:
    global _last_refresh
    now = time.monotonic()
    with _lock:
        missing = {t for t in tables if t not in _versions}
        if not missing and now - _last_refresh < VERSION_REFRESH_SECONDS:
            return
        _last_refresh = now
        names = sorted(set(_versions) | missing)
        pending = set(_local_bumps)
        for table in missing:
            _versions[table] = 0
    client = _redis()
    if client is None:
        return
    try:
        if pending:
            _push(client, pending)
        with REDIS_SECONDS.labels("versions").time():
            values = client.mget([_KEY_PREFIX + n for n in names])
        with _lock:
            for name, value in zip(names, values):
                # Never move backwards: a bump may have landed since the MGET.
                if value is not None:
                    _versions[name] = max(_versions.get(name, 0), int(value))
    except Exception as exc:
        _redis_failed(exc)


def snapshot(tables: Iterable[str]) -> dict[str, str]:
    """Current version of each table. Take it BEFORE reading the database."""
    tables = tuple(tables)
    _refresh(tables)
    with _lock:
        return {
            t: f"{_versions.get(t, 0)}.{_local_bumps[t]}.{_PROCESS}" if _local_bumps.get(t)
            else str(_versions.get(t, 0))
            for t in tables
        }


def token(*tables: str) -> str:
    """Version string for `tables`, for embedding in a cache key."""
    note_reads(name.partition("#")[0] for name in tables)
    current = snapshot(tables)
    return "-".join(current[t] for t in tables)


def bump(*tables: str) -> None:
    """Mark tables as changed. Commits do this automatically; call it only for writes
    that bypass the ORM session."""
    names = {t for t in tables if t}
    if not names:
        return
    with _lock:
        for table in names:
            _local_bumps[table] = _local_bumps.get(table, 0) + 1
    client = _redis()
    if client is not None:
        try:
            _push(client, names)
        except Exception as exc:
            _redis_failed(exc)


# ── Per-owner versions ───────────────────────────────────────────────────────
# Tables whose rows belong to one person, and the column that says whom.
_OWNER = {"notifications": "user_id", "daily_checkins": "employee_id", "users": "id"}
# Owners share a fixed number of versions, so there is a bounded set to refresh. Two people
# in one bucket merely clear each other's entry.
_BUCKETS = 64


def owned(table: str, owner: Optional[int]) -> tuple[str, ...]:
    """Version names for a result that reads only `owner`'s rows of `table`. Use them in
    place of the table name: other people's changes then leave the entry alone."""
    if owner is None:
        return (table,)
    return (f"{table}#{int(owner) % _BUCKETS}", f"{table}#*")


# ── Write tracking ───────────────────────────────────────────────────────────
_DIRTY = "cache_sync_tables"

# Columns no cached response contains. A change to only these reaches the owner's sign-in
# cache but not the pages: a logout must not clear everybody's.
_PRIVATE = {
    "users": frozenset(
        {"token_version", "password_hash", "password_reset_token_hash", "password_reset_expires_at"}
    ),
}

# Written constantly and never cached; bumping them would only add Redis traffic.
_UNCACHED = frozenset({"audit_logs", "refresh_tokens", "assessment_logs", "chat_messages", "email_otp_verifications"})


def _mark(
    session: Session,
    table: Optional[str],
    owners: Iterable[Optional[int]] = (None,),
    columns: Optional[Iterable[str]] = None,
) -> None:
    """Note a write to `table`. An owner of None means "could be anyone's rows";
    `columns` of None means "could be any column"."""
    if not table or table in _UNCACHED:
        return
    names = session.info.setdefault(_DIRTY, set())
    if columns is None or not _PRIVATE.get(table, frozenset()).issuperset(columns):
        names.add(table)
    if table in _OWNER:
        names.update(f"{table}#*" if owner is None else owned(table, owner)[0] for owner in owners)


def _changes(obj) -> dict:
    """Attributes whose value differs from what was loaded, with their history."""
    state = inspect(obj)
    found = {}
    for key in list(state.committed_state):
        history = state.attrs[key].history
        if history.has_changes():
            found[key] = history
    return found


def _pinned_owner(statement, table: Optional[str]) -> Optional[int]:
    """The owner a bulk UPDATE/DELETE is limited to by `WHERE owner = value`, else None."""
    column = _OWNER.get(table)
    # These criteria are joined with AND, so one equality is enough to bound the rows.
    for clause in getattr(statement, "_where_criteria", ()) if column else ():
        if (
            getattr(clause, "operator", None) is operators.eq
            and getattr(clause.left, "key", None) == column
            and getattr(getattr(clause.left, "table", None), "name", None) == table
            and isinstance(getattr(clause.right, "value", None), int)
        ):
            return clause.right.value
    return None


@functools.lru_cache(maxsize=None)
def _cascades(table: str, _table_count: int) -> frozenset:
    """Tables Postgres itself changes when a row of `table` is deleted (ON DELETE CASCADE /
    SET NULL). No ORM event reports those, so they are derived from the foreign keys.

    `_table_count` is part of the cache key: models imported later add tables."""
    from app.db.database import Base

    found: set = set()
    todo = [table]
    while todo:
        parent = todo.pop()
        for child in Base.metadata.tables.values():
            for fk in child.foreign_keys:
                action = (fk.ondelete or "").upper()
                if fk.column.table.name != parent or action not in ("CASCADE", "SET NULL"):
                    continue
                if child.name not in found:
                    found.add(child.name)
                    if action == "CASCADE":
                        todo.append(child.name)
    return frozenset(found)


def _updated_columns(state) -> Optional[set]:
    """Column names a bulk UPDATE sets, or None when that cannot be told."""
    values = getattr(state.statement, "_values", None)
    if not state.is_update or not values or state.parameters:
        return None
    return {getattr(column, "key", column) for column in values}


def _mark_deleted(session: Session, table: Optional[str], owner: Optional[int] = None) -> None:
    _mark(session, table, (owner,))
    if table:
        from app.db.database import Base

        for child in _cascades(table, len(Base.metadata.tables)):
            _mark(session, child)


@event.listens_for(Session, "after_flush")
def _after_flush(session, _ctx) -> None:
    for obj in session.new:
        table = getattr(type(obj), "__tablename__", None)
        _mark(session, table, (getattr(obj, _OWNER[table], None),) if table in _OWNER else (None,))
    for obj in session.dirty:
        changed = _changes(obj)
        if not changed:
            continue  # assigned the same values: no UPDATE is sent
        table = getattr(type(obj), "__tablename__", None)
        column = _OWNER.get(table)
        owners = [getattr(obj, column, None)] if column else [None]
        if column in changed:  # moved to someone else: the previous owner's view changes too
            owners.extend(changed[column].deleted or (None,))
        _mark(session, table, owners, changed)
    for obj in session.deleted:
        _mark_deleted(session, getattr(type(obj), "__tablename__", None))


@event.listens_for(Session, "do_orm_execute")
def _on_execute(state) -> None:
    statement = state.statement
    if state.is_insert or state.is_update or state.is_delete:
        name = getattr(getattr(statement, "table", None), "name", None)
        owner = _pinned_owner(statement, name)
        if state.is_delete:
            _mark_deleted(state.session, name, owner)
        else:
            _mark(state.session, name, (owner,), _updated_columns(state))
    elif not state.is_select:
        match = _DML_TABLE.match(getattr(statement, "text", "") or "")
        if match:
            is_delete = match.group(0).lstrip()[:6].upper() == "DELETE"
            (_mark_deleted if is_delete else _mark)(state.session, match.group(1).lower())


@event.listens_for(Session, "after_commit")
def _after_commit(session) -> None:
    # Also fires when a SAVEPOINT is released, before the data is visible to anyone.
    if session.in_nested_transaction():
        return
    tables = session.info.pop(_DIRTY, None)
    try:
        if tables:
            bump(*tables)
    except Exception:
        # The commit already succeeded; a cache problem must not fail the request.
        logger.exception("cache_sync: post-commit invalidation failed")


@event.listens_for(Session, "after_rollback")
def _after_rollback(session) -> None:
    # Also fires when only a SAVEPOINT is undone. The outer transaction may still commit
    # its own writes, so keep the marks: an extra bump is harmless, a missing one is not.
    if session.in_nested_transaction():
        return
    session.info.pop(_DIRTY, None)


# ── Read tracking ────────────────────────────────────────────────────────────
# Read with raw SQL and refreshed by a scheduled job, so it has no model.
_VIEWS = frozenset({"historical_checkins_matrix"})


def known_tables() -> frozenset:
    from app.db.database import Base

    return _VIEWS.union(Base.metadata.tables)


def note_reads(tables: Iterable[str]) -> None:
    """Tell an enclosing track_reads() that its result depends on `tables`."""
    current = _reads.get()
    if current is not None:
        current.update(tables)


@contextmanager
def track_reads() -> Iterator[set]:
    """Collect the tables read in this block, including through nested caches."""
    outer = _reads.get()
    tables: set = set()
    handle = _reads.set(tables)
    try:
        yield tables
    finally:
        _reads.reset(handle)
        if outer is not None:
            outer.update(tables)


@event.listens_for(Engine, "before_cursor_execute")
def _on_cursor_execute(_conn, _cursor, statement, _params, _context, _many) -> None:
    current = _reads.get()
    if current is not None:
        current.update(_WORD.findall(statement))  # filtered against known_tables() by the caller
