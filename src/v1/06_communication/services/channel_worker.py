"""
The channel worker: sends the deliveries the fan-out left pending (email, SMS, WhatsApp, webhook, any
channel in `channels/registry.py`) every `channel_worker_interval_seconds`. It follows the rules of
delivery's outbox worker (services/outbox_worker.py there):

- Every environment shares one database, so only the live server runs it (the interval is 0
  elsewhere): a worker on each developer's machine would send everyone's messages several times over.
- A run claims a batch in one short transaction (`SELECT ... FOR UPDATE SKIP LOCKED`, marked
  `sending`, held for a full batch's worth of send time plus five minutes), closes it, does all the network work (looking up addresses,
  sending), then records every outcome in a new transaction. No transaction waits on the network, and
  two workers never take the same delivery. A claim whose worker died is taken again when its lease ends.
- Sent: `sent` (a provider's callback may later make it `delivered`).
- Busy or down (the sender says retryable, or identity can't give an address): tried again later, waiting
  longer each time (30 s doubling to an hour), given up as `failed` after eight attempts.
- Refused for good: `failed` at once. Older than a day before it could be sent: `failed` as stale.
- No address, a number that cannot be normalised, an address on the suppression list, or a channel the
  organization has not set up: `skipped` with the reason. A skipped or failed delivery goes out on the
  event's fallback channel instead, if the setting names one (once: a fallback has no fallback).
- Every attempt is a `delivery_attempts` row.
- Clean-up, hourly: the customer's contact details on a notification are cleared once all its deliveries
  are final, or after 30 days at most; in-app delivery rows older than 90 days are deleted.
"""

import asyncio
import logging
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Protocol

from sqlalchemy import and_, delete, exists, func, null, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import services.crypto as crypto
import services.mail_service as mail_service
import services.notification_defaults as notification_defaults
import services.notification_settings as notification_settings
import services.template_service as template_service
import services.template_renderer as renderer
from channels import registry
from channels.base import ChannelConfig, ChannelSender, OutboundDelivery, Recipient, Rendered, SendResult
from channels.mail import SmtpAccount
from config import settings
from exceptions import EncryptionUnavailableError, PeopleDirectoryUnavailableError
from models.mail import MailAccount
from models.notification import (
    Delivery,
    DeliveryAttempt,
    InboxItem,
    Notification,
    NotificationChannel,
    NotificationTemplate,
    Suppression,
)

logger = logging.getLogger("communication.channel_worker")

PENDING, SENDING, SENT, FAILED, SKIPPED = "pending", "sending", "sent", "failed", "skipped"
IN_APP = "in_app"
# Channels that address people by phone number (their numbers take the organization's country code).
PHONE_CHANNELS = frozenset({"sms", "whatsapp"})
BATCH_SIZE = 50
MAX_ATTEMPTS = 8
FIRST_RETRY = timedelta(seconds=30)
LONGEST_WAIT = timedelta(hours=1)
STALE_AFTER = timedelta(hours=24)
# One delivery can take as long as the SMTP timeout; a claim is held for a whole batch of them plus
# a margin, so a second worker (two containers overlapping during a deploy) cannot take what the first
# is still sending. A claim whose worker died is taken again when the lease ends.
SEND_TIMEOUT = timedelta(seconds=30)
LEASE = BATCH_SIZE * SEND_TIMEOUT + timedelta(minutes=5)
CUSTOMER_DATA_KEPT = timedelta(days=30)
IN_APP_ROWS_KEPT = timedelta(days=90)
SKIPPED_KEPT = timedelta(days=14)
SKIPPED_REASONS_CLEARED = ("event off", "no channels chosen")
CLEANUP_EVERY = timedelta(hours=1)
CLEANUP_CHUNK = 1000
CLEANUP_CHUNKS_PER_RUN = 20
DEFAULT_LOCALE = "en"

SKIP_NO_CHANNEL = "channel not set up"
SKIP_NO_ADDRESS = "no address"
SKIP_SUPPRESSED = "address suppressed"
SKIP_NO_SENDER = "channel not available"
FAIL_STALE = "Stale: not sent within a day"


class Contacts(Protocol):
    """Name, email and phone of staff users: identity, through `IdentityClient.contacts`."""

    async def contacts(self, organization_id: uuid.UUID, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, Recipient]: ...


