import uuid
from datetime import date, datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from exceptions import ConflictError, ValidationFailedError, WorkerNotFoundError
from models.identity_sync import WorkerIdentitySync
from models.worker import Worker, WorkerDocument, WorkerTimelineEvent
from schemas.common import PageMeta
from schemas.worker import (
    ImportableUser,
    TimelineEventCreate,
    WorkerCreate,
    WorkerDetailResponse,
    WorkerImportItem,
    WorkerImportSkipped,
    WorkerResponse,
    WorkerUpdate,
)
from services.codes import next_worker_code
from services.identity_client import IdentityClient, IdentityEmployee
from services.designation import designation_from_roles, refresh_designations
from services.identity_sync import queue_sync
from services.outbox_tasks import queue_onboarding_checklist
from services.pagination import paginate
from services.posts import extra_post_counts, start_primary_post, sync_primary_post


def _worker_to_response(w: Worker, identity_sync_status: Optional[str] = None) -> dict:
    d = {
        "id": w.id,
        "organization_id": w.organization_id,
        "worker_code": w.worker_code,
        "attendance_code": w.attendance_code,
        "user_id": w.user_id,
        "name": f"{w.first_name} {w.last_name}".strip(),
        "first_name": w.first_name,
        "last_name": w.last_name,
        "work_email": w.work_email,
        "personal_email": w.personal_email,
        "phone": w.phone,
        "date_of_birth": w.date_of_birth,
        "gender": w.gender,
        "blood_group": w.blood_group,
        "residential_address": w.residential_address,
        "emergency_contact_name": w.emergency_contact_name,
        "emergency_contact_relation": w.emergency_contact_relation,
        "emergency_contact_phone": w.emergency_contact_phone,
        "unit_id": w.unit_id,
        "designation": w.designation,
        "job_title": w.job_title,
        "manager_id": w.manager_id,
        "employment_type": w.employment_type,
        "status": w.status,
        "date_of_joining": w.date_of_joining,
        "probation_end_date": w.probation_end_date,
        "confirmation_date": w.confirmation_date,
        "resignation_date": w.resignation_date,
        "last_working_date": w.last_working_date,
        "joining_date_needs_check": w.joining_date_needs_check,
        "needs_completion": w.needs_completion,
        "completion_note": w.completion_note,
        "identity_sync_status": identity_sync_status,
        "created_at": w.created_at,
        "updated_at": w.updated_at,
    }
    return d


async def _sync_statuses(session: AsyncSession, workers: list[Worker]) -> dict[uuid.UUID, str]:
    linked_ids = [w.id for w in workers if w.user_id is not None]
    states: dict[uuid.UUID, WorkerIdentitySync] = {}
    if linked_ids:
        rows = (
            await session.execute(select(WorkerIdentitySync).where(WorkerIdentitySync.worker_id.in_(linked_ids)))
        ).scalars().all()
        states = {row.worker_id: row for row in rows}
    result: dict[uuid.UUID, str] = {}
    for w in workers:
        if w.user_id is None:
            result[w.id] = "not_linked"
        elif w.id not in states:
            result[w.id] = "not_synced"
        else:
            state = states[w.id]
            result[w.id] = (
                {"failed": "failed", "pending": "pending"}.get(state.status)
                or ("drift" if state.drift else "in_sync")
            )
    return result


