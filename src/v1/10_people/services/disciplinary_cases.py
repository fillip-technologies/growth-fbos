"""
Disciplinary cases service: reporting incidents, requesting explanations, replies, decisions,
withdrawals, HR reads and employee self-service.

Locking rule: whenever both a case and a letter must be locked, the case row is always locked first.
HR rule: on the HR side nobody ever sees, opens or acts on a case about themself (404, superusers too).
"""

from datetime import date, datetime, timezone
from typing import Optional
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ConflictError,
    DisciplinaryCaseNotFoundError,
    SelfApprovalError,
    ValidationFailedError,
)
from models.disciplinary_case import DisciplinaryCase
from models.hr_letter import HrLetter
from models.worker import Worker
import permissions
from schemas.common import PageResponse
from schemas.disciplinary_cases import (
    AskExplanationRequest,
    CaseActions,
    CaseLetterSummary,
    CaseReplyRequest,
    DecideCaseRequest,
    DisciplinaryCaseCreate,
    DisciplinaryCaseDetailResponse,
    DisciplinaryCaseListItem,
    DisciplinaryCaseUpdate,
    EarlierActiveWarning,
    MyDisciplinaryCaseDetailResponse,
    MyDisciplinaryCaseListItem,
    RecordReplyRequest,
    WithdrawCaseRequest,
)
from services import codes, job_descriptions, letter_drafts, local_time, worker_documents
from services.access_scope import is_own_record, worker_ids_in, worker_scope
from services.discipline_rules import (
    CASE_SOURCE,
    WARNING_DECISIONS,
    employee_case_status,
    is_reply_overdue,
    is_warning_active,
    notice_key,
    outcome_visible_to_employee,
    reject_template_braces,
)
from services.identity_client import Actor, IdentityClient
from services.letter_types import format_date
from services.pagination import paginate


def _worker_name(worker: Worker) -> str:
    return f"{worker.first_name or ''} {worker.last_name or ''}".strip()


async def _today_and_zone(identity: IdentityClient, organization_id: uuid.UUID) -> tuple[date, ZoneInfo]:
    zone = await local_time.organization_zone(identity, organization_id)
    return datetime.now(zone).date(), zone


def _active_condition(today: date):
    return and_(
        DisciplinaryCase.status == "decided",
        DisciplinaryCase.warning_issued_at.is_not(None),
        DisciplinaryCase.active_until.is_not(None),
        DisciplinaryCase.active_until >= today,
    )


def _own_worker_ids(actor: Actor):
    return select(Worker.id).where(
        Worker.organization_id == actor.organization_id,
        Worker.user_id == actor.user_id,
    )


async def _load_case_and_worker(
    session: AsyncSession,
    actor: Actor,
    case_id: uuid.UUID,
    permission: str,
    *,
    for_update: bool = False,
) -> tuple[DisciplinaryCase, Worker]:
    """Load a case inside the caller's discipline reach, hiding own cases completely (superusers too)."""
    stmt = select(DisciplinaryCase).where(
        DisciplinaryCase.id == case_id,
        DisciplinaryCase.organization_id == actor.organization_id,
    )
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    case = (await session.execute(stmt)).scalar_one_or_none()
    if case is None:
        raise DisciplinaryCaseNotFoundError()
    worker = (
        await session.execute(
            select(Worker).where(Worker.id == case.worker_id, Worker.organization_id == actor.organization_id)
        )
    ).scalar_one_or_none()
    if worker is None or is_own_record(actor, worker):
        raise DisciplinaryCaseNotFoundError()
    if not worker_scope(actor, permission).covers(worker):
        raise DisciplinaryCaseNotFoundError()
    return case, worker


