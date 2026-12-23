"""GET /invoices/summary and /payments/summary: the billing overview's numbers, permissions and org scope."""
import uuid
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from models.customer import Customer as Client
from models.invoice import Invoice
from models.payment import Payment
from services.summary_service import SummaryService
from tests.conftest import TEST_ORG_ID, TEST_SUPPLIER_GSTIN, TEST_USER_ID

BASE = "/api/finance/v1"
TODAY = date(2026, 11, 15)


def _client(org=TEST_ORG_ID, name="Acme") -> Client:
    return Client(id=uuid.uuid4(), organization_id=org, code=f"C-{uuid.uuid4().hex[:6]}", name=name, client_type="company")


def _invoice(client: Client, status: str, total: float, balance: float, due: date | None, issued: date | None, **extra) -> Invoice:
    return Invoice(
        organization_id=client.organization_id, client_id=client.id, doc_type=extra.pop("doc_type", "tax_invoice"),
        supplier_gstin=TEST_SUPPLIER_GSTIN, place_of_supply=extra.pop("place_of_supply", "29"), status=status, grand_total=total, balance_due=balance,
        due_date=due, issue_date=issued, **extra,
    )


@pytest.mark.asyncio
async def test_invoice_summary_outstanding_aging_months_and_top_balances(db_session: AsyncSession):
    acme, globex = _client(name="Acme"), _client(name="Globex")
    db_session.add_all([acme, globex])
    await db_session.flush()
    db_session.add_all([
        _invoice(acme, "issued", 1000, 1000, TODAY + timedelta(days=5), date(2026, 11, 1)),  # not yet due
        _invoice(acme, "overdue", 2000, 1500, TODAY - timedelta(days=10), date(2026, 10, 1)),  # 1-30 late
        _invoice(globex, "partially_paid", 4000, 3000, TODAY - timedelta(days=45), date(2026, 9, 1)),  # 31-60
        _invoice(globex, "overdue", 800, 800, TODAY - timedelta(days=120), date(2026, 6, 1)),  # 90+, before the window
        _invoice(acme, "paid", 500, 0, TODAY - timedelta(days=3), date(2026, 11, 2)),
        _invoice(acme, "draft", 900, 900, None, None),
        _invoice(acme, "issued", -300, 0, None, date(2026, 11, 3), doc_type="credit_note"),
    ])
    await db_session.commit()

    summary = await SummaryService.invoices(db_session, TEST_ORG_ID, months=3, today=TODAY)

    assert summary.outstanding.amount == 1000 + 1500 + 3000 + 800
    assert summary.overdue.amount == 1500 + 3000 + 800
    assert {a.key: (a.count, a.amount.amount) for a in summary.aging} == {
        "current": (1, 1000), "1_30": (1, 1500), "31_60": (1, 3000), "61_90": (0, 0), "90_plus": (1, 800),
    }
    statuses = {s.status: (s.count, s.total.amount) for s in summary.by_status}
    assert statuses["overdue"] == (2, 2800) and statuses["draft"] == (1, 900)
    # Credit notes are not sales.
    assert sum(s.count for s in summary.by_status) == 6
    # Drafts don't count as invoiced; the June invoice is before the 3-month window.
    assert [(m.month, m.count, m.amount.amount) for m in summary.invoiced_by_month] == [
        ("2026-09", 1, 4000), ("2026-10", 1, 2000), ("2026-11", 2, 1500),
    ]
    assert [(b.name, b.balance.amount) for b in summary.top_balances] == [("Globex", 3800), ("Acme", 2500)]


@pytest.mark.asyncio
async def test_payment_summary_collects_only_confirmed_money_per_month(db_session: AsyncSession):
    client = _client()
    db_session.add(client)
    await db_session.flush()
    for status, amount, method, received in [
        ("confirmed", 1000, "upi", datetime(2026, 11, 3, 10)),
        ("confirmed", 500, "bank_transfer", datetime(2026, 10, 20, 9)),
        ("partially_refunded", 200, "upi", datetime(2026, 10, 1, 9)),
        ("pending", 9999, "cheque", datetime(2026, 11, 4, 9)),
        ("failed", 9999, "card", datetime(2026, 11, 4, 9)),
    ]:
        db_session.add(Payment(
            organization_id=TEST_ORG_ID, client_id=client.id, receipt_no=f"R-{uuid.uuid4().hex[:6]}", amount=amount,
            method=method, status=status, recorded_by=TEST_USER_ID, received_at=received,
        ))
    await db_session.commit()

    summary = await SummaryService.payments(db_session, TEST_ORG_ID, months=2, today=TODAY)

    assert [(m.month, m.count, m.amount.amount) for m in summary.collected_by_month] == [("2026-10", 2, 700), ("2026-11", 1, 1000)]
    assert summary.collected.amount == 1700
    assert {b.key: b.count for b in summary.by_method} == {"upi": 2, "bank_transfer": 1}


@pytest.mark.asyncio
async def test_summary_routes_answer_and_serialize_money_as_strings(async_client):
    for path in ("/invoices/summary", "/payments/summary"):
        res = await async_client.get(f"{BASE}{path}")
        assert res.status_code == 200, path
    body = (await async_client.get(f"{BASE}/invoices/summary?months=2")).json()
    assert body["outstanding"] == {"amount": "0.00", "currency": "INR"}
    assert len(body["invoiced_by_month"]) == 2
    assert (await async_client.get(f"{BASE}/invoices/summary?months=0")).status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "code"), [("/invoices/summary", "revenue.invoice.read"), ("/payments/summary", "revenue.payment.read")])
async def test_each_summary_needs_its_resources_read_permission(client_as, path: str, code: str):
    unrelated = client_as("revenue.client.read")
    res = await unrelated.get(f"{BASE}{path}")
    assert res.status_code == 403
    assert res.json()["detail"]["meta"]["required_permission"] == code
    assert (await client_as(code).get(f"{BASE}{path}")).status_code == 200
