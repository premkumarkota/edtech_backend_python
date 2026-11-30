"""
Tutor — Home Tuition Leads + Lead Plans (mounted at /api/teacher)
GET  /profile/location                 My teaching location
PUT  /profile/location                 Set it from a pin {latitude, longitude, locality?}
GET  /leads/summary                    Dashboard card: open leads in my city/board, credits
GET  /leads?tab=available|mine&my_subjects=false
POST /leads/{id}/unlock                Exclusive unlock (1 credit; 402 no credits; 409 taken)
GET  /lead-plans                       Active plans
GET  /lead-plans/me                    Credits + expiry
GET  /lead-plans/purchases             My purchase history
POST /lead-plans/create-order          {plan_id} → Razorpay order
POST /lead-plans/verify-payment        Razorpay signature → credits added (webhook also does it)
"""
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy import and_, exists, func
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.dependencies import get_current_teacher
from app.models.home_tuition import (
    HomeTuitionLead, LeadPlan, LeadStatus, LeadUnlock, PurchaseStatus, TeacherLeadPurchase,
)
from app.models.teacher_profile import TeacherProfile
from app.models.user import User
from app.schemas.home_tuition import (
    LeadPlanOrderRequest, LeadPlanVerifyRequest, TeacherLocationRequest,
)
from app.services import geo_service
from app.services import home_tuition_service as svc
from app.services.razorpay_service import verify_payment_signature

router = APIRouter()


def _profile(db: Session, teacher: User) -> TeacherProfile:
    profile = db.query(TeacherProfile).filter(TeacherProfile.user_id == teacher.id).first()
    if not profile:
        raise HTTPException(400, "Please complete your profile first.")
    return profile


# ── Location ──────────────────────────────────────────────────

@router.get("/profile/location")
def get_location(db: Session = Depends(get_db), teacher: User = Depends(get_current_teacher)):
    return svc.teacher_location_dict(_profile(db, teacher))


@router.put("/profile/location")
def set_location(body: TeacherLocationRequest, db: Session = Depends(get_db),
                 teacher: User = Depends(get_current_teacher)):
    profile = _profile(db, teacher)
    svc.apply_teacher_location(db, profile, body.latitude, body.longitude, body.locality)
    db.commit()
    db.refresh(profile)
    return svc.teacher_location_dict(profile)


# ── Leads ─────────────────────────────────────────────────────

@router.get("/leads/summary")
def leads_summary(db: Session = Depends(get_db), teacher: User = Depends(get_current_teacher)):
    """Never errors for the dashboard card: tells the app what state to show."""
    profile = db.query(TeacherProfile).filter(TeacherProfile.user_id == teacher.id).first()
    approved = bool(profile and profile.status == "approved")
    has_location = bool(profile and profile.latitude is not None and profile.city)
    open_leads = 0
    if approved and has_location and teacher.category_id:
        open_leads = db.query(func.count(HomeTuitionLead.id)).filter(
            HomeTuitionLead.status == LeadStatus.OPEN.value,
            HomeTuitionLead.category_id == teacher.category_id,
            geo_service.city_filter(HomeTuitionLead.city, profile.city),
            ~exists().where(and_(LeadUnlock.lead_id == HomeTuitionLead.id,
                                 LeadUnlock.teacher_id == teacher.id)),
        ).scalar()
    my_count = db.query(func.count(LeadUnlock.id)).filter(LeadUnlock.teacher_id == teacher.id).scalar()
    board = svc._category_names(db, [teacher.category_id]).get(teacher.category_id) if teacher.category_id else None
    return {
        "approved": approved,
        "has_location": has_location,
        "city": profile.city if profile else None,
        "category_name": board,
        "open_leads": open_leads,
        "my_leads": my_count,
        "wallet": svc.wallet_state(db, teacher.id),
    }


