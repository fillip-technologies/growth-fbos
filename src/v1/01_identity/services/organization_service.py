from datetime import datetime, timedelta, timezone
import logging
import secrets
from typing import Optional
import uuid

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ClientNotFoundError,
    ClientOrganizationLimitReachedError,
    OrganizationNotFoundError,
    OrgCodeAlreadyExistsError,
    UserAlreadyExistsError,
    ValidationFailedError,
)
from models.auth import UserCredential
from models.calendar import Calendar
from models.client import Client
from models.org_unit import OrgUnit
from models.organization import Organization
from models.rbac import Permission, Role, RoleAssignment, RolePermission
from models.user import User
from models.user_permission import UserPermission
from schemas.common import PageInfo, PaginatedResponse
from schemas.organization import (
    OrganizationCreateRequest,
    OrganizationResponse,
    OrganizationUpdateRequest,
)
from services.event_publisher import event_publisher
from services.outbox_tasks import queue_org_initialization
from services.pagination import count_rows, page_offset
from services.permission_catalog import (
    ACCOUNTANT_ROLE_CODE, ACCOUNTANT_ROLE_NAME, ADMIN_ROLE_CODE, MEMBER_ROLE_CODE, accountant_permission_codes,
    member_permission_codes,
)

logger = logging.getLogger("identity.organization_service")

_INVITATION_TTL_HOURS = 72

# One pending event to publish once the surrounding transaction commits.
PendingEvent = tuple[str, dict]


