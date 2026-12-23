"""The books start date: payments and expenses dated before it are history only (data import plan, step A1)."""
import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

import permissions
from models.finance import Expense
from models.ledger import JournalEntry
from models.payment import Payment
from tests.conftest import BASE, FakeCrm

pytestmark = pytest.mark.asyncio

START = BASE + "/books-start"
LOCK = BASE + "/books-lock"
STARTS = "2026-04-01"


def _key() -> dict:
    return {"Idempotency-Key": str(uuid.uuid4())}


def _inr(amount: float) -> dict:
    return {"amount": amount, "currency": "INR"}


def code(res) -> str:
    return res.json()["detail"]["code"]


async def set_start(client, day: str | None = STARTS):
    res = await client.put(START, json={"start_date": day})
    assert res.status_code == 200, res.text
    return res.json()


async def pay(client, customer: str, day: str, amount: float = 1000.0, **extra):
    return await client.post(f"{BASE}/payments", headers=_key(), json={
        "client_id": customer, "received_on": day, "amount": _inr(amount), "bank_reference": extra.pop("ref", None), **extra,
    })


async def category(client) -> str:
    return (await client.get(f"{BASE}/expense-categories")).json()[0]["id"]


async def spend(client, day: str, amount: str = "500.00", **extra):
    return await client.post(f"{BASE}/expenses", json={
        "category_id": await category(client), "description": "Hosting", "amount": amount, "expense_date": day, **extra,
    })


async def entries(db_session, source_type: str) -> int:
    return int(await db_session.scalar(select(func.count()).select_from(JournalEntry).where(JournalEntry.source_type == source_type)))


async def test_setting_the_date_needs_the_lock_permission_and_refuses_the_future(client_as):
    admin = client_as(*permissions.ALL)
    assert (await admin.get(START)).json() == {"start_date": None, "history_payments": 0, "history_expenses": 0}
    tomorrow = (date.today() + timedelta(days=2)).isoformat()
    res = await admin.put(START, json={"start_date": tomorrow})
    assert res.status_code == 422 and "future" in res.text, res.text
    assert (await set_start(admin))["start_date"] == STARTS

    reader = client_as(permissions.LEDGER_READ)
    assert (await reader.get(START)).status_code == 200
    assert (await reader.put(START, json={"start_date": STARTS})).status_code == 403
    assert (await client_as(permissions.LEDGER_MANAGE).get(START)).status_code == 403
    assert (await client_as(permissions.PERIOD_LOCK).put(START, json={"start_date": "2026-05-01"})).status_code == 200


async def test_a_payment_on_the_start_date_is_normal_and_one_before_it_is_history(async_client, crm: FakeCrm, db_session):
    customer = crm.add_customer("Acme")
    await set_start(async_client)

    on_start = await pay(async_client, customer, STARTS)
    before = await pay(async_client, customer, "2026-03-31", 2500.0)
    assert on_start.status_code == 201 and before.status_code == 201, before.text
    assert on_start.json()["history_only"] is False and on_start.json()["unallocated_amount"]["amount"] == "1000.00"
    assert len(on_start.json()["ledger_entries"]) == 1
    hist = before.json()
    assert hist["history_only"] is True and hist["ledger_entries"] == []
    assert hist["unallocated_amount"]["amount"] == "0.00"
    assert await entries(db_session, "payment") == 1


async def test_the_client_cannot_decide_history(async_client, crm: FakeCrm):
    customer = crm.add_customer("Acme")
    await set_start(async_client)
    res = await pay(async_client, customer, STARTS, history_only=True)
    assert res.status_code == 201 and res.json()["history_only"] is False
    res = await pay(async_client, customer, "2026-03-01", history_only=False)
    assert res.json()["history_only"] is True


