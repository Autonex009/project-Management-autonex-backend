import logging
import os
from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler  # type: ignore

from app.db.database import SessionLocal
from app.services.hiring_sync_service import run_sync
from app.services.encord_sync_service import run_sync as run_encord_sync
from app.services.badge_award_jobs import (
    run_weekly_badge_job,
    run_monthly_badge_job,
    run_tenure_and_yearly_job,
)

logger = logging.getLogger(__name__)


def _onboarding_day5_check() -> None:
    """Daily job: flip any pipeline record to 'day_5_pending' when 5+ days have
    elapsed since the candidate clicked 'Accept & Start'."""
    from app.models.onboarding_pipeline import OnboardingPipeline
    db = SessionLocal()
    try:
        today = datetime.now().date()
        records = db.query(OnboardingPipeline).filter(
            OnboardingPipeline.status == "in_progress",
            OnboardingPipeline.expected_eval_date <= today,
        ).all()
        for record in records:
            record.status = "day_5_pending"
        if records:
            db.commit()
            logger.info("[scheduler] Onboarding Day-5 check: escalated %d candidate(s)", len(records))
        else:
            logger.info("[scheduler] Onboarding Day-5 check: no candidates to escalate")
    except Exception as exc:
        logger.error("[scheduler] Onboarding Day-5 check failed: %s", exc)
    finally:
        db.close()

from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from app.db.database import engine
from zoneinfo import ZoneInfo

jobstores = {
    'default': SQLAlchemyJobStore(engine=engine)
}
job_defaults = {
    'misfire_grace_time': 24 * 60 * 60  # Catch up on jobs missed by up to 24 hours
}

_scheduler = BackgroundScheduler(
    jobstores=jobstores,
    job_defaults=job_defaults,
    timezone="Asia/Kolkata"
)

# Encord analytics are pulled once a day, at end of day. Hour is 24h local time
# (default 23:30). Upsert makes the pull idempotent if re-run.
ENCORD_SYNC_HOUR = int(os.getenv("ENCORD_SYNC_HOUR", "23"))
ENCORD_SYNC_MINUTE = int(os.getenv("ENCORD_SYNC_MINUTE", "30"))


# Daily check-in reminders — early morning & mid-morning nudge to whoever hasn't checked in yet,
# then a later nudge to PMs/leads who still have unconfirmed check-ins. Weekdays
# only. Hours are 24h local time.
EARLY_CHECKIN_REMINDER_HOUR = int(os.getenv("EARLY_CHECKIN_REMINDER_HOUR", "8"))
EARLY_CHECKIN_REMINDER_MINUTE = int(os.getenv("EARLY_CHECKIN_REMINDER_MINUTE", "45"))
CHECKIN_REMINDER_HOUR = int(os.getenv("CHECKIN_REMINDER_HOUR", "10"))
CHECKIN_REMINDER_MINUTE = int(os.getenv("CHECKIN_REMINDER_MINUTE", "0"))
PM_CONFIRM_REMINDER_HOUR = int(os.getenv("PM_CONFIRM_REMINDER_HOUR", "12"))
PM_CONFIRM_REMINDER_MINUTE = int(os.getenv("PM_CONFIRM_REMINDER_MINUTE", "0"))
LATE_WARNING_HOUR = int(os.getenv("LATE_WARNING_HOUR", "10"))
LATE_WARNING_MINUTE = int(os.getenv("LATE_WARNING_MINUTE", "45"))
ADMIN_REPORT_HOUR = int(os.getenv("ADMIN_REPORT_HOUR", "11"))
ADMIN_REPORT_MINUTE = int(os.getenv("ADMIN_REPORT_MINUTE", "10"))
EVENING_REPORT_HOUR = int(os.getenv("EVENING_REPORT_HOUR", "18"))
EVENING_REPORT_MINUTE = int(os.getenv("EVENING_REPORT_MINUTE", "30"))
LATE_CHECKIN_CHANNEL_ID = os.getenv("LATE_CHECKIN_CHANNEL_ID", "C0BV91K4PD5")

# Onboarding checks
ONBOARDING_DAY5_CHECK_HOUR = int(os.getenv("ONBOARDING_DAY5_CHECK_HOUR", "10"))
ONBOARDING_DAY5_CHECK_MINUTE = int(os.getenv("ONBOARDING_DAY5_CHECK_MINUTE", "0"))

# Database maintenance jobs
REFRESH_MATRIX_HOUR = int(os.getenv("REFRESH_MATRIX_HOUR", "0"))
REFRESH_MATRIX_MINUTE = int(os.getenv("REFRESH_MATRIX_MINUTE", "5"))

CREATE_PARTITION_HOUR = int(os.getenv("CREATE_PARTITION_HOUR", "2"))
CREATE_PARTITION_MINUTE = int(os.getenv("CREATE_PARTITION_MINUTE", "0"))

PURGE_TOKENS_HOUR = int(os.getenv("PURGE_TOKENS_HOUR", "3"))
PURGE_TOKENS_MINUTE = int(os.getenv("PURGE_TOKENS_MINUTE", "0"))

# Hiring sync interval
HIRING_SYNC_INTERVAL_HOURS = int(os.getenv("HIRING_SYNC_INTERVAL_HOURS", "12"))

# Checkin Lunch
LUNCH_REPORT_HOUR = int(os.getenv("LUNCH_REPORT_HOUR", "11"))
LUNCH_REPORT_MINUTE = int(os.getenv("LUNCH_REPORT_MINUTE", "0"))
LUNCH_REPORT_SECOND_HOUR = int(os.getenv("LUNCH_REPORT_SECOND_HOUR", "12"))
LUNCH_REPORT_SECOND_MINUTE = int(os.getenv("LUNCH_REPORT_SECOND_MINUTE", "0"))
LUNCH_REPORT_PRIMARY_EMAIL = os.getenv("LUNCH_REPORT_PRIMARY_EMAIL", "jadhavashish061@gmail.com")
LUNCH_REPORT_FALLBACK_EMAIL = os.getenv("LUNCH_REPORT_FALLBACK_EMAIL", "kisanjena40@gmail.com")
# Temporarily disable daily lunch order email to the 2 Gmail recipients (set LUNCH_REPORT_EMAIL_ENABLED=true to re-enable)
LUNCH_REPORT_EMAIL_ENABLED = os.getenv("LUNCH_REPORT_EMAIL_ENABLED", "false").lower() == "true"

# Internship lifecycle alert — run once per day (default 9:00 AM IST)
INTERNSHIP_ALERT_HOUR = int(os.getenv("INTERNSHIP_ALERT_HOUR", "9"))
INTERNSHIP_ALERT_MINUTE = int(os.getenv("INTERNSHIP_ALERT_MINUTE", "0"))

# Monthly work model auto-sync — 1st of every month (default 00:15 AM IST)
MONTHLY_WORK_MODEL_HOUR = int(os.getenv("MONTHLY_WORK_MODEL_HOUR", "0"))
MONTHLY_WORK_MODEL_MINUTE = int(os.getenv("MONTHLY_WORK_MODEL_MINUTE", "15"))

