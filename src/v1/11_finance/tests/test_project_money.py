"""Whole-life money of projects: received, books costs and history costs (data import plan, step D)."""
from datetime import date, datetime
from decimal import Decimal
import uuid

import httpx
import pytest
from sqlalchemy import event

from main import app
from models.customer import Customer
from models.invoice import Invoice
from models.payment import Payment, PaymentAllocation, Refund
from services.project_money import Alloc, PaymentFacts, ProjectAsked, beyond_contract, shares, tally
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID, TEST_USER_ID
from tests.test_books_start import _inr, _key, category, set_start


D = Decimal
P1, P2, C1 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


def facts(funds, *, tag=None, allocs=(), refunds="0", currency="INR") -> PaymentFacts:
    return PaymentFacts(uuid.uuid4(), currency, tag, D(str(funds)), D(str(refunds)), tuple(allocs))


# --------------------------------------------------------------------------- the rule


def test_a_payment_tagged_here_and_allocated_to_its_invoice_counts_once():
    payment = facts(1000, tag=P1, allocs=[Alloc(D(600), P1, None)])
    assert shares(payment) == {P1: D(1000)}


def test_a_payment_tagged_here_but_allocated_to_another_projects_invoice_counts_there_only():
    payment = facts(1000, tag=P1, allocs=[Alloc(D(600), P2, None)])
    parts = shares(payment)
    assert parts[P1] == D(400) and parts[P2] == D(600) and sum(parts.values()) == D(1000)


def test_an_untagged_payment_gives_its_allocated_parts_and_leaves_the_rest_to_nobody():
    payment = facts(1000, allocs=[Alloc(D(300), P1, None), Alloc(D(200), None, C1)])
    parts = shares(payment)
    assert parts == {P1: D(300), ("contract", C1): D(200), None: D(500)}


def test_a_refund_takes_back_from_each_part_in_its_share():
    payment = facts(1000, tag=P1, allocs=[Alloc(D(600), P2, None)], refunds="100")
    parts = shares(payment)
    assert parts[P1] == D(360) and parts[P2] == D(540) and sum(parts.values()) == D(900)


def test_with_a_contract_only_the_tagged_part_billing_does_not_hold_is_beyond_it():
    # 1000 tagged to the project: 600 settled the contract's invoice (in billing), 400 sits unallocated.
    payment = facts(1000, tag=P1, allocs=[Alloc(D(600), None, C1)])
    assert beyond_contract(payment, P1, C1) == D(400)
    # an imported old payment is never allocated: all of it is beyond billing
    assert beyond_contract(facts(2500, tag=P1), P1, C1) == D(2500)
    # a payment tagged elsewhere is not this project's
    assert beyond_contract(facts(2500, tag=P2), P1, C1) == D(0)
    # the contract's invoice carrying the project too is still only counted by billing
    assert beyond_contract(facts(1000, tag=P1, allocs=[Alloc(D(600), P1, C1)]), P1, C1) == D(400)


def test_every_rupee_lands_once_across_projects_and_nobody():
    payments = [
        facts(1000, tag=P1, allocs=[Alloc(D(600), P2, None)], refunds="100"),
        facts(500, allocs=[Alloc(D(300), P1, None)]),
        facts(70, tag=P2, currency="USD"),
    ]
    received, _, unassigned = tally(payments, [ProjectAsked(P1), ProjectAsked(P2)])
    assert received[P1]["INR"] == D(360) + D(300)
    assert received[P2]["INR"] == D(540) and received[P2]["USD"] == D(70)
    assert unassigned["amounts"]["INR"] == D(200) and unassigned["count"] == 1
    assert sum(received[P1].values()) + sum(received[P2].values()) - D(70) + unassigned["amounts"]["INR"] == D(1500) - D(100)


# --------------------------------------------------------------------------- the service


async def ask(projects, *, include_costs=False, client_id=None, org=TEST_ORG_ID):
    body = {"organization_id": str(org), "projects": projects, "include_costs": include_costs}
    if client_id:
        body["client_id"] = str(client_id)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as internal:
        return await internal.post(f"{BASE}/internal/projects/money", json=body)


def project(pid, contract=None, members=()):
    return {"work_unit_id": str(pid), "contract_id": str(contract) if contract else None, "members": [str(m) for m in members]}


async def customer(db_session, org=TEST_ORG_ID) -> Customer:
    row = Customer(id=uuid.uuid4(), organization_id=org, code=f"C-{uuid.uuid4().hex[:6]}", name="Acme", status="active")
    db_session.add(row)
    await db_session.flush()
    return row


