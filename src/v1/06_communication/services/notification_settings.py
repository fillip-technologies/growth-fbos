"""
An organization's setting for each notification event.

`effective_setting` is what the fan-out reads for every incoming event: the organization's saved
row, or else the catalog default. It is read each time, with no cache, so a save applies to the
next event. Rows live in `notification_rules`, one per (organization, event_type).
"""

import re
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

import services.event_catalog as event_catalog
from channels import registry
import services.preferences_service as preferences_service
from exceptions import NotificationEventNotFoundError, NotificationSettingConflictError, ValidationFailedError
from models.notification import NotificationRule, NotificationTemplate
from schemas.notification_settings import (
    CHANNEL,
    RECIPIENT,
    MyNotificationCategory,
    MyNotificationsResponse,
    NotificationSettingBulkItem,
    NotificationSettingResponse,
    NotificationSettingsResponse,
    NotificationSettingUpdate,
)

# Events nobody put in the catalog keep the behaviour they had before the catalog: in-app only,
# and approvals and security notices cannot be switched off by users.
_LOCKED_CATEGORIES = frozenset({"approvals", "security"})
_FIELDS = ("enabled", "staff_channels", "customer_channels", "fallback_channel", "recipients", "locked")


@dataclass(frozen=True)
class EffectiveSetting:
    event_type: str
    enabled: bool
    staff_channels: tuple[str, ...]
    customer_channels: tuple[str, ...]
    fallback_channel: Optional[str]
    recipients: tuple[str, ...]
    locked: bool
    is_default: bool
    updated_by: Optional[uuid.UUID] = None
    updated_at: Optional[datetime] = None


def _enforce_allowed_channels(setting: EffectiveSetting) -> EffectiveSetting:
    event = event_catalog.get_event(setting.event_type)
    if event is None or event.allowed_channels is None:
        return setting
    allowed = frozenset(event.allowed_channels)
    return replace(
        setting,
        staff_channels=tuple(c for c in setting.staff_channels if c in allowed),
        customer_channels=tuple(c for c in setting.customer_channels if c in allowed),
        fallback_channel=setting.fallback_channel if setting.fallback_channel in allowed else None,
    )


def default_setting(event_type: str) -> EffectiveSetting:
    event = event_catalog.get_event(event_type)
    if event is None:
        category = preferences_service.resolve_event_category(event_type)
        return EffectiveSetting(
            event_type=event_type,
            enabled=True,
            staff_channels=("in_app",),
            customer_channels=(),
            fallback_channel=None,
            recipients=(),
            locked=category in _LOCKED_CATEGORIES,
            is_default=True,
        )
    return _enforce_allowed_channels(EffectiveSetting(
        event_type=event_type,
        enabled=True,
        staff_channels=event.default_channels,
        customer_channels=event.default_customer_channels,
        fallback_channel=None,
        recipients=event.default_recipients,
        locked=event.locked_default,
        is_default=True,
    ))


def _merge(default: EffectiveSetting, row: NotificationRule) -> EffectiveSetting:
    """The saved row over the default; a column the row leaves NULL keeps the default."""
    return _enforce_allowed_channels(replace(
        default,
        enabled=row.enabled,
        staff_channels=tuple(row.staff_channels) if row.staff_channels is not None else default.staff_channels,
        customer_channels=(
            tuple(row.customer_channels) if row.customer_channels is not None else default.customer_channels
        ),
        fallback_channel=row.fallback_channel if row.fallback_channel is not None else default.fallback_channel,
        recipients=tuple(row.recipients) if row.recipients is not None else default.recipients,
        locked=row.locked if row.locked is not None else default.locked,
        is_default=False,
        updated_by=row.updated_by,
        updated_at=row.updated_at,
    ))


async def _rows_by_event(session: AsyncSession, org_id: uuid.UUID, event_types: Optional[list[str]] = None) -> dict:
    query = select(NotificationRule).where(NotificationRule.organization_id == org_id)
    if event_types is not None:
        query = query.where(NotificationRule.event_type.in_(event_types))
    rows = (await session.execute(query)).scalars().all()
    return {row.event_type: row for row in rows}


async def effective_setting(session: AsyncSession, org_id: uuid.UUID, event_type: str) -> EffectiveSetting:
    rows = await _rows_by_event(session, org_id, [event_type])
    default = default_setting(event_type)
    row = rows.get(event_type)
    return _merge(default, row) if row is not None else default


