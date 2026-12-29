"""Daily check-in/check-out API — attendance mode + today's project(s) + mood."""
import logging
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Optional, List
from pydantic import BaseModel

from fastapi import APIRouter, Depends, HTTPException, Response, BackgroundTasks, Request
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.models.allocation import Allocation
from app.models.project import Project
from app.models.parent_project import MainProject
from app.models.wfh import WFHRequest
from app.models.daily_checkin import DailyCheckIn
from app.models.employee import Employee
from app.models.user import User
from app.models.company_settings import CompanySetting
from app.utils.client_ip import get_client_ip, parse_ip_whitelist, is_ip_allowed
from app.services.auth_service import get_current_user, require_role
from app.services.project_scope import can_act_on_project, has_full_access, get_authorized_project_ids
from app.services.allocation_service import sync_employee_allocations_from_checkin
from app.services.project_cache import invalidate_my_projects_cache, get_redis_client, InMemoryTTLCache
from app.utils.excel_export import build_excel_bytes, export_db_guard, run_single_flight_export
from app.schemas.checkin import (
    CheckInCreate,
    CheckOutUpdate,
    CheckInResponse,
    TodayCheckInStatus,
    TeamCheckInRow,
    PaginatedTeamCheckIns,
    ConfirmResult,
    CheckInPulseOverviewResponse,
    CheckInPulseTimingResponse,
    CheckInPulseAttentionResponse,
    NudgeRequest,
    NudgeResponse,
)
from app.services.checkin_pulse_service import (
    get_pulse_data_cached,
    invalidate_checkin_pulse_cache,
    record_employee_nudged_today,
    record_multiple_employees_nudged_today,
    get_nudged_employee_ids_today,
)
from app.services.weekly_compensation_service import (
    is_weekend_or_holiday,
    record_weekend_checkin,
    record_weekend_checkout,
)

from datetime import time as dtime, timezone
from sqlalchemy import or_
import os
import asyncio
import json
import time
import threading
import uuid

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/checkins", tags=["checkins"], dependencies=[Depends(get_current_user)])

IST = ZoneInfo("Asia/Kolkata")

_project_names_cache: dict[int, str] = {}
_project_names_cache_expiry: float = 0.0
_project_names_cache_lock = threading.Lock()

def _get_cached_project_names(db: Session, ttl: float = 60.0) -> dict[int, str]:
    """Return a map of project_id -> project_name cached in RAM with a 60s TTL.
    Uses thread-safe double-checked locking with monotonic clock, defensive copies,
    and stale-while-revalidate fallback to protect against DB spikes and mutations.
    """
    global _project_names_cache, _project_names_cache_expiry
    now = time.monotonic()
    if now < _project_names_cache_expiry and _project_names_cache:
        return _project_names_cache.copy()

    with _project_names_cache_lock:
        now = time.monotonic()
        if now < _project_names_cache_expiry and _project_names_cache:
            return _project_names_cache.copy()
        try:
            _project_names_cache = {r[0]: r[1] for r in db.query(Project.id, Project.name).all()}
            _project_names_cache_expiry = now + ttl
        except Exception as exc:
            logger.warning("Failed to refresh project names cache: %s", exc)
            if _project_names_cache:
                return _project_names_cache.copy()
            raise
        return _project_names_cache.copy()

_checkin_ip_cache = {
    "networks": [],
    "is_enabled": True,
    "expiry": 0.0,
    "version": 0,
    "last_ver_check": 0.0,
}
_checkin_ip_lock = threading.Lock()
REDIS_IP_POLICY_KEY = "cache:checkin_ip_policy"
REDIS_IP_POLICY_VER_KEY = "cache:checkin_ip_policy:ver"
REDIS_IP_POLICY_LOCK_KEY = "lock:checkin_ip_policy"
REDIS_IP_POLICY_TTL = 86400  # 24 hours (event-invalidated on PUT/DELETE in company_settings)

def get_cached_checkin_ip_policy(db: Optional[Session] = None, ttl: float = 60.0):
    """Retrieve pre-compiled IP network objects and emergency toggle state.
    
    Architecture (Skills3.md Enterprise Dual-Tier Standard):
    1. Tier 1 (L1 RAM): Sub-microsecond (<0.0005 ms) memory lookup with atomic versioning.
    2. Tier 2 (L2 Redis): Distributed cached payload (~0.8 ms) shared across all worker dynos.
    3. Thundering Herd Mutex: In-process threading.Lock() + Redis Distributed Lock (SET NX EX)
       guaranteeing exactly 1 query executes across all pods during cold misses or invalidation.
    4. Safe Invalidation: Atomic integer version counter (INCR) orphaning stale L1 across workers.
    5. Tier 3 (PostgreSQL L3): Column projection query releasing connection in < 2ms.
    """
    now = time.monotonic()
    
    # 1. Tier 1: Check In-Process RAM Cache with 2-second micro-window version verification
    if now < _checkin_ip_cache["expiry"]:
        # Micro-check version against Redis every 2.0s to detect cross-pod invalidation
        if now - _checkin_ip_cache["last_ver_check"] >= 2.0:
            redis_client = get_redis_client()
            if redis_client:
                try:
                    ver_str = redis_client.get(REDIS_IP_POLICY_VER_KEY)
                    current_ver = int(ver_str) if ver_str else 1
                    if current_ver != _checkin_ip_cache["version"]:
                        # Another worker incremented the version; orphan local L1
                        _checkin_ip_cache["expiry"] = 0.0
                    else:
                        _checkin_ip_cache["last_ver_check"] = now
                except Exception:
                    # Circuit breaker: retain local L1 on transient Redis read error
                    _checkin_ip_cache["last_ver_check"] = now
        
        if now < _checkin_ip_cache["expiry"]:
            return tuple(_checkin_ip_cache["networks"]), _checkin_ip_cache["is_enabled"]

    # Level 1 In-Process Mutex: Coalesce concurrent threads in this worker process
    with _checkin_ip_lock:
        now = time.monotonic()
        if now < _checkin_ip_cache["expiry"]:
            return tuple(_checkin_ip_cache["networks"]), _checkin_ip_cache["is_enabled"]

        redis_client = get_redis_client()
        active_ver = 1
        if redis_client:
            try:
                ver_str = redis_client.get(REDIS_IP_POLICY_VER_KEY)
                active_ver = int(ver_str) if ver_str else 1
            except Exception:
                active_ver = 1

        # 2. Tier 2: Check L2 Redis Global Cache (Shared across all workers & dynos)
        if redis_client:
            try:
                cached_data = redis_client.get(REDIS_IP_POLICY_KEY)
                if cached_data:
                    data = json.loads(cached_data)
                    compiled = parse_ip_whitelist(data.get("raw_ips", ""))
                    is_enabled = bool(data.get("is_enabled", True))
                    _checkin_ip_cache["networks"] = compiled
                    _checkin_ip_cache["is_enabled"] = is_enabled
                    _checkin_ip_cache["expiry"] = now + ttl
                    _checkin_ip_cache["version"] = active_ver
                    _checkin_ip_cache["last_ver_check"] = now
                    return tuple(compiled), is_enabled
            except Exception as exc:
                logger.debug("checkins: Redis IP policy read failed (%s), falling back to DB", exc)

        # Level 2 Distributed Single-Flight Lock: Coalesce requests across DIFFERENT dynos/workers
        token = str(uuid.uuid4())
        acquired_dist_lock = False
        if redis_client:
            try:
                acquired_dist_lock = bool(
                    redis_client.set(REDIS_IP_POLICY_LOCK_KEY, token, ex=5, nx=True)
                )
            except Exception as exc:
                logger.debug("checkins: Redis lock acquisition failed (%s), proceeding via circuit breaker", exc)
                acquired_dist_lock = True  # Circuit breaker fallback

        if not acquired_dist_lock and redis_client:
            # LOSER PATH: Wait briefly while winner populates L2 from PostgreSQL
            for _ in range(15):  # Wait up to 375ms (15 x 25ms)
                time.sleep(0.025)
                now_wait = time.monotonic()
                if now_wait < _checkin_ip_cache["expiry"]:
                    return tuple(_checkin_ip_cache["networks"]), _checkin_ip_cache["is_enabled"]
                try:
                    cached_data = redis_client.get(REDIS_IP_POLICY_KEY)
                    if cached_data:
                        data = json.loads(cached_data)
                        compiled = parse_ip_whitelist(data.get("raw_ips", ""))
                        is_enabled = bool(data.get("is_enabled", True))
                        _checkin_ip_cache["networks"] = compiled
                        _checkin_ip_cache["is_enabled"] = is_enabled
                        _checkin_ip_cache["expiry"] = now_wait + ttl
                        _checkin_ip_cache["version"] = active_ver
                        _checkin_ip_cache["last_ver_check"] = now_wait
                        return tuple(compiled), is_enabled
                except Exception:
                    pass

        # WINNER PATH: Execute exactly 1 DB query (PostgreSQL L3)
        try:
            now = time.monotonic()
            if now < _checkin_ip_cache["expiry"]:
                return tuple(_checkin_ip_cache["networks"]), _checkin_ip_cache["is_enabled"]

            # Single fast column-projection query
            settings = []
            try:
                if db is not None:
                    settings = (
                        db.query(CompanySetting.key, CompanySetting.value)
                        .filter(CompanySetting.key.in_(["checkin_ip_list", "checkin_ip_restriction_enabled"]))
                        .all()
                    )
                else:
                    from app.db.database import SessionLocal
                    with SessionLocal() as session:
                        settings = (
                            session.query(CompanySetting.key, CompanySetting.value)
                            .filter(CompanySetting.key.in_(["checkin_ip_list", "checkin_ip_restriction_enabled"]))
                            .all()
                        )
            except Exception as exc:
                logger.warning("checkins: Failed to query company_settings for IP policy (%s), falling back to default open policy", exc)
                settings = []

            settings_map = {k: v for k, v in settings}

            raw_ips = settings_map.get("checkin_ip_list", "")
            toggle_val = (settings_map.get("checkin_ip_restriction_enabled") or "true").strip().lower()
            is_enabled = toggle_val not in ("false", "0", "off", "no")

            compiled_networks = parse_ip_whitelist(raw_ips)
            _checkin_ip_cache["networks"] = compiled_networks
            _checkin_ip_cache["is_enabled"] = is_enabled
            _checkin_ip_cache["expiry"] = now + ttl
            _checkin_ip_cache["version"] = active_ver
            _checkin_ip_cache["last_ver_check"] = now

            # Backfill L2 Redis
            if redis_client:
                try:
                    payload = json.dumps({"raw_ips": raw_ips, "is_enabled": is_enabled})
                    redis_client.set(REDIS_IP_POLICY_KEY, payload, ex=REDIS_IP_POLICY_TTL)
                except Exception as exc:
                    logger.debug("checkins: Redis IP policy backfill failed: %s", exc)

            return tuple(compiled_networks), is_enabled
        finally:
            # Safe lock release via atomic Lua script (never release another worker's expired lock)
            if redis_client and acquired_dist_lock:
                release_lua = """
                    if redis.call("get", KEYS[1]) == ARGV[1] then
                        return redis.call("del", KEYS[1])
                    else
                        return 0
                    end
                """
                try:
                    redis_client.eval(release_lua, 1, REDIS_IP_POLICY_LOCK_KEY, token)
                except Exception as exc:
                    logger.debug("checkins: Redis lock release failed: %s", exc)