async def create_worker(
    session: AsyncSession, organization_id: uuid.UUID, data: WorkerCreate, identity: Optional[IdentityClient] = None
) -> Worker:
    # Check email uniqueness in organization
    existing_email = (
        await session.execute(
            select(Worker).where(
                Worker.organization_id == organization_id,
                Worker.work_email == data.work_email,
            )
        )
    ).scalar_one_or_none()
    if existing_email:
        raise ConflictError(f"Worker with work email '{data.work_email}' already exists")

    # Generate or assign worker code
    if data.custom_worker_code:
        worker_code = data.custom_worker_code.strip()
        if await _worker_code_taken(session, organization_id, worker_code):
            raise ConflictError(f"Worker code '{worker_code}' is already assigned")
    else:
        worker_code = await next_worker_code(session, organization_id)

    attendance_code = (data.attendance_code or "").strip() or None
    if attendance_code and await _code_taken(session, organization_id, Worker.attendance_code, attendance_code):
        raise ConflictError(f"Attendance code '{attendance_code}' is already assigned")

    if data.user_id and await _linked_user_ids(session, organization_id, [data.user_id]):
        raise ConflictError("This user already has an employee record", code="USER_ALREADY_LINKED")
    if data.user_id and identity is not None:
        # The login is checked with Identity, never trusted: linking a record to someone else's user would
        # show them this file and let People rewrite their department and access.
        if not await identity.is_active_employee(organization_id, data.user_id):
            raise ValidationFailedError("user_id", "Not an active employee user of this organization")

    # Validate manager if provided
    if data.manager_id:
        manager = (
            await session.execute(
                select(Worker).where(
                    Worker.organization_id == organization_id,
                    Worker.id == data.manager_id,
                )
            )
        ).scalar_one_or_none()
        if not manager:
            raise ValidationFailedError("manager_id", f"Manager '{data.manager_id}' not found in organization")

    worker = Worker(
        organization_id=organization_id,
        worker_code=worker_code,
        attendance_code=attendance_code,
        user_id=data.user_id,
        first_name=data.first_name.strip(),
        last_name=(data.last_name or "").strip(),
        work_email=data.work_email.strip(),
        personal_email=data.personal_email.strip() if data.personal_email else None,
        phone=data.phone.strip() if data.phone else None,
        date_of_birth=data.date_of_birth,
        gender=data.gender,
        blood_group=data.blood_group,
        residential_address=data.residential_address,
        emergency_contact_name=data.emergency_contact_name,
        emergency_contact_relation=data.emergency_contact_relation,
        emergency_contact_phone=data.emergency_contact_phone,
        unit_id=data.unit_id,
        designation=data.designation.strip(),
        job_title=data.job_title.strip() if data.job_title else data.designation.strip(),
        manager_id=data.manager_id,
        employment_type=data.employment_type,
        status=data.status,
        date_of_joining=data.date_of_joining,  # Fully supports past back-dated joining dates
        probation_end_date=data.probation_end_date,
        confirmation_date=data.confirmation_date,
        resignation_date=data.resignation_date,
        last_working_date=data.last_working_date,
    )
    session.add(worker)
    await session.flush()
    await start_primary_post(session, worker)
    await queue_sync(session, worker)

    # Automatically create the initial hiring timeline event (with the effective joining date)
    join_event = WorkerTimelineEvent(
        organization_id=organization_id,
        worker_id=worker.id,
        event_category="hire",
        title=f"Joined as {worker.designation}",
        description=f"Joined organization on {worker.date_of_joining.isoformat()} under {worker.employment_type.replace('_', ' ')} status",
        effective_date=worker.date_of_joining,
        new_state={"designation": worker.designation, "unit_id": str(worker.unit_id) if worker.unit_id else None},
    )
    session.add(join_event)
    await queue_onboarding_checklist(session, organization_id, worker)
    await session.flush()

    return worker


