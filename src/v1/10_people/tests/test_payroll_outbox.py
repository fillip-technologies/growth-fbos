"""Tests for People payroll outbox relay to Money (Money plan step 4.11, R4.1)."""
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.platform import Outbox
from models.worker import Worker
from schemas.payroll import PayrollRunCreate, SalaryStructureCreate
from services.outbox_tasks import FINANCE_PAYROLL_PATH, PAYROLL_DISBURSED_EVENT, relay_pending
from services.payroll_service import approve_payroll_run, calculate_payroll_run, create_salary_structure, disburse_payroll_run
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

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


async def test_relay_keeps_422_payroll_refusal_unpublished(test_engine):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    run_id = uuid.uuid4()
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)

    def finance_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"error": {"code": "PERIOD_CLOSED", "message": "Month is closed"}})

    def delivery_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    async with factory() as session:
        row = Outbox(
            organization_id=TEST_ORG_ID,
            aggregate_type="payroll_run",
            aggregate_id=run_id,
            event_type=PAYROLL_DISBURSED_EVENT,
            payload={"run_id": str(run_id), "organization_id": str(TEST_ORG_ID)},
        )
        session.add(row)
        await session.commit()
        row_id = row.id

    async with httpx.AsyncClient(base_url="http://delivery.test", transport=httpx.MockTransport(delivery_handler)) as d_http, \
               httpx.AsyncClient(base_url="http://finance.test", transport=httpx.MockTransport(finance_handler)) as f_http:
        res = await relay_pending(factory, d_http, "tok", now=now, finance_http=f_http)

    assert res == {"sent": 0, "deferred": 1}
    async with factory() as session:
        saved = await session.get(Outbox, row_id)
        assert saved.published_at is None
        assert "422" in (saved.last_error or "")
        assert "PERIOD_CLOSED" in (saved.last_error or "")
        assert saved.next_attempt_at is not None


async def test_late_joiner_deductions_capped_for_balanced_posting(test_engine):
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        worker = Worker(
            organization_id=TEST_ORG_ID,
            worker_code="EMP-LATE-1",
            first_name="Late",
            last_name="Joiner",
            work_email="late@example.com",
            designation="Engineer",
            employment_type="full_time",
            status="active",
            date_of_joining=date(2026, 11, 30),  # 1 payable day in a 30-day month
        )
        session.add(worker)
        await session.flush()

        await create_salary_structure(
            session,
            TEST_ORG_ID,
            SalaryStructureCreate(
                worker_id=worker.id,
                currency="INR",
                basic_salary=Decimal("30000.00"),
                hra=Decimal("0.00"),
                special_allowance=Decimal("0.00"),
                pf_deduction=Decimal("1800.00"),
                pt_deduction=Decimal("200.00"),
                tds_tax=Decimal("2000.00"),
                gross_monthly=Decimal("30000.00"),
                annual_ctc=Decimal("360000.00"),
                effective_from=date(2026, 11, 30),
                is_current=True,
            ),
        )
        run = await calculate_payroll_run(
            session, TEST_ORG_ID, TEST_USER_ID, PayrollRunCreate(year=2026, month=11)
        )
        assert len(run.payslips) == 1
        slip = run.payslips[0]
        # 1/30 of 30,000 = 1,000 gross; raw PF=60, PT=200, TDS=2000 -> total 2,260 > 1,000.
        # Capping reduces TDS first (2000 -> 740), leaving PF=60, PT=200, TDS=740, net=0.
        assert slip.pf_amount + slip.pt_amount + slip.tds_amount == slip.gross_earned - slip.net_payable
        assert slip.total_deductions == slip.gross_earned - slip.net_payable
        assert slip.net_payable == Decimal("0.00")
        assert slip.pf_amount == Decimal("60.00")
        assert slip.pt_amount == Decimal("200.00")
        assert slip.tds_amount == Decimal("740.00")

        await approve_payroll_run(session, TEST_ORG_ID, run.id, TEST_USER_ID)
        disbursed = await disburse_payroll_run(session, TEST_ORG_ID, run.id)
        await session.commit()
        assert disbursed.posting_status == "pending"

        outbox_row = (
            await session.execute(select(Outbox).where(Outbox.aggregate_id == run.id))
        ).scalar_one()
        p = outbox_row.payload
        assert (
            Decimal(p["total_net"]) + Decimal(p["total_pf"]) + Decimal(p["total_pt"]) + Decimal(p["total_tds"])
            == Decimal(p["total_gross"])
        )


async def test_posting_status_pending_on_transient_error_failed_on_4xx(test_engine):
    from models.payroll import PayrollRun
    from services.payroll_service import get_payroll_run

    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        run_net = PayrollRun(
            organization_id=TEST_ORG_ID, payroll_code="PR-NET", year=2026, month=9,
            total_workers=1, total_gross=Decimal("100.00"), total_net=Decimal("100.00"),
            total_deductions=Decimal("0.00"), status="disbursed",
        )
        run_ref = PayrollRun(
            organization_id=TEST_ORG_ID, payroll_code="PR-REF", year=2026, month=10,
            total_workers=1, total_gross=Decimal("100.00"), total_net=Decimal("100.00"),
            total_deductions=Decimal("0.00"), status="disbursed",
        )
        session.add_all([run_net, run_ref])
        await session.flush()
        session.add_all([
            Outbox(
                organization_id=TEST_ORG_ID, aggregate_type="payroll_run", aggregate_id=run_net.id,
                event_type=PAYROLL_DISBURSED_EVENT, payload={}, last_error="ConnectError: timeout",
            ),
            Outbox(
                organization_id=TEST_ORG_ID, aggregate_type="payroll_run", aggregate_id=run_ref.id,
                event_type=PAYROLL_DISBURSED_EVENT, payload={}, last_error='HTTP 422: {"code": "PERIOD_CLOSED"}',
            ),
        ])
        await session.commit()

        loaded_net = await get_payroll_run(session, TEST_ORG_ID, run_net.id)
        loaded_ref = await get_payroll_run(session, TEST_ORG_ID, run_ref.id)
        assert loaded_net.posting_status == "pending"
        assert loaded_net.posting_error is None
        assert loaded_ref.posting_status == "failed"
        assert "PERIOD_CLOSED" in (loaded_ref.posting_error or "")
