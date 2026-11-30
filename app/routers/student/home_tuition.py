"""
Student — Home Tuition requests (free for students)
POST /api/student/home-tuition/requests                 Post a request (pin → city on server)
GET  /api/student/home-tuition/requests                 My requests (+ assigned tutor name/phone)
POST /api/student/home-tuition/requests/{id}/close      "I found a tutor" / not needed
POST /api/student/home-tuition/requests/{id}/release    Tutor didn't help → reopen for others
GET  /api/student/home-tuition/settings                 Limits the app shows (release hours etc.)
"""
from fastapi import APIRouter, BackgroundTasks, Depends
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.dependencies import get_onboarded_student
from app.models.home_tuition import HomeTuitionLead
from app.models.user import User
from app.schemas.home_tuition import CloseLeadRequest, CreateLeadRequest
from app.services import home_tuition_service as svc

router = APIRouter()


def _one(db: Session, lead: HomeTuitionLead) -> dict:
    return svc.lead_for_student(db, lead, svc._category_names(db, [lead.category_id]))


@router.get("/settings")
def get_settings(db: Session = Depends(get_db), student: User = Depends(get_onboarded_student)):
    return svc.all_settings(db)


@router.post("/requests")
def create_request(body: CreateLeadRequest, background_tasks: BackgroundTasks,
                   db: Session = Depends(get_db), student: User = Depends(get_onboarded_student)):
    lead = svc.create_lead(db, student, body)
    background_tasks.add_task(svc.notify_new_lead_in_background, lead.id)
    return _one(db, lead)


@router.get("/requests")
def list_requests(db: Session = Depends(get_db), student: User = Depends(get_onboarded_student)):
    leads = (
        db.query(HomeTuitionLead)
        .options(joinedload(HomeTuitionLead.assigned_teacher))
        .filter(HomeTuitionLead.student_id == student.id)
        .order_by(HomeTuitionLead.posted_at.desc())
        .all()
    )
    boards = svc._category_names(db, [l.category_id for l in leads])
    return {"requests": [svc.lead_for_student(db, l, boards) for l in leads]}


@router.post("/requests/{lead_id}/close")
def close_request(lead_id: int, body: CloseLeadRequest, db: Session = Depends(get_db),
                  student: User = Depends(get_onboarded_student)):
    lead = svc.close_by_student(db, student, lead_id, body.reason, body.found_via_mymentor)
    return _one(db, lead)


@router.post("/requests/{lead_id}/release")
def release_request(lead_id: int, background_tasks: BackgroundTasks,
                    db: Session = Depends(get_db), student: User = Depends(get_onboarded_student)):
    lead, previous_teacher = svc.release_by_student(db, student, lead_id)
    from app.models.home_tuition import LeadUnlock
    earlier = tuple(
        tid for (tid,) in db.query(LeadUnlock.teacher_id).filter(LeadUnlock.lead_id == lead.id).all()
    )
    background_tasks.add_task(svc.notify_new_lead_in_background, lead.id, earlier, True)
    return _one(db, lead)
