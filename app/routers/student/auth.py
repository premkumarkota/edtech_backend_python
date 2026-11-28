from fastapi import APIRouter, Depends, HTTPException, status, File, UploadFile
from datetime import datetime, timezone
from typing import Optional
from sqlalchemy.orm import Session
from app.database import get_db
from app.dependencies import get_current_student
from app.models.user import User, UserRole
from app.schemas.common import MessageResponse
from app.schemas.student import (
    StudentSyncRequest,
    StudentOnboardingRequest,
    StudentCategoryUpdateRequest,
    StudentProfileUpdateRequest,
    StudentProfileResponse,
    StudentSyncResponse,
)
from app.utils.firebase import verify_firebase_token
from app.utils.security import create_access_token
from app.services.storage_service import (
    upload_file,
    ALLOWED_IMAGE_TYPES,
    MAX_PROFILE_AVATAR_MB,
)


router = APIRouter()


@router.post("/sync", response_model=StudentSyncResponse)
def sync_student(request: StudentSyncRequest, db: Session = Depends(get_db)):
    """
    Student Firebase OTP Sync.

    Flow:
    1. Student app verifies phone via Firebase OTP
    2. App sends the Firebase ID token here
    3. Backend verifies token, extracts uid & phone
    4. Creates new user (role=STUDENT) or finds existing
    5. Returns local JWT for subsequent API calls

    IMPORTANT: If this phone is already registered as TEACHER, returns 403.
    """
    # Verify Firebase token
    decoded_token = verify_firebase_token(request.id_token)
    if not decoded_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired Firebase token"
        )

    firebase_uid = decoded_token.get("uid")
    phone_number = decoded_token.get("phone_number")

    if not firebase_uid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Firebase token missing UID"
        )

    # Find existing STUDENT row for this Firebase identity.
    # Same phone can also exist as a TEACHER row — that is intentional and allowed.
    user = db.query(User).filter(
        User.firebase_uid == firebase_uid,
        User.role == UserRole.STUDENT,
    ).first()

    # Re-install / new Firebase UID — match by phone + role
    if not user and phone_number:
        user = db.query(User).filter(
            User.phone_number == phone_number,
            User.role == UserRole.STUDENT,
        ).first()
        if user:
            user.firebase_uid = firebase_uid
            db.commit()
            db.refresh(user)

    is_new_user = False

    if not user:
        # --- NEW STUDENT ---
        user = User(
            firebase_uid=firebase_uid,
            phone_number=phone_number,
            role=UserRole.STUDENT,
            onboarding_completed=False,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        is_new_user = True

    # Create local JWT
    access_token = create_access_token(
        data={"sub": str(user.id), "role": user.role.value}
    )

    return StudentSyncResponse(
        access_token=access_token,
        user=StudentProfileResponse.model_validate(user),
        is_new_user=is_new_user,
    )


def _clean_email(raw: Optional[str]) -> Optional[str]:
    """Trim + lowercase; None when empty. 400 when it doesn't look like an email."""
    email = (raw or "").strip().lower()
    if not email:
        return None
    if "@" not in email or "." not in email.split("@")[-1] or " " in email or len(email) > 255:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Please enter a valid email")
    return email


@router.patch("/onboarding", response_model=StudentProfileResponse)
def complete_student_onboarding(
    request: StudentOnboardingRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_student),
):
    """
    Student completes onboarding by providing name and optional details.
    Called after first sync when is_new_user=true.
    """
    # Email is mandatory: subscription invoices are emailed to it.
    email = _clean_email(request.email) or current_user.email
    if not email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please enter your email address. We send your payment invoices there.",
        )
    existing = db.query(User).filter(
        User.email == email, User.id != current_user.id
    ).first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already in use"
        )

    current_user.name = request.name
    current_user.onboarding_completed = True
    current_user.email = email

    if request.profile_image_url:
        current_user.profile_image_url = request.profile_image_url

    # Validate Category
    from app.models.category import Category
    from app.models.student_profile import StudentProfile
    
    category = db.query(Category).filter(Category.id == request.category_id).first()
    if not category:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Category ID"
        )
    current_user.category_id = request.category_id

    # --- ARCHITECT FIX: Create/Update Student Profile ---
    profile = db.query(StudentProfile).filter(StudentProfile.user_id == current_user.id).first()
    if not profile:
        profile = StudentProfile(user_id=current_user.id)
        db.add(profile)
    
    profile.dob = request.dob
    profile.age = request.age
    profile.school_college = request.school_college
    profile.location = request.location

    # Record consent once; re-sending onboarding never moves the original time.
    now = datetime.now(timezone.utc)
    if request.terms_accepted and not profile.terms_accepted_at:
        profile.terms_accepted_at = now
    if request.guardian_consent and not profile.guardian_consent_at:
        profile.guardian_consent_at = now
    if (request.terms_accepted or request.guardian_consent) and request.consent_version:
        profile.consent_version = request.consent_version[:20]

    db.commit()
    db.refresh(current_user)

    category_name = category.name if category else None

    # Return merged data for the schema
    return {
        **current_user.__dict__,
        "dob": profile.dob,
        "age": profile.age,
        "school_college": profile.school_college,
        "location": profile.location,
        "terms_accepted_at": profile.terms_accepted_at,
        "guardian_consent_at": profile.guardian_consent_at,
        "consent_version": profile.consent_version,
        "category_name": category_name,
    }


