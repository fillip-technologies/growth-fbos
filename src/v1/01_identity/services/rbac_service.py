from datetime import datetime, timezone
import logging
from typing import Optional
import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from exceptions import (
    DuplicateCodeError,
    PermissionDeniedError,
    PreconditionFailedError,
    PreconditionRequiredError,
    RoleAssignmentNotFoundError,
    RoleIsSystemError,
    RoleManagedByPeopleError,
    RoleNotFoundError,
    SelfModificationError,
    UserNotFoundError,
    ValidationFailedError,
)
from models.rbac import PEOPLE_SOURCE, Permission, Role, RoleAssignment, RolePermission
from models.user import User
from models.user_permission import UserPermission
from schemas.common import PageInfo, PaginatedResponse
from schemas.rbac import (
    GrantItem,
    GrantsResponse,
    OrgUnitRef,
    OrganizationVerticalScopeCount,
    PermissionResponse,
    RoleAssignmentCreate,
    RoleAssignmentResponse,
    RoleCreate,
    RolePermissionsReplace,
    RoleRef,
    RoleResponse,
    UserRef,
    VerticalRef,
    VerticalScopedRoleAssignmentsReport,
)
from schemas.user import RolePresetInput
from services.access_control import Actor, Grant, load_grants
from services import access_audit
from services.event_publisher import event_publisher
from services.user_permission_service import user_permission_service

logger = logging.getLogger("identity.rbac_service")


