"""Tests for Money subscription renewal reminders and linked task outbox queueing (step 5.6)."""
from datetime import date, timedelta
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.customer import Customer
from models.finance import FinanceSettings
from models.outbox import Outbox
from models.recurring import Subscription
from services.outbox_worker import DELIVERY_LINKED_TASK_UPSERT
from services.subscription_reminders import (
    remind_due_subscriptions,
    subscription_renewal_link_key,
)
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio


async def test_renewal_reminders_claim_once_and_respect_org_and_row_window(test_engine):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    today = date(2026, 6, 1)
    cid = uuid.uuid4()
    s_due = uuid.uuid4()
    s_far = uuid.uuid4()
    s_override = uuid.uuid4()

    async with factory() as session:
        session.add(FinanceSettings(organization_id=TEST_ORG_ID, subscription_reminder_days=15))
        session.add(Customer(
            id=cid, organization_id=TEST_ORG_ID, code="C-REM", name="Acme",
            country="IN", status="active", owner_user_id=TEST_USER_ID,
        ))
        session.add_all([
            # Tracked-only (billing=none) still gets reminded.
            Subscription(
                id=s_due, organization_id=TEST_ORG_ID, customer_id=cid, source="client_service",
                billing="none", name="acme.com", period="year", status="active",
                renewal_date=today + timedelta(days=10), auto_renew=False,
            ),
            # Outside org's 15-day window.
            Subscription(
                id=s_far, organization_id=TEST_ORG_ID, customer_id=cid, source="manual",
                billing="none", name="Far renewal", period="year", status="active",
                renewal_date=today + timedelta(days=40), auto_renew=True,
            ),
            # Per-row reminder_days=60 overrides org's 15-day window.
            Subscription(
                id=s_override, organization_id=TEST_ORG_ID, customer_id=cid, source="manual",
                billing="none", name="Early notice", period="year", status="active",
                renewal_date=today + timedelta(days=45), reminder_days=60, auto_renew=False,
            ),
        ])
        await session.commit()

    count = await remind_due_subscriptions(factory, today=today)
    assert count == 2

    # Second run claims nothing (already reminded for that renewal date).
    assert await remind_due_subscriptions(factory, today=today) == 0

    async with factory() as session:
        tasks = (await session.execute(
            select(Outbox).where(Outbox.event_type == DELIVERY_LINKED_TASK_UPSERT)
        )).scalars().all()
        assert len(tasks) == 2
        keys = {t.payload["link_key"] for t in tasks}
        assert keys == {
            subscription_renewal_link_key(s_due, today + timedelta(days=10)),
            subscription_renewal_link_key(s_override, today + timedelta(days=45)),
        }
        assert all(k.startswith("finance.subscription:") for k in keys)

        # Updating renewal_date allows reminding again.
        sub = await session.get(Subscription, s_due)
        sub.renewal_date = today + timedelta(days=12)
        await session.commit()

    assert await remind_due_subscriptions(factory, today=today) == 1