@router.get("/leads")
def list_leads(tab: str = Query("available", pattern="^(available|mine)$"),
               my_subjects: bool = False,
               db: Session = Depends(get_db), teacher: User = Depends(get_current_teacher)):
    profile = svc.require_lead_teacher(db, teacher)
    if tab == "mine":
        items = svc.my_leads(db, teacher, profile)
    else:
        items = svc.available_leads(db, teacher, profile, my_subjects_only=my_subjects)
    return {
        "tab": tab,
        "city": profile.city,
        "leads": items,
        "wallet": svc.wallet_state(db, teacher.id),
    }


@router.post("/leads/{lead_id}/unlock")
def unlock(lead_id: int, background_tasks: BackgroundTasks,
           db: Session = Depends(get_db), teacher: User = Depends(get_current_teacher)):
    profile = svc.require_lead_teacher(db, teacher)
    lead, newly, credits_left = svc.unlock_lead(db, teacher, profile, lead_id)
    if newly:
        background_tasks.add_task(svc.notify_after_unlock_in_background, lead_id, teacher.id, credits_left)
    return {"lead": lead, "newly_unlocked": newly, "wallet": svc.wallet_state(db, teacher.id)}


# ── Lead plans ────────────────────────────────────────────────

@router.get("/lead-plans")
def list_plans(db: Session = Depends(get_db), teacher: User = Depends(get_current_teacher)):
    plans = (
        db.query(LeadPlan)
        .filter(LeadPlan.is_active == True)  # noqa: E712
        .order_by(LeadPlan.display_order.asc(), LeadPlan.price.asc())
        .all()
    )
    return {"plans": [svc.plan_dict(p) for p in plans], "wallet": svc.wallet_state(db, teacher.id)}


@router.get("/lead-plans/me")
def my_wallet(db: Session = Depends(get_db), teacher: User = Depends(get_current_teacher)):
    return svc.wallet_state(db, teacher.id)


@router.get("/lead-plans/purchases")
def my_purchases(db: Session = Depends(get_db), teacher: User = Depends(get_current_teacher)):
    rows = (
        db.query(TeacherLeadPurchase)
        .options(joinedload(TeacherLeadPurchase.teacher))
        .filter(TeacherLeadPurchase.teacher_id == teacher.id,
                TeacherLeadPurchase.status == PurchaseStatus.PAID.value)
        .order_by(TeacherLeadPurchase.paid_at.desc())
        .all()
    )
    return {"purchases": [svc.purchase_dict(p) for p in rows]}


@router.post("/lead-plans/create-order")
def create_order(body: LeadPlanOrderRequest, db: Session = Depends(get_db),
                 teacher: User = Depends(get_current_teacher)):
    svc.require_lead_teacher(db, teacher, need_location=False)
    return svc.create_purchase_order(db, teacher, body.plan_id)


@router.post("/lead-plans/verify-payment")
def verify_payment(body: LeadPlanVerifyRequest, background_tasks: BackgroundTasks,
                   db: Session = Depends(get_db), teacher: User = Depends(get_current_teacher)):
    if not verify_payment_signature(body.razorpay_order_id, body.razorpay_payment_id, body.razorpay_signature):
        raise HTTPException(400, "Payment verification failed. If money was deducted, it will be added automatically or refunded.")
    purchase = db.query(TeacherLeadPurchase).filter(
        TeacherLeadPurchase.razorpay_order_id == body.razorpay_order_id,
        TeacherLeadPurchase.teacher_id == teacher.id,
    ).first()
    if not purchase:
        raise HTTPException(404, "Order not found.")
    activated = svc.activate_purchase(db, body.razorpay_order_id, body.razorpay_payment_id)
    if activated is not None:
        background_tasks.add_task(svc.send_lead_invoice_in_background, activated.id)
    db.refresh(purchase)
    return {
        "purchase_id": purchase.id,
        "status": purchase.status,
        "credits_added": purchase.credits if purchase.status == PurchaseStatus.PAID.value else 0,
        "wallet": svc.wallet_state(db, teacher.id),
    }
