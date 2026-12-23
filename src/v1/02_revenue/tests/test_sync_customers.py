"""Tests for sync_customers (Money plan phase 2, I.2 / 2.2): report sends nothing, apply sends once, repeat is a no-op."""
import uuid

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from models.client import Client
from services.customer_sync_cli import sync_customers
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

OTHER_ORG_ID = uuid.uuid4()


async def test_report_sends_nothing_apply_sends_once_and_repeat_sends_nothing(test_engine, fake_finance):
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    async with factory() as session:
        c1 = Client(
            organization_id=TEST_ORG_ID, code="C-1", name="Acme", legal_name="Acme Pvt Ltd",
            client_type="company", owner_user_id=TEST_USER_ID, version=2,
        )
        c2 = Client(
            organization_id=TEST_ORG_ID, code="C-2", name="Globex", legal_name="Globex Ltd",
            client_type="company", owner_user_id=TEST_USER_ID, version=1,
        )
        c_other = Client(
            organization_id=OTHER_ORG_ID, code="C-3", name="Other", legal_name="Other Ltd",
            client_type="company", owner_user_id=TEST_USER_ID, version=1,
        )
        session.add_all([c1, c2, c_other])
        await session.commit()

    # 1. Report-only sends nothing.
    report = await sync_customers(factory, fake_finance, organization_id=TEST_ORG_ID, apply=False)
    assert len(report.orgs) == 1
    org = report.orgs[0]
    assert (org.total, org.already_current, org.would_send, org.sent) == (2, 0, 2, 0)
    assert fake_finance.synced_customers == []

    # 2. Apply sends each client in the org once.
    applied = await sync_customers(factory, fake_finance, organization_id=TEST_ORG_ID, apply=True)
    org = applied.orgs[0]
    assert (org.total, org.already_current, org.would_send, org.sent) == (2, 0, 2, 2)
    assert {row["id"] for row in fake_finance.synced_customers} == {str(c1.id), str(c2.id)}
    assert str(c_other.id) not in fake_finance.customers

    # 3. Second run sees both clients already current and sends nothing.
    fake_finance.synced_customers.clear()
    repeat = await sync_customers(factory, fake_finance, organization_id=TEST_ORG_ID, apply=True)
    org = repeat.orgs[0]
    assert (org.total, org.already_current, org.would_send, org.sent) == (2, 2, 0, 0)
    assert fake_finance.synced_customers == []

    # 4. Bumping a client version sends only that client.
    async with factory() as session:
        stored = await session.get(Client, c1.id)
        stored.version = 3
        await session.commit()
    bumped = await sync_customers(factory, fake_finance, organization_id=TEST_ORG_ID, apply=True)
    org = bumped.orgs[0]
    assert (org.total, org.already_current, org.would_send, org.sent) == (2, 1, 1, 1)
    assert [row["id"] for row in fake_finance.synced_customers] == [str(c1.id)]