def payment_row(cust, amount, *, tag=None, status="confirmed", tds=0, currency="INR", history=False, org=TEST_ORG_ID,
                day=datetime(2026, 6, 1)) -> Payment:
    return Payment(
        id=uuid.uuid4(), organization_id=org, client_id=cust.id, receipt_no=f"R-{uuid.uuid4().hex[:8]}", amount=amount,
        currency=currency, method="bank_transfer", status=status, tds_amount=tds, work_unit_id=tag, history_only=history,
        recorded_by=TEST_USER_ID, received_at=day,
    )


def invoice_row(cust, project=None, contract=None) -> Invoice:
    return Invoice(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, doc_type="tax_invoice", invoice_no=f"I-{uuid.uuid4().hex[:6]}",
        client_id=cust.id, issue_date=date(2026, 5, 1), supplier_gstin="27AABCU9603R1ZM", place_of_supply="27",
        currency="INR", grand_total=5000, balance_due=0, status="paid", work_unit_id=project, contract_id=contract,
    )


@pytest.mark.asyncio
async def test_received_counts_tagged_allocated_history_tds_and_refunds_and_skips_the_rest(db_session, admin):
    cust = await customer(db_session)
    mine, other = uuid.uuid4(), uuid.uuid4()
    inv_mine, inv_other = invoice_row(cust, mine), invoice_row(cust, other)
    tagged = payment_row(cust, 1000, tag=mine, tds=100)  # 1100 with legacy TDS
    elsewhere = payment_row(cust, 800, tag=mine)  # 300 of it settles the other project's invoice
    untagged = payment_row(cust, 500)  # 200 settles my invoice, 40 TDS withheld on it
    old = payment_row(cust, 2500, tag=mine, history=True, day=datetime(2026, 1, 5))
    pending, failed = payment_row(cust, 9999, tag=mine, status="pending"), payment_row(cust, 9999, tag=mine, status="failed")
    refunded = payment_row(cust, 400, tag=mine, status="partially_refunded")
    db_session.add_all([
        inv_mine, inv_other, tagged, elsewhere, untagged, old, pending, failed, refunded,
        PaymentAllocation(payment_id=elsewhere.id, invoice_id=inv_other.id, amount=300, tds_amount=0),
        PaymentAllocation(payment_id=untagged.id, invoice_id=inv_mine.id, amount=200, tds_amount=40),
        PaymentAllocation(payment_id=tagged.id, invoice_id=inv_mine.id, amount=1000, tds_amount=0),  # tagged AND allocated
        Refund(payment_id=refunded.id, amount=100, status="processed"),
        Refund(payment_id=refunded.id, amount=999, status="failed"),
    ])
    await db_session.commit()

    res = await ask([project(mine), project(other)], client_id=cust.id)
    assert res.status_code == 200, res.text
    body = res.json()
    got = {row["work_unit_id"]: row for row in body["data"]}
    # mine: tagged 1100 + elsewhere 500 + untagged 240 + old 2500 + refunded 300
    assert got[str(mine)]["received"] == {"INR": "4640.00"}
    assert got[str(other)]["received"] == {"INR": "300.00"}
    assert got[str(mine)]["costs"] is None  # not asked
    # untagged: 500 - 200 allocated = 300 belongs to nobody
    assert body["unassigned_payments"] == {"count": 1, "amounts": {"INR": "300.00"}}


@pytest.mark.asyncio
async def test_a_payment_of_another_company_is_not_counted(db_session, admin):
    mine = uuid.uuid4()
    theirs = await customer(db_session, OTHER_ORG_ID)
    db_session.add(payment_row(theirs, 700, tag=mine, org=OTHER_ORG_ID))
    await db_session.commit()
    assert (await ask([project(mine)])).json()["data"][0]["received"] == {}
    assert (await ask([project(mine)], org=OTHER_ORG_ID)).json()["data"][0]["received"] == {"INR": "700.00"}


@pytest.mark.asyncio
async def test_other_currency_is_kept_apart(db_session, admin):
    cust, mine = await customer(db_session), uuid.uuid4()
    db_session.add_all([payment_row(cust, 100, tag=mine), payment_row(cust, 50, tag=mine, currency="USD")])
    await db_session.commit()
    assert (await ask([project(mine)])).json()["data"][0]["received"] == {"INR": "100.00", "USD": "50.00"}