# Daily Annotation Project Report — every day at 10:00 AM IST (Mon-Sun)
DAILY_PROJECT_REPORT_HOUR = int(os.getenv("DAILY_PROJECT_REPORT_HOUR", "10"))
DAILY_PROJECT_REPORT_MINUTE = int(os.getenv("DAILY_PROJECT_REPORT_MINUTE", "0"))
DAILY_PROJECT_REPORT_CHANNEL_ID = os.getenv("DAILY_PROJECT_REPORT_CHANNEL_ID", "C0BQX541CNT")

# Temporarily disable daily Slack leaderboard posting (set SLACK_LEADERBOARD_ENABLED=true to re-enable)
SLACK_LEADERBOARD_ENABLED = os.getenv("SLACK_LEADERBOARD_ENABLED", "false").lower() == "true"


def _scheduled_hiring_sync() -> None:
    db = SessionLocal()
    try:
        result = run_sync(db)
        logger.info(
            "[scheduler] Hiring sync complete — imported=%s skipped=%s errors=%s",
            result["imported"], result["skipped"], result["errors"],
        )
    except Exception as exc:
        logger.error("[scheduler] Hiring sync failed: %s", exc)
    finally:
        db.close()


def _scheduled_encord_sync() -> None:
    db = SessionLocal()
    try:
        now = datetime.now()
        start = (now - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        result = run_encord_sync(db, start=start, end=now)
        logger.info(
            "[scheduler] Encord sync complete",
        )

        # Post-sync fallback calculation for weekend compensation
        try:
            from app.services.weekly_compensation_service import sync_encord_weekly_compensation_fallback
            sync_encord_weekly_compensation_fallback(db, target_date=now.date())
            sync_encord_weekly_compensation_fallback(db, target_date=(now - timedelta(days=1)).date())
            db.commit()
        except Exception as wc_exc:
            logger.error("[scheduler] Weekly compensation telemetry fallback failed: %s", wc_exc)
        
        # --- NEW CODE ADDED: SLACK LEADERBOARD ---
        if not SLACK_LEADERBOARD_ENABLED:
            logger.info("[scheduler] Slack leaderboard posting is temporarily disabled.")
        else:
            from app.models.encord_analytics import EncordDailyTimeSpent
            from app.api.analytics import is_autonex_email, _names_for, _hours
            from app.services.slack_service import send_channel_message
            from collections import defaultdict
            
            today = now.date()
            
            def get_top_users(db_session, start_date, end_date, limit=10):
                rows = db_session.query(EncordDailyTimeSpent).filter(
                    EncordDailyTimeSpent.metric_date >= start_date,
                    EncordDailyTimeSpent.metric_date <= end_date,
                ).all()
                user_seconds = defaultdict(int)
                for r in rows:
                    if is_autonex_email(r.user_email):
                        user_seconds[r.user_email] += (r.time_spent_seconds or 0)
                name_by_email = _names_for(db_session, user_seconds.keys())
                top = [
                    {"user_email": u, "employee_name": name_by_email.get(u), "hours": _hours(s)}
                    for u, s in sorted(user_seconds.items(), key=lambda kv: kv[1], reverse=True)
                ]
                return top[:limit]
            
            # Monthly Top 10
            month_start = today.replace(day=1)
            monthly_users = get_top_users(db, month_start, today)
            
            # Weekly Top 10 (Last 7 Days)
            # Weekly Top 10 (Current Calendar Week: Monday to Today)
            week_start = today - timedelta(days=today.weekday()) # Monday
            weekly_users = get_top_users(db, week_start, today)
            
            # Daily Top 10 (Today)
            yesterday = today - timedelta(days=1)
            daily_users = get_top_users(db, yesterday, yesterday)
            
            def users_to_table_rows(users):
                def make_cell(text):
                    return {"type": "raw_text", "text": str(text)}

                rows = [[make_cell("Rank"), make_cell("Employee Name"), make_cell("Hours")]]
                medals = ["🥇", "🥈", "🥉"]
                for index, user in enumerate(users):
                    if index < 3:
                        rank = medals[index]
                    else:
                        rank = str(index + 1)
                        
                    name = user.get("employee_name") or user.get("user_email") or "Unknown"
                    hours = f"{user.get('hours', 0)}h"
                    
                    rows.append([make_cell(rank), make_cell(name), make_cell(hours)])
                
                if len(rows) == 1:
                    rows.append([make_cell("-"), make_cell("No data available"), make_cell("-")])
                    
                return rows

            display_date = yesterday.strftime("%d %b")
            
            blocks = [
                {
                    "type": "header",
                    "text": {
                        "type": "plain_text",
                        "text": f"Autonex Leaderboard Update as of {display_date}",
                        "emoji": True
                    }
                },
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": "*Monthly Top 10*"
                    }
                },
                {
                    "type": "table",
                    "rows": users_to_table_rows(monthly_users),
                    "column_settings": [
                        {"align": "center"},
                        {"align": "left", "is_wrapped": True},
                        {"align": "right"}
                    ]
                },
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": "*Weekly Top 10 (This Week)*"
                    }
                },
                {
                    "type": "table",
                    "rows": users_to_table_rows(weekly_users),
                    "column_settings": [
                        {"align": "center"},
                        {"align": "left", "is_wrapped": True},
                        {"align": "right"}
                    ]
                },
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": "*Daily Top 10 (Previous Day)*"
                    }
                },
                {
                    "type": "table",
                    "rows": users_to_table_rows(daily_users),
                    "column_settings": [
                        {"align": "center"},
                        {"align": "left", "is_wrapped": True},
                        {"align": "right"}
                    ]
                }
            ]
            
            send_channel_message(
                channel="#encord-leaderboard",
                text="Autonex Leaderboard Update",
                blocks=blocks
            )
            logger.info("[scheduler] Successfully posted daily leaderboard to Slack.")
            
    except Exception as exc:
        logger.error("[scheduler] Encord sync failed: %s", exc)
    finally:
        db.close()


def _collect_pending_checkin_targets() -> "list[dict] | None":
    """Who still needs a check-in nudge today — resolved with a short-lived session.

    Returns ``None`` when today is a weekend or fixed holiday (caller logs its own
    skip message), otherwise a list of plain dicts.

    The DB connection is released before the caller starts talking to Slack. The
    send loop sleeps ~1.5s per employee (and up to the full retry-after on a 429),
    so holding a pooled connection across it pinned one of the pool's few slots for
    minutes at a time and starved request handlers — the cause of the
    ``QueuePool limit of size 3 overflow 5 reached`` timeouts.
    """
    from app.utils.business_time import today_ist
    from app.constants.leave_types import is_fixed_holiday, is_weekend
    from app.models.employee import Employee
    from app.models.leave import Leave
    from app.models.daily_checkin import DailyCheckIn
    from app.services.slack_service import try_get_or_cache_employee_slack_user_id
    from sqlalchemy import not_

    today = today_ist()
    if is_weekend(today) or is_fixed_holiday(today):
        return None

    db = SessionLocal()
    try:
        checked_in_query = db.query(DailyCheckIn.employee_id).filter(
            DailyCheckIn.checkin_date == today
        )
        on_leave_query = db.query(Leave.employee_id).filter(
            Leave.status == "approved",
            Leave.start_date <= today,
            Leave.end_date >= today,
        )

        employees = db.query(Employee).filter(
            Employee.status == "active",
            not_(Employee.id.in_(checked_in_query)),
            not_(Employee.id.in_(on_leave_query))
        ).all()

        targets = []
        for employee in employees:
            # Returns the cached employee.slack_user_id without any network call in
            # the steady state; only an employee whose id has never been resolved
            # costs a Slack lookup here.
            slack_id = try_get_or_cache_employee_slack_user_id(db, employee)
            if not slack_id:
                continue
            targets.append({
                "id": employee.id,
                "name": employee.name,
                "email": employee.email,
                "slack_id": slack_id,
            })
        return targets
    finally:
        db.close()