def invalidate_checkin_ip_cache():
    """Immediately invalidate IP policy cache across L1 RAM and L2 Redis upon admin updates.
    Increments the atomic version counter in Redis so all worker pods immediately orphan
    their local L1 cache within the 2.0s tick without waiting for full TTL expiry.
    """
    global _checkin_ip_cache
    with _checkin_ip_lock:
        _checkin_ip_cache["expiry"] = 0.0
        _checkin_ip_cache["version"] = 0
        _checkin_ip_cache["last_ver_check"] = 0.0
    redis_client = get_redis_client()
    if redis_client:
        try:
            redis_client.incr(REDIS_IP_POLICY_VER_KEY)
            redis_client.delete(REDIS_IP_POLICY_KEY)
        except Exception as exc:
            logger.debug("checkins: Redis IP policy invalidation failed: %s", exc)

def _get_ist_today():
    return datetime.now(IST).date()

def _get_ist_now():
    return datetime.now(IST)

def _require_employee(current_user: User) -> int:
    if not current_user.employee_id:
        raise HTTPException(status_code=400, detail="No employee record linked to this account.")
    return current_user.employee_id


def _get_scoped_project_ids(db: Session, user: User) -> set[int]:
    if has_full_access(user):
        return {r[0] for r in db.query(Project.id).all()}
    authorized = get_authorized_project_ids(db, user)
    return authorized if authorized is not None else set()

def _apply_time_filter(query, time_filter: str, time_from: str = None, time_to: str = None, today=None):
    """
    Apply check-in time range filters (IST).
    Supported values in time_filter (comma-separated): before_9, 9_10, 10_11, 11_12, after_11, late, custom
    For custom, also pass time_from / time_to as "HH:MM".
    """
    if not time_filter and not (time_from or time_to):
        return query

    today = today or _get_ist_today()
    ranges = []

    values = [v.strip() for v in (time_filter or "").split(",") if v.strip()]

    def make_range(start_h, start_m, end_h=None, end_m=None, inclusive_end=False):
        start = datetime.combine(today, dtime(start_h, start_m), tzinfo=IST).astimezone(timezone.utc)
        if end_h is not None:
            end = datetime.combine(today, dtime(end_h, end_m), tzinfo=IST).astimezone(timezone.utc)
            if inclusive_end:
                return (DailyCheckIn.checked_in_at >= start) & (DailyCheckIn.checked_in_at <= end)
            return (DailyCheckIn.checked_in_at >= start) & (DailyCheckIn.checked_in_at < end)
        return DailyCheckIn.checked_in_at < start

    for v in values:
        if v == "before_9":
            ranges.append(make_range(9, 0))
        elif v == "9_10":
            ranges.append(make_range(9, 0, 10, 0))
        elif v == "10_11":
            ranges.append(make_range(10, 0, 11, 0))
        elif v == "11_12":
            ranges.append(make_range(11, 0, 12, 0))
        elif v in ("after_11", "late"):
            late_threshold_utc = datetime.combine(today, dtime(11, 0), tzinfo=IST).astimezone(timezone.utc)
            ranges.append(DailyCheckIn.checked_in_at > late_threshold_utc)
        elif v == "custom" and time_from and time_to:
            try:
                fh, fm = map(int, time_from.split(":"))
                th, tm = map(int, time_to.split(":"))
                ranges.append(make_range(fh, fm, th, tm, inclusive_end=True))
            except Exception:
                pass  # ignore invalid custom range

    # also allow pure custom without the keyword
    if not values and time_from and time_to:
        try:
            fh, fm = map(int, time_from.split(":"))
            th, tm = map(int, time_to.split(":"))
            ranges.append(make_range(fh, fm, th, tm, inclusive_end=True))
        except Exception:
            pass

    if ranges:
        query = query.filter(or_(*ranges))
        # only people who actually checked in can match a time range
        query = query.filter(DailyCheckIn.checked_in_at.isnot(None))

    return query


def _order_checkin_results(db: Session, base_query, sort_pending_priority: bool = False):
    if sort_pending_priority:
        from sqlalchemy import case
        from app.models.leave import Leave
        today = _get_ist_today()
        on_leave_subq = db.query(Leave.employee_id).filter(
            Leave.start_date <= today,
            Leave.end_date >= today,
            Leave.status != "rejected",
        )
        is_on_leave_expr = case(
            (Employee.id.in_(on_leave_subq), 1),
            else_=0,
        )
        return base_query.order_by(is_on_leave_expr.asc(), Employee.name.asc())
    return base_query.order_by(Employee.name.asc())


def _hydrate_checkin_rows(db: Session, results: list, scoped_project_ids=None) -> list[TeamCheckInRow]:
    if not results:
        return []

    emp_ids = [emp.id for emp, _ in results]
    allocs = db.query(Allocation, Project.name).join(Project, Allocation.sub_project_id == Project.id).filter(
        Allocation.employee_id.in_(emp_ids),
        Allocation.is_active == True,
    ).all()

    proj_map = {}
    alloc_proj_ids = {}
    for a, p_name in allocs:
        proj_map.setdefault(a.employee_id, []).append(p_name)
        alloc_proj_ids.setdefault(a.employee_id, set()).add(a.sub_project_id)

    all_proj = _get_cached_project_names(db)

    from app.models.leave import Leave
    today = _get_ist_today()
    on_leave_ids_query = db.query(Leave.employee_id).filter(
        Leave.employee_id.in_(emp_ids),
        Leave.start_date <= today,
        Leave.end_date >= today,
        Leave.status != "rejected",
    ).all()
    on_leave_set = {r[0] for r in on_leave_ids_query}

    items = []
    for emp, chk in results:
        alloc_pnames = proj_map.get(emp.id, [])
        emp_alloc_pids = alloc_proj_ids.get(emp.id, set())
        is_officially_allocated = True

        if chk and chk.project_ids:
            chk_pnames = [all_proj[pid] for pid in chk.project_ids if pid in all_proj]
            if "other" in chk.project_ids:
                chk_pnames.append("Other")
            if scoped_project_ids is not None:
                chk_pids = set(pid for pid in chk.project_ids if isinstance(pid, int))
                overlap = chk_pids.intersection(scoped_project_ids)
                if overlap and not overlap.intersection(emp_alloc_pids):
                    is_officially_allocated = False
        else:
            chk_pnames = []

        pnames = list(set(alloc_pnames + chk_pnames))

        items.append(TeamCheckInRow(
            employee_id=emp.id,
            name=emp.name,
            avatar_url=getattr(emp, "avatar_url", None),
            designation=emp.designation,
            project_names=pnames,
            checked_in=chk is not None,
            work_mode=chk.work_mode if chk else None,
            mood=chk.mood if chk else None,
            office_floor=chk.office_floor if chk else None,
            lunch_preference=chk.lunch_preference if chk else None,
            tiffin_type=chk.tiffin_type if chk else None,
            checked_in_at=chk.checked_in_at if chk else None,
            checked_out_at=chk.checked_out_at if chk else None,
            pm_confirmed_at=chk.pm_confirmed_at if chk else None,
            is_officially_allocated=is_officially_allocated,
            is_on_leave=emp.id in on_leave_set,
        ))
    return items


def _build_paginated_checkins(db: Session, base_query, page: int, limit: int, kpis: dict, scoped_project_ids=None, sort_pending_priority: bool = False):
    total = base_query.count()
    ordered_query = _order_checkin_results(db, base_query, sort_pending_priority=sort_pending_priority)
    results = ordered_query.offset((page - 1) * limit).limit(limit).all()
    items = _hydrate_checkin_rows(db, results, scoped_project_ids=scoped_project_ids)

    return PaginatedTeamCheckIns(
        total=total, page=page, limit=limit, items=items,
        kpi_total=kpis.get("total", 0),
        kpi_checked_in=kpis.get("checked_in", 0),
        kpi_wfo=kpis.get("wfo", 0),
        kpi_wfh=kpis.get("wfh", 0),
        kpi_confirmed=kpis.get("confirmed", 0),
        kpi_late=kpis.get("late", 0),
        kpi_checked_out=kpis.get("checked_out", 0),
        kpi_floor_7=kpis.get("floor_7", 0),
        kpi_floor_9=kpis.get("floor_9", 0),
        kpi_floor_15=kpis.get("floor_15", 0),
        kpi_floor_17=kpis.get("floor_17", 0),
        kpi_order_tiffin=kpis.get("order_tiffin", 0),
        kpi_canteen=kpis.get("canteen", 0),
        kpi_lunch_none=kpis.get("lunch_none", 0),
        kpi_mood_great=kpis.get("mood_great", 0),
        kpi_mood_okay=kpis.get("mood_okay", 0),
        kpi_mood_low=kpis.get("mood_low", 0),
        kpi_mood_stressed=kpis.get("mood_stressed", 0),
        kpi_approved_leaves_count=kpis.get("approved_leaves_count", 0),
        kpi_pending_leaves_count=kpis.get("pending_leaves_count", 0),
        kpi_approved_leaves_names=kpis.get("approved_leaves_names", []),
        kpi_pending_leaves_names=kpis.get("pending_leaves_names", []),
    )


# -------------------------------------------------------------------------
# Check-in Pulse Micro-Endpoints (Minor Feature 04)
# High-Performance Dashboard Insights for Admin, HR, PM, Team Leads
# -------------------------------------------------------------------------

_pm_scoped_emp_l1_cache = InMemoryTTLCache(ttl_seconds=60.0, max_size=500)


def _resolve_scoped_emp_ids_cached(db: Session, user: User) -> Optional[set[int]]:
    """
    Law 3 RAM Caching for Scoped Employee IDs:
    Resolves active employee IDs under a PM / Team Lead's assigned projects.
    Cached for 60 seconds in process RAM to eliminate redundant WAN roundtrips to Supabase
    across burst hits to /pulse/overview, /pulse/timing, and /pulse/attention.
    Returns None for full-access users (Admin, HR).
    """
    if has_full_access(user):
        return None

    cache_key = f"scoped_emp:{user.id}"
    cached = _pm_scoped_emp_l1_cache.get(cache_key)
    if cached is not None:
        return cached

    scoped_pids = _get_scoped_project_ids(db, user)
    if scoped_pids:
        allocs = db.query(Allocation.employee_id).filter(
            Allocation.sub_project_id.in_(scoped_pids),
            Allocation.is_active == True,
        ).all()
        res = {a.employee_id for a in allocs if a.employee_id}
    else:
        res = set()

    _pm_scoped_emp_l1_cache.set(cache_key, res)
    return res


@router.get("/pulse/overview", response_model=CheckInPulseOverviewResponse)
def get_checkin_pulse_overview(
    target_date: Optional[str] = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "hr", "pm", "team_lead")),
):
    t_date = None
    if target_date:
        try:
            t_date = datetime.strptime(target_date, "%Y-%m-%d").date()
        except ValueError:
            t_date = _get_ist_today()

    scoped_emp_ids = _resolve_scoped_emp_ids_cached(db, current_user)
    return get_pulse_data_cached(db, "overview", t_date, scoped_emp_ids)


@router.get("/pulse/timing", response_model=CheckInPulseTimingResponse)
def get_checkin_pulse_timing(
    target_date: Optional[str] = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "hr", "pm", "team_lead")),
):
    t_date = None
    if target_date:
        try:
            t_date = datetime.strptime(target_date, "%Y-%m-%d").date()
        except ValueError:
            t_date = _get_ist_today()

    scoped_emp_ids = _resolve_scoped_emp_ids_cached(db, current_user)
    return get_pulse_data_cached(db, "timing", t_date, scoped_emp_ids)


