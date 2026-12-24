"""
Who belongs to an org unit: the one rule for who may be given a unit's work. Identity's user
list answers `team_id` by it, and other services (delivery assigns tasks by it) ask
/internal/people.

A user belongs to unit U when their home unit is U or a unit below it, or when they are a
current extra member of a team at or below U. Extra memberships with a `valid_to` in the past
no longer count. Whether the user is active is left to the caller.

Not to be confused with where someone works (the user list's `unit_id`): only their home unit.
"""
from datetime import datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import OrgUnitNotFoundError
from models.membership import UnitMembership
from models.org_unit import OrgUnit
from models.organization import Organization
from models.rbac import Role, RoleAssignment
from models.user import User
from models.user_permission import UserPermission
from services.permission_catalog import ADMIN_ROLE_CODE
from schemas.rbac import (
    ActivePeopleResponse,
    ActivePerson,
    PeopleByEmailResponse,
    PeopleContactsResponse,
    PersonContact,
    PeopleResponse,
    PersonByEmail,
    PersonRef,
    StaffPeopleResponse,
    UnitHead,
    UnitHeadsResponse,
    UnitRefInternal,
    UnitsResponse,
)

# `unit_memberships.member_role`: the one row mirroring `users.home_unit_id` (where they work),
# and extra rows for teams they also belong to. Only teams take extra members.
HOME_UNIT_ROLE = "home_unit"
TEAM_MEMBER_ROLE = "team_member"


def belongs_to(unit: OrgUnit) -> ColumnElement[bool]:
    """A condition on `User`: the user belongs to `unit` (see the module docstring)."""
    units_at_or_below = select(OrgUnit.id).where(
        OrgUnit.organization_id == unit.organization_id,
        OrgUnit.path.startswith(unit.path),
    )
    now = datetime.now(timezone.utc)
    current_extra_members = select(UnitMembership.user_id).where(
        UnitMembership.unit_id.in_(units_at_or_below),
        UnitMembership.member_role == TEAM_MEMBER_ROLE,
        UnitMembership.valid_to.is_(None) | (UnitMembership.valid_to > now),
    )
    return or_(User.home_unit_id.in_(units_at_or_below), User.id.in_(current_extra_members))


async def active_people(
    session: AsyncSession,
    organization_id: uuid.UUID,
    unit_id: Optional[uuid.UUID],
    user_id: Optional[uuid.UUID],
    limit: int,
    permission: Optional[str] = None,
) -> ActivePeopleResponse:
    """
    The organization's active people by name, narrowed to those who work in `unit_id`, to
    `user_id` and to those who hold `permission` when given. A unit outside the organization
    is not found.
    """
    query = select(User.id, User.name, User.home_unit_id, User.manager_user_id).where(
        User.organization_id == organization_id, User.status == "active"
    )
    if unit_id is not None:
        unit = await session.get(OrgUnit, unit_id)
        if unit is None or unit.organization_id != organization_id:
            raise OrgUnitNotFoundError()
        query = query.where(belongs_to(unit))
    if user_id is not None:
        query = query.where(User.id == user_id)
    if permission is not None:
        query = query.where(holds(permission))

    rows = (await session.execute(query.order_by(User.name, User.id).limit(limit + 1))).all()
    people = [
        ActivePerson(id=row.id, name=row.name, home_unit_id=row.home_unit_id, manager_user_id=row.manager_user_id)
        for row in rows[:limit]
    ]
    return ActivePeopleResponse(data=people, has_more=len(rows) > limit)


# Active users who receive internal company announcements: client admins and staff, never
# customer portal users (`client_user`) or platform operators (`platform_admin`).
STAFF_USER_TYPES = ("employee", "contractor", "client_admin")


async def staff_people(
    session: AsyncSession,
    organization_id: uuid.UUID,
    unit_ids: list[uuid.UUID],
    limit: int,
    offset: int,
) -> StaffPeopleResponse:
    """
    One page of active staff users of `organization_id` ordered by name then id, optionally
    narrowed to those belonging to any of `unit_ids` or the units below them (home unit or
    current extra team membership). Returns the expanded unit ids when units are given.
    """
    query = select(User.id, User.name).where(
        User.organization_id == organization_id,
        User.status == "active",
        User.user_type.in_(STAFF_USER_TYPES),
    )
    expanded_unit_ids: list[uuid.UUID] = []
    wanted = list(dict.fromkeys(unit_ids))
    if wanted:
        units = (
            await session.execute(
                select(OrgUnit).where(OrgUnit.organization_id == organization_id, OrgUnit.id.in_(wanted))
            )
        ).scalars().all()
        if len(units) != len(wanted):
            raise OrgUnitNotFoundError()
        covered = await units_at_or_below(session, organization_id, {unit.path for unit in units})
        expanded_unit_ids = sorted({uid for ids in covered.values() for uid in ids}, key=str)
        now = datetime.now(timezone.utc)
        current_extra_members = select(UnitMembership.user_id).where(
            UnitMembership.unit_id.in_(expanded_unit_ids),
            UnitMembership.member_role == TEAM_MEMBER_ROLE,
            UnitMembership.valid_to.is_(None) | (UnitMembership.valid_to > now),
        )
        query = query.where(or_(User.home_unit_id.in_(expanded_unit_ids), User.id.in_(current_extra_members)))

    rows = (await session.execute(query.order_by(User.name, User.id).offset(offset).limit(limit + 1))).all()
    people = [PersonRef(id=row.id, name=row.name) for row in rows[:limit]]
    return StaffPeopleResponse(data=people, has_more=len(rows) > limit, expanded_unit_ids=expanded_unit_ids)