class OrganizationService:
    def _build_response(self, org: Organization) -> OrganizationResponse:
        return OrganizationResponse(
            id=org.id,
            client_id=org.client_id,
            name=org.name,
            code=org.code,
            email=org.email,
            base_currency=org.base_currency,
            fiscal_year_start=org.fiscal_year_start,
            timezone=org.timezone,
            calendar_id=org.calendar_id,
            status=org.status,
            relationship=org.relationship,
            created_at=org.created_at.isoformat() if org.created_at else None,
        )

    async def bootstrap_org(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        admin_user_id: Optional[uuid.UUID] = None,
    ) -> None:
        """
        Give a freshly created organization a usable RBAC baseline.

        A new org has no roles, so without this its first admin would hold zero
        permissions and could not manage anything. Creates a system `admin` role
        (wired to the whole permission catalog), a `member` role (read-only) and an
        `accountant` role (finance, plus reading the sales side's money),
        then optionally grants `admin` to the org's first user.

        Only permission codes that already exist in the catalog are wired up, so
        this never violates the RolePermission -> Permission foreign key.
        """
        catalog_codes = list((await session.execute(select(Permission.code))).scalars().all())
        member_codes = member_permission_codes(catalog_codes)

        admin_role = Role(
            id=uuid.uuid4(),
            organization_id=organization_id,
            code=ADMIN_ROLE_CODE,
            name="System Administrator",
            is_system=True,
            version=1,
        )
        member_role = Role(
            id=uuid.uuid4(),
            organization_id=organization_id,
            code=MEMBER_ROLE_CODE,
            name="Standard Member",
            is_system=False,
            version=1,
        )
        # The catalog seed may have given this organization its accountant preset already.
        has_accountant = await session.scalar(
            select(Role.id).where(Role.organization_id == organization_id, Role.code == ACCOUNTANT_ROLE_CODE)
        )
        accountant_role = None if has_accountant else Role(
            id=uuid.uuid4(),
            organization_id=organization_id,
            code=ACCOUNTANT_ROLE_CODE,
            name=ACCOUNTANT_ROLE_NAME,
            is_system=False,
            version=1,
        )
        session.add_all([role for role in (admin_role, member_role, accountant_role) if role is not None])
        await session.flush()

        for code in catalog_codes:
            session.add(RolePermission(role_id=admin_role.id, permission_code=code))
        for code in member_codes:
            session.add(RolePermission(role_id=member_role.id, permission_code=code))
        if accountant_role is not None:
            for code in accountant_permission_codes(catalog_codes):
                session.add(RolePermission(role_id=accountant_role.id, permission_code=code))

        if admin_user_id is not None:
            # Access is user-based: the first admin receives the admin preset's
            # permissions directly; the assignment records which preset was applied.
            session.add(
                RoleAssignment(
                    id=uuid.uuid4(),
                    organization_id=organization_id,
                    user_id=admin_user_id,
                    role_id=admin_role.id,
                    granted_by_id=admin_user_id,
                    reason="First administrator of the organization",
                )
            )
            for code in catalog_codes:
                session.add(UserPermission(
                    id=uuid.uuid4(),
                    organization_id=organization_id,
                    user_id=admin_user_id,
                    permission_code=code,
                    source_role_id=admin_role.id,
                    self_only=False,
                ))
        await session.flush()

    async def _invite_first_admin(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        email: str,
        name: Optional[str],
        user_type: str,
    ) -> tuple[User, str]:
        """Create a pending (invited) admin user with an invitation token."""
        normalized_email = email.lower()
        existing = await session.execute(
            select(User).where(func.lower(User.email) == normalized_email)
        )
        if existing.scalar_one_or_none():
            raise UserAlreadyExistsError()

        now = datetime.now(timezone.utc)
        user = User(
            id=uuid.uuid4(),
            organization_id=organization_id,
            email=normalized_email,
            name=name or normalized_email,
            user_type=user_type,
            status="invited",
            version=1,
            created_at=now,
        )
        session.add(user)
        await session.flush()

        invitation_token = f"inv_{secrets.token_urlsafe(24)}"
        session.add(
            UserCredential(
                user_id=user.id,
                password_hash="",  # set when the invitation is accepted
                invitation_token=invitation_token,
                invitation_token_expires_at=now + timedelta(hours=_INVITATION_TTL_HOURS),
            )
        )
        await session.flush()
        return user, invitation_token

    async def provision_organization(
        self,
        session: AsyncSession,
        client_id: uuid.UUID,
        data: OrganizationCreateRequest,
        admin_user_type: str = "employee",
        actor_id: Optional[uuid.UUID] = None,
    ) -> tuple[Organization, list[PendingEvent]]:
        """
        Insert an organization, its RBAC baseline, and (optionally) its first admin
        within the caller's transaction. Does NOT commit — the caller owns the
        commit so a client + its first org can be created atomically. Returns the
        org plus the domain events to publish after commit.
        """
        client = await session.get(Client, client_id)
        if not client:
            raise ClientNotFoundError()

        # Quota check: ensure client has not exceeded max_organizations
        if client.max_organizations is not None:
            active_orgs_count = (
                await session.execute(
                    select(func.count())
                    .select_from(Organization)
                    .where(
                        Organization.client_id == client_id,
                        Organization.status != "deleted",
                    )
                )
            ).scalar_one()
            if active_orgs_count >= client.max_organizations:
                raise ClientOrganizationLimitReachedError(
                    limit=client.max_organizations, current=active_orgs_count
                )

        duplicate = await session.execute(
            select(Organization).where(func.lower(Organization.code) == data.code.lower())
        )
        if duplicate.scalar_one_or_none():
            raise OrgCodeAlreadyExistsError(data.code)

        org = Organization(
            id=uuid.uuid4(),
            client_id=client_id,
            name=data.name,
            code=data.code,
            email=data.email,
            base_currency=data.base_currency,
            fiscal_year_start=data.fiscal_year_start,
            timezone=data.timezone,
            status="active",
            relationship=data.relationship,
        )
        session.add(org)
        await session.flush()

        events: list[PendingEvent] = []

        admin_user_id: Optional[uuid.UUID] = None
        if data.admin_email:
            admin_user, invitation_token = await self._invite_first_admin(
                session=session,
                organization_id=org.id,
                email=data.admin_email,
                name=data.admin_name,
                user_type=admin_user_type,
            )
            admin_user_id = admin_user.id
            events.append((
                "identity.user.invited.v1",
                {
                    "user_id": str(admin_user.id),
                    "organization_id": str(org.id),
                    "email": admin_user.email,
                    "name": admin_user.name,
                    "organization_name": org.name,
                    "invitation_token": invitation_token,
                    "user_type": admin_user.user_type,
                    "actor_id": str(actor_id) if actor_id else None,
                },
            ))

        await self.bootstrap_org(session, org.id, admin_user_id=admin_user_id)
        queue_org_initialization(session, org.id)

        events.insert(0, (
            "identity.organization.created.v1",
            {
                "organization_id": str(org.id),
                "client_id": str(client_id),
                "code": org.code,
                "name": org.name,
                "actor_id": str(actor_id) if actor_id else None,
            },
        ))
        return org, events

    async def create_organization(
        self,
        session: AsyncSession,
        client_id: uuid.UUID,
        data: OrganizationCreateRequest,
        admin_user_type: str = "employee",
        actor_id: Optional[uuid.UUID] = None,
    ) -> OrganizationResponse:
        org, events = await self.provision_organization(
            session=session,
            client_id=client_id,
            data=data,
            admin_user_type=admin_user_type,
            actor_id=actor_id,
        )
        await session.commit()
        await session.refresh(org)

        for topic, payload in events:
            await event_publisher.publish(topic, payload)

        return self._build_response(org)

    async def list_organizations(
        self,
        session: AsyncSession,
        client_id: uuid.UUID,
        limit: int = 25,
        cursor: Optional[str] = None,
        page: Optional[int] = None,
    ) -> PaginatedResponse[OrganizationResponse]:
        query = (
            select(Organization)
            .where(Organization.client_id == client_id)
            .order_by(Organization.created_at.desc(), Organization.id.desc())
        )

        total = None
        offset = int(cursor) if cursor and cursor.isdigit() else 0
        if page is not None:
            total = await count_rows(session, query)
            offset = page_offset(page, limit)
        query = query.offset(offset).limit(limit + 1)

        result = await session.execute(query)
        orgs = list(result.scalars().all())

        has_more = len(orgs) > limit
        if has_more:
            orgs = orgs[:limit]
            next_cursor = str(offset + limit)
        else:
            next_cursor = None

        return PaginatedResponse(
            data=[self._build_response(o) for o in orgs],
            page=PageInfo(next_cursor=next_cursor, has_more=has_more, limit=limit, total=total, page=page),
        )

    async def _switch_calendar(self, session: AsyncSession, org: Organization, calendar_id: uuid.UUID) -> None:
        """
        Make `calendar_id` the organization's calendar. Units on no calendar or on the previous
        organization calendar follow it; units given a calendar of their own keep theirs.
        """
        calendar = await session.get(Calendar, calendar_id)
        if not calendar or calendar.organization_id != org.id:
            raise ValidationFailedError.for_field("calendar_id", "Pick one of this company's calendars")

        following_org_calendar = OrgUnit.calendar_id.is_(None)
        if org.calendar_id is not None:
            following_org_calendar = or_(following_org_calendar, OrgUnit.calendar_id == org.calendar_id)
        await session.execute(
            update(OrgUnit)
            .where(OrgUnit.organization_id == org.id, following_org_calendar)
            .values(calendar_id=calendar_id, version=OrgUnit.version + 1)
        )
        org.calendar_id = calendar_id

    async def get_organization(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        client_id: uuid.UUID,
    ) -> OrganizationResponse:
        org = await session.get(Organization, organization_id)
        if not org or org.client_id != client_id:
            raise OrganizationNotFoundError()
        return self._build_response(org)

    async def update_organization(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        client_id: uuid.UUID,
        data: OrganizationUpdateRequest,
    ) -> OrganizationResponse:
        org = await session.get(Organization, organization_id)
        if not org or org.client_id != client_id:
            raise OrganizationNotFoundError()

        if data.name is not None:
            org.name = data.name
        if data.email is not None:
            org.email = data.email
        if data.base_currency is not None:
            org.base_currency = data.base_currency
        if data.fiscal_year_start is not None:
            org.fiscal_year_start = data.fiscal_year_start
        if data.timezone is not None:
            org.timezone = data.timezone
        if data.status is not None:
            org.status = data.status
        if data.relationship is not None:
            org.relationship = data.relationship
        if data.calendar_id is not None and data.calendar_id != org.calendar_id:
            await self._switch_calendar(session, org, data.calendar_id)

        await session.commit()
        await session.refresh(org)

        await event_publisher.publish(
            "identity.organization.updated.v1",
            {"organization_id": str(org.id), "client_id": str(client_id)},
        )
        return self._build_response(org)


organization_service = OrganizationService()
