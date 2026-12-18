"""Standing committees and their membership rosters."""

from datetime import date, datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    CommitteeCodeTakenError,
    CommitteeDissolvedError,
    CommitteeMemberConflictError,
    CommitteeMemberNotFoundError,
    CommitteeNotFoundError,
    CommitteeVersionConflictError,
    MembershipAlreadyStartedError,
)
from models.committee import Committee, CommitteeMember
from schemas.committee import (
    CommitteeCreate,
    CommitteeDetailResponse,
    CommitteeMemberCreate,
    CommitteeMemberResponse,
    CommitteeMemberUpdate,
    CommitteeSummaryResponse,
    CommitteeUpdate,
)
from schemas.common import PageResponse, UserRef
from services.common import Directory, check_date_range, get_in_org
from services.local_time import to_local
from services.pagination import paginate_by_id

_ROLE_ORDER = {"chair": 0, "secretary": 1, "member": 2}
_SINGLE_SEAT_ROLES = {"chair", "secretary"}


async def _org_today(directory: Directory) -> date:
    zone = await directory.timezone()
    return to_local(datetime.now(timezone.utc), zone).date()


def _is_current_member(member: CommitteeMember, today: date) -> bool:
    return member.from_date <= today and (member.to_date is None or member.to_date >= today)


def _ranges_overlap(a_from: date, a_to: Optional[date], b_from: date, b_to: Optional[date]) -> bool:
    if a_to is not None and b_from > a_to:
        return False
    if b_to is not None and a_from > b_to:
        return False
    return True


def _member_sort_key(member: CommitteeMember) -> tuple[int, date, str]:
    return (_ROLE_ORDER.get(member.role, 9), member.from_date, str(member.id))


async def _member_response(member: CommitteeMember, users: dict[uuid.UUID, UserRef]) -> CommitteeMemberResponse:
    return CommitteeMemberResponse(
        id=member.id,
        committee_id=member.committee_id,
        user_id=member.user_id,
        user=users.get(member.user_id, UserRef(id=member.user_id)),
        role=member.role,
        from_date=member.from_date,
        to_date=member.to_date,
        created_at=member.created_at,
        updated_at=member.updated_at,
    )


def _summarize_members(
    members: list[CommitteeMember], today: date, users: dict[uuid.UUID, UserRef]
) -> tuple[Optional[UserRef], Optional[UserRef], int]:
    current = [m for m in members if _is_current_member(m, today)]
    chair = next((users.get(m.user_id, UserRef(id=m.user_id)) for m in current if m.role == "chair"), None)
    secretary = next((users.get(m.user_id, UserRef(id=m.user_id)) for m in current if m.role == "secretary"), None)
    return chair, secretary, len(current)


async def _check_unique_code(
    session: AsyncSession, org_id: uuid.UUID, code: str, *, exclude_id: Optional[uuid.UUID] = None
) -> None:
    query = select(Committee.id).where(Committee.organization_id == org_id, Committee.code == code)
    if exclude_id is not None:
        query = query.where(Committee.id != exclude_id)
    if (await session.execute(query.limit(1))).first():
        raise CommitteeCodeTakenError(code)


async def _next_committee_code(session: AsyncSession, org_id: uuid.UUID) -> str:
    """The next committee code (COM-0001): one past the highest COM- number in use, as meeting codes are."""
    prefix = "COM-"
    codes = (
        await session.execute(
            select(Committee.code).where(Committee.organization_id == org_id, Committee.code.like(f"{prefix}%"))
        )
    ).scalars().all()
    highest = max((int(code[len(prefix) :]) for code in codes if code[len(prefix) :].isdigit()), default=0)
    return f"{prefix}{highest + 1:04d}"


async def _check_member_conflicts(
    session: AsyncSession,
    committee_id: uuid.UUID,
    user_id: uuid.UUID,
    role: str,
    from_date: date,
    to_date: Optional[date],
    *,
    exclude_member_id: Optional[uuid.UUID] = None,
) -> None:
    query = select(CommitteeMember).where(CommitteeMember.committee_id == committee_id)
    if exclude_member_id is not None:
        query = query.where(CommitteeMember.id != exclude_member_id)
    existing = (await session.execute(query)).scalars().all()
    for other in existing:
        if not _ranges_overlap(from_date, to_date, other.from_date, other.to_date):
            continue
        if other.user_id == user_id:
            raise CommitteeMemberConflictError("This person already holds a membership on this committee in that period.")
        if role in _SINGLE_SEAT_ROLES and other.role == role:
            raise CommitteeMemberConflictError(f"This committee already has a {role} in that period.")


