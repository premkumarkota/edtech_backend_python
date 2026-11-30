"""
Admin — Home Tuition Leads (mounted at /api/admin/home-tuition)
GET    /overview                          Revenue + counts
GET    /plans                             All lead plans (incl. disabled)
POST   /plans                             Create
PUT    /plans/{id}                        Edit (partial)
DELETE /plans/{id}                        Disable (soft — never hard-deleted)
GET    /leads?status=&city=&category_id=  Leads (full contact details)
GET    /leads/{id}                        Lead + unlock history
POST   /leads/{id}/close                  {reason} spam / fake
GET    /purchases?status=                 Lead plan purchases
POST   /purchases/{id}/resend-invoice     {to?}
GET    /unlocks                           Unlock history
POST   /unlocks/{id}/refund               {reason} → +1 credit to the tutor
GET/PUT /settings                         open days, release hours, max releases, max active requests
GET    /cities                            Cities seen in leads / tutor profiles (with counts)
GET/POST /city-aliases, DELETE /city-aliases/{id}   City Merge
"""
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.dependencies import require_admin
from app.models.home_tuition import (
    CityAlias, HomeTuitionLead, LeadPlan, LeadStatus, LeadUnlock, PurchaseStatus,
    TeacherLeadPurchase,
)
from app.models.teacher_profile import TeacherProfile
from app.models.user import User
from app.schemas.home_tuition import (
    CityAliasRequest, HomeTuitionSettingsUpdate, LeadPlanPatch, LeadPlanUpsert,
    ReasonRequest, ResendInvoiceRequest,
)
from app.services import home_tuition_service as svc
from app.services.subscription_invoice import SENT

router = APIRouter()


def _iso(dt):
    return dt.isoformat() if dt else None


def _lead_admin(lead: HomeTuitionLead, boards: dict, unlocks: Optional[list] = None) -> dict:
    data = svc._lead_core(lead, boards)
    s, t = lead.student, lead.assigned_teacher
    data.update({
        "note": lead.note,
        "student_id": lead.student_id,
        "student_name": s.name if s else None,
        "student_phone": s.phone_number if s else None,
        "assigned_teacher_id": lead.assigned_teacher_id,
        "assigned_teacher_name": t.name if t else None,
        "assigned_at": _iso(lead.assigned_at),
        "release_count": lead.release_count,
        "open_until": _iso(lead.open_until),
        "closed_at": _iso(lead.closed_at),
        "closed_by": lead.closed_by,
        "close_reason": lead.close_reason,
        "found_via_mymentor": lead.found_via_mymentor,
        "latitude": float(lead.latitude),
        "longitude": float(lead.longitude),
    })
    if unlocks is not None:
        data["unlocks"] = [_unlock_admin(u, include_lead=False) for u in unlocks]
    return data


def _unlock_admin(u: LeadUnlock, include_lead: bool = True) -> dict:
    out = {
        "id": u.id,
        "lead_id": u.lead_id,
        "teacher_id": u.teacher_id,
        "teacher_name": u.teacher.name if u.teacher else None,
        "teacher_phone": u.teacher.phone_number if u.teacher else None,
        "unlocked_at": _iso(u.unlocked_at),
        "released_at": _iso(u.released_at),
        "refunded_at": _iso(u.refunded_at),
        "refund_reason": u.refund_reason,
    }
    if include_lead and u.lead:
        lead = u.lead
        out.update({
            "student_name": lead.student.name if lead.student else None,
            "student_phone": lead.student.phone_number if lead.student else None,
            "city": lead.city,
            "locality": lead.locality,
            "class_or_course": lead.class_or_course,
            "subjects": lead.subjects or [],
            "lead_status": lead.status,
        })
    return out


# ── Overview ──────────────────────────────────────────────────

