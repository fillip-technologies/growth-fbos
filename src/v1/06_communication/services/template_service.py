"""Editing the words of a notification, per event and channel."""

import uuid
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import services.event_catalog as event_catalog
import services.template_renderer as renderer
from channels import registry
from exceptions import NotificationEventNotFoundError, NotificationTemplateNotFoundError, ValidationFailedError
from models.notification import NotificationTemplate
from schemas.templates import TemplateResponse, TemplateUpsert

LOCALE = "en"
# Always available to a template, beside the event's own variables.
BUILT_IN_VARIABLES = ("title", "body", "customer_name")
# The code of a channel's default template: used by every event that has none of its own.
DEFAULT_CODE = "default"
# Channels whose messages go through a template registered with the provider.
TEMPLATE_CHANNELS = ("sms", "whatsapp")
# The default template is no event: it offers only the built-in variables.
_DEFAULT_EVENT = event_catalog.EventDef(
    code=DEFAULT_CODE, module="communication", label="Every event", description="Used by every event without its own message."
)


def _event(event_type: str) -> Optional[event_catalog.EventDef]:
    return _DEFAULT_EVENT if event_type == DEFAULT_CODE else event_catalog.get_event(event_type)


def allowed_variables(event: event_catalog.EventDef) -> list[str]:
    return list(dict.fromkeys([*BUILT_IN_VARIABLES, *event.variables]))


def values_of(row: NotificationTemplate) -> list[str]:
    schema = row.variables_schema if isinstance(row.variables_schema, dict) else {}
    values = schema.get("values")
    return [str(v) for v in values] if isinstance(values, list) else []


def _to_response(row: NotificationTemplate, event: event_catalog.EventDef) -> TemplateResponse:
    return TemplateResponse(
        event_type=row.code, channel_type=row.channel_type, locale=row.locale, subject=row.subject, body=row.body,
        version_no=row.version_no, variables=allowed_variables(event),
        provider_template_id=row.provider_template_id, values=values_of(row),
    )


def _check(event_type: str, channel_type: str, payload: TemplateUpsert) -> event_catalog.EventDef:
    event = _event(event_type)
    if event is None:
        raise NotificationEventNotFoundError(event_type)
    if registry.sender_class(channel_type) is None:
        raise ValidationFailedError([{"field": "channel_type", "message": "Unknown channel"}])
    if event_type == DEFAULT_CODE and channel_type not in TEMPLATE_CHANNELS:
        raise ValidationFailedError([{"field": "channel_type", "message": "Only SMS and WhatsApp have a default template"}])
    if (payload.provider_template_id or payload.values) and channel_type not in TEMPLATE_CHANNELS:
        raise ValidationFailedError([{"field": "provider_template_id", "message": "Only SMS and WhatsApp use provider templates"}])
    if any(not value.strip() or len(value) > 200 for value in payload.values):
        raise ValidationFailedError([{"field": "values", "message": "Each value is 1 to 200 characters"}])
    used = renderer.variables_in(payload.body) + renderer.variables_in(payload.subject or "")
    for value in payload.values:
        used += renderer.variables_in(value)
    unknown = [name for name in dict.fromkeys(used) if name not in allowed_variables(event)]
    if unknown:
        raise ValidationFailedError(
            [{"field": "body", "message": f"Unknown variable: {', '.join(unknown)}", "allowed": allowed_variables(event)}]
        )
    return event


async def find_template(session: AsyncSession, org_id: uuid.UUID, event_type: str, channel_type: str) -> Optional[NotificationTemplate]:
    return await session.scalar(
        select(NotificationTemplate).where(
            NotificationTemplate.organization_id == org_id,
            NotificationTemplate.code == event_type,
            NotificationTemplate.channel_type == channel_type,
            NotificationTemplate.locale == LOCALE,
            NotificationTemplate.status == "active",
        )
    )


async def list_templates(session: AsyncSession, org_id: uuid.UUID, event_type: Optional[str]) -> list[TemplateResponse]:
    query = select(NotificationTemplate).where(
        NotificationTemplate.organization_id == org_id,
        NotificationTemplate.locale == LOCALE,
        NotificationTemplate.status == "active",
    )
    if event_type:
        query = query.where(NotificationTemplate.code == event_type)
    rows = (await session.execute(query.order_by(NotificationTemplate.code, NotificationTemplate.channel_type))).scalars().all()
    result = []
    for row in rows:
        event = _event(row.code)
        if event is not None:
            result.append(_to_response(row, event))
    return result


async def save_template(
    session: AsyncSession, org_id: uuid.UUID, event_type: str, channel_type: str, payload: TemplateUpsert
) -> tuple[TemplateResponse, Optional[TemplateResponse]]:
    """Creates or replaces the organization's template. Returns (new, old); old is None the first time."""
    event = _check(event_type, channel_type, payload)
    row = await find_template(session, org_id, event_type, channel_type)
    old = _to_response(row, event) if row is not None else None
    if row is None:
        row = NotificationTemplate(
            organization_id=org_id, code=event_type, channel_type=channel_type, locale=LOCALE, version_no=1,
            subject=payload.subject, body=payload.body, status="active",
        )
        session.add(row)
    else:
        row.subject, row.body, row.version_no = payload.subject, payload.body, row.version_no + 1
    row.provider_template_id = (payload.provider_template_id or "").strip() or None
    row.variables_schema = {"values": [v.strip() for v in payload.values]} if payload.values else None
    await session.flush()
    return _to_response(row, event), old


async def delete_template(
    session: AsyncSession, org_id: uuid.UUID, event_type: str, channel_type: str
) -> TemplateResponse:
    """Back to the default words (the event's title and body)."""
    event = _event(event_type)
    if event is None:
        raise NotificationEventNotFoundError(event_type)
    row = await find_template(session, org_id, event_type, channel_type)
    if row is None:
        raise NotificationTemplateNotFoundError()
    old = _to_response(row, event)
    await session.delete(row)
    await session.flush()
    return old
