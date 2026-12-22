"""Connecting, changing and testing an organization's channels (WhatsApp, SMS, webhook, ...)."""

import uuid
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

import services.crypto as crypto
import services.mail_service as mail_service
import services.notification_defaults as notification_defaults
import services.template_renderer as renderer
import services.template_service as template_service
import services.webhook_service as webhook_service
from channels import registry
from channels.base import ChannelConfig, ChannelSender, OutboundDelivery, Rendered
from exceptions import (
    DuplicateChannelError,
    NotificationChannelNotFoundError,
    ValidationFailedError,
)
from models.mail import MailAccount
from models.notification import NotificationChannel
from schemas.channels import (
    ChannelCreate,
    ChannelResponse,
    ChannelTest,
    ChannelTestResult,
    ChannelUpdate,
)
from services.channel_worker import _config_from_row


def _bad(field: str, message: str) -> ValidationFailedError:
    return ValidationFailedError([{"field": field, "message": message}])


def _built_in_response(cls: type[ChannelSender], status: str) -> ChannelResponse:
    schema = cls.config_schema()
    return ChannelResponse(
        channel_type=cls.channel_type, label=cls.label, built_in=True, status=status,
        providers=schema["providers"], sender_identity_label=cls.sender_identity_label,
    )


def _row_response(cls: type[ChannelSender], row: NotificationChannel) -> ChannelResponse:
    schema = cls.config_schema()
    return ChannelResponse(
        id=row.id, channel_type=row.channel_type, label=cls.label, built_in=False,
        status="active" if row.status == "active" else "disabled", provider=row.provider,
        sender_identity=row.sender_identity, has_credentials=bool(row.credentials_encrypted),
        providers=schema["providers"], sender_identity_label=cls.sender_identity_label, updated_at=row.updated_at,
    )


async def _email_is_set_up(session: AsyncSession, org_id: uuid.UUID) -> bool:
    default = await session.scalar(
        select(MailAccount.id).where(
            MailAccount.organization_id == org_id, MailAccount.status == "active", MailAccount.is_default.is_(True)
        )
    )
    address, _name, enabled = mail_service._env_sender()
    return default is not None or bool(enabled and address)


async def list_channels(session: AsyncSession, org_id: uuid.UUID) -> list[ChannelResponse]:
    """Every channel the service knows, with this organization's setup of it. The settings table builds its columns from this."""
    rows = {
        row.channel_type: row
        for row in (
            await session.execute(select(NotificationChannel).where(NotificationChannel.organization_id == org_id))
        ).scalars().all()
    }
    result = []
    for channel_type in registry.channel_types():
        cls = registry.sender_class(channel_type)
        if cls.built_in:
            if channel_type == "email":
                status = "active" if await _email_is_set_up(session, org_id) else "not_set_up"
            else:
                status = "active"
            result.append(_built_in_response(cls, status))
        elif channel_type in rows:
            result.append(_row_response(cls, rows[channel_type]))
        else:
            result.append(_built_in_response(cls, "not_set_up").model_copy(update={"built_in": False}))
    return result


def _check_setup(cls: type[ChannelSender], provider: str, sender_identity: str, credentials: dict[str, str]) -> str:
    """Validates a channel's setup against what its class says it needs. Returns the sender identity to keep."""
    needed = cls.providers.get(provider)
    if needed is None:
        raise _bad("provider", f"Choose one of: {', '.join(cls.providers) or 'none'}")
    missing = [key for key in needed if not credentials.get(key)]
    extra = [key for key in credentials if key not in needed]
    if missing:
        raise _bad("credentials", f"Missing: {', '.join(missing)}")
    if extra:
        raise _bad("credentials", f"Not used by this provider: {', '.join(extra)}")
    if cls.channel_type == "webhook":
        return webhook_service._validate_url(sender_identity)
    return sender_identity.strip()


def _store_credentials(credentials: dict[str, str]) -> Optional[str]:
    return crypto.dump_json(credentials) if credentials else None