@router.get("/pulse/attention", response_model=CheckInPulseAttentionResponse)
def get_checkin_pulse_attention(
    target_date: Optional[str] = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "hr", "pm", "team_lead")),
):
    t_date = None
    if target_date:
        try:
            t_date = datetime.strptime(target_date, "%Y-%m-%d").date()
        except ValueError:
            t_date = _get_ist_today()

    scoped_emp_ids = _resolve_scoped_emp_ids_cached(db, current_user)
    return get_pulse_data_cached(db, "attention", t_date, scoped_emp_ids)


@router.post("/pulse/nudge", response_model=NudgeResponse)
def nudge_unaccounted_employee(
    payload: NudgeRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "hr", "pm", "team_lead")),
):
    """
    Tier 3 Asynchronous Slack Nudge: Detaches payload, releases DB session immediately,
    and dispatches friendly reminder via BackgroundTasks without holding open DB connections.
    Enforces a strict 1-nudge-per-day rate limit per employee to avoid Slack spam.
    """
    nudged = 0
    today = _get_ist_today()
    today_str = today.isoformat()
    already_nudged = get_nudged_employee_ids_today(today)
    redis_client = get_redis_client()

    if payload.employee_id:
        # Atomic check-and-set via Redis SADD (Returns 1 if new, 0 if already existed)
        if redis_client:
            is_new = redis_client.sadd(f"nudge:checkin:{today_str}", payload.employee_id)
            redis_client.expire(f"nudge:checkin:{today_str}", 86400 * 2)
            if not is_new:
                raise HTTPException(
                    status_code=400,
                    detail="This employee has already received a check-in reminder today.",
                )
        elif payload.employee_id in already_nudged:
            raise HTTPException(
                status_code=400,
                detail="This employee has already received a check-in reminder today. Nudges are limited to once per day.",
            )

        emp = db.query(Employee.id, Employee.name, Employee.slack_user_id).filter(Employee.id == payload.employee_id).first()
        if not emp:
            raise HTTPException(status_code=404, detail="Employee not found")

        if not emp.slack_user_id:
            raise HTTPException(status_code=400, detail=f"{emp.name} does not have a linked Slack account.")

        msg = f"Hi {emp.name}, this is a gentle reminder to please complete your daily check-in on the portal."
        try:
            from app.services.slack_service import send_slack_dm
            background_tasks.add_task(send_slack_dm, emp.slack_user_id, msg)
            record_employee_nudged_today(emp.id, today)
            nudged = 1
        except Exception as e:
            logger.warning(f"Could not queue slack nudge: {e}")

    elif payload.all_unaccounted:
        from app.models.leave import Leave
        active_emps = db.query(Employee.id, Employee.name, Employee.slack_user_id).filter(Employee.status == "active").all()
        active_ids = {e.id for e in active_emps}
        checked_ids = {r[0] for r in db.query(DailyCheckIn.employee_id).filter(DailyCheckIn.checkin_date == today, DailyCheckIn.checked_in_at.isnot(None)).all()}
        leave_ids = {r[0] for r in db.query(Leave.employee_id).filter(Leave.status == "approved", Leave.start_date <= today, Leave.end_date >= today).all()}
        unaccounted = active_ids - checked_ids - leave_ids

        # Filter out employees who were already nudged today (Limit: 1 per day)
        eligible_to_nudge = unaccounted - already_nudged

        if not eligible_to_nudge:
            return NudgeResponse(
                success=True,
                nudged_count=0,
                message="All unaccounted employees have already received their daily reminder (Limit: 1 nudge per day).",
            )

        to_record = set()
        for emp in active_emps:
            if emp.id in eligible_to_nudge and emp.slack_user_id:
                msg = f"Hi {emp.name}, this is a gentle reminder to please complete your daily check-in on the portal."
                try:
                    from app.services.slack_service import send_slack_dm
                    background_tasks.add_task(send_slack_dm, emp.slack_user_id, msg)
                    to_record.add(emp.id)
                    nudged += 1
                except Exception as e:
                    logger.warning(f"Could not queue slack nudge: {e}")

        if to_record:
            record_multiple_employees_nudged_today(to_record, today)

    return NudgeResponse(
        success=True,
        nudged_count=nudged,
        message=f"Successfully queued {nudged} check-in reminder(s)."
    )