@router.get("/overview")
def overview(db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    now = datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    paid = db.query(TeacherLeadPurchase).filter(TeacherLeadPurchase.status == PurchaseStatus.PAID.value)

    def revenue(since=None):
        q = db.query(func.coalesce(func.sum(TeacherLeadPurchase.amount), 0)).filter(
            TeacherLeadPurchase.status == PurchaseStatus.PAID.value)
        if since:
            q = q.filter(TeacherLeadPurchase.paid_at >= since)
        return float(q.scalar() or 0)

    counts = dict(db.query(HomeTuitionLead.status, func.count(HomeTuitionLead.id))
                  .group_by(HomeTuitionLead.status).all())
    total_leads = sum(counts.values())
    ever_taken = db.query(func.count(func.distinct(LeadUnlock.lead_id))).scalar() or 0
    released = db.query(func.count(LeadUnlock.id)).filter(LeadUnlock.released_at.isnot(None)).scalar() or 0
    unlocks_total = db.query(func.count(LeadUnlock.id)).scalar() or 0
    return {
        "revenue": {"today": revenue(today), "this_month": revenue(month_start), "all_time": revenue()},
        "purchases_paid": paid.count(),
        "leads": {
            "total": total_leads,
            "open": counts.get(LeadStatus.OPEN.value, 0),
            "assigned": counts.get(LeadStatus.ASSIGNED.value, 0),
            "closed": counts.get(LeadStatus.CLOSED.value, 0),
            "expired": counts.get(LeadStatus.EXPIRED.value, 0),
        },
        "unlocks_total": unlocks_total,
        "unlocks_this_month": db.query(func.count(LeadUnlock.id)).filter(LeadUnlock.unlocked_at >= month_start).scalar() or 0,
        "unlock_rate": round(ever_taken / total_leads * 100, 1) if total_leads else 0,
        "release_rate": round(released / unlocks_total * 100, 1) if unlocks_total else 0,
        "open_by_city": [
            {"city": c, "open": n} for c, n in
            db.query(HomeTuitionLead.city, func.count(HomeTuitionLead.id))
            .filter(HomeTuitionLead.status == LeadStatus.OPEN.value)
            .group_by(HomeTuitionLead.city).order_by(func.count(HomeTuitionLead.id).desc()).limit(10).all()
        ],
    }


# ── Plans ─────────────────────────────────────────────────────

def _plan_with_sales(db: Session, plan: LeadPlan) -> dict:
    data = svc.plan_dict(plan)
    sold, revenue = db.query(func.count(TeacherLeadPurchase.id), func.coalesce(func.sum(TeacherLeadPurchase.amount), 0)) \
        .filter(TeacherLeadPurchase.plan_id == plan.id, TeacherLeadPurchase.status == PurchaseStatus.PAID.value).one()
    data.update({"sold": sold, "revenue": float(revenue or 0)})
    return data


def _only_one_popular(db: Session, plan: LeadPlan) -> None:
    if plan.is_popular:
        db.query(LeadPlan).filter(LeadPlan.id != plan.id, LeadPlan.is_popular == True) \
            .update({LeadPlan.is_popular: False}, synchronize_session=False)  # noqa: E712


@router.get("/plans")
def list_plans(db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    plans = db.query(LeadPlan).order_by(LeadPlan.display_order.asc(), LeadPlan.price.asc()).all()
    return [_plan_with_sales(db, p) for p in plans]


@router.post("/plans")
def create_plan(body: LeadPlanUpsert, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    plan = LeadPlan(**body.model_dump())
    plan.name = plan.name.strip()
    db.add(plan)
    db.flush()
    _only_one_popular(db, plan)
    db.commit()
    db.refresh(plan)
    return _plan_with_sales(db, plan)


@router.put("/plans/{plan_id}")
def update_plan(plan_id: int, body: LeadPlanPatch, db: Session = Depends(get_db),
                admin: User = Depends(require_admin)):
    plan = db.query(LeadPlan).filter(LeadPlan.id == plan_id).first()
    if not plan:
        raise HTTPException(404, "Plan not found")
    for key, value in body.model_dump(exclude_unset=True).items():
        if value is not None or key == "description":
            setattr(plan, key, value.strip() if isinstance(value, str) and key == "name" else value)
    _only_one_popular(db, plan)
    db.commit()
    db.refresh(plan)
    return _plan_with_sales(db, plan)


@router.delete("/plans/{plan_id}")
def disable_plan(plan_id: int, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    plan = db.query(LeadPlan).filter(LeadPlan.id == plan_id).first()
    if not plan:
        raise HTTPException(404, "Plan not found")
    plan.is_active = False
    db.commit()
    return {"message": "Plan disabled. Tutors who already bought it keep their credits."}


# ── Leads ─────────────────────────────────────────────────────

@router.get("/leads")
def list_leads(status: Optional[str] = None, city: Optional[str] = None,
               category_id: Optional[int] = None, q: Optional[str] = None,
               limit: int = Query(200, ge=1, le=1000),
               db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    query = db.query(HomeTuitionLead).options(
        joinedload(HomeTuitionLead.student), joinedload(HomeTuitionLead.assigned_teacher))
    if status and status != "all":
        query = query.filter(HomeTuitionLead.status == status)
    if city:
        query = query.filter(func.lower(HomeTuitionLead.city) == city.strip().lower())
    if category_id:
        query = query.filter(HomeTuitionLead.category_id == category_id)
    leads = query.order_by(HomeTuitionLead.posted_at.desc()).limit(limit).all()
    if q:
        needle = q.strip().lower()
        leads = [l for l in leads if needle in " ".join(str(x or "") for x in (
            l.id, l.student.name if l.student else "", l.student.phone_number if l.student else "",
            l.city, l.locality, l.class_or_course, " ".join(l.subjects or []))).lower()]
    boards = svc._category_names(db, [l.category_id for l in leads])
    return [_lead_admin(l, boards) for l in leads]


@router.get("/leads/{lead_id}")
def lead_detail(lead_id: int, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    lead = db.query(HomeTuitionLead).filter(HomeTuitionLead.id == lead_id).first()
    if not lead:
        raise HTTPException(404, "Lead not found")
    unlocks = (db.query(LeadUnlock).options(joinedload(LeadUnlock.teacher))
               .filter(LeadUnlock.lead_id == lead.id).order_by(LeadUnlock.unlocked_at.asc()).all())
    return _lead_admin(lead, svc._category_names(db, [lead.category_id]), unlocks)


@router.post("/leads/{lead_id}/close")
def close_lead(lead_id: int, body: ReasonRequest, db: Session = Depends(get_db),
               admin: User = Depends(require_admin)):
    lead = svc.close_by_admin(db, lead_id, body.reason)
    return _lead_admin(lead, svc._category_names(db, [lead.category_id]))


# ── Purchases ─────────────────────────────────────────────────

@router.get("/purchases")
def list_purchases(status: Optional[str] = "paid", limit: int = Query(300, ge=1, le=2000),
                   db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    query = db.query(TeacherLeadPurchase).options(joinedload(TeacherLeadPurchase.teacher))
    if status and status != "all":
        query = query.filter(TeacherLeadPurchase.status == status)
    rows = query.order_by(TeacherLeadPurchase.created_at.desc()).limit(limit).all()
    return [svc.purchase_dict(p) for p in rows]


@router.post("/purchases/{purchase_id}/resend-invoice")
def resend_invoice(purchase_id: int, body: ResendInvoiceRequest, db: Session = Depends(get_db),
                   admin: User = Depends(require_admin)):
    to = (body.to or "").strip().lower() or None
    if to and ("@" not in to or "." not in to.split("@")[-1]):
        raise HTTPException(400, "Please enter a valid email")
    result = svc.send_lead_invoice(db, purchase_id, to=to)
    if result["status"] != SENT:
        raise HTTPException(400, result.get("error") or "Invoice email failed")
    return {"message": f"Invoice {result['invoice_number']} sent to {result['to']}", **result}


# ── Unlocks ───────────────────────────────────────────────────

@router.get("/unlocks")
def list_unlocks(limit: int = Query(300, ge=1, le=2000), db: Session = Depends(get_db),
                 admin: User = Depends(require_admin)):
    rows = (db.query(LeadUnlock)
            .options(joinedload(LeadUnlock.teacher),
                     joinedload(LeadUnlock.lead).joinedload(HomeTuitionLead.student))
            .order_by(LeadUnlock.unlocked_at.desc()).limit(limit).all())
    return [_unlock_admin(u) for u in rows]


@router.post("/unlocks/{unlock_id}/refund")
def refund(unlock_id: int, body: ReasonRequest, db: Session = Depends(get_db),
           admin: User = Depends(require_admin)):
    unlock = svc.refund_unlock(db, admin, unlock_id, body.reason)
    return {"message": "1 credit returned to the tutor", "unlock_id": unlock.id,
            "wallet": svc.wallet_state(db, unlock.teacher_id)}


# ── Settings + City Merge ─────────────────────────────────────

@router.get("/settings")
def get_settings(db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    return svc.all_settings(db)


@router.put("/settings")
def put_settings(body: HomeTuitionSettingsUpdate, db: Session = Depends(get_db),
                 admin: User = Depends(require_admin)):
    return svc.update_settings(db, admin.id, body.model_dump(exclude_unset=True))


@router.get("/cities")
def cities(db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    lead_counts = dict(db.query(HomeTuitionLead.city, func.count(HomeTuitionLead.id))
                       .group_by(HomeTuitionLead.city).all())
    tutor_counts = dict(db.query(TeacherProfile.city, func.count(TeacherProfile.id))
                        .filter(TeacherProfile.city.isnot(None)).group_by(TeacherProfile.city).all())
    names = sorted(set(lead_counts) | set(tutor_counts), key=lambda c: (c or "").lower())
    return [{"city": c, "leads": lead_counts.get(c, 0), "tutors": tutor_counts.get(c, 0)} for c in names if c]


@router.get("/city-aliases")
def list_aliases(db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    return [{"id": a.id, "alias": a.alias, "city": a.city}
            for a in db.query(CityAlias).order_by(CityAlias.alias.asc()).all()]


@router.post("/city-aliases")
def add_alias(body: CityAliasRequest, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    alias, city = body.alias.strip().lower(), body.city.strip()
    if alias == city.lower():
        raise HTTPException(400, "Alias and city are the same")
    if db.query(CityAlias).filter(CityAlias.alias == alias).first():
        raise HTTPException(400, "This alias already exists")
    row = CityAlias(alias=alias, city=city)
    db.add(row)
    # Re-label existing leads/tutors so matching works immediately.
    db.query(HomeTuitionLead).filter(func.lower(HomeTuitionLead.city) == alias) \
        .update({HomeTuitionLead.city: city}, synchronize_session=False)
    db.query(TeacherProfile).filter(func.lower(TeacherProfile.city) == alias) \
        .update({TeacherProfile.city: city}, synchronize_session=False)
    db.commit()
    db.refresh(row)
    return {"id": row.id, "alias": row.alias, "city": row.city}


@router.delete("/city-aliases/{alias_id}")
def delete_alias(alias_id: int, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    row = db.query(CityAlias).filter(CityAlias.id == alias_id).first()
    if not row:
        raise HTTPException(404, "Alias not found")
    db.delete(row)
    db.commit()
    return {"message": "Alias removed. Already merged leads and tutors keep the merged city."}