async def create_channel(session: AsyncSession, org_id: uuid.UUID, data: ChannelCreate) -> NotificationChannel:
    cls = registry.sender_class(data.channel_type)
    if cls is None:
        raise _bad("channel_type", "Unknown channel")
    if cls.built_in:
        raise _bad("channel_type", f"{cls.label} is built in and needs no setup here")
    identity = _check_setup(cls, data.provider, data.sender_identity, data.credentials)
    existing = await session.scalar(
        select(NotificationChannel.id).where(
            NotificationChannel.organization_id == org_id, NotificationChannel.channel_type == data.channel_type
        )
    )
    if existing is not None:
        raise DuplicateChannelError(data.channel_type)
    row = NotificationChannel(
        organization_id=org_id, channel_type=data.channel_type, provider=data.provider, sender_identity=identity,
        credentials_encrypted=_store_credentials(data.credentials), status="active", updated_at=datetime.now(timezone.utc),
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise DuplicateChannelError(data.channel_type) from exc
    return row


async def get_channel(session: AsyncSession, org_id: uuid.UUID, channel_id: uuid.UUID) -> NotificationChannel:
    row = await session.scalar(
        select(NotificationChannel).where(
            NotificationChannel.id == channel_id, NotificationChannel.organization_id == org_id
        )
    )
    if row is None:
        raise NotificationChannelNotFoundError(str(channel_id))
    return row


async def update_channel(
    session: AsyncSession, org_id: uuid.UUID, channel_id: uuid.UUID, data: ChannelUpdate
) -> tuple[NotificationChannel, list[tuple[str, Any, Any]]]:
    """Returns the row and what changed (credentials only as 'changed', never their values)."""
    row = await get_channel(session, org_id, channel_id)
    cls = registry.sender_class(row.channel_type)
    changes: list[tuple[str, Any, Any]] = []
    provider = data.provider or row.provider
    identity = data.sender_identity or row.sender_identity
    if data.credentials is not None:
        credentials = data.credentials
    elif data.provider and data.provider != row.provider:
        raise _bad("credentials", "Give the credentials again when the provider changes")
    else:
        credentials = crypto.load_json(row.credentials_encrypted) if row.credentials_encrypted else {}
    identity = _check_setup(cls, provider, identity, credentials)
    if provider != row.provider:
        changes.append(("provider", row.provider, provider))
        row.provider = provider
    if identity != row.sender_identity:
        changes.append(("sender_identity", row.sender_identity, identity))
        row.sender_identity = identity
    if data.credentials is not None:
        changes.append(("credentials", None, "changed"))
        row.credentials_encrypted = _store_credentials(credentials)
    if data.status and data.status != row.status:
        changes.append(("status", row.status, data.status))
        row.status = data.status
    row.updated_at = datetime.now(timezone.utc)
    await session.flush()
    return row, changes


TEST_TITLE = "FBOS test message"
TEST_TEXT = "This is a test message from FBOS."


async def _test_message(session: AsyncSession, org_id: uuid.UUID, channel_type: str) -> Rendered:
    """The test's words. SMS and WhatsApp go through the channel's default template when it has one, as
    every event without its own message would (Indian SMS can't be sent without a registered template)."""
    plain = Rendered(subject=TEST_TITLE, text=TEST_TEXT)
    if channel_type not in template_service.TEMPLATE_CHANNELS:
        return plain
    template = await template_service.find_template(session, org_id, template_service.DEFAULT_CODE, channel_type)
    if template is None:
        return plain
    values = {"title": TEST_TITLE, "body": TEST_TEXT, "customer_name": "Test customer"}
    text = renderer.render(template.body, values)
    if not template.provider_template_id:
        return Rendered(subject=TEST_TITLE, text=text)
    return Rendered(
        subject=TEST_TITLE, text=text, provider_template_id=template.provider_template_id,
        template_values=tuple(renderer.one_line(renderer.render(v, values)) for v in (template_service.values_of(template) or ["{{title}}"])),
    )


async def send_test(session: AsyncSession, org_id: uuid.UUID, channel_id: uuid.UUID, data: ChannelTest) -> ChannelTestResult:
    """Sends one test message through the channel as set up, so an admin sees it works before relying on it."""
    row = await get_channel(session, org_id, channel_id)
    cls = registry.sender_class(row.channel_type)
    config: ChannelConfig = replace(
        _config_from_row(row), phone_country_code=await notification_defaults.phone_country_code(session, org_id)
    )
    rendered = await _test_message(session, org_id, cls.channel_type)
    await session.rollback()  # the read is done: no transaction stays open across the network call
    sender = cls(config)
    address = data.address or (config.sender_identity if cls.channel_type == "webhook" else "")
    usable = sender.normalize_address(address) if address else None
    if usable is None:
        return ChannelTestResult(ok=False, error=cls.bad_address_reason if address else "Give an address to send the test to")
    delivery = OutboundDelivery(
        id=uuid.uuid4(), organization_id=org_id, notification_id=uuid.uuid4(), channel_type=cls.channel_type,
        address=usable, recipient_type="user", event_type="communication.channel.test", title="FBOS test message",
        body="This is a test message from FBOS.",
    )
    result = await sender.send(delivery, rendered)
    return ChannelTestResult(ok=result.ok, error=result.error, provider_message_id=result.provider_message_id)