async def update_worker(
    session: AsyncSession, organization_id: uuid.UUID, worker_id: uuid.UUID, data: WorkerUpdate
) -> Worker:
    worker = (
        await session.execute(
            select(Worker).where(
                Worker.organization_id == organization_id,
                Worker.id == worker_id,
            )
        )
    ).scalar_one_or_none()
    if not worker:
        raise WorkerNotFoundError(str(worker_id))

    update_dict = data.model_dump(exclude_unset=True)

    for field in REQUIRED_FIELDS:
        if field in update_dict and (update_dict[field] is None or str(update_dict[field]).strip() == ""):
            raise ValidationFailedError(field, "This field is required")
    # Someone known by one name has no last name; store "" rather than NULL to match the column and imports.
    if "last_name" in update_dict:
        update_dict["last_name"] = (update_dict["last_name"] or "").strip()
    if update_dict.get("status") == "exited" and worker.status != "exited":
        raise ConflictError("An exit goes through a separation case (clearances and settlement)", code="SEPARATION_REQUIRED")

    # The employee code can be filled in later; a blank one clears it.
    if "worker_code" in update_dict:
        update_dict["worker_code"] = (update_dict["worker_code"] or "").strip() or None
        new_code = update_dict["worker_code"]
        if new_code and await _worker_code_taken(
            session, organization_id, new_code, exclude_worker_id=worker.id
        ):
            raise ConflictError(f"Worker code '{new_code}' is already assigned")

    if "attendance_code" in update_dict:
        update_dict["attendance_code"] = (update_dict["attendance_code"] or "").strip() or None
        new_att_code = update_dict["attendance_code"]
        if new_att_code and await _code_taken(
            session, organization_id, Worker.attendance_code, new_att_code, exclude_worker_id=worker.id
        ):
            raise ConflictError(f"Attendance code '{new_att_code}' is already assigned")

    # Validate work email uniqueness if updated
    if "work_email" in update_dict and update_dict["work_email"] != worker.work_email:
        existing_email = (
            await session.execute(
                select(Worker).where(
                    Worker.organization_id == organization_id,
                    Worker.work_email == update_dict["work_email"],
                    Worker.id != worker.id,
                )
            )
        ).scalar_one_or_none()
        if existing_email:
            raise ConflictError(f"Worker with work email '{update_dict['work_email']}' already exists")

    # Validate manager if updated
    if "manager_id" in update_dict and update_dict["manager_id"] is not None:
        if update_dict["manager_id"] == worker.id:
            raise ValidationFailedError("manager_id", "A worker cannot be their own manager")
        manager = (
            await session.execute(
                select(Worker).where(
                    Worker.organization_id == organization_id,
                    Worker.id == update_dict["manager_id"],
                )
            )
        ).scalar_one_or_none()
        if not manager:
            raise ValidationFailedError("manager_id", f"Manager '{update_dict['manager_id']}' not found in organization")
        if await _reports_to(session, manager, worker.id):
            raise ValidationFailedError("manager_id", "That manager reports to this worker")

    # A new designation is a promotion, demotion or correction: it goes through a role change so
    # that someone else approves it and the record of it is kept.
    if "designation" in update_dict and update_dict["designation"] != worker.designation:
        raise ConflictError(
            "Change the designation with a role change, so it is approved and recorded",
            code="ROLE_CHANGE_REQUIRED",
        )
    update_dict.pop("designation", None)

    if "date_of_joining" in update_dict and "joining_date_needs_check" not in update_dict:
        update_dict["joining_date_needs_check"] = False
    if update_dict.get("needs_completion") is False:
        update_dict["completion_note"] = None
        if "joining_date_needs_check" not in update_dict:
            update_dict["joining_date_needs_check"] = False

    for field, val in update_dict.items():
        setattr(worker, field, val)

    # Department and manager belong to the primary post: keep it in step with the record.
    await sync_primary_post(session, worker, datetime.now(timezone.utc).date())
    await queue_sync(session, worker)
    if "date_of_joining" in update_dict and worker.date_of_joining is not None:
        await queue_onboarding_checklist(session, organization_id, worker)
    await session.flush()
    await session.refresh(worker)
    return worker


# Columns that cannot be emptied: a request that clears one is refused instead of failing in the database.
REQUIRED_FIELDS = ("first_name", "work_email", "date_of_joining", "employment_type", "status")
MAX_REPORTING_DEPTH = 100  # longer than any real chain; stops a corrupt loop from spinning


async def _reports_to(session: AsyncSession, manager: Worker, worker_id: uuid.UUID) -> bool:
    """Whether `manager` is `worker_id` or somewhere below them: making them the manager would close a loop."""
    current: Optional[Worker] = manager
    for _ in range(MAX_REPORTING_DEPTH):
        if current is None:
            return False
        if current.id == worker_id:
            return True
        current = await session.get(Worker, current.manager_id) if current.manager_id else None
    return True


