"""Request bodies for Home Tuition Leads (MVP). Responses are plain dicts built in
app/services/home_tuition_service.py so masking rules live in one place."""
from typing import List, Optional

from pydantic import BaseModel, Field


class LocationPin(BaseModel):
    latitude: float
    longitude: float


class PlaceRequest(BaseModel):
    place_id: str = Field(..., min_length=1, max_length=300)


class TeacherLocationRequest(BaseModel):
    latitude: float
    longitude: float
    locality: Optional[str] = Field(None, max_length=150)   # user-corrected area name


class CreateLeadRequest(BaseModel):
    latitude: float
    longitude: float
    locality: Optional[str] = Field(None, max_length=150)
    category_id: int
    class_or_course: str = Field(..., max_length=100)
    subjects: List[str]
    preferred_times: List[str]                 # morning | afternoon | evening | weekend
    tutor_gender_pref: Optional[str] = "any"   # any | male | female
    budget_per_month: Optional[float] = None
    note: Optional[str] = Field(None, max_length=300)
    consent: bool = False
    guardian_consent: bool = False


class CloseLeadRequest(BaseModel):
    reason: Optional[str] = Field(None, max_length=200)   # found_tutor | not_needed | other text
    found_via_mymentor: Optional[bool] = None


class LeadPlanOrderRequest(BaseModel):
    plan_id: int


class LeadPlanVerifyRequest(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


class LeadPlanUpsert(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    description: Optional[str] = None
    price: float = Field(..., gt=0)
    credits: int = Field(..., ge=1, le=10000)
    validity_days: int = Field(..., ge=1, le=3650)
    is_popular: bool = False
    display_order: int = 0
    is_active: bool = True


class LeadPlanPatch(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    description: Optional[str] = None
    price: Optional[float] = Field(None, gt=0)
    credits: Optional[int] = Field(None, ge=1, le=10000)
    validity_days: Optional[int] = Field(None, ge=1, le=3650)
    is_popular: Optional[bool] = None
    display_order: Optional[int] = None
    is_active: Optional[bool] = None


class ReasonRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=300)


class ResendInvoiceRequest(BaseModel):
    to: Optional[str] = None


class HomeTuitionSettingsUpdate(BaseModel):
    lead_open_days: Optional[int] = None
    lead_release_hours: Optional[int] = None
    lead_max_releases: Optional[int] = None
    lead_max_active_requests: Optional[int] = None


class CityAliasRequest(BaseModel):
    alias: str = Field(..., min_length=2, max_length=100)
    city: str = Field(..., min_length=2, max_length=100)