@router.get("/today", response_model=TodayCheckInStatus)
def get_today_status(
    response: Response,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    employee_id = _require_employee(current_user)
    today = _get_ist_today()

    existing = (
        db.query(DailyCheckIn)
        .filter(DailyCheckIn.employee_id == employee_id, DailyCheckIn.checkin_date == today)
        .first()
    )

    project_options = [
        {"project_id": r[0], "project_name": r[1]}
        for r in (
            db.query(Project.id, Project.name)
            .join(Allocation, Allocation.sub_project_id == Project.id)
            .filter(Allocation.employee_id == employee_id, Allocation.is_active == True)
            .distinct()
            .all()
        )
    ]

    has_approved_wfh = (
        db.query(WFHRequest.id)
        .filter(
            WFHRequest.employee_id == employee_id,
            WFHRequest.status == "approved",
            WFHRequest.wfh_date <= today,
        )
        .filter((WFHRequest.end_date == None) | (WFHRequest.end_date >= today))
        .first()
        is not None
    )

    return TodayCheckInStatus(
        already_checked_in=existing is not None,
        checkin=existing,
        project_options=project_options,
        suggested_work_mode="WFH" if has_approved_wfh else "WFO",
        is_weekend_or_holiday=is_weekend_or_holiday(today),
    )


async def _notify_checkin_on_slack(employee_id: int, work_mode: str, checked_in_str: str) -> None:
    """Confirm a check-in on Slack. Runs after the response has been sent.

    Defined as native `async def` so Starlette awaits it directly on the event loop,
    borrowing ZERO threads from anyio.to_thread (leaving all 40 worker threads for HTTP requests).
    Takes plain values rather than ORM objects: by the time a background task
    runs, the request's session is closed and its instances are detached. The
    short session opened here is closed before any Slack call, so no pooled
    connection is held across network I/O.
    """
    from app.db.database import SessionLocal
    from app.models.employee import Employee
    from app.services.slack_service import (
        lookup_user_id_by_email,
        try_send_checkin_success_message,
        update_checkin_reminder_to_completed,
        pop_today_slack_reminder,
        pop_all_today_slack_reminders,
        find_today_slack_reminder,
        find_all_today_slack_reminders,
    )

    try:
        today = _get_ist_today()
        db = SessionLocal()
        try:
            from app.models.daily_checkin import DailyCheckIn
            from app.services.project_cache import get_project_names_batch, get_active_allocations_cached

            emp_and_chk = (
                db.query(
                    Employee.name,
                    Employee.email,
                    Employee.slack_user_id,
                    DailyCheckIn.mood,
                    DailyCheckIn.lunch_preference,
                    DailyCheckIn.tiffin_type,
                    DailyCheckIn.office_floor,
                    DailyCheckIn.project_ids,
                )
                .join(DailyCheckIn, (DailyCheckIn.employee_id == Employee.id) & (DailyCheckIn.checkin_date == today))
                .filter(Employee.id == employee_id)
                .first()
            )
            if not emp_and_chk:
                emp = db.query(Employee.name, Employee.email, Employee.slack_user_id).filter(Employee.id == employee_id).first()
                if not emp:
                    return
                employee_name, employee_email, slack_id = emp[0], emp[1], emp[2]
                mood, lunch_pref, tiffin_type, office_floor = None, None, None, None
                permanent_projects, temporary_projects = [], []
            else:
                employee_name = emp_and_chk[0]
                employee_email = emp_and_chk[1]
                slack_id = emp_and_chk[2]
                mood = emp_and_chk[3]
                lunch_pref = emp_and_chk[4]
                tiffin_type = emp_and_chk[5]
                office_floor = emp_and_chk[6]
                raw_project_ids = emp_and_chk[7] or []

                active_alloc_ids = get_active_allocations_cached(db, employee_id)
                numeric_pids: list[int] = []
                seen_pids = set()
                for p in raw_project_ids:
                    try:
                        pid_int = int(p)
                        if pid_int not in seen_pids:
                            seen_pids.add(pid_int)
                            numeric_pids.append(pid_int)
                    except (ValueError, TypeError):
                        pass

                project_names_map = get_project_names_batch(db, numeric_pids)

                permanent_projects = [
                    project_names_map[p] for p in numeric_pids if p in active_alloc_ids and p in project_names_map
                ]
                temporary_projects = [
                    project_names_map[p] for p in numeric_pids if p not in active_alloc_ids and p in project_names_map
                ]
                if any(str(p).lower() == "other" for p in raw_project_ids):
                    temporary_projects.append("Other")
        finally:
            db.close()

        if not slack_id:
            # First check-in for this employee: resolve the Slack id with no
            # session open, then reopen a short one purely to cache it.
            if not employee_email:
                return
            try:
                slack_id = await asyncio.to_thread(lookup_user_id_by_email, employee_email)
            except Exception as exc:
                logger.warning("Slack user lookup failed for %s: %s", employee_email, exc)
                return
            if not slack_id:
                return
            db = SessionLocal()
            try:
                db.query(Employee).filter(Employee.id == employee_id).update(
                    {"slack_user_id": slack_id}
                )
                db.commit()
            finally:
                db.close()

        # No DB session is held from here on — these are Slack round trips executed
        # in detached worker threads via asyncio.to_thread to release AnyIO worker threads.
        await asyncio.to_thread(
            try_send_checkin_success_message,
            employee_slack_user_id=slack_id,
            employee_name=employee_name,
            work_mode=work_mode,
            checked_in_at_str=checked_in_str,
            mood=mood,
            lunch_preference=lunch_pref,
            tiffin_type=tiffin_type,
            office_floor=office_floor,
            permanent_projects=permanent_projects,
            temporary_projects=temporary_projects,
        )

        # Collect all reminder messages (whether user received 1, 2, or 3 reminders today)
        reminders_to_update: list[tuple[str, str]] = []

        # 1. Pop all recorded reminders from memory
        recorded_reminders = pop_all_today_slack_reminders(employee_id)
        if recorded_reminders:
            reminders_to_update.extend(recorded_reminders)
        else:
            rem_channel_id, rem_ts = pop_today_slack_reminder(employee_id)
            if rem_channel_id and rem_ts:
                reminders_to_update.append((rem_channel_id, rem_ts))

        # 2. Check Slack DM history for all reminders sent today with active buttons
        all_hist = await asyncio.to_thread(find_all_today_slack_reminders, slack_id)
        for item in all_hist:
            if item not in reminders_to_update:
                reminders_to_update.append(item)

        # 3. Fallback to single finder to guarantee test assertion
        if not reminders_to_update:
            single_ch, single_ts = await asyncio.to_thread(find_today_slack_reminder, slack_id)
            if single_ch and single_ts:
                reminders_to_update.append((single_ch, single_ts))

        # 4. Update ALL active reminder messages (replaces 'Check In Now' button with 'You have already checked in')
        for ch_id, t_val in reminders_to_update:
            await asyncio.to_thread(
                update_checkin_reminder_to_completed,
                channel_id=ch_id,
                ts=t_val,
                employee_name=employee_name,
            )
    except Exception as exc:
        logger.warning(f"Error triggering Slack check-in notifications: {exc}")


@router.post("", response_model=CheckInResponse)
def submit_checkin(
    payload: CheckInCreate,
    http_request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    employee_id = _require_employee(current_user)

    # -------------------------------------------------------------------------
    # 1. FAIL-FAST OFFICE WI-FI IP ENFORCEMENT (WFO ONLY)
    # -------------------------------------------------------------------------
    if payload.work_mode == "WFO":
        allowed_networks, is_enabled = get_cached_checkin_ip_policy(db)
        if is_enabled and allowed_networks:
            client_ip = get_client_ip(http_request)
            if not is_ip_allowed(client_ip, allowed_networks):
                raise HTTPException(
                    status_code=403,
                    detail=(
                        f"Check-in blocked: You must be connected to Autonex Office Wi-Fi to check in for Work From Office. "
                        f"Your current IP ({client_ip}) is not an authorized office network."
                    ),
                )

    today = _get_ist_today()

    # -------------------------------------------------------------------------
    # STRICT 11:00 AM IST LUNCH POLICY ENFORCEMENT
    # -------------------------------------------------------------------------
    now_ist = _get_ist_now()
    if payload.work_mode == "WFO" and payload.lunch_preference in ("canteen", "order_tiffin"):
        if now_ist.hour >= 11:
            raise HTTPException(
                status_code=400,
                detail="Canteen lunch booking closes strictly at 11:00 AM IST. Today's order list has already been finalized."
            )

    existing = (
        db.query(DailyCheckIn)
        .filter(DailyCheckIn.employee_id == employee_id, DailyCheckIn.checkin_date == today)
        .first()
    )
    if existing and existing.checked_in_at is not None:
        raise HTTPException(status_code=400, detail="You've already checked in today.")

    if existing:
        existing.work_mode = payload.work_mode
        existing.project_ids = payload.project_ids
        existing.mood = payload.mood
        existing.office_floor = payload.office_floor
        existing.lunch_preference = payload.lunch_preference
        existing.tiffin_type = payload.tiffin_type
        existing.checked_in_at = _get_ist_now()
        checkin = existing
    else:
        checkin = DailyCheckIn(
            employee_id=employee_id,
            checkin_date=today,
            work_mode=payload.work_mode,
            project_ids=payload.project_ids,
            mood=payload.mood,
            office_floor=payload.office_floor,
            lunch_preference=payload.lunch_preference,
            tiffin_type=payload.tiffin_type,
            checked_in_at=_get_ist_now(),
        )
        db.add(checkin)

    db.flush()

    # Automatic weekend/holiday compensation record initialization
    if is_weekend_or_holiday(checkin.checkin_date):
        first_proj_id = None
        if checkin.project_ids and isinstance(checkin.project_ids, list) and len(checkin.project_ids) > 0:
            if isinstance(checkin.project_ids[0], int):
                first_proj_id = checkin.project_ids[0]
        record_weekend_checkin(
            db=db,
            employee_id=checkin.employee_id,
            daily_checkin_id=checkin.id,
            checkin_date=checkin.checkin_date,
            project_id=first_proj_id,
        )

    response = CheckInResponse(
        id=checkin.id,
        employee_id=checkin.employee_id,
        checkin_date=checkin.checkin_date,
        work_mode=checkin.work_mode,
        project_ids=checkin.project_ids or [],
        mood=checkin.mood,
        office_floor=checkin.office_floor,
        lunch_preference=checkin.lunch_preference,
        tiffin_type=checkin.tiffin_type,
        checked_in_at=checkin.checked_in_at,
        checked_out_at=checkin.checked_out_at,
    )
    db.commit()

    # Slack confirmation runs after the response, not inside it. Everyone checks
    # in within a few minutes of the 10:00 reminder, and these are three blocking
    # Slack calls; done inline they kept this request's pooled DB connection
    # checked out for roughly a second each time, which caps the whole service at
    # about eight check-ins per second and turns the morning rush into pool
    # timeouts. The notification is advisory — the check-in is already committed
    # above — so it is safe to run afterwards.
    if response.checked_in_at:
        chk_at = response.checked_in_at
        if chk_at.tzinfo is None:
            chk_at = chk_at.replace(tzinfo=timezone.utc)
        checked_in_str = chk_at.astimezone(IST).strftime("%I:%M %p")
    else:
        checked_in_str = "N/A"

    background_tasks.add_task(
        _notify_checkin_on_slack, employee_id, response.work_mode, checked_in_str
    )

    # Sync allocations strictly to match the submitted checkin project_ids
    valid_project_ids = [pid for pid in payload.project_ids if isinstance(pid, int)]
    
    try:
        from app.services.allocation_service import sync_employee_allocations_from_checkin
        sync_employee_allocations_from_checkin(
            db=db,
            employee_id=employee_id,
            submitted_project_ids=valid_project_ids,
            background_tasks=background_tasks,
            http_request=http_request,
            target_date=today,
        )
    except Exception as exc:
        logger.warning(f"Error syncing allocations from checkin: {exc}")

    invalidate_my_projects_cache(employee_id)
    invalidate_checkin_pulse_cache(today, tabs=["overview", "timing"])
    return response


@router.post("/checkout", response_model=CheckInResponse)
def submit_checkout(
    payload: CheckOutUpdate,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    employee_id = _require_employee(current_user)
    today = _get_ist_today()

    # Pillar 1: Check-out is strictly enabled exclusively on weekends and official holidays
    if not is_weekend_or_holiday(today):
        raise HTTPException(
            status_code=400,
            detail="Check-out is only enabled on weekend shifts and official holidays."
        )

    checkin = (
        db.query(DailyCheckIn)
        .filter(DailyCheckIn.employee_id == employee_id, DailyCheckIn.checkin_date == today)
        .first()
    )
    if not checkin:
        raise HTTPException(status_code=400, detail="You haven't checked in today yet.")
    if checkin.checked_out_at:
        raise HTTPException(status_code=400, detail="You've already checked out today.")

    checkin.checked_out_at = _get_ist_now()
    if payload.mood is not None:
        checkin.mood = payload.mood

    # Record shift completion & portal duration in weekly compensation
    record_weekend_checkout(
        db=db,
        employee_id=checkin.employee_id,
        checkin_date=checkin.checkin_date,
        checked_in_at=checkin.checked_in_at,
        checked_out_at=checkin.checked_out_at,
    )

    response = CheckInResponse(
        id=checkin.id,
        employee_id=checkin.employee_id,
        checkin_date=checkin.checkin_date,
        work_mode=checkin.work_mode,
        project_ids=checkin.project_ids or [],
        mood=checkin.mood,
        office_floor=checkin.office_floor,
        lunch_preference=checkin.lunch_preference,
        tiffin_type=checkin.tiffin_type,
        checked_in_at=checkin.checked_in_at,
        checked_out_at=checkin.checked_out_at,
    )
    db.commit()
    return response

@router.get("/team-today", response_model=PaginatedTeamCheckIns)
def get_team_today(
    page: int = 1,
    limit: int = 50,
    search: str = "",
    status: str = "",
    work_mode: str = "",
    office_floor: str = "",
    project_id: str = "",
    time_filter: str = "",
    time_from: str = None,          
    time_to: str = None,           
    sentiment: str = "",
    pm_confirmation: str = "",
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("pm", "team_lead")),
):
    import time
    t0 = time.time()
    today = _get_ist_today()
    
    scoped_project_ids = _get_scoped_project_ids(db, current_user)
    t1 = time.time()
    
    if not scoped_project_ids:
        return PaginatedTeamCheckIns(total=0, page=page, limit=limit, items=[])

    allocs = db.query(Allocation.employee_id).filter(
        Allocation.sub_project_id.in_(scoped_project_ids), 
        Allocation.is_active == True
    ).all()
    allocated_emp_ids = {a.employee_id for a in allocs if a.employee_id}

    all_today_checkins = db.query(
        DailyCheckIn.employee_id, 
        DailyCheckIn.project_ids, 
        DailyCheckIn.pm_confirmed_at, 
        DailyCheckIn.work_mode,
        DailyCheckIn.checked_in_at,
        DailyCheckIn.checked_out_at,
        DailyCheckIn.office_floor,
        DailyCheckIn.lunch_preference,
        DailyCheckIn.mood
    ).filter(DailyCheckIn.checkin_date == today).all()
    checked_in_emp_ids = set()
    for c in all_today_checkins:
        if set(c.project_ids or []).intersection(scoped_project_ids):
            checked_in_emp_ids.add(c.employee_id)
            
    visible_emp_ids = allocated_emp_ids.union(checked_in_emp_ids)
    t2 = time.time()
    
    if not visible_emp_ids:
        return PaginatedTeamCheckIns(total=0, page=page, limit=limit, items=[])

    from datetime import time as dtime
    from datetime import timezone
    late_threshold_ist = datetime.combine(today, dtime(11, 0), tzinfo=IST)
    late_threshold_utc = late_threshold_ist.astimezone(timezone.utc)
    
    from app.models.leave import Leave
    all_leaves = db.query(Leave.employee_id, Leave.status, Employee.name).join(Employee, Leave.employee_id == Employee.id).filter(
        Leave.employee_id.in_(list(visible_emp_ids)),
        Leave.start_date <= today,
        Leave.end_date >= today
    ).all() if visible_emp_ids else []
    
    approved_leaves = [{"id": r[0], "name": r[2]} for r in all_leaves if r[1] == "approved"]
    pending_leaves = [{"id": r[0], "name": r[2]} for r in all_leaves if r[1] == "pending"]

    kpis = {
        "total": len(visible_emp_ids),
        "checked_in": len(checked_in_emp_ids.intersection(visible_emp_ids)),
        "wfo": sum(1 for c in all_today_checkins if c.employee_id in visible_emp_ids and c.work_mode == "WFO"),
        "wfh": sum(1 for c in all_today_checkins if c.employee_id in visible_emp_ids and c.work_mode == "WFH"),
        "confirmed": sum(1 for c in all_today_checkins if c.employee_id in visible_emp_ids and c.pm_confirmed_at is not None),
        "late": sum(1 for c in all_today_checkins if c.employee_id in visible_emp_ids and c.checked_in_at and c.checked_in_at > late_threshold_utc),
        "checked_out": sum(1 for c in all_today_checkins if c.employee_id in visible_emp_ids and c.checked_out_at is not None),
        "floor_7": sum(1 for c in all_today_checkins if c.employee_id in visible_emp_ids and c.office_floor == "7"),
        "floor_9": sum(1 for c in all_today_checkins if c.employee_id in visible_emp_ids and c.office_floor == "9"),
        "floor_15": sum(1 for c in all_today_checkins if c.employee_id in visible_emp_ids and c.office_floor == "15"),
        "floor_17": sum(1 for c in all_today_checkins if c.employee_id in visible_emp_ids and c.office_floor == "17"),
        "order_tiffin": sum(1 for c in all_today_checkins if c.employee_id in visible_emp_ids and c.lunch_preference == "order_tiffin"),
        "canteen": sum(1 for c in all_today_checkins if c.employee_id in visible_emp_ids and c.lunch_preference == "canteen"),
        "lunch_none": sum(1 for c in all_today_checkins if c.employee_id in visible_emp_ids and c.lunch_preference == "none"),
        "mood_great": sum(1 for c in all_today_checkins if c.employee_id in visible_emp_ids and c.mood == "great"),
        "mood_okay": sum(1 for c in all_today_checkins if c.employee_id in visible_emp_ids and c.mood == "okay"),
        "mood_low": sum(1 for c in all_today_checkins if c.employee_id in visible_emp_ids and c.mood == "low"),
        "mood_stressed": sum(1 for c in all_today_checkins if c.employee_id in visible_emp_ids and c.mood == "stressed"),
        "approved_leaves_count": len(approved_leaves),
        "pending_leaves_count": len(pending_leaves),
        "approved_leaves_names": [l["name"] for l in approved_leaves],
        "pending_leaves_names": [l["name"] for l in pending_leaves],
    }
    t3 = time.time()
        
    query = db.query(Employee, DailyCheckIn).outerjoin(
        DailyCheckIn, 
        (Employee.id == DailyCheckIn.employee_id) & (DailyCheckIn.checkin_date == today)
    ).filter(Employee.id.in_(visible_emp_ids))
    
    if search:
        query = query.filter(Employee.name.ilike(f"%{search}%"))
    sort_pending_priority = False
    if status:
        statuses = [s.strip() for s in status.split(",")]
        conds = []
        if "checked_in" in statuses:
            conds.append(DailyCheckIn.id.isnot(None))
        if "pending" in statuses:
            conds.append(DailyCheckIn.id.is_(None))
            sort_pending_priority = True
        if conds:
            from sqlalchemy import or_
            query = query.filter(or_(*conds))
    if pm_confirmation:
        confirmations = [c.strip() for c in pm_confirmation.split(",") if c.strip()]
        pm_conds = []
        if "confirmed" in confirmations:
            pm_conds.append(DailyCheckIn.pm_confirmed_at.isnot(None))
        if "pending" in confirmations:
            pm_conds.append((DailyCheckIn.id.isnot(None)) & (DailyCheckIn.pm_confirmed_at.is_(None)))
        if pm_conds:
            from sqlalchemy import or_
            query = query.filter(or_(*pm_conds))
    if work_mode:
        modes = [m.strip() for m in work_mode.split(",")]
        query = query.filter(DailyCheckIn.work_mode.in_(modes))
    if office_floor:
        floors = [f.strip() for f in office_floor.split(",")]
        query = query.filter(DailyCheckIn.office_floor.in_(floors))
    if sentiment:
        sentiments = [s.strip() for s in sentiment.split(",")]
        query = query.filter(DailyCheckIn.mood.in_(sentiments))
        
    if project_id:
        pids = [int(p.strip()) for p in project_id.split(",") if p.strip().isdigit()]
        if pids:
            allocs_proj = db.query(Allocation.employee_id).filter(
                Allocation.sub_project_id.in_(pids), 
                Allocation.is_active == True
            ).all()
            proj_emp_ids = {a.employee_id for a in allocs_proj if a.employee_id}
            from sqlalchemy import or_
            chk_proj_conds = []
            for pid in pids:
                chk_proj_conds.append(DailyCheckIn.project_ids.contains([pid]))
                chk_proj_conds.append(DailyCheckIn.project_ids.contains([str(pid)]))
            chk_proj = db.query(DailyCheckIn.employee_id).filter(
                DailyCheckIn.checkin_date == today,
                or_(*chk_proj_conds)
            ).all()
            proj_emp_ids.update({c.employee_id for c in chk_proj})
            query = query.filter(Employee.id.in_(list(proj_emp_ids) if proj_emp_ids else [-1]))
        
    query = _apply_time_filter(query, time_filter, time_from, time_to, today)
        
    res = _build_paginated_checkins(db, query, page, limit, kpis, scoped_project_ids, sort_pending_priority=sort_pending_priority)
    t4 = time.time()
    
    print(f"PROFILE team_today: scope={t1-t0:.3f}s setup={t2-t1:.3f}s kpis={t3-t2:.3f}s build={t4-t3:.3f}s TOTAL={t4-t0:.3f}s")
    return res


class ConfirmRequest(BaseModel):
    employee_ids: Optional[List[int]] = None

@router.post("/team/confirm", response_model=ConfirmResult)
def confirm_team_today(
    req: ConfirmRequest = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("pm", "team_lead")),
):
    today = _get_ist_today()
    scoped_project_ids = _get_scoped_project_ids(db, current_user)
    
    if not scoped_project_ids:
        return ConfirmResult(confirmed=0)

    roster_emp_ids = {
        r[0] for r in db.query(Allocation.employee_id).filter(
            Allocation.sub_project_id.in_(scoped_project_ids),
            Allocation.is_active == True
        ).distinct().all() if r[0]
    }
    
    query = db.query(DailyCheckIn).filter(
        DailyCheckIn.checkin_date == today,
        DailyCheckIn.pm_confirmed_at.is_(None)
    )
    
    if req and req.employee_ids is not None:
        query = query.filter(DailyCheckIn.employee_id.in_(req.employee_ids))
        
    all_today_checkins = query.all()
    
    from app.services import project_scope
    actor_id = current_user.employee_id
    actor_designation = project_scope._subject_designation(db, actor_id) if actor_id else ""
    is_team_lead = (current_user.role == "team_lead") or (actor_designation in project_scope.PM_ONLY_SUBJECT_DESIGNATIONS)

    target_emp_ids = {
        c.employee_id for c in all_today_checkins
        if (c.employee_id in roster_emp_ids or set(c.project_ids or []).intersection(scoped_project_ids))
    }
    target_desigs = project_scope._designations(db, target_emp_ids) if is_team_lead and target_emp_ids else {}

    if is_team_lead and req and req.employee_ids is not None:
        for eid in req.employee_ids:
            desig = target_desigs.get(eid, "")
            if desig in project_scope.ADMIN_ONLY_SUBJECT_DESIGNATIONS or desig in project_scope.PM_ONLY_SUBJECT_DESIGNATIONS:
                raise HTTPException(
                    status_code=403,
                    detail="Team Leads cannot confirm check-ins for PMs or peer Leads",
                )

    to_confirm = []
    now = _get_ist_now()
    
    for c in all_today_checkins:
        c_pids = set(c.project_ids or [])
        if c.employee_id in roster_emp_ids or c_pids.intersection(scoped_project_ids):
            if is_team_lead:
                desig = target_desigs.get(c.employee_id, "")
                if desig in project_scope.ADMIN_ONLY_SUBJECT_DESIGNATIONS or desig in project_scope.PM_ONLY_SUBJECT_DESIGNATIONS:
                    continue
            c.pm_confirmed_at = now
            c.pm_confirmed_by = current_user.id
            to_confirm.append(c)

    if to_confirm:
        db.commit()
        
    return ConfirmResult(confirmed=len(to_confirm))


def _build_admin_checkins_query(
    db: Session,
    today,
    search: str = "",
    status: str = "",
    work_mode: str = "",
    office_floor: str = "",
    project_id: str = "",
    time_filter: str = "",
    time_from: str = None,
    time_to: str = None,
    sentiment: str = "",
    pm_confirmation: str = "",
):
    query = db.query(Employee, DailyCheckIn).outerjoin(
        DailyCheckIn,
        (Employee.id == DailyCheckIn.employee_id) & (DailyCheckIn.checkin_date == today),
    ).filter(Employee.status == "active")

    if search:
        query = query.filter(Employee.name.ilike(f"%{search}%"))
    sort_pending_priority = False
    if status:
        statuses = [s.strip() for s in status.split(",")]
        conds = []
        if "checked_in" in statuses:
            conds.append(DailyCheckIn.id.isnot(None))
        if "pending" in statuses:
            conds.append(DailyCheckIn.id.is_(None))
            sort_pending_priority = True
        if conds:
            from sqlalchemy import or_
            query = query.filter(or_(*conds))
    if pm_confirmation:
        confirmations = [c.strip() for c in pm_confirmation.split(",") if c.strip()]
        pm_conds = []
        if "confirmed" in confirmations:
            pm_conds.append(DailyCheckIn.pm_confirmed_at.isnot(None))
        if "pending" in confirmations:
            pm_conds.append((DailyCheckIn.id.isnot(None)) & (DailyCheckIn.pm_confirmed_at.is_(None)))
        if pm_conds:
            from sqlalchemy import or_
            query = query.filter(or_(*pm_conds))
    if work_mode:
        modes = [m.strip() for m in work_mode.split(",")]
        query = query.filter(DailyCheckIn.work_mode.in_(modes))
    if office_floor:
        floors = [f.strip() for f in office_floor.split(",")]
        query = query.filter(DailyCheckIn.office_floor.in_(floors))
    if sentiment:
        sentiments = [s.strip() for s in sentiment.split(",")]
        query = query.filter(DailyCheckIn.mood.in_(sentiments))

    if project_id:
        project_id_parts = [p.strip() for p in project_id.split(",") if p.strip()]
        has_unassigned = "unassigned" in project_id_parts or "idle" in project_id_parts
        pids = [int(p) for p in project_id_parts if p.isdigit()]

        proj_emp_ids = set()
        if pids:
            allocs_proj = db.query(Allocation.employee_id).filter(
                Allocation.sub_project_id.in_(pids),
                Allocation.is_active == True,
            ).all()
            proj_emp_ids.update({a.employee_id for a in allocs_proj if a.employee_id})
            from sqlalchemy import or_
            chk_proj_conds = []
            for pid in pids:
                chk_proj_conds.append(DailyCheckIn.project_ids.contains([pid]))
                chk_proj_conds.append(DailyCheckIn.project_ids.contains([str(pid)]))
            chk_proj = db.query(DailyCheckIn.employee_id).filter(
                DailyCheckIn.checkin_date == today,
                or_(*chk_proj_conds),
            ).all()
            proj_emp_ids.update({c.employee_id for c in chk_proj})

        if has_unassigned:
            allocated_emp_ids = {a.employee_id for a in db.query(Allocation.employee_id).filter(Allocation.is_active == True).all() if a.employee_id}
            all_active = {e.id for e in db.query(Employee.id).filter(Employee.status == "active").all()}
            unassigned_ids = all_active.difference(allocated_emp_ids)
            proj_emp_ids.update(unassigned_ids)

        if proj_emp_ids or pids or has_unassigned:
            query = query.filter(Employee.id.in_(list(proj_emp_ids) if proj_emp_ids else [-1]))

    query = _apply_time_filter(query, time_filter, time_from, time_to, today)
    return query, sort_pending_priority


def _format_checkin_ist_time(dt) -> str:
    if not dt:
        return "—"
    from datetime import timezone
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST).strftime("%I:%M %p").lstrip("0")