async def list_workers(
    session: AsyncSession,
    organization_id: uuid.UUID,
    unit_id: Optional[uuid.UUID] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
    user_ids: Optional[list[uuid.UUID]] = None,
    has_login: Optional[bool] = None,
    needs_completion: Optional[bool] = None,
    identity: Optional[IdentityClient] = None,
    scope: Optional[ColumnElement[bool]] = None,
) -> tuple[list[dict], PageMeta]:
    stmt = select(Worker).where(Worker.organization_id == organization_id)
    if scope is not None:
        stmt = stmt.where(scope)  # the caller's reach, before pagination
    if user_ids:
        stmt = stmt.where(Worker.user_id.in_(user_ids))
    if has_login is not None:
        stmt = stmt.where(Worker.user_id.is_not(None) if has_login else Worker.user_id.is_(None))
    if needs_completion is True:
        stmt = stmt.where(
            Worker.status != "exited",
            or_(Worker.needs_completion.is_(True), Worker.joining_date_needs_check.is_(True)),
        )
    elif needs_completion is False:
        stmt = stmt.where(Worker.needs_completion.is_(False), Worker.joining_date_needs_check.is_(False))
    if unit_id:
        stmt = stmt.where(Worker.unit_id == unit_id)
    if status:
        stmt = stmt.where(Worker.status == status)
    if search:
        s = f"%{search.strip()}%"
        stmt = stmt.where(
            or_(
                Worker.first_name.ilike(s),
                Worker.last_name.ilike(s),
                Worker.worker_code.ilike(s),
                Worker.attendance_code.ilike(s),
                Worker.work_email.ilike(s),
                Worker.designation.ilike(s),
            )
        )

    rows, page = await paginate(
        session, stmt, Worker, limit=limit, cursor=cursor, order_by=Worker.created_at, descending=False
    )
    if identity is not None:
        await refresh_designations(session, identity, rows)  # their role in Identity is their designation
    extra_posts = await extra_post_counts(session, [w.id for w in rows])
    sync_statuses = await _sync_statuses(session, rows)
    return [
        {**_worker_to_response(w, sync_statuses.get(w.id)), "extra_post_count": extra_posts.get(w.id, 0)}
        for w in rows
    ], page


async def get_worker_detail(
    session: AsyncSession, organization_id: uuid.UUID, worker_id: uuid.UUID, identity: Optional[IdentityClient] = None
) -> dict:
    worker = (
        await session.execute(
            select(Worker).where(
                Worker.organization_id == organization_id,
                Worker.id == worker_id,
            )
        )
    ).scalar_one_or_none()
    if not worker:
        raise WorkerNotFoundError(str(worker_id))
    if identity is not None:
        await refresh_designations(session, identity, [worker])

    sync_statuses = await _sync_statuses(session, [worker])
    data = _worker_to_response(worker, sync_statuses.get(worker.id))
    data["extra_post_count"] = (await extra_post_counts(session, [worker.id])).get(worker.id, 0)

    # Manager resolution
    if worker.manager_id:
        mgr = (
            await session.execute(
                select(Worker).where(
                    Worker.organization_id == organization_id,
                    Worker.id == worker.manager_id,
                )
            )
        ).scalar_one_or_none()
        if mgr:
            data["manager"] = {
                "id": mgr.id,
                "worker_code": mgr.worker_code,
                "name": f"{mgr.first_name} {mgr.last_name}".strip(),
                "designation": mgr.designation,
            }

    # Direct reports count
    report_count = (
        await session.execute(
            select(func.count(Worker.id)).where(
                Worker.organization_id == organization_id,
                Worker.manager_id == worker.id,
                Worker.status == "active",
            )
        )
    ).scalar_one()
    data["direct_reports_count"] = report_count

    # Timeline events
    timeline_rows = (
        await session.execute(
            select(WorkerTimelineEvent)
            .where(
                WorkerTimelineEvent.organization_id == organization_id,
                WorkerTimelineEvent.worker_id == worker.id,
            )
            .order_by(WorkerTimelineEvent.effective_date.desc(), WorkerTimelineEvent.recorded_at.desc())
        )
    ).scalars().all()
    data["timeline"] = timeline_rows

    return data


async def add_timeline_event(
    session: AsyncSession,
    organization_id: uuid.UUID,
    worker_id: uuid.UUID,
    data: TimelineEventCreate,
) -> WorkerTimelineEvent:
    worker = (
        await session.execute(
            select(Worker).where(
                Worker.organization_id == organization_id,
                Worker.id == worker_id,
            )
        )
    ).scalar_one_or_none()
    if not worker:
        raise WorkerNotFoundError(str(worker_id))

    event = WorkerTimelineEvent(
        organization_id=organization_id,
        worker_id=worker.id,
        event_category=data.event_category,
        title=data.title,
        description=data.description,
        effective_date=data.effective_date,  # Supports past back-dating or future dates!
        previous_state=data.previous_state,
        new_state=data.new_state,
    )
    session.add(event)
    await session.flush()
    return event


