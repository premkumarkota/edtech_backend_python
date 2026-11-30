"""
Home Tuition Leads (MVP) — see features/home_tuition_leads_mvp_brd.md

HomeTuitionLead      — a student's "I need a home tutor" request (exclusive: 1 lead = 1 tutor)
LeadPlan             — admin-defined credit packs tutors buy (price, credits, validity)
TeacherLeadPurchase  — one Razorpay purchase of a LeadPlan (pending → paid)
TeacherLeadWallet    — a tutor's single credit balance + expiry (credits stack, later expiry wins)
LeadUnlock           — a tutor taking a lead (one row per lead per tutor)
CityAlias            — admin "City Merge": Google city name → canonical city
"""
import enum

from sqlalchemy import (
    Column, Integer, String, Text, Boolean, Numeric, DateTime, ForeignKey,
    UniqueConstraint, Index,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.database import Base


class LeadStatus(str, enum.Enum):
    OPEN = "open"          # waiting for a tutor
    ASSIGNED = "assigned"  # a tutor unlocked it (exclusive)
    CLOSED = "closed"      # student found a tutor / cancelled, or admin closed
    EXPIRED = "expired"    # nobody took it in time


class PurchaseStatus(str, enum.Enum):
    PENDING = "pending"
    PAID = "paid"
    FAILED = "failed"


class HomeTuitionLead(Base):
    __tablename__ = "home_tuition_leads"

    id          = Column(Integer, primary_key=True, index=True)
    student_id  = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    category_id = Column(Integer, ForeignKey("categories.id"), nullable=False, index=True)  # board

    class_or_course   = Column(String(100), nullable=False)
    subjects          = Column(JSONB, nullable=False, default=list)      # ["Maths", "Physics"]
    preferred_times   = Column(JSONB, nullable=False, default=list)      # ["morning", "evening"]
    tutor_gender_pref = Column(String(10), nullable=False, default="any")  # any | male | female
    budget_per_month  = Column(Numeric(10, 2), nullable=True)
    note              = Column(String(300), nullable=True)

    # Location (server-resolved from the pin; never a full address)
    latitude  = Column(Numeric(9, 6), nullable=False)
    longitude = Column(Numeric(9, 6), nullable=False)
    city      = Column(String(100), nullable=False, index=True)
    locality  = Column(String(150), nullable=True)
    pin_code  = Column(String(10), nullable=True)

    status = Column(String(20), nullable=False, default=LeadStatus.OPEN.value, index=True)
    assigned_teacher_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    assigned_at   = Column(DateTime(timezone=True), nullable=True)
    release_count = Column(Integer, nullable=False, default=0)

    consent_at          = Column(DateTime(timezone=True), nullable=False)
    guardian_consent_at = Column(DateTime(timezone=True), nullable=True)

    posted_at          = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    open_until         = Column(DateTime(timezone=True), nullable=False)   # expiry while open
    closed_at          = Column(DateTime(timezone=True), nullable=True)
    close_reason       = Column(String(200), nullable=True)
    closed_by          = Column(String(10), nullable=True)                 # student | admin | system
    found_via_mymentor = Column(Boolean, nullable=True)

    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    student          = relationship("User", foreign_keys=[student_id])
    assigned_teacher = relationship("User", foreign_keys=[assigned_teacher_id])
    category         = relationship("Category")

    __table_args__ = (
        Index("ix_home_tuition_leads_match", "status", "category_id", "city"),
    )


class LeadPlan(Base):
    __tablename__ = "lead_plans"

    id            = Column(Integer, primary_key=True, index=True)
    name          = Column(String(100), nullable=False)
    description   = Column(Text, nullable=True)
    price         = Column(Numeric(10, 2), nullable=False)
    credits       = Column(Integer, nullable=False)
    validity_days = Column(Integer, nullable=False)
    is_popular    = Column(Boolean, nullable=False, default=False)
    display_order = Column(Integer, nullable=False, default=0)
    is_active     = Column(Boolean, nullable=False, default=True)
    created_at    = Column(DateTime(timezone=True), server_default=func.now())
    updated_at    = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class TeacherLeadWallet(Base):
    __tablename__ = "teacher_lead_wallets"

    id              = Column(Integer, primary_key=True, index=True)
    teacher_id      = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False)
    credits_balance = Column(Integer, nullable=False, default=0)
    expires_at      = Column(DateTime(timezone=True), nullable=True)
    expiry_reminder_sent_at = Column(DateTime(timezone=True), nullable=True)
    updated_at      = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class TeacherLeadPurchase(Base):
    __tablename__ = "teacher_lead_purchases"

    id            = Column(Integer, primary_key=True, index=True)
    teacher_id    = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    plan_id       = Column(Integer, ForeignKey("lead_plans.id"), nullable=False)
    # Snapshot of the plan at purchase time
    plan_name     = Column(String(100), nullable=False)
    credits       = Column(Integer, nullable=False)
    validity_days = Column(Integer, nullable=False)
    amount        = Column(Numeric(10, 2), nullable=False)

    status              = Column(String(20), nullable=False, default=PurchaseStatus.PENDING.value, index=True)
    razorpay_order_id   = Column(String(100), unique=True, nullable=False)
    razorpay_payment_id = Column(String(100), unique=True, nullable=True)
    paid_at             = Column(DateTime(timezone=True), nullable=True)
    wallet_expires_at   = Column(DateTime(timezone=True), nullable=True)   # wallet expiry after this purchase

    # Invoice (Mailgun) — same shape as student_subscriptions.invoice_*
    invoice_number       = Column(String(40), unique=True, nullable=True)
    invoice_issued_at    = Column(DateTime(timezone=True), nullable=True)
    invoice_email_status = Column(String(20), nullable=True)
    invoice_email_error  = Column(Text, nullable=True)
    invoice_emailed_to   = Column(String(255), nullable=True)
    invoice_emailed_at   = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    teacher = relationship("User", foreign_keys=[teacher_id])
    plan    = relationship("LeadPlan")


class LeadUnlock(Base):
    __tablename__ = "lead_unlocks"

    id          = Column(Integer, primary_key=True, index=True)
    lead_id     = Column(Integer, ForeignKey("home_tuition_leads.id", ondelete="CASCADE"), nullable=False, index=True)
    teacher_id  = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    unlocked_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    released_at = Column(DateTime(timezone=True), nullable=True)   # student released the lead from this tutor
    refunded_at   = Column(DateTime(timezone=True), nullable=True) # admin gave the credit back
    refund_reason = Column(String(300), nullable=True)
    refunded_by   = Column(Integer, ForeignKey("users.id"), nullable=True)

    lead    = relationship("HomeTuitionLead")
    teacher = relationship("User", foreign_keys=[teacher_id])

    __table_args__ = (
        UniqueConstraint("lead_id", "teacher_id", name="uq_lead_unlock_lead_teacher"),
    )


class CityAlias(Base):
    __tablename__ = "city_aliases"

    id         = Column(Integer, primary_key=True, index=True)
    alias      = Column(String(100), unique=True, nullable=False)   # stored lowercase
    city       = Column(String(100), nullable=False)                # canonical display name
    created_at = Column(DateTime(timezone=True), server_default=func.now())