async def test_a_history_payment_cannot_be_allocated_and_allocations_before_the_start_are_refused(async_client, crm: FakeCrm):
    customer = crm.add_customer("Acme")
    invoice = (await async_client.post(f"{BASE}/invoices", json={
        "client_id": customer, "currency": "INR",
        "lines": [{"description": "Work", "unit_price": _inr(1000.0), "gst_rate": 18.0}],
    })).json()
    issued = await async_client.post(f"{BASE}/invoices/{invoice['id']}/issue", headers={"If-Match": '"1"', **_key()})
    assert issued.status_code == 200, issued.text
    await set_start(async_client)

    alloc = {"invoice_id": invoice["id"], "amount": _inr(500.0)}
    res = await pay(async_client, customer, "2026-02-01", allocations=[alloc])
    assert res.status_code == 422 and "start date" in res.text, res.text

    hist = (await pay(async_client, customer, "2026-02-01")).json()
    res = await async_client.post(
        f"{BASE}/payments/{hist['id']}/allocations", headers={"If-Match": '"1"', **_key()}, json={"allocations": [alloc]}
    )
    assert res.status_code == 422 and "cannot be allocated" in res.text, res.text

    normal = (await pay(async_client, customer, STARTS)).json()
    res = await async_client.post(
        f"{BASE}/payments/{normal['id']}/allocations", headers={"If-Match": '"1"', **_key()},
        json={"allocations": [{**alloc, "allocated_on": "2026-03-15"}]},
    )
    assert res.status_code == 422 and "before the books start date" in res.text, res.text
    res = await async_client.post(
        f"{BASE}/payments/{normal['id']}/allocations", headers={"If-Match": '"1"', **_key()}, json={"allocations": [alloc]}
    )
    assert res.status_code == 200, res.text


async def test_expenses_before_the_start_post_nothing_and_on_it_post(async_client, db_session):
    await set_start(async_client)
    before = await spend(async_client, "2026-03-31")
    on = await spend(async_client, STARTS)
    assert before.json()["history_only"] is True and before.json()["ledger_entries"] == []
    assert on.json()["history_only"] is False and len(on.json()["ledger_entries"]) == 1
    assert await entries(db_session, "expense") == 1


async def test_moving_an_expense_across_the_start_posts_and_unposts(async_client, db_session):
    await set_start(async_client)
    made = (await spend(async_client, STARTS)).json()
    url = f"{BASE}/expenses/{made['id']}"
    assert len(made["ledger_entries"]) == 1

    moved = await async_client.patch(url, json={"expense_date": "2026-03-20"})
    assert moved.status_code == 200, moved.text
    assert moved.json()["history_only"] is True and moved.json()["ledger_entries"] == []
    # the old entry is reversed, so nothing stands in the books for it
    trial = (await async_client.get(f"{BASE}/trial-balance", params={"as_of": date.today().isoformat()})).json()
    assert trial["total_debit"] == trial["total_credit"]
    assert all(row["debit"] == row["credit"] or row["account"]["code"] not in ("5900",) for row in trial["data"])

    back = await async_client.patch(url, json={"expense_date": "2026-04-10"})
    assert back.json()["history_only"] is False and len(back.json()["ledger_entries"]) == 1


async def test_a_locked_month_stops_an_expense_moving_into_or_out_of_the_books(async_client, db_session):
    await set_start(async_client)
    posted = (await spend(async_client, "2026-04-10")).json()
    history = (await spend(async_client, "2026-03-10")).json()
    await async_client.put(LOCK, json={"locked_through": "2026-04-30"})

    # history -> posts in a locked month
    res = await async_client.patch(f"{BASE}/expenses/{history['id']}", json={"expense_date": "2026-04-20"})
    assert res.status_code == 409 and code(res) == "BOOKS_LOCKED", res.text
    await db_session.rollback()  # requests share one test session; a refused request's changes are dropped
    # posted, in a locked month -> history would reverse its locked entry
    res = await async_client.patch(f"{BASE}/expenses/{posted['id']}", json={"expense_date": "2026-03-20"})
    assert res.status_code == 409 and code(res) == "BOOKS_LOCKED", res.text
    await db_session.rollback()
    # history stays free to change while it never touches the books
    res = await async_client.patch(f"{BASE}/expenses/{history['id']}", json={"amount": "700.00"})
    assert res.status_code == 200, res.text


