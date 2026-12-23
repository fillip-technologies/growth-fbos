"""The books lock date (Money plan phase 8, step 8.1)."""
from datetime import date, datetime, timedelta, timezone

import pytest

import permissions
from services import webhook_worker
from services.books_lock import india_today
from exceptions import BooksLockedError
from tests.conftest import BASE

pytestmark = pytest.mark.asyncio

LOCK = f"{BASE}/books-lock"


async def manual(client, day: str, amount: str = "100.00"):
    accounts = (await client.get(f"{BASE}/ledger-accounts")).json()["data"]
    by_key = {a["system_key"]: a["id"] for a in accounts}
    return await client.post(f"{BASE}/journal-entries", json={
        "entry_date": day, "memo": "Adjustment",
        "lines": [{"account_id": by_key["bank"], "debit": amount}, {"account_id": by_key["cash"], "credit": amount}],
    })


def code(res) -> str:
    return res.json()["detail"]["code"]


async def test_nothing_on_or_before_the_lock_date_can_be_posted_or_reversed(admin):
    before = await manual(admin, "2026-06-30")
    after = await manual(admin, "2026-07-01", "200.00")
    assert before.status_code == 201 and after.status_code == 201, before.text

    locked = await admin.put(LOCK, json={"locked_through": "2026-06-30"})
    assert locked.status_code == 200, locked.text
    assert locked.json()["locked_through"] == "2026-06-30"

    for day in ("2026-06-30", "2026-04-01", "2025-12-15"):
        res = await manual(admin, day)
        assert res.status_code == 409 and code(res) == "BOOKS_LOCKED", res.text
    res = await admin.post(f"{BASE}/journal-entries/{before.json()['id']}/reversals", json={})
    assert res.status_code == 409 and code(res) == "BOOKS_LOCKED", res.text

    assert (await manual(admin, "2026-07-01", "300.00")).status_code == 201
    res = await admin.post(f"{BASE}/journal-entries/{after.json()['id']}/reversals", json={})
    assert res.status_code in (200, 201), res.text


async def test_a_record_dated_before_the_lock_cannot_be_changed_or_deleted(admin, db_session):
    category = (await admin.get(f"{BASE}/expense-categories")).json()[0]
    body = {"category_id": category["id"], "description": "Train", "amount": "500.00", "expense_date": "2026-06-10"}
    made = await admin.post(f"{BASE}/expenses", json=body)
    assert made.status_code == 201, made.text
    await admin.put(LOCK, json={"locked_through": "2026-06-30"})

    url = f"{BASE}/expenses/{made.json()['id']}"
    changed = await admin.patch(url, json={"amount": "900.00"})
    assert changed.status_code == 409 and code(changed) == "BOOKS_LOCKED", changed.text
    # moving it out of the locked days changes them too
    moved = await admin.patch(url, json={"expense_date": "2026-07-10"})
    assert moved.status_code == 409 and code(moved) == "BOOKS_LOCKED", moved.text
    assert code(await admin.delete(url)) == "BOOKS_LOCKED"
    await db_session.rollback()  # requests share one test session; a live request's is dropped uncommitted
    assert (await admin.get(url)).json()["amount"] == "500.00"


async def test_moving_the_date_back_needs_a_reason_and_is_recorded(admin):
    await admin.put(LOCK, json={"locked_through": "2026-06-30"})
    for body in ({"locked_through": "2026-05-31"}, {"locked_through": None, "reason": "  "}):
        res = await admin.put(LOCK, json=body)
        assert res.status_code == 422, res.text

    res = await admin.put(LOCK, json={"locked_through": "2026-05-31", "reason": "June invoice was missed"})
    assert res.status_code == 200, res.text
    assert (await manual(admin, "2026-06-15")).status_code == 201
    history = res.json()["history"]
    assert [(h["old_locked_through"], h["new_locked_through"], h["reason"]) for h in history] == [
        ("2026-06-30", "2026-05-31", "June invoice was missed"), (None, "2026-06-30", None),
    ]
    again = await admin.put(LOCK, json={"locked_through": "2026-05-31"})  # no change, nothing recorded
    assert len(again.json()["history"]) == 2


async def test_the_lock_date_cannot_be_in_the_future(admin):
    res = await admin.put(LOCK, json={"locked_through": (india_today() + timedelta(days=1)).isoformat()})
    assert res.status_code == 422, res.text


async def test_only_the_lock_permission_moves_the_date(client_as):
    accountant = client_as(permissions.LEDGER_READ, permissions.PERIOD_CLOSE, permissions.JOURNAL_WRITE)
    assert (await accountant.put(LOCK, json={"locked_through": "2026-06-30"})).status_code == 403
    assert (await accountant.get(LOCK)).json() == {"locked_through": None, "history": []}


async def test_a_payment_webhook_waits_while_the_books_are_locked():
    assert webhook_worker._is_retryable(BooksLockedError(date(2026, 6, 30)))


async def test_today_is_indias_day():
    just_after_midnight_in_india = datetime(2026, 6, 30, 19, 0, tzinfo=timezone.utc)
    assert india_today(just_after_midnight_in_india) == date(2026, 7, 1)
