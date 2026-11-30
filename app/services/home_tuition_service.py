"""
Home Tuition Leads (MVP) — business logic. BRD: features/home_tuition_leads_mvp_brd.md

Key rules (numbers are admin settings in platform_config):
  - Tutor sees a lead only if same board (users.category_id) AND same city
    (server-resolved, City Merge applied). Nearest first.
  - Exclusive: 1 lead = 1 tutor. Unlock = 1 credit, done in ONE transaction
    with the lead row locked, so two tutors tapping together → exactly one wins,
    the other is told "just taken" and is NOT charged. Re-opening your own lead is free.
  - Student sees the assigned tutor's name + phone. After `lead_release_hours`
    the student can release the lead (max `lead_max_releases` times) → back to open
    for other tutors; the earlier tutor keeps it in history, no auto refund.
  - Credits live in one wallet per tutor: purchases add credits, expiry = the later
    date; expired credits are gone. Plan activates only after server-side payment
    verification (app callback or webhook, idempotent).
  - No GST on lead-plan invoices.
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy import and_, exists, func, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, joinedload

from app.config import settings
from app.database import SessionLocal
from app.models.category import Category
from app.models.home_tuition import (
    HomeTuitionLead, LeadPlan, LeadStatus, LeadUnlock, PurchaseStatus,
    TeacherLeadPurchase, TeacherLeadWallet,
)
from app.models.platform_config import PlatformConfig
from app.models.student_profile import StudentProfile
from app.models.teacher_profile import TeacherProfile, TeacherStatus
from app.models.user import User, UserRole
from app.services import email_service, geo_service
from app.services.subscription_invoice import (
    FAILED, NO_EMAIL, NOT_CONFIGURED, SENT,
    _date, _financial_year, _money, render_invoice_pdf,
)
from app.utils.fcm import send_push

log = logging.getLogger(__name__)

# ─── Admin settings (platform_config) ─────────────────────────

SETTINGS = {
    # key: (default, min, max, description)
    "lead_open_days": (30, 1, 365, "Days a home tuition request stays open if no tutor takes it"),
    "lead_release_hours": (48, 1, 720, "Hours after assignment before a student can release the lead"),
    "lead_max_releases": (2, 0, 10, "How many times a student can release one lead back to other tutors"),
    "lead_max_active_requests": (3, 1, 20, "Max open/assigned home tuition requests per student"),
}


def get_setting(db: Session, key: str) -> int:
    default, lo, hi, _ = SETTINGS[key]
    row = db.query(PlatformConfig).filter(PlatformConfig.key == key).first()
    try:
        value = int(float(row.value)) if row else default
    except (TypeError, ValueError):
        value = default
    return max(lo, min(hi, value))


def all_settings(db: Session) -> dict:
    return {key: get_setting(db, key) for key in SETTINGS}


def update_settings(db: Session, admin_id: int, values: dict) -> dict:
    for key, raw in values.items():
        if key not in SETTINGS or raw is None:
            continue
        default, lo, hi, desc = SETTINGS[key]
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise HTTPException(400, f"{key} must be a whole number")
        if not lo <= value <= hi:
            raise HTTPException(400, f"{key} must be between {lo} and {hi}")
        row = db.query(PlatformConfig).filter(PlatformConfig.key == key).first()
        if not row:
            row = PlatformConfig(key=key, description=desc, value=str(value))
            db.add(row)
        row.value = str(value)
        row.updated_by = admin_id
    db.commit()
    return all_settings(db)


# ─── Helpers ──────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def mask_name(name: Optional[str]) -> str:
    """"Ravi Kumar" → "R**** K."  ·  "Ravi" → "R****"."""
    parts = (name or "").split()
    if not parts:
        return "Student"
    masked = parts[0][0].upper() + "****"
    if len(parts) > 1:
        masked += f" {parts[-1][0].upper()}."
    return masked


def mask_phone(phone: Optional[str]) -> Optional[str]:
    """"+919876543210" → "98xxxxxx10"."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) > 10:
        digits = digits[-10:]
    if len(digits) < 4:
        return None
    return digits[:2] + "x" * (len(digits) - 4) + digits[-2:]


_CONTACT_RE = re.compile(r"(\+?\d[\d\s-]{5,}\d)|([\w.+-]+@[\w-]+\.[\w.]+)")


def _scrub_contacts(note: Optional[str]) -> Optional[str]:
    """Hide phone numbers / emails a student typed in the note until the lead is unlocked."""
    if not note:
        return note
    return _CONTACT_RE.sub("[hidden until unlock]", note)


def _clean_list(values, *, max_items: int, max_len: int) -> list[str]:
    out, seen = [], set()
    for v in values or []:
        t = str(v or "").strip()[:max_len]
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out[:max_items]


