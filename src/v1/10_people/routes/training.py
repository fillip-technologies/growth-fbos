"""
Training routes: courses, scheduled sessions, enrolments, attendance, completion/certificates,
and training needs.

Everyone holds `people.training.read` for their own records (and managers may nominate direct reports
and raise needs for them). Setting up courses and sessions, marking attendance, and recording
completion/certificates require `people.training.manage`.
"""

import uuid
from datetime import date
from typing import Annotated, Optional

from fastapi import APIRouter, Body, Depends, Query, status

import permissions
from dependencies import (
    CurrentActor,
    DatabaseSession,
    get_documents_client,
    get_identity_client,
    get_management_client,
    require_permission,
)
from schemas.common import PageResponse
from schemas.training import (
    AttendanceItem,
    CourseCategory,
    CourseCreate,
    CourseResponse,
    CourseStatus,
    CourseUpdate,
    EnrollmentComplete,
    EnrollmentCreate,
    EnrollmentFeedback,
    EnrollmentListResponse,
    EnrollmentResponse,
    EnrollmentStatus,
    NeedStatus,
    SessionCancel,
    SessionCreate,
    SessionResponse,
    SessionStatus,
    SessionUpdate,
    TrainingNeedCreate,
    TrainingNeedResponse,
    TrainingNeedUpdate,
    TrainingSummaryResponse,
    WorkerMiniRef,
    WorkerTrainingRecord,
)
from schemas.worker_documents import PhotoLinkResponse
from services.documents_client import DocumentsClient
from services.identity_client import IdentityClient
from services.management_client import ManagementClient
import services.training as service

router = APIRouter(tags=["training"])

CAN_READ = Depends(require_permission(permissions.TRAINING_READ))
CAN_MANAGE = Depends(require_permission(permissions.TRAINING_MANAGE))
Identity = Annotated[IdentityClient, Depends(get_identity_client)]
Management = Annotated[ManagementClient, Depends(get_management_client)]
Documents = Annotated[DocumentsClient, Depends(get_documents_client)]


# --- Courses ------------------------------------------------------------------


@router.get("/training-courses", response_model=PageResponse[CourseResponse], dependencies=[CAN_READ])
async def list_courses(
    session: DatabaseSession,
    actor: CurrentActor,
    category: Optional[CourseCategory] = Query(None),
    status_: Optional[CourseStatus] = Query(None, alias="status"),
    q: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[CourseResponse]:
    """Browse active training courses (retired courses are visible only with `people.training.manage`)."""
    return await service.list_courses(
        session, actor, category=category, status=status_, q=q, limit=limit, cursor=cursor
    )


@router.post(
    "/training-courses",
    response_model=CourseResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE],
)
async def create_course(
    payload: CourseCreate, session: DatabaseSession, actor: CurrentActor, management: Management
) -> CourseResponse:
    course = await service.create_course(session, actor, management, payload)
    await session.commit()
    return course


@router.get("/training-courses/{course_id}", response_model=CourseResponse, dependencies=[CAN_READ])
async def get_course(course_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor) -> CourseResponse:
    return await service.get_course(session, actor, course_id)


@router.patch("/training-courses/{course_id}", response_model=CourseResponse, dependencies=[CAN_MANAGE])
async def update_course(
    course_id: uuid.UUID,
    payload: CourseUpdate,
    session: DatabaseSession,
    actor: CurrentActor,
    management: Management,
) -> CourseResponse:
    course = await service.update_course(session, actor, management, course_id, payload)
    await session.commit()
    return course


# --- Sessions -----------------------------------------------------------------


@router.get("/training-sessions", response_model=PageResponse[SessionResponse], dependencies=[CAN_READ])
async def list_sessions(
    session: DatabaseSession,
    actor: CurrentActor,
    course_id: Optional[uuid.UUID] = Query(None),
    status_: Optional[SessionStatus] = Query(None, alias="status"),
    from_: Optional[str] = Query(None, alias="from"),
    to: Optional[str] = Query(None),
    unit_id: Optional[uuid.UUID] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[SessionResponse]:
    """Open sessions the caller may enrol in, or every session for `people.training.manage`."""
    return await service.list_sessions(
        session,
        actor,
        course_id=course_id,
        status=status_,
        from_raw=from_,
        to_raw=to,
        unit_id=unit_id,
        limit=limit,
        cursor=cursor,
    )


@router.post(
    "/training-sessions",
    response_model=SessionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE],
)
async def create_session(payload: SessionCreate, session: DatabaseSession, actor: CurrentActor) -> SessionResponse:
    created = await service.create_session(session, actor, payload)
    await session.commit()
    return created


