"""
Training courses, sessions, enrolments, attendance, completion/certificates, and training needs.
"""

import calendar
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import and_, false, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

import permissions
from exceptions import (
    ConflictError,
    PeopleServiceError,
    PermissionDeniedError,
    UnitsUnavailableError,
    ValidationFailedError,
    WorkerNotFoundError,
)
from models.appraisal import Appraisal
from models.training import (
    COURSE_ACTIVE,
    COURSE_RETIRED,
    ENROLL_ATTENDED,
    ENROLL_CANCELLED,
    ENROLL_COMPLETED,
    ENROLL_ENROLLED,
    ENROLL_FAILED,
    ENROLL_NO_SHOW,
    ENROLL_NOMINATED,
    NEED_DONE,
    NEED_DROPPED,
    NEED_OPEN,
    NEED_PLANNED,
    NEED_PRIORITIES,
    SESSION_CANCELLED,
    SESSION_COMPLETED,
    SESSION_IN_PROGRESS,
    SESSION_OPEN,
    SESSION_PLANNED,
    TrainingCourse,
    TrainingEnrollment,
    TrainingNeed,
    TrainingSession,
)
from models.worker import Worker, WorkerBankAccount, WorkerDocument
from schemas.common import PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.training import (
    AttendanceItem,
    CourseCreate,
    CourseRef,
    CourseResponse,
    CourseUpdate,
    EnrollmentComplete,
    EnrollmentCreate,
    EnrollmentFeedback,
    EnrollmentResponse,
    ExpiringCertificateItem,
    SessionCreate,
    SessionResponse,
    SessionUpdate,
    TrainingCategorySummary,
    TrainingNeedCreate,
    TrainingNeedResponse,
    TrainingNeedUpdate,
    TrainingSummaryResponse,
    TrainingUnitSummary,
    WorkerMiniRef,
    WorkerTrainingEnrollment,
    WorkerTrainingRecord,
)
from services.access_scope import load_worker, refuse_self_decision, worker_scope
from services.appraisals import sees_all as appraisal_sees_all
from services.appraisals import takes_part as appraisal_takes_part
from services.documents_client import DocumentsClient, FileLink
from services.identity_client import Actor, IdentityClient
from services.management_client import ManagementClient
from services.pagination import _after_cursor, paginate