def _category_names(db: Session, ids) -> dict[int, str]:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {c.id: c.name for c in db.query(Category).filter(Category.id.in_(ids)).all()}


# ─── Location (profiles) ──────────────────────────────────────

def apply_teacher_location(db: Session, profile: TeacherProfile, lat: float, lng: float,
                           locality: Optional[str] = None) -> geo_service.ResolvedLocation:
    """Resolve the pin on the server and store it on the tutor profile (caller commits)."""
    loc = geo_service.reverse_geocode(db, lat, lng)
    area = (locality or "").strip()[:150] or loc.locality
    profile.latitude = loc.latitude
    profile.longitude = loc.longitude
    profile.city = loc.city
    profile.locality = area
    profile.pin_code = loc.pin_code
    # Keep the legacy free-text field readable for older screens.
    profile.location = ", ".join(x for x in (area, loc.city) if x)[:200]
    return loc


def teacher_location_dict(profile: Optional[TeacherProfile]) -> dict:
    if not profile or profile.latitude is None:
        return {"has_location": False}
    return {
        "has_location": True,
        "latitude": float(profile.latitude),
        "longitude": float(profile.longitude),
        "city": profile.city,
        "locality": profile.locality,
        "pin_code": profile.pin_code,
    }


# ─── Tutor eligibility ────────────────────────────────────────

def require_lead_teacher(db: Session, teacher: User, *, need_location: bool = True) -> TeacherProfile:
    profile = db.query(TeacherProfile).filter(TeacherProfile.user_id == teacher.id).first()
    if not profile or profile.status != TeacherStatus.APPROVED:   # str enum: also equals "approved"
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Home tuition leads are available once your profile is approved.")
    if not teacher.category_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Please set your board in your profile first.")
    if need_location and (profile.latitude is None or not profile.city):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="location_required",
        )
    return profile


# ─── Wallet ───────────────────────────────────────────────────

def _lock_wallet(db: Session, teacher_id: int) -> TeacherLeadWallet:
    """Row-locked wallet; created on first use (race-safe)."""
    db.execute(
        pg_insert(TeacherLeadWallet.__table__)
        .values(teacher_id=teacher_id, credits_balance=0)
        .on_conflict_do_nothing(index_elements=["teacher_id"])
    )
    return (
        db.query(TeacherLeadWallet)
        .filter(TeacherLeadWallet.teacher_id == teacher_id)
        .with_for_update()
        .one()
    )


def wallet_state(db: Session, teacher_id: int) -> dict:
    w = db.query(TeacherLeadWallet).filter(TeacherLeadWallet.teacher_id == teacher_id).first()
    expires = _aware(w.expires_at) if w else None
    active = bool(w and expires and expires > _now() and w.credits_balance > 0)
    expired = bool(w and expires and expires <= _now())
    return {
        "credits": (w.credits_balance if (w and not expired) else 0),
        "expires_at": _iso(expires) if (expires and not expired) else None,
        "is_active": active,
        "has_expired": expired and bool(w and w.credits_balance > 0),
    }


# ─── Serialisers ──────────────────────────────────────────────

def _lead_core(lead: HomeTuitionLead, board_names: dict[int, str]) -> dict:
    return {
        "id": lead.id,
        "category_id": lead.category_id,
        "category_name": board_names.get(lead.category_id),
        "class_or_course": lead.class_or_course,
        "subjects": lead.subjects or [],
        "preferred_times": lead.preferred_times or [],
        "tutor_gender_pref": lead.tutor_gender_pref,
        "budget_per_month": float(lead.budget_per_month) if lead.budget_per_month is not None else None,
        "city": lead.city,
        "locality": lead.locality,
        "pin_code": lead.pin_code,
        "status": lead.status,
        "posted_at": _iso(lead.posted_at),
    }


def lead_for_teacher(lead: HomeTuitionLead, profile: TeacherProfile, board_names: dict,
                     *, unlocked: bool, unlock: Optional[LeadUnlock] = None,
                     teacher_id: Optional[int] = None) -> dict:
    data = _lead_core(lead, board_names)
    student = lead.student
    tutor_subjects = {s.strip().lower() for s in (profile.subjects or []) if isinstance(s, str)}
    data.update({
        "distance_km": geo_service.distance_km(profile.latitude, profile.longitude, lead.latitude, lead.longitude),
        "matches_subject": any(str(s).strip().lower() in tutor_subjects for s in (lead.subjects or [])),
        "unlocked": unlocked,
        "note": lead.note if unlocked else _scrub_contacts(lead.note),
    })
    if unlocked:
        data.update({
            "student_name": student.name if student else None,
            "student_phone": student.phone_number if student else None,
            "unlocked_at": _iso(unlock.unlocked_at) if unlock else None,
            # Where this tutor stands with the lead now
            "my_status": _my_status(lead, unlock, teacher_id),
        })
    else:
        data.update({
            "student_name_masked": mask_name(student.name if student else None),
            "student_phone_masked": mask_phone(student.phone_number if student else None),
        })
    return data


