"""
Job gate: lets the frequent background jobs skip the database when nothing is due.

Why: Neon bills compute for every hour the database is awake and suspends it after
5 idle minutes. The reminder / auto-close jobs queried every 2–5 minutes, so the
database never slept (≈180 CU-hours a month even with zero users).

How: an in-memory snapshot of the few times that matter —
  • booked sessions that still need their 15-minute reminder (scheduled_at)
  • live sessions and when auto-close may complete them (close_at)
  • study-planner slot start times of active goals (time of day, IST)
Each tick checks the snapshot in memory and only runs its real DB job when
something is due. The snapshot is rebuilt
  • when a commit in this process touched VideoCallSession / StudyGoal / StudyTimeSlot
    (the DB is awake anyway at that moment), and
  • every SCHEDULER_REFRESH_MINUTES (default 120) as a safety net for changes made
    by another Cloud Run instance.

Fail-open: if the snapshot can't be built, every gate answers "run" — the jobs then
behave exactly as before. Set SCHEDULER_DB_GATE=0 to turn the gate off entirely.
"""
import logging
import os
import threading
from datetime import datetime, time as dt_time, timedelta, timezone

from sqlalchemy import event

from app.database import SessionLocal
from app.models.session import SessionStatus, VideoCallSession
from app.models.study_planner_v2 import StudyGoal, StudyTimeSlot

logger = logging.getLogger(__name__)

_ENABLED = os.environ.get("SCHEDULER_DB_GATE", "1").strip().lower() in ("1", "true", "yes")
_REFRESH_EVERY = timedelta(minutes=int(os.environ.get("SCHEDULER_REFRESH_MINUTES", "120")))

# Must match session_auto_close._AUTO_CLOSE_AFTER_MINS.
_AUTO_CLOSE_AFTER = timedelta(minutes=30)
# Reminders are sent ~15 min before start; look this far past the next refresh.
_REMINDER_LOOKAHEAD = _REFRESH_EVERY + timedelta(minutes=30)

_WATCHED = (VideoCallSession, StudyGoal, StudyTimeSlot)

_lock = threading.Lock()
_dirty = True                      # build on first use
_refreshed_at: datetime | None = None
_reminder_times: list[datetime] = []   # booked, reminder not sent, scheduled_at (UTC)
_close_times: list[datetime] = []      # in_progress sessions: earliest auto-close (UTC)
_slot_times: set[dt_time] = set()      # active goals' slot start times (IST, time of day)


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ── Change tracking ──────────────────────────────────────────────────────────

def _after_flush(session, _flush_context) -> None:
    for obj in (*session.new, *session.dirty, *session.deleted):
        if isinstance(obj, _WATCHED):
            session.info["job_gate_touched"] = True
            return


def _after_commit(session) -> None:
    if session.info.pop("job_gate_touched", False):
        mark_dirty()


def _after_rollback(session) -> None:
    session.info.pop("job_gate_touched", None)


event.listen(SessionLocal, "after_flush", _after_flush)
event.listen(SessionLocal, "after_commit", _after_commit)
event.listen(SessionLocal, "after_soft_rollback", lambda s, _t: _after_rollback(s))


def mark_dirty() -> None:
    """Rebuild the snapshot on the next tick (call after any out-of-ORM change)."""
    global _dirty
    _dirty = True


# ── Snapshot ─────────────────────────────────────────────────────────────────

def _refresh_if_needed(now: datetime) -> bool:
    """Returns False when the snapshot can't be trusted (caller should run its job)."""
    global _dirty, _refreshed_at, _reminder_times, _close_times, _slot_times
    with _lock:
        if not _dirty and _refreshed_at and now - _refreshed_at < _REFRESH_EVERY:
            return True
        _dirty = False   # cleared before reading: a commit during the read re-marks it
        db = SessionLocal()
        try:
            reminders = [
                _utc(r[0]) for r in db.query(VideoCallSession.scheduled_at).filter(
                    VideoCallSession.status == SessionStatus.BOOKED.value,
                    VideoCallSession.reminder_sent == False,   # noqa: E712
                    VideoCallSession.scheduled_at >= now,
                    VideoCallSession.scheduled_at <= now + _REMINDER_LOOKAHEAD,
                )
            ]
            closes = []
            for started_at, scheduled_at, mins in db.query(
                VideoCallSession.started_at,
                VideoCallSession.scheduled_at,
                VideoCallSession.scheduled_duration_mins,
            ).filter(VideoCallSession.status == SessionStatus.IN_PROGRESS.value):
                start = _utc(started_at or scheduled_at)
                closes.append(start + timedelta(minutes=mins or 0) + _AUTO_CLOSE_AFTER)
            slots = {
                r[0] for r in db.query(StudyTimeSlot.start_time)
                .join(StudyGoal, StudyGoal.id == StudyTimeSlot.goal_id)
                .filter(StudyGoal.status == "active")
                .distinct()
                if r[0] is not None
            }
        except Exception as e:
            _dirty = True
            logger.warning(f"Job gate refresh failed, jobs will run unfiltered: {e}")
            return False
        finally:
            db.close()

        _reminder_times, _close_times, _slot_times = reminders, closes, slots
        _refreshed_at = now
        logger.info(
            "Job gate refreshed: %d reminder(s), %d live session(s), %d study slot time(s)",
            len(reminders), len(closes), len(slots),
        )
        return True


# ── Gates (True = run the real job now) ─────────────────────────────────────

def session_reminder_due(window_min: datetime, window_max: datetime) -> bool:
    if not _ENABLED:
        return True
    if not _refresh_if_needed(datetime.now(timezone.utc)):
        return True
    return any(window_min <= t <= window_max for t in _reminder_times)


def auto_close_due(now: datetime) -> bool:
    if not _ENABLED:
        return True
    if not _refresh_if_needed(now):
        return True
    return any(t <= now for t in _close_times)


def study_reminder_due(start_ist: dt_time, end_ist: dt_time) -> bool:
    """Any active slot with start in [start_ist, end_ist) — wraps past midnight."""
    if not _ENABLED:
        return True
    if not _refresh_if_needed(datetime.now(timezone.utc)):
        return True
    if end_ist < start_ist:
        return any(t >= start_ist or t < end_ist for t in _slot_times)
    return any(start_ist <= t < end_ist for t in _slot_times)