# The most ids one names lookup (or units lookup) answers.
NAMES_LIMIT = 200


async def org_units(session: AsyncSession, organization_id: uuid.UUID, unit_ids: list[uuid.UUID]) -> UnitsResponse:
    """These units of the organization, with their status; ids of other organizations (or unknown) are left out."""
    wanted = list(dict.fromkeys(unit_ids))[:NAMES_LIMIT]
    if not wanted:
        return UnitsResponse(data=[])
    rows = (
        await session.execute(
            select(OrgUnit).where(OrgUnit.organization_id == organization_id, OrgUnit.id.in_(wanted)).order_by(OrgUnit.name)
        )
    ).scalars().all()
    return UnitsResponse(
        data=[
            UnitRefInternal(id=u.id, code=u.code, name=u.name, unit_type=u.unit_type, status=u.status, path=u.path)
            for u in rows
        ]
    )


async def org_units_by_code(session: AsyncSession, organization_id: uuid.UUID, codes: list[str]) -> UnitsResponse:
    """Org units matching any of `codes` (any case, at most NAMES_LIMIT); unknown codes are left out."""
    wanted = list(dict.fromkeys(c.strip().lower() for c in codes if c.strip()))[:NAMES_LIMIT]
    if not wanted:
        return UnitsResponse(data=[])
    rows = (
        await session.execute(
            select(OrgUnit)
            .where(OrgUnit.organization_id == organization_id, func.lower(OrgUnit.code).in_(wanted))
            .order_by(OrgUnit.name)
        )
    ).scalars().all()
    return UnitsResponse(
        data=[
            UnitRefInternal(id=u.id, code=u.code, name=u.name, unit_type=u.unit_type, status=u.status, path=u.path)
            for u in rows
        ]
    )


async def people_names(session: AsyncSession, organization_id: uuid.UUID, user_ids: list[uuid.UUID]) -> PeopleResponse:
    """
    The names of these users of the organization, whatever their status: other services show
    who created, did or checked a record, and someone who has since left keeps their name there.
    Ids outside the organization (or unknown) are left out. Names only, nothing else about them.
    """
    wanted = list(dict.fromkeys(user_ids))[:NAMES_LIMIT]
    if not wanted:
        return PeopleResponse(data=[])
    query = select(User.id, User.name).where(User.organization_id == organization_id, User.id.in_(wanted))
    rows = (await session.execute(query.order_by(User.name, User.id))).all()
    return PeopleResponse(data=[PersonRef(id=row.id, name=row.name) for row in rows])


async def people_contacts(
    session: AsyncSession, organization_id: uuid.UUID, user_ids: list[uuid.UUID], admins: bool = False
) -> PeopleContactsResponse:
    """
    Name, email and phone of the organization's active users (at most NAMES_LIMIT) who are named in
    `user_ids` or, with `admins`, are the organization's admins: client admins and users holding
    the `admin` role. Any user type is answered. Ids outside the organization, unknown ones and
    people who are not active are left out, so nothing about another organization's users can be
    read this way.
    """
    wanted = list(dict.fromkeys(user_ids))[:NAMES_LIMIT]
    if not wanted and not admins:
        return PeopleContactsResponse(data=[])
    members = []
    if wanted:
        members.append(User.id.in_(wanted))
    sister_admins = None
    if admins:
        has_admin_role = (
            select(RoleAssignment.user_id)
            .join(Role, Role.id == RoleAssignment.role_id)
            .where(
                RoleAssignment.organization_id == organization_id,
                Role.code == ADMIN_ROLE_CODE,
                Role.is_system.is_(True),
                RoleAssignment.valid_to.is_(None) | (RoleAssignment.valid_to > datetime.now(timezone.utc).replace(tzinfo=None)),
            )
        )
        members += [User.user_type == "client_admin", User.id.in_(has_admin_role)]
        # A client admin of a sister company (same client) acts in every active organization of the client,
        # as identity's access check allows (rbac_service.resolve_user_grants): they are admins here too.
        target = select(Organization.client_id).where(Organization.id == organization_id, Organization.status == "active")
        sister_orgs = select(Organization.id).where(Organization.client_id == target.scalar_subquery())
        sister_admins = and_(User.user_type == "client_admin", User.organization_id.in_(sister_orgs))
    here = and_(User.organization_id == organization_id, or_(*members))
    query = select(User.id, User.name, User.email, User.phone, User.user_type).where(
        User.status == "active", or_(here, sister_admins) if sister_admins is not None else here
    )
    rows = (await session.execute(query.order_by(User.name, User.id).limit(NAMES_LIMIT))).all()
    return PeopleContactsResponse(
        data=[PersonContact(id=r.id, name=r.name, email=r.email, phone=r.phone, user_type=r.user_type) for r in rows]
    )