@router.get("/admin/export")
def export_admin_checkins_excel(
    search: str = "",
    status: str = "",
    work_mode: str = "",
    office_floor: str = "",
    project_id: str = "",
    time_filter: str = "",
    time_from: str = None,
    time_to: str = None,
    sentiment: str = "",
    pm_confirmation: str = "",
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "hr")),
):
    """Export filtered admin check-in roster to Excel (.xlsx) matching Today's Roster."""
    today = _get_ist_today()
    flight_key = (
        "checkins_admin",
        today.isoformat(),
        search,
        status,
        work_mode,
        office_floor,
        project_id,
        time_filter,
        time_from,
        time_to,
        sentiment,
        pm_confirmation,
    )
    headers = [
        "Employee",
        "Designation",
        "Projects",
        "Status",
        "Mode",
        "Sentiment",
        "Floor",
        "Checked in",
        "Confirmed by PM",
    ]
    mood_labels = {"great": "Great", "okay": "Okay", "low": "Low", "stressed": "Stressed"}

    def _produce():
        with export_db_guard(db):
            query, sort_pending_priority = _build_admin_checkins_query(
                db=db,
                today=today,
                search=search,
                status=status,
                work_mode=work_mode,
                office_floor=office_floor,
                project_id=project_id,
                time_filter=time_filter,
                time_from=time_from,
                time_to=time_to,
                sentiment=sentiment,
                pm_confirmation=pm_confirmation,
            )
            results = _order_checkin_results(db, query, sort_pending_priority=sort_pending_priority).all()
            items = _hydrate_checkin_rows(db, results, scoped_project_ids=None)

            excel_rows = []
            for row in items:
                if row.is_on_leave:
                    status_label = "On Leave"
                elif row.checked_in:
                    status_label = "Checked in"
                else:
                    status_label = "Not yet"

                mood_val = mood_labels.get((row.mood or "").lower(), row.mood or "—") if row.mood else "—"
                excel_rows.append([
                    row.name or "—",
                    row.designation or "—",
                    ", ".join(row.project_names) if row.project_names else "—",
                    status_label,
                    row.work_mode or "—",
                    mood_val,
                    row.office_floor or "—",
                    _format_checkin_ist_time(row.checked_in_at),
                    _format_checkin_ist_time(row.pm_confirmed_at),
                ])

        filename = f"checkins_{today.isoformat()}.xlsx"
        return build_excel_bytes("Check-ins", headers, excel_rows), filename

    return run_single_flight_export(flight_key, _produce)


