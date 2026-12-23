"""Review 2 of the payment import: old dates, account text, references ignoring capitals, messages, limits."""
from datetime import date
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

import permissions
from models.ledger import LedgerAccount
from models.payment import Payment
from services import payment_import
from tests.conftest import BASE, FakeCrm, FakeDelivery
from tests.test_books_start import code, set_start
from tests.test_payment_import import IMPORTS, check, line, payments, setup, start  # noqa: F401

pytestmark = pytest.mark.asyncio


async def test_payments_of_any_past_date_get_a_receipt_number(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    job = await start(async_client, 3)
    checked = await check(async_client, job["id"], [
        line("O1", "PRJ-1", "2016-08-10"), line("O2", "PRJ-1", "2019-08-10"), line("O3", "PRJ-1", "2025-08-10"),
    ])
    assert [r["action"] for r in checked["rows"]] == ["create"] * 3
    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 200, res.text
    saved = await payments(db_session)
    numbers = [p.receipt_no for p in saved]
    assert len(saved) == 3 and len(set(numbers)) == 3
    assert "2016" in numbers[0] and "2019" in numbers[1]  # numbered under the payment's own year

    # typed by hand: a history payment of any past date
    acme = setup[0]
    res = await async_client.post(f"{BASE}/payments", headers={"Idempotency-Key": str(uuid.uuid4())}, json={
        "client_id": acme, "received_on": "2015-01-05", "amount": {"amount": 100.0, "currency": "INR"},
    })
    assert res.status_code == 201 and res.json()["history_only"] is True and "2015" in res.json()["code"], res.text


async def test_a_numbering_problem_ends_the_run_cleanly(async_client, db_session, setup, monkeypatch):
    from finance.errors import TaxConfigError

    await set_start(async_client, "2026-04-01")
    job = await start(async_client, 2)
    await check(async_client, job["id"], [line("R1", "PRJ-1"), line("R2", "PRJ-1", "2026-05-11")])
    real = payment_import.PaymentService.record_payment
    calls = {"n": 0}

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise TaxConfigError("SERIES_TEMPLATE_MISSING", "No number format is set for payment receipts")
        return await real(*args, **kwargs)

    monkeypatch.setattr(payment_import.PaymentService, "record_payment", flaky)
    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 409 and code(res) == "PAYMENT_IMPORT_FAILED", res.text
    assert await payments(db_session) == []
    assert (await async_client.get(f"{IMPORTS}/{job['id']}")).json()["status"] == "failed"


async def test_a_posted_payment_with_no_receipt_format_is_a_row_error(async_client, setup):
    await set_start(async_client, "2010-01-01")
    job = await start(async_client, 1)
    checked = await check(async_client, job["id"], [line("O1", "PRJ-1", "2012-08-10")])
    assert checked["rows"][0]["action"] == "error" and "receipt" in checked["rows"][0]["errors"][0]["message"].lower()


async def test_the_account_may_be_written_as_listed(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    allowed = next(c for c in (await async_client.get(f"{IMPORTS}/format")).json()["columns"] if c["key"] == "account")["allowed"]
    job = await start(async_client, 1)
    checked = await check(async_client, job["id"], [line("R1", "PRJ-1", account=allowed[0])])
    assert checked["rows"][0]["action"] == "create", checked


async def test_two_accounts_with_one_name_cannot_be_picked_by_name(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    for number in ("7001", "7002"):
        db_session.add(LedgerAccount(
            organization_id=uuid.UUID("0191f3a2-0011-7011-8077-0000001b2aa9"), code=number, name="Twin bank",
            account_type="asset", sub_type="bank", is_active=True,
        ))
    await db_session.commit()
    job = await start(async_client, 2)
    checked = await check(async_client, job["id"], [line("R1", "PRJ-1", account="twin bank"), line("R2", "PRJ-1", "2026-05-11", account="7002")])
    assert checked["rows"][0]["action"] == "error"
    message = checked["rows"][0]["errors"][0]["message"]
    assert "7001" in message and "7002" in message
    assert checked["rows"][1]["action"] == "create"


async def test_references_ignore_capitals_and_spaces_everywhere(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    first = await start(async_client, 1)
    await check(async_client, first["id"], [line("INV-1", "PRJ-1")])
    assert (await async_client.post(f"{IMPORTS}/{first['id']}/run", json={})).json()["created"] == 1

    job = await start(async_client, 3)
    await check(async_client, job["id"], [line("inv-2", "PRJ-1", "2026-05-11")], first_row=2)
    checked = await check(async_client, job["id"], [line(" INV-2 ", "PRJ-1", "2026-05-12"), line(" inv-1", "PRJ-1", "2026-05-13")], first_row=3)
    assert checked["rows"][0]["action"] == "error" and "Row 2" in checked["rows"][0]["errors"][0]["message"]
    assert checked["rows"][1]["action"] == "skip"  # the stored INV-1
    assert checked["rows"][1]["payment_id"]


async def test_a_reference_taken_since_the_check_is_found_ignoring_capitals(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    one, two = await start(async_client, 1), await start(async_client, 1)
    await check(async_client, one["id"], [line("Abc-1", "PRJ-1")])
    await check(async_client, two["id"], [line("aBC-1", "PRJ-1")])
    await async_client.post(f"{IMPORTS}/{one['id']}/run", json={})
    res = await async_client.post(f"{IMPORTS}/{two['id']}/run", json={})
    assert (res.json()["created"], res.json()["skipped"]) == (0, 1)
    assert len(await payments(db_session)) == 1


async def test_an_integrity_error_on_the_reference_says_a_reference_is_used_twice(async_client, db_session, setup, monkeypatch):
    await set_start(async_client, "2026-04-01")
    job = await start(async_client, 1)
    await check(async_client, job["id"], [line("R1", "PRJ-1")])

    async def clash(*args, **kwargs):
        raise IntegrityError("INSERT", {}, Exception("Duplicate entry 'x' for key 'uq_payments_org_external_ref'"))

    monkeypatch.setattr(payment_import.PaymentService, "record_payment", clash)
    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 409 and "reference" in res.json()["detail"]["message"].lower()
    assert "used twice" in res.json()["detail"]["message"].lower()


async def test_a_file_is_limited_to_2000_rows(async_client, setup):
    await set_start(async_client, "2026-04-01")
    assert (await async_client.post(IMPORTS, json={"file_name": "x", "total_rows": 2000})).status_code == 201
    res = await async_client.post(IMPORTS, json={"file_name": "x", "total_rows": 2001})
    assert res.status_code == 422 and "2,000" in res.text
    fmt = (await async_client.get(f"{IMPORTS}/format")).json()
    assert fmt["max_rows"] == 2000 and any("2,000" in r for r in fmt["rules"])


async def test_a_skipped_row_points_at_the_payment_it_matched_and_says_what_differs(async_client, db_session, setup, delivery):
    acme, other, p1, p2 = setup
    await set_start(async_client, "2026-04-01")
    first = await start(async_client, 1)
    await check(async_client, first["id"], [line("R1", "PRJ-1", "2026-05-10", "1000")])
    await async_client.post(f"{IMPORTS}/{first['id']}/run", json={})
    existing = (await payments(db_session))[0]

    job = await start(async_client, 3)
    checked = await check(async_client, job["id"], [
        line("R1", "PRJ-1", "2026-05-10", "1000"),
        line("R1", "PRJ-2", "2026-05-11", "2000"),
    ])
    same = checked["rows"][0]
    assert same["action"] == "skip" and same["payment_id"] == str(existing.id)
    assert not any("differ" in w["message"] for w in same["warnings"])
    # the second use of R1 is an error (repeated in the file); use a fresh job for the differing row
    job2 = await start(async_client, 1)
    differing = (await check(async_client, job2["id"], [line("R1", "PRJ-1", "2026-05-12", "2000")]))["rows"][0]
    assert differing["action"] == "skip" and differing["payment_id"] == str(existing.id)
    text = " ".join(w["message"] for w in differing["warnings"])
    assert "amount" in text and "date" in text
    res = await async_client.post(f"{IMPORTS}/{job2['id']}/run", json={})
    rows = (await async_client.get(f"{IMPORTS}/{job2['id']}/rows")).json()["data"]
    assert rows[0]["payment_id"] == str(existing.id) and "amount" in rows[0]["skip_reason"]
