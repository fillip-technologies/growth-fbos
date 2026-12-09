import uuid
from collections.abc import Iterable
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.notification import DeviceToken, NotificationPreference
from schemas.preferences import (
    DeviceTokenCreate,
    NotificationPreferenceItem,
    PreferencesReplace,
    QuietHours,
)

# In-app notices in these categories always go out, even if the user disabled them.
MANDATORY_IN_APP_CATEGORIES = frozenset({"approvals", "security"})


def resolve_event_category(event_type: str, explicit_category: Optional[str] = None) -> str:
    """Map an event_type (or explicit category) to its preference category."""
    if explicit_category and explicit_category.strip():
        return explicit_category.strip().lower()

    normalized = event_type.strip().lower()
    parts = [part for part in normalized.split(".") if part]
    if not parts:
        return "system"

    if "security" in parts or (
        parts[0] == "identity" and len(parts) > 1 and parts[1] in {"session", "mfa", "password", "auth", "security"}
    ):
        return "security"

    if (
        parts[0] in {"approval", "approvals"}
        or "approval" in parts
        or "approvals" in parts
        or normalized.startswith("people.role_change.waiting")
        or normalized.startswith("people.role_change.escalated")
    ):
        return "approvals"

    if "sla" in parts or any(part.startswith("sla_") for part in parts):
        return "sla"

    if parts[0] in {"task", "tasks"} or (len(parts) > 1 and parts[1] in {"task", "tasks", "handover"}):
        return "tasks"

    if any(part in {"mention", "mentions", "mentioned"} for part in parts):
        return "mentions"

    if parts[0] in {"document", "documents"} or (len(parts) > 1 and parts[1] in {"document", "documents"}):
        return "documents"

    if parts[0] in {"billing", "finance"} or (
        len(parts) > 1 and parts[1] in {"invoice", "payment", "expense", "billing"}
    ):
        return "billing"

    return "system"


def _preference_keys(event_type: str, explicit_category: Optional[str] = None) -> tuple[str, ...]:
    """Preference keys checked from most specific (exact event_type) to broadest category."""
    normalized = event_type.strip().lower()
    parts = [part for part in normalized.split(".") if part]
    primary = resolve_event_category(event_type, explicit_category)

    keys: list[str] = []
    for candidate in (
        normalized,
        explicit_category.strip().lower() if explicit_category and explicit_category.strip() else "",
        primary,
        f"{parts[0]}.{parts[1]}" if primary == "system" and len(parts) >= 2 else "",
        parts[1] if primary == "system" and len(parts) >= 2 else "",
        parts[0] if primary == "system" and parts else "",
    ):
        if candidate and candidate not in keys:
            keys.append(candidate)
    return tuple(keys)


async def filter_enabled_recipients(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_ids: Iterable[uuid.UUID],
    event_type: str,
    channel_type: str = "in_app",
    event_category: Optional[str] = None,
) -> list[uuid.UUID]:
    """
    Return the subset of `user_ids` who should receive this notification on `channel_type`.
    Default is on when no preference row exists; in-app approvals and security always go out.
    """
    recipients = list(dict.fromkeys(user_ids))
    if not recipients:
        return []

    category = resolve_event_category(event_type, event_category)
    if channel_type == "in_app" and category in MANDATORY_IN_APP_CATEGORIES:
        return recipients

    keys = _preference_keys(event_type, event_category)
    rows = (
        await session.execute(
            select(NotificationPreference).where(
                NotificationPreference.organization_id == org_id,
                NotificationPreference.user_id.in_(recipients),
                NotificationPreference.channel_type == channel_type,
                func.lower(NotificationPreference.event_category).in_(keys),
            )
        )
    ).scalars().all()

    by_user: dict[uuid.UUID, dict[str, bool]] = {}
    for pref in rows:
        user_prefs = by_user.setdefault(pref.user_id, {})
        user_prefs[pref.event_category.strip().lower()] = pref.enabled

    enabled_recipients: list[uuid.UUID] = []
    for user_id in recipients:
        user_prefs = by_user.get(user_id)
        if not user_prefs:
            enabled_recipients.append(user_id)
            continue
        matched = next((user_prefs[key] for key in keys if key in user_prefs), True)
        if matched:
            enabled_recipients.append(user_id)
    return enabled_recipients


def _to_pref_item(pref: NotificationPreference) -> NotificationPreferenceItem:
    quiet_hours = None
    if pref.quiet_hours:
        quiet_hours = QuietHours(**pref.quiet_hours)
    return NotificationPreferenceItem(
        event_category=pref.event_category,
        channel_type=pref.channel_type,
        enabled=pref.enabled,
        digest=pref.digest,
        quiet_hours=quiet_hours,
    )


async def get_preferences(session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID) -> PreferencesReplace:
    res = await session.execute(
        select(NotificationPreference).where(
            NotificationPreference.organization_id == org_id, NotificationPreference.user_id == user_id
        )
    )
    prefs = res.scalars().all()
    return PreferencesReplace(preferences=[_to_pref_item(p) for p in prefs])


async def replace_preferences(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, data: PreferencesReplace
) -> PreferencesReplace:
    existing_res = await session.execute(
        select(NotificationPreference).where(
            NotificationPreference.organization_id == org_id, NotificationPreference.user_id == user_id
        )
    )
    for existing in existing_res.scalars().all():
        await session.delete(existing)
    await session.flush()

    for item in data.preferences:
        session.add(
            NotificationPreference(
                organization_id=org_id,
                user_id=user_id,
                event_category=item.event_category,
                channel_type=item.channel_type,
                enabled=item.enabled,
                digest=item.digest,
                quiet_hours=item.quiet_hours.model_dump() if item.quiet_hours else None,
            )
        )
    await session.flush()
    return data


async def register_device_token(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, data: DeviceTokenCreate
) -> None:
    # Upsert: a push token identifies one physical device, so it is looked up across all
    # organizations and moves to whichever user/org registered it last
    existing_res = await session.execute(
        select(DeviceToken).where(DeviceToken.token == data.token)
    )
    existing = existing_res.scalars().first()
    if existing:
        await session.delete(existing)
        await session.flush()

    session.add(DeviceToken(organization_id=org_id, user_id=user_id, platform=data.platform, token=data.token))
    await session.flush()