async def _build_detail_response(
    session: AsyncSession,
    committee: Committee,
    directory: Directory,
    today: date,
    *,
    include_past: bool = False,
) -> CommitteeDetailResponse:
    all_members = list(
        (
            await session.execute(
                select(CommitteeMember).where(CommitteeMember.committee_id == committee.id)
            )
        )
        .scalars()
        .all()
    )
    visible = (
        all_members
        if include_past
        else [m for m in all_members if m.to_date is None or m.to_date >= today]
    )
    visible.sort(key=_member_sort_key)
    users = await directory.users([m.user_id for m in all_members])
    chair, secretary, member_count = _summarize_members(all_members, today, users)
    return CommitteeDetailResponse(
        id=committee.id,
        code=committee.code,
        name=committee.name,
        mandate=committee.mandate,
        kind=committee.kind,
        meeting_frequency=committee.meeting_frequency,
        status=committee.status,
        version=committee.version,
        chair=chair,
        secretary=secretary,
        member_count=member_count,
        created_at=committee.created_at,
        updated_at=committee.updated_at,
        members=[await _member_response(m, users) for m in visible],
    )


async def list_committees(
    session: AsyncSession,
    org_id: uuid.UUID,
    directory: Directory,
    *,
    status: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[CommitteeSummaryResponse]:
    query = select(Committee).where(Committee.organization_id == org_id)
    if status is not None:
        query = query.where(Committee.status == status)
    if q is not None and q.strip():
        pattern = f"%{q.strip()}%"
        query = query.where(
            or_(
                Committee.code.ilike(pattern),
                Committee.name.ilike(pattern),
                Committee.mandate.ilike(pattern),
            )
        )
    rows, page = await paginate_by_id(session, query, Committee, limit, cursor)
    if not rows:
        return PageResponse(data=[], page=page)

    today = await _org_today(directory)
    committee_ids = [row.id for row in rows]
    members = list(
        (
            await session.execute(
                select(CommitteeMember).where(CommitteeMember.committee_id.in_(committee_ids))
            )
        )
        .scalars()
        .all()
    )
    by_committee: dict[uuid.UUID, list[CommitteeMember]] = {}
    for member in members:
        by_committee.setdefault(member.committee_id, []).append(member)
    users = await directory.users([m.user_id for m in members])

    items = []
    for row in rows:
        chair, secretary, member_count = _summarize_members(by_committee.get(row.id, []), today, users)
        items.append(
            CommitteeSummaryResponse(
                id=row.id,
                code=row.code,
                name=row.name,
                mandate=row.mandate,
                kind=row.kind,
                meeting_frequency=row.meeting_frequency,
                status=row.status,
                version=row.version,
                chair=chair,
                secretary=secretary,
                member_count=member_count,
                created_at=row.created_at,
                updated_at=row.updated_at,
            )
        )
    return PageResponse(data=items, page=page)


async def create_committee(
    session: AsyncSession, org_id: uuid.UUID, payload: CommitteeCreate, directory: Directory
) -> CommitteeDetailResponse:
    if payload.code:
        await _check_unique_code(session, org_id, payload.code)
    code = payload.code or await _next_committee_code(session, org_id)
    today = await _org_today(directory)
    committee = Committee(
        organization_id=org_id,
        code=code,
        name=payload.name,
        mandate=payload.mandate,
        kind=payload.kind,
        meeting_frequency=payload.meeting_frequency,
        status="active",
        version=1,
    )
    session.add(committee)
    try:
        await session.flush()
    except IntegrityError as exc:  # another request took the same code a moment earlier
        raise CommitteeCodeTakenError(code) from exc

    for role, uid in (("chair", payload.chair_user_id), ("secretary", payload.secretary_user_id)):
        if uid is not None:
            session.add(
                CommitteeMember(
                    organization_id=org_id,
                    committee_id=committee.id,
                    user_id=uid,
                    role=role,
                    from_date=today,
                )
            )
    await session.flush()
    return await _build_detail_response(session, committee, directory, today)


async def get_committee_detail(
    session: AsyncSession,
    org_id: uuid.UUID,
    committee_id: uuid.UUID,
    directory: Directory,
    *,
    include_past: bool = False,
) -> CommitteeDetailResponse:
    committee = await get_in_org(session, Committee, committee_id, org_id, CommitteeNotFoundError(str(committee_id)))
    today = await _org_today(directory)
    return await _build_detail_response(session, committee, directory, today, include_past=include_past)


async def update_committee(
    session: AsyncSession,
    org_id: uuid.UUID,
    committee_id: uuid.UUID,
    payload: CommitteeUpdate,
    directory: Directory,
) -> CommitteeDetailResponse:
    committee = await get_in_org(session, Committee, committee_id, org_id, CommitteeNotFoundError(str(committee_id)))
    if payload.version != committee.version:
        raise CommitteeVersionConflictError(committee.version)

    changes = payload.model_dump(exclude_unset=True)
    changes.pop("version", None)
    if "code" in changes and changes["code"] != committee.code:
        await _check_unique_code(session, org_id, changes["code"], exclude_id=committee.id)

    for field_name, value in changes.items():
        setattr(committee, field_name, value)
    committee.version += 1

    today = await _org_today(directory)
    if changes.get("status") == "dissolved":
        members = (
            await session.execute(select(CommitteeMember).where(CommitteeMember.committee_id == committee.id))
        ).scalars().all()
        for member in members:
            if member.from_date > today:
                await session.delete(member)
            elif member.to_date is None or member.to_date > today:
                member.to_date = today

    await session.flush()
    return await _build_detail_response(session, committee, directory, today)


async def add_committee_member(
    session: AsyncSession,
    org_id: uuid.UUID,
    committee_id: uuid.UUID,
    payload: CommitteeMemberCreate,
    directory: Directory,
) -> CommitteeMemberResponse:
    committee = await get_in_org(session, Committee, committee_id, org_id, CommitteeNotFoundError(str(committee_id)))
    if committee.status == "dissolved":
        raise CommitteeDissolvedError("add members to")

    today = await _org_today(directory)
    effective_from = payload.from_date if payload.from_date is not None else today
    if payload.to_date is not None:
        check_date_range(effective_from, payload.to_date, start_field="from_date", end_field="to_date")

    await _check_member_conflicts(
        session, committee.id, payload.user_id, payload.role, effective_from, payload.to_date
    )

    member = CommitteeMember(
        organization_id=org_id,
        committee_id=committee.id,
        user_id=payload.user_id,
        role=payload.role,
        from_date=effective_from,
        to_date=payload.to_date,
    )
    session.add(member)
    await session.flush()
    users = await directory.users([member.user_id])
    return await _member_response(member, users)


async def update_committee_member(
    session: AsyncSession,
    org_id: uuid.UUID,
    member_id: uuid.UUID,
    payload: CommitteeMemberUpdate,
    directory: Directory,
) -> CommitteeMemberResponse:
    member = await get_in_org(
        session, CommitteeMember, member_id, org_id, CommitteeMemberNotFoundError(str(member_id))
    )
    committee = await get_in_org(
        session, Committee, member.committee_id, org_id, CommitteeNotFoundError(str(member.committee_id))
    )

    changes = payload.model_dump(exclude_unset=True)
    next_role = changes.get("role", member.role)
    next_from = changes.get("from_date", member.from_date)
    next_to = changes["to_date"] if "to_date" in changes else member.to_date

    if next_to is not None:
        check_date_range(next_from, next_to, start_field="from_date", end_field="to_date")

    today = await _org_today(directory)
    if committee.status == "dissolved" and (next_to is None or next_to > today):
        raise CommitteeDissolvedError("extend membership on")

    await _check_member_conflicts(
        session,
        committee.id,
        member.user_id,
        next_role,
        next_from,
        next_to,
        exclude_member_id=member.id,
    )

    member.role = next_role
    member.from_date = next_from
    member.to_date = next_to
    await session.flush()
    users = await directory.users([member.user_id])
    return await _member_response(member, users)


async def delete_committee_member(
    session: AsyncSession,
    org_id: uuid.UUID,
    member_id: uuid.UUID,
    directory: Directory,
) -> None:
    member = await get_in_org(
        session, CommitteeMember, member_id, org_id, CommitteeMemberNotFoundError(str(member_id))
    )
    today = await _org_today(directory)
    if member.from_date <= today:
        raise MembershipAlreadyStartedError()
    await session.delete(member)
    await session.flush()