def _scheduled_checkin_reminders() -> None:
    """Nudge every active employee who hasn't checked in yet today."""
    from app.services.slack_service import (
        SlackRateLimitError,
        try_send_checkin_reminder_message,
        record_today_slack_reminder,
    )
    import time

    try:
        targets = _collect_pending_checkin_targets()
        if targets is None:
            logger.info("[scheduler] Skipping check-in reminders because today is a weekend or holiday.")
            return

        # No DB session is held below — every call here is Slack I/O or a sleep.
        sent = 0
        for target in targets:
            try:
                ts, channel_id = try_send_checkin_reminder_message(
                    employee_slack_user_id=target["slack_id"], employee_name=target["name"]
                )
                if ts and channel_id:
                    sent += 1
                    record_today_slack_reminder(target["id"], channel_id, ts)
                    time.sleep(1.5)  # Base sleep to avoid rate limits
            except SlackRateLimitError as exc:
                logger.warning("[scheduler] Rate limit hit sending reminder to %s, sleeping %s seconds...", target["email"], exc.retry_after_seconds)
                time.sleep(exc.retry_after_seconds)
            except Exception as exc:
                logger.error("[scheduler] Failed sending checkin reminder to %s: %s", target["email"], exc)

        logger.info("[scheduler] Check-in reminders sent to %s employee(s)", sent)
    except Exception as exc:
        logger.error("[scheduler] Check-in reminder job failed: %s", exc)


def _refresh_materialized_view() -> None:
    """Refresh the historical checkins materialized view on the 1st of the month."""
    db = SessionLocal()
    try:
        from sqlalchemy import text
        # CONCURRENTLY requires a unique index, which we added in the migration
        db.execute(text("REFRESH MATERIALIZED VIEW CONCURRENTLY historical_checkins_matrix"))
        db.commit()
        logger.info("[scheduler] Refreshed historical_checkins_matrix materialized view")
    except Exception as exc:
        logger.error("[scheduler] Failed to refresh materialized view: %s", exc)
    finally:
        db.close()


def _create_next_month_partition() -> None:
    """Create the partition for the upcoming month for the daily_checkins table."""
    db = SessionLocal()
    try:
        from sqlalchemy import text
        
        now = datetime.now()
        # Calculate next month and year
        next_month_val = now.month + 1 if now.month < 12 else 1
        next_year_val = now.year if now.month < 12 else now.year + 1
        
        table_name = f"daily_checkins_{next_year_val}_{next_month_val:02d}"
        start_date = f"{next_year_val}-{next_month_val:02d}-01"
        
        # Calculate end_date (1st of the month after next)
        after_next_month_val = next_month_val + 1 if next_month_val < 12 else 1
        after_next_year_val = next_year_val if next_month_val < 12 else next_year_val + 1
        end_date = f"{after_next_year_val}-{after_next_month_val:02d}-01"
        
        sql = f"""
            CREATE TABLE IF NOT EXISTS {table_name} 
            PARTITION OF daily_checkins 
            FOR VALUES FROM ('{start_date}') TO ('{end_date}')
        """
        db.execute(text(sql))
        db.commit()
        logger.info("[scheduler] Created next month partition: %s", table_name)
    except Exception as exc:
        logger.error("[scheduler] Failed to create partition: %s", exc)
    finally:
        db.close()


def _scheduled_purge_expired_tokens() -> None:
    """Daily database maintenance: Purge dead/expired refresh tokens.

    Adheres strictly to the 20ms connection pool budget:
    - Zero external network I/O or sleeps while holding the session.
    - Leverages idx_refresh_tokens_expires_at for sub-5ms index range scan.
    - Strict try...finally guarantees immediate connection release back to SQLAlchemy pool.
    """
    from app.models.user import RefreshToken

    db = SessionLocal()
    try:
        now = datetime.utcnow()
        deleted_count = (
            db.query(RefreshToken)
            .filter(RefreshToken.expires_at < now)
            .delete(synchronize_session=False)
        )
        db.commit()
        if deleted_count > 0:
            logger.info("[scheduler] Token maintenance: purged %d expired refresh token(s)", deleted_count)
    except Exception as exc:
        db.rollback()
        logger.error("[scheduler] Token maintenance failed: %s", exc)
    finally:
        db.close()


def _collect_pm_confirm_targets() -> "list[dict] | None":
    """Stage 1: Pure DB Work. Query data and release session in < 25ms."""
    from app.utils.business_time import today_ist
    from app.constants.leave_types import is_fixed_holiday, is_weekend
    from app.models.user import User
    from app.models.employee import Employee
    from app.models.daily_checkin import DailyCheckIn
    from app.models.allocation import Allocation
    from app.api.checkins import _get_scoped_project_ids
    from app.services.slack_service import try_get_or_cache_employee_slack_user_id

    today = today_ist()
    if is_weekend(today) or is_fixed_holiday(today):
        logger.info("[scheduler] Skipping PM confirm reminders because today is a weekend or holiday.")
        return None

    db = SessionLocal()
    try:
        pm_users = (
            db.query(User)
            .filter(User.role.in_(["pm", "team_lead"]), User.employee_id.isnot(None))
            .all()
        )

        all_today_checkins = db.query(
            DailyCheckIn.employee_id, 
            DailyCheckIn.project_ids, 
            DailyCheckIn.pm_confirmed_at
        ).filter(
            DailyCheckIn.checkin_date == today
        ).all()
        
        all_active_allocations = db.query(
            Allocation.employee_id, 
            Allocation.sub_project_id
        ).filter(
            Allocation.is_active == True
        ).all()

        targets = []
        for pm_user in pm_users:
            scoped_project_ids = _get_scoped_project_ids(db, pm_user)
            if not scoped_project_ids:
                continue
                
            allocated_emp_ids = {
                a.employee_id for a in all_active_allocations 
                if a.employee_id and a.sub_project_id in scoped_project_ids
            }
            
            checked_in_emp_ids = set()
            for c in all_today_checkins:
                if set(c.project_ids or []).intersection(scoped_project_ids):
                    checked_in_emp_ids.add(c.employee_id)
                    
            visible_emp_ids = allocated_emp_ids.union(checked_in_emp_ids)
            if not visible_emp_ids:
                continue
                
            pending = sum(
                1 for c in all_today_checkins 
                if c.employee_id in visible_emp_ids and c.pm_confirmed_at is None
            )
            
            if pending == 0:
                continue

            pm_employee = db.query(Employee).filter(Employee.id == pm_user.employee_id).first()
            if not pm_employee:
                continue
            
            slack_id = try_get_or_cache_employee_slack_user_id(db, pm_employee)
            if not slack_id:
                continue
            
            targets.append({
                "slack_id": slack_id,
                "pm_name": pm_employee.name,
                "pending_count": pending,
            })
        return targets
    finally:
        db.close()