@dataclass(frozen=True)
class Job:
    """One claimed delivery with what sending it needs, as plain values (no session needed any more)."""

    delivery_id: uuid.UUID
    organization_id: uuid.UUID
    notification_id: uuid.UUID
    channel_type: str
    address: str
    recipient_type: str
    user_id: Optional[uuid.UUID]
    attempts: int
    fallback_of_id: Optional[uuid.UUID]
    event_type: str
    title: str
    body: str
    action_url: Optional[str]
    data: dict[str, Any]
    customer: dict[str, Any]
    notification_created_at: datetime


@dataclass(frozen=True)
class Outcome:
    status: str  # SENT, FAILED, SKIPPED, or PENDING to try again
    error: Optional[str] = None
    address: Optional[str] = None  # the address as it was used
    provider_message_id: Optional[str] = None
    attempted: bool = False  # something was really sent (or tried): record a delivery attempt
    success: bool = False
    response: dict[str, Any] = field(default_factory=dict)
    final_failure_is_fallback: bool = True  # stale deliveries are not worth another channel


@dataclass
class Context:
    """What a run reads in one transaction before any network call."""

    configs: dict[tuple[uuid.UUID, str], ChannelConfig] = field(default_factory=dict)
    templates: dict[tuple[uuid.UUID, str, str], NotificationTemplate] = field(default_factory=dict)


def retry_wait(attempts: int) -> timedelta:
    """30 s after the first failed attempt, doubling each time, at most an hour."""
    return min(FIRST_RETRY * 2 ** (attempts - 1), LONGEST_WAIT)


def _aware(moment: datetime) -> datetime:
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


# ── claim ──────────────────────────────────────────────────────────────────────────


async def _claim(session_factory: async_sessionmaker[AsyncSession], now: datetime) -> list[Job]:
    due = or_(
        and_(Delivery.status == PENDING, or_(Delivery.scheduled_at.is_(None), Delivery.scheduled_at <= now)),
        and_(Delivery.status == SENDING, Delivery.scheduled_at <= now),  # a worker died holding it
    )
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(Delivery, Notification)
                .join(Notification, Notification.id == Delivery.notification_id)
                .where(Delivery.channel_type != IN_APP, due)
                .order_by(Notification.created_at, Delivery.id)
                .limit(BATCH_SIZE)
                .with_for_update(skip_locked=True, of=Delivery)
            )
        ).all()
        jobs = [
            Job(
                delivery_id=d.id, organization_id=n.organization_id, notification_id=n.id, channel_type=d.channel_type,
                address=d.address, recipient_type=d.recipient_type, user_id=d.user_id, attempts=d.attempts,
                fallback_of_id=d.fallback_of_id, event_type=n.event_type, title=n.title or "", body=n.body or "",
                action_url=n.action_url, data=dict(n.data or {}), customer=dict(n.customer or {}),
                notification_created_at=_aware(n.created_at),
            )
            for d, n in rows
        ]
        if jobs:
            await session.execute(
                update(Delivery)
                .where(Delivery.id.in_([j.delivery_id for j in jobs]))
                .values(status=SENDING, scheduled_at=now + LEASE)
            )
        await session.commit()
    return jobs


# ── read what sending needs ────────────────────────────────────────────────────────


async def _smtp_account(session: AsyncSession, org_id: uuid.UUID) -> Optional[SmtpAccount]:
    """The organization's default active mail account, else the server's own SMTP settings, else none."""
    account = (
        await session.execute(
            select(MailAccount).where(
                MailAccount.organization_id == org_id, MailAccount.status == "active", MailAccount.is_default.is_(True)
            )
        )
    ).scalars().first()
    if account is not None:
        return SmtpAccount(mail_service.config_for_account(account), account.from_name, account.from_address, account.reply_to)
    address, name, enabled = mail_service._env_sender()
    if enabled and address:
        return SmtpAccount(mail_service.env_config(), name, address, check_host=False)
    return None