@pytest.mark.asyncio
async def test_with_a_contract_beyond_contract_is_what_billing_does_not_hold(db_session, admin):
    cust, mine = await customer(db_session), uuid.uuid4()
    contract_invoice = invoice_row(cust, None, C1)
    allocated, old = payment_row(cust, 1000, tag=mine), payment_row(cust, 2500, tag=mine, history=True)
    db_session.add_all([contract_invoice, allocated, old,
                        PaymentAllocation(payment_id=allocated.id, invoice_id=contract_invoice.id, amount=600)])
    await db_session.commit()
    row = (await ask([project(mine, C1)])).json()["data"][0]
    assert row["received_beyond_contract"] == {"INR": "2900.00"}
    assert (await ask([project(mine)])).json()["data"][0]["received_beyond_contract"] == {}


@pytest.mark.asyncio
async def test_costs_books_history_pending_and_other_currency(async_client, delivery, crm, db_session):
    cust, mine = crm.add_customer("Acme"), delivery.add_project(None, "Site").id
    await set_start(async_client, "2026-04-01")
    cat = await category(async_client)

    async def spend(day, amount, **extra):
        res = await async_client.post(f"{BASE}/expenses", json={
            "category_id": cat, "description": "Cost", "amount": amount, "expense_date": day, "work_unit_id": str(mine),
            "payment_status": "unpaid", **extra,
        })
        assert res.status_code == 201, res.text
        return res.json()

    await spend("2026-05-10", "1000.00")  # posted
    await spend("2026-05-11", "250.00", payment_status="paid", paid_on="2026-05-11")  # paid and unpaid count alike
    await spend("2026-02-10", "400.00")  # history
    await spend("2026-02-11", "100.00", tax_amount="18.00", gst_split="none")  # history, tax not claimable
    await spend("2026-05-12", "70.00", currency="USD")  # the books can't take it
    await db_session.commit()

    row = (await ask([project(mine)], include_costs=True)).json()["data"][0]
    assert row["costs"]["books"] == "1250.00"
    assert row["costs"]["history"] == {"INR": "518.00"}
    assert "USD" in row["costs"]["outside_books_currencies"]


@pytest.mark.asyncio
async def test_a_pending_or_rejected_expense_is_no_cost_yet(async_client, db_session):
    from models.finance import Expense

    mine = uuid.uuid4()
    cat = await category(async_client)

    def row(status, history):
        return Expense(
            id=uuid.uuid4(), organization_id=TEST_ORG_ID, category_id=uuid.UUID(cat), description="Big", expense_date=date(2026, 2, 1),
            amount=Decimal("5000.00"), tax_amount=Decimal("0"), currency="INR", work_unit_id=mine, approval_status=status,
            history_only=history, created_by=TEST_USER_ID,
        )

    db_session.add_all([row("pending_approval", True), row("rejected", True), row("pending_approval", False), row("approved", True)])
    await db_session.commit()
    costs = (await ask([project(mine)], include_costs=True)).json()["data"][0]["costs"]
    assert costs["books"] == "0.00" and costs["history"] == {"INR": "5000.00"}


@pytest.mark.asyncio
async def test_payroll_never_carries_a_project(admin, db_session):
    from sqlalchemy import func, select

    from models.ledger import JournalEntry, JournalLine

    payload = {
        "run_id": str(uuid.uuid4()), "organization_id": str(TEST_ORG_ID), "year": 2026, "month": 11,
        "disbursed_date": "2026-12-02", "total_gross": "100000.00", "total_net": "90000.00", "total_tds": "10000.00",
    }
    assert (await admin.post(f"{BASE}/internal/payroll-postings", json=payload)).status_code == 201
    lines = await db_session.scalar(
        select(func.count()).select_from(JournalLine).join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .where(JournalEntry.source_service == "people", JournalLine.work_unit_id.is_not(None))
    )
    total = await db_session.scalar(
        select(func.count()).select_from(JournalLine).join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .where(JournalEntry.source_service == "people")
    )
    assert total > 0 and lines == 0  # so no salary can reach a project's books costs, and team cost cannot double it


@pytest.mark.asyncio
async def test_the_number_of_queries_does_not_depend_on_the_number_of_projects(db_session, test_engine, admin):
    cust = await customer(db_session)
    ids = [uuid.uuid4() for _ in range(40)]
    db_session.add_all([payment_row(cust, 10, tag=pid) for pid in ids])
    await db_session.commit()
    counts = []
    for chosen in (ids[:1], ids):
        seen = []

        def count(conn, cursor, statement, *args):
            seen.append(statement)

        event.listen(test_engine.sync_engine, "before_cursor_execute", count)
        try:
            res = await ask([project(i) for i in chosen], include_costs=True, client_id=cust.id)
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", count)
        assert res.status_code == 200
        counts.append(len(seen))
    assert counts[0] == counts[1], counts