class RbacService:
    async def _validated_permission_codes(self, session: AsyncSession, codes: list[str]) -> list[str]:
        """De-duplicated codes, all of which must exist in the catalog."""
        catalog = set((await session.execute(select(Permission.code))).scalars().all())
        unknown = [code for code in codes if code not in catalog]
        if unknown:
            raise ValidationFailedError([
                {"field": "permissions", "issue": f"Unknown permission '{code}'"} for code in unknown
            ])
        return list(dict.fromkeys(codes))

    @staticmethod
    def _assert_may_add_to_role(actor: Optional[Actor], codes: list[str]) -> None:
        """
        Roles People can assign may be handed out by whoever manages access, even beyond their own
        (see `user_permission_service.may_grant`). So a permission goes into a role only from
        someone who holds it company-wide; what is already in the role may stay.
        """
        if actor is None:
            return
        for code in codes:
            if not actor.can_grant(Grant(code, None, None, False)):
                raise PermissionDeniedError(
                    code, f"You can't add '{code}' to a role: you don't hold it company-wide yourself",
                )

    def _build_role_response(self, role: Role) -> RoleResponse:
        permissions = [rp.permission_code for rp in role.role_permissions] if role.role_permissions else []
        return RoleResponse(
            id=role.id,
            code=role.code,
            name=role.name,
            is_system=role.is_system,
            assignable_by_people=role.assignable_by_people,
            permissions=permissions,
            version=role.version,
        )

    def _build_role_assignment_response(self, assignment: RoleAssignment) -> RoleAssignmentResponse:
        user_ref = UserRef(
            id=assignment.user.id,
            name=assignment.user.name,
            avatar_url=None,
        )
        role_ref = RoleRef(
            id=assignment.role.id,
            code=assignment.role.code,
            name=assignment.role.name,
        )
        scope_unit_ref = (
            OrgUnitRef(id=assignment.scope_unit.id, name=assignment.scope_unit.name)
            if assignment.scope_unit
            else None
        )
        scope_vert_ref = (
            VerticalRef(id=assignment.scope_vertical.id, name=assignment.scope_vertical.name)
            if assignment.scope_vertical
            else None
        )
        granted_by_ref = (
            UserRef(id=assignment.granted_by.id, name=assignment.granted_by.name)
            if assignment.granted_by
            else None
        )

        return RoleAssignmentResponse(
            id=assignment.id,
            user=user_ref,
            role=role_ref,
            scope_unit=scope_unit_ref,
            scope_vertical=scope_vert_ref,
            self_only=assignment.self_only,
            valid_from=assignment.valid_from,
            valid_to=assignment.valid_to,
            granted_by=granted_by_ref,
            source=assignment.source,
        )

    async def list_roles(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        limit: int = 25,
        cursor: Optional[str] = None,
        sort: Optional[str] = None,
    ) -> PaginatedResponse[RoleResponse]:
        query = (
            select(Role)
            .options(selectinload(Role.role_permissions))
            # Every role belongs to one organization (the `admin` preset included); roles of
            # other organizations must never be listed.
            .where(Role.organization_id == organization_id)
        )

        if sort:
            sort_fields = [s.strip() for s in sort.split(",")]
            for field in sort_fields:
                if field.startswith("-"):
                    attr = field[1:]
                    if hasattr(Role, attr):
                        query = query.order_by(getattr(Role, attr).desc())
                else:
                    if hasattr(Role, field):
                        query = query.order_by(getattr(Role, field).asc())
        else:
            query = query.order_by(Role.is_system.desc(), Role.name.asc(), Role.id.asc())

        offset = 0
        if cursor and cursor.isdigit():
            offset = int(cursor)
        query = query.offset(offset).limit(limit + 1)

        result = await session.execute(query)
        roles = list(result.scalars().all())

        has_more = len(roles) > limit
        if has_more:
            roles = roles[:limit]
            next_cursor = str(offset + limit)
        else:
            next_cursor = None

        data = [self._build_role_response(r) for r in roles]
        return PaginatedResponse(
            data=data,
            page=PageInfo(next_cursor=next_cursor, has_more=has_more, limit=limit),
        )

    async def create_role(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        data: RoleCreate,
        actor: Optional[Actor] = None,
    ) -> RoleResponse:
        existing = await session.execute(
            select(Role).where(
                Role.organization_id == organization_id,
                func.lower(Role.code) == data.code.lower(),
            )
        )
        if existing.scalar_one_or_none():
            raise DuplicateCodeError(data.code)
        permission_codes = await self._validated_permission_codes(session, data.permissions)
        self._assert_may_add_to_role(actor, permission_codes)

        role = Role(
            id=uuid.uuid4(),
            organization_id=organization_id,
            code=data.code,
            name=data.name,
            is_system=False,
            version=1,
        )
        session.add(role)

        for perm_code in permission_codes:
            session.add(RolePermission(role_id=role.id, permission_code=perm_code))

        await session.commit()
        await session.refresh(role)

        # Reload permissions
        stmt = select(Role).options(selectinload(Role.role_permissions)).where(Role.id == role.id)
        role = (await session.execute(stmt)).scalar_one()

        await event_publisher.publish(
            "identity.role.created.v1",
            {
                "role_id": str(role.id),
                "organization_id": str(organization_id),
                "code": role.code,
                "name": role.name,
            },
        )

        return self._build_role_response(role)

    async def replace_role_permissions(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        role_id: uuid.UUID,
        data: RolePermissionsReplace,
        if_match: Optional[str] = None,
        actor: Optional[Actor] = None,
    ) -> RoleResponse:
        if if_match is None:
            raise PreconditionRequiredError()

        stmt = select(Role).options(selectinload(Role.role_permissions)).where(Role.id == role_id)
        result = await session.execute(stmt)
        role = result.scalar_one_or_none()
        if not role:
            raise RoleNotFoundError()

        if role.is_system:
            raise RoleIsSystemError()

        if role.organization_id != organization_id:
            raise RoleNotFoundError()

        clean_match = if_match.strip().removeprefix("W/").strip('"')
        if not clean_match.isdigit() or int(clean_match) != role.version:
            raise PreconditionFailedError(
                f"ETag mismatch. Current version is '{role.version}'"
            )
        permission_codes = await self._validated_permission_codes(session, data.permissions)
        old_codes = [rp.permission_code for rp in role.role_permissions]
        self._assert_may_add_to_role(actor, [code for code in permission_codes if code not in old_codes])

        # Delete existing permissions
        await session.execute(
            delete(RolePermission).where(RolePermission.role_id == role.id)
        )

        # Add new permissions. Roles are presets: users who already received this role
        # keep the permissions copied to them; the change applies to future grants.
        for perm_code in permission_codes:
            session.add(RolePermission(role_id=role.id, permission_code=perm_code))

        role.version += 1
        await session.commit()
        await session.refresh(role)

        # Reload permissions
        stmt = select(Role).options(selectinload(Role.role_permissions)).where(Role.id == role.id)
        role = (await session.execute(stmt)).scalar_one()

        await event_publisher.publish(
            "identity.role.updated.v1",
            {
                "role_id": str(role.id),
                "organization_id": str(organization_id),
                "version": role.version,
            },
        )

        access_audit.role_permissions_changed(
            actor, organization_id, role.id, f"{role.name} ({role.code})", old_codes,
            [rp.permission_code for rp in role.role_permissions],
        )
        return self._build_role_response(role)

    async def list_permissions(
        self,
        session: AsyncSession,
        service: Optional[str] = None,
        limit: int = 25,
        cursor: Optional[str] = None,
        sort: Optional[str] = None,
    ) -> PaginatedResponse[PermissionResponse]:
        query = select(Permission)

        if service:
            query = query.where(Permission.service == service)

        if sort:
            sort_fields = [s.strip() for s in sort.split(",")]
            for field in sort_fields:
                if field.startswith("-"):
                    attr = field[1:]
                    if hasattr(Permission, attr):
                        query = query.order_by(getattr(Permission, attr).desc())
                else:
                    if hasattr(Permission, field):
                        query = query.order_by(getattr(Permission, field).asc())
        else:
            query = query.order_by(Permission.service.asc(), Permission.code.asc())

        offset = 0
        if cursor and cursor.isdigit():
            offset = int(cursor)
        query = query.offset(offset).limit(limit + 1)

        result = await session.execute(query)
        perms = list(result.scalars().all())

        has_more = len(perms) > limit
        if has_more:
            perms = perms[:limit]
            next_cursor = str(offset + limit)
        else:
            next_cursor = None

        data = [
            PermissionResponse(
                code=p.code,
                service=p.service,
                description=p.description,
            )
            for p in perms
        ]
        return PaginatedResponse(
            data=data,
            page=PageInfo(next_cursor=next_cursor, has_more=has_more, limit=limit),
        )

    async def list_role_assignments(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        scope_unit_id: Optional[uuid.UUID] = None,
        active: Optional[bool] = None,
        limit: int = 25,
        cursor: Optional[str] = None,
        sort: Optional[str] = None,
    ) -> PaginatedResponse[RoleAssignmentResponse]:
        query = (
            select(RoleAssignment)
            .options(
                selectinload(RoleAssignment.user),
                selectinload(RoleAssignment.role),
                selectinload(RoleAssignment.scope_unit),
                selectinload(RoleAssignment.scope_vertical),
                selectinload(RoleAssignment.granted_by),
            )
            .where(RoleAssignment.organization_id == organization_id)
        )

        if user_id:
            query = query.where(RoleAssignment.user_id == user_id)

        if scope_unit_id:
            query = query.where(RoleAssignment.scope_unit_id == scope_unit_id)

        if active is True:
            now = datetime.now(timezone.utc)
            query = query.where(
                (RoleAssignment.valid_to.is_(None)) | (RoleAssignment.valid_to > now)
            )

        if sort:
            sort_fields = [s.strip() for s in sort.split(",")]
            for field in sort_fields:
                if field.startswith("-"):
                    attr = field[1:]
                    if hasattr(RoleAssignment, attr):
                        query = query.order_by(getattr(RoleAssignment, attr).desc())
                else:
                    if hasattr(RoleAssignment, field):
                        query = query.order_by(getattr(RoleAssignment, field).asc())
        else:
            query = query.order_by(RoleAssignment.valid_from.desc(), RoleAssignment.id.desc())

        offset = 0
        if cursor and cursor.isdigit():
            offset = int(cursor)
        query = query.offset(offset).limit(limit + 1)

        result = await session.execute(query)
        assignments = list(result.scalars().all())

        has_more = len(assignments) > limit
        if has_more:
            assignments = assignments[:limit]
            next_cursor = str(offset + limit)
        else:
            next_cursor = None

        data = [self._build_role_assignment_response(a) for a in assignments]
        return PaginatedResponse(
            data=data,
            page=PageInfo(next_cursor=next_cursor, has_more=has_more, limit=limit),
        )

    async def create_role_assignment(
        self,
        session: AsyncSession,
        actor: Actor,
        data: RoleAssignmentCreate,
    ) -> RoleAssignmentResponse:
        """
        Apply a role preset to a user: the role's permissions are copied onto the user in
        the given scope (access is user-based; the assignment is the record of it).
        """
        organization_id = actor.organization_id
        user = await session.get(User, data.user_id)
        if not user or user.organization_id != organization_id:
            raise UserNotFoundError()
        if user.id == actor.user_id:
            raise SelfModificationError("change the permissions of")
        if user.status == "deactivated":
            raise ValidationFailedError.for_field("user_id", "The user is deactivated")

        if data.scope_vertical_id is not None:
            raise ValidationFailedError.for_field(
                "scope_vertical_id",
                "Role assignments can no longer be scoped by business line (vertical); use an org unit or company-wide scope.",
            )

        grants, presets = await user_permission_service.resolve(
            session,
            organization_id,
            permissions=[],
            presets=[RolePresetInput(
                role_id=data.role_id,
                scope_unit_id=data.scope_unit_id,
                self_only=data.self_only,
                valid_to=data.valid_to,
            )],
        )
        user_permission_service.assert_can_grant(actor, grants)
        user_permission_service.assert_extra_access_ends(user, grants, presets)
        already = (
            await session.execute(
                select(RoleAssignment.id).where(
                    RoleAssignment.user_id == user.id,
                    RoleAssignment.role_id == data.role_id,
                    RoleAssignment.scope_unit_id.is_(None)
                    if data.scope_unit_id is None
                    else RoleAssignment.scope_unit_id == data.scope_unit_id,
                )
            )
        ).scalars().first()
        if already:
            raise ValidationFailedError.for_field("role_id", "This role is already applied to the user in this scope")

        held = {
            (row.permission_code, row.scope_unit_id)
            for row in (
                await session.execute(select(UserPermission).where(UserPermission.user_id == user.id))
            ).unique().scalars()
        }
        new_grants = [grant for grant in grants if grant.key not in held]
        user_permission_service.add_to_user(session, actor.user_id, user, new_grants, presets, data.reason)
        await session.flush()

        assignment_id = (
            await session.execute(
                select(RoleAssignment.id)
                .where(RoleAssignment.user_id == user.id, RoleAssignment.role_id == data.role_id)
                .order_by(RoleAssignment.valid_from.desc())
            )
        ).scalars().first()
        await session.commit()

        stmt = (
            select(RoleAssignment)
            .options(
                selectinload(RoleAssignment.user),
                selectinload(RoleAssignment.role),
                selectinload(RoleAssignment.scope_unit),
                selectinload(RoleAssignment.scope_vertical),
                selectinload(RoleAssignment.granted_by),
            )
            .where(RoleAssignment.id == assignment_id)
        )
        assignment = (await session.execute(stmt)).unique().scalar_one()

        await event_publisher.publish(
            "identity.role.assigned.v1",
            {
                "assignment_id": str(assignment.id),
                "user_id": str(assignment.user_id),
                "role_id": str(assignment.role_id),
                "scope_unit_id": str(assignment.scope_unit_id) if assignment.scope_unit_id else None,
                "granted_permissions": sorted(g.code for g in new_grants),
                "actor_id": str(actor.user_id),
            },
        )
        access_audit.role_granted(
            actor, assignment.user_id, assignment.role.code, assignment.scope_unit_id, [g.code for g in new_grants]
        )
        return self._build_role_assignment_response(assignment)

    async def plan_revocation(
        self, session: AsyncSession, assignment: RoleAssignment
    ) -> tuple[list[UserPermission], list[UserPermission], dict[str, uuid.UUID]]:
        """What removing a preset takes with it: the permissions it granted, which of them go, and which stay under another preset."""
        granted_rows = (
            await session.execute(
                select(UserPermission).where(
                    UserPermission.user_id == assignment.user_id,
                    UserPermission.source_role_id == assignment.role_id,
                    UserPermission.scope_unit_id.is_(None)
                    if assignment.scope_unit_id is None
                    else UserPermission.scope_unit_id == assignment.scope_unit_id,
                )
            )
        ).unique().scalars().all()
        # A permission another of the user's presets in this scope also grants stays, credited
        # to that role; only what nothing else covers is removed.
        others = (
            await session.execute(
                select(RoleAssignment).where(
                    RoleAssignment.user_id == assignment.user_id,
                    RoleAssignment.id != assignment.id,
                    RoleAssignment.scope_unit_id.is_(None)
                    if assignment.scope_unit_id is None
                    else RoleAssignment.scope_unit_id == assignment.scope_unit_id,
                )
            )
        ).unique().scalars().all()
        still_granted_by: dict[str, uuid.UUID] = {}
        for other in others:
            for rp in other.role.role_permissions if other.role else []:
                still_granted_by.setdefault(rp.permission_code, other.role_id)

        revoked_rows = [row for row in granted_rows if row.permission_code not in still_granted_by]
        return granted_rows, revoked_rows, still_granted_by

    async def apply_revocation(
        self,
        session: AsyncSession,
        assignment: RoleAssignment,
        granted_rows: list[UserPermission],
        revoked_rows: list[UserPermission],
        still_granted_by: dict[str, uuid.UUID],
    ) -> list[str]:
        """Delete the preset and what only it granted. Returns the removed codes; the caller commits."""
        for row in granted_rows:
            if row.permission_code in still_granted_by:
                row.source_role_id = still_granted_by[row.permission_code]
            else:
                await session.delete(row)
        await session.delete(assignment)
        return sorted(row.permission_code for row in revoked_rows)

    async def revoke_role_assignment(
        self,
        session: AsyncSession,
        actor: Actor,
        assignment_id: uuid.UUID,
        reason: str,
    ) -> None:
        """Remove a preset and the permissions it gave the user in that scope."""
        assignment = await session.get(RoleAssignment, assignment_id)
        if not assignment or assignment.organization_id != actor.organization_id:
            raise RoleAssignmentNotFoundError()
        if assignment.user_id == actor.user_id:
            raise SelfModificationError("change the permissions of")
        if assignment.source == PEOPLE_SOURCE:
            raise RoleManagedByPeopleError()

        granted_rows, revoked_rows, still_granted_by = await self.plan_revocation(session, assignment)
        for row in revoked_rows:
            grant = Grant(
                row.permission_code, row.scope_unit_id,
                row.scope_unit.path if row.scope_unit else None, row.self_only,
            )
            if not user_permission_service.may_grant(actor, grant, assignment.role.assignable_by_people):
                raise PermissionDeniedError(
                    row.permission_code,
                    f"You can't remove '{row.permission_code}': it is broader than the access you hold",
                )

        user_id, role_id, role_code = assignment.user_id, assignment.role_id, assignment.role.code
        revoked_codes = await self.apply_revocation(session, assignment, granted_rows, revoked_rows, still_granted_by)
        await session.commit()

        await event_publisher.publish(
            "identity.role.revoked.v1",
            {
                "assignment_id": str(assignment_id),
                "user_id": str(user_id),
                "role_id": str(role_id),
                "revoked_permissions": revoked_codes,
                "reason": reason,
                "actor_id": str(actor.user_id),
            },
        )
        access_audit.role_revoked(actor, user_id, role_code, revoked_codes, reason)

    async def list_permission_codes(self, session: AsyncSession) -> list[str]:
        """Every code in the permission catalog — what a client admin holds."""
        return list((await session.execute(select(Permission.code).order_by(Permission.code))).scalars().all())

    async def get_effective_grants(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        organization_id: Optional[uuid.UUID] = None,
        with_units: bool = False,
    ) -> GrantsResponse:
        """
        The user's own permissions (user-based access); client admins hold the full catalog across
        their client's organizations. When `organization_id` is supplied, users outside that org
        (or client_admins of another client) fail closed with empty grants.
        """
        from models.organization import Organization
        from services.unit_members import units_at_or_below, units_belonged_to

        user = await session.get(User, user_id)
        if not user:
            raise UserNotFoundError()

        now = datetime.now(timezone.utc)
        target_org_id = organization_id or user.organization_id
        is_superuser = False
        grants: list[GrantItem] = []

        if user.status == "active":
            if user.user_type == "client_admin":
                org_allowed = organization_id is None or organization_id == user.organization_id
                if not org_allowed and organization_id is not None:
                    home_org = await session.get(Organization, user.organization_id)
                    target_org = await session.get(Organization, organization_id)
                    org_allowed = (
                        home_org is not None
                        and target_org is not None
                        and target_org.client_id == home_org.client_id
                        and target_org.status == "active"
                    )
                if org_allowed:
                    is_superuser = True
                    grants = [
                        GrantItem(permission=code, scope_path=None, vertical_id=None, self_only=False)
                        for code in await self.list_permission_codes(session)
                    ]
            elif organization_id is None or user.organization_id == organization_id:
                grants = [
                    GrantItem(permission=g.permission, scope_path=g.scope_path, vertical_id=None, self_only=g.self_only)
                    for g in await load_grants(session, user.id)
                ]

        own_records_only: list[str] = []
        if not is_superuser and grants:
            grants_by_code: dict[str, list[GrantItem]] = {}
            for g in grants:
                grants_by_code.setdefault(g.permission, []).append(g)
            own_records_only = sorted(
                code for code, code_grants in grants_by_code.items() if all(g.self_only for g in code_grants)
            )

        unit_scopes: Optional[dict[str, list[uuid.UUID]]] = None
        member_unit_ids: Optional[list[uuid.UUID]] = None
        if with_units:
            if is_superuser or not grants:
                unit_scopes = {}
                member_unit_ids = []
            else:
                paths_by_code: dict[str, set[str]] = {}
                by_code: dict[str, list[GrantItem]] = {}
                for g in grants:
                    by_code.setdefault(g.permission, []).append(g)
                for code, code_grants in by_code.items():
                    if any(g.scope_path is None and not g.self_only for g in code_grants):
                        continue
                    paths = {g.scope_path for g in code_grants if g.scope_path is not None and not g.self_only}
                    if paths:
                        paths_by_code[code] = paths
                covered = (
                    await units_at_or_below(session, target_org_id, set().union(*paths_by_code.values()))
                    if paths_by_code
                    else {}
                )
                unit_scopes = {
                    code: sorted({unit_id for path in paths for unit_id in covered.get(path, ())}, key=str)
                    for code, paths in sorted(paths_by_code.items())
                }
                member_unit_ids = await units_belonged_to(session, target_org_id, user.id)

        return GrantsResponse(
            user_id=user.id,
            organization_id=target_org_id,
            user_type=user.user_type,
            name=user.name,
            is_superuser=is_superuser,
            grants=grants,
            own_records_only=own_records_only,
            unit_scopes=unit_scopes,
            member_unit_ids=member_unit_ids,
            computed_at=now,
            ttl_seconds=300,
        )

    async def count_vertical_scoped_assignments(
        self,
        session: AsyncSession,
        organization_id: Optional[uuid.UUID] = None,
    ) -> VerticalScopedRoleAssignmentsReport:
        """Report how many legacy vertical-scoped role assignments still exist (C1.2)."""
        query = (
            select(RoleAssignment.organization_id, func.count(RoleAssignment.id))
            .where(RoleAssignment.scope_vertical_id.is_not(None))
            .group_by(RoleAssignment.organization_id)
            .order_by(RoleAssignment.organization_id)
        )
        if organization_id is not None:
            query = query.where(RoleAssignment.organization_id == organization_id)
        rows = (await session.execute(query)).all()
        by_org = [OrganizationVerticalScopeCount(organization_id=org_id, count=count) for org_id, count in rows]
        return VerticalScopedRoleAssignmentsReport(total=sum(item.count for item in by_org), by_organization=by_org)


rbac_service = RbacService()