async def _read_context(session_factory: async_sessionmaker[AsyncSession], jobs: list[Job]) -> Context:
    ctx = Context()
    async with session_factory() as session:
        for org_id, channel in {(j.organization_id, j.channel_type) for j in jobs}:
            sender_cls = registry.sender_class(channel)
            if sender_cls is None:
                continue
            if channel == "email":
                try:
                    account = await _smtp_account(session, org_id)
                except EncryptionUnavailableError:
                    account = None
                if account is not None:
                    ctx.configs[(org_id, channel)] = ChannelConfig(extra=account)
                continue
            if sender_cls.built_in:
                ctx.configs[(org_id, channel)] = ChannelConfig()
                continue
            row = (
                await session.execute(
                    select(NotificationChannel).where(
                        NotificationChannel.organization_id == org_id,
                        NotificationChannel.channel_type == channel,
                        NotificationChannel.status == "active",
                    )
                )
            ).scalars().first()
            if row is not None:
                config = _config_from_row(row)
                if channel in PHONE_CHANNELS:
                    config = replace(config, phone_country_code=await notification_defaults.phone_country_code(session, org_id))
                ctx.configs[(org_id, channel)] = config

        for org_id in {j.organization_id for j in jobs}:
            org_jobs = [j for j in jobs if j.organization_id == org_id]
            channels = {j.channel_type for j in org_jobs}
            events = {j.event_type for j in org_jobs} | {template_service.DEFAULT_CODE}
            rows = (
                await session.execute(
                    select(NotificationTemplate)
                    .where(
                        NotificationTemplate.organization_id == org_id,
                        NotificationTemplate.code.in_(events),
                        NotificationTemplate.channel_type.in_(channels),
                        NotificationTemplate.locale == DEFAULT_LOCALE,
                        NotificationTemplate.status == "active",
                    )
                    .order_by(NotificationTemplate.version_no)
                )
            ).scalars().all()
            for template in rows:  # the highest version wins
                ctx.templates[(org_id, template.code, template.channel_type)] = template
    return ctx


def _config_from_row(row: NotificationChannel) -> ChannelConfig:
    credentials: dict[str, str] = {}
    if row.credentials_encrypted:
        credentials = crypto.load_json(row.credentials_encrypted)
    return ChannelConfig(
        provider=row.provider, sender_identity=row.sender_identity, credentials=credentials, channel_id=row.id
    )


# ── one delivery ───────────────────────────────────────────────────────────────────


def render_for(job: Job, channel: str, ctx: Context) -> Rendered:
    """
    The template for this event and channel, or else (SMS, WhatsApp) the channel's default template, or
    else the event's own title and body. A template registered with the provider brings its ID and the
    values for its variables, each on one line.
    """
    values = renderer.event_values(job.data, title=job.title, body=job.body, customer=job.customer)
    template = ctx.templates.get((job.organization_id, job.event_type, channel))
    if template is None and channel in template_service.TEMPLATE_CHANNELS:
        template = ctx.templates.get((job.organization_id, template_service.DEFAULT_CODE, channel))
    provider_template_id: Optional[str] = None
    template_values: tuple[str, ...] = ()
    if template is not None and template.provider_template_id:
        provider_template_id = template.provider_template_id
        template_values = tuple(
            renderer.one_line(renderer.render(v, values)) for v in (template_service.values_of(template) or ["{{title}}"])
        )
    if template is not None:
        subject = renderer.render_subject(template.subject, values) if template.subject else renderer.one_line(job.title)
        text = renderer.render(template.body, values)
    else:
        subject = renderer.one_line(job.title)
        text = job.body or job.title
        if channel in ("sms", "whatsapp") and job.body:
            text = f"{job.title}\n{job.body}"
    html = mail_service.text_to_html(text) if channel == "email" else None
    return Rendered(
        subject=subject, text=text, html=html, provider_template_id=provider_template_id, template_values=template_values
    )


def _recipient(job: Job, staff: dict[uuid.UUID, Recipient]) -> Optional[Recipient]:
    if job.recipient_type == "customer":
        c = job.customer
        return Recipient(type="customer", name=c.get("name"), email=c.get("email"), phone=c.get("phone"))
    return staff.get(job.user_id) if job.user_id else None


@dataclass(frozen=True)
class Prepared:
    job: Job
    sender: ChannelSender
    address: str  # in the form the provider takes


