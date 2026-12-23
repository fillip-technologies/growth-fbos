"""The project a payment was received for (data import plan, step A3)."""
from datetime import date
import uuid

import pytest
from sqlalchemy import select

import permissions
from models.ledger import JournalEntry, JournalLine
from models.payment import Payment
from services import ledger_actuals, subject_cleanup
from tests.conftest import BASE, FakeCrm, FakeDelivery, TEST_ORG_ID
from tests.test_books_start import LOCK, _inr, _key, code, set_start

pytestmark = pytest.mark.asyncio


async def pay(client, customer, day="2026-05-10", amount=1000.0, **extra):
    return await client.post(f"{BASE}/payments", headers=_key(), json={
        "client_id": customer, "received_on": day, "amount": _inr(amount), **extra,
    })


async def tag(client, payment: dict, project_id, version=None):
    return await client.patch(
        f"{BASE}/payments/{payment['id']}", json={"work_unit_id": project_id},
        headers={"If-Match": f'"{payment["version"] if version is None else version}"'},
    )


async def tagged_lines(db_session, payment_id: str) -> set:
    rows = (await db_session.execute(
        select(JournalLine.work_unit_id).join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .where(JournalEntry.source_type == "payment", JournalEntry.source_id == uuid.UUID(payment_id),
               JournalEntry.reversal_of_id.is_(None), JournalEntry.status == "posted")
    )).all()
    return {r[0] for r in rows}


async def test_a_payment_is_recorded_for_a_project_of_the_customer(async_client, crm: FakeCrm, delivery: FakeDelivery):
    acme, other = crm.add_customer("Acme"), crm.add_customer("Other")
    mine = delivery.add_project(acme, "Acme site")
    theirs = delivery.add_project(other, "Other site")

    res = await pay(async_client, acme, work_unit_id=str(mine.id))
    assert res.status_code == 201, res.text
    assert res.json()["work_unit_id"] == str(mine.id) and res.json()["project_name"] == "Acme site"
    got = (await async_client.get(f"{BASE}/payments/{res.json()['id']}")).json()
    assert got["work_unit_id"] == str(mine.id) and got["project_name"] == "Acme site"
    listed = (await async_client.get(f"{BASE}/payments")).json()["data"]
    assert [p["project_name"] for p in listed] == ["Acme site"]

    wrong = await pay(async_client, acme, work_unit_id=str(theirs.id))
    assert wrong.status_code == 422 and "different customer" in wrong.text
    missing = await pay(async_client, acme, work_unit_id=str(uuid.uuid4()))
    assert missing.status_code == 422 and "not found" in missing.text
    delivery.down = True
    down = await pay(async_client, acme, work_unit_id=str(mine.id))
    assert down.status_code == 503 and code(down) == "DELIVERY_UNAVAILABLE"
    # without a project nothing needs Delivery
    assert (await pay(async_client, acme)).status_code == 201


async def test_the_project_is_set_changed_and_cleared_and_the_books_follow(async_client, crm, delivery, db_session):
    acme = crm.add_customer("Acme")
    first, second = delivery.add_project(acme, "One"), delivery.add_project(acme, "Two")
    payment = (await pay(async_client, acme)).json()
    assert await tagged_lines(db_session, payment["id"]) == {None}

    res = await tag(async_client, payment, str(first.id))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["work_unit_id"] == str(first.id) and body["version"] == payment["version"] + 1
    assert first.id in await tagged_lines(db_session, payment["id"])

    res = await tag(async_client, body, str(second.id))
    assert res.status_code == 200 and res.json()["project_name"] == "Two"
    assert first.id not in await tagged_lines(db_session, payment["id"])
    assert second.id in await tagged_lines(db_session, payment["id"])

    res = await tag(async_client, res.json(), None)
    assert res.status_code == 200 and res.json()["work_unit_id"] is None
    assert await tagged_lines(db_session, payment["id"]) == {None}
    # the posted amounts never moved: the reversal and repost net to the same
    row = (await db_session.execute(select(Payment).where(Payment.id == uuid.UUID(payment["id"])))).scalars().one()
    assert row.work_unit_id is None