def to_response(setting: EffectiveSetting) -> NotificationSettingResponse:
    return NotificationSettingResponse(
        event_type=setting.event_type,
        enabled=setting.enabled,
        staff_channels=list(setting.staff_channels),
        customer_channels=list(setting.customer_channels),
        fallback_channel=setting.fallback_channel,
        recipients=list(setting.recipients),
        locked=setting.locked,
        is_default=setting.is_default,
        updated_by=setting.updated_by,
        updated_at=setting.updated_at,
    )


async def list_settings(session: AsyncSession, org_id: uuid.UUID) -> NotificationSettingsResponse:
    """Every catalog event with the organization's setting (or the default) beside it."""
    rows = await _rows_by_event(session, org_id)
    modules = []
    for group in event_catalog.grouped_catalog():
        events = []
        for event in group["events"]:
            default = default_setting(event.code)
            row = rows.get(event.code)
            setting = _merge(default, row) if row is not None else default
            events.append({**_event_dict(event), "setting": to_response(setting)})
        modules.append({"module": group["module"], "label": group["label"], "events": events})
    return NotificationSettingsResponse.model_validate({"modules": modules})


def _event_dict(event: event_catalog.EventDef) -> dict[str, Any]:
    return {
        "code": event.code,
        "module": event.module,
        "label": event.label,
        "description": event.description,
        "audience": event.audience,
        "default_channels": list(event.default_channels),
        "default_customer_channels": list(event.default_customer_channels),
        "default_recipients": list(event.default_recipients),
        "variables": list(event.variables),
        "locked_default": event.locked_default,
        "available_recipients": list(event.available_recipients),
        "raised": event.raised,
        "customer_raised": event.customer_raised,
        "blocked_customer_channels": list(event.blocked_customer_channels),
        "allowed_channels": list(event.allowed_channels) if event.allowed_channels is not None else None,
    }


def _check(event_type: str, payload: NotificationSettingUpdate) -> event_catalog.EventDef:
    event = event_catalog.get_event(event_type)
    if event is None:
        raise NotificationEventNotFoundError(event_type)
    if not event.raised:
        raise ValidationFailedError([{"field": "event_type", "event_type": event_type, "message": "Not available yet: nothing raises this event"}])
    errors = []
    for field, pattern in (("staff_channels", CHANNEL), ("customer_channels", CHANNEL), ("recipients", RECIPIENT)):
        bad = [v for v in getattr(payload, field) if not re.match(pattern, v)]
        if bad:
            errors.append({"field": field, "message": f"Not a valid value: {', '.join(bad)}"})
    unknown = [c for c in dict.fromkeys([*payload.staff_channels, *payload.customer_channels, payload.fallback_channel or ""])
               if c and registry.sender_class(c) is None]
    if unknown:
        errors.append({"field": "channels", "message": f"Unknown channel: {', '.join(unknown)}"})
    # "customer" is not a role: it is kept as a default on events that write to a customer.
    allowed = {*event.available_recipients, *(("customer",) if event.audience != "staff" else ())}
    outside = [r for r in payload.recipients if r not in allowed]
    if outside:
        errors.append({"field": "recipients", "message": f"This event never sends to: {', '.join(outside)}"})
    if "in_app" in payload.customer_channels:
        errors.append({"field": "customer_channels", "message": "A customer has no in-app inbox"})
    blocked = [c for c in payload.customer_channels if c in event.blocked_customer_channels]
    if blocked:
        errors.append({"field": "customer_channels", "message": "The Send email window already emails the customer"})
    if payload.customer_channels and not event.customer_raised:
        errors.append({"field": "customer_channels", "message": "Not available yet: customers are not told about this event"})
    if payload.customer_channels and event.audience == "staff":
        errors.append({"field": "customer_channels", "message": "This event has no customer to send to"})
    if event.allowed_channels is not None:
        allowed_set = frozenset(event.allowed_channels)
        allowed_label = ", ".join(event.allowed_channels)
        bad_staff = [c for c in payload.staff_channels if c not in allowed_set]
        if bad_staff:
            errors.append({"field": "staff_channels", "message": f"Only these channels are allowed: {allowed_label}"})
        bad_customer = [c for c in payload.customer_channels if c not in allowed_set]
        if bad_customer:
            errors.append({"field": "customer_channels", "message": f"Only these channels are allowed: {allowed_label}"})
        if payload.fallback_channel and payload.fallback_channel not in allowed_set:
            errors.append({"field": "fallback_channel", "message": f"Only these channels are allowed: {allowed_label}"})
    if errors:
        raise ValidationFailedError([{**e, "event_type": event_type} for e in errors])
    return event


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def changes_between(old: EffectiveSetting, new: EffectiveSetting) -> list[tuple[str, Any, Any]]:
    """(field, old, new) for each field that differs, for the audit entry."""
    out = []
    for field in _FIELDS:
        before, after = getattr(old, field), getattr(new, field)
        if before != after:
            out.append((field, list(before) if isinstance(before, tuple) else before,
                        list(after) if isinstance(after, tuple) else after))
    return out