def _prepare(
    job: Job, ctx: Context, staff: dict[uuid.UUID, Recipient], identity_down: bool, now: datetime
) -> Prepared | Outcome:
    """Everything that can be decided without the network: is it stale, is the channel set up, where does it go."""
    if now - job.notification_created_at > STALE_AFTER:
        return Outcome(FAILED, FAIL_STALE, final_failure_is_fallback=False)
    sender_cls = registry.sender_class(job.channel_type)
    if sender_cls is None:
        return Outcome(SKIPPED, SKIP_NO_SENDER)
    config = ctx.configs.get((job.organization_id, job.channel_type))
    if config is None:
        return Outcome(SKIPPED, SKIP_NO_CHANNEL)
    sender = sender_cls(config)

    address = job.address
    if not address:
        if job.recipient_type == "user" and identity_down:
            return Outcome(PENDING, "Identity couldn't give the person's contact details")
        recipient = _recipient(job, staff)
        address = (sender.address_for(recipient) if recipient else None) or ""
        if not address:
            return Outcome(SKIPPED, SKIP_NO_ADDRESS)
    usable = sender.normalize_address(address)
    if usable is None:
        return Outcome(SKIPPED, sender.bad_address_reason, address=address)
    return Prepared(job, sender, usable)


async def _suppressed(
    session_factory: async_sessionmaker[AsyncSession], prepared: list[Prepared]
) -> set[tuple[uuid.UUID, str, str]]:
    """Which of these addresses are on the organization's suppression list for their channel."""
    found: set[tuple[uuid.UUID, str, str]] = set()
    wanted: dict[tuple[uuid.UUID, str], set[str]] = {}
    for item in prepared:
        wanted.setdefault((item.job.organization_id, item.job.channel_type), set()).add(item.address.lower())
    if not wanted:
        return found
    async with session_factory() as session:
        for (org_id, channel), addresses in wanted.items():
            rows = (
                await session.execute(
                    select(Suppression.address).where(
                        Suppression.organization_id == org_id,
                        Suppression.channel_type == channel,
                        func.lower(Suppression.address).in_(addresses),
                    )
                )
            ).scalars().all()
            found |= {(org_id, channel, address.lower()) for address in rows}
    return found


async def _send_one(item: Prepared, ctx: Context) -> Outcome:
    job = item.job
    delivery = OutboundDelivery(
        id=job.delivery_id, organization_id=job.organization_id, notification_id=job.notification_id,
        channel_type=job.channel_type, address=item.address, recipient_type=job.recipient_type,
        event_type=job.event_type, title=job.title, body=job.body, action_url=job.action_url,
        user_id=job.user_id, data=job.data,
    )
    result = await item.sender.send(delivery, render_for(job, job.channel_type, ctx))
    return _outcome_of(result, job, item.sender, item.address)


def _outcome_of(result: SendResult, job: Job, sender: ChannelSender, address: str) -> Outcome:
    response = {**result.response, **({"error": result.error} if result.error else {})}
    if result.ok:
        return Outcome(SENT, address=address, provider_message_id=result.provider_message_id, attempted=True,
                       success=True, response=response)
    if result.error == sender.bad_address_reason:
        return Outcome(SKIPPED, result.error, address=address)
    if result.retryable and job.attempts + 1 < MAX_ATTEMPTS:
        return Outcome(PENDING, result.error, address=address, attempted=True, response=response)
    return Outcome(FAILED, result.error, address=address, attempted=True, response=response)


# ── record ─────────────────────────────────────────────────────────────────────────


async def _record(session: AsyncSession, job: Job, outcome: Outcome, now: datetime) -> None:
    values: dict[str, Any] = {"last_error": outcome.error}
    if outcome.address is not None:
        values["address"] = outcome.address[:255]
    attempts = job.attempts + (1 if outcome.attempted else 0)
    values["attempts"] = attempts
    if outcome.status == PENDING:
        values.update(status=PENDING, scheduled_at=now + retry_wait(max(attempts, 1)))
    else:
        values.update(status=outcome.status, scheduled_at=None)
        if outcome.status == SENT:
            values.update(sent_at=now, provider_message_id=outcome.provider_message_id)
    await session.execute(update(Delivery).where(Delivery.id == job.delivery_id).values(**values))
    if outcome.attempted:
        session.add(
            DeliveryAttempt(
                delivery_id=job.delivery_id, attempt_no=attempts, attempted_at=now, success=outcome.success,
                provider_response=outcome.response or None,
            )
        )
    if outcome.status in (SKIPPED, FAILED) and outcome.final_failure_is_fallback:
        await _add_fallback(session, job, now)