def _scheduled_pm_confirm_reminders() -> None:
    """Stage 2: Pure Network I/O. Sends Slack messages with ZERO DB connections held."""
    from app.services.slack_service import (
        SlackRateLimitError,
        try_send_pm_confirm_reminder_message,
    )
    import time

    try:
        targets = _collect_pm_confirm_targets()
        if not targets:
            return

        sent = 0
        for target in targets:
            try:
                if try_send_pm_confirm_reminder_message(
                    pm_slack_user_id=target["slack_id"],
                    pm_name=target["pm_name"],
                    pending_count=target["pending_count"],
                ):
                    sent += 1
                    time.sleep(1.5)  # ✅ Safe: No DB connection is held!
            except SlackRateLimitError as exc:
                logger.warning("[scheduler] Rate limit hit sending PM reminder, sleeping %s seconds...", exc.retry_after_seconds)
                time.sleep(exc.retry_after_seconds)
            except Exception as exc:
                logger.error("[scheduler] Failed sending PM reminder: %s", exc)

        logger.info("[scheduler] PM confirm reminders sent to %s manager(s)", sent)
    except Exception as exc:
        logger.error("[scheduler] PM confirm reminder job failed: %s", exc)


def _scheduled_late_warning() -> None:
    """Nudge active employees who still haven't checked in by the late warning time."""
    from app.services.slack_service import (
        try_send_late_warning_message,
        record_today_slack_reminder,
    )
    import time

    try:
        targets = _collect_pending_checkin_targets()
        if targets is None:
            logger.info("[scheduler] Skipping late warning because today is a weekend or holiday.")
            return

        # No DB session is held below — every call here is Slack I/O or a sleep.
        sent = 0
        for target in targets:
            try:
                ts, channel_id = try_send_late_warning_message(
                    employee_slack_user_id=target["slack_id"], employee_name=target["name"]
                )
                if ts and channel_id:
                    sent += 1
                    record_today_slack_reminder(target["id"], channel_id, ts)
                    time.sleep(1.5)
            except Exception as exc:
                if "429" in str(exc) or "rate" in str(exc).lower():
                    time.sleep(10)
                else:
                    logger.error("[scheduler] Failed sending late warning to %s: %s", target["email"], exc)

        logger.info("[scheduler] Late check-in warnings sent to %s employee(s)", sent)
    except Exception as exc:
        logger.error("[scheduler] Late warning job failed: %s", exc)


def _scheduled_admin_report() -> None:
    """Compile and send a list of all active employees who missed the final check-in deadline."""
    db = SessionLocal()
    try:
        from app.utils.business_time import today_ist
        from app.constants.leave_types import is_fixed_holiday, is_weekend
        from app.services.slack_service import try_send_admin_late_list
        from app.services.stats_engine import _generate_admin_report_payload

        today = today_ist()

        if is_weekend(today) or is_fixed_holiday(today):
            logger.info("[scheduler] Skipping admin report because today is a weekend or holiday.")
            return

        # 1. Generate stats payload via the new Stats Engine
        stats_payload = _generate_admin_report_payload(db, target_date=today)

        if stats_payload["late_list"] or stats_payload["pending_list"]:
            try_send_admin_late_list(
                channel_id=LATE_CHECKIN_CHANNEL_ID,
                stats_payload=stats_payload
            )
            logger.info("[scheduler] Sent admin report (Late: %s, Pending: %s)", len(stats_payload["late_list"]), len(stats_payload["pending_list"]))
        else:
            logger.info("[scheduler] No late or pending check-ins today! Admin report skipped.")

    except Exception as exc:
        logger.error("[scheduler] Admin report job failed: %s", exc)
    finally:
        db.close()


def _scheduled_evening_report() -> None:
    """Compile and send the final end-of-day check-in summary."""
    db = SessionLocal()
    try:
        from app.utils.business_time import today_ist
        from app.constants.leave_types import is_fixed_holiday, is_weekend
        from app.services.slack_service import try_send_admin_late_list
        from app.services.stats_engine import _generate_admin_report_payload

        today = today_ist()

        if is_weekend(today) or is_fixed_holiday(today):
            logger.info("[scheduler] Skipping evening report because today is a weekend or holiday.")
            return

        # Use the same Stats Engine
        stats_payload = _generate_admin_report_payload(db, target_date=today)

        try_send_admin_late_list(
            channel_id=LATE_CHECKIN_CHANNEL_ID,
            stats_payload=stats_payload
        )
        logger.info("[scheduler] Sent evening check-in summary report.")

    except Exception as exc:
        logger.error("[scheduler] Evening report job failed: %s", exc)
    finally:
        db.close()


def _check_internship_endings() -> None:
    """Daily job: fire 30d, 7d and 0d alerts for interns whose internship_end_date
    is approaching or has arrived today.

    For each match:
      - Creates an in-app Notification for every HR / admin user.
      - Sends an email alert to the intern themselves.
    Failures per-employee are logged and swallowed so one bad record never
    blocks the rest.
    """
    from datetime import date
    from app.models.employee import Employee
    from sqlalchemy import or_, update
    from app.models.user import User
    from app.models.notification import Notification
    from app.constants.leave_types import is_intern_or_contractor
    from app.services.email_service import try_send_internship_ending_alert

    ALERT_DAYS = [0, 7, 30]

    db = SessionLocal()
    try:
        today = date.today()

        # Fetch all HR/admin user IDs for in-app notifications
        hr_admin_user_ids = [
            uid
            for (uid,) in db.query(User.id).filter(
                User.role.in_(["hr", "admin"]),
                User.is_active == True,
            ).all()
        ]

        total_alerts = 0
        for days in ALERT_DAYS:
            from datetime import timedelta
            target_date = today + timedelta(days=days)

            interns = (
                db.query(Employee)
                .filter(
                    Employee.status == "active",
                    Employee.internship_end_date == target_date,
                )
                .all()
            )

            for emp in interns:
                end_str = emp.internship_end_date.strftime("%d %B %Y")
                try:
                    # ── In-app notifications for HR/admins ──────────────────
                    if days == 0:
                        title = f"{emp.name}'s internship ends today"
                        msg = (
                            f"{emp.name} ({emp.designation or 'Intern'})'s internship ends "
                            f"today ({end_str}). Please take the necessary action."
                        )
                        notif_type = "internship_ending_today"
                    else:
                        title = f"{emp.name}'s internship ends in {days} day{'s' if days != 1 else ''}"
                        msg = (
                            f"{emp.name} ({emp.designation or 'Intern'})'s internship is "
                            f"ending on {end_str} ({days} day{'s' if days != 1 else ''} away)."
                        )
                        notif_type = f"internship_ending_{days}d"

                    for uid in hr_admin_user_ids:
                        db.add(Notification(
                            user_id=uid,
                            title=title,
                            message=msg,
                            type=notif_type,
                        ))

                    # ── Email alert to the intern ───────────────────────────
                    linked_user = (
                        db.query(User)
                        .filter(User.employee_id == emp.id, User.is_active == True)
                        .first()
                    )
                    if linked_user:
                        try_send_internship_ending_alert(
                            to_email=emp.email,
                            to_name=emp.name,
                            days_remaining=days,
                            internship_end_date=end_str,
                        )

                    total_alerts += 1
                except Exception as exc:
                    logger.error(
                        "[scheduler] Internship alert failed for employee %s: %s",
                        emp.id, exc,
                    )

        if total_alerts:
            db.commit()
        logger.info(
            "[scheduler] Internship endings check: fired %d alert(s) for dates %s",
            total_alerts,
            [str(today + __import__('datetime').timedelta(days=d)) for d in ALERT_DAYS],
        )
    except Exception as exc:
        logger.error("[scheduler] Internship endings check failed: %s", exc)
    finally:
        db.close()


