"""
Subscription renewal reminders (Money plan phase 5, step 5.6).

Checks all active subscriptions with a `renewal_date` (including tracked-only `billing = "none"`),
claims each renewal date with a conditional UPDATE so two servers never remind twice, sends an
notification through Communication (when switched on), and queues a linked renewal task to
Delivery through Money's outbox using `finance.subscription:` link keys so they never clash with
old Revenue tasks.
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import logging
from typing import Optional
import uuid

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.customer import Customer
from models.finance import FinanceSettings
from models.recurring import Subscription
from models.vendor import Vendor
from services.notification_client import notification_client
from services.outbox_worker import DELIVERY_LINKED_TASK_UPSERT, queue_event

logger = logging.getLogger("finance.subscription_reminders")

EVENT_TYPE = "finance.subscription.renewal_due.v1"
DEFAULT_REMINDER_DAYS = 30
MAX_REMINDER_DAYS = 365
URGENT_WITHIN_DAYS = 7


@dataclass(frozen=True)
class RenewalDue:
    organization_id: uuid.UUID
    subscription_id: uuid.UUID
    customer_id: uuid.UUID
    customer_name: str
    owner_user_id: Optional[uuid.UUID]
    name: str
    vendor_name: Optional[str]
    renewal_date: date
    auto_renew: bool


def subscription_renewal_link_key(subscription_id: uuid.UUID, renewal_date: date) -> str:
    return f"finance.subscription:{subscription_id}:renewal:{renewal_date.isoformat()}"


async def claim_due_renewals(
    session: AsyncSession,
    *,
    today: Optional[date] = None,
) -> list[RenewalDue]:
    """Claim active subscriptions renewing within their reminder window (per-row or org setting)."""
    today = today or date.today()
    rows = (
        await session.execute(
            select(
                Subscription,
                Customer.name,
                Customer.owner_user_id,
                Vendor.name,
                FinanceSettings.subscription_reminder_days,
            )
            .join(Customer, Customer.id == Subscription.customer_id)
            .outerjoin(Vendor, Vendor.id == Subscription.vendor_id)
            .outerjoin(FinanceSettings, FinanceSettings.organization_id == Subscription.organization_id)
            .where(
                Subscription.status == "active",
                Subscription.renewal_date.is_not(None),
                Subscription.renewal_date >= today,
                Subscription.renewal_date <= today + timedelta(days=MAX_REMINDER_DAYS),
                or_(
                    Subscription.renewal_reminded_for.is_(None),
                    Subscription.renewal_reminded_for != Subscription.renewal_date,
                ),
            )
        )
    ).all()

    claimed: list[RenewalDue] = []
    for sub, customer_name, customer_owner_id, vendor_name, org_days in rows:
        days = sub.reminder_days if sub.reminder_days is not None else (
            org_days if org_days is not None else DEFAULT_REMINDER_DAYS
        )
        if days <= 0 or sub.renewal_date > today + timedelta(days=days):
            continue
        result = await session.execute(
            update(Subscription)
            .where(
                Subscription.id == sub.id,
                Subscription.renewal_date == sub.renewal_date,
                or_(
                    Subscription.renewal_reminded_for.is_(None),
                    Subscription.renewal_reminded_for != sub.renewal_date,
                ),
            )
            .values(renewal_reminded_for=sub.renewal_date)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            continue
        owner_id = sub.owner_user_id or customer_owner_id
        due = RenewalDue(
            organization_id=sub.organization_id,
            subscription_id=sub.id,
            customer_id=sub.customer_id,
            customer_name=customer_name,
            owner_user_id=owner_id,
            name=sub.name,
            vendor_name=vendor_name,
            renewal_date=sub.renewal_date,
            auto_renew=sub.auto_renew,
        )
        claimed.append(due)

        due_day = max(today, sub.renewal_date - timedelta(days=7))
        due_at = datetime.combine(due_day, time(17, 0), tzinfo=timezone.utc)
        how = "It renews automatically." if sub.auto_renew else "It has to be renewed by hand."
        provider_part = f"{vendor_name} · " if vendor_name else ""
        task_payload = {
            "organization_id": str(sub.organization_id),
            "link_key": subscription_renewal_link_key(sub.id, sub.renewal_date),
            "event_key": "finance.subscription.renewal",
            "title": f"Renew {sub.name} for {customer_name}"[:255],
            "task_type_code": "task",
            "subject": {"type": "finance.subscription", "id": str(sub.id)},
            "assignee_rule": {"type": "record_owner"},
            "due_at": due_at.isoformat(),
            "description": f"{provider_part}renews on {sub.renewal_date.isoformat()}. {how}",
        }
        if owner_id is not None:
            task_payload["assignee_user_id"] = str(owner_id)
        queue_event(
            session,
            sub.organization_id,
            event_type=DELIVERY_LINKED_TASK_UPSERT,
            aggregate_type="finance.subscription",
            aggregate_id=sub.id,
            payload=task_payload,
        )
    return claimed


def _tell_owner(due: RenewalDue, today: date) -> None:
    days_left = (due.renewal_date - today).days
    when = "today" if days_left == 0 else f"in {days_left} day{'s' if days_left != 1 else ''}"
    how = "It renews automatically." if due.auto_renew else "It has to be renewed by hand."
    provider_part = f"{due.vendor_name} · " if due.vendor_name else ""
    url = f"/subscriptions/{due.subscription_id}"
    notification_client.notify(
        due.organization_id,
        [],
        roles={"owner": [due.owner_user_id]},
        event_type=EVENT_TYPE,
        title=f"{due.name} for {due.customer_name} renews {when}",
        body=f"{provider_part}renews on {due.renewal_date.isoformat()}. {how}",
        action_url=url,
        subject_type="finance.subscription",
        subject_id=due.subscription_id,
        urgency="high" if days_left <= URGENT_WITHIN_DAYS else "normal",
        data={
            "customer_name": due.customer_name, "service_name": due.name, "provider_name": due.vendor_name,
            "renewal_date": due.renewal_date.isoformat(), "link": url,
        },
    )


async def remind_due_subscriptions(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    today: Optional[date] = None,
) -> int:
    run_date = today or date.today()
    async with session_factory() as session:
        claimed = await claim_due_renewals(session, today=run_date)
        await session.commit()
    for due in claimed:
        _tell_owner(due, run_date)
    if claimed:
        logger.info("Claimed %d subscription renewal reminders", len(claimed))
    return len(claimed)
