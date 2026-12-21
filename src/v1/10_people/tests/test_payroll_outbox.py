"""Tests for People payroll outbox relay to Money (Money plan step 4.11)."""
from datetime import datetime, timezone
import json
import uuid

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.platform import Outbox
from services.outbox_tasks import FINANCE_PAYROLL_PATH, PAYROLL_DISBURSED_EVENT, relay_pending
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio


async def test_relay_sends_payroll_disbursed_to_money(test_engine):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    run_id = uuid.uuid4()
    captured: list[tuple[str, dict]] = []

    def finance_handler(req: httpx.Request) -> httpx.Response:
        captured.append((req.url.path, json.loads(req.content.decode())))
        return httpx.Response(201, json=[])

    def delivery_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    async with factory() as session:
        session.add(Outbox(
            organization_id=TEST_ORG_ID,
            aggregate_type="payroll_run",
            aggregate_id=run_id,
            event_type=PAYROLL_DISBURSED_EVENT,
            payload={
                "run_id": str(run_id),
                "organization_id": str(TEST_ORG_ID),
                "year": 2026,
                "month": 11,
                "disbursed_date": "2026-12-02",
                "total_gross": "50000.00",
                "reimbursements_by_category": {"travel": "1000.00"},
                "total_bonus": "0.00",
                "total_pf": "1800.00",
                "total_pt": "200.00",
                "total_tds": "2000.00",
                "total_net": "46000.00",
            },
        ))
        await session.commit()

    async with httpx.AsyncClient(base_url="http://delivery.test", transport=httpx.MockTransport(delivery_handler)) as d_http, \
               httpx.AsyncClient(base_url="http://finance.test", transport=httpx.MockTransport(finance_handler)) as f_http:
        res = await relay_pending(
            factory, d_http, "tok", now=datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc), finance_http=f_http
        )

    assert res == {"sent": 1, "deferred": 0}
    assert len(captured) == 1
    assert captured[0][0] == FINANCE_PAYROLL_PATH
    assert captured[0][1]["run_id"] == str(run_id)
    assert captured[0][1]["total_tds"] == "2000.00"