# --- Creating workers from identity users -------------------------------------------------------

IDENTITY_FETCH_SIZE = 100
# Pages of identity users read for one importable list; most may already be linked.
MAX_IDENTITY_FETCHES = 5

SKIP_NOT_ACTIVE_EMPLOYEE = "not_an_active_employee"
SKIP_ALREADY_LINKED = "already_linked"
SKIP_DUPLICATE_IN_REQUEST = "duplicate_in_request"
SKIP_EMAIL_TAKEN = "work_email_taken"
SKIP_CODE_TAKEN = "worker_code_taken"
SKIP_NO_ROLE = "no_role"


async def _code_taken(
    session: AsyncSession,
    organization_id: uuid.UUID,
    column,
    code: str,
    *,
    exclude_worker_id: Optional[uuid.UUID] = None,
) -> bool:
    stmt = select(Worker.id).where(
        Worker.organization_id == organization_id,
        func.lower(column) == code.lower(),
    )
    if exclude_worker_id is not None:
        stmt = stmt.where(Worker.id != exclude_worker_id)
    found = await session.execute(stmt)
    return found.first() is not None


async def _worker_code_taken(
    session: AsyncSession,
    organization_id: uuid.UUID,
    code: str,
    *,
    exclude_worker_id: Optional[uuid.UUID] = None,
) -> bool:
    return await _code_taken(
        session, organization_id, Worker.worker_code, code, exclude_worker_id=exclude_worker_id
    )