async def _add_fallback(session: AsyncSession, job: Job, now: datetime) -> None:
    """A delivery that went nowhere is tried once on the event's fallback channel, if the setting names one."""
    if job.fallback_of_id is not None:
        return
    setting = await notification_settings.effective_setting(session, job.organization_id, job.event_type)
    channel = setting.fallback_channel
    if not channel or channel == job.channel_type or registry.sender_class(channel) is None:
        return
    same_person = [Delivery.notification_id == job.notification_id, Delivery.channel_type == channel]
    same_person.append(Delivery.user_id == job.user_id if job.user_id else Delivery.recipient_type == "customer")
    if (await session.execute(select(Delivery.id).where(*same_person))).first() is not None:
        return
    if channel == IN_APP:
        if job.user_id is None:
            return  # a customer has no inbox
        session.add(
            InboxItem(
                user_id=job.user_id, notification_id=job.notification_id, title=job.title, body=job.body,
                action_url=job.action_url, event_type=job.event_type,
            )
        )
        session.add(
            Delivery(
                notification_id=job.notification_id, user_id=job.user_id, recipient_type="user", address=str(job.user_id),
                channel_type=IN_APP, status="delivered", sent_at=now, delivered_at=now, fallback_of_id=job.delivery_id,
            )
        )
        return
    session.add(
        Delivery(
            notification_id=job.notification_id, user_id=job.user_id, recipient_type=job.recipient_type, address="",
            channel_type=channel, status=PENDING, fallback_of_id=job.delivery_id,
        )
    )


# ── a run ──────────────────────────────────────────────────────────────────────────


async def _staff_contacts(
    contacts: Contacts, jobs: list[Job]
) -> tuple[dict[uuid.UUID, Recipient], bool]:
    """Contact details for the staff deliveries that have no address yet. The flag: identity could not answer."""
    staff: dict[uuid.UUID, Recipient] = {}
    wanted: dict[uuid.UUID, set[uuid.UUID]] = {}
    for job in jobs:
        if job.recipient_type == "user" and job.user_id and not job.address:
            wanted.setdefault(job.organization_id, set()).add(job.user_id)
    for org_id, user_ids in wanted.items():
        try:
            staff.update(await contacts.contacts(org_id, sorted(user_ids, key=str)))
        except PeopleDirectoryUnavailableError:
            return staff, True
    return staff, False


async def send_pending(
    session_factory: async_sessionmaker[AsyncSession], contacts: Contacts, now: Optional[datetime] = None
) -> int:
    """One run: sends the deliveries that are due and records how each went. Returns how many were sent."""
    now = now or datetime.now(timezone.utc)
    jobs = await _claim(session_factory, now)
    if not jobs:
        return 0
    ctx = await _read_context(session_factory, jobs)
    staff, identity_down = await _staff_contacts(contacts, jobs)
    decided: dict[uuid.UUID, Outcome] = {}
    prepared: list[Prepared] = []
    for job in jobs:
        step = _prepare(job, ctx, staff, identity_down, now)
        if isinstance(step, Outcome):
            decided[job.delivery_id] = step
        else:
            prepared.append(step)
    suppressed = await _suppressed(session_factory, prepared)
    for item in prepared:
        job = item.job
        if (job.organization_id, job.channel_type, item.address.lower()) in suppressed:
            decided[job.delivery_id] = Outcome(SKIPPED, SKIP_SUPPRESSED, address=item.address)
        else:
            decided[job.delivery_id] = await _send_one(item, ctx)
    outcomes = [(job, decided[job.delivery_id]) for job in jobs]
    async with session_factory() as session:
        for job, outcome in outcomes:
            await _record(session, job, outcome, now)
        await session.commit()
    failed = [(job.delivery_id, outcome.error) for job, outcome in outcomes if outcome.status == FAILED]
    if failed:
        logger.warning("Deliveries given up: %s", failed)
    return sum(1 for _, outcome in outcomes if outcome.status == SENT)