@pytest.mark.asyncio
async def test_more_than_200_projects_are_refused(admin):
    res = await ask([project(uuid.uuid4()) for _ in range(201)])
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_an_unknown_body_field_is_refused(admin):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as internal:
        res = await internal.post(f"{BASE}/internal/projects/money", json={"organization_id": str(TEST_ORG_ID), "salary": 1})
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_the_route_needs_the_internal_token(admin, monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "internal_service_token", "s3cret")
    body = {"organization_id": str(TEST_ORG_ID), "projects": []}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as internal:
        url = f"{BASE}/internal/projects/money"
        assert (await internal.post(url, json=body)).status_code == 403
        assert (await internal.post(url, json=body, headers={"X-FBOS-Internal-Token": "wrong"})).status_code == 403
        assert (await internal.post(url, json=body, headers={"X-FBOS-Internal-Token": "s3cret"})).status_code == 200


# --------------------------------------------------------------------------- workstreams roll up into their main project


def test_a_payment_tagged_to_a_workstream_and_allocated_to_the_main_projects_invoice_counts_once():
    main, stream = uuid.uuid4(), uuid.uuid4()
    both_ways = [
        facts(1000, tag=stream, allocs=[Alloc(D(600), main, None)]),
        facts(1000, tag=main, allocs=[Alloc(D(600), stream, None)]),
    ]
    received, _, _ = tally(both_ways, [ProjectAsked(main, None, (stream,))])
    assert received[main]["INR"] == D(2000)  # each payment once, not 1600 + 400 twice


@pytest.mark.asyncio
async def test_a_main_projects_money_includes_its_workstreams_at_every_depth_each_once(async_client, delivery, crm, db_session):
    from models.finance import Expense

    cust = await customer(db_session)
    main, stream, deep, other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await set_start(async_client, "2026-04-01")
    cat = await category(async_client)
    inv_main, inv_deep = invoice_row(cust, main), invoice_row(cust, deep)
    on_stream = payment_row(cust, 1000, tag=stream)
    on_main_for_deep = payment_row(cust, 500, tag=main)  # 500 settles an invoice made for the sub-workstream
    on_deep_for_main = payment_row(cust, 300, tag=deep)  # 300 settles an invoice of the main project
    elsewhere = payment_row(cust, 999, tag=other)
    db_session.add_all([
        inv_main, inv_deep, on_stream, on_main_for_deep, on_deep_for_main, elsewhere,
        PaymentAllocation(payment_id=on_main_for_deep.id, invoice_id=inv_deep.id, amount=500),
        PaymentAllocation(payment_id=on_deep_for_main.id, invoice_id=inv_main.id, amount=300),
    ])
    for unit, amount in ((main, "100.00"), (stream, "200.00"), (deep, "400.00"), (other, "9000.00")):
        res = await async_client.post(f"{BASE}/expenses", json={
            "category_id": cat, "description": "Cost", "amount": amount, "expense_date": "2026-05-10",
            "work_unit_id": str(unit), "payment_status": "unpaid",
        })
        assert res.status_code == 201, res.text
    db_session.add(Expense(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, category_id=uuid.UUID(cat), description="Old", expense_date=date(2026, 2, 1),
        amount=Decimal("50.00"), tax_amount=Decimal("0"), currency="INR", work_unit_id=deep, approval_status="approved",
        history_only=True, created_by=TEST_USER_ID,
    ))
    await db_session.commit()

    res = await ask([project(main, members=[stream, deep]), project(other)], include_costs=True)
    assert res.status_code == 200, res.text
    rows = {r["work_unit_id"]: r for r in res.json()["data"]}
    assert rows[str(main)]["received"] == {"INR": "1800.00"}  # 1000 + 500 + 300, each once
    assert rows[str(main)]["costs"]["books"] == "700.00" and rows[str(main)]["costs"]["history"] == {"INR": "50.00"}
    assert rows[str(other)]["received"] == {"INR": "999.00"} and rows[str(other)]["costs"]["books"] == "9000.00"
    # asked on its own, the workstream shows only its own money
    alone = (await ask([project(stream)], include_costs=True)).json()["data"][0]
    assert alone["received"] == {"INR": "1000.00"} and alone["costs"]["books"] == "200.00"