async def test_an_unpaid_expense_dated_before_the_start_stays_history_when_it_is_paid_later(async_client, db_session):
    await set_start(async_client)
    made = (await spend(async_client, "2026-03-15", payment_status="unpaid")).json()
    paid = await async_client.patch(f"{BASE}/expenses/{made['id']}", json={"payment_status": "paid", "paid_on": "2026-05-02"})
    assert paid.status_code == 200, paid.text
    assert paid.json()["history_only"] is True and paid.json()["ledger_entries"] == []
    assert await entries(db_session, "expense") == 0


async def test_history_expenses_skip_approval(async_client, control):
    await async_client.patch(f"{BASE}/settings", json={"expense_approval_threshold": "100"})
    await set_start(async_client)
    res = await spend(async_client, "2026-03-01", "9000.00")
    assert res.json()["approval_status"] == "approved" and control.raised == []
    res = await spend(async_client, STARTS, "9000.00")
    assert res.json()["approval_status"] == "pending_approval"


async def test_history_stays_out_of_summaries_and_the_statement(async_client, crm: FakeCrm):
    customer = crm.add_customer("Acme")
    await set_start(async_client)
    await pay(async_client, customer, "2026-03-20", 7000.0)
    await spend(async_client, "2026-03-20", "300.00")
    await spend(async_client, "2026-04-02", "100.00")

    summary = (await async_client.get(f"{BASE}/summaries/finance", params={"from": "2026-03-01", "to": "2026-04-30"})).json()
    assert summary["expenses"] == 100
    assert (await async_client.get(f"{BASE}/payments/summary")).json()["collected"]["amount"] == "0.00"
    statement = (await async_client.get(f"{BASE}/customers/{customer}/statement?from=2026-03-01&to=2026-04-30&currency=INR")).json()
    assert "7000" not in str(statement)
    # the lists still show them
    listed = (await async_client.get(f"{BASE}/payments")).json()["data"]
    assert [p["history_only"] for p in listed] == [True]
    assert {e["history_only"] for e in (await async_client.get(f"{BASE}/expenses")).json()["data"]} == {True, False}


async def test_the_expense_report_rows_leave_history_out(async_client, db_session):
    from services import expense_service
    from services.identity_client import Actor
    from tests.conftest import TEST_ORG_ID, TEST_USER_ID

    class Directory:
        async def org_units(self, organization_id, ids):
            return {}

        async def people_names(self, organization_id, ids):
            return {}

    await set_start(async_client)
    await spend(async_client, "2026-03-20", "300.00")
    await spend(async_client, "2026-04-02", "100.00")
    actor = Actor(
        user_id=TEST_USER_ID, organization_id=TEST_ORG_ID, user_type="employee", name="R",
        permissions=frozenset({permissions.EXPENSE_READ}),
    )
    rows, _ = await expense_service.list_expense_report_rows(db_session, TEST_ORG_ID, actor, identity=Directory())
    assert [row["expense_date"] for row in rows] == ["2026-04-02"]


async def test_the_date_moves_only_when_the_books_stay_consistent(async_client, crm: FakeCrm):
    customer = crm.add_customer("Acme")
    await spend(async_client, "2026-03-10")  # posted
    res = await async_client.put(START, json={"start_date": STARTS})
    assert res.status_code == 422 and "already in the books" in res.text, res.text

    await set_start(async_client, "2026-03-01")
    await pay(async_client, customer, "2026-02-10", 900.0)  # history
    res = await async_client.put(START, json={"start_date": "2026-02-01"})
    assert res.status_code == 422 and "history" in res.text, res.text
    res = await async_client.put(START, json={"start_date": None})
    assert res.status_code == 422, res.text
    # the posted expense of 10 March is not before 5 March, and the history payment still is
    assert (await async_client.put(START, json={"start_date": "2026-03-05"})).status_code == 200