# ── clean-up ───────────────────────────────────────────────────────────────────────


async def _delete_skipped(session_factory: async_sessionmaker[AsyncSession], now: datetime) -> int:
    """
    Notifications that went nowhere because the event was off or no channel was chosen are of no use
    after SKIPPED_KEPT (the log shows why a notice never went out for that long). Their deliveries
    and attempts go with them. "No recipients to send to" is kept: it can mean a producer's mistake.
    """
    removed = 0
    for _ in range(CLEANUP_CHUNKS_PER_RUN):
        async with session_factory() as session:
            ids = list(
                (
                    await session.execute(
                        select(Notification.id)
                        .where(
                            Notification.skipped_reason.in_(SKIPPED_REASONS_CLEARED),
                            Notification.created_at < now - SKIPPED_KEPT,
                        )
                        .limit(CLEANUP_CHUNK)
                    )
                ).scalars().all()
            )
            if not ids:
                break
            delivery_ids = select(Delivery.id).where(Delivery.notification_id.in_(ids))
            await session.execute(delete(DeliveryAttempt).where(DeliveryAttempt.delivery_id.in_(delivery_ids)))
            await session.execute(delete(Delivery).where(Delivery.notification_id.in_(ids)))
            await session.execute(delete(InboxItem).where(InboxItem.notification_id.in_(ids)))
            await session.execute(delete(Notification).where(Notification.id.in_(ids)))
            await session.commit()
            removed += len(ids)
    return removed


async def clean_up(session_factory: async_sessionmaker[AsyncSession], now: Optional[datetime] = None) -> tuple[int, int]:
    """
    Clears the customer's contact details from notifications whose deliveries are all final (or that are
    30 days old), and deletes in-app delivery rows older than 90 days. Returns (notifications cleared,
    delivery rows deleted).
    """
    now = now or datetime.now(timezone.utc)
    still_sending = exists().where(
        Delivery.notification_id == Notification.id, Delivery.status.in_((PENDING, SENDING))
    )
    async with session_factory() as session:
        cleared = await session.execute(
            update(Notification)
            .where(
                Notification.customer.is_not(None),
                or_(~still_sending, Notification.created_at < now - CUSTOMER_DATA_KEPT),
            )
            .values(customer=null())
        )
        await session.commit()

    await _delete_skipped(session_factory, now)

    removed = 0
    cutoff = now - IN_APP_ROWS_KEPT
    for _ in range(CLEANUP_CHUNKS_PER_RUN):
        async with session_factory() as session:
            ids = list(
                (
                    await session.execute(
                        select(Delivery.id)
                        .join(Notification, Notification.id == Delivery.notification_id)
                        .where(Delivery.channel_type == IN_APP, Notification.created_at < cutoff)
                        .limit(CLEANUP_CHUNK)
                    )
                ).scalars().all()
            )
            if not ids:
                break
            await session.execute(delete(DeliveryAttempt).where(DeliveryAttempt.delivery_id.in_(ids)))
            await session.execute(delete(Delivery).where(Delivery.id.in_(ids)))
            await session.commit()
            removed += len(ids)
    return cleared.rowcount or 0, removed


# ── the loop ───────────────────────────────────────────────────────────────────────


async def run_worker(session_factory: async_sessionmaker[AsyncSession], contacts: Contacts, interval_seconds: int) -> None:
    logger.info("Channel worker on: sending deliveries every %d s", interval_seconds)
    last_cleanup: Optional[datetime] = None
    while True:
        try:
            await send_pending(session_factory, contacts)
            now = datetime.now(timezone.utc)
            if last_cleanup is None or now - last_cleanup >= CLEANUP_EVERY:
                last_cleanup = now
                await clean_up(session_factory, now)
        except SQLAlchemyError as exc:
            # The database was unreachable this time: the work waits for the next run.
            logger.warning("Channel worker run skipped: %s", exc)
        await asyncio.sleep(interval_seconds)


def _report_stopped(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.error("Channel worker stopped", exc_info=task.exception())


def start_worker(session_factory: async_sessionmaker[AsyncSession], contacts: Contacts, interval_seconds: int) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(run_worker(session_factory, contacts, interval_seconds))
    task.add_done_callback(_report_stopped)
    return task
