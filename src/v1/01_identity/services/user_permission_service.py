"""
Granting and revoking permissions on individual users (user-based access control).

Role presets expand into plain per-user permissions here; nothing downstream ever
reads roles to make an access decision.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from exceptions import ExtraAccessNeedsEndDateError, PermissionDeniedError, ValidationFailedError
from models.org_unit import OrgUnit
from models.rbac import PEOPLE_SOURCE, Permission, Role, RoleAssignment
from models.user import User
from models.user_permission import UserPermission
from schemas.user import (
    HomeUnitRef,
    ManagerRef,
    PermissionGrantInput,
    RolePresetInput,
    UserPermissionResponse,
    UserPermissionsResponse,
)
from services.access_control import Actor, Grant

logger = logging.getLogger("identity.user_permission_service")

# Whoever manages people's access may hand out a role preset People can assign (every role but
# System Administrator) even where the role holds more than they do themselves.
PERM_ACCESS_MANAGE = "identity.user_permission.manage"


@dataclass
class ResolvedGrant:
    """A validated permission ready to be stored on a user."""

    code: str
    scope_unit_id: Optional[uuid.UUID]
    scope_path: Optional[str]
    self_only: bool
    valid_to: Optional[datetime]
    source_role_id: Optional[uuid.UUID] = None
    # Comes from a role preset People can assign (see `may_grant`).
    from_assignable_role: bool = False

    @property
    def key(self) -> tuple[str, Optional[uuid.UUID]]:
        return self.code, self.scope_unit_id

    def as_grant(self) -> Grant:
        return Grant(self.code, self.scope_unit_id, self.scope_path, self.self_only)


@dataclass
class ResolvedPreset:
    role: Role
    scope_unit_id: Optional[uuid.UUID]
    scope_path: Optional[str]
    self_only: bool
    valid_to: Optional[datetime]


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _merge(existing: ResolvedGrant, incoming: ResolvedGrant) -> ResolvedGrant:
    """Two grants of the same permission in the same scope collapse into the broader one."""
    valid_to = None
    if existing.valid_to is not None and incoming.valid_to is not None:
        valid_to = max(_as_utc(existing.valid_to), _as_utc(incoming.valid_to))
    return ResolvedGrant(
        code=existing.code,
        scope_unit_id=existing.scope_unit_id,
        scope_path=existing.scope_path,
        self_only=existing.self_only and incoming.self_only,
        valid_to=valid_to,
        source_role_id=existing.source_role_id or incoming.source_role_id,
        from_assignable_role=_merged_from_assignable_role(existing, incoming),
    )


def _merged_from_assignable_role(existing: ResolvedGrant, incoming: ResolvedGrant) -> bool:
    # The merged grant is as broad as the broader of the two, so it only counts as coming from an
    # assignable role when that broader one does: a direct grant must not ride on a preset's.
    if existing.self_only == incoming.self_only:
        return existing.from_assignable_role or incoming.from_assignable_role
    broader = incoming if existing.self_only else existing
    return broader.from_assignable_role


def _same_preset(assignment: RoleAssignment, preset: ResolvedPreset) -> bool:
    return (
        assignment.role_id == preset.role.id
        and assignment.scope_unit_id == preset.scope_unit_id
        and assignment.self_only == preset.self_only
        and _as_utc(assignment.valid_to) == _as_utc(preset.valid_to)
    )


class UserPermissionService:
    async def _scope_paths(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        unit_ids: set[uuid.UUID],
    ) -> dict[uuid.UUID, str]:
        if not unit_ids:
            return {}
        units = (
            await session.execute(
                select(OrgUnit).where(
                    OrgUnit.id.in_(unit_ids),
                    OrgUnit.organization_id == organization_id,
                    OrgUnit.status == "active",
                )
            )
        ).unique().scalars().all()
        return {unit.id: unit.path for unit in units}

    async def resolve(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        permissions: list[PermissionGrantInput],
        presets: list[RolePresetInput],
    ) -> tuple[list[ResolvedGrant], list[ResolvedPreset]]:
        """
        Validate direct permissions and role presets against this organization and expand
        them into one de-duplicated list of grants. Every problem is reported at once.
        """
        errors: list[dict[str, str]] = []
        now = datetime.now(timezone.utc)

        unit_ids = {p.scope_unit_id for p in permissions if p.scope_unit_id}
        unit_ids |= {p.scope_unit_id for p in presets if p.scope_unit_id}
        scope_paths = await self._scope_paths(session, organization_id, unit_ids)
        catalog = set((await session.execute(select(Permission.code))).scalars().all())
        source_roles = await self._source_roles(session, organization_id, permissions)

        resolved: dict[tuple[str, Optional[uuid.UUID]], ResolvedGrant] = {}

        def add(grant: ResolvedGrant) -> None:
            existing = resolved.get(grant.key)
            resolved[grant.key] = _merge(existing, grant) if existing else grant

        def check_scope_and_expiry(field: str, unit_id: Optional[uuid.UUID], valid_to: Optional[datetime]) -> bool:
            ok = True
            if unit_id is not None and unit_id not in scope_paths:
                errors.append({"field": f"{field}.scope_unit_id", "issue": "Unknown or inactive branch, department or team"})
                ok = False
            if valid_to is not None and _as_utc(valid_to) <= now:
                errors.append({"field": f"{field}.valid_to", "issue": "Must be in the future"})
                ok = False
            return ok

        for index, item in enumerate(permissions):
            field = f"permissions[{index}]"
            scope_ok = check_scope_and_expiry(field, item.scope_unit_id, item.valid_to)
            if item.code not in catalog:
                errors.append({"field": f"{field}.code", "issue": f"Unknown permission '{item.code}'"})
                continue
            if scope_ok:
                source_role = self._source_role(source_roles, item)
                add(ResolvedGrant(
                    code=item.code,
                    scope_unit_id=item.scope_unit_id,
                    scope_path=scope_paths.get(item.scope_unit_id) if item.scope_unit_id else None,
                    self_only=item.self_only,
                    valid_to=item.valid_to,
                    source_role_id=source_role.id if source_role else None,
                    from_assignable_role=bool(source_role and source_role.assignable_by_people),
                ))

        resolved_presets: list[ResolvedPreset] = []
        covering: dict[tuple[str, Optional[uuid.UUID]], list[uuid.UUID]] = {}
        for index, item in enumerate(presets):
            field = f"role_assignments[{index}]"
            scope_ok = check_scope_and_expiry(field, item.scope_unit_id, item.valid_to)
            role = await self._find_role(session, organization_id, item)
            if role is None:
                errors.append({"field": f"{field}.role_id", "issue": "Unknown role"})
                continue
            if not scope_ok:
                continue
            same = next(
                (p for p in resolved_presets if p.role.id == role.id and p.scope_unit_id == item.scope_unit_id), None
            )
            if same:
                # The same role twice in one scope is one preset, at the broader level.
                same.self_only = same.self_only and item.self_only
                same.valid_to = None if same.valid_to is None or item.valid_to is None else max(
                    _as_utc(same.valid_to), _as_utc(item.valid_to)
                )
            else:
                resolved_presets.append(ResolvedPreset(
                    role, item.scope_unit_id, scope_paths.get(item.scope_unit_id) if item.scope_unit_id else None,
                    item.self_only, item.valid_to,
                ))
            for role_permission in role.role_permissions:
                covering.setdefault((role_permission.permission_code, item.scope_unit_id), []).append(role.id)
                add(ResolvedGrant(
                    code=role_permission.permission_code,
                    scope_unit_id=item.scope_unit_id,
                    scope_path=scope_paths.get(item.scope_unit_id) if item.scope_unit_id else None,
                    self_only=item.self_only,
                    valid_to=item.valid_to,
                    source_role_id=role.id,
                    from_assignable_role=role.assignable_by_people,
                ))

        if errors:
            raise ValidationFailedError(errors)
        # A permission one of the presets grants is credited to one of those roles, never to
        # a role that isn't applied here.
        for key, grant in resolved.items():
            roles_here = covering.get(key)
            if roles_here and grant.source_role_id not in roles_here:
                grant.source_role_id = roles_here[0]
        return list(resolved.values()), resolved_presets

    async def _source_roles(
        self, session: AsyncSession, organization_id: uuid.UUID, permissions: list[PermissionGrantInput]
    ) -> dict[str, Role]:
        """This organization's roles named as the source of a permission, by lowercased code."""
        codes = {p.source_role_code.lower() for p in permissions if p.source_role_code}
        if not codes:
            return {}
        roles = (
            await session.execute(
                select(Role).where(Role.organization_id == organization_id, func.lower(Role.code).in_(codes))
            )
        ).unique().scalars().all()
        return {role.code.lower(): role for role in roles}

    @staticmethod
    def _source_role(source_roles: dict[str, Role], item: PermissionGrantInput) -> Optional[Role]:
        # Only a tag: roles change after they are applied, so a stale one is dropped, never refused.
        if not item.source_role_code:
            return None
        role = source_roles.get(item.source_role_code.lower())
        if role is None or item.code not in {rp.permission_code for rp in role.role_permissions}:
            return None
        return role

    async def _find_role(
        self, session: AsyncSession, organization_id: uuid.UUID, preset: RolePresetInput
    ) -> Optional[Role]:
        # Roles are per organization (including the `admin` preset); another org's role
        # must never be applied here.
        query = select(Role).where(Role.organization_id == organization_id)
        if preset.role_id is not None:
            query = query.where(Role.id == preset.role_id)
        else:
            query = query.where(func.lower(Role.code) == preset.role_code.lower())
        return (await session.execute(query)).unique().scalar_one_or_none()

    @staticmethod
    def may_grant(actor: Actor, grant: Grant, from_assignable_role: bool = False) -> bool:
        """
        No escalation: an actor hands out (or takes away) only access they hold at least as broadly.
        The one exception: access that comes from a role People can assign, for an actor who manages
        people's access at least that broadly, so HR can give anyone a standard role.
        """
        if actor.can_grant(grant):
            return True
        if not from_assignable_role:
            return False
        return actor.can_grant(Grant(PERM_ACCESS_MANAGE, grant.scope_unit_id, grant.scope_path, False))

    async def assignable_role_ids(self, session: AsyncSession, organization_id: uuid.UUID) -> set[uuid.UUID]:
        """This organization's roles People can assign: the source roles `may_grant` lets through."""
        return set((await session.execute(
            select(Role.id).where(Role.organization_id == organization_id, Role.assignable_by_people.is_(True))
        )).scalars().all())

    def assert_can_grant(self, actor: Actor, grants: list[ResolvedGrant]) -> None:
        """No escalation, except for role presets People can assign (see `may_grant`)."""
        for grant in grants:
            if not self.may_grant(actor, grant.as_grant(), grant.from_assignable_role):
                raise PermissionDeniedError(
                    grant.code,
                    f"You can't grant '{grant.code}' beyond the access you hold yourself",
                )

    def add_to_user(
        self,
        session: AsyncSession,
        granted_by_id: Optional[uuid.UUID],
        user: User,
        grants: list[ResolvedGrant],
        presets: list[ResolvedPreset],
        reason: str,
        source: Optional[str] = None,
        source_ref: Optional[str] = None,
    ) -> None:
        """`granted_by_id` is empty when a service, not a person, grants it. `source` tags the presets it records."""
        now = datetime.now(timezone.utc)
        for grant in grants:
            session.add(UserPermission(
                id=uuid.uuid4(),
                organization_id=user.organization_id,
                user_id=user.id,
                permission_code=grant.code,
                scope_unit_id=grant.scope_unit_id,
                self_only=grant.self_only,
                source_role_id=grant.source_role_id,
                granted_by_id=granted_by_id,
                granted_at=now,
                valid_to=grant.valid_to,
            ))
        # Presets are also recorded as role assignments, so the UI can show which
        # presets a user was given and `GET /users?role_code=` keeps working.
        for preset in presets:
            session.add(RoleAssignment(
                id=uuid.uuid4(),
                organization_id=user.organization_id,
                user_id=user.id,
                role_id=preset.role.id,
                scope_unit_id=preset.scope_unit_id,
                scope_path=preset.scope_path,
                self_only=preset.self_only,
                valid_from=now,
                valid_to=preset.valid_to,
                granted_by_id=granted_by_id,
                reason=reason,
                source=source,
                source_ref=source_ref,
            ))

    def assert_extra_access_ends(
        self, user: User, grants: list[ResolvedGrant], presets: list[ResolvedPreset], now: Optional[datetime] = None
    ) -> None:
        """
        Someone whose roles come from their job in People gets roles there, through an approved role change.
        Access given to them by hand is extra access: each grant or preset added or changed needs an end date,
        no later than `extra_access_max_days` from now. Taking access away is always allowed.
        """
        if user.people_managed_at is None:
            return
        now = now or datetime.now(timezone.utc)
        latest = now + timedelta(days=settings.extra_access_max_days)
        errors = [
            {"field": f"{kind}.{code}.valid_to", "issue": "Extra access needs an end date"
             if valid_to is None else f"Must end within {settings.extra_access_max_days} days"}
            for kind, code, valid_to in [("permissions", g.code, g.valid_to) for g in grants]
            + [("role_assignments", p.role.code, p.valid_to) for p in presets]
            if valid_to is None or _as_utc(valid_to) > latest
        ]
        if errors:
            raise ExtraAccessNeedsEndDateError(settings.extra_access_max_days, errors)

    async def replace_for_user(
        self,
        session: AsyncSession,
        actor: Actor,
        user: User,
        grants: list[ResolvedGrant],
        presets: list[ResolvedPreset],
        reason: str,
        replace_presets: bool = False,
    ) -> tuple[list[str], list[str]]:
        """
        Make `grants` the user's complete permission set. Every row that is added,
        removed or changed must be within what the actor could grant, so a scoped admin
        can't strip (or hand out) access beyond their own. Returns (added, removed) codes.
        """
        current_rows = (
            await session.execute(select(UserPermission).where(UserPermission.user_id == user.id))
        ).unique().scalars().all()
        current = {(row.permission_code, row.scope_unit_id): row for row in current_rows}
        wanted = {grant.key: grant for grant in grants}

        removed_rows = [row for key, row in current.items() if key not in wanted]
        added = [grant for key, grant in wanted.items() if key not in current]
        changed = [
            grant for key, grant in wanted.items()
            if key in current and (
                current[key].self_only != grant.self_only
                or _as_utc(current[key].valid_to) != _as_utc(grant.valid_to)
            )
        ]

        def row_as_grant(row: UserPermission) -> Grant:
            return Grant(
                row.permission_code, row.scope_unit_id,
                row.scope_unit.path if row.scope_unit else None, row.self_only,
            )

        self.assert_can_grant(actor, added + changed)
        self.assert_extra_access_ends(user, added + changed, [])
        assignable = await self.assignable_role_ids(session, user.organization_id)
        for row in removed_rows + [current[g.key] for g in changed]:
            if not self.may_grant(actor, row_as_grant(row), row.source_role_id in assignable):
                raise PermissionDeniedError(
                    row.permission_code,
                    f"You can't remove '{row.permission_code}': it is broader than the access you hold",
                )

        for row in removed_rows:
            await session.delete(row)
        for grant in changed:
            row = current[grant.key]
            row.self_only = grant.self_only
            row.valid_to = grant.valid_to
            row.granted_by_id = actor.user_id
            row.granted_at = datetime.now(timezone.utc)
        # Which role a kept permission is credited to can move (e.g. to the role that stays
        # when another one granting it is removed); that changes no access.
        for key, grant in wanted.items():
            if key in current and current[key].source_role_id != grant.source_role_id:
                current[key].source_role_id = grant.source_role_id

        # With `replace_presets` the request's presets are the complete set: records that
        # match one are kept as they are, the others removed, so a preset can be removed (or
        # moved to another scope) even while another role still covers its permissions.
        # Otherwise a record stays only while the user still holds all of that role's
        # permissions in its scope, so it never misreports where access came from.
        existing_presets = (
            await session.execute(select(RoleAssignment).where(RoleAssignment.user_id == user.id))
        ).unique().scalars().all()
        new_presets = list(presets)
        for assignment in existing_presets:
            if assignment.source == PEOPLE_SOURCE:
                # It comes from the person's post in People and is changed only there; the editor sends it back, so it is not added twice.
                match = next((p for p in new_presets if _same_preset(assignment, p)), None)
                if match:
                    new_presets.remove(match)
                continue
            if replace_presets:
                match = next((p for p in new_presets if _same_preset(assignment, p)), None)
                if match:
                    new_presets.remove(match)
                    continue
                await session.delete(assignment)
                continue
            role_codes = {rp.permission_code for rp in assignment.role.role_permissions} if assignment.role else set()
            if not role_codes or any((code, assignment.scope_unit_id) not in wanted for code in role_codes):
                await session.delete(assignment)
        self.assert_extra_access_ends(user, [], new_presets)
        await session.flush()
        self.add_to_user(session, actor.user_id, user, added, new_presets, reason)
        return sorted({g.code for g in added + changed}), sorted({r.permission_code for r in removed_rows})

    async def list_for_user(self, session: AsyncSession, user: User) -> UserPermissionsResponse:
        rows = (
            await session.execute(
                select(UserPermission)
                .where(UserPermission.user_id == user.id)
                .order_by(UserPermission.permission_code, UserPermission.granted_at)
            )
        ).unique().scalars().all()

        role_ids = {row.source_role_id for row in rows if row.source_role_id}
        granter_ids = {row.granted_by_id for row in rows if row.granted_by_id}
        roles = {
            role.id: role.code
            for role in (await session.execute(select(Role).where(Role.id.in_(role_ids)))).unique().scalars()
        } if role_ids else {}
        granters = {
            u.id: u.name
            for u in (await session.execute(select(User).where(User.id.in_(granter_ids)))).scalars()
        } if granter_ids else {}

        return UserPermissionsResponse(
            user_id=user.id,
            is_superuser=user.user_type == "client_admin",
            permissions=[
                UserPermissionResponse(
                    id=row.id,
                    code=row.permission_code,
                    scope_unit=HomeUnitRef(
                        id=row.scope_unit.id, name=row.scope_unit.name, unit_type=row.scope_unit.unit_type
                    ) if row.scope_unit else None,
                    self_only=row.self_only,
                    source_role=roles.get(row.source_role_id) if row.source_role_id else None,
                    valid_to=_as_utc(row.valid_to),
                    granted_by=ManagerRef(id=row.granted_by_id, name=granters[row.granted_by_id])
                    if row.granted_by_id in granters else None,
                    granted_at=_as_utc(row.granted_at),
                )
                for row in rows
            ],
        )


user_permission_service = UserPermissionService()