async def test_history_stays_out_of_bank_matching_and_lines_before_the_start_make_no_records(async_client, crm: FakeCrm):
    from tests.test_bank_matching import _import_lines, _make_account

    customer = crm.add_customer("Acme")
    bank = await _make_account(async_client, "bank", "HDFC Current")
    await set_start(async_client)
    history = (await pay(async_client, customer, "2026-03-20", 1000.0, ref="UTR-H", received_in_account_id=bank["ledger_account_id"])).json()
    lines = await _import_lines(async_client, bank["id"], [
        {"D": "2026-03-20", "N": "NEFT ACME", "R": "UTR-H", "Dr": "", "Cr": "1000.00"},
        {"D": "2026-04-02", "N": "OUT", "R": "OUT-1", "Dr": "400.00", "Cr": ""},
    ])
    line = lines["UTR-H"]
    suggestions = (await async_client.get(f"{BASE}/banking/transactions/{line['id']}/suggestions")).json()["data"]
    assert all(s["record_id"] != history["id"] for s in suggestions)
    res = await async_client.put(
        f"{BASE}/banking/transactions/{line['id']}/matches", headers={"If-Match": '"1"'},
        json={"matches": [{"record_type": "payment", "record_id": history["id"], "amount": "1000.00"}]},
    )
    assert res.status_code == 422 and "start date" in res.text, res.text
    res = await async_client.post(
        f"{BASE}/banking/transactions/{line['id']}/payment", headers={"If-Match": '"1"'}, json={"client_id": customer},
    )
    assert res.status_code == 422 and "start date" in res.text, res.text


async def test_an_expense_matched_to_a_bank_line_cannot_be_moved_into_history(async_client, db_session):
    from tests.test_bank_matching import _import_lines, _make_account

    bank = await _make_account(async_client, "bank", "HDFC Current")
    await set_start(async_client)
    made = (await spend(
        async_client, "2026-04-02", "400.00", payment_status="paid", paid_from_account_id=bank["ledger_account_id"]
    )).json()
    lines = await _import_lines(async_client, bank["id"], [{"D": "2026-04-02", "N": "OUT", "R": "OUT-1", "Dr": "400.00", "Cr": ""}])
    res = await async_client.put(
        f"{BASE}/banking/transactions/{lines['OUT-1']['id']}/matches", headers={"If-Match": '"1"'},
        json={"matches": [{"record_type": "expense", "record_id": made["id"], "amount": "400.00"}]},
    )
    assert res.status_code == 200, res.text
    moved = await async_client.patch(f"{BASE}/expenses/{made['id']}", json={"expense_date": "2026-03-01"})
    assert moved.status_code == 422 and "matched" in moved.text, moved.text
    await db_session.rollback()
    # and the date itself cannot move past a matched record
    assert (await async_client.put(START, json={"start_date": "2026-05-01"})).status_code == 422


async def test_setting_the_date_marks_unposted_records_before_it_as_history(async_client, db_session, crm: FakeCrm):
    customer = crm.add_customer("Acme")
    pending = (await async_client.post(f"{BASE}/payments", headers=_key(), json={
        "client_id": customer, "received_on": "2026-02-01", "amount": {"amount": 100.0, "currency": "USD"},
    })).json()  # another currency: never posted
    assert pending["history_only"] is False
    body = await set_start(async_client)
    assert body["history_payments"] == 1
    row = await db_session.scalar(select(Payment).where(Payment.id == uuid.UUID(pending["id"])))
    await db_session.refresh(row)
    assert row.history_only is True and float(row.unapplied_amount) == 0


async def test_moving_the_date_back_past_history_says_to_choose_a_date_after_the_latest(async_client, crm: FakeCrm):
    customer = crm.add_customer("Acme")
    await set_start(async_client)
    await pay(async_client, customer, "2026-02-10")
    await pay(async_client, customer, "2026-03-20")
    res = await async_client.put(START, json={"start_date": "2026-03-01"})
    assert res.status_code == 422, res.text
    text = res.text
    assert "after the latest" in text and "2026-03-20" in text and "on or before the earliest" not in text
    res = await async_client.put(START, json={"start_date": None})
    assert res.status_code == 422 and "cannot be removed" in res.text and "2026-03-20" in res.text
