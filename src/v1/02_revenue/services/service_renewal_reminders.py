"""
Reminders to a client's owner that one of the client's outside services (a domain, an insurance
policy, a telecom line...) renews soon. A background loop checks every interval; each renewal date
is claimed with a conditional update before anyone is told, so two servers never remind twice.
"""

import asyncio
from dataclasses import dataclass
from datetime import date, timedelta
import logging
import uuid
from typing import Optional

from sqlalchemy import or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from database.session import async_session_factory
from models.client import Client
from models.client_service import ClientServiceRecord, ServiceProvider
from services.identity_client import Actor
from services.notification_client import NotificationClient

logger = logging.getLogger("revenue.service_renewals")

EVENT_TYPE = "revenue.client_service.renewal_due.v1"
# Within this many days the reminder is marked high urgency.
URGENT_WITHIN_DAYS = 7
# Nobody's user id: reminders come from the system, so the owner is never left out as "the actor".
SYSTEM_USER_ID = uuid.UUID(int=0)


@dataclass(frozen=True)
class RenewalDue:
    organization_id: uuid.UUID
    service_id: uuid.UUID
    client_id: uuid.UUID
    client_name: str
    owner_user_id: uuid.UUID
    service_name: str
    provider_name: str
    renewal_date: date
    auto_renew: bool


async def claim_due_renewals(session: AsyncSession, within_days: int, today: Optional[date] = None) -> list[RenewalDue]:
    """
    Active services renewing between today and `within_days` from now whose owner was not yet
    reminded about that renewal date. Each is marked reminded here; the caller commits, then tells.
    """
    today = today or date.today()
    candidates = (
        await session.execute(
            select(ClientServiceRecord, Client.name, Client.owner_user_id, ServiceProvider.name)
            .join(Client, Client.id == ClientServiceRecord.client_id)
            .join(ServiceProvider, ServiceProvider.id == ClientServiceRecord.provider_id)
            .where(
                ClientServiceRecord.status == "active",
                ClientServiceRecord.renewal_date.is_not(None),
                ClientServiceRecord.renewal_date >= today,
                ClientServiceRecord.renewal_date <= today + timedelta(days=within_days),
                or_(
                    ClientServiceRecord.renewal_reminded_for.is_(None),
                    ClientServiceRecord.renewal_reminded_for != ClientServiceRecord.renewal_date,
                ),
            )
        )
    ).all()
    claimed = []
    for record, client_name, owner_user_id, provider_name in candidates:
        result = await session.execute(
            update(ClientServiceRecord)
            .where(
                ClientServiceRecord.id == record.id,
                ClientServiceRecord.renewal_date == record.renewal_date,
                or_(
                    ClientServiceRecord.renewal_reminded_for.is_(None),
                    ClientServiceRecord.renewal_reminded_for != record.renewal_date,
                ),
            )
            .values(renewal_reminded_for=record.renewal_date)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            continue  # another server claimed it, or the record just changed
        claimed.append(RenewalDue(
            organization_id=record.organization_id, service_id=record.id, client_id=record.client_id,
            client_name=client_name, owner_user_id=owner_user_id, service_name=record.name,
            provider_name=provider_name, renewal_date=record.renewal_date, auto_renew=record.auto_renew,
        ))
    return claimed


def tell_owner(notifications: NotificationClient, due: RenewalDue, today: Optional[date] = None) -> None:
    days_left = (due.renewal_date - (today or date.today())).days
    when = "today" if days_left == 0 else f"in {days_left} day{'s' if days_left != 1 else ''}"
    how = "It renews automatically." if due.auto_renew else "It has to be renewed by hand."
    system = Actor(user_id=SYSTEM_USER_ID, organization_id=due.organization_id, user_type="system", name="FBOS")
    notifications.notify(
        system,
        [],
        roles={"owner": [due.owner_user_id]},
        event_type=EVENT_TYPE,
        title=f"{due.service_name} for {due.client_name} renews {when}",
        body=f"{due.provider_name} · renews on {due.renewal_date.isoformat()}. {how}",
        action_url=f"/customers/{due.client_id}",
        subject_type="client_service",
        subject_id=due.service_id,
        urgency="high" if days_left <= URGENT_WITHIN_DAYS else "normal",
        data={
            "customer_name": due.client_name, "service_name": due.service_name, "provider_name": due.provider_name,
            "renewal_date": due.renewal_date.isoformat(), "link": f"/customers/{due.client_id}",
        },
    )


async def remind_once(notifications: NotificationClient, within_days: int) -> int:
    try:
        async with async_session_factory() as session:
            claimed = await claim_due_renewals(session, within_days)
            await session.commit()
    except SQLAlchemyError as exc:
        logger.warning("Service renewal reminders not checked: %s", exc)
        return 0
    for due in claimed:
        tell_owner(notifications, due)
    if claimed:
        logger.info("Reminded owners about %d service renewals", len(claimed))
    return len(claimed)


async def run_reminder_loop(notifications: NotificationClient, within_days: int, interval_seconds: int) -> None:
    while True:
        await remind_once(notifications, within_days)
        await asyncio.sleep(interval_seconds)


def _report_stopped_loop(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.error("Service renewal reminders stopped", exc_info=task.exception())


def start_reminder_loop(notifications: NotificationClient, within_days: int, interval_seconds: int) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(run_reminder_loop(notifications, within_days, interval_seconds))
    task.add_done_callback(_report_stopped_loop)
    return task