@router.get("/training-sessions/{session_id}", response_model=SessionResponse, dependencies=[CAN_READ])
async def get_session(session_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor) -> SessionResponse:
    return await service.get_session(session, actor, session_id)


@router.patch("/training-sessions/{session_id}", response_model=SessionResponse, dependencies=[CAN_MANAGE])
async def update_session(
    session_id: uuid.UUID, payload: SessionUpdate, session: DatabaseSession, actor: CurrentActor
) -> SessionResponse:
    updated = await service.update_session(session, actor, session_id, payload)
    await session.commit()
    return updated


@router.post("/training-sessions/{session_id}/cancellation", response_model=SessionResponse, dependencies=[CAN_MANAGE])
async def cancel_session(
    session_id: uuid.UUID, payload: SessionCancel, session: DatabaseSession, actor: CurrentActor
) -> SessionResponse:
    """Cancel a session and its open enrolments (reason required)."""
    cancelled = await service.cancel_session(session, actor, session_id, payload.reason)
    await session.commit()
    return cancelled


# --- Enrolments, attendance, completion & feedback ----------------------------


@router.post(
    "/training-sessions/{session_id}/enrollments",
    response_model=EnrollmentResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_READ],
)
async def create_enrollment(
    session_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    payload: EnrollmentCreate = Body(default_factory=EnrollmentCreate),
) -> EnrollmentResponse:
    """Self-enrol (empty worker_id) or nominate a direct report / managed employee."""
    created = await service.create_enrollment(session, actor, session_id, payload)
    await session.commit()
    return created


@router.post("/training-enrollments/{enrollment_id}/acceptance", response_model=EnrollmentResponse, dependencies=[CAN_READ])
async def accept_enrollment(
    enrollment_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor
) -> EnrollmentResponse:
    """Accept a nominated training enrolment."""
    accepted = await service.accept_enrollment(session, actor, enrollment_id)
    await session.commit()
    return accepted


@router.post("/training-enrollments/{enrollment_id}/cancellation", response_model=EnrollmentResponse, dependencies=[CAN_READ])
async def cancel_enrollment(
    enrollment_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor
) -> EnrollmentResponse:
    """Cancel an enrolment (before session start for self/manager; any time for `manage`)."""
    cancelled = await service.cancel_enrollment(session, actor, enrollment_id)
    await session.commit()
    return cancelled


@router.patch(
    "/training-sessions/{session_id}/attendance",
    response_model=EnrollmentListResponse,
    dependencies=[CAN_MANAGE],
)
async def mark_attendance(
    session_id: uuid.UUID, payload: list[AttendanceItem], session: DatabaseSession, actor: CurrentActor
) -> EnrollmentListResponse:
    """Mark attendance for a session in one atomic batch (all rows validated first)."""
    rows = await service.mark_attendance(session, actor, session_id, payload)
    await session.commit()
    return EnrollmentListResponse(data=rows)


@router.post("/training-enrollments/{enrollment_id}/completion", response_model=EnrollmentResponse, dependencies=[CAN_MANAGE])
async def complete_enrollment(
    enrollment_id: uuid.UUID, payload: EnrollmentComplete, session: DatabaseSession, actor: CurrentActor
) -> EnrollmentResponse:
    """Record completion or failure, optional certificate details, and close matching needs."""
    completed = await service.complete_enrollment(session, actor, enrollment_id, payload)
    await session.commit()
    return completed


@router.post("/training-enrollments/{enrollment_id}/feedback", response_model=EnrollmentResponse, dependencies=[CAN_READ])
async def submit_feedback(
    enrollment_id: uuid.UUID, payload: EnrollmentFeedback, session: DatabaseSession, actor: CurrentActor
) -> EnrollmentResponse:
    """Submit post-completion feedback once."""
    updated = await service.submit_feedback(session, actor, enrollment_id, payload)
    await session.commit()
    return updated