async def _linked_user_ids(session: AsyncSession, organization_id: uuid.UUID, user_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    if not user_ids:
        return set()
    rows = await session.execute(
        select(Worker.user_id).where(Worker.organization_id == organization_id, Worker.user_id.in_(user_ids))
    )
    return set(rows.scalars().all())


def _to_importable(employee: IdentityEmployee) -> ImportableUser:
    return ImportableUser(
        user_id=employee.id,
        name=employee.name,
        email=employee.email,
        phone=employee.phone,
        employee_code=employee.employee_code,
        unit_id=employee.home_unit_id,
        manager_user_id=employee.manager_user_id,
        date_of_joining=employee.date_of_joining,
        invitation_accepted_at=employee.invitation_accepted_at,
        roles=[role.name for role in employee.roles],
        designation=designation_from_roles(employee),
    )


def _parse_offset(cursor: Optional[str]) -> int:
    try:
        offset = int(cursor) if cursor else 0
    except ValueError:
        raise ValidationFailedError("cursor", "Malformed cursor") from None
    if offset < 0:
        raise ValidationFailedError("cursor", "Malformed cursor")
    return offset


async def list_importable_users(
    session: AsyncSession,
    identity: IdentityClient,
    organization_id: uuid.UUID,
    search: Optional[str],
    limit: int,
    cursor: Optional[str],
) -> tuple[list[ImportableUser], PageMeta]:
    """
    Identity's active employee users that have no worker yet. Identity pages the users; the ones
    already linked are dropped here, so several identity pages may be read to fill one answer.
    The cursor is the position in identity's list.
    """
    next_offset = _parse_offset(cursor)
    rows: list[ImportableUser] = []

    for _ in range(MAX_IDENTITY_FETCHES):
        page = await identity.list_employees(
            organization_id, search=search, limit=IDENTITY_FETCH_SIZE, offset=next_offset
        )
        linked = await _linked_user_ids(session, organization_id, [employee.id for employee in page.data])
        for position, employee in enumerate(page.data, start=1):
            if employee.id in linked:
                continue
            rows.append(_to_importable(employee))
            if len(rows) == limit:
                has_more = position < len(page.data) or page.has_more
                return rows, _page_meta(next_offset + position, has_more, limit)
        next_offset += len(page.data)
        if not page.has_more:
            return rows, _page_meta(next_offset, False, limit)

    return rows, _page_meta(next_offset, True, limit)


def _page_meta(next_offset: int, has_more: bool, limit: int) -> PageMeta:
    return PageMeta(next_cursor=str(next_offset) if has_more else None, has_more=has_more, limit=limit)


def _split_name(name: str) -> tuple[str, str]:
    first, _, last = name.strip().partition(" ")
    return first, last.strip()


async def import_workers_from_users(
    session: AsyncSession,
    identity: IdentityClient,
    organization_id: uuid.UUID,
    items: list[WorkerImportItem],
) -> tuple[list[Worker], list[WorkerImportSkipped]]:
    """
    Create a worker for each requested identity user. Every user is checked with identity again
    (active, employee type, this organization), so the ids sent by the client are never trusted.
    Users that cannot be imported are reported with a reason; the rest still are.
    """
    skipped: list[WorkerImportSkipped] = []
    unique_items: dict[uuid.UUID, WorkerImportItem] = {}
    for item in items:
        if item.user_id in unique_items:
            skipped.append(WorkerImportSkipped(user_id=item.user_id, reason=SKIP_DUPLICATE_IN_REQUEST))
        else:
            unique_items[item.user_id] = item

    page = await identity.list_employees(
        organization_id, user_ids=list(unique_items), limit=len(unique_items)
    )
    employees = {employee.id: employee for employee in page.data}
    linked = await _linked_user_ids(session, organization_id, list(unique_items))

    created: list[Worker] = []
    for user_id, item in unique_items.items():
        employee = employees.get(user_id)
        if employee is None:
            skipped.append(WorkerImportSkipped(user_id=user_id, reason=SKIP_NOT_ACTIVE_EMPLOYEE))
        elif user_id in linked:
            skipped.append(WorkerImportSkipped(user_id=user_id, reason=SKIP_ALREADY_LINKED))
        elif reason := await _import_one(session, organization_id, employee, item, created):
            skipped.append(WorkerImportSkipped(user_id=user_id, reason=reason))

    await _link_managers(session, organization_id, created, employees)
    return created, skipped


async def _import_one(
    session: AsyncSession,
    organization_id: uuid.UUID,
    employee: IdentityEmployee,
    item: WorkerImportItem,
    created: list[Worker],
    *,
    joining_date_needs_check: bool = False,
    needs_completion: bool = False,
    extra_notes: Optional[list[str]] = None,
    hire_description: str = "Created from an existing user",
) -> Optional[str]:
    """Create one worker and append it to `created`; the reason it was skipped, if it was."""
    designation = (item.designation or "").strip() or designation_from_roles(employee)
    if designation is None:
        return SKIP_NO_ROLE
    email_taken = await session.execute(
        select(Worker.id).where(Worker.organization_id == organization_id, Worker.work_email == employee.email)
    )
    if email_taken.first():
        return SKIP_EMAIL_TAKEN

    notes = list(extra_notes or [])
    explicit_code = (item.worker_code or "").strip() or None
    worker_code = explicit_code or (employee.employee_code or "").strip() or None
    if worker_code and await _worker_code_taken(session, organization_id, worker_code):
        if explicit_code:
            return SKIP_CODE_TAKEN
        notes.append(f"Employee code '{worker_code}' was already assigned, so it was left empty")
        worker_code = None  # identity's own code collides; the code can be filled in later
        needs_completion = True

    first_name, last_name = _split_name(employee.name)
    completion_note = "; ".join(notes) or None
    worker = Worker(
        organization_id=organization_id,
        worker_code=worker_code,
        user_id=employee.id,
        first_name=first_name,
        last_name=last_name,
        work_email=employee.email,
        phone=employee.phone,
        unit_id=employee.home_unit_id,
        designation=designation,
        designation_checked_at=datetime.now(timezone.utc),
        employment_type=item.employment_type,
        status="active",
        date_of_joining=item.date_of_joining,
        joining_date_needs_check=joining_date_needs_check,
        needs_completion=needs_completion,
        completion_note=completion_note,
    )
    try:
        async with session.begin_nested():
            session.add(worker)
            await session.flush()
            await start_primary_post(session, worker)
    except IntegrityError:
        return SKIP_ALREADY_LINKED  # a concurrent import linked this user first

    timeline_desc = f"{hire_description}. {completion_note}" if completion_note else hire_description
    session.add(
        WorkerTimelineEvent(
            organization_id=organization_id,
            worker_id=worker.id,
            event_category="hire",
            title=f"Joined as {worker.designation}",
            description=timeline_desc,
            effective_date=worker.date_of_joining,
            new_state={
                "designation": worker.designation,
                "unit_id": str(worker.unit_id) if worker.unit_id else None,
                "source": "identity_import",
            },
        )
    )
    await queue_sync(session, worker)
    created.append(worker)
    return None


def _zone_for(tz_name: Optional[str]) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name or settings.default_timezone)
    except ZoneInfoNotFoundError:
        return ZoneInfo(settings.default_timezone)


