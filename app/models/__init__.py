# Import order matters for SQLAlchemy FK resolution.
# Always import referenced tables BEFORE tables that reference them.

from app.models.exam_category import ExamCategory                     # No dependencies
from app.models.category import Category                              # Depends on ExamCategory
from app.models.user import User, UserRole                            # Depends on Category
from app.models.platform_config import PlatformConfig                 # Depends on User (updated_by FK)
from app.models.student_profile import StudentProfile                 # Depends on User
from app.models.teacher_profile import TeacherProfile, TeacherStatus  # Depends on User
from app.models.syllabus import Syllabus                       # Depends on Category, User
from app.models.quiz import (                                  # Depends on Category, User
    Quiz, QuizQuestion,
    QuizAttempt, QuizAnswer,
    QuizStatus, AttemptStatus,
)
# ── New: Subscription & Payment System ────────────────────────────
from app.models.subscription import (
    SubscriptionPlan, StudentSubscription, SubscriptionStatus
)
from app.models.payment import RazorpayPayment                 # Depends on User, StudentSubscription
from app.models.payout import (                                # Depends on User
    TeacherRate, TeacherEarning, PayoutBatch, TeacherPayout
)
from app.models.session import VideoCallSession, SessionStatus  # Depends on User, StudentSubscription
from app.models.instant_session import (                        # Depends on User, StudentSubscription, VideoCallSession
    InstantSessionRequest, InstantSessionRequestStatus
)
from app.models.availability import (                          # Depends on User
    TeacherAvailability, TeacherAvailabilityOverride
)
from app.models.withdrawal import (                            # Depends on User
    TeacherBankDetails, WithdrawalRequest
)
from app.models.ai_study_planner import (                      # Depends on User
    AiStudentPreference, AiChatMessage, AiStudyPlan, ChatRole
)
from app.models.notification import Notification                  # Depends on User
from app.models.home_tuition import (                          # Depends on User, Category
    HomeTuitionLead, LeadPlan, TeacherLeadWallet, TeacherLeadPurchase,
    LeadUnlock, CityAlias, LeadStatus, PurchaseStatus,
)
from app.models.content_level import ContentLevel                # No dependencies
from app.models.study_planner_v2 import (                      # Depends on User, Category, Syllabus, Chapter
    GoalExam, GoalExamSubject,
    StudyGoal, StudyGoalSubject, StudyTimeSlot,
    StudyCalendarEntry, StudyMcqBank, StudyMcqAttempt,
    StudyChapterSubtopic,
    StudyStreak, StudyBadge, StudentLearningDay,
)

__all__ = [
    # Core
    "ExamCategory",
    "Category",
    "User", "UserRole",
    "PlatformConfig",
    "ContentLevel",
    "StudentProfile",
    "TeacherProfile", "TeacherStatus",
    "Syllabus",
    "Quiz", "QuizQuestion",
    "QuizAttempt", "QuizAnswer",
    "QuizStatus", "AttemptStatus",
    # Subscription & Payment
    "SubscriptionPlan", "StudentSubscription", "SubscriptionStatus",
    "RazorpayPayment",
    "TeacherRate", "TeacherEarning", "PayoutBatch", "TeacherPayout",
    "VideoCallSession", "SessionStatus",
    "InstantSessionRequest", "InstantSessionRequestStatus",
    "TeacherAvailability", "TeacherAvailabilityOverride",
    # Withdrawal
    "TeacherBankDetails", "WithdrawalRequest",
    # AI Study Planner
    "AiStudentPreference", "AiChatMessage", "AiStudyPlan", "ChatRole",
    # Study Planner V2
    "GoalExam", "GoalExamSubject",
    "StudyGoal", "StudyGoalSubject", "StudyTimeSlot",
    "StudyCalendarEntry", "StudyMcqBank", "StudyMcqAttempt", "StudyChapterSubtopic",
    "StudyStreak", "StudyBadge", "StudentLearningDay",
    # Notifications
    "Notification",
]