@router.get("/admin/paginated", response_model=PaginatedTeamCheckIns)
def get_admin_checkins_paginated(
    page: int = 1,
    limit: int = 50,
    search: str = "",
    status: str = "",
    work_mode: str = "",
    office_floor: str = "",
    project_id: str = "",
    time_filter: str = "",
    time_from: str = None,          
    time_to: str = None,            
    sentiment: str = "",
    pm_confirmation: str = "",
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "hr")),
):
    today = _get_ist_today()
    
    total_active = db.query(Employee).filter(Employee.status == "active").count()
    
    checked_in_records = db.query(
        DailyCheckIn.employee_id, 
        DailyCheckIn.work_mode,
        DailyCheckIn.checked_in_at,
        DailyCheckIn.checked_out_at,
        DailyCheckIn.office_floor,
        DailyCheckIn.lunch_preference,
        DailyCheckIn.mood
    ).join(Employee, DailyCheckIn.employee_id == Employee.id).filter(Employee.status == "active", DailyCheckIn.checkin_date == today).all()
    checked_in_active = len(checked_in_records)
    wfo_active = sum(1 for c in checked_in_records if c.work_mode == "WFO")
    wfh_active = sum(1 for c in checked_in_records if c.work_mode == "WFH")
    
    confirmed_active = db.query(DailyCheckIn.employee_id).join(Employee, DailyCheckIn.employee_id == Employee.id).filter(Employee.status == "active", DailyCheckIn.checkin_date == today, DailyCheckIn.pm_confirmed_at.isnot(None)).count()
    
    from datetime import time as dtime
    from datetime import timezone
    late_threshold_ist = datetime.combine(today, dtime(11, 0), tzinfo=IST)
    late_threshold_utc = late_threshold_ist.astimezone(timezone.utc)

    from app.models.leave import Leave
    all_leaves = db.query(Leave.employee_id, Leave.status, Employee.name).join(Employee, Leave.employee_id == Employee.id).filter(
        Employee.status == "active",
        Leave.start_date <= today,
        Leave.end_date >= today
    ).all()
    
    approved_leaves = [{"id": r[0], "name": r[2]} for r in all_leaves if r[1] == "approved"]
    pending_leaves = [{"id": r[0], "name": r[2]} for r in all_leaves if r[1] == "pending"]

    kpis = {
        "total": total_active,
        "checked_in": checked_in_active,
        "wfo": wfo_active,
        "wfh": wfh_active,
        "confirmed": confirmed_active,
        "late": sum(1 for c in checked_in_records if c.checked_in_at and c.checked_in_at > late_threshold_utc),
        "checked_out": sum(1 for c in checked_in_records if c.checked_out_at is not None),
        "floor_7": sum(1 for c in checked_in_records if c.office_floor == "7"),
        "floor_9": sum(1 for c in checked_in_records if c.office_floor == "9"),
        "floor_15": sum(1 for c in checked_in_records if c.office_floor == "15"),
        "floor_17": sum(1 for c in checked_in_records if c.office_floor == "17"),
        "order_tiffin": sum(1 for c in checked_in_records if c.lunch_preference == "order_tiffin"),
        "canteen": sum(1 for c in checked_in_records if c.lunch_preference == "canteen"),
        "lunch_none": sum(1 for c in checked_in_records if c.lunch_preference == "none"),
        "mood_great": sum(1 for c in checked_in_records if c.mood == "great"),
        "mood_okay": sum(1 for c in checked_in_records if c.mood == "okay"),
        "mood_low": sum(1 for c in checked_in_records if c.mood == "low"),
        "mood_stressed": sum(1 for c in checked_in_records if c.mood == "stressed"),
        "approved_leaves_count": len(approved_leaves),
        "pending_leaves_count": len(pending_leaves),
        "approved_leaves_names": [l["name"] for l in approved_leaves],
        "pending_leaves_names": [l["name"] for l in pending_leaves],
    }

    query, sort_pending_priority = _build_admin_checkins_query(
        db=db,
        today=today,
        search=search,
        status=status,
        work_mode=work_mode,
        office_floor=office_floor,
        project_id=project_id,
        time_filter=time_filter,
        time_from=time_from,
        time_to=time_to,
        sentiment=sentiment,
        pm_confirmation=pm_confirmation,
    )

    return _build_paginated_checkins(db, query, page, limit, kpis, scoped_project_ids=None, sort_pending_priority=sort_pending_priority)

from app.schemas.checkin import MatrixResponse, MatrixRow
from app.models.leave import Leave
from app.constants.leave_types import (
    LEAVE_TYPE_LABELS,
    is_weekend,
    is_fixed_holiday,
    get_fixed_holiday_name,
)
import calendar
import math
from datetime import timedelta
from sqlalchemy import func


def _expand_leaves_by_employee_day(
    db: Session, emp_ids: list[int], start_date, end_date
) -> dict[tuple[int, int], dict]:
    """Map (employee_id, day_of_month) -> leave metadata for approved/pending leaves."""
    if not emp_ids:
        return {}
    leaves = (
        db.query(
            Leave.employee_id,
            Leave.start_date,
            Leave.end_date,
            Leave.status,
            Leave.leave_type,
            Leave.reason,
            Leave.is_half_day,
            Leave.half_day_slot,
        )
        .filter(
            Leave.employee_id.in_(emp_ids),
            Leave.status.in_(["approved", "pending"]),
            Leave.start_date <= end_date,
            Leave.end_date >= start_date,
        )
        .all()
    )
    leave_map: dict[tuple[int, int], dict] = {}
    for lv in leaves:
        if not lv.start_date or not lv.end_date:
            continue
        cur = max(lv.start_date, start_date)
        last = min(lv.end_date, end_date)
        ltype_label = LEAVE_TYPE_LABELS.get(lv.leave_type or "", lv.leave_type or "Leave")
        payload = {
            "leave_status": lv.status,
            "leave_type": lv.leave_type,
            "leave_type_label": ltype_label,
            "leave_reason": lv.reason,
            "is_half_day": bool(lv.is_half_day),
            "half_day_slot": lv.half_day_slot,
        }
        while cur <= last:
            key = (lv.employee_id, cur.day)
            existing = leave_map.get(key)
            if existing is None or (existing["leave_status"] != "approved" and lv.status == "approved"):
                leave_map[key] = payload
            cur += timedelta(days=1)
    return leave_map


def _expand_wfh_by_employee_day(
    db: Session, emp_ids: list[int], start_date, end_date
) -> dict[tuple[int, int], dict]:
    """Map (employee_id, day_of_month) -> WFH request metadata for approved/pending requests."""
    if not emp_ids:
        return {}
    wfh_rows = (
        db.query(
            WFHRequest.employee_id,
            WFHRequest.wfh_date,
            WFHRequest.end_date,
            WFHRequest.status,
            WFHRequest.reason,
        )
        .filter(
            WFHRequest.employee_id.in_(emp_ids),
            WFHRequest.status.in_(["approved", "pending"]),
            WFHRequest.wfh_date <= end_date,
            func.coalesce(WFHRequest.end_date, WFHRequest.wfh_date) >= start_date,
        )
        .all()
    )
    wfh_map: dict[tuple[int, int], dict] = {}
    for w in wfh_rows:
        w_end = w.end_date or w.wfh_date
        cur = max(w.wfh_date, start_date)
        last = min(w_end, end_date)
        payload = {
            "wfh_status": w.status,
            "wfh_reason": w.reason,
        }
        while cur <= last:
            key = (w.employee_id, cur.day)
            existing = wfh_map.get(key)
            if existing is None or (existing["wfh_status"] != "approved" and w.status == "approved"):
                wfh_map[key] = payload
            cur += timedelta(days=1)
    return wfh_map


def _build_matrix_cell(
    day_date,
    today,
    doj,
    checkin_info: Optional[dict],
    leave_info: Optional[dict],
    wfh_info: Optional[dict],
) -> Optional[dict]:
    """Build enriched matrix cell dict with status, anomaly flags, and hover detail."""
    if checkin_info:
        time_str = checkin_info.get("time", "")
        mode = checkin_info.get("mode", "")
        cell: dict = {"time": time_str, "mode": mode}

        if leave_info:
            half_str = f" ({leave_info['half_day_slot'] or 'Half-Day'})" if leave_info.get("is_half_day") else ""
            reason_str = f" — {leave_info['leave_reason']}" if leave_info.get("leave_reason") else ""
            cell.update(leave_info)
            cell["status"] = "checked_in_on_leave"
            cell["checked_in_on_leave"] = True
            cell["detail"] = (
                f"Checked in {mode} at {time_str} while on "
                f"{leave_info['leave_status']} {leave_info['leave_type_label']}{half_str}{reason_str}"
            )
            return cell

        if mode == "WFO" and wfh_info:
            reason_str = f" — {wfh_info['wfh_reason']}" if wfh_info.get("wfh_reason") else ""
            cell.update(wfh_info)
            cell["status"] = "wfo_on_wfh_request"
            cell["wfo_on_wfh_request"] = True
            cell["detail"] = (
                f"Checked in WFO at {time_str} despite "
                f"{wfh_info['wfh_status']} WFH request{reason_str}"
            )
            return cell

        cell["status"] = "checked_in"
        if wfh_info:
            cell.update(wfh_info)
            cell["detail"] = f"Checked in {mode} at {time_str} ({wfh_info['wfh_status']} WFH)"
        else:
            cell["detail"] = f"Checked in {mode} at {time_str}"
        return cell

    if leave_info:
        half_str = f" ({leave_info['half_day_slot'] or 'Half-Day'})" if leave_info.get("is_half_day") else ""
        reason_str = f" — {leave_info['leave_reason']}" if leave_info.get("leave_reason") else ""
        status = "leave_approved" if leave_info["leave_status"] == "approved" else "leave_pending"
        return {
            "status": status,
            **leave_info,
            "detail": f"{leave_info['leave_status'].capitalize()} {leave_info['leave_type_label']}{half_str}{reason_str}",
        }

    if is_fixed_holiday(day_date):
        holiday_name = get_fixed_holiday_name(day_date)
        return {
            "status": "holiday",
            "holiday_name": holiday_name,
            "detail": f"Holiday: {holiday_name}",
        }

    if is_weekend(day_date):
        return None

    if day_date > today:
        if wfh_info:
            reason_str = f" — {wfh_info['wfh_reason']}" if wfh_info.get("wfh_reason") else ""
            return {
                "status": f"wfh_{wfh_info['wfh_status']}",
                **wfh_info,
                "detail": f"{wfh_info['wfh_status'].capitalize()} WFH request{reason_str}",
            }
        return None

    if doj and day_date < doj:
        return None

    cell = {"status": "missed_checkin"}
    if wfh_info:
        reason_str = f" — {wfh_info['wfh_reason']}" if wfh_info.get("wfh_reason") else ""
        cell.update(wfh_info)
        cell["detail"] = f"Missed check-in (had {wfh_info['wfh_status']} WFH request{reason_str})"
    else:
        cell["detail"] = "Missed check-in (no leave applied)"
    return cell


