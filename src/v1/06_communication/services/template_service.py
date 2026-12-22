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


def allowed_variables(event: event_catalog.EventDef) -> list[str]:
    return list(dict.fromkeys([*BUILT_IN_VARIABLES, *event.variables]))


def _to_response(row: NotificationTemplate, event: event_catalog.EventDef) -> TemplateResponse:
    return TemplateResponse(
        event_type=row.code, channel_type=row.channel_type, locale=row.locale, subject=row.subject, body=row.body,
        version_no=row.version_no, variables=allowed_variables(event),
    )


def _check(event_type: str, channel_type: str, payload: TemplateUpsert) -> event_catalog.EventDef:
    event = event_catalog.get_event(event_type)
    if event is None:
        raise NotificationEventNotFoundError(event_type)
    if registry.sender_class(channel_type) is None:
        raise ValidationFailedError([{"field": "channel_type", "message": "Unknown channel"}])
    used = renderer.variables_in(payload.body) + renderer.variables_in(payload.subject or "")
    unknown = [name for name in dict.fromkeys(used) if name not in allowed_variables(event)]
    if unknown:
        raise ValidationFailedError(
            [{"field": "body", "message": f"Unknown variable: {', '.join(unknown)}", "allowed": allowed_variables(event)}]
        )
    return event


async def _find(session: AsyncSession, org_id: uuid.UUID, event_type: str, channel_type: str) -> Optional[NotificationTemplate]:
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
        event = event_catalog.get_event(row.code)
        if event is not None:
            result.append(_to_response(row, event))
    return result


async def save_template(
    session: AsyncSession, org_id: uuid.UUID, event_type: str, channel_type: str, payload: TemplateUpsert
) -> tuple[TemplateResponse, Optional[TemplateResponse]]:
    """Creates or replaces the organization's template. Returns (new, old); old is None the first time."""
    event = _check(event_type, channel_type, payload)
    row = await _find(session, org_id, event_type, channel_type)
    old = _to_response(row, event) if row is not None else None
    if row is None:
        row = NotificationTemplate(
            organization_id=org_id, code=event_type, channel_type=channel_type, locale=LOCALE, version_no=1,
            subject=payload.subject, body=payload.body, status="active",
        )
        session.add(row)
    else:
        row.subject, row.body, row.version_no = payload.subject, payload.body, row.version_no + 1
    await session.flush()
    return _to_response(row, event), old


async def delete_template(
    session: AsyncSession, org_id: uuid.UUID, event_type: str, channel_type: str
) -> TemplateResponse:
    """Back to the default words (the event's title and body)."""
    event = event_catalog.get_event(event_type)
    if event is None:
        raise NotificationEventNotFoundError(event_type)
    row = await _find(session, org_id, event_type, channel_type)
    if row is None:
        raise NotificationTemplateNotFoundError()
    old = _to_response(row, event)
    await session.delete(row)
    await session.flush()
    return old