@router.get("/training-enrollments/{enrollment_id}/certificate-file", response_model=PhotoLinkResponse, dependencies=[CAN_READ])
async def get_certificate_file(
    enrollment_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor, documents: Documents
) -> PhotoLinkResponse:
    """Short-lived download link for the certificate file stored under the employee record."""
    link = await service.get_certificate_file_link(session, actor, enrollment_id, documents)
    return PhotoLinkResponse(url=link.url, expires_at=link.expires_at, file_name=link.file_name)


@router.get("/training-enrollments", response_model=PageResponse[EnrollmentResponse], dependencies=[CAN_READ])
async def list_enrollments(
    session: DatabaseSession,
    actor: CurrentActor,
    worker_id: Optional[uuid.UUID] = Query(None),
    session_id: Optional[uuid.UUID] = Query(None),
    status_: Optional[EnrollmentStatus] = Query(None, alias="status"),
    from_: Optional[str] = Query(None, alias="from"),
    to: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[EnrollmentResponse]:
    """Own and direct reports' enrolments, or everyone's for HR."""
    return await service.list_enrollments(
        session,
        actor,
        worker_id=worker_id,
        session_id=session_id,
        status=status_,
        from_raw=from_,
        to_raw=to,
        limit=limit,
        cursor=cursor,
    )


# --- Training needs -----------------------------------------------------------


@router.post(
    "/training-needs",
    response_model=TrainingNeedResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_READ],
)
async def create_need(
    payload: TrainingNeedCreate, session: DatabaseSession, actor: CurrentActor
) -> TrainingNeedResponse:
    need = await service.create_need(session, actor, payload)
    await session.commit()
    return need


@router.get("/training-needs", response_model=PageResponse[TrainingNeedResponse], dependencies=[CAN_READ])
async def list_needs(
    session: DatabaseSession,
    actor: CurrentActor,
    worker_id: Optional[uuid.UUID] = Query(None),
    appraisal_id: Optional[uuid.UUID] = Query(None),
    status_: Optional[NeedStatus] = Query(None, alias="status"),
    unit_id: Optional[uuid.UUID] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[TrainingNeedResponse]:
    return await service.list_needs(
        session,
        actor,
        worker_id=worker_id,
        appraisal_id=appraisal_id,
        status=status_,
        unit_id=unit_id,
        limit=limit,
        cursor=cursor,
    )


@router.patch("/training-needs/{need_id}", response_model=TrainingNeedResponse, dependencies=[CAN_READ])
async def update_need(
    need_id: uuid.UUID, payload: TrainingNeedUpdate, session: DatabaseSession, actor: CurrentActor
) -> TrainingNeedResponse:
    need = await service.update_need(session, actor, need_id, payload)
    await session.commit()
    return need


# --- Person record & summary (TS3) --------------------------------------------


@router.get("/workers/me/direct-reports", response_model=list[WorkerMiniRef], dependencies=[CAN_READ])
async def list_my_direct_reports(session: DatabaseSession, actor: CurrentActor) -> list[WorkerMiniRef]:
    """The caller's active direct reports, whom they may nominate and raise training needs for."""
    return await service.my_direct_reports(session, actor)



@router.get("/workers/{worker_id}/training", response_model=WorkerTrainingRecord, dependencies=[CAN_READ])
async def get_worker_training(
    worker_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor
) -> WorkerTrainingRecord:
    """An employee's enrolments, certificates (60-day expiry state), open needs, and completed hours."""
    return await service.get_worker_training(session, actor, worker_id)


@router.get("/training/summary", response_model=TrainingSummaryResponse, dependencies=[CAN_MANAGE])
async def get_training_summary(
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
    from_date: date = Query(..., alias="from"),
    to_date: date = Query(..., alias="to"),
    unit_id: Optional[uuid.UUID] = Query(None),
    include_sub_units: bool = Query(False),
) -> TrainingSummaryResponse:
    """Company or unit training summary (at most 366 days) and expiring certificates."""
    return await service.get_training_summary(
        session,
        actor,
        identity,
        from_date,
        to_date,
        unit_id=unit_id,
        include_sub_units=include_sub_units,
    )