async def test_changing_the_project_checks_version_customer_and_delivery(async_client, crm, delivery):
    acme, other = crm.add_customer("Acme"), crm.add_customer("Other")
    mine, theirs = delivery.add_project(acme), delivery.add_project(other)
    payment = (await pay(async_client, acme)).json()

    no_header = await async_client.patch(f"{BASE}/payments/{payment['id']}", json={"work_unit_id": str(mine.id)})
    assert no_header.status_code == 428
    assert (await tag(async_client, payment, str(mine.id), version=99)).status_code == 412
    res = await tag(async_client, payment, str(theirs.id))
    assert res.status_code == 422 and "different customer" in res.text
    empty = await async_client.patch(f"{BASE}/payments/{payment['id']}", json={}, headers={"If-Match": '"1"'})
    assert empty.status_code == 422
    delivery.down = True
    assert (await tag(async_client, payment, str(mine.id))).status_code == 503
    delivery.down = False
    # clearing needs no Delivery and the unchanged value is a no-op
    assert (await tag(async_client, payment, None)).json()["version"] == payment["version"]


async def test_changing_the_project_needs_the_payment_write_permission(client_as, crm):
    acme = crm.add_customer("Acme")
    payment = (await pay(client_as(*permissions.ALL), acme)).json()
    reader = client_as(permissions.PAYMENT_READ)
    res = await reader.patch(f"{BASE}/payments/{payment['id']}", json={"work_unit_id": None}, headers={"If-Match": '"1"'})
    assert res.status_code == 403


async def test_a_closed_or_locked_month_refuses_the_change(async_client, crm, delivery, db_session):
    acme = crm.add_customer("Acme")
    mine = delivery.add_project(acme)
    payment = (await pay(async_client, acme, "2026-05-10")).json()
    await async_client.put(LOCK, json={"locked_through": "2026-05-31"})
    res = await tag(async_client, payment, str(mine.id))
    assert res.status_code == 409 and code(res) == "BOOKS_LOCKED", res.text
    await db_session.rollback()
    row = await db_session.get(Payment, uuid.UUID(payment["id"]))
    assert row.work_unit_id is None


async def test_a_payment_matched_to_a_reconciled_bank_line_keeps_its_project(async_client, crm, delivery, db_session, monkeypatch):
    from services import bank_transactions
    from exceptions import ReconciledLineError

    acme = crm.add_customer("Acme")
    mine = delivery.add_project(acme)
    payment = (await pay(async_client, acme)).json()

    async def reconciled(*args, **kwargs):
        raise ReconciledLineError()

    monkeypatch.setattr(bank_transactions, "ensure_record_not_reconciled", reconciled)
    res = await tag(async_client, payment, str(mine.id))
    assert res.status_code == 409 and code(res) == "RECONCILED_LINE"
    await db_session.rollback()
    assert (await db_session.get(Payment, uuid.UUID(payment["id"]))).work_unit_id is None


async def test_a_history_payment_changes_project_freely_and_posts_nothing(async_client, crm, delivery, db_session):
    acme = crm.add_customer("Acme")
    mine = delivery.add_project(acme)
    await set_start(async_client, "2026-04-01")
    history = (await pay(async_client, acme, "2026-02-10")).json()
    assert history["history_only"] is True
    await async_client.put(LOCK, json={"locked_through": "2026-03-31"})
    res = await tag(async_client, history, str(mine.id))
    assert res.status_code == 200 and res.json()["work_unit_id"] == str(mine.id), res.text
    assert await db_session.scalar(select(JournalEntry.id).where(JournalEntry.source_id == uuid.UUID(history["id"]))) is None