def _joining_date_for(employee: IdentityEmployee, zone: ZoneInfo) -> tuple[date, bool]:
    if employee.date_of_joining is not None:
        return employee.date_of_joining, False
    accepted = employee.invitation_accepted_at or employee.created_at
    if accepted is not None:
        if accepted.tzinfo is None:
            accepted = accepted.replace(tzinfo=timezone.utc)
        return accepted.astimezone(zone).date(), True
    return datetime.now(zone).date(), True


async def auto_create_workers_for_org(
    session: AsyncSession,
    identity: IdentityClient,
    organization_id: uuid.UUID,
    *,
    tz_name: Optional[str] = None,
) -> list[Worker]:
    """
    Create employee records for active employee logins in `organization_id` that have none yet.
    Reuses `_import_one` rules (code copied, collision left empty with a note, never two records per login).
    """
    zone = _zone_for(tz_name)
    offset = 0
    created: list[Worker] = []
    seen_employees: dict[uuid.UUID, IdentityEmployee] = {}
    max_auto_scan = 10_000

    while offset < max_auto_scan:
        page = await identity.list_employees(
            organization_id, limit=IDENTITY_FETCH_SIZE, offset=offset
        )
        if not page.data:
            break
        for emp in page.data:
            seen_employees[emp.id] = emp
        linked = await _linked_user_ids(session, organization_id, [emp.id for emp in page.data])
        for employee in page.data:
            if employee.id in linked:
                continue
            joining_date, needs_check = _joining_date_for(employee, zone)
            notes: list[str] = []
            if needs_check:
                notes.append("Date of joining defaulted to invitation acceptance date — check this")
            derived_designation = designation_from_roles(employee)
            if derived_designation is None:
                notes.append("No role assigned yet — check designation")
            item = WorkerImportItem(
                user_id=employee.id,
                designation=derived_designation or "Employee",
                date_of_joining=joining_date,
                employment_type="full_time",
            )
            await _import_one(
                session,
                organization_id,
                employee,
                item,
                created,
                joining_date_needs_check=needs_check,
                needs_completion=True,
                extra_notes=notes,
                hire_description="Created automatically from login",
            )
        offset += len(page.data)
        if not page.has_more:
            break

    await _link_managers(session, organization_id, created, seen_employees)
    return created


async def _link_managers(
    session: AsyncSession,
    organization_id: uuid.UUID,
    created: list[Worker],
    employees: dict[uuid.UUID, IdentityEmployee],
) -> None:
    """Point each new worker at their manager's worker, when the manager (a user) has one."""
    manager_user_ids = {
        employees[worker.user_id].manager_user_id
        for worker in created
        if worker.user_id and employees[worker.user_id].manager_user_id
    }
    if not manager_user_ids:
        return
    rows = await session.execute(
        select(Worker.user_id, Worker.id).where(
            Worker.organization_id == organization_id, Worker.user_id.in_(manager_user_ids)
        )
    )
    worker_by_user = {user_id: worker_id for user_id, worker_id in rows.all()}
    for worker in created:
        manager_user_id = employees[worker.user_id].manager_user_id if worker.user_id else None
        manager_worker_id = worker_by_user.get(manager_user_id) if manager_user_id else None
        if manager_worker_id and manager_worker_id != worker.id:
            worker.manager_id = manager_worker_id
            await session.flush()
            await session.refresh(worker)  # the update refreshed `updated_at` server-side