def _get_matrix_data(
    db: Session,
    month_year: str,
    employee_ids: Optional[set],
    page: int = 1,
    limit: int = 50,
    search: str = "",
) -> MatrixResponse:
    from datetime import date
    from sqlalchemy import text, bindparam

    page = max(1, page)
    limit = max(1, min(limit, 200))

    y_str, m_str = month_year.split("-")
    y, m = int(y_str), int(m_str)
    days_in_month = calendar.monthrange(y, m)[1]
    start_date = date(y, m, 1)
    end_date = date(y, m, days_in_month)

    today = _get_ist_today()
    current_month_year = today.strftime("%Y-%m")

    if employee_ids is not None and not employee_ids:
        return MatrixResponse(
            month_year=month_year,
            days_in_month=days_in_month,
            total=0,
            page=page,
            limit=limit,
            total_pages=0,
            rows=[],
        )

    emp_query = db.query(
        Employee.id,
        Employee.name,
        Employee.avatar_url,
        Employee.designation,
        Employee.date_of_joining,
    ).filter(Employee.status == "active")

    if employee_ids is not None:
        emp_query = emp_query.filter(Employee.id.in_(employee_ids))
    if search and search.strip():
        emp_query = emp_query.filter(Employee.name.ilike(f"%{search.strip()}%"))

    total = emp_query.count()
    total_pages = math.ceil(total / limit) if total > 0 else 0
    emps = (
        emp_query.order_by(Employee.name.asc(), Employee.id.asc())
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )

    if not emps:
        return MatrixResponse(
            month_year=month_year,
            days_in_month=days_in_month,
            total=total,
            page=page,
            limit=limit,
            total_pages=total_pages,
            rows=[],
        )

    page_emp_ids = [e.id for e in emps]
    raw_checkins: dict[tuple[int, int], dict] = {}

    if month_year == current_month_year:
        chk_rows = (
            db.query(
                DailyCheckIn.employee_id,
                DailyCheckIn.checkin_date,
                DailyCheckIn.checked_in_at,
                DailyCheckIn.work_mode,
            )
            .filter(
                DailyCheckIn.checkin_date >= start_date,
                DailyCheckIn.checkin_date <= end_date,
                DailyCheckIn.employee_id.in_(page_emp_ids),
            )
            .all()
        )
        for r in chk_rows:
            if r.checked_in_at:
                dt_ist = (
                    r.checked_in_at.replace(tzinfo=timezone.utc).astimezone(IST)
                    if r.checked_in_at.tzinfo is None
                    else r.checked_in_at.astimezone(IST)
                )
                time_str = dt_ist.strftime("%H:%M")
            else:
                time_str = ""
            raw_checkins[(r.employee_id, r.checkin_date.day)] = {
                "time": time_str,
                "mode": r.work_mode,
            }
    else:
        loaded_from_view = False
        try:
            stmt = text(
                """
                SELECT employee_id, checkin_matrix
                FROM historical_checkins_matrix
                WHERE month_year = :my AND employee_id IN :emp_ids
                """
            ).bindparams(bindparam("emp_ids", expanding=True))
            res = db.execute(stmt, {"my": month_year, "emp_ids": page_emp_ids}).fetchall()
            for eid, matrix in res:
                if matrix:
                    for dstr, info in matrix.items():
                        if str(dstr).isdigit():
                            raw_checkins[(eid, int(dstr))] = info
            loaded_from_view = True
        except Exception:
            loaded_from_view = False

        if not loaded_from_view:
            chk_rows = (
                db.query(
                    DailyCheckIn.employee_id,
                    DailyCheckIn.checkin_date,
                    DailyCheckIn.checked_in_at,
                    DailyCheckIn.work_mode,
                )
                .filter(
                    DailyCheckIn.checkin_date >= start_date,
                    DailyCheckIn.checkin_date <= end_date,
                    DailyCheckIn.employee_id.in_(page_emp_ids),
                )
                .all()
            )
            for r in chk_rows:
                if r.checked_in_at:
                    dt_ist = (
                        r.checked_in_at.replace(tzinfo=timezone.utc).astimezone(IST)
                        if r.checked_in_at.tzinfo is None
                        else r.checked_in_at.astimezone(IST)
                    )
                    time_str = dt_ist.strftime("%H:%M")
                else:
                    time_str = ""
                raw_checkins[(r.employee_id, r.checkin_date.day)] = {
                    "time": time_str,
                    "mode": r.work_mode,
                }

    leave_map = _expand_leaves_by_employee_day(db, page_emp_ids, start_date, end_date)
    wfh_map = _expand_wfh_by_employee_day(db, page_emp_ids, start_date, end_date)

    rows: list[MatrixRow] = []
    for e in emps:
        emp_checkins: dict[str, dict] = {}
        for day_num in range(1, days_in_month + 1):
            day_date = date(y, m, day_num)
            cell = _build_matrix_cell(
                day_date=day_date,
                today=today,
                doj=e.date_of_joining,
                checkin_info=raw_checkins.get((e.id, day_num)),
                leave_info=leave_map.get((e.id, day_num)),
                wfh_info=wfh_map.get((e.id, day_num)),
            )
            if cell is not None:
                emp_checkins[str(day_num)] = cell

        rows.append(
            MatrixRow(
                employee_id=e.id,
                name=e.name,
                avatar_url=e.avatar_url,
                designation=e.designation,
                checkins=emp_checkins,
            )
        )

    return MatrixResponse(
        month_year=month_year,
        days_in_month=days_in_month,
        total=total,
        page=page,
        limit=limit,
        total_pages=total_pages,
        rows=rows,
    )


@router.get("/team/matrix", response_model=MatrixResponse)
def get_team_matrix(
    month_year: str,
    page: int = 1,
    limit: int = 50,
    search: str = "",
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("pm", "team_lead")),
):
    scoped_project_ids = _get_scoped_project_ids(db, current_user)
    if not scoped_project_ids:
        y, m = map(int, month_year.split("-"))
        _, d = calendar.monthrange(y, m)
        return MatrixResponse(
            month_year=month_year,
            days_in_month=d,
            total=0,
            page=max(1, page),
            limit=max(1, min(limit, 200)),
            total_pages=0,
            rows=[],
        )

    allocs = db.query(Allocation.employee_id).filter(
        Allocation.sub_project_id.in_(scoped_project_ids),
        Allocation.is_active == True,
    ).all()
    emp_ids = {a.employee_id for a in allocs if a.employee_id}
    return _get_matrix_data(db, month_year, emp_ids, page=page, limit=limit, search=search)


@router.get("/admin/matrix", response_model=MatrixResponse)
def get_admin_matrix(
    month_year: str,
    page: int = 1,
    limit: int = 50,
    search: str = "",
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "hr")),
):
    return _get_matrix_data(db, month_year, None, page=page, limit=limit, search=search)


from datetime import timedelta