async def test_a_project_tag_on_the_advance_is_not_project_income_or_cost(async_client, crm, delivery, db_session):
    acme = crm.add_customer("Acme")
    mine = delivery.add_project(acme)
    res = await pay(async_client, acme, "2026-05-10", 5000.0, work_unit_id=str(mine.id), charges=_inr(50.0))
    assert res.status_code == 201, res.text
    assert mine.id in await tagged_lines(db_session, res.json()["id"])

    rows = await ledger_actuals.actuals(
        db_session, TEST_ORG_ID, date(2026, 1, 1), date(2026, 12, 31), work_unit_id=mine.id
    )
    assert rows == []


async def test_deleting_a_project_frees_its_payments(async_client, crm, delivery, db_session):
    acme = crm.add_customer("Acme")
    mine = delivery.add_project(acme)
    payment = (await pay(async_client, acme, work_unit_id=str(mine.id))).json()
    impact = await subject_cleanup.get_subject_impact(db_session, TEST_ORG_ID, "delivery.work_unit", mine.id)
    assert impact["unlinks"] == [{"kind": "payments", "label": "Payments", "count": 1}]
    await subject_cleanup.delete_subject(db_session, TEST_ORG_ID, "delivery.work_unit", mine.id)
    await db_session.commit()
    assert (await async_client.get(f"{BASE}/payments/{payment['id']}")).json()["work_unit_id"] is None


async def test_a_payment_with_allocations_matched_to_a_bank_line_can_change_project_and_nothing_else_moves(
    async_client, crm, delivery, db_session
):
    """Statement, ageing, the invoice and the bank match read the same before and after; only the project changes."""
    from tests.test_bank_matching import _import_lines, _make_account

    acme = crm.add_customer("Acme")
    mine = delivery.add_project(acme, "Acme site")
    hdfc = await _make_account(async_client, "bank", "HDFC Current")
    invoice = (await async_client.post(f"{BASE}/invoices", json={
        "client_id": acme, "currency": "INR",
        "lines": [{"description": "Work", "unit_price": _inr(1000.0), "gst_rate": 18.0}],
    })).json()
    assert (await async_client.post(f"{BASE}/invoices/{invoice['id']}/issue", headers={"If-Match": '"1"', **_key()})).status_code == 200
    payment = (await pay(
        async_client, acme, "2026-10-05", 600.0, bank_reference="UTR-1", received_in_account_id=hdfc["ledger_account_id"],
        allocations=[{"invoice_id": invoice["id"], "amount": _inr(300.0)}],
    )).json()
    lines = await _import_lines(async_client, hdfc["id"], [
        {"D": "2026-10-05", "N": "NEFT ACME", "R": "UTR-1", "Dr": "", "Cr": "600.00"},
    ])
    txn = lines["UTR-1"]
    matched = await async_client.put(
        f"{BASE}/banking/transactions/{txn['id']}/matches", headers={"If-Match": '"1"'},
        json={"matches": [{"record_type": "payment", "record_id": payment["id"], "amount": "600.00"}]},
    )
    assert matched.status_code == 200, matched.text

    async def snapshot():
        statement = (await async_client.get(f"{BASE}/customers/{acme}/statement", params={"from": "2026-01-01", "to": "2026-12-31"})).json()
        inv = (await async_client.get(f"{BASE}/invoices/{invoice['id']}")).json()
        bank = (await async_client.get(f"{BASE}/banking/transactions/{txn['id']}")).json()
        tb = (await async_client.get(f"{BASE}/trial-balance")).json()
        return statement, {k: inv.get(k) for k in ("status", "amount_paid", "balance_due", "total")}, bank, (tb["total_debit"], tb["total_credit"])

    before = await snapshot()
    current = (await async_client.get(f"{BASE}/payments/{payment['id']}")).json()
    res = await tag(async_client, current, str(mine.id))
    assert res.status_code == 200, res.text
    assert res.json()["work_unit_id"] == str(mine.id) and len(res.json()["allocations"]) == 1
    after = await snapshot()
    assert before[0] == after[0]  # customer statement, with its ageing
    assert before[1] == after[1]  # the invoice's balance
    assert before[2]["status"] == after[2]["status"] == "matched"
    assert before[2] == after[2]
    assert before[3] == after[3] and before[3][0] == before[3][1]
