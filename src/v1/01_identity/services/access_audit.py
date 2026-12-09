"""Access changes go in the audit trail (gap plan F3): roles made or changed, roles granted or
revoked, a user's permissions replaced. Called after the change is committed."""

from typing import Optional
import uuid

from services.access_control import Actor
from services.audit_client import audit_client

CATEGORY = "access"


def _record(organization_id: uuid.UUID, actor: Optional[Actor], **event) -> None:
    audit_client.record(
        organization_id,
        category=CATEGORY,
        actor_id=actor.user_id if actor else None,
        actor_name=actor.name if actor else None,
        actor_type="user" if actor else "service",
        **event,
    )


def role_created(actor: Actor, role_id: uuid.UUID, code: str, name: str, permissions: list[str]) -> None:
    _record(
        actor.organization_id, actor, event_type="role.created", action="create",
        subject_type="identity.role", subject_id=role_id, subject_label=f"{name} ({code})",
        changes=[("permissions", None, sorted(permissions))],
    )


def role_permissions_changed(
    actor: Optional[Actor], organization_id: uuid.UUID, role_id: uuid.UUID, label: str, old: list[str], new: list[str]
) -> None:
    _record(
        organization_id, actor, event_type="role.permissions_changed", action="update",
        subject_type="identity.role", subject_id=role_id, subject_label=label,
        changes=[("permissions", sorted(old), sorted(new))], severity="warning",
    )


def role_granted(
    actor: Actor, user_id: uuid.UUID, role_code: str, scope_unit_id: Optional[uuid.UUID], granted: list[str]
) -> None:
    _record(
        actor.organization_id, actor, event_type="role.granted", action="grant",
        subject_type="identity.user", subject_id=user_id, subject_label=f"Role {role_code}",
        changes=[("role", None, role_code), ("scope_unit_id", None, scope_unit_id), ("permissions_added", None, sorted(granted))],
        severity="warning",
    )


def role_revoked(
    actor: Actor, user_id: uuid.UUID, role_code: Optional[str], revoked: list[str], reason: str
) -> None:
    _record(
        actor.organization_id, actor, event_type="role.revoked", action="revoke",
        subject_type="identity.user", subject_id=user_id, subject_label=f"Role {role_code}" if role_code else None,
        changes=[("role", role_code, None), ("permissions_removed", sorted(revoked), None), ("reason", None, reason)],
        severity="warning",
    )


def permissions_replaced(
    actor: Actor, organization_id: uuid.UUID, user_id: uuid.UUID, label: str, added: list[str], removed: list[str],
    reason: Optional[str], roles: Optional[list[str]] = None,
) -> None:
    changes = [("permissions_added", None, sorted(set(added))), ("permissions_removed", sorted(set(removed)), None)]
    if roles:
        changes.append(("roles", None, sorted(roles)))
    if reason:
        changes.append(("reason", None, reason))
    _record(
        organization_id, actor, event_type="user.permissions_changed", action="update",
        subject_type="identity.user", subject_id=user_id, subject_label=label, changes=changes, severity="warning",
    )