async def save_settings(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    items: list[NotificationSettingBulkItem],
) -> list[tuple[EffectiveSetting, EffectiveSetting]]:
    """
    Saves every item or none: all are checked first. Returns (old, new) for each, so the caller
    can write the audit entries once the save is committed. The caller commits.
    """
    seen = [item.event_type for item in items]
    if len(seen) != len(set(seen)):
        raise ValidationFailedError([{"field": "items", "message": "An event appears more than once"}])
    for item in items:
        _check(item.event_type, item)
    await _check_customer_messages(session, org_id, items)

    rows = await _rows_by_event(session, org_id, seen)
    now = datetime.now(timezone.utc)
    result = []
    for item in items:
        default = default_setting(item.event_type)
        row = rows.get(item.event_type)
        old = _merge(default, row) if row is not None else default
        if row is None:
            row = NotificationRule(
                organization_id=org_id,
                code=item.event_type,
                event_type=item.event_type,
                template_code=item.event_type,
                recipient_selector={},
                channel_types="",
            )
            session.add(row)
        row.enabled = item.enabled
        row.staff_channels = _unique(item.staff_channels)
        row.customer_channels = _unique(item.customer_channels)
        row.fallback_channel = item.fallback_channel
        row.recipients = _unique(item.recipients)
        row.locked = item.locked
        row.channel_types = ",".join(row.staff_channels)
        row.updated_by = user_id
        row.updated_at = now
        result.append((old, _merge(default, row)))
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise NotificationSettingConflictError(seen[0] if len(seen) == 1 else "several events") from exc
    return result


# What a person sees on "My notifications": the kinds of notice, in this order, by the category
# preferences are stored under.
CATEGORY_LABELS: dict[str, str] = {
    "tasks": "Tasks and work",
    "approvals": "Approvals",
    "sla": "Time limits",
    "mentions": "Mentions",
    "billing": "Billing and expenses",
    "documents": "Documents",
    "security": "Account security",
    "system": "Everything else",
}


async def my_notifications(session: AsyncSession, org_id: uuid.UUID) -> MyNotificationsResponse:
    """
    For each preference category: the channels the organization has switched on for its events (and
    set up), and whether any of those events is locked. Staff channels only: a person's own
    preferences never touch what a customer receives.
    """
    from services import channel_service

    ready = {c.channel_type for c in await channel_service.list_channels(session, org_id) if c.status == "active"}
    rows = await _rows_by_event(session, org_id)
    channels: dict[str, set[str]] = {}
    locked: dict[str, bool] = {}
    for event in event_catalog.CATALOG:
        default = default_setting(event.code)
        row = rows.get(event.code)
        setting = _merge(default, row) if row is not None else default
        if not setting.enabled:
            continue
        category = preferences_service.resolve_event_category(event.code)
        channels.setdefault(category, set()).update(c for c in setting.staff_channels if c in ready)
        locked[category] = locked.get(category, False) or setting.locked
    order = list(CATEGORY_LABELS)
    return MyNotificationsResponse(
        categories=[
            MyNotificationCategory(
                category=category,
                label=CATEGORY_LABELS.get(category, category.title()),
                channels=sorted(found, key=lambda c: (c != "in_app", c)),
                locked=locked.get(category, False),
            )
            for category, found in sorted(channels.items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else len(order))
        ]
    )


async def _check_customer_messages(session: AsyncSession, org_id: uuid.UUID, items: list[NotificationSettingBulkItem]) -> None:
    """A customer reads only words the organization wrote: each customer channel needs an active template."""
    wanted = {(item.event_type, channel) for item in items for channel in item.customer_channels}
    if not wanted:
        return
    rows = await session.execute(
        select(NotificationTemplate.code, NotificationTemplate.channel_type).where(
            NotificationTemplate.organization_id == org_id,
            NotificationTemplate.locale == "en",
            NotificationTemplate.status == "active",
            NotificationTemplate.code.in_({event for event, _ in wanted}),
        )
    )
    written = {(code, channel) for code, channel in rows.all()}
    missing = sorted(wanted - written)
    if missing:
        raise ValidationFailedError([
            {"field": "customer_channels", "event_type": event, "channel": channel, "message": "Write the customer's message first"}
            for event, channel in missing
        ])