def _my_status(lead: HomeTuitionLead, unlock: Optional[LeadUnlock], teacher_id: Optional[int]) -> str:
    if unlock and unlock.refunded_at:
        return "refunded"
    if unlock and unlock.released_at:
        return "released"
    if lead.status == LeadStatus.ASSIGNED.value and lead.assigned_teacher_id == teacher_id:
        return "assigned"
    if lead.status == LeadStatus.CLOSED.value:
        return "closed"
    return lead.status


def lead_for_student(db: Session, lead: HomeTuitionLead, board_names: dict) -> dict:
    data = _lead_core(lead, board_names)
    data.update({
        "note": lead.note,
        "release_count": lead.release_count,
        "open_until": _iso(lead.open_until),
        "closed_at": _iso(lead.closed_at),
        "close_reason": lead.close_reason,
        "tutor": None,
        "can_release": False,
        "release_available_at": None,
    })
    if lead.status == LeadStatus.ASSIGNED.value and lead.assigned_teacher:
        t = lead.assigned_teacher
        data["tutor"] = {
            "id": t.id,
            "name": t.name,
            "phone": t.phone_number,
            "profile_image_url": t.profile_image_url,
            "assigned_at": _iso(lead.assigned_at),
        }
        release_at = _aware(lead.assigned_at) + timedelta(hours=get_setting(db, "lead_release_hours"))
        within_limit = lead.release_count < get_setting(db, "lead_max_releases")
        data["release_available_at"] = _iso(release_at) if within_limit else None
        data["can_release"] = within_limit and _now() >= release_at
    return data


# ─── Student: requests ────────────────────────────────────────

