"""
What identity tells people about, in the words of communication's event catalog.

Who is told is the organization's choice (communication's notification settings); this says what
happened and names the people it can by role: `affected_user` (the user the change is about) and
`admins` (named by communication from identity itself, so it is sent as an empty role that asks
for them). Sent after the change is committed, fire-and-forget; a notice never fails the request.

Two sources feed it: identity's domain events (`EventPublisher.publish`: invitations, deactivation,
sign-in security) and the access changes `services/access_audit.py` records (roles and permissions).
Only what a template needs is passed on: never a token, a password or a one-time code.
"""
from datetime import datetime, timezone
from typing import Any, Optional
import uuid

from services.notification_client import notification_client

USER = "identity.user"
ROLE = "identity.role"
# Failed sign-ins of one person in the same hour are one notice (communication keeps one per source_event_id).
LOGIN_FAILED_NAMESPACE = uuid.UUID("6f1d7a52-3c0e-4b8a-9d41-5a2e8c7b1f90")
USERS_URL = "/settings/users"
ROLES_URL = "/settings/roles"

# The domain events that become notices, with their titles. The catalog decides who hears each.
_TITLES = {
    "identity.user.invited.v1": "A user was invited",
    "identity.user.deactivated.v1": "A user was deactivated",
    "identity.password.changed.v1": "Your password was changed",
    "identity.session.revoked.v1": "A sign-in session was ended",
    "identity.session.login_failed.v1": "A sign-in attempt failed",
    "identity.mfa.reset.v1": "Two-step sign-in was reset",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _uuid(value: Any) -> Optional[uuid.UUID]:
    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        return None


def from_domain_event(event_type: str, data: dict[str, Any]) -> None:
    """A domain event identity just published. Events with no known organization or person tell nobody."""
    if event_type not in _TITLES:
        return
    organization_id, user_id = _uuid(data.get("organization_id")), _uuid(data.get("user_id"))
    if organization_id is None or user_id is None:
        return  # e.g. a failed sign-in for an unknown email: there is no one to tell
    actor_id = _uuid(data.get("actor_id") or data.get("revoked_by") or data.get("reset_by"))
    values = {
        "user_name": data.get("name") or "",
        "user_email": data.get("email") or "",
        "actor_name": data.get("invited_by_name") or "",
        "reason": str(data.get("reason") or ""),
        "ip_address": str(data.get("ip_address") or ""),
    }
    source_event_id = None
    if event_type == "identity.session.login_failed.v1":
        bucket = _now().strftime("%Y%m%d%H")
        source_event_id = uuid.uuid5(LOGIN_FAILED_NAMESPACE, f"{user_id}:{bucket}")
    self_service = event_type.startswith(("identity.password", "identity.session", "identity.mfa"))
    notification_client.notify(
        organization_id,
        [],
        roles={"affected_user": [user_id] if self_service else [], "admins": []},
        send_if_nobody_named=True,  # communication adds the admins
        event_type=event_type,
        title=_TITLES[event_type],
        body=values["reason"],
        action_url=f"{USERS_URL}/{user_id}",
        subject_type=USER,
        subject_id=user_id,
        source_event_id=source_event_id,
        # `skip_user_id` leaves the person who acted out; a person's own sign-in failure is theirs to hear.
        skip_user_id=actor_id if actor_id != user_id else None,
        data={**values, "link": f"{USERS_URL}/{user_id}"},
    )


def from_access_change(
    organization_id: uuid.UUID,
    event_type: str,
    *,
    actor_id: Optional[uuid.UUID],
    actor_name: Optional[str],
    subject_type: str,
    subject_id: uuid.UUID,
    label: Optional[str],
    affected_user_id: Optional[uuid.UUID] = None,
    added: Optional[list[str]] = None,
    removed: Optional[list[str]] = None,
    reason: Optional[str] = None,
    role_name: Optional[str] = None,
) -> None:
    """A role or permission change that access_audit just recorded."""
    link = f"{USERS_URL}/{affected_user_id}" if affected_user_id else ROLES_URL
    notification_client.notify(
        organization_id,
        [],
        roles={"affected_user": [affected_user_id] if affected_user_id else [], "admins": []},
        send_if_nobody_named=True,
        event_type=event_type,
        title=f"{label or 'Access'} changed" if event_type.endswith("permissions_changed.v1") else (label or "Access changed"),
        body=reason or "",
        action_url=link,
        subject_type=subject_type,
        subject_id=subject_id,
        skip_user_id=actor_id,
        data={
            "actor_name": actor_name or "", "role_name": role_name or label or "", "user_name": label or "",
            "added": ", ".join(sorted(added or [])), "removed": ", ".join(sorted(removed or [])),
            "reason": reason or "", "link": link,
        },
    )