ACTIVE_ENROLLMENT_STATUSES = (
    ENROLL_NOMINATED,
    ENROLL_ENROLLED,
    ENROLL_ATTENDED,
    ENROLL_COMPLETED,
    ENROLL_FAILED,
    ENROLL_NO_SHOW,
)
OPEN_ENROLLMENT_STATUSES = (ENROLL_NOMINATED, ENROLL_ENROLLED)
ATTENDANCE_MARKABLE_STATUSES = (ENROLL_NOMINATED, ENROLL_ENROLLED, ENROLL_ATTENDED, ENROLL_NO_SHOW)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _add_months(start: date, months: int) -> date:
    total = (start.year * 12 + (start.month - 1)) + months
    year, month_zero = divmod(total, 12)
    month = month_zero + 1
    day = min(start.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _parse_bound(raw: str, *, field: str, is_end: bool) -> tuple[datetime, bool]:
    """Parse an ISO date or datetime query bound. Returns `(dt_utc, exclusive_upper)`."""
    text = raw.strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            day = date.fromisoformat(text)
        except ValueError as exc:
            raise ValidationFailedError(field, "Must be an ISO date or datetime") from exc
        if is_end:
            return datetime.combine(day + timedelta(days=1), time.min, tzinfo=timezone.utc), True
        return datetime.combine(day, time.min, tzinfo=timezone.utc), False
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationFailedError(field, "Must be an ISO date or datetime") from exc
    return _as_utc(dt), False


def sees_all_training(actor: Actor) -> bool:
    if actor.has(permissions.TRAINING_MANAGE):
        return True
    return actor.has(permissions.TRAINING_READ) and not actor.only_own(permissions.TRAINING_READ)


async def _caller_worker(session: AsyncSession, actor: Actor) -> Optional[Worker]:
    return (
        await session.execute(
            select(Worker).where(Worker.organization_id == actor.organization_id, Worker.user_id == actor.user_id)
        )
    ).scalar_one_or_none()


async def _require_caller_worker(session: AsyncSession, actor: Actor) -> Worker:
    worker = await _caller_worker(session, actor)
    if worker is None:
        raise WorkerNotFoundError()
    return worker


def _is_direct_manager(caller_worker: Optional[Worker], target_worker: Worker) -> bool:
    return (
        caller_worker is not None
        and caller_worker.status != "exited"
        and target_worker.manager_id == caller_worker.id
    )


def _can_manage_worker(actor: Actor, target_worker: Worker) -> bool:
    if not actor.has(permissions.TRAINING_MANAGE):
        return False
    return worker_scope(actor, permissions.TRAINING_MANAGE).covers(target_worker)


def _can_see_worker_records(actor: Actor, caller_worker: Optional[Worker], target_worker: Worker) -> bool:
    if sees_all_training(actor):
        return worker_scope(actor, permissions.TRAINING_MANAGE, permissions.TRAINING_READ).covers(target_worker)
    if target_worker.user_id is not None and target_worker.user_id == actor.user_id:
        return True
    return _is_direct_manager(caller_worker, target_worker)


def _worker_ref(worker: Worker) -> WorkerMiniRef:
    return WorkerMiniRef(
        id=worker.id,
        name=f"{worker.first_name} {worker.last_name}".strip(),
        worker_code=worker.worker_code,
        unit_id=worker.unit_id,
    )


def _course_ref(course: TrainingCourse) -> CourseRef:
    return CourseRef(
        id=course.id,
        code=course.code,
        title=course.title,
        category=course.category,
        delivery=course.delivery,
        duration_hours=float(course.duration_hours),
        validity_months=course.validity_months,
        status=course.status,
    )


def _course_response(course: TrainingCourse) -> CourseResponse:
    return CourseResponse(
        id=course.id,
        code=course.code,
        title=course.title,
        description=course.description,
        category=course.category,
        delivery=course.delivery,
        provider=course.provider,
        duration_hours=float(course.duration_hours),
        validity_months=course.validity_months,
        skill_codes=list(course.skill_codes or []),
        link_url=course.link_url,
        status=course.status,
        version=course.version,
        created_at=course.created_at,
        updated_at=course.updated_at,
    )


def _session_response(session_obj: TrainingSession, course: TrainingCourse, enrolled_count: int) -> SessionResponse:
    return SessionResponse(
        id=session_obj.id,
        course_id=session_obj.course_id,
        course=_course_ref(course),
        title=session_obj.title,
        starts_at=session_obj.starts_at,
        ends_at=session_obj.ends_at,
        location=session_obj.location,
        trainer_user_id=session_obj.trainer_user_id,
        trainer_name=session_obj.trainer_name,
        capacity=session_obj.capacity,
        unit_ids=[uuid.UUID(str(u)) for u in (session_obj.unit_ids or [])],
        status=session_obj.status,
        notes=session_obj.notes,
        cancellation_reason=session_obj.cancellation_reason,
        enrolled_count=enrolled_count,
        version=session_obj.version,
        created_at=session_obj.created_at,
        updated_at=session_obj.updated_at,
    )


def _enrollment_response(
    enrollment: TrainingEnrollment,
    session_obj: TrainingSession,
    course: TrainingCourse,
    worker: Worker,
) -> EnrollmentResponse:
    return EnrollmentResponse(
        id=enrollment.id,
        session_id=enrollment.session_id,
        course_id=course.id,
        course_code=course.code,
        course_title=course.title,
        course_category=course.category,
        duration_hours=float(course.duration_hours),
        session_title=session_obj.title,
        session_starts_at=session_obj.starts_at,
        session_ends_at=session_obj.ends_at,
        session_location=session_obj.location,
        worker_id=worker.id,
        worker=_worker_ref(worker),
        user_id=enrollment.user_id,
        unit_id=enrollment.unit_id,
        source=enrollment.source,
        need_id=enrollment.need_id,
        status=enrollment.status,
        nominated_by=enrollment.nominated_by,
        score=float(enrollment.score) if enrollment.score is not None else None,
        completed_at=enrollment.completed_at,
        feedback_rating=enrollment.feedback_rating,
        feedback_comment=enrollment.feedback_comment,
        certificate_number=enrollment.certificate_number,
        certificate_issued_on=enrollment.certificate_issued_on,
        certificate_expires_on=enrollment.certificate_expires_on,
        certificate_document_id=enrollment.certificate_document_id,
        version=enrollment.version,
        created_at=enrollment.created_at,
        updated_at=enrollment.updated_at,
    )


def _need_response(
    need: TrainingNeed,
    worker: Worker,
    course: Optional[TrainingCourse],
) -> TrainingNeedResponse:
    return TrainingNeedResponse(
        id=need.id,
        worker_id=need.worker_id,
        worker=_worker_ref(worker),
        unit_id=worker.unit_id,
        course_id=need.course_id,
        course_code=course.code if course else None,
        course_title=course.title if course else None,
        topic=need.topic,
        priority=need.priority,
        source=need.source,
        appraisal_id=need.appraisal_id,
        raised_by=need.raised_by,
        note=need.note,
        status=need.status,
        closed_by_enrollment_id=need.closed_by_enrollment_id,
        closed_note=need.closed_note,
        due_by=need.due_by,
        version=need.version,
        created_at=need.created_at,
        updated_at=need.updated_at,
    )


async def _validate_skill_codes(
    management: ManagementClient, organization_id: uuid.UUID, skill_codes: list[str]
) -> None:
    if not skill_codes:
        return
    known = await management.skill_codes(organization_id)
    unknown = [code for code in skill_codes if code not in known]
    if unknown:
        raise PeopleServiceError(
            422,
            "UNKNOWN_SKILL",
            f"Unknown skill code(s): {', '.join(unknown)}",
        )


async def _load_course(
    session: AsyncSession, organization_id: uuid.UUID, course_id: uuid.UUID, *, lock: bool = False
) -> TrainingCourse:
    query = select(TrainingCourse).where(
        TrainingCourse.id == course_id, TrainingCourse.organization_id == organization_id
    )
    if lock:
        query = query.with_for_update()
    course = (await session.execute(query)).scalar_one_or_none()
    if course is None:
        raise PeopleServiceError(404, "COURSE_NOT_FOUND", "Training course not found")
    return course


async def _load_session(
    session: AsyncSession, organization_id: uuid.UUID, session_id: uuid.UUID, *, lock: bool = False
) -> TrainingSession:
    query = select(TrainingSession).where(
        TrainingSession.id == session_id, TrainingSession.organization_id == organization_id
    )
    if lock:
        query = query.with_for_update()
    row = (await session.execute(query)).scalar_one_or_none()
    if row is None:
        raise PeopleServiceError(404, "TRAINING_SESSION_NOT_FOUND", "Training session not found")
    return row


async def _load_enrollment(
    session: AsyncSession, organization_id: uuid.UUID, enrollment_id: uuid.UUID, *, lock: bool = False
) -> TrainingEnrollment:
    query = select(TrainingEnrollment).where(
        TrainingEnrollment.id == enrollment_id, TrainingEnrollment.organization_id == organization_id
    )
    if lock:
        query = query.with_for_update()
    row = (await session.execute(query)).scalar_one_or_none()
    if row is None:
        raise PeopleServiceError(404, "ENROLLMENT_NOT_FOUND", "Training enrolment not found")
    return row


async def _load_need(
    session: AsyncSession, organization_id: uuid.UUID, need_id: uuid.UUID, *, lock: bool = False
) -> TrainingNeed:
    query = select(TrainingNeed).where(
        TrainingNeed.id == need_id, TrainingNeed.organization_id == organization_id
    )
    if lock:
        query = query.with_for_update()
    row = (await session.execute(query)).scalar_one_or_none()
    if row is None:
        raise PeopleServiceError(404, "TRAINING_NEED_NOT_FOUND", "Training need not found")
    return row


# --- Courses ------------------------------------------------------------------


async def list_courses(
    session: AsyncSession,
    actor: Actor,
    *,
    category: Optional[str] = None,
    status: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[CourseResponse]:
    query = select(TrainingCourse).where(TrainingCourse.organization_id == actor.organization_id)
    if not actor.has(permissions.TRAINING_MANAGE):
        query = query.where(TrainingCourse.status == COURSE_ACTIVE)
    if status is not None:
        query = query.where(TrainingCourse.status == status)
    if category is not None:
        query = query.where(TrainingCourse.category == category)
    if q and q.strip():
        term = f"%{q.strip()}%"
        query = query.where(or_(TrainingCourse.code.ilike(term), TrainingCourse.title.ilike(term)))

    rows, page = await paginate(session, query, TrainingCourse, limit, cursor, order_by=TrainingCourse.code)
    return PageResponse(data=[_course_response(row) for row in rows], page=page)


async def create_course(
    session: AsyncSession, actor: Actor, management: ManagementClient, payload: CourseCreate
) -> CourseResponse:
    existing = (
        await session.execute(
            select(TrainingCourse.id).where(
                TrainingCourse.organization_id == actor.organization_id,
                TrainingCourse.code == payload.code,
            )
        )
    ).first()
    if existing is not None:
        raise ConflictError(f"A course with code '{payload.code}' already exists.", code="COURSE_CODE_EXISTS")

    await _validate_skill_codes(management, actor.organization_id, payload.skill_codes)

    course = TrainingCourse(
        organization_id=actor.organization_id,
        code=payload.code,
        title=payload.title,
        description=payload.description,
        category=payload.category,
        delivery=payload.delivery,
        provider=payload.provider,
        duration_hours=payload.duration_hours,
        validity_months=payload.validity_months,
        skill_codes=payload.skill_codes,
        link_url=payload.link_url,
        status=COURSE_ACTIVE,
        created_by=actor.user_id,
        version=1,
    )
    session.add(course)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise ConflictError(f"A course with code '{payload.code}' already exists.", code="COURSE_CODE_EXISTS") from exc
    await session.refresh(course)
    return _course_response(course)


async def get_course(session: AsyncSession, actor: Actor, course_id: uuid.UUID) -> CourseResponse:
    course = await _load_course(session, actor.organization_id, course_id)
    if course.status == COURSE_RETIRED and not actor.has(permissions.TRAINING_MANAGE):
        raise PeopleServiceError(404, "COURSE_NOT_FOUND", "Training course not found")
    return _course_response(course)


async def update_course(
    session: AsyncSession,
    actor: Actor,
    management: ManagementClient,
    course_id: uuid.UUID,
    payload: CourseUpdate,
) -> CourseResponse:
    course = await _load_course(session, actor.organization_id, course_id, lock=True)
    if course.version != payload.version:
        raise ConflictError("Course was updated by someone else; reload and try again.", code="VERSION_CONFLICT")

    changes = payload.model_dump(exclude_unset=True)
    changes.pop("version", None)
    if "code" in changes and changes["code"] is not None and changes["code"] != course.code:
        clash = (
            await session.execute(
                select(TrainingCourse.id).where(
                    TrainingCourse.organization_id == actor.organization_id,
                    TrainingCourse.code == changes["code"],
                    TrainingCourse.id != course.id,
                )
            )
        ).first()
        if clash is not None:
            raise ConflictError(f"A course with code '{changes['code']}' already exists.", code="COURSE_CODE_EXISTS")

    if "skill_codes" in changes and changes["skill_codes"] is not None:
        await _validate_skill_codes(management, actor.organization_id, changes["skill_codes"])

    for field_name, value in changes.items():
        if field_name in ("code", "title", "category", "delivery", "duration_hours", "status", "skill_codes") and value is None:
            raise ValidationFailedError(field_name, "cannot be null")
        setattr(course, field_name, value)
    course.version += 1
    try:
        await session.flush()
    except IntegrityError as exc:
        raise ConflictError("Course code already exists.", code="COURSE_CODE_EXISTS") from exc
    await session.refresh(course)
    return _course_response(course)


# --- Sessions -----------------------------------------------------------------


def _session_allows_unit(session_obj: TrainingSession, unit_id: Optional[uuid.UUID]) -> bool:
    allowed = {str(u) for u in (session_obj.unit_ids or [])}
    if not allowed:
        return True
    return unit_id is not None and str(unit_id) in allowed


async def _enrolled_counts(session: AsyncSession, session_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not session_ids:
        return {}
    rows = await session.execute(
        select(TrainingEnrollment.session_id, func.count())
        .where(
            TrainingEnrollment.session_id.in_(session_ids),
            TrainingEnrollment.status.in_(ACTIVE_ENROLLMENT_STATUSES),
        )
        .group_by(TrainingEnrollment.session_id)
    )
    return {sid: int(cnt) for sid, cnt in rows}


async def _courses_by_id(session: AsyncSession, course_ids: list[uuid.UUID]) -> dict[uuid.UUID, TrainingCourse]:
    unique = list(dict.fromkeys(course_ids))
    if not unique:
        return {}
    rows = (await session.execute(select(TrainingCourse).where(TrainingCourse.id.in_(unique)))).scalars().all()
    return {c.id: c for c in rows}


async def list_sessions(
    session: AsyncSession,
    actor: Actor,
    *,
    course_id: Optional[uuid.UUID] = None,
    status: Optional[str] = None,
    from_raw: Optional[str] = None,
    to_raw: Optional[str] = None,
    unit_id: Optional[uuid.UUID] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[SessionResponse]:
    manage_view = actor.has(permissions.TRAINING_MANAGE)
    query = select(TrainingSession).where(TrainingSession.organization_id == actor.organization_id)
    if course_id is not None:
        query = query.where(TrainingSession.course_id == course_id)
    if not manage_view:
        query = query.where(TrainingSession.status == SESSION_OPEN)
    if status is not None:
        query = query.where(TrainingSession.status == status)
    if from_raw:
        from_dt, _ = _parse_bound(from_raw, field="from", is_end=False)
        query = query.where(TrainingSession.ends_at >= from_dt)
    if to_raw:
        to_dt, exclusive = _parse_bound(to_raw, field="to", is_end=True)
        if exclusive:
            query = query.where(TrainingSession.starts_at < to_dt)
        else:
            query = query.where(TrainingSession.starts_at <= to_dt)

    caller_worker = None if manage_view else await _caller_worker(session, actor)

    def _matches_unit_rules(row: TrainingSession) -> bool:
        if unit_id is not None and not _session_allows_unit(row, unit_id):
            return False
        if not manage_view and not _session_allows_unit(row, caller_worker.unit_id if caller_worker else None):
            return False
        return True

    if unit_id is None and manage_view:
        rows, page = await paginate(
            session, query, TrainingSession, limit, cursor, order_by=TrainingSession.starts_at
        )
    else:
        # Filter JSON unit_ids in Python in batches so SQLite and MySQL behave identically.
        ordered = query.order_by(TrainingSession.starts_at.asc(), TrainingSession.id.asc())
        if cursor:
            ordered = ordered.where(_after_cursor(decode_cursor(cursor), TrainingSession.starts_at, TrainingSession, False))
        batch_size = max(limit * 2, 50)
        matched: list[TrainingSession] = []
        last_seen: Optional[TrainingSession] = None
        while len(matched) <= limit:
            batch_query = ordered
            if last_seen is not None:
                batch_query = batch_query.where(
                    or_(
                        TrainingSession.starts_at > last_seen.starts_at,
                        and_(TrainingSession.starts_at == last_seen.starts_at, TrainingSession.id > last_seen.id),
                    )
                )
            batch = list((await session.execute(batch_query.limit(batch_size))).scalars().all())
            if not batch:
                break
            for item in batch:
                if _matches_unit_rules(item):
                    matched.append(item)
                    if len(matched) > limit:
                        break
            if len(batch) < batch_size:
                break
            last_seen = batch[-1]

        has_more = len(matched) > limit
        rows = matched[:limit]
        next_cursor = None
        if has_more and rows:
            last = rows[-1]
            next_cursor = encode_cursor({"key": last.starts_at.isoformat(), "id": str(last.id)})
        page = PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit)

    courses = await _courses_by_id(session, [r.course_id for r in rows])
    counts = await _enrolled_counts(session, [r.id for r in rows])
    return PageResponse(
        data=[_session_response(r, courses[r.course_id], counts.get(r.id, 0)) for r in rows if r.course_id in courses],
        page=page,
    )


async def get_session(session: AsyncSession, actor: Actor, session_id: uuid.UUID) -> SessionResponse:
    row = await _load_session(session, actor.organization_id, session_id)
    if not actor.has(permissions.TRAINING_MANAGE):
        caller_worker = await _caller_worker(session, actor)
        if row.status != SESSION_OPEN or not _session_allows_unit(row, caller_worker.unit_id if caller_worker else None):
            raise PeopleServiceError(404, "TRAINING_SESSION_NOT_FOUND", "Training session not found")
    course = await _load_course(session, actor.organization_id, row.course_id)
    counts = await _enrolled_counts(session, [row.id])
    return _session_response(row, course, counts.get(row.id, 0))


async def create_session(session: AsyncSession, actor: Actor, payload: SessionCreate) -> SessionResponse:
    course = await _load_course(session, actor.organization_id, payload.course_id)
    if course.status == COURSE_RETIRED:
        raise ConflictError("Cannot schedule a session for a retired course.", code="COURSE_RETIRED")

    row = TrainingSession(
        organization_id=actor.organization_id,
        course_id=course.id,
        title=payload.title.strip() if payload.title else None,
        starts_at=_as_utc(payload.starts_at),
        ends_at=_as_utc(payload.ends_at),
        location=payload.location.strip() if payload.location else None,
        trainer_user_id=payload.trainer_user_id,
        trainer_name=payload.trainer_name.strip() if payload.trainer_name else None,
        capacity=payload.capacity,
        unit_ids=[str(u) for u in payload.unit_ids],
        status=payload.status,
        notes=payload.notes,
        created_by=actor.user_id,
        version=1,
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    return _session_response(row, course, 0)


async def update_session(
    session: AsyncSession, actor: Actor, session_id: uuid.UUID, payload: SessionUpdate
) -> SessionResponse:
    row = await _load_session(session, actor.organization_id, session_id, lock=True)
    if payload.version is not None and row.version != payload.version:
        raise ConflictError("Session was updated by someone else; reload and try again.", code="VERSION_CONFLICT")
    if row.status in (SESSION_CANCELLED, SESSION_COMPLETED):
        raise ConflictError(f"A {row.status} session cannot be changed.", code="INVALID_STATE_TRANSITION")

    course = await _load_course(session, actor.organization_id, row.course_id)
    changes = payload.model_dump(exclude_unset=True)
    changes.pop("version", None)

    if changes.get("status") == SESSION_OPEN and course.status == COURSE_RETIRED:
        raise ConflictError("Cannot open a session for a retired course.", code="COURSE_RETIRED")

    new_start = _as_utc(changes.get("starts_at") or row.starts_at)
    new_end = _as_utc(changes.get("ends_at") or row.ends_at)
    if new_end <= new_start:
        raise ValidationFailedError("ends_at", "ends_at must be after starts_at")

    counts = await _enrolled_counts(session, [row.id])
    enrolled_count = counts.get(row.id, 0)
    if "capacity" in changes and changes["capacity"] is not None and changes["capacity"] < enrolled_count:
        raise ConflictError(
            f"Capacity ({changes['capacity']}) cannot be less than current enrolments ({enrolled_count}).",
            code="CAPACITY_BELOW_ENROLLED",
        )

    for field_name, value in changes.items():
        if field_name in ("starts_at", "ends_at"):
            if value is None:
                raise ValidationFailedError(field_name, "cannot be null")
            value = _as_utc(value)
        elif field_name == "unit_ids":
            value = [str(u) for u in (value or [])]
        elif field_name in ("title", "location", "trainer_name") and isinstance(value, str):
            value = value.strip() or None
        elif field_name == "status" and value is None:
            raise ValidationFailedError("status", "cannot be null")
        setattr(row, field_name, value)

    row.version += 1
    await session.flush()
    await session.refresh(row)
    return _session_response(row, course, enrolled_count)


async def cancel_session(
    session: AsyncSession, actor: Actor, session_id: uuid.UUID, reason: str
) -> SessionResponse:
    row = await _load_session(session, actor.organization_id, session_id, lock=True)
    if row.status in (SESSION_CANCELLED, SESSION_COMPLETED):
        raise ConflictError(f"A {row.status} session cannot be cancelled.", code="INVALID_STATE_TRANSITION")

    course = await _load_course(session, actor.organization_id, row.course_id)
    row.status = SESSION_CANCELLED
    row.cancellation_reason = reason
    row.version += 1

    open_enrollments = (
        await session.execute(
            select(TrainingEnrollment).where(
                TrainingEnrollment.organization_id == actor.organization_id,
                TrainingEnrollment.session_id == row.id,
                TrainingEnrollment.status.in_(OPEN_ENROLLMENT_STATUSES),
            )
        )
    ).scalars().all()
    need_ids_to_reopen: list[uuid.UUID] = []
    for enr in open_enrollments:
        enr.status = ENROLL_CANCELLED
        enr.version += 1
        if enr.need_id is not None:
            need_ids_to_reopen.append(enr.need_id)

    if need_ids_to_reopen:
        needs = (
            await session.execute(
                select(TrainingNeed).where(
                    TrainingNeed.organization_id == actor.organization_id,
                    TrainingNeed.id.in_(need_ids_to_reopen),
                    TrainingNeed.status == NEED_PLANNED,
                )
            )
        ).scalars().all()
        for need in needs:
            need.status = NEED_OPEN
            need.version += 1

    await session.flush()
    await session.refresh(row)
    counts = await _enrolled_counts(session, [row.id])
    return _session_response(row, course, counts.get(row.id, 0))


# --- Enrolments, attendance, completion, certificates, feedback ---------------


async def _reopen_planned_need(session: AsyncSession, enr: TrainingEnrollment) -> None:
    """The enrolment a need was planned through will not finish it (cancelled, no-show, failed): open it again."""
    if enr.need_id is None:
        return
    need = await session.get(TrainingNeed, enr.need_id)
    if need is not None and need.organization_id == enr.organization_id and need.status == NEED_PLANNED:
        need.status = NEED_OPEN
        need.version += 1


async def _refuse_employee_file_document(session: AsyncSession, organization_id: uuid.UUID, document_id: uuid.UUID) -> None:
    """
    A certificate file is read by the person's manager and by training staff, who may not read the employee
    file. So it may not be a file the employee file already uses (an ID scan, a bank proof).
    """
    used = (
        await session.execute(
            select(WorkerDocument.id)
            .join(Worker, Worker.id == WorkerDocument.worker_id)
            .where(Worker.organization_id == organization_id, WorkerDocument.document_id == document_id)
            .limit(1)
        )
    ).first() or (
        await session.execute(
            select(WorkerBankAccount.id)
            .join(Worker, Worker.id == WorkerBankAccount.worker_id)
            .where(Worker.organization_id == organization_id, WorkerBankAccount.proof_document_id == document_id)
            .limit(1)
        )
    ).first()
    if used is not None:
        raise ValidationFailedError(
            "certificate_document_id", "This file belongs to the employee's documents; upload the certificate itself"
        )


async def _hydrate_enrollments(
    session: AsyncSession, enrollments: list[TrainingEnrollment]
) -> list[EnrollmentResponse]:
    if not enrollments:
        return []
    session_ids = list({e.session_id for e in enrollments})
    worker_ids = list({e.worker_id for e in enrollments})
    sessions = {
        s.id: s
        for s in (await session.execute(select(TrainingSession).where(TrainingSession.id.in_(session_ids)))).scalars().all()
    }
    courses = await _courses_by_id(session, [s.course_id for s in sessions.values()])
    workers = {
        w.id: w
        for w in (await session.execute(select(Worker).where(Worker.id.in_(worker_ids)))).scalars().all()
    }
    out: list[EnrollmentResponse] = []
    for enr in enrollments:
        sess = sessions.get(enr.session_id)
        worker = workers.get(enr.worker_id)
        course = courses.get(sess.course_id) if sess else None
        if sess is None or worker is None or course is None:
            continue
        out.append(_enrollment_response(enr, sess, course, worker))
    return out


async def create_enrollment(
    session: AsyncSession, actor: Actor, session_id: uuid.UUID, payload: EnrollmentCreate
) -> EnrollmentResponse:
    sess = await _load_session(session, actor.organization_id, session_id, lock=True)
    if sess.status != SESSION_OPEN:
        raise ConflictError("Enrolments are only accepted while the session is open.", code="SESSION_NOT_OPEN")
    course = await _load_course(session, actor.organization_id, sess.course_id)

    caller_worker = await _caller_worker(session, actor)
    if payload.worker_id is None:
        target_worker = await _require_caller_worker(session, actor)
        is_self = True
    else:
        target_worker = await load_worker(session, actor.organization_id, payload.worker_id)
        is_self = target_worker.user_id is not None and target_worker.user_id == actor.user_id
        if not is_self and not _can_manage_worker(actor, target_worker) and not _is_direct_manager(caller_worker, target_worker):
            raise PermissionDeniedError(permissions.TRAINING_MANAGE)

    if target_worker.status == "exited":
        raise ConflictError("An exited employee cannot be enrolled in training.", code="WORKER_EXITED")

    if not _session_allows_unit(sess, target_worker.unit_id):
        raise PeopleServiceError(422, "UNIT_NOT_ALLOWED", "This session is not open to the employee's unit.")

    existing = (
        await session.execute(
            select(TrainingEnrollment).where(
                TrainingEnrollment.session_id == sess.id,
                TrainingEnrollment.worker_id == target_worker.id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None and existing.status != ENROLL_CANCELLED:
        raise ConflictError("This employee is already enrolled in this session.", code="ALREADY_ENROLLED")

    if sess.capacity is not None:
        counts = await _enrolled_counts(session, [sess.id])
        if counts.get(sess.id, 0) >= sess.capacity:
            raise ConflictError("This session is full.", code="SESSION_FULL")

    need: Optional[TrainingNeed] = None
    if payload.need_id is not None:
        need = await _load_need(session, actor.organization_id, payload.need_id, lock=True)
        if need.worker_id != target_worker.id:
            raise ValidationFailedError("need_id", "Training need belongs to another employee")
        if need.course_id is not None and need.course_id != sess.course_id:
            raise ValidationFailedError("need_id", "Training need is for a different course")
        if need.status in (NEED_DONE, NEED_DROPPED):
            raise ConflictError(f"Training need is already {need.status}.", code="INVALID_STATE_TRANSITION")
        need.status = NEED_PLANNED
        need.version += 1

    if is_self:
        status_val = ENROLL_ENROLLED
        source_val = "need" if need is not None else "self"
        nominated_by = None
    else:
        status_val = ENROLL_NOMINATED
        source_val = "need" if need is not None else ("hr" if actor.has(permissions.TRAINING_MANAGE) else "manager")
        nominated_by = actor.user_id

    if existing is not None:
        # Reactivate a previously cancelled row on the same (session, worker).
        existing.user_id = target_worker.user_id
        existing.unit_id = target_worker.unit_id
        existing.source = source_val
        existing.need_id = need.id if need else None
        existing.status = status_val
        existing.nominated_by = nominated_by
        existing.score = None
        existing.completed_at = None
        existing.feedback_rating = None
        existing.feedback_comment = None
        existing.certificate_number = None
        existing.certificate_issued_on = None
        existing.certificate_expires_on = None
        existing.certificate_document_id = None
        existing.version += 1
        enr = existing
    else:
        enr = TrainingEnrollment(
            organization_id=actor.organization_id,
            session_id=sess.id,
            worker_id=target_worker.id,
            user_id=target_worker.user_id,
            unit_id=target_worker.unit_id,
            source=source_val,
            need_id=need.id if need else None,
            status=status_val,
            nominated_by=nominated_by,
            version=1,
        )
        session.add(enr)

    await session.flush()
    await session.refresh(enr)
    return _enrollment_response(enr, sess, course, target_worker)


async def accept_enrollment(session: AsyncSession, actor: Actor, enrollment_id: uuid.UUID) -> EnrollmentResponse:
    enr = await _load_enrollment(session, actor.organization_id, enrollment_id, lock=True)
    worker = await load_worker(session, actor.organization_id, enr.worker_id)
    caller_worker = await _caller_worker(session, actor)
    if not _can_see_worker_records(actor, caller_worker, worker):
        raise PeopleServiceError(404, "ENROLLMENT_NOT_FOUND", "Training enrolment not found")
    if worker.user_id != actor.user_id:
        raise PermissionDeniedError(permissions.TRAINING_READ)

    if enr.status != ENROLL_NOMINATED:
        raise ConflictError("Only a nominated enrolment can be accepted.", code="INVALID_STATE_TRANSITION")
    sess = await _load_session(session, actor.organization_id, enr.session_id)
    if sess.status != SESSION_OPEN:
        raise ConflictError("This session is no longer open.", code="SESSION_NOT_OPEN")
    course = await _load_course(session, actor.organization_id, sess.course_id)

    enr.status = ENROLL_ENROLLED
    enr.version += 1
    await session.flush()
    await session.refresh(enr)
    return _enrollment_response(enr, sess, course, worker)


async def cancel_enrollment(session: AsyncSession, actor: Actor, enrollment_id: uuid.UUID) -> EnrollmentResponse:
    enr = await _load_enrollment(session, actor.organization_id, enrollment_id, lock=True)
    worker = await load_worker(session, actor.organization_id, enr.worker_id)
    caller_worker = await _caller_worker(session, actor)
    if not _can_see_worker_records(actor, caller_worker, worker):
        raise PeopleServiceError(404, "ENROLLMENT_NOT_FOUND", "Training enrolment not found")

    is_manager_or_self = (worker.user_id == actor.user_id) or _is_direct_manager(caller_worker, worker)
    is_hr = _can_manage_worker(actor, worker)
    if not is_hr and not is_manager_or_self:
        raise PermissionDeniedError(permissions.TRAINING_MANAGE)

    sess = await _load_session(session, actor.organization_id, enr.session_id)
    if not is_hr and datetime.now(timezone.utc) >= _as_utc(sess.starts_at):
        raise ConflictError("Enrolments cannot be cancelled after the session has started.", code="SESSION_ALREADY_STARTED")

    if enr.status not in OPEN_ENROLLMENT_STATUSES:
        raise ConflictError(f"A {enr.status} enrolment cannot be cancelled.", code="INVALID_STATE_TRANSITION")

    course = await _load_course(session, actor.organization_id, sess.course_id)
    enr.status = ENROLL_CANCELLED
    enr.version += 1
    await _reopen_planned_need(session, enr)

    await session.flush()
    await session.refresh(enr)
    return _enrollment_response(enr, sess, course, worker)


async def mark_attendance(
    session: AsyncSession, actor: Actor, session_id: uuid.UUID, items: list[AttendanceItem]
) -> list[EnrollmentResponse]:
    if not items:
        raise ValidationFailedError("items", "Provide at least one attendance entry")
    seen_ids: set[uuid.UUID] = set()
    for item in items:
        if item.enrollment_id in seen_ids:
            raise ValidationFailedError("enrollment_id", f"Duplicate enrolment '{item.enrollment_id}'")
        seen_ids.add(item.enrollment_id)

    sess = await _load_session(session, actor.organization_id, session_id, lock=True)
    if sess.status == SESSION_CANCELLED:
        raise ConflictError("Attendance cannot be marked for a cancelled session.", code="INVALID_STATE_TRANSITION")
    if datetime.now(timezone.utc) < _as_utc(sess.starts_at):
        raise ConflictError("Attendance can be marked once the session has started.", code="SESSION_NOT_STARTED")

    enrollments = (
        await session.execute(
            select(TrainingEnrollment)
            .where(
                TrainingEnrollment.organization_id == actor.organization_id,
                TrainingEnrollment.session_id == sess.id,
                TrainingEnrollment.id.in_(list(seen_ids)),
            )
            .with_for_update()
        )
    ).scalars().all()
    by_id = {e.id: e for e in enrollments}

    # Check every row before writing anything, so partial batches never commit.
    for item in items:
        enr = by_id.get(item.enrollment_id)
        if enr is None:
            raise PeopleServiceError(
                404,
                "ENROLLMENT_NOT_FOUND",
                f"Enrolment '{item.enrollment_id}' not found in this session",
            )
        if enr.status not in ATTENDANCE_MARKABLE_STATUSES:
            raise ConflictError(
                f"Enrolment '{item.enrollment_id}' is '{enr.status}' and cannot have attendance changed.",
                code="INVALID_STATE_TRANSITION",
            )
    workers = {
        w.id: w
        for w in (
            await session.execute(select(Worker).where(Worker.id.in_([e.worker_id for e in enrollments])))
        ).scalars().all()
    }
    for item in items:
        worker = workers.get(by_id[item.enrollment_id].worker_id)
        if worker is None or not _can_manage_worker(actor, worker):
            raise PeopleServiceError(
                404, "ENROLLMENT_NOT_FOUND", f"Enrolment '{item.enrollment_id}' not found in this session"
            )
        refuse_self_decision(actor, worker, "attendance")

    for item in items:
        enr = by_id[item.enrollment_id]
        enr.status = item.status
        enr.version += 1
        if item.status == ENROLL_NO_SHOW:
            await _reopen_planned_need(session, enr)

    await session.flush()
    for item in items:
        await session.refresh(by_id[item.enrollment_id])
    ordered = [by_id[item.enrollment_id] for item in items]
    return await _hydrate_enrollments(session, ordered)


async def complete_enrollment(
    session: AsyncSession, actor: Actor, enrollment_id: uuid.UUID, payload: EnrollmentComplete
) -> EnrollmentResponse:
    enr = await _load_enrollment(session, actor.organization_id, enrollment_id, lock=True)
    worker = await load_worker(session, actor.organization_id, enr.worker_id)
    if not _can_manage_worker(actor, worker):
        raise PeopleServiceError(404, "ENROLLMENT_NOT_FOUND", "Training enrolment not found")
    refuse_self_decision(actor, worker, "training result")
    if enr.status != ENROLL_ATTENDED:
        raise ConflictError("Only an attended enrolment can be completed.", code="INVALID_STATE_TRANSITION")

    sess = await _load_session(session, actor.organization_id, enr.session_id)
    course = await _load_course(session, actor.organization_id, sess.course_id)

    has_cert_fields = any(
        val is not None
        for val in (
            payload.certificate_number,
            payload.certificate_issued_on,
            payload.certificate_expires_on,
            payload.certificate_document_id,
        )
    )
    if payload.result == ENROLL_FAILED and has_cert_fields:
        raise ValidationFailedError("result", "Certificate details cannot be recorded on a failed enrolment")
    if payload.certificate_document_id is not None:
        await _refuse_employee_file_document(session, actor.organization_id, payload.certificate_document_id)

    completed_at = _as_utc(payload.completed_at) if payload.completed_at is not None else datetime.now(timezone.utc)
    enr.status = payload.result
    enr.score = payload.score
    enr.completed_at = completed_at

    if payload.result == ENROLL_COMPLETED:
        cert_num = payload.certificate_number.strip() if payload.certificate_number else None
        issued_on = payload.certificate_issued_on
        if issued_on is None and (
            course.validity_months is not None
            or cert_num
            or payload.certificate_expires_on is not None
            or payload.certificate_document_id is not None
        ):
            issued_on = completed_at.date()

        expires_on = payload.certificate_expires_on
        if expires_on is None and issued_on is not None and course.validity_months is not None:
            expires_on = _add_months(issued_on, course.validity_months)

        if issued_on is not None and expires_on is not None and expires_on < issued_on:
            raise ValidationFailedError("certificate_expires_on", "must be on or after certificate_issued_on")

        enr.certificate_number = cert_num or None
        enr.certificate_issued_on = issued_on
        enr.certificate_expires_on = expires_on
        enr.certificate_document_id = payload.certificate_document_id

        # Close the need this enrolment was planned for (a topic-only need too), and the employee's other
        # open/planned needs that name the same course.
        names_need = TrainingNeed.course_id == course.id
        if enr.need_id is not None:
            names_need = or_(names_need, TrainingNeed.id == enr.need_id)
        open_needs = (
            await session.execute(
                select(TrainingNeed)
                .where(
                    TrainingNeed.organization_id == actor.organization_id,
                    TrainingNeed.worker_id == enr.worker_id,
                    names_need,
                    TrainingNeed.status.in_((NEED_OPEN, NEED_PLANNED)),
                )
                .with_for_update()
            )
        ).scalars().all()
        for need in open_needs:
            need.status = NEED_DONE
            need.closed_by_enrollment_id = enr.id
            need.version += 1
    else:
        await _reopen_planned_need(session, enr)

    enr.version += 1
    await session.flush()
    await session.refresh(enr)
    return _enrollment_response(enr, sess, course, worker)


async def submit_feedback(
    session: AsyncSession, actor: Actor, enrollment_id: uuid.UUID, payload: EnrollmentFeedback
) -> EnrollmentResponse:
    enr = await _load_enrollment(session, actor.organization_id, enrollment_id, lock=True)
    worker = await load_worker(session, actor.organization_id, enr.worker_id)
    caller_worker = await _caller_worker(session, actor)
    if not _can_see_worker_records(actor, caller_worker, worker):
        raise PeopleServiceError(404, "ENROLLMENT_NOT_FOUND", "Training enrolment not found")
    if worker.user_id != actor.user_id:
        raise PermissionDeniedError(permissions.TRAINING_READ)

    if enr.status != ENROLL_COMPLETED:
        raise ConflictError("Feedback can only be submitted after completing the training.", code="INVALID_STATE_TRANSITION")
    if enr.feedback_rating is not None:
        raise ConflictError("Feedback has already been submitted for this enrolment.", code="FEEDBACK_ALREADY_GIVEN")

    sess = await _load_session(session, actor.organization_id, enr.session_id)
    course = await _load_course(session, actor.organization_id, sess.course_id)
    enr.feedback_rating = payload.rating
    enr.feedback_comment = payload.comment.strip() if payload.comment else None
    enr.version += 1
    await session.flush()
    await session.refresh(enr)
    return _enrollment_response(enr, sess, course, worker)


async def get_certificate_file_link(
    session: AsyncSession, actor: Actor, enrollment_id: uuid.UUID, documents: DocumentsClient
) -> FileLink:
    enr = await _load_enrollment(session, actor.organization_id, enrollment_id)
    worker = await load_worker(session, actor.organization_id, enr.worker_id)
    caller_worker = await _caller_worker(session, actor)
    if not _can_see_worker_records(actor, caller_worker, worker):
        raise PeopleServiceError(404, "ENROLLMENT_NOT_FOUND", "Training enrolment not found")
    if enr.certificate_document_id is None:
        raise PeopleServiceError(404, "CERTIFICATE_FILE_NOT_FOUND", "No certificate file is attached to this enrolment.")
    # The file sits in the employee file, so only the person and those who read their file get a link.
    is_own = worker.user_id is not None and worker.user_id == actor.user_id
    if not is_own and not worker_scope(actor, permissions.EMPLOYEE_READ, permissions.TRAINING_MANAGE).covers(worker):
        raise PermissionDeniedError(permissions.EMPLOYEE_READ)
    link = await documents.employee_file_link(
        actor.organization_id, enr.worker_id, enr.certificate_document_id, actor.user_id
    )
    if link is None:
        raise PeopleServiceError(404, "CERTIFICATE_FILE_NOT_FOUND", "Certificate file could not be found.")
    return link


async def list_enrollments(
    session: AsyncSession,
    actor: Actor,
    *,
    worker_id: Optional[uuid.UUID] = None,
    session_id: Optional[uuid.UUID] = None,
    status: Optional[str] = None,
    from_raw: Optional[str] = None,
    to_raw: Optional[str] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[EnrollmentResponse]:
    query = (
        select(TrainingEnrollment)
        .join(TrainingSession, TrainingSession.id == TrainingEnrollment.session_id)
        .join(Worker, Worker.id == TrainingEnrollment.worker_id)
        .where(TrainingEnrollment.organization_id == actor.organization_id)
    )
    if sees_all_training(actor):
        scope_cond = worker_scope(actor, permissions.TRAINING_MANAGE, permissions.TRAINING_READ).condition()
        if scope_cond is not None:
            query = query.where(scope_cond)
    else:
        caller_worker = await _caller_worker(session, actor)
        if caller_worker is None:
            return PageResponse(data=[], page=PageMeta(next_cursor=None, has_more=False, limit=limit))
        query = query.where(
            or_(
                Worker.id == caller_worker.id,
                Worker.manager_id == caller_worker.id,
            )
        )

    if worker_id is not None:
        query = query.where(TrainingEnrollment.worker_id == worker_id)
    if session_id is not None:
        query = query.where(TrainingEnrollment.session_id == session_id)
    if status is not None:
        query = query.where(TrainingEnrollment.status == status)
    if from_raw:
        from_dt, _ = _parse_bound(from_raw, field="from", is_end=False)
        query = query.where(TrainingSession.ends_at >= from_dt)
    if to_raw:
        to_dt, exclusive = _parse_bound(to_raw, field="to", is_end=True)
        if exclusive:
            query = query.where(TrainingSession.starts_at < to_dt)
        else:
            query = query.where(TrainingSession.starts_at <= to_dt)

    rows, page = await paginate(
        session, query, TrainingEnrollment, limit, cursor, order_by=TrainingEnrollment.created_at, descending=True
    )
    return PageResponse(data=await _hydrate_enrollments(session, rows), page=page)


# --- Training needs -----------------------------------------------------------


async def _hydrate_needs(session: AsyncSession, needs: list[TrainingNeed]) -> list[TrainingNeedResponse]:
    if not needs:
        return []
    worker_ids = list({n.worker_id for n in needs})
    course_ids = [n.course_id for n in needs if n.course_id is not None]
    workers = {
        w.id: w
        for w in (await session.execute(select(Worker).where(Worker.id.in_(worker_ids)))).scalars().all()
    }
    courses = await _courses_by_id(session, course_ids)
    return [
        _need_response(n, workers[n.worker_id], courses.get(n.course_id) if n.course_id else None)
        for n in needs
        if n.worker_id in workers
    ]


async def create_need(session: AsyncSession, actor: Actor, payload: TrainingNeedCreate) -> TrainingNeedResponse:
    caller_worker = await _caller_worker(session, actor)
    if payload.worker_id is None:
        target_worker = await _require_caller_worker(session, actor)
    else:
        target_worker = await load_worker(session, actor.organization_id, payload.worker_id)

    is_self = target_worker.user_id is not None and target_worker.user_id == actor.user_id
    is_direct_mgr = _is_direct_manager(caller_worker, target_worker)
    is_hr = _can_manage_worker(actor, target_worker)

    course: Optional[TrainingCourse] = None
    if payload.course_id is not None:
        course = await _load_course(session, actor.organization_id, payload.course_id)
        if course.status == COURSE_RETIRED:
            raise ConflictError("Cannot raise a training need for a retired course.", code="COURSE_RETIRED")

    if payload.appraisal_id is not None:
        appraisal = (
            await session.execute(
                select(Appraisal).where(
                    Appraisal.id == payload.appraisal_id, Appraisal.organization_id == actor.organization_id
                )
            )
        ).scalar_one_or_none()
        if appraisal is None:
            raise PeopleServiceError(404, "APPRAISAL_NOT_FOUND", "Appraisal not found")
        if appraisal.worker_id != target_worker.id:
            raise ValidationFailedError("worker_id", "Worker does not match this appraisal")
        if appraisal.stage not in ("manager", "hr"):
            raise ConflictError(
                "Training needs can only be added to an appraisal during the manager or HR step.",
                code="INVALID_STATE_TRANSITION",
            )
        hr_reaches = worker_scope(actor, permissions.TRAINING_MANAGE, permissions.APPRAISAL_MANAGE).covers(target_worker)
        if appraisal.stage == "manager":
            allowed = actor.user_id == appraisal.manager_user_id or (
                appraisal.manager_user_id is None and hr_reaches and not is_self
            )
        else:  # appraisal.stage == "hr"
            allowed = hr_reaches and not is_self
        if not allowed:
            raise PermissionDeniedError(permissions.TRAINING_MANAGE)
        source_val = "appraisal"
    else:
        if not is_hr and not is_direct_mgr and not is_self:
            raise PermissionDeniedError(permissions.TRAINING_MANAGE)
        if payload.source is not None:
            if payload.source == "appraisal":
                raise ValidationFailedError("appraisal_id", "appraisal_id is required when source is 'appraisal'")
            if payload.source == "hr" and not is_hr:
                raise PermissionDeniedError(permissions.TRAINING_MANAGE)
            if payload.source == "manager" and not (is_hr or is_direct_mgr):
                raise PermissionDeniedError(permissions.TRAINING_MANAGE)
            if payload.source == "job_requirement" and not (is_hr or is_direct_mgr):
                raise PermissionDeniedError(permissions.TRAINING_MANAGE)
            source_val = payload.source
        elif is_self and not is_hr and not is_direct_mgr:
            source_val = "self"
        elif is_direct_mgr and not is_hr:
            source_val = "manager"
        else:
            source_val = "hr" if not is_self else "self"

    need = TrainingNeed(
        organization_id=actor.organization_id,
        worker_id=target_worker.id,
        course_id=course.id if course else None,
        topic=payload.topic,
        priority=payload.priority,
        source=source_val,
        appraisal_id=payload.appraisal_id,
        raised_by=actor.user_id,
        note=payload.note.strip() if payload.note else None,
        status=NEED_OPEN,
        due_by=payload.due_by,
        version=1,
    )
    session.add(need)
    await session.flush()
    await session.refresh(need)
    return _need_response(need, target_worker, course)


async def list_needs(
    session: AsyncSession,
    actor: Actor,
    *,
    worker_id: Optional[uuid.UUID] = None,
    appraisal_id: Optional[uuid.UUID] = None,
    status: Optional[str] = None,
    unit_id: Optional[uuid.UUID] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[TrainingNeedResponse]:
    query = (
        select(TrainingNeed)
        .join(Worker, Worker.id == TrainingNeed.worker_id)
        .where(TrainingNeed.organization_id == actor.organization_id)
    )

    if appraisal_id is not None:
        appraisal = (
            await session.execute(
                select(Appraisal).where(
                    Appraisal.id == appraisal_id, Appraisal.organization_id == actor.organization_id
                )
            )
        ).scalar_one_or_none()
        can_read_appraisal = appraisal is not None and (
            appraisal_sees_all(actor) or appraisal_takes_part(actor, appraisal) or sees_all_training(actor)
        )
        if not can_read_appraisal:
            raise PeopleServiceError(404, "APPRAISAL_NOT_FOUND", "Appraisal not found")
        query = query.where(TrainingNeed.appraisal_id == appraisal_id)
    elif sees_all_training(actor):
        scope_cond = worker_scope(actor, permissions.TRAINING_MANAGE, permissions.TRAINING_READ).condition()
        if scope_cond is not None:
            query = query.where(scope_cond)
    else:
        caller_worker = await _caller_worker(session, actor)
        if caller_worker is None:
            return PageResponse(data=[], page=PageMeta(next_cursor=None, has_more=False, limit=limit))
        query = query.where(
            or_(
                Worker.id == caller_worker.id,
                Worker.manager_id == caller_worker.id,
            )
        )

    if worker_id is not None:
        query = query.where(TrainingNeed.worker_id == worker_id)
    if status is not None:
        query = query.where(TrainingNeed.status == status)
    if unit_id is not None:
        query = query.where(Worker.unit_id == unit_id)

    rows, page = await paginate(
        session, query, TrainingNeed, limit, cursor, order_by=TrainingNeed.created_at, descending=True
    )
    return PageResponse(data=await _hydrate_needs(session, rows), page=page)


async def update_need(
    session: AsyncSession, actor: Actor, need_id: uuid.UUID, payload: TrainingNeedUpdate
) -> TrainingNeedResponse:
    need = await _load_need(session, actor.organization_id, need_id, lock=True)
    if payload.version is not None and need.version != payload.version:
        raise ConflictError("Training need was updated by someone else; reload and try again.", code="VERSION_CONFLICT")

    worker = await load_worker(session, actor.organization_id, need.worker_id)
    caller_worker = await _caller_worker(session, actor)
    can_see = _can_see_worker_records(actor, caller_worker, worker) or (need.raised_by == actor.user_id)
    if not can_see:
        raise PeopleServiceError(404, "TRAINING_NEED_NOT_FOUND", "Training need not found")

    is_allowed = (
        need.raised_by == actor.user_id
        or _is_direct_manager(caller_worker, worker)
        or _can_manage_worker(actor, worker)
    )
    if not is_allowed:
        raise PermissionDeniedError(permissions.TRAINING_MANAGE)

    if need.status in (NEED_DONE, NEED_DROPPED):
        raise ConflictError(f"A {need.status} training need cannot be changed.", code="INVALID_STATE_TRANSITION")

    changes = payload.model_dump(exclude_unset=True)
    changes.pop("version", None)

    if changes.get("status") == NEED_DROPPED:
        closed_note = (changes.get("closed_note") or "").strip()
        if not closed_note:
            raise ValidationFailedError("closed_note", "Give a reason when dropping a training need")
        need.status = NEED_DROPPED
        need.closed_note = closed_note
    elif "closed_note" in changes and changes["closed_note"] is not None:
        need.closed_note = changes["closed_note"].strip() or None

    if "priority" in changes:
        if changes["priority"] is None:
            raise ValidationFailedError("priority", "cannot be null")
        need.priority = changes["priority"]
    if "note" in changes:
        need.note = changes["note"].strip() if changes["note"] else None
    if "due_by" in changes:
        need.due_by = changes["due_by"]

    need.version += 1
    await session.flush()
    await session.refresh(need)
    course = await _load_course(session, actor.organization_id, need.course_id) if need.course_id else None
    return _need_response(need, worker, course)


# --- Worker training record & summary (TS3) -----------------------------------


async def my_direct_reports(session: AsyncSession, actor: Actor) -> list[WorkerMiniRef]:
    """The caller's direct reports who have not left: the people a manager nominates and raises needs for."""
    me = await _caller_worker(session, actor)
    if me is None or me.status == "exited":
        return []
    rows = (
        await session.execute(
            select(Worker)
            .where(
                Worker.organization_id == actor.organization_id,
                Worker.manager_id == me.id,
                Worker.status != "exited",
            )
            .order_by(Worker.first_name, Worker.last_name)
        )
    ).scalars().all()
    return [_worker_ref(row) for row in rows]


CERT_EXPIRING_SOON_DAYS = 60
MAX_SUMMARY_DAYS = 366
TOP_EXPIRING_CERTS = 50


def _cert_expiry_state(expires_on: Optional[date], today: date) -> tuple[bool, bool]:
    if expires_on is None:
        return False, False
    if expires_on < today:
        return True, False
    if (expires_on - today).days <= CERT_EXPIRING_SOON_DAYS:
        return False, True
    return False, False


async def get_worker_training(
    session: AsyncSession, actor: Actor, worker_id: uuid.UUID, *, today: Optional[date] = None
) -> WorkerTrainingRecord:
    """One employee's full training history, certificates (with 60-day expiry state), open needs, and hours."""
    today = today or datetime.now(timezone.utc).date()
    worker = await load_worker(session, actor.organization_id, worker_id)
    caller_worker = await _caller_worker(session, actor)
    if not _can_see_worker_records(actor, caller_worker, worker):
        raise WorkerNotFoundError("Worker not found")

    rows = (
        await session.execute(
            select(TrainingEnrollment, TrainingSession, TrainingCourse)
            .join(TrainingSession, TrainingSession.id == TrainingEnrollment.session_id)
            .join(TrainingCourse, TrainingCourse.id == TrainingSession.course_id)
            .where(
                TrainingEnrollment.organization_id == actor.organization_id,
                TrainingEnrollment.worker_id == worker.id,
            )
            .order_by(TrainingSession.starts_at.desc(), TrainingEnrollment.created_at.desc())
        )
    ).all()

    enrollments: list[WorkerTrainingEnrollment] = []
    hours_all = Decimal(0)
    hours_year = Decimal(0)
    for enr, sess, course in rows:
        expired, expires_soon = (
            _cert_expiry_state(enr.certificate_expires_on, today)
            if enr.status == ENROLL_COMPLETED
            else (False, False)
        )
        base = _enrollment_response(enr, sess, course, worker)
        enrollments.append(
            WorkerTrainingEnrollment(
                **base.model_dump(),
                skill_codes=list(course.skill_codes or []),
                validity_months=course.validity_months,
                certificate_expired=expired,
                certificate_expires_soon=expires_soon,
            )
        )
        if enr.status == ENROLL_COMPLETED:
            hours_all += Decimal(course.duration_hours)
            completed_dt = _as_utc(enr.completed_at or sess.ends_at)
            if completed_dt.year == today.year:
                hours_year += Decimal(course.duration_hours)

    needs = (
        await session.execute(
            select(TrainingNeed)
            .where(
                TrainingNeed.organization_id == actor.organization_id,
                TrainingNeed.worker_id == worker.id,
                TrainingNeed.status.in_((NEED_OPEN, NEED_PLANNED)),
            )
            .order_by(TrainingNeed.created_at.desc())
        )
    ).scalars().all()
    courses_for_needs = await _courses_by_id(session, [n.course_id for n in needs if n.course_id is not None])
    open_needs = [
        _need_response(n, worker, courses_for_needs.get(n.course_id) if n.course_id else None)
        for n in needs
    ]

    return WorkerTrainingRecord(
        worker=_worker_ref(worker),
        hours_completed_this_year=round(float(hours_year), 2),
        hours_completed_all_time=round(float(hours_all), 2),
        enrollments=enrollments,
        open_needs=open_needs,
    )


async def _resolve_summary_unit_filter(
    session: AsyncSession,
    actor: Actor,
    identity: IdentityClient,
    unit_id: Optional[uuid.UUID],
    include_sub_units: bool,
) -> Optional[set[uuid.UUID]]:
    scope = worker_scope(actor, permissions.TRAINING_MANAGE)
    if unit_id is None:
        return None if scope.everyone else set(scope.unit_ids)

    if not include_sub_units:
        allowed = {unit_id}
    else:
        worker_units = (
            await session.execute(
                select(Worker.unit_id).where(
                    Worker.organization_id == actor.organization_id, Worker.unit_id.is_not(None)
                ).distinct()
            )
        ).scalars().all()
        enr_units = (
            await session.execute(
                select(TrainingEnrollment.unit_id).where(
                    TrainingEnrollment.organization_id == actor.organization_id,
                    TrainingEnrollment.unit_id.is_not(None),
                ).distinct()
            )
        ).scalars().all()
        known_ids = list({unit_id, *worker_units, *enr_units})
        org_units = await identity.org_units(actor.organization_id, known_ids)
        target = org_units.get(unit_id)
        if target is None:
            # The client leaves out what Identity could not answer: nothing back means it is unreachable.
            if not org_units:
                raise UnitsUnavailableError()
            raise ValidationFailedError("unit_id", "Unknown unit")
        if target.path:
            allowed = {uid for uid, u in org_units.items() if u.path and u.path.startswith(target.path)} | {unit_id}
        else:
            allowed = {unit_id}

    if not scope.everyone:
        allowed &= set(scope.unit_ids)
    return allowed


def _unit_summary_row(
    unit_id: Optional[uuid.UUID],
    enrollment_rows: list[tuple[TrainingEnrollment, TrainingCourse, Optional[uuid.UUID]]],
    need_rows: list[tuple[TrainingNeed, Optional[uuid.UUID]]],
) -> TrainingUnitSummary:
    trained_workers: set[uuid.UUID] = set()
    hours = Decimal(0)
    completed = failed = no_show = 0
    for enr, course, _ in enrollment_rows:
        if enr.status == ENROLL_COMPLETED:
            completed += 1
            trained_workers.add(enr.worker_id)
            hours += Decimal(course.duration_hours)
        elif enr.status == ENROLL_FAILED:
            failed += 1
        elif enr.status == ENROLL_NO_SHOW:
            no_show += 1
    denom = completed + failed + no_show
    needs_by_prio = {p: 0 for p in NEED_PRIORITIES}
    for need, _ in need_rows:
        if need.priority in needs_by_prio:
            needs_by_prio[need.priority] += 1
    return TrainingUnitSummary(
        unit_id=unit_id,
        people_trained=len(trained_workers),
        hours=round(float(hours), 2),
        completed=completed,
        failed=failed,
        no_show=no_show,
        completion_rate=round(completed / denom, 4) if denom > 0 else None,
        open_needs_by_priority=needs_by_prio,
    )


async def get_training_summary(
    session: AsyncSession,
    actor: Actor,
    identity: IdentityClient,
    from_date: date,
    to_date: date,
    *,
    unit_id: Optional[uuid.UUID] = None,
    include_sub_units: bool = False,
    today: Optional[date] = None,
) -> TrainingSummaryResponse:
    if to_date < from_date:
        raise ValidationFailedError("to", "must be on or after 'from'")
    if (to_date - from_date).days > MAX_SUMMARY_DAYS:
        raise ValidationFailedError("from", f"the period may cover at most {MAX_SUMMARY_DAYS} days")

    today = today or datetime.now(timezone.utc).date()
    allowed_units = await _resolve_summary_unit_filter(session, actor, identity, unit_id, include_sub_units)

    from_dt = datetime.combine(from_date, time.min, tzinfo=timezone.utc)
    to_dt_excl = datetime.combine(to_date + timedelta(days=1), time.min, tzinfo=timezone.utc)
    effective_unit = func.coalesce(TrainingEnrollment.unit_id, Worker.unit_id)

    enr_query = (
        select(TrainingEnrollment, TrainingCourse, effective_unit)
        .join(TrainingSession, TrainingSession.id == TrainingEnrollment.session_id)
        .join(TrainingCourse, TrainingCourse.id == TrainingSession.course_id)
        .join(Worker, Worker.id == TrainingEnrollment.worker_id)
        .where(
            TrainingEnrollment.organization_id == actor.organization_id,
            TrainingSession.starts_at >= from_dt,
            TrainingSession.starts_at < to_dt_excl,
            TrainingEnrollment.status.in_((ENROLL_COMPLETED, ENROLL_FAILED, ENROLL_NO_SHOW)),
        )
    )
    need_query = (
        select(TrainingNeed, Worker.unit_id)
        .join(Worker, Worker.id == TrainingNeed.worker_id)
        .where(
            TrainingNeed.organization_id == actor.organization_id,
            TrainingNeed.status == NEED_OPEN,
        )
    )
    cert_cutoff = today + timedelta(days=CERT_EXPIRING_SOON_DAYS)
    # A certificate renewed by a later completion of the same course is no longer due.
    renewal = aliased(TrainingEnrollment)
    renewal_session = aliased(TrainingSession)
    renewed = (
        select(renewal.id)
        .join(renewal_session, renewal_session.id == renewal.session_id)
        .where(
            renewal.organization_id == TrainingEnrollment.organization_id,
            renewal.worker_id == TrainingEnrollment.worker_id,
            renewal.status == ENROLL_COMPLETED,
            renewal.id != TrainingEnrollment.id,
            renewal_session.course_id == TrainingSession.course_id,
            renewal.completed_at > TrainingEnrollment.completed_at,
        )
        .exists()
    )
    cert_query = (
        select(TrainingEnrollment, TrainingCourse, Worker, effective_unit)
        .join(TrainingSession, TrainingSession.id == TrainingEnrollment.session_id)
        .join(TrainingCourse, TrainingCourse.id == TrainingSession.course_id)
        .join(Worker, Worker.id == TrainingEnrollment.worker_id)
        .where(
            TrainingEnrollment.organization_id == actor.organization_id,
            TrainingEnrollment.status == ENROLL_COMPLETED,
            TrainingEnrollment.certificate_expires_on.is_not(None),
            TrainingEnrollment.certificate_expires_on <= cert_cutoff,
            Worker.status != "exited",
            ~renewed,
        )
        .order_by(TrainingEnrollment.certificate_expires_on.asc(), TrainingEnrollment.id.asc())
        .limit(TOP_EXPIRING_CERTS)
    )

    if allowed_units is not None:
        if not allowed_units:
            enr_query = enr_query.where(false())
            need_query = need_query.where(false())
            cert_query = cert_query.where(false())
        else:
            enr_query = enr_query.where(effective_unit.in_(allowed_units))
            need_query = need_query.where(Worker.unit_id.in_(allowed_units))
            cert_query = cert_query.where(effective_unit.in_(allowed_units))

    enr_rows = list((await session.execute(enr_query)).all())
    need_rows = list((await session.execute(need_query)).all())
    cert_rows = list((await session.execute(cert_query)).all())

    by_unit_enr: dict[Optional[uuid.UUID], list] = {}
    by_cat_enr: dict[str, list] = {}
    for row in enr_rows:
        enr, course, eff_uid = row
        by_unit_enr.setdefault(eff_uid, []).append(row)
        by_cat_enr.setdefault(course.category, []).append(row)

    by_unit_needs: dict[Optional[uuid.UUID], list] = {}
    for row in need_rows:
        _, w_uid = row
        by_unit_needs.setdefault(w_uid, []).append(row)

    all_unit_keys = sorted(set(by_unit_enr) | set(by_unit_needs), key=lambda u: (u is None, str(u)))
    units = [
        _unit_summary_row(uid, by_unit_enr.get(uid, []), by_unit_needs.get(uid, []))
        for uid in all_unit_keys
    ]

    by_category: list[TrainingCategorySummary] = []
    for cat in sorted(by_cat_enr):
        cat_summary = _unit_summary_row(None, by_cat_enr[cat], [])
        by_category.append(
            TrainingCategorySummary(
                category=cat,
                people_trained=cat_summary.people_trained,
                hours=cat_summary.hours,
                completed=cat_summary.completed,
                failed=cat_summary.failed,
                no_show=cat_summary.no_show,
                completion_rate=cat_summary.completion_rate,
            )
        )

    certificates: list[ExpiringCertificateItem] = []
    for enr, course, worker, eff_uid in cert_rows:
        expires_on = enr.certificate_expires_on
        if expires_on is None:
            continue
        expired, expires_soon = _cert_expiry_state(expires_on, today)
        certificates.append(
            ExpiringCertificateItem(
                enrollment_id=enr.id,
                worker_id=worker.id,
                worker=_worker_ref(worker),
                unit_id=eff_uid,
                course_id=course.id,
                course_code=course.code,
                course_title=course.title,
                certificate_number=enr.certificate_number,
                certificate_issued_on=enr.certificate_issued_on,
                certificate_expires_on=expires_on,
                certificate_document_id=enr.certificate_document_id,
                expired=expired,
                expires_soon=expires_soon,
                days_until_expiry=(expires_on - today).days,
            )
        )

    return TrainingSummaryResponse(
        from_date=from_date,
        to_date=to_date,
        unit_id=unit_id,
        include_sub_units=include_sub_units,
        overall=_unit_summary_row(None, enr_rows, need_rows),
        units=units,
        by_category=by_category,
        certificates=certificates,
    )