def create_lead(db: Session, student: User, body) -> HomeTuitionLead:
    if not body.consent:
        raise HTTPException(400, "Please agree to share your name and phone number with one verified tutor.")
    if not student.phone_number:
        raise HTTPException(400, "Your account has no phone number. Please sign in again.")

    profile = db.query(StudentProfile).filter(StudentProfile.user_id == student.id).first()
    minor = profile is not None and profile.age is not None and profile.age < 18
    if minor and not body.guardian_consent:
        raise HTTPException(400, "A parent or guardian must agree before posting a home tuition request.")

    active = db.query(func.count(HomeTuitionLead.id)).filter(
        HomeTuitionLead.student_id == student.id,
        HomeTuitionLead.status.in_([LeadStatus.OPEN.value, LeadStatus.ASSIGNED.value]),
    ).scalar()
    limit = get_setting(db, "lead_max_active_requests")
    if active >= limit:
        raise HTTPException(400, f"You can have up to {limit} active requests. Close one you no longer need first.")

    if not db.query(Category.id).filter(Category.id == body.category_id).first():
        raise HTTPException(400, "Please pick a valid board.")

    subjects = _clean_list(body.subjects, max_items=10, max_len=60)
    if not subjects:
        raise HTTPException(400, "Please pick at least one subject.")
    times = [t for t in _clean_list(body.preferred_times, max_items=4, max_len=20)
             if t in ("morning", "afternoon", "evening", "weekend")]
    if not times:
        raise HTTPException(400, "Please pick at least one preferred time.")
    gender = (body.tutor_gender_pref or "any").lower()
    if gender not in ("any", "male", "female"):
        gender = "any"
    course = (body.class_or_course or "").strip()[:100]
    if not course:
        raise HTTPException(400, "Please enter your class or course.")
    budget = body.budget_per_month
    if budget is not None and (budget < 0 or budget > 1_000_000):
        raise HTTPException(400, "Please enter a valid monthly budget.")

    loc = geo_service.reverse_geocode(db, body.latitude, body.longitude)
    now = _now()
    lead = HomeTuitionLead(
        student_id=student.id,
        category_id=body.category_id,
        class_or_course=course,
        subjects=subjects,
        preferred_times=times,
        tutor_gender_pref=gender,
        budget_per_month=budget,
        note=(body.note or "").strip()[:300] or None,
        latitude=loc.latitude,
        longitude=loc.longitude,
        city=loc.city,
        locality=(body.locality or "").strip()[:150] or loc.locality,
        pin_code=loc.pin_code,
        status=LeadStatus.OPEN.value,
        consent_at=now,
        guardian_consent_at=now if (minor and body.guardian_consent) else None,
        posted_at=now,
        open_until=now + timedelta(days=get_setting(db, "lead_open_days")),
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead


def _student_lead_locked(db: Session, student: User, lead_id: int) -> HomeTuitionLead:
    lead = (
        db.query(HomeTuitionLead)
        .filter(HomeTuitionLead.id == lead_id, HomeTuitionLead.student_id == student.id)
        .with_for_update()
        .first()
    )
    if not lead:
        raise HTTPException(404, "Request not found")
    return lead


def close_by_student(db: Session, student: User, lead_id: int, reason: Optional[str],
                     found_via_mymentor: Optional[bool]) -> HomeTuitionLead:
    lead = _student_lead_locked(db, student, lead_id)
    if lead.status not in (LeadStatus.OPEN.value, LeadStatus.ASSIGNED.value):
        raise HTTPException(400, "This request is already closed.")
    lead.status = LeadStatus.CLOSED.value
    lead.closed_at = _now()
    lead.closed_by = "student"
    lead.close_reason = (reason or "found_tutor").strip()[:200]
    lead.found_via_mymentor = found_via_mymentor
    db.commit()
    db.refresh(lead)
    return lead


def release_by_student(db: Session, student: User, lead_id: int) -> tuple[HomeTuitionLead, Optional[int]]:
    """Assigned → open again for other tutors. Returns (lead, previous_teacher_id)."""
    lead = _student_lead_locked(db, student, lead_id)
    if lead.status != LeadStatus.ASSIGNED.value or not lead.assigned_teacher_id:
        raise HTTPException(400, "Only a request with an assigned tutor can be released.")
    max_releases = get_setting(db, "lead_max_releases")
    if lead.release_count >= max_releases:
        raise HTTPException(400, "This request can't be released again. Please post a new request.")
    release_at = _aware(lead.assigned_at) + timedelta(hours=get_setting(db, "lead_release_hours"))
    if _now() < release_at:
        raise HTTPException(400, "Please give the tutor a little more time before asking for another one.")

    previous = lead.assigned_teacher_id
    unlock = db.query(LeadUnlock).filter(
        LeadUnlock.lead_id == lead.id, LeadUnlock.teacher_id == previous
    ).first()
    if unlock:
        unlock.released_at = _now()
    lead.status = LeadStatus.OPEN.value
    lead.assigned_teacher_id = None
    lead.assigned_at = None
    lead.release_count += 1
    lead.open_until = _now() + timedelta(days=get_setting(db, "lead_open_days"))
    db.commit()
    db.refresh(lead)
    return lead, previous


# ─── Tutor: leads ─────────────────────────────────────────────

def available_leads(db: Session, teacher: User, profile: TeacherProfile, *,
                    my_subjects_only: bool = False) -> list[dict]:
    already = exists().where(and_(LeadUnlock.lead_id == HomeTuitionLead.id,
                                  LeadUnlock.teacher_id == teacher.id))
    leads = (
        db.query(HomeTuitionLead)
        .options(joinedload(HomeTuitionLead.student))
        .filter(
            HomeTuitionLead.status == LeadStatus.OPEN.value,
            HomeTuitionLead.category_id == teacher.category_id,
            geo_service.city_filter(HomeTuitionLead.city, profile.city),
            HomeTuitionLead.student_id != teacher.id,
            ~already,
        )
        .order_by(HomeTuitionLead.posted_at.desc())
        .limit(300)
        .all()
    )
    boards = _category_names(db, [l.category_id for l in leads])
    items = [lead_for_teacher(l, profile, boards, unlocked=False) for l in leads]
    if my_subjects_only:
        items = [i for i in items if i["matches_subject"]]
    items.sort(key=lambda i: (i["distance_km"] is None, i["distance_km"] or 0))
    return items


def my_leads(db: Session, teacher: User, profile: TeacherProfile) -> list[dict]:
    rows = (
        db.query(LeadUnlock)
        .options(joinedload(LeadUnlock.lead).joinedload(HomeTuitionLead.student))
        .filter(LeadUnlock.teacher_id == teacher.id)
        .order_by(LeadUnlock.unlocked_at.desc())
        .all()
    )
    boards = _category_names(db, [u.lead.category_id for u in rows if u.lead])
    return [
        lead_for_teacher(u.lead, profile, boards, unlocked=True, unlock=u, teacher_id=teacher.id)
        for u in rows if u.lead
    ]


def unlock_lead(db: Session, teacher: User, profile: TeacherProfile, lead_id: int) -> tuple[dict, bool, int]:
    """
    Exclusive unlock. Returns (lead_payload, newly_unlocked, credits_left).
    Raises 404 (not visible), 409 (taken/closed — no charge), 402 (no credits).
    """
    lead = (
        db.query(HomeTuitionLead)
        .filter(HomeTuitionLead.id == lead_id)
        .with_for_update()
        .first()
    )
    visible = (
        lead is not None
        and lead.category_id == teacher.category_id
        and geo_service.same_city(lead.city, profile.city)
    )
    if not visible:
        db.rollback()
        raise HTTPException(404, "Lead not found")

    existing = db.query(LeadUnlock).filter(
        LeadUnlock.lead_id == lead.id, LeadUnlock.teacher_id == teacher.id
    ).first()
    if existing:
        db.commit()  # release the lock; re-opening your own lead is free
        boards = _category_names(db, [lead.category_id])
        return (lead_for_teacher(lead, profile, boards, unlocked=True, unlock=existing,
                                 teacher_id=teacher.id), False, wallet_state(db, teacher.id)["credits"])

    if lead.status != LeadStatus.OPEN.value:
        db.rollback()
        msg = ("This student was just taken by another tutor. No credit used."
               if lead.status == LeadStatus.ASSIGNED.value
               else "This request is no longer available. No credit used.")
        raise HTTPException(409, msg)

    wallet = _lock_wallet(db, teacher.id)
    expires = _aware(wallet.expires_at)
    if not expires or expires <= _now():
        db.rollback()
        raise HTTPException(402, "Your lead plan has expired. Buy a Lead Plan to get students.")
    if wallet.credits_balance <= 0:
        db.rollback()
        raise HTTPException(402, "You have no lead credits left. Buy a Lead Plan to get students.")

    now = _now()
    unlock = LeadUnlock(lead_id=lead.id, teacher_id=teacher.id, unlocked_at=now)
    db.add(unlock)
    wallet.credits_balance -= 1
    lead.status = LeadStatus.ASSIGNED.value
    lead.assigned_teacher_id = teacher.id
    lead.assigned_at = now
    credits_left = wallet.credits_balance
    db.commit()
    db.refresh(lead)
    db.refresh(unlock)

    boards = _category_names(db, [lead.category_id])
    payload = lead_for_teacher(lead, profile, boards, unlocked=True, unlock=unlock, teacher_id=teacher.id)
    return payload, True, credits_left


# ─── Notifications (background, own session) ──────────────────

def _push(user: User, title: str, body: str, data: dict) -> None:
    send_push(fcm_token=user.fcm_token or "", title=title, body=body, data=data, user_id=user.id)


def notify_new_lead_in_background(lead_id: int, exclude_teacher_ids: tuple[int, ...] = (),
                                  reopened: bool = False) -> None:
    db = SessionLocal()
    try:
        lead = db.query(HomeTuitionLead).filter(HomeTuitionLead.id == lead_id).first()
        if not lead or lead.status != LeadStatus.OPEN.value:
            return
        teachers = (
            db.query(User, TeacherProfile)
            .join(TeacherProfile, TeacherProfile.user_id == User.id)
            .filter(
                User.role == UserRole.TEACHER,
                User.is_active == True,  # noqa: E712
                User.category_id == lead.category_id,
                TeacherProfile.status == TeacherStatus.APPROVED,
                geo_service.city_filter(TeacherProfile.city, lead.city),
                ~User.id.in_(exclude_teacher_ids or (0,)),
            )
            .all()
        )
        subjects = ", ".join((lead.subjects or [])[:2])
        area = lead.locality or lead.city
        for user, profile in teachers:
            km = geo_service.distance_km(profile.latitude, profile.longitude, lead.latitude, lead.longitude)
            where = f"{area} ({km} km)" if km is not None else area
            title = "A student is looking for a tutor again" if reopened else "New home tuition student near you"
            _push(user, title, f"{lead.class_or_course} {subjects} · {where}",
                  {"type": "home_tuition_lead", "lead_id": str(lead.id)})
    except Exception as exc:
        log.warning("New-lead notifications failed for %s: %s", lead_id, exc)
    finally:
        db.close()


def notify_after_unlock_in_background(lead_id: int, teacher_id: int, credits_left: int) -> None:
    db = SessionLocal()
    try:
        lead = db.query(HomeTuitionLead).filter(HomeTuitionLead.id == lead_id).first()
        teacher = db.query(User).filter(User.id == teacher_id).first()
        if lead and teacher and lead.student:
            _push(lead.student, "A tutor will call you soon",
                  f"{teacher.name or 'A MyMentor tutor'} took your home tuition request and will call you soon.",
                  {"type": "home_tuition_assigned", "lead_id": str(lead.id)})
        if teacher and credits_left <= 2:
            _push(teacher, "Lead credits running low",
                  f"Only {credits_left} lead credit{'s' if credits_left != 1 else ''} left. Top up to keep getting students.",
                  {"type": "lead_credits_low"})
    except Exception as exc:
        log.warning("Unlock notifications failed for %s: %s", lead_id, exc)
    finally:
        db.close()


# ─── Scheduled job ────────────────────────────────────────────

def run_home_tuition_jobs() -> None:
    """Hourly: expire stale open leads, remind tutors whose credits expire in ~3 days."""
    db = SessionLocal()
    try:
        now = _now()
        stale = (
            db.query(HomeTuitionLead)
            .filter(HomeTuitionLead.status == LeadStatus.OPEN.value, HomeTuitionLead.open_until < now)
            .with_for_update(skip_locked=True)
            .all()
        )
        for lead in stale:
            lead.status = LeadStatus.EXPIRED.value
            lead.closed_at = now
            lead.closed_by = "system"
            lead.close_reason = "expired"
        db.commit()
        for lead in stale:
            if lead.student:
                _push(lead.student, "Your home tutor request expired",
                      "No tutor took your request in time. Post again if you still need a home tutor.",
                      {"type": "home_tuition_expired", "lead_id": str(lead.id)})

        soon = (
            db.query(TeacherLeadWallet)
            .filter(
                TeacherLeadWallet.credits_balance > 0,
                TeacherLeadWallet.expires_at > now,
                TeacherLeadWallet.expires_at <= now + timedelta(days=3),
                TeacherLeadWallet.expiry_reminder_sent_at.is_(None),
            )
            .all()
        )
        for wallet in soon:
            wallet.expiry_reminder_sent_at = now
        db.commit()
        for wallet in soon:
            teacher = db.query(User).filter(User.id == wallet.teacher_id).first()
            if teacher:
                _push(teacher, "Lead credits expiring soon",
                      f"Your {wallet.credits_balance} lead credits expire on {_date(_aware(wallet.expires_at))}. Use them before they expire.",
                      {"type": "lead_credits_expiring"})
    except Exception as exc:
        db.rollback()
        log.warning("Home tuition job failed: %s", exc)
    finally:
        db.close()


# ─── Lead plans: purchase ─────────────────────────────────────

def plan_dict(plan: LeadPlan) -> dict:
    price = float(plan.price)
    return {
        "id": plan.id,
        "name": plan.name,
        "description": plan.description,
        "price": price,
        "credits": plan.credits,
        "validity_days": plan.validity_days,
        "price_per_lead": round(price / plan.credits, 2) if plan.credits else None,
        "is_popular": plan.is_popular,
        "display_order": plan.display_order,
        "is_active": plan.is_active,
    }


def create_purchase_order(db: Session, teacher: User, plan_id: int) -> dict:
    from app.services.razorpay_service import create_razorpay_order

    plan = db.query(LeadPlan).filter(LeadPlan.id == plan_id, LeadPlan.is_active == True).first()  # noqa: E712
    if not plan:
        raise HTTPException(404, "Plan not found or no longer available.")
    order = create_razorpay_order(
        amount_inr=plan.price,
        receipt=f"lead_{uuid.uuid4().hex[:12]}",
        notes={"type": "lead_plan", "teacher_id": str(teacher.id), "plan_id": str(plan.id)},
    )
    purchase = TeacherLeadPurchase(
        teacher_id=teacher.id,
        plan_id=plan.id,
        plan_name=plan.name,
        credits=plan.credits,
        validity_days=plan.validity_days,
        amount=plan.price,
        status=PurchaseStatus.PENDING.value,
        razorpay_order_id=order["id"],
    )
    db.add(purchase)
    db.commit()
    db.refresh(purchase)
    return {
        "razorpay_order_id": order["id"],
        "amount": int(plan.price * 100),
        "currency": "INR",
        "key_id": settings.RAZORPAY_KEY_ID,
        "purchase_id": purchase.id,
        "plan_name": plan.name,
        "credits": plan.credits,
    }


def activate_purchase(db: Session, razorpay_order_id: str, payment_id: str) -> Optional[TeacherLeadPurchase]:
    """Idempotent: returns the purchase only on the call that activated it."""
    purchase = (
        db.query(TeacherLeadPurchase)
        .filter(TeacherLeadPurchase.razorpay_order_id == razorpay_order_id,
                # "failed" too: Razorpay can capture a retry on the same order after a failed attempt.
                TeacherLeadPurchase.status.in_([PurchaseStatus.PENDING.value, PurchaseStatus.FAILED.value]))
        .with_for_update()
        .first()
    )
    if not purchase:
        return None
    now = _now()
    wallet = _lock_wallet(db, purchase.teacher_id)
    current_expiry = _aware(wallet.expires_at)
    if not current_expiry or current_expiry <= now:
        wallet.credits_balance = 0          # expired credits are gone
        current_expiry = None
    new_expiry = now + timedelta(days=purchase.validity_days)
    wallet.credits_balance += purchase.credits
    wallet.expires_at = max(current_expiry, new_expiry) if current_expiry else new_expiry
    wallet.expiry_reminder_sent_at = None

    purchase.status = PurchaseStatus.PAID.value
    purchase.razorpay_payment_id = payment_id
    purchase.paid_at = now
    purchase.wallet_expires_at = wallet.expires_at
    db.commit()
    db.refresh(purchase)
    return purchase


def fail_purchase(db: Session, razorpay_order_id: str) -> None:
    purchase = db.query(TeacherLeadPurchase).filter(
        TeacherLeadPurchase.razorpay_order_id == razorpay_order_id,
        TeacherLeadPurchase.status == PurchaseStatus.PENDING.value,
    ).first()
    if purchase:
        purchase.status = PurchaseStatus.FAILED.value
        db.commit()


def purchase_dict(p: TeacherLeadPurchase) -> dict:
    return {
        "id": p.id,
        "teacher_id": p.teacher_id,
        "teacher_name": p.teacher.name if p.teacher else None,
        "teacher_phone": p.teacher.phone_number if p.teacher else None,
        "teacher_email": p.teacher.email if p.teacher else None,
        "plan_id": p.plan_id,
        "plan_name": p.plan_name,
        "credits": p.credits,
        "validity_days": p.validity_days,
        "amount": float(p.amount),
        "status": p.status,
        "razorpay_order_id": p.razorpay_order_id,
        "razorpay_payment_id": p.razorpay_payment_id,
        "paid_at": _iso(p.paid_at),
        "wallet_expires_at": _iso(p.wallet_expires_at),
        "created_at": _iso(p.created_at),
        "invoice_number": p.invoice_number,
        "invoice_available": p.status == PurchaseStatus.PAID.value,
        "invoice_email_status": p.invoice_email_status,
        "invoice_email_error": p.invoice_email_error,
        "invoice_emailed_to": p.invoice_emailed_to,
        "invoice_emailed_at": _iso(p.invoice_emailed_at),
    }


# ─── Admin: refunds / closing ─────────────────────────────────

def refund_unlock(db: Session, admin: User, unlock_id: int, reason: str) -> LeadUnlock:
    reason = (reason or "").strip()
    if len(reason) < 3:
        raise HTTPException(400, "Please give a reason for the refund.")
    unlock = db.query(LeadUnlock).filter(LeadUnlock.id == unlock_id).with_for_update().first()
    if not unlock:
        raise HTTPException(404, "Unlock not found")
    if unlock.refunded_at:
        raise HTTPException(400, "This credit was already refunded.")
    wallet = _lock_wallet(db, unlock.teacher_id)
    now = _now()
    expires = _aware(wallet.expires_at)
    if not expires or expires <= now:
        # Credits had expired: give the refunded credit a short window to be usable.
        wallet.credits_balance = 0
        wallet.expires_at = now + timedelta(days=7)
    wallet.credits_balance += 1
    unlock.refunded_at = now
    unlock.refund_reason = reason[:300]
    unlock.refunded_by = admin.id
    db.commit()
    db.refresh(unlock)
    return unlock


def close_by_admin(db: Session, lead_id: int, reason: str) -> HomeTuitionLead:
    reason = (reason or "").strip()
    if len(reason) < 3:
        raise HTTPException(400, "Please give a reason for closing this lead.")
    lead = db.query(HomeTuitionLead).filter(HomeTuitionLead.id == lead_id).with_for_update().first()
    if not lead:
        raise HTTPException(404, "Lead not found")
    if lead.status in (LeadStatus.CLOSED.value, LeadStatus.EXPIRED.value):
        raise HTTPException(400, "This lead is already closed.")
    lead.status = LeadStatus.CLOSED.value
    lead.closed_at = _now()
    lead.closed_by = "admin"
    lead.close_reason = reason[:200]
    db.commit()
    db.refresh(lead)
    return lead


# ─── Lead-plan invoices (Mailgun, no GST) ─────────────────────

def _issue_lead_invoice_number(db: Session, p: TeacherLeadPurchase) -> str:
    if p.invoice_number:
        return p.invoice_number
    seq = db.execute(text("SELECT nextval('lead_invoice_seq')")).scalar_one()
    now = _now()
    p.invoice_number = f"{settings.LEAD_INVOICE_PREFIX}/{_financial_year(now)}/{seq:06d}"
    p.invoice_issued_at = now
    db.flush()
    return p.invoice_number


def _lead_invoice_pdf(p: TeacherLeadPurchase) -> bytes:
    t = p.teacher
    description = (
        f"MyMentor Home Tuition Lead Plan - {p.plan_name}\n"
        f"Lead credits: {p.credits}\n"
        f"Validity: {p.validity_days} days (credits valid till {_date(_aware(p.wallet_expires_at))})"
    )
    return render_invoice_pdf(
        invoice_number=p.invoice_number,
        issued_at=p.invoice_issued_at,
        order_id=p.razorpay_order_id,
        payment_id=p.razorpay_payment_id,
        bill_name=(t.name if t else None) or "Tutor",
        bill_lines=[t.phone_number if t else None, t.email if t else None],
        description=description,
        total=float(p.amount),
        gst=False,
    )


def _lead_invoice_email(p: TeacherLeadPurchase) -> tuple[str, str, str]:
    name = ((p.teacher.name if p.teacher else None) or "there").strip()
    first = name.split()[0] if name else "there"
    total = _money(p.amount)
    valid = _date(_aware(p.wallet_expires_at))
    subject = f"Your MyMentor invoice {p.invoice_number} ({p.plan_name} lead plan)"
    text_body = (
        f"Hi {first},\n\n"
        f"Thank you for buying the {p.plan_name} lead plan. {p.credits} lead credits were added "
        f"to your account (valid till {valid}).\n\n"
        f"Amount paid: {total}\nInvoice No.: {p.invoice_number}\n\n"
        "Your invoice is attached as a PDF.\n\n"
        f"Questions? Reply to this email or write to {settings.INVOICE_SUPPORT_EMAIL}.\n\n"
        "Team MyMentor"
    )
    html_body = f"""\
<div style="font-family:Arial,Helvetica,sans-serif;background:#f8fafc;padding:24px">
  <div style="max-width:560px;margin:0 auto;background:#ffffff;border-radius:12px;padding:28px">
    <div style="font-size:22px;font-weight:bold;color:#5048E5">MyMentor</div>
    <p style="color:#0f172a;font-size:15px">Hi {escape(first)},</p>
    <p style="color:#334155;font-size:14px;line-height:1.5">
      Thank you for buying the <b>{escape(p.plan_name)}</b> lead plan.
      <b>{p.credits} lead credits</b> were added to your account (valid till {escape(valid)}).
      Your invoice is attached as a PDF.
    </p>
    <p style="color:#0f172a;font-size:14px;font-weight:bold">Amount paid: {escape(total)}</p>
    <p style="color:#64748b;font-size:12px">Invoice No. {escape(p.invoice_number or '')}</p>
    <p style="color:#64748b;font-size:12px;line-height:1.5">
      Questions? Just reply to this email or write to {escape(settings.INVOICE_SUPPORT_EMAIL)}.<br>
      {escape(settings.INVOICE_SELLER_NAME)}
    </p>
  </div>
</div>"""
    return subject, html_body, text_body


def send_lead_invoice(db: Session, purchase_id: int, *, to: Optional[str] = None) -> dict:
    p = (
        db.query(TeacherLeadPurchase)
        .options(joinedload(TeacherLeadPurchase.teacher))
        .filter(TeacherLeadPurchase.id == purchase_id)
        .with_for_update(of=TeacherLeadPurchase)
        .first()
    )
    if p is None:
        return {"status": FAILED, "error": "Purchase not found"}
    if p.status != PurchaseStatus.PAID.value:
        db.rollback()
        return {"status": "not_ready", "error": "This purchase has not been paid"}

    _issue_lead_invoice_number(db, p)
    recipient = (to or (p.teacher.email if p.teacher else None) or "").strip()
    error = None
    if not recipient:
        result, error = NO_EMAIL, "The tutor has no email address"
    elif not email_service.is_configured():
        result, error = NOT_CONFIGURED, "Email is not set up on the server"
    else:
        try:
            subject, html_body, text_body = _lead_invoice_email(p)
            safe = (p.invoice_number or str(p.id)).replace("/", "-")
            email_service.send_email(
                to=recipient, subject=subject, html=html_body, text=text_body,
                attachments=[(f"MyMentor-Invoice-{safe}.pdf", _lead_invoice_pdf(p), "application/pdf")],
            )
            result = SENT
        except email_service.EmailError as exc:
            result, error = FAILED, str(exc)
        except Exception as exc:
            log.exception("Lead invoice for purchase %s failed", p.id)
            result, error = FAILED, f"{type(exc).__name__}: {exc}"[:300]

    p.invoice_email_status = result
    p.invoice_email_error = error
    if result == SENT:
        p.invoice_emailed_to = recipient
        p.invoice_emailed_at = _now()
    db.commit()
    return {"status": result, "error": error, "invoice_number": p.invoice_number, "to": recipient or None}


def send_lead_invoice_in_background(purchase_id: int) -> None:
    db = SessionLocal()
    try:
        result = send_lead_invoice(db, purchase_id)
        if result.get("status") != SENT:
            print(f"INFO: lead invoice for purchase {purchase_id}: {result.get('status')} {result.get('error') or ''}")
    except Exception as exc:
        db.rollback()
        print(f"ERROR: lead invoice for purchase {purchase_id} failed: {exc}")
    finally:
        db.close()