async def _load_case_for_employee(
    session: AsyncSession,
    actor: Actor,
    case_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> tuple[DisciplinaryCase, Worker]:
    stmt = select(DisciplinaryCase).where(
        DisciplinaryCase.id == case_id,
        DisciplinaryCase.organization_id == actor.organization_id,
    )
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    case = (await session.execute(stmt)).scalar_one_or_none()
    if case is None or case.notice_issued_at is None:
        raise DisciplinaryCaseNotFoundError()
    worker = (
        await session.execute(
            select(Worker).where(Worker.id == case.worker_id, Worker.organization_id == actor.organization_id)
        )
    ).scalar_one_or_none()
    if worker is None or not is_own_record(actor, worker):
        raise DisciplinaryCaseNotFoundError()
    return case, worker


async def _case_letters(
    session: AsyncSession, organization_id: uuid.UUID, case_id: uuid.UUID
) -> list[HrLetter]:
    return list(
        (
            await session.execute(
                select(HrLetter)
                .where(
                    HrLetter.organization_id == organization_id,
                    HrLetter.source_type == CASE_SOURCE,
                    HrLetter.source_id == case_id,
                )
                .order_by(HrLetter.created_at.asc(), HrLetter.id.asc())
            )
        ).scalars().all()
    )


async def _notice_letter(session: AsyncSession, case: DisciplinaryCase) -> Optional[HrLetter]:
    """The case's request for explanation, locked. The caller already holds the case's lock."""
    return (
        await session.execute(
            select(HrLetter)
            .where(HrLetter.organization_id == case.organization_id, HrLetter.live_key == notice_key(case.id))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _earlier_active_warnings(
    session: AsyncSession,
    organization_id: uuid.UUID,
    worker_id: uuid.UUID,
    exclude_case_id: uuid.UUID,
    today: date,
) -> list[EarlierActiveWarning]:
    rows = (
        await session.execute(
            select(DisciplinaryCase)
            .where(
                DisciplinaryCase.organization_id == organization_id,
                DisciplinaryCase.worker_id == worker_id,
                DisciplinaryCase.id != exclude_case_id,
                _active_condition(today),
            )
            .order_by(DisciplinaryCase.active_until.desc(), DisciplinaryCase.created_at.desc())
        )
    ).scalars().all()
    return [
        EarlierActiveWarning(
            id=row.id,
            code=row.code,
            decision=row.decision or "",
            active_until=row.active_until,  # type: ignore[arg-type]
        )
        for row in rows
        if row.active_until is not None
    ]


def _compute_actions(
    actor: Actor,
    worker: Worker,
    case: DisciplinaryCase,
    today: date,
) -> CaseActions:
    can_manage = worker_scope(actor, permissions.DISCIPLINE_MANAGE).covers(worker)
    is_reporter = case.reported_by == actor.user_id

    decide = False
    decide_blocked_reason: Optional[str] = None
    if not can_manage:
        decide_blocked_reason = "You do not have permission to decide disciplinary cases."
    elif case.status == "decided":
        decide_blocked_reason = "This case has already been decided."
    elif case.status == "withdrawn":
        decide_blocked_reason = "This case has been withdrawn."
    elif is_reporter:
        decide_blocked_reason = "You reported this case, so someone else must decide it."
    elif case.status == "reported":
        decide_blocked_reason = "Issue the request for explanation before deciding this case."
    elif case.status == "awaiting_reply" and (case.reply_due_date is None or today <= case.reply_due_date):
        if case.reply_due_date is not None:
            decide_blocked_reason = f"Waiting for the employee's reply until {format_date(case.reply_due_date)}."
        else:
            decide_blocked_reason = "Waiting for the employee's reply."
    else:
        decide = True

    return CaseActions(
        ask_explanation=can_manage and case.status == "reported",
        edit=can_manage and case.status == "reported",
        record_reply=can_manage and case.status == "awaiting_reply",
        decide=decide,
        withdraw=can_manage and case.status != "withdrawn" and not (case.status == "decided" and is_reporter),
        decide_blocked_reason=decide_blocked_reason,
    )


def _list_item(case: DisciplinaryCase, worker: Worker, today: date) -> DisciplinaryCaseListItem:
    return DisciplinaryCaseListItem(
        id=case.id,
        code=case.code,
        worker_id=case.worker_id,
        worker_name=_worker_name(worker),
        worker_code=worker.worker_code,
        category=case.category,
        incident_date=case.incident_date,
        status=case.status,
        reply_due_date=case.reply_due_date,
        reply_overdue=is_reply_overdue(case, today),
        decision=case.decision,
        warning_issued_at=case.warning_issued_at,
        active_until=case.active_until,
        is_active=is_warning_active(case, today),
        created_at=case.created_at,
    )


async def _detail(
    session: AsyncSession,
    actor: Actor,
    case: DisciplinaryCase,
    worker: Worker,
    today: date,
) -> DisciplinaryCaseDetailResponse:
    letters = await _case_letters(session, actor.organization_id, case.id)
    earlier = await _earlier_active_warnings(session, actor.organization_id, worker.id, case.id, today)
    return DisciplinaryCaseDetailResponse(
        **_list_item(case, worker, today).model_dump(),
        description=case.description,
        internal_note=case.internal_note,
        reported_by=case.reported_by,
        notice_issued_by=case.notice_issued_by,
        notice_issued_at=case.notice_issued_at,
        reply_text=case.reply_text,
        replied_at=case.replied_at,
        reply_recorded_by=case.reply_recorded_by,
        decision_reason=case.decision_reason,
        decided_by=case.decided_by,
        decided_at=case.decided_at,
        active_months=case.active_months,
        withdrawn_by=case.withdrawn_by,
        withdrawn_at=case.withdrawn_at,
        withdraw_reason=case.withdraw_reason,
        updated_at=case.updated_at,
        letters=[
            CaseLetterSummary(id=l.id, letter_type=l.letter_type, number=l.number, status=l.status)
            for l in letters
        ],
        earlier_active_warnings=earlier,
        actions=_compute_actions(actor, worker, case, today),
    )


def _my_list_item(case: DisciplinaryCase, today: date) -> MyDisciplinaryCaseListItem:
    show_outcome = outcome_visible_to_employee(case)
    return MyDisciplinaryCaseListItem(
        id=case.id,
        code=case.code,
        category=case.category,
        incident_date=case.incident_date,
        status=employee_case_status(case),  # type: ignore[arg-type]
        reply_due_date=case.reply_due_date,
        decision=case.decision if show_outcome else None,
        warning_issued_at=case.warning_issued_at if show_outcome else None,
        active_until=case.active_until if show_outcome else None,
        is_active=is_warning_active(case, today) if show_outcome else False,
    )


def _my_detail(case: DisciplinaryCase, today: date) -> MyDisciplinaryCaseDetailResponse:
    show_outcome = outcome_visible_to_employee(case)
    return MyDisciplinaryCaseDetailResponse(
        **_my_list_item(case, today).model_dump(),
        description=case.description,
        reply_text=case.reply_text,
        replied_at=case.replied_at,
        decision_reason=case.decision_reason if show_outcome else None,
    )


# --- HR endpoints ------------------------------------------------------------------------------


async def list_cases(
    session: AsyncSession,
    actor: Actor,
    identity: IdentityClient,
    *,
    status: Optional[str] = None,
    worker_id: Optional[uuid.UUID] = None,
    category: Optional[str] = None,
    active: Optional[bool] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[DisciplinaryCaseListItem]:
    today, _ = await _today_and_zone(identity, actor.organization_id)
    conditions = [
        DisciplinaryCase.organization_id == actor.organization_id,
        DisciplinaryCase.worker_id.notin_(_own_worker_ids(actor)),
    ]
    scoped_ids = worker_ids_in(worker_scope(actor, permissions.DISCIPLINE_READ), actor.organization_id)
    if scoped_ids is not None:
        conditions.append(DisciplinaryCase.worker_id.in_(scoped_ids))
    if status:
        conditions.append(DisciplinaryCase.status == status)
    if worker_id:
        conditions.append(DisciplinaryCase.worker_id == worker_id)
    if category:
        conditions.append(DisciplinaryCase.category == category)
    if active is True:
        conditions.append(_active_condition(today))
    elif active is False:
        conditions.append(
            or_(
                DisciplinaryCase.status != "decided",
                DisciplinaryCase.warning_issued_at.is_(None),
                DisciplinaryCase.active_until.is_(None),
                DisciplinaryCase.active_until < today,
            )
        )

    query = select(DisciplinaryCase).where(*conditions)
    rows, page = await paginate(
        session, query, DisciplinaryCase, limit, cursor, order_by=DisciplinaryCase.created_at, descending=True
    )
    worker_ids = {row.worker_id for row in rows}
    workers: dict[uuid.UUID, Worker] = {}
    if worker_ids:
        found = (
            await session.execute(
                select(Worker).where(Worker.organization_id == actor.organization_id, Worker.id.in_(worker_ids))
            )
        ).scalars().all()
        workers = {w.id: w for w in found}
    items = [_list_item(row, workers[row.worker_id], today) for row in rows if row.worker_id in workers]
    return PageResponse(data=items, page=page)


async def _flush_and_detail(
    session: AsyncSession,
    actor: Actor,
    case: DisciplinaryCase,
    worker: Worker,
    today: date,
) -> DisciplinaryCaseDetailResponse:
    await session.flush()
    await session.refresh(case)
    return await _detail(session, actor, case, worker, today)


async def get_case(
    session: AsyncSession,
    actor: Actor,
    case_id: uuid.UUID,
    identity: IdentityClient,
) -> DisciplinaryCaseDetailResponse:
    case, worker = await _load_case_and_worker(session, actor, case_id, permissions.DISCIPLINE_READ)
    today, _ = await _today_and_zone(identity, actor.organization_id)
    worker_documents.log_access(session, actor, worker.id, "open", f"case:{case.id}")
    detail = await _detail(session, actor, case, worker, today)
    await session.commit()
    return detail


async def create_case(
    session: AsyncSession,
    actor: Actor,
    payload: DisciplinaryCaseCreate,
    identity: IdentityClient,
) -> DisciplinaryCaseDetailResponse:
    worker = (
        await session.execute(
            select(Worker).where(
                Worker.id == payload.worker_id,
                Worker.organization_id == actor.organization_id,
            )
        )
    ).scalar_one_or_none()
    if worker is None or is_own_record(actor, worker):
        raise DisciplinaryCaseNotFoundError()
    if not worker_scope(actor, permissions.DISCIPLINE_MANAGE).covers(worker):
        raise DisciplinaryCaseNotFoundError()

    reject_template_braces(payload.description, "description")
    today, _ = await _today_and_zone(identity, actor.organization_id)
    if payload.incident_date > today:
        raise ValidationFailedError("incident_date", "Incident date cannot be in the future")

    code = await codes.next_case_code(session, actor.organization_id, year=today.year)
    case = DisciplinaryCase(
        organization_id=actor.organization_id,
        worker_id=worker.id,
        code=code,
        category=payload.category,
        incident_date=payload.incident_date,
        description=payload.description,
        internal_note=payload.internal_note,
        status="reported",
        reported_by=actor.user_id,
    )
    session.add(case)
    return await _flush_and_detail(session, actor, case, worker, today)


async def update_case(
    session: AsyncSession,
    actor: Actor,
    case_id: uuid.UUID,
    payload: DisciplinaryCaseUpdate,
    identity: IdentityClient,
) -> DisciplinaryCaseDetailResponse:
    case, worker = await _load_case_and_worker(
        session, actor, case_id, permissions.DISCIPLINE_MANAGE, for_update=True
    )
    if case.status != "reported":
        raise ConflictError("Case details can only be edited while reported", code="CASE_STATE")
    today, _ = await _today_and_zone(identity, actor.organization_id)
    fields = payload.model_dump(exclude_unset=True)
    if "incident_date" in fields and fields["incident_date"] is not None:
        if fields["incident_date"] > today:
            raise ValidationFailedError("incident_date", "Incident date cannot be in the future")
        case.incident_date = fields["incident_date"]
    if "description" in fields and fields["description"] is not None:
        reject_template_braces(fields["description"], "description")
        case.description = fields["description"]
    if "category" in fields and fields["category"] is not None:
        case.category = fields["category"]
    if "internal_note" in fields:
        case.internal_note = fields["internal_note"]

    # The employee reads these details in the case and in the letter: an unissued request follows them.
    if fields.keys() & {"incident_date", "description", "category"}:
        notice = await _notice_letter(session, case)
        if notice is not None and notice.status == "draft":
            await letter_drafts.fill_explanation_notice_draft(session, notice, worker, case)

    return await _flush_and_detail(session, actor, case, worker, today)


async def ask_explanation(
    session: AsyncSession,
    actor: Actor,
    case_id: uuid.UUID,
    payload: AskExplanationRequest,
    identity: IdentityClient,
) -> DisciplinaryCaseDetailResponse:
    case, worker = await _load_case_and_worker(
        session, actor, case_id, permissions.DISCIPLINE_MANAGE, for_update=True
    )
    if case.status != "reported":
        raise ConflictError("A request for explanation can only be made while reported", code="CASE_STATE")
    today, _ = await _today_and_zone(identity, actor.organization_id)
    if payload.reply_due_date <= today:
        raise ValidationFailedError("reply_due_date", "Reply due date must be after today")

    case.reply_due_date = payload.reply_due_date
    existing_draft = await _notice_letter(session, case)
    if existing_draft is not None:
        if existing_draft.status != "draft":
            raise ConflictError("The request for explanation has already been issued", code="CASE_STATE")
        await letter_drafts.fill_explanation_notice_draft(session, existing_draft, worker, case)
    else:
        await letter_drafts.draft_explanation_notice_letter(session, worker, case, created_by=actor.user_id)

    return await _flush_and_detail(session, actor, case, worker, today)


async def record_reply(
    session: AsyncSession,
    actor: Actor,
    case_id: uuid.UUID,
    payload: RecordReplyRequest,
    identity: IdentityClient,
) -> DisciplinaryCaseDetailResponse:
    case, worker = await _load_case_and_worker(
        session, actor, case_id, permissions.DISCIPLINE_MANAGE, for_update=True
    )
    if case.status != "awaiting_reply":
        raise ConflictError("A reply can only be recorded while awaiting a reply", code="CASE_STATE")

    today, zone = await _today_and_zone(identity, actor.organization_id)
    if payload.replied_on > today:
        raise ValidationFailedError("replied_on", "Reply date cannot be in the future")
    if case.notice_issued_at is not None:
        notice_local_date = local_time.local_wall_time(case.notice_issued_at, zone).date()
        if payload.replied_on < notice_local_date:
            raise ValidationFailedError("replied_on", "Reply date cannot be before the notice date")

    case.reply_text = payload.text
    case.replied_at = (
        datetime.now(timezone.utc)
        if payload.replied_on == today
        else datetime(
            payload.replied_on.year, payload.replied_on.month, payload.replied_on.day, tzinfo=zone
        ).astimezone(timezone.utc)
    )
    case.reply_recorded_by = actor.user_id
    case.status = "replied"
    return await _flush_and_detail(session, actor, case, worker, today)


async def decide_case(
    session: AsyncSession,
    actor: Actor,
    case_id: uuid.UUID,
    payload: DecideCaseRequest,
    identity: IdentityClient,
) -> tuple[DisciplinaryCaseDetailResponse, Optional[tuple[Actor, DisciplinaryCase, Worker]]]:
    case, worker = await _load_case_and_worker(
        session, actor, case_id, permissions.DISCIPLINE_MANAGE, for_update=True
    )
    if case.reported_by == actor.user_id:
        raise SelfApprovalError("The person who reported this case cannot decide it")
    reject_template_braces(payload.reason, "reason")

    today, _ = await _today_and_zone(identity, actor.organization_id)
    can_decide_without_reply = (
        case.status == "awaiting_reply"
        and case.reply_due_date is not None
        and today > case.reply_due_date
    )
    if case.status != "replied" and not can_decide_without_reply:
        if case.status == "awaiting_reply":
            raise ConflictError(
                "Cannot decide before a reply arrives or the due date has passed", code="CASE_STATE"
            )
        raise ConflictError(f"A {case.status} case cannot be decided", code="CASE_STATE")

    settings_row = await job_descriptions.get_settings(session, actor.organization_id)
    case.decision = payload.decision
    case.decision_reason = payload.reason
    case.decided_by = actor.user_id
    case.decided_at = datetime.now(timezone.utc)
    case.status = "decided"

    notice: Optional[tuple[Actor, DisciplinaryCase, Worker]] = None
    if payload.decision in WARNING_DECISIONS:
        case.active_months = settings_row.warning_active_months
        await letter_drafts.draft_warning_letter(session, worker, case, created_by=actor.user_id)
    else:
        case.active_months = None
        if worker.user_id is not None:
            notice = (actor, case, worker)

    return await _flush_and_detail(session, actor, case, worker, today), notice


async def withdraw_case(
    session: AsyncSession,
    actor: Actor,
    case_id: uuid.UUID,
    payload: WithdrawCaseRequest,
    identity: IdentityClient,
) -> tuple[DisciplinaryCaseDetailResponse, Optional[tuple[Actor, DisciplinaryCase, Worker]]]:
    case, worker = await _load_case_and_worker(
        session, actor, case_id, permissions.DISCIPLINE_MANAGE, for_update=True
    )
    if case.status == "withdrawn":
        raise ConflictError("This case is already withdrawn", code="CASE_STATE")
    if case.status == "decided" and case.reported_by == actor.user_id:
        raise SelfApprovalError("The person who reported this case cannot withdraw it after a decision")

    # Lock the case's draft letters (including replacement drafts) strictly after the case lock.
    drafts = (
        await session.execute(
            select(HrLetter)
            .where(
                HrLetter.organization_id == actor.organization_id,
                HrLetter.source_type == CASE_SOURCE,
                HrLetter.source_id == case.id,
                HrLetter.status == "draft",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    for draft in drafts:
        draft.status = "cancelled"
        draft.live_key = None

    had_notice = case.notice_issued_at is not None
    case.status = "withdrawn"
    case.withdrawn_by = actor.user_id
    case.withdrawn_at = datetime.now(timezone.utc)
    case.withdraw_reason = payload.reason

    today, _ = await _today_and_zone(identity, actor.organization_id)
    notice = (actor, case, worker) if had_notice and worker.user_id is not None else None
    return await _flush_and_detail(session, actor, case, worker, today), notice


# --- Employee self-service (/workers/me/disciplinary-cases) ------------------------------------


async def list_my_cases(
    session: AsyncSession,
    actor: Actor,
    identity: IdentityClient,
    *,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[MyDisciplinaryCaseListItem]:
    today, _ = await _today_and_zone(identity, actor.organization_id)
    query = select(DisciplinaryCase).where(
        DisciplinaryCase.organization_id == actor.organization_id,
        DisciplinaryCase.worker_id.in_(_own_worker_ids(actor)),
        DisciplinaryCase.notice_issued_at.is_not(None),
    )
    rows, page = await paginate(
        session, query, DisciplinaryCase, limit, cursor, order_by=DisciplinaryCase.created_at, descending=True
    )
    return PageResponse(data=[_my_list_item(row, today) for row in rows], page=page)


async def get_my_case(
    session: AsyncSession,
    actor: Actor,
    case_id: uuid.UUID,
    identity: IdentityClient,
) -> MyDisciplinaryCaseDetailResponse:
    case, _ = await _load_case_for_employee(session, actor, case_id)
    today, _ = await _today_and_zone(identity, actor.organization_id)
    return _my_detail(case, today)


async def reply_to_my_case(
    session: AsyncSession,
    actor: Actor,
    case_id: uuid.UUID,
    payload: CaseReplyRequest,
    identity: IdentityClient,
) -> tuple[MyDisciplinaryCaseDetailResponse, Optional[tuple[Actor, DisciplinaryCase]]]:
    case, _ = await _load_case_for_employee(session, actor, case_id, for_update=True)
    if case.status != "awaiting_reply":
        raise ConflictError("You can only reply while the case is awaiting your reply", code="CASE_STATE")

    today, _ = await _today_and_zone(identity, actor.organization_id)
    case.reply_text = payload.text
    case.replied_at = datetime.now(timezone.utc)
    case.reply_recorded_by = None
    case.status = "replied"
    await session.flush()
    notice = (actor, case) if case.notice_issued_by is not None else None
    return _my_detail(case, today), notice