def start_scheduler() -> None:
    # Encord analytics pull once a day at end of day (ENCORD_SYNC_HOUR:MINUTE).
    # max_instances=1 + coalesce so a slow run never overlaps the next.
    _scheduler.add_job(
        _scheduled_encord_sync,
        trigger="cron",
        hour=ENCORD_SYNC_HOUR,
        minute=ENCORD_SYNC_MINUTE,
        id="encord_sync",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Legacy hiring-portal sync is opt-in (it used to be disabled entirely).
    if os.getenv("ENABLE_HIRING_SYNC"):
        _scheduler.add_job(
            _scheduled_hiring_sync,
            trigger="interval",
            hours=HIRING_SYNC_INTERVAL_HOURS,
            id="hiring_sync",
            replace_existing=True,
            next_run_time=datetime.now(),
        )

    # Weekly badges – every Monday at ENCORD_SYNC_HOUR:MINUTE (same as Encord)
    _scheduler.add_job(
        run_weekly_badge_job,
        trigger="cron",
        day_of_week="mon",
        hour=ENCORD_SYNC_HOUR,
        minute=ENCORD_SYNC_MINUTE,
        id="weekly_badge_award",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Monthly badges – 1st of every month at ENCORD_SYNC_HOUR:MINUTE (same as Encord)
    _scheduler.add_job(
        run_monthly_badge_job,
        trigger="cron",
        day=1,
        hour=ENCORD_SYNC_HOUR,
        minute=ENCORD_SYNC_MINUTE,
        id="monthly_badge_award",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Tenure + Yearly milestones – every day at ENCORD_SYNC_HOUR:MINUTE (same as Encord)
    _scheduler.add_job(
        run_tenure_and_yearly_job,
        trigger="cron",
        hour=ENCORD_SYNC_HOUR,
        minute=ENCORD_SYNC_MINUTE,
        id="tenure_yearly_badges",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Early morning employee check-in reminder – weekdays at EARLY_CHECKIN_REMINDER_HOUR:MINUTE (default 8:45 AM).
    _scheduler.add_job(
        _scheduled_checkin_reminders,
        trigger="cron",
        day_of_week="mon-fri",
        hour=EARLY_CHECKIN_REMINDER_HOUR,
        minute=EARLY_CHECKIN_REMINDER_MINUTE,
        id="early_checkin_reminder",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Employee check-in reminder – weekdays at CHECKIN_REMINDER_HOUR:MINUTE (default 10:00 AM).
    _scheduler.add_job(
        _scheduled_checkin_reminders,
        trigger="cron",
        day_of_week="mon-fri",
        hour=CHECKIN_REMINDER_HOUR,
        minute=CHECKIN_REMINDER_MINUTE,
        id="checkin_reminder",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # PM/lead confirm-roster reminder – weekdays at PM_CONFIRM_REMINDER_HOUR:MINUTE,
    # after the employee reminder has had time to land.
    _scheduler.add_job(
        _scheduled_pm_confirm_reminders,
        trigger="cron",
        day_of_week="mon-fri",
        hour=PM_CONFIRM_REMINDER_HOUR,
        minute=PM_CONFIRM_REMINDER_MINUTE,
        id="pm_confirm_reminder",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    _scheduler.add_job(
        _scheduled_late_warning,
        trigger="cron",
        day_of_week="mon-fri",
        hour=LATE_WARNING_HOUR,
        minute=LATE_WARNING_MINUTE,
        id="late_warning_reminder",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    _scheduler.add_job(
        _scheduled_admin_report,
        trigger="cron",
        day_of_week="mon-fri",
        hour=ADMIN_REPORT_HOUR,
        minute=ADMIN_REPORT_MINUTE,
        id="late_admin_report",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    _scheduler.add_job(
        _scheduled_evening_report,
        trigger="cron",
        day_of_week="mon-fri",
        hour=EVENING_REPORT_HOUR,
        minute=EVENING_REPORT_MINUTE,
        id="evening_admin_report",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    if not _scheduler.running:
        _scheduler.start()

    # Onboarding pipeline Day-5 escalation — every day at 10:00 AM
    _scheduler.add_job(
        _onboarding_day5_check,
        trigger="cron",
        hour=ONBOARDING_DAY5_CHECK_HOUR,
        minute=ONBOARDING_DAY5_CHECK_MINUTE,
        id="onboarding_day5_check",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Refresh historical checkins materialized view - 1st of every month at 00:05 AM IST
    _scheduler.add_job(
        _refresh_materialized_view,
        trigger="cron",
        day=1,
        hour=REFRESH_MATRIX_HOUR,
        minute=REFRESH_MATRIX_MINUTE,
        id="refresh_checkins_matrix",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Create next month's partition for daily_checkins - 25th of every month
    _scheduler.add_job(
        _create_next_month_partition,
        trigger="cron",
        day=25,
        hour=CREATE_PARTITION_HOUR,
        minute=CREATE_PARTITION_MINUTE,
        id="create_checkins_partition",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Daily dead refresh tokens purge - 03:00 AM IST (system dead zone)
    _scheduler.add_job(
        _scheduled_purge_expired_tokens,
        trigger="cron",
        hour=PURGE_TOKENS_HOUR,
        minute=PURGE_TOKENS_MINUTE,
        id="purge_expired_refresh_tokens",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Daily Lunch Order PDF report – weekdays strictly at 11:00 AM IST
    _scheduler.add_job(
        _scheduled_lunch_report,
        trigger="cron",
        day_of_week="mon-fri",
        hour=LUNCH_REPORT_HOUR,
        minute=LUNCH_REPORT_MINUTE,
        id="daily_lunch_report",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Purge the obsolete 12:00 PM slot from the persistent SQLAlchemy job table
    try:
        _scheduler.remove_job("daily_lunch_report_noon")
        logger.info("[scheduler] Obsolete 12:00 PM lunch report job purged successfully.")
    except Exception:
        pass

    # Internship lifecycle alerts — 30d, 7d, and 0d warnings (daily at 9:00 AM IST)
    _scheduler.add_job(
        _check_internship_endings,
        trigger="cron",
        hour=INTERNSHIP_ALERT_HOUR,
        minute=INTERNSHIP_ALERT_MINUTE,
        id="internship_endings_check",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Monthly work model auto-adjustment — 1st of every month at 00:15 AM IST
    _scheduler.add_job(
        _scheduled_monthly_work_model_sync,
        trigger="cron",
        day=1,
        hour=MONTHLY_WORK_MODEL_HOUR,
        minute=MONTHLY_WORK_MODEL_MINUTE,
        id="monthly_work_model_sync",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Monthly self-evaluation reminder on the 20th
    _scheduler.add_job(
        _scheduled_self_eval_reminder,
        trigger="cron",
        day=20,
        hour=9,
        minute=0,
        id="monthly_self_eval_reminder",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # TEMPORARILY DISABLED: Daily Project Annotation Report at 10:00 AM IST (Mon-Sun)
    # Commented out to eliminate the 10:00 AM morning scheduler collision and threadpool saturation.
    try:
        _scheduler.remove_job("daily_project_annotation_report")
    except Exception:
        pass

    # _scheduler.add_job(
    #     _scheduled_daily_project_report,
    #     trigger="cron",
    #     day_of_week="mon-sun",
    #     hour=DAILY_PROJECT_REPORT_HOUR,
    #     minute=DAILY_PROJECT_REPORT_MINUTE,
    #     id="daily_project_annotation_report",
    #     replace_existing=True,
    #     max_instances=1,
    #     coalesce=True,
    # )


    # Nightly dynamic cluster reconciliation: runs daily at 02:00 AM IST
    _scheduler.add_job(
        _scheduled_reconcile_dynamic_clusters,
        trigger="cron",
        hour=2,
        minute=0,
        id="reconcile_dynamic_clusters",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Assessment in-flight reaper: runs every 2 minutes
    _scheduler.add_job(
        _reconcile_expired_assessment_attempts_job,
        trigger="interval",
        minutes=2,
        id="assessment_expired_attempts_reaper",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Daily assignment reminder: runs daily at 09:00 AM IST
    _scheduler.add_job(
        _send_daily_assignment_reminders_job,
        trigger="cron",
        hour=9,
        minute=0,
        id="daily_assignment_reminders",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    # Assessment recordings purge: runs nightly at 03:30 AM IST
    _scheduler.add_job(
        _purge_expired_assessment_recordings_job,
        trigger="cron",
        hour=3,
        minute=30,
        id="purge_expired_assessment_recordings",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    logger.info(
        "[scheduler] Started — Encord sync every %s min; hiring sync %s",
        ENCORD_SYNC_MINUTE,
        "ENABLED (every 12h)" if os.getenv("ENABLE_HIRING_SYNC") else "disabled",
    )

def _scheduled_daily_project_report() -> None:
    """Send daily annotation report for yesterday to PM channel (or test channel C0BQX541CNT)."""
    from app.services.daily_project_report_service import send_daily_annotation_report
    try:
        send_daily_annotation_report(channel_id=DAILY_PROJECT_REPORT_CHANNEL_ID)
    except Exception as exc:
        logger.error("[scheduler] Daily project annotation report job failed: %s", exc)

def _scheduled_lunch_report() -> None:
    """Generate and email the daily lunch order PDF with zero connection leaks."""
    if not LUNCH_REPORT_EMAIL_ENABLED:
        logger.info("[scheduler] Daily lunch report email is temporarily disabled.")
        return

    from app.utils.business_time import today_ist
    from app.constants.leave_types import is_fixed_holiday, is_weekend
    from app.services.lunch_report_service import _get_today_lunch_data, _build_pdf
    from app.services.email_service import try_send_lunch_report_email

    today = today_ist()

    if is_weekend(today) or is_fixed_holiday(today):
        logger.info("[scheduler] Skipping lunch report because today is a weekend or holiday.")
        return

    # Stage 1: Fast data read (< 15ms) and guaranteed close
    db = SessionLocal()
    try:
        data = _get_today_lunch_data(db)
    except Exception as exc:
        logger.exception("[scheduler] Failed to query lunch data: %s", exc)
        return
    finally:
        db.close()  # ✅ Guaranteed connection return to pool!

    # Stage 2: Heavy PDF construction & SMTP network calls (0 DB connections held)
    try:
        pdf_bytes = _build_pdf(data)
        date_str = data["date"].strftime("%d %b %Y")
        filename = f"Lunch_Order_Summary_{data['date'].strftime('%d-%b-%Y')}.pdf"
        
        html = f"""
        <p>Hi,</p>
        <p>Please find attached the <strong>Daily Lunch Order Summary</strong> for <strong>{date_str}</strong>.</p>
        <p>The PDF is organized strictly by <b>Menu Option</b> with dedicated signature boxes for food handout collection.</p>
        <p>Regards,<br>Autonex System</p>
        """

        emails = list(dict.fromkeys([LUNCH_REPORT_PRIMARY_EMAIL, LUNCH_REPORT_FALLBACK_EMAIL]))
        all_success = True
        
        for email in emails:
            ok = try_send_lunch_report_email(
                to_email=email,
                to_name="Lunch Ops",
                subject=f"Daily Lunch Order Summary – {date_str}",
                html_body=html,
                pdf_bytes=pdf_bytes,
                pdf_filename=filename,
            )
            if not ok:
                all_success = False
                
        if all_success:
            logger.info("[scheduler] Lunch report emailed successfully to %s", emails)
        else:
            logger.error("[scheduler] Lunch report email failed for one or more recipients")
    except Exception as exc:
        logger.exception("[scheduler] Lunch report email sending crashed: %s", exc)

def _scheduled_monthly_work_model_sync() -> None:
    """Evaluate previous month's check-in records and auto-adjust work models (WFO <-> WFH)."""
    db = SessionLocal()
    try:
        from app.services.work_model_service import sync_monthly_work_models
        res = sync_monthly_work_models(db)
        logger.info("[scheduler] Monthly work model sync complete: %s", res)
    except Exception as exc:
        logger.exception("[scheduler] Monthly work model sync failed: %s", exc)
    finally:
        db.close()


def _scheduled_self_eval_reminder() -> None:
    """Monthly job on the 20th: Remind active employees who haven't submitted their self-evaluation."""
    from datetime import datetime
    import time
    from app.models.employee import Employee
    from app.models.perf_eval import PerfEvaluation
    from app.services.slack_service import try_send_self_eval_reminder, SlackRateLimitError

    current_period = datetime.now().strftime("%Y-%m")
    targets = []

    # 1. Micro-scoped DB query (< 20ms connection hold time)
    db = SessionLocal()
    try:
        submitted_subquery = db.query(PerfEvaluation.employee_id).filter(
            PerfEvaluation.period == current_period,
            PerfEvaluation.status.in_(["submitted", "reviewed"])
        )

        employees = db.query(Employee.id, Employee.name, Employee.slack_user_id).filter(
            Employee.status == "active",
            Employee.slack_user_id.isnot(None),
            ~Employee.id.in_(submitted_subquery)
        ).all()

        targets = [
            {"id": emp.id, "name": emp.name, "slack_id": emp.slack_user_id}
            for emp in employees
        ]
    except Exception as exc:
        logger.exception("[scheduler] Failed to query employees for self-eval reminder: %s", exc)
        return
    finally:
        db.close()  # Return connection to pool immediately!

    if not targets:
        logger.info("[scheduler] Self-eval reminders: 0 pending employees for period %s.", current_period)
        return

    # 2. Outbound Slack network I/O with ZERO active DB connections
    sent, failed = 0, 0
    logger.info(
        "[scheduler] Starting self-eval reminders for %d pending employee(s) (period %s)...",
        len(targets), current_period
    )

    for target in targets:
        try:
            ts, channel_id = try_send_self_eval_reminder(target["slack_id"], target["name"])
            if ts and channel_id:
                sent += 1
                time.sleep(1.2)  # Respect Slack rate limits (~1 msg/sec)
            else:
                failed += 1
        except SlackRateLimitError as exc:
            retry_wait = exc.retry_after_seconds or 10
            logger.warning(
                "[scheduler] Slack 429 hit for %s. Sleeping %d seconds...",
                target["name"], retry_wait
            )
            time.sleep(retry_wait)
        except Exception as exc:
            failed += 1
            logger.error("[scheduler] Failed sending self-eval reminder to %s: %s", target["name"], exc)

    logger.info(
        "[scheduler] Self-eval reminder batch finished: %d sent, %d failed out of %d.",
        sent, failed, len(targets)
    )


def _scheduled_reconcile_dynamic_clusters() -> None:
    """Nightly job at 02:00 AM IST: Self-healing reconciliation for dynamic smart clusters."""
    from app.services.cluster_service import reconcile_dynamic_clusters_job

    db = SessionLocal()
    try:
        reconcile_dynamic_clusters_job(db)
    except Exception as exc:
        logger.error(f"[scheduler] Dynamic cluster reconciliation failed: {exc}", exc_info=True)
    finally:
        db.close()


def _reconcile_expired_assessment_attempts_job(
    db_session=None,
    *,
    batch_size: int = 30,
    max_total: int = 500,
    budget_seconds: float = 45.0,
) -> dict[str, int]:
    """
    Bounded expired-attempt reaper with canonical lock order, deferred blueprint JSONB,
    per-attempt savepoints, and per-batch commits so row locks release every ~30 rows.
    """
    import time
    from datetime import datetime, timezone
    from sqlalchemy.orm import contains_eager
    from app.models.assessment import Assessment, AssessmentAttempt, AssessmentEnrollment
    from app.services.assessment_lifecycle import finalize_attempt

    now = datetime.now(timezone.utc)
    started_mono = time.monotonic()
    owns_session = db_session is None
    db = db_session or SessionLocal()

    reaped_count = 0
    batch_count = 0
    failed_ids: set[int] = set()

    try:
        bind = db.get_bind() if hasattr(db, "get_bind") else getattr(db, "bind", None)
        dialect_name = bind.dialect.name if bind is not None else ""

        while reaped_count + len(failed_ids) < max_total:
            if (time.monotonic() - started_mono) >= budget_seconds:
                logger.warning(
                    "[scheduler] Expired attempt reaper reached %.1fs budget after %d attempt(s) across %d batch(es).",
                    budget_seconds,
                    reaped_count,
                    batch_count,
                )
                break

            remaining_cap = max_total - (reaped_count + len(failed_ids))
            chunk_limit = min(batch_size, remaining_cap)
            if chunk_limit <= 0:
                break

            query = (
                db.query(AssessmentAttempt)
                .join(AssessmentAttempt.enrollment)
                .options(
                    contains_eager(AssessmentAttempt.enrollment)
                    .joinedload(AssessmentEnrollment.assessment)
                    .defer(Assessment.test_config)
                )
                .filter(AssessmentAttempt.status == "in_progress", AssessmentAttempt.expires_at < now)
                .order_by(AssessmentAttempt.expires_at.asc())
                .limit(chunk_limit)
            )
            if failed_ids:
                query = query.filter(~AssessmentAttempt.id.in_(failed_ids))
            if dialect_name == "postgresql":
                query = query.with_for_update(of=[AssessmentEnrollment, AssessmentAttempt], skip_locked=True)

            due_attempts = query.all()
            if not due_attempts:
                break

            batch_count += 1
            for att in due_attempts:
                try:
                    with db.begin_nested():
                        enrollment = att.enrollment
                        finalize_attempt(
                            db,
                            att,
                            enrollment,
                            enrollment.assessment,
                            att.answers or {},
                            now,
                            reason="timeout",
                        )
                    reaped_count += 1
                except Exception as e:
                    failed_ids.add(int(att.id))
                    logger.error(f"[scheduler] Failed to auto-reap attempt {att.id}: {e}", exc_info=True)

            db.commit()
            if len(due_attempts) < chunk_limit:
                break

        return {"reaped": reaped_count, "batches": batch_count, "failed": len(failed_ids)}
    except Exception as exc:
        db.rollback()
        logger.error(f"[scheduler] Expired attempt reaper job failed: {exc}", exc_info=True)
        return {"reaped": reaped_count, "batches": batch_count, "failed": len(failed_ids)}
    finally:
        if owns_session:
            db.close()


def _send_daily_assignment_reminders_job() -> None:
    """
    Daily job at 09:00 AM IST: Claim-then-send idempotent assessment reminders
    for assignments due within 3 days or up to 7 days overdue.
    Uses per-row savepoints and sends Slack DMs strictly after DB commit succeeds.
    """
    import time
    from datetime import datetime, timezone, timedelta
    from sqlalchemy import func
    from sqlalchemy.orm import joinedload, defer, load_only
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    from app.models.cluster import Cluster
    from app.models.employee import Employee
    from sqlalchemy import or_, update
    from app.models.user import User
    from app.models.notification import Notification
    from app.models.assignment import Assignment
    from app.models.assessment import Assessment, AssessmentEnrollment
    from app.services.assessment_lifecycle import utc
    from app.services.slack_service import (
        try_send_assessment_reminder_dm,
        lookup_user_id_by_email,
        _get_bot_token,
    )
    from app.utils.business_time import today_ist, IST
    from datetime import time as dt_time

    now = datetime.now(timezone.utc)
    today = today_ist()
    today_start_ist = datetime.combine(today, dt_time.min, tzinfo=IST)
    today_start_utc = today_start_ist.astimezone(timezone.utc)
    window_start = now - timedelta(days=7)
    window_end = now + timedelta(days=3)

    slack_targets = []
    db = SessionLocal()
    try:
        due_enrollments = (
            db.query(AssessmentEnrollment)
            .join(Employee, Employee.id == AssessmentEnrollment.employee_id)
            .join(Assignment, Assignment.id == AssessmentEnrollment.assignment_id)
            .join(Cluster, Cluster.id == Assignment.cluster_id)
            .join(Assessment, Assessment.id == AssessmentEnrollment.assessment_id)
            .options(
                joinedload(AssessmentEnrollment.employee).load_only(
                    Employee.id, Employee.name, Employee.email, Employee.slack_user_id
                ),
                joinedload(AssessmentEnrollment.assignment),
                joinedload(AssessmentEnrollment.assessment).defer(Assessment.test_config),
            )
            .filter(
                Assignment.is_active == True,
                Cluster.is_archived == False,
                Assessment.status == "published",
                Employee.status == "active",
                AssessmentEnrollment.status.in_(["assigned", "in_progress"]),
                or_(
                    AssessmentEnrollment.last_reminded_at.is_(None),
                    AssessmentEnrollment.last_reminded_at < today_start_utc,
                ),
                func.coalesce(AssessmentEnrollment.deadline, Assignment.deadline).between(window_start, window_end),
            )
            .all()
        )

        if not due_enrollments:
            return

        emp_ids = list({e.employee_id for e in due_enrollments})
        active_users_by_emp = {
            u.employee_id: u.id
            for u in db.query(User.id, User.employee_id)
            .filter(User.employee_id.in_(emp_ids), User.is_active == True)
            .all()
        }

        staged_targets = []
        for enr in due_enrollments:
            try:
                # Atomic Compare-and-Swap claim directly on AssessmentEnrollment.last_reminded_at.
                # Guarantees multi-worker / multi-pod race immunity with 0 extra tables.
                res = db.execute(
                    update(AssessmentEnrollment)
                    .where(
                        AssessmentEnrollment.id == enr.id,
                        or_(
                            AssessmentEnrollment.last_reminded_at.is_(None),
                            AssessmentEnrollment.last_reminded_at < today_start_utc,
                        ),
                    )
                    .values(last_reminded_at=now)
                )
                if not res.rowcount:
                    continue  # Claimed by concurrent worker or reminded today

                due_dt = utc(enr.deadline) or utc(enr.assignment.deadline) or now
                due_str = due_dt.astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")
                title = enr.assessment.title if enr.assessment else "Assessment"
                overdue = due_dt < now

                user_id = active_users_by_emp.get(enr.employee_id)
                if user_id:
                    db.add(Notification(
                        user_id=user_id,
                        title=f"Assessment {'Overdue' if overdue else 'Due Soon'}: {title}",
                        message=(
                            f"Your assigned assessment '{title}' "
                            f"{'was due on' if overdue else 'is due by'} {due_str}. "
                            "Please complete it promptly."
                        ),
                        type="assessment_reminder",
                    ))

                emp = enr.employee
                if emp:
                    staged_targets.append({
                        "employee_id": emp.id,
                        "email": emp.email,
                        "slack_id": emp.slack_user_id,
                        "employee_name": emp.name,
                        "assessment_title": title,
                        "deadline_str": due_str,
                        "enrollment_id": enr.id,
                        "overdue": overdue,
                    })
            except Exception as e:
                logger.error(f"[scheduler] Failed claiming reminder for enr {enr.id}: {e}")

        db.commit()
        slack_targets = staged_targets
    except Exception as exc:
        db.rollback()
        logger.error(f"[scheduler] Assignment reminder job failed: {exc}", exc_info=True)
    finally:
        db.close()  # Release DB connection before outbound Slack I/O

    # Send Slack DMs strictly after claim commit, resolving missing slack_user_ids outside DB hold
    has_slack_token = bool(_get_bot_token())
    resolved_to_cache = {}
    for idx, target in enumerate(slack_targets):
        if not has_slack_token:
            break
        slack_id = target.get("slack_id")
        if not slack_id and target.get("email"):
            try:
                slack_id = lookup_user_id_by_email(target["email"])
                if slack_id:
                    resolved_to_cache[target["employee_id"]] = slack_id
            except Exception:
                slack_id = None
        if not slack_id:
            continue

        sent = try_send_assessment_reminder_dm(
            employee_slack_user_id=slack_id,
            employee_name=target["employee_name"],
            assessment_title=target["assessment_title"],
            deadline_str=target["deadline_str"],
            enrollment_id=target["enrollment_id"],
            overdue=target["overdue"],
        )
        if sent and idx < len(slack_targets) - 1:
            time.sleep(1.1)

    if resolved_to_cache:
        db = SessionLocal()
        try:
            for eid, sid in resolved_to_cache.items():
                db.query(Employee).filter(
                    Employee.id == eid,
                    Employee.slack_user_id.is_(None),
                ).update({"slack_user_id": sid}, synchronize_session=False)
            db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()


def _purge_expired_assessment_recordings_job() -> None:
    """
    Nightly job at 03:30 AM IST:
    1) Cleans up any abandoned >24h pending_upload objects and marks them failed.
    2) Keyset-paginated bulk purge of expired 'ready' recordings past 7-day retention (capped at 50 chunks).
    """
    from datetime import datetime, timezone, timedelta
    from sqlalchemy import or_, and_
    from app.models.assessment import AssessmentRecording
    from app.services.assessment_storage_service import delete_recording_files_bulk
    from app.utils.business_time import today_ist

    now = datetime.now(timezone.utc)
    yesterday = now - timedelta(hours=24)

    # 1. Sweep abandoned pending_upload rows (>24h)
    stale_pending = []
    db = SessionLocal()
    try:
        stale_pending = (
            db.query(AssessmentRecording.id, AssessmentRecording.video_storage_path)
            .filter(
                AssessmentRecording.status == "pending_upload",
                AssessmentRecording.created_at <= yesterday,
            )
            .limit(500)
            .all()
        )
        db.commit()
    except Exception as exc:
        logger.error(f"[scheduler] Assessment purge prep failed: {exc}", exc_info=True)
        db.rollback()
    finally:
        db.close()

    if stale_pending:
        # Remove any orphan files uploaded before a crashed /finalize before marking failed
        delete_recording_files_bulk([row[1] for row in stale_pending])
        db = SessionLocal()
        try:
            db.query(AssessmentRecording).filter(
                AssessmentRecording.id.in_([row[0] for row in stale_pending]),
                AssessmentRecording.status == "pending_upload",
            ).update({"status": "failed", "updated_at": now}, synchronize_session=False)
            db.commit()
        except Exception as exc:
            logger.error(f"[scheduler] Failed marking stale pending uploads failed: {exc}", exc_info=True)
            db.rollback()
        finally:
            db.close()

    # 2. Keyset-paginated bulk purge of expired 'ready' recordings past 7-day retention
    last_exp = None
    last_id = None
    max_iterations = 50
    for _ in range(max_iterations):
        db = SessionLocal()
        batch_rows = []
        try:
            q = db.query(
                AssessmentRecording.id,
                AssessmentRecording.expires_at,
                AssessmentRecording.video_storage_path,
            ).filter(
                AssessmentRecording.status == "ready",
                AssessmentRecording.expires_at <= now,
            )
            if last_exp is not None and last_id is not None:
                q = q.filter(
                    or_(
                        AssessmentRecording.expires_at > last_exp,
                        and_(
                            AssessmentRecording.expires_at == last_exp,
                            AssessmentRecording.id > last_id,
                        ),
                    )
                )
            batch_rows = (
                q.order_by(AssessmentRecording.expires_at.asc(), AssessmentRecording.id.asc())
                .limit(100)
                .all()
            )
        except Exception as exc:
            logger.error(f"[scheduler] Assessment recordings keyset query failed: {exc}", exc_info=True)
            break
        finally:
            db.close()  # Release DB connection before outbound storage HTTP calls

        if not batch_rows:
            break

        last_exp = batch_rows[-1][1]
        last_id = batch_rows[-1][0]

        confirmed_paths = delete_recording_files_bulk([row[2] for row in batch_rows])
        purged_ids = [rec_id for rec_id, _exp, storage_path in batch_rows if storage_path in confirmed_paths]

        if purged_ids:
            db = SessionLocal()
            try:
                db.query(AssessmentRecording).filter(
                    AssessmentRecording.id.in_(purged_ids)
                ).update(
                    {"status": "purged", "purged_at": now, "updated_at": now},
                    synchronize_session=False,
                )
                db.commit()
            except Exception as exc:
                logger.error(f"[scheduler] Assessment recordings status update failed: {exc}", exc_info=True)
                db.rollback()
            finally:
                db.close()

        if len(batch_rows) < 100:
            break


# Public job references for external triggers and test suites
reconcile_dynamic_clusters_scheduler_job = _scheduled_reconcile_dynamic_clusters
reconcile_expired_attempts_job = _reconcile_expired_assessment_attempts_job
send_daily_assignment_reminders_job = _send_daily_assignment_reminders_job
purge_expired_assessment_recordings_job = _purge_expired_assessment_recordings_job



def shutdown_scheduler() -> None:
    # guard against double-shutdown if called more than once
    if _scheduler.running:
        _scheduler.shutdown()
        logger.info("[scheduler] Shut down cleanly")
