from sqlalchemy import create_engine
from sqlalchemy.engine.url import make_url
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
import os
from dotenv import load_dotenv

load_dotenv()

# Get DATABASE_URL from environment, or use SQLite as default
DATABASE_URL = os.getenv("DATABASE_URL")

if DATABASE_URL is None:
    # Default to SQLite if no DATABASE_URL is provided
    DATABASE_URL = "sqlite:///./autonex.db"
    print("Using database: sqlite (local autonex.db)")
else:
    # SQLAlchemy 2.1 defaults to psycopg (v3) for 'postgresql://'.
    # We must explicitly force it to use psycopg2 since that's what we have installed.
    if DATABASE_URL.startswith("postgresql://"):
        DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg2://", 1)

    # Never log username/password segments of DATABASE_URL
    try:
        parsed_url = make_url(DATABASE_URL)
        safe_host = parsed_url.host or "local"
        safe_db = parsed_url.database or ""
        print(f"Using database: {parsed_url.drivername}://{safe_host}/{safe_db}")
    except Exception:
        print("Using configured DATABASE_URL")

# Add connect_args for SQLite or SSL for PostgreSQL
connect_args = {}
if DATABASE_URL.startswith("sqlite"):
    connect_args = {"check_same_thread": False}
elif "neon" in DATABASE_URL:
    # Neon doesn't accept startup options like statement_timeout; omit them
    connect_args = {"connect_timeout": 10}
elif "postgresql" in DATABASE_URL:
    # For regular Postgres (non-Neon) we can set statement_timeout via startup options
    connect_args = {"connect_timeout": 10, "options": "-c statement_timeout=30000"}


def _build_engine():
    """Build the SQLAlchemy engine for the current environment.

    Local development is intentionally NOT configured here. Drop a gitignored
    ``database_local.py`` next to this file (copy ``database_local.py.example``)
    to override the engine on your machine. This committed module only configures
    the deployed environments: Vercel (serverless) and Railway (long-running).
    """
    # Local dev override (gitignored) — used only if the file exists locally.
    try:
        from app.db.database_local import build_local_engine
    except ImportError:
        build_local_engine = None

    if build_local_engine is not None:
        return build_local_engine(DATABASE_URL, connect_args)

    # ── SQLite (Tests / Local) ─────────────────────────────────────────
    if DATABASE_URL.startswith("sqlite"):
        from sqlalchemy.pool import StaticPool
        return create_engine(
            DATABASE_URL,
            connect_args=connect_args,
            poolclass=StaticPool,
        )

    # ── Vercel (serverless) ─────────────────────────────────────────────
    # With Fluid Compute ON, invocations share one warm instance and its
    # module-level globals, so a small pool persists across requests and gets
    # reused instead of opening a new connection every request. Keep it small and
    # recycle often (an instance can be suspended with connections still open, and
    # SQLAlchemy has no pre-suspend close hook like JS's attachDatabasePool).
    # Requires Fluid Compute enabled; without it set DB_FORCE_NULLPOOL=true to fall
    # back to a connection-per-request model.
    if os.getenv("VERCEL") and os.getenv("DB_FORCE_NULLPOOL", "false").lower() == "true":
        from sqlalchemy.pool import NullPool
        return create_engine(
            DATABASE_URL,
            poolclass=NullPool,
            pool_pre_ping=True,
            connect_args=connect_args,
        )
    if os.getenv("VERCEL"):
        return create_engine(
            DATABASE_URL,
            pool_pre_ping=True,
            pool_size=10,
            max_overflow=20,
            pool_recycle=60,    # drop connections after 60s to avoid stale/leaked idle conns
            pool_timeout=10,
            connect_args=connect_args,
        )

    # ── Railway (long-running server) ───────────────────────────────────
    # Sizes are env-tunable so capacity can be matched to the actual Postgres
    # connection budget without shipping code. Budget check before raising them:
    #   replicas x (DB_POOL_SIZE + DB_MAX_OVERFLOW)  +  headroom for migrations
    # must stay under the server limit. Note that a Supabase pooler URL on port
    # 5432 is Supavisor *session* mode, which pins one backend per client
    # connection and does not multiplex; port 6543 is transaction mode.
    # Defaults below are the current production values — unset env == no change.
    return create_engine(
        DATABASE_URL,
        pool_pre_ping=True,
        pool_size=int(os.getenv("DB_POOL_SIZE", "3")),
        max_overflow=int(os.getenv("DB_MAX_OVERFLOW", "5")),
        pool_recycle=int(os.getenv("DB_POOL_RECYCLE", "300")),
        pool_timeout=int(os.getenv("DB_POOL_TIMEOUT", "15")),
        connect_args=connect_args,
    )


engine = _build_engine()

SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
)

Base = declarative_base()

# Registers the session events that invalidate caches after each commit. Imported here so
# every process that can write (API, worker, scripts) gets them.
from app.services import cache_sync  # noqa: E402,F401

def release_connection(db) -> None:
    """Hand the pooled connection back before a slow external call (Slack, Razorpay, email,
    storage). Loaded objects stay usable and the session reconnects on its next query.

    Does nothing while there are unsaved changes, so it can never commit half a request.
    Call it before the endpoint's first write.
    """
    if db.new or db.dirty or db.deleted or db.info.get(cache_sync._DIRTY):
        return
    expire = db.expire_on_commit
    db.expire_on_commit = False
    try:
        db.commit()
    finally:
        db.expire_on_commit = expire


def get_db():
    """One session per request. Always inject it as ``Depends(get_db, scope="function")``.

    FastAPI's default scope closes a yield dependency only after the response has been sent
    and its background tasks have finished, which keeps a pooled connection checked out
    through slow clients and Slack calls. Function scope releases it when the endpoint
    returns. tests/test_request_lifecycle.py fails if a route forgets it.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