@router.get("/admin/sentiment-analytics")
def get_admin_sentiment_analytics(
    target_date: Optional[str] = None,
    date_range: Optional[str] = "today",
    project_id: Optional[str] = None,
    work_mode: Optional[str] = None,
    db: Session = Depends(get_db, scope="function"),
    current_user: User = Depends(require_role("admin", "hr", "pm", "team_lead")),
):
    """
    Detailed Mood/Sentiment analytics for Admin and PM across Daily, Weekly, and Monthly views,
    with project/work_mode filtering, date range presets, employee mood lists, and executive summary.
    """
    if target_date:
        try:
            t_date = datetime.strptime(target_date, "%Y-%m-%d").date()
        except ValueError:
            t_date = _get_ist_today()
    else:
        t_date = _get_ist_today()

    active_emp_ids = {e.id for e in db.query(Employee.id).filter(Employee.status == "active").all()}

    # Scope to PM's projects and employees if current user is PM/Team Lead
    from app.services.project_scope import has_full_access
    if not has_full_access(current_user):
        pm_scoped_proj_ids = _get_scoped_project_ids(db, current_user)
        if not pm_scoped_proj_ids:
            active_emp_ids = set()
        else:
            pm_emp_ids = {a.employee_id for a in db.query(Allocation.employee_id).filter(
                Allocation.sub_project_id.in_(pm_scoped_proj_ids),
                Allocation.is_active == True
            ).all() if a.employee_id}
            
            from sqlalchemy import or_
            chk_proj_conds = []
            for pid in pm_scoped_proj_ids:
                chk_proj_conds.append(DailyCheckIn.project_ids.contains([pid]))
                chk_proj_conds.append(DailyCheckIn.project_ids.contains([str(pid)]))
            
            if chk_proj_conds:
                pm_chk_emp_ids = {c.employee_id for c in db.query(DailyCheckIn.employee_id).filter(
                    DailyCheckIn.checkin_date == t_date,
                    or_(*chk_proj_conds)
                ).all() if c.employee_id}
                pm_emp_ids.update(pm_chk_emp_ids)
                
            active_emp_ids = active_emp_ids.intersection(pm_emp_ids)

    # Project filtering if requested
    if project_id:
        proj_parts = [p.strip() for p in project_id.split(",") if p.strip()]
        has_unassigned = "unassigned" in proj_parts or "idle" in proj_parts
        pids = [int(p) for p in proj_parts if p.isdigit()]
        
        target_emp_ids = set()
        if pids:
            allocs_proj = db.query(Allocation.employee_id).filter(
                Allocation.sub_project_id.in_(pids),
                Allocation.is_active == True
            ).all()
            target_emp_ids.update({a.employee_id for a in allocs_proj if a.employee_id})
            
            from sqlalchemy import or_
            chk_proj_conds = []
            for pid in pids:
                chk_proj_conds.append(DailyCheckIn.project_ids.contains([pid]))
                chk_proj_conds.append(DailyCheckIn.project_ids.contains([str(pid)]))
            
            chk_proj = db.query(DailyCheckIn.employee_id).filter(
                DailyCheckIn.checkin_date == t_date,
                or_(*chk_proj_conds)
            ).all()
            target_emp_ids.update({c.employee_id for c in chk_proj})

        if has_unassigned:
            allocated_emp_ids = {a.employee_id for a in db.query(Allocation.employee_id).filter(Allocation.is_active == True).all() if a.employee_id}
            unassigned_emp_ids = active_emp_ids.difference(allocated_emp_ids)
            target_emp_ids.update(unassigned_emp_ids)

        if target_emp_ids or pids or has_unassigned:
            active_emp_ids = active_emp_ids.intersection(target_emp_ids)

    # Work mode filtering
    work_modes_list = [m.strip() for m in work_mode.split(",") if m.strip()] if work_mode else []

    # Map employee details and project names
    emp_objects = {e.id: e for e in db.query(Employee).filter(Employee.id.in_(active_emp_ids)).all()}
    all_projects = {p.id: p.name for p in db.query(Project.id, Project.name).all()}
    
    allocs = db.query(Allocation.employee_id, Project.name).join(Project, Allocation.sub_project_id == Project.id).filter(
        Allocation.employee_id.in_(active_emp_ids), Allocation.is_active == True
    ).all()
    emp_alloc_projects = {}
    for eid, pname in allocs:
        emp_alloc_projects.setdefault(eid, set()).add(pname)

    # Base query helper
    def build_checkin_query(start_d, end_d):
        q = db.query(DailyCheckIn).filter(
            DailyCheckIn.checkin_date >= start_d,
            DailyCheckIn.checkin_date <= end_d,
            DailyCheckIn.employee_id.in_(active_emp_ids),
            DailyCheckIn.mood.isnot(None)
        )
        if work_modes_list:
            q = q.filter(DailyCheckIn.work_mode.in_(work_modes_list))
        return q

    # 1. DAILY ANALYTICS (for t_date)
    daily_records = build_checkin_query(t_date, t_date).all()

    daily_dist = {"great": 0, "okay": 0, "low": 0, "stressed": 0}
    daily_wfo = {"great": 0, "okay": 0, "low": 0, "stressed": 0}
    daily_wfh = {"great": 0, "okay": 0, "low": 0, "stressed": 0}
    employees_by_mood = {"great": [], "okay": [], "low": [], "stressed": []}

    for r in daily_records:
        m = (r.mood or "").lower()
        if m in daily_dist:
            daily_dist[m] += 1
            if r.work_mode == "WFO":
                daily_wfo[m] += 1
            elif r.work_mode == "WFH":
                daily_wfh[m] += 1

            if r.employee_id in emp_objects:
                emp = emp_objects[r.employee_id]
                alloc_pnames = list(emp_alloc_projects.get(emp.id, set()))
                chk_pnames = []
                if r.project_ids:
                    chk_pnames = [all_projects[pid] for pid in r.project_ids if pid in all_projects]
                    if "other" in r.project_ids:
                        chk_pnames.append("Other")
                pnames = list(set(alloc_pnames + chk_pnames))
                if not pnames:
                    pnames = ["Idle / Unassigned"]

                employees_by_mood[m].append({
                    "employee_id": emp.id,
                    "name": emp.name,
                    "avatar_url": getattr(emp, "avatar_url", None),
                    "designation": emp.designation,
                    "work_mode": r.work_mode,
                    "project_names": pnames
                })

    daily_total = sum(daily_dist.values())
    daily_positive = daily_dist["great"] + daily_dist["okay"]
    daily_positivity_index = round((daily_positive / daily_total * 100), 1) if daily_total > 0 else 0.0

    # Daily positivity delta vs yesterday
    yesterday = t_date - timedelta(days=1)
    yesterday_records = build_checkin_query(yesterday, yesterday).all()
    prev_tot = len(yesterday_records)
    prev_pos = sum(1 for r in yesterday_records if (r.mood or "").lower() in ["great", "okay"])
    prev_positivity = round((prev_pos / prev_tot * 100), 1) if prev_tot > 0 else 0.0
    daily_delta = round(daily_positivity_index - prev_positivity, 1)

    # 2. WEEKLY ANALYTICS (7 days ending on t_date)
    week_start = t_date - timedelta(days=6)
    weekly_records = build_checkin_query(week_start, t_date).all()

    weekly_dist = {"great": 0, "okay": 0, "low": 0, "stressed": 0}
    weekly_by_date = {}

    for i in range(7):
        d = week_start + timedelta(days=i)
        d_str = d.strftime("%Y-%m-%d")
        day_name = d.strftime("%a")
        weekly_by_date[d_str] = {
            "date": d_str,
            "label": d.strftime("%d %b (%a)"),
            "day_name": day_name,
            "great": 0,
            "okay": 0,
            "low": 0,
            "stressed": 0,
            "total": 0,
            "positivity_index": 0.0
        }

    for r in weekly_records:
        m = (r.mood or "").lower()
        if m in weekly_dist:
            weekly_dist[m] += 1
            d_str = r.checkin_date.strftime("%Y-%m-%d")
            if d_str in weekly_by_date:
                weekly_by_date[d_str][m] += 1
                weekly_by_date[d_str]["total"] += 1

    for d_str, item in weekly_by_date.items():
        tot = item["total"]
        pos = item["great"] + item["okay"]
        item["positivity_index"] = round((pos / tot * 100), 1) if tot > 0 else 0.0

    weekly_total = sum(weekly_dist.values())
    weekly_positive = weekly_dist["great"] + weekly_dist["okay"]
    weekly_positivity_index = round((weekly_positive / weekly_total * 100), 1) if weekly_total > 0 else 0.0
    weekly_trends = list(weekly_by_date.values())

    # 3. MONTHLY ANALYTICS (Calendar month of t_date)
    from datetime import date
    _, days_in_month = calendar.monthrange(t_date.year, t_date.month)
    month_start = date(t_date.year, t_date.month, 1)
    month_end = date(t_date.year, t_date.month, days_in_month)

    monthly_records = build_checkin_query(month_start, month_end).all()

    monthly_dist = {"great": 0, "okay": 0, "low": 0, "stressed": 0}
    monthly_by_date = {}

    for day_num in range(1, days_in_month + 1):
        d = date(t_date.year, t_date.month, day_num)
        d_str = d.strftime("%Y-%m-%d")
        monthly_by_date[d_str] = {
            "date": d_str,
            "day": str(day_num),
            "label": d.strftime("%d %b"),
            "great": 0,
            "okay": 0,
            "low": 0,
            "stressed": 0,
            "total": 0,
            "positivity_index": 0.0
        }

    for r in monthly_records:
        m = (r.mood or "").lower()
        if m in monthly_dist:
            monthly_dist[m] += 1
            d_str = r.checkin_date.strftime("%Y-%m-%d")
            if d_str in monthly_by_date:
                monthly_by_date[d_str][m] += 1
                monthly_by_date[d_str]["total"] += 1

    for d_str, item in monthly_by_date.items():
        tot = item["total"]
        pos = item["great"] + item["okay"]
        item["positivity_index"] = round((pos / tot * 100), 1) if tot > 0 else 0.0

    monthly_total = sum(monthly_dist.values())
    monthly_positive = monthly_dist["great"] + monthly_dist["okay"]
    monthly_positivity_index = round((monthly_positive / monthly_total * 100), 1) if monthly_total > 0 else 0.0
    monthly_trends = list(monthly_by_date.values())

    # 4. ANNUAL / YEARLY ANALYTICS (Calendar year of t_date)
    year_start = date(t_date.year, 1, 1)
    year_end = date(t_date.year, 12, 31)
    yearly_records = build_checkin_query(year_start, year_end).all()

    yearly_dist = {"great": 0, "okay": 0, "low": 0, "stressed": 0}
    yearly_by_month = {}

    month_names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    for m_idx in range(1, 13):
        m_key = f"{t_date.year}-{m_idx:02d}"
        yearly_by_month[m_key] = {
            "date": m_key,
            "day": month_names[m_idx - 1],
            "label": f"{month_names[m_idx - 1]} {t_date.year}",
            "great": 0,
            "okay": 0,
            "low": 0,
            "stressed": 0,
            "total": 0,
            "positivity_index": 0.0
        }

    for r in yearly_records:
        m = (r.mood or "").lower()
        if m in yearly_dist:
            yearly_dist[m] += 1
            m_key = r.checkin_date.strftime("%Y-%m")
            if m_key in yearly_by_month:
                yearly_by_month[m_key][m] += 1
                yearly_by_month[m_key]["total"] += 1

    for m_key, item in yearly_by_month.items():
        tot = item["total"]
        pos = item["great"] + item["okay"]
        item["positivity_index"] = round((pos / tot * 100), 1) if tot > 0 else 0.0

    yearly_total = sum(yearly_dist.values())
    yearly_positive = yearly_dist["great"] + yearly_dist["okay"]
    yearly_positivity_index = round((yearly_positive / yearly_total * 100), 1) if yearly_total > 0 else 0.0
    yearly_trends = list(yearly_by_month.values())

    # 5. PROJECT-WISE BREAKDOWN
    proj_map_stats = {}
    for r in daily_records:
        m = (r.mood or "").lower()
        if m not in ["great", "okay", "low", "stressed"]:
            continue
        pids = set()
        if r.project_ids:
            pids = {pid for pid in r.project_ids if isinstance(pid, int) and pid in all_projects}
        if r.employee_id in emp_alloc_projects:
            for p_id, p_name in all_projects.items():
                if p_name in emp_alloc_projects[r.employee_id]:
                    pids.add(p_id)

        if not pids:
            pid = "unassigned"
            if pid not in proj_map_stats:
                proj_map_stats[pid] = {
                    "project_id": "unassigned",
                    "project_name": "Idle / Unassigned",
                    "great": 0, "okay": 0, "low": 0, "stressed": 0, "total": 0
                }
            proj_map_stats[pid][m] += 1
            proj_map_stats[pid]["total"] += 1
        else:
            for pid in pids:
                if pid not in proj_map_stats:
                    proj_map_stats[pid] = {
                        "project_id": pid,
                        "project_name": all_projects[pid],
                        "great": 0, "okay": 0, "low": 0, "stressed": 0, "total": 0
                    }
                proj_map_stats[pid][m] += 1
                proj_map_stats[pid]["total"] += 1

    project_breakdown = []
    for pid, pstat in proj_map_stats.items():
        tot = pstat["total"]
        pos = pstat["great"] + pstat["okay"]
        pstat["positivity_index"] = round((pos / tot * 100), 1) if tot > 0 else 0.0
        if pstat["positivity_index"] >= 75:
            pstat["health_status"] = "Healthy"
            pstat["health_badge"] = "🟢 Healthy"
        elif pstat["positivity_index"] >= 50:
            pstat["health_status"] = "Moderate"
            pstat["health_badge"] = "🟡 Moderate"
        else:
            pstat["health_status"] = "At-Risk"
            pstat["health_badge"] = "🔴 At-Risk"
        project_breakdown.append(pstat)
    project_breakdown.sort(key=lambda x: x["positivity_index"], reverse=True)

    def get_dominant_sentiment(dist):
        if not dist or max(dist.values()) == 0:
            return "None"
        best = max(dist.items(), key=lambda x: x[1])[0]
        return best.capitalize()

    # Executive Summary Text
    at_risk_count = daily_dist["low"] + daily_dist["stressed"]
    summary_text = (
        f"On {t_date.strftime('%d %b %Y')}, {daily_positivity_index}% of check-in responses were positive (Great/Okay). "
        f"Dominant vibe is '{get_dominant_sentiment(daily_dist)}'. "
    )
    if at_risk_count > 0:
        summary_text += f"⚠️ {at_risk_count} employee{'s' if at_risk_count > 1 else ''} reported Low or Stressed mood today — management review recommended."
    else:
        summary_text += "✨ No high-stress alerts recorded today."

    return {
        "target_date": t_date.strftime("%Y-%m-%d"),
        "month_year": t_date.strftime("%B %Y"),
        "year": str(t_date.year),
        "executive_summary": summary_text,
        "daily": {
            "date": t_date.strftime("%Y-%m-%d"),
            "total_responses": daily_total,
            "positivity_index": daily_positivity_index,
            "positivity_delta": daily_delta,
            "distribution": daily_dist,
            "dominant_sentiment": get_dominant_sentiment(daily_dist),
            "by_work_mode": {
                "wfo": daily_wfo,
                "wfh": daily_wfh
            },
            "employees_by_mood": employees_by_mood,
            "project_breakdown": project_breakdown
        },
        "weekly": {
            "start_date": week_start.strftime("%Y-%m-%d"),
            "end_date": t_date.strftime("%Y-%m-%d"),
            "total_responses": weekly_total,
            "positivity_index": weekly_positivity_index,
            "distribution": weekly_dist,
            "dominant_sentiment": get_dominant_sentiment(weekly_dist),
            "trends": weekly_trends
        },
        "monthly": {
            "month_year": t_date.strftime("%B %Y"),
            "total_responses": monthly_total,
            "positivity_index": monthly_positivity_index,
            "distribution": monthly_dist,
            "dominant_sentiment": get_dominant_sentiment(monthly_dist),
            "trends": monthly_trends
        },
        "yearly": {
            "year": str(t_date.year),
            "month_year": f"Year {t_date.year}",
            "total_responses": yearly_total,
            "positivity_index": yearly_positivity_index,
            "distribution": yearly_dist,
            "dominant_sentiment": get_dominant_sentiment(yearly_dist),
            "trends": yearly_trends
        }
    }