def _student_profile_dict(user: User, db: Session) -> dict:
    """Merged User + StudentProfile + category name (same shape as GET /profile)."""
    from app.models.category import Category

    profile = user.student_profile
    category = (
        db.query(Category).filter(Category.id == user.category_id).first()
        if user.category_id
        else None
    )
    return {
        **user.__dict__,
        "dob": profile.dob if profile else None,
        "age": profile.age if profile else None,
        "school_college": profile.school_college if profile else None,
        "location": profile.location if profile else None,
        "terms_accepted_at": profile.terms_accepted_at if profile else None,
        "guardian_consent_at": profile.guardian_consent_at if profile else None,
        "consent_version": profile.consent_version if profile else None,
        "category_name": category.name if category else None,
    }


@router.get("/profile", response_model=StudentProfileResponse)
def get_student_profile(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_student),
):
    """
    Get current student's profile.
    Merges core User data with academic StudentProfile data.
    """
    return _student_profile_dict(current_user, db)


@router.patch("/profile", response_model=StudentProfileResponse)
def update_student_profile(
    request: StudentProfileUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_student),
):
    """Edit personal details from the Profile screen."""
    from datetime import date
    from app.models.student_profile import StudentProfile

    data = request.model_dump(exclude_unset=True)

    if "name" in data:
        name = (data["name"] or "").strip()
        if len(name) < 2:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Please enter your full name")
        current_user.name = name[:100]

    if "email" in data:
        email = _clean_email(data["email"])
        if not email:
            # Email can't be removed — invoices are sent to it.
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Email is required")
        taken = db.query(User).filter(
            User.email == email, User.id != current_user.id
        ).first()
        if taken:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Email already in use")
        current_user.email = email

    profile = db.query(StudentProfile).filter(
        StudentProfile.user_id == current_user.id
    ).first()
    if not profile:
        profile = StudentProfile(user_id=current_user.id)
        db.add(profile)

    if "dob" in data and data["dob"]:
        try:
            dob = date.fromisoformat(data["dob"].strip())
        except ValueError:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Date of birth must be YYYY-MM-DD")
        today = date.today()
        if dob >= today:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Date of birth must be in the past")
        profile.dob = dob.isoformat()
        profile.age = today.year - dob.year - (
            (today.month, today.day) < (dob.month, dob.day)
        )

    if "school_college" in data:
        profile.school_college = (data["school_college"] or "").strip() or None
    if "location" in data:
        profile.location = (data["location"] or "").strip() or None

    db.commit()
    db.refresh(current_user)
    return _student_profile_dict(current_user, db)


@router.patch("/category", response_model=StudentProfileResponse)
def update_student_category(
    request: StudentCategoryUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_student),
):
    """
    Update the student's learning category (home board switcher).
    Study Planner exams/goals then follow this category.
    """
    from app.models.category import Category

    category = db.query(Category).filter(
        Category.id == request.category_id,
        Category.is_active == True,
    ).first()
    if not category:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or inactive category",
        )

    current_user.category_id = request.category_id
    db.commit()
    db.refresh(current_user)
    return _student_profile_dict(current_user, db)


@router.post("/upload-profile-photo", response_model=StudentProfileResponse)
async def upload_student_profile_photo(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_student),
):
    """
    Multipart upload for profile picture (JPEG / PNG / WebP, max 5 MB).
    Saves to object storage, sets users.profile_image_url, returns full profile.
    """
    url = await upload_file(
        file,
        folder=f"students/avatars/{current_user.id}",
        allowed_types=ALLOWED_IMAGE_TYPES,
        max_size_mb=MAX_PROFILE_AVATAR_MB,
    )
    current_user.profile_image_url = url
    db.commit()
    db.refresh(current_user)
    return _student_profile_dict(current_user, db)


@router.post("/logout", response_model=MessageResponse)
def logout_student(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_student),
):
    """
    Best-effort backend logout for student app.
    Clears server-side push token so the logged-out device stops receiving
    student push notifications. JWT remains stateless and is removed client-side.
    """
    current_user.fcm_token = None
    db.commit()
    return {"message": "Logged out successfully", "success": True}