async def people_by_email(
    session: AsyncSession, organization_id: uuid.UUID, emails: list[str], permission: Optional[str] = None
) -> PeopleByEmailResponse:
    """
    The organization's active people with these emails (any case, at most NAMES_LIMIT), those
    holding `permission` when given. Emails nobody active has are simply left out.
    """
    wanted = list(dict.fromkeys(e.strip().lower() for e in emails if e.strip()))[:NAMES_LIMIT]
    if not wanted:
        return PeopleByEmailResponse(data=[])
    query = select(User.id, User.name, User.email).where(
        User.organization_id == organization_id, User.status == "active", func.lower(User.email).in_(wanted)
    )
    if permission is not None:
        query = query.where(holds(permission))
    rows = (await session.execute(query.order_by(User.name, User.id))).all()
    return PeopleByEmailResponse(data=[PersonByEmail(id=row.id, name=row.name, email=row.email.lower()) for row in rows])


def holds(permission: str) -> ColumnElement[bool]:
    """
    A condition on `User`: the user holds `permission` in any scope (the whole company, a unit,
    or only their own records), as identity's access checks read it: client admins hold every
    code; anyone else through a current grant whose unit still exists.
    """
    now = datetime.now(timezone.utc)
    granted = select(UserPermission.user_id).where(
        UserPermission.permission_code == permission,
        UserPermission.valid_to.is_(None) | (UserPermission.valid_to > now),
        UserPermission.scope_unit_id.is_(None) | UserPermission.scope_unit_id.in_(select(OrgUnit.id)),
    )
    return or_(User.user_type == "client_admin", User.id.in_(granted))


async def units_at_or_below(session: AsyncSession, organization_id: uuid.UUID, paths: set[str]) -> dict[str, list[uuid.UUID]]:
    """For each unit path, the ids of that unit and every unit below it, in one query."""
    if not paths:
        return {}
    rows = (
        await session.execute(
            select(OrgUnit.id, OrgUnit.path).where(
                OrgUnit.organization_id == organization_id,
                or_(*(OrgUnit.path.startswith(path) for path in paths)),
            )
        )
    ).all()
    return {path: [row.id for row in rows if row.path.startswith(path)] for path in paths}


async def units_belonged_to(session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID) -> list[uuid.UUID]:
    """
    Every unit `user_id` belongs to by `belongs_to`: their home unit and the teams they are a
    current extra member of, each with every unit above it (read from the unit's path).
    """
    # One query: the user is usually already loaded by sign-in, and both kinds of unit are read together.
    user = await session.get(User, user_id)
    home_unit_id = user.home_unit_id if user is not None else None
    now = datetime.now(timezone.utc)
    extra_teams = select(UnitMembership.unit_id).where(
        UnitMembership.user_id == user_id,
        UnitMembership.member_role == TEAM_MEMBER_ROLE,
        UnitMembership.valid_to.is_(None) | (UnitMembership.valid_to > now),
    )
    in_units = OrgUnit.id.in_(extra_teams) if home_unit_id is None else or_(OrgUnit.id == home_unit_id, OrgUnit.id.in_(extra_teams))
    paths = (
        await session.execute(select(OrgUnit.path).where(OrgUnit.organization_id == organization_id, in_units))
    ).scalars()
    # A path is the chain of unit ids from the top: /branch/department/team/.
    belonged = {uuid.UUID(part) for path in paths for part in path.strip("/").split("/") if part}
    return sorted(belonged, key=str)


async def unit_heads(session: AsyncSession, organization_id: uuid.UUID, unit_id: uuid.UUID) -> UnitHeadsResponse:
    """
    The unit and each unit above it (read from its path), nearest first, each with its head when
    that person is active: whom to tell about the unit's work, and whom to escalate to. A unit
    outside the organization is not found.
    """
    unit = await session.get(OrgUnit, unit_id)
    if unit is None or unit.organization_id != organization_id:
        raise OrgUnitNotFoundError()
    chain = [uuid.UUID(part) for part in reversed(unit.path.strip("/").split("/")) if part]
    rows = (
        await session.execute(
            select(OrgUnit.id, OrgUnit.name, OrgUnit.head_user_id, User.status)
            .outerjoin(User, User.id == OrgUnit.head_user_id)
            .where(OrgUnit.organization_id == organization_id, OrgUnit.id.in_(chain))
        )
    ).all()
    by_id = {row.id: row for row in rows}
    nearest_first = [by_id[link] for link in chain if link in by_id]
    return UnitHeadsResponse(
        data=[
            UnitHead(unit_id=row.id, name=row.name, head_user_id=row.head_user_id if row.status == "active" else None)
            for row in nearest_first
        ]
    )
