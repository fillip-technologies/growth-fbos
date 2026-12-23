"""Payment file import (data import plan, step B)."""
from datetime import date, timedelta
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import func, select

import permissions
from models.ledger import JournalEntry
from models.payment import Payment
from models.payment_import import PaymentImportRow
from services import payment_import
from services.payment_import import check_values, parse_amount
from tests.conftest import BASE, FakeCrm, FakeDelivery, TEST_ORG_ID
from tests.test_books_start import LOCK, code, set_start

pytestmark = pytest.mark.asyncio

IMPORTS = BASE + "/payment-imports"
TODAY = date(2026, 12, 9)


async def start(client, total_rows: int, name: str = "payments.csv") -> dict:
    res = await client.post(IMPORTS, json={"file_name": name, "total_rows": total_rows})
    assert res.status_code == 201, res.text
    return res.json()


async def check(client, import_id: str, rows: list[dict], first_row: int = 2) -> dict:
    body = {"rows": [{"row_no": first_row + i, "values": values} for i, values in enumerate(rows)]}
    res = await client.post(f"{IMPORTS}/{import_id}/rows", json=body)
    assert res.status_code == 200, res.text
    return res.json()


def line(reference: str, project: str, day: str = "2026-05-10", amount: str = "1,50,000", **extra) -> dict:
    return {"reference": reference, "project_code": project, "date": day, "amount_received": amount, **extra}


async def payments(db_session) -> list[Payment]:
    return list((await db_session.execute(select(Payment).order_by(Payment.received_at, Payment.receipt_no))).scalars())


@pytest.fixture
def setup(crm: FakeCrm, delivery: FakeDelivery):
    acme = crm.add_customer("Acme")
    other = crm.add_customer("Other")
    return acme, other, delivery.add_project(acme, "Acme site", "PRJ-1"), delivery.add_project(other, "Other site", "PRJ-2")


async def test_amounts_and_rows_are_read_as_decimals():
    assert parse_amount("1,50,000") == Decimal("150000.00")
    assert parse_amount("150000.5") == Decimal("150000.50")
    for bad in ("1.234", "abc", "-5", "1,5x", "", "1" + "0" * 15):
        with pytest.raises(ValueError):
            parse_amount(bad)
    start_day = date(2026, 4, 1)
    ok = check_values(line("R1", "PRJ-1", "15/05/2026", tds="15,000", method="UPI"), TODAY, start_day)
    assert ok.errors == [] and ok.data["received_on"] == "2026-05-15" and ok.data["tds_amount"] == "15000.00"
    assert ok.data["method"] == "upi" and ok.data["before_books_start"] is False
    assert check_values(line("R1", "PRJ-1", "2026-03-31"), TODAY, start_day).data["before_books_start"] is True
    assert check_values(line("R1", "PRJ-1", "2026-04-01"), TODAY, start_day).data["before_books_start"] is False
    bad = check_values({"date": "2026-12-10", "amount_received": "0", "method": "carrier pigeon", "tds": "x"}, TODAY, None)
    assert {e.column for e in bad.errors} == {"reference", "project_code", "date", "amount_received", "method", "tds"}


async def test_the_import_needs_the_permission_and_the_books_start_date(async_client, client_as):
    admin = client_as(*permissions.ALL)
    res = await admin.post(IMPORTS, json={"file_name": "p.csv", "total_rows": 1})
    assert res.status_code == 409 and code(res) == "BOOKS_START_NOT_SET", res.text
    regular = client_as(permissions.PAYMENT_READ, permissions.PAYMENT_WRITE)
    assert (await regular.get(f"{IMPORTS}/format")).status_code == 403
    assert (await regular.post(IMPORTS, json={"file_name": "p.csv", "total_rows": 1})).status_code == 403
    importer = client_as(permissions.PAYMENT_IMPORT)
    res = await importer.get(f"{IMPORTS}/format")
    assert res.status_code == 200 and {c["key"] for c in res.json()["columns"]} >= {"reference", "project_code", "tds", "account"}
    methods = next(c for c in res.json()["columns"] if c["key"] == "method")["allowed"]
    assert "bank_transfer" in methods and "gateway" not in methods


async def test_a_file_is_checked_then_imported_in_one_go(async_client, db_session, setup):
    acme, other, p1, p2 = setup
    await set_start(async_client, "2026-04-01")
    job = await start(async_client, 4)
    checked = await check(async_client, job["id"], [
        line("R1", "PRJ-1", "2026-05-10", "1,50,000", tds="15,000", method="cheque", bank_reference="CHQ 1"),
        line("R2", "prj-2", "2026-03-15", "2,500.50"),
        line("R3", "PRJ-1", "2026-05-11", "1000"),
        line("R4", "PRJ-1", "2026-05-12", "500"),
    ])
    assert [r["action"] for r in checked["rows"]] == ["create"] * 4
    assert checked["rows"][1]["before_books_start"] is True and checked["rows"][1]["customer_name"] == "Other"
    assert (await payments(db_session)) == []  # checking records nothing

    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 200, res.text
    assert (res.json()["status"], res.json()["created"], res.json()["skipped"]) == ("imported", 4, 0)

    saved = {p.external_ref: p for p in await payments(db_session)}
    assert set(saved) == {"R1", "R2", "R3", "R4"}
    first = saved["R1"]
    assert (Decimal(str(first.amount)), Decimal(str(first.tds_amount)), first.method, first.bank_reference) == (
        Decimal("150000.00"), Decimal("15000.00"), "cheque", "CHQ 1")
    assert first.client_id == uuid.UUID(acme) and first.work_unit_id == p1.id and first.history_only is False
    assert Decimal(str(saved["R2"].amount)) == Decimal("2500.50") and saved["R2"].history_only is True
    assert saved["R2"].client_id == uuid.UUID(other) and saved["R2"].work_unit_id == p2.id
    # receipt numbers: unique, one sequence
    numbers = [p.receipt_no for p in saved.values()]
    assert len(set(numbers)) == 4
    # posted payments have entries (amount + the TDS they withheld), the history one has none
    entries = lambda pid: db_session.scalar(select(func.count()).select_from(JournalEntry).where(JournalEntry.source_id == pid))  # noqa: E731
    assert await entries(first.id) == 1 and await entries(saved["R2"].id) == 0
    rows = (await async_client.get(f"{IMPORTS}/{job['id']}/rows")).json()["data"]
    assert [r["outcome"] for r in rows] == ["created"] * 4 and all(r["payment_id"] for r in rows)
    assert (await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})).status_code == 409


async def test_rerunning_a_file_skips_what_is_already_in(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    rows = [line("R1", "PRJ-1"), line("R2", "PRJ-1", "2026-05-11")]
    first = await start(async_client, 2)
    await check(async_client, first["id"], rows)
    assert (await async_client.post(f"{IMPORTS}/{first['id']}/run", json={})).json()["created"] == 2

    again = await start(async_client, 2)
    checked = await check(async_client, again["id"], rows)
    assert [r["action"] for r in checked["rows"]] == ["skip", "skip"]
    assert "already in" in checked["rows"][0]["warnings"][0]["message"]
    res = await async_client.post(f"{IMPORTS}/{again['id']}/run", json={})
    assert (res.json()["created"], res.json()["skipped"]) == (0, 2)
    assert len(await payments(db_session)) == 2


async def test_references_repeated_in_the_file_are_errors_even_across_batches(async_client, setup):
    await set_start(async_client, "2026-04-01")
    job = await start(async_client, 3)
    await check(async_client, job["id"], [line("R1", "PRJ-1")], first_row=2)
    second = await check(async_client, job["id"], [line("R1", "PRJ-1", "2026-05-11"), line("R2", "PRJ-1", "2026-05-12")], first_row=3)
    assert second["rows"][0]["action"] == "error" and "Row 2" in second["rows"][0]["errors"][0]["message"]
    assert second["rows"][1]["action"] == "create"
    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 409 and code(res) == "PAYMENT_IMPORT_HAS_ERRORS"
    short = await start(async_client, 2)
    await check(async_client, short["id"], [line("S1", "PRJ-1")])
    res = await async_client.post(f"{IMPORTS}/{short['id']}/run", json={})
    assert res.status_code == 409 and code(res) == "PAYMENT_IMPORT_NOT_CHECKED"
    # fixing the repeated reference makes the file importable
    job2 = await start(async_client, 2)
    await check(async_client, job2["id"], [line("A", "PRJ-1"), line("A", "PRJ-1", "2026-05-11")])
    res = await async_client.post(f"{IMPORTS}/{job2['id']}/run", json={})
    assert res.status_code == 409 and code(res) == "PAYMENT_IMPORT_HAS_ERRORS"
    res = await async_client.post(f"{IMPORTS}/{job2['id']}/run", json={"skip_errors": True})
    assert (res.json()["created"], res.json()["skipped"]) == (1, 1)


async def test_the_same_project_date_and_amount_only_warns(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    job = await start(async_client, 2)
    checked = await check(async_client, job["id"], [line("R1", "PRJ-1"), line("R2", "PRJ-1")])
    assert [r["action"] for r in checked["rows"]] == ["create", "create"]
    assert "Row 2" in checked["rows"][1]["warnings"][0]["message"]
    await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    # and against what is already recorded
    later = await start(async_client, 1)
    checked = await check(async_client, later["id"], [line("R9", "PRJ-1")])
    assert checked["rows"][0]["action"] == "create" and "same project, date and amount" in checked["rows"][0]["warnings"][0]["message"]


async def test_bad_rows_are_errors(async_client, setup, delivery):
    acme, other, p1, p2 = setup
    delivery.add_project(None, "No customer", "PRJ-3")
    await set_start(async_client, "2026-04-01")
    tomorrow = (date.today() + timedelta(days=2)).isoformat()
    job = await start(async_client, 6)
    checked = await check(async_client, job["id"], [
        line("R1", "NOPE"),
        line("R2", "PRJ-3"),
        line("R3", "PRJ-1", tomorrow),
        line("R4", "PRJ-1", amount="0"),
        line("R5", "PRJ-1", account="No such account"),
        line("R6", "PRJ-1", method="bitcoin"),
    ])
    assert [r["action"] for r in checked["rows"]] == ["error"] * 6
    assert checked["rows"][0]["errors"][0]["column"] == "project_code"
    assert "no customer" in checked["rows"][1]["errors"][0]["message"]
    delivery.down = True
    res = await async_client.post(f"{IMPORTS}/{job['id']}/rows", json={"rows": [{"row_no": 2, "values": line("R1", "PRJ-1")}]})
    assert res.status_code == 503 and code(res) == "DELIVERY_UNAVAILABLE"


async def test_a_closed_or_locked_month_is_an_error_while_history_is_free(async_client, setup):
    await set_start(async_client, "2026-04-01")
    await async_client.put(LOCK, json={"locked_through": "2026-05-31"})
    job = await start(async_client, 2)
    checked = await check(async_client, job["id"], [line("R1", "PRJ-1", "2026-05-10"), line("R2", "PRJ-1", "2026-06-10")])
    assert [r["action"] for r in checked["rows"]] == ["error", "create"]
    assert "locked" in checked["rows"][0]["errors"][0]["message"].lower()


async def test_the_account_is_found_by_code_or_name(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    fmt = (await async_client.get(f"{IMPORTS}/format")).json()
    allowed = next(c for c in fmt["columns"] if c["key"] == "account")["allowed"]
    assert allowed
    code_, name = allowed[0].split(" ", 1)
    job = await start(async_client, 2)
    checked = await check(async_client, job["id"], [line("R1", "PRJ-1", account=code_), line("R2", "PRJ-1", "2026-05-11", account=name.upper())])
    assert [r["action"] for r in checked["rows"]] == ["create", "create"], checked
    await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    saved = await payments(db_session)
    assert saved[0].received_in_account_id is not None and saved[0].received_in_account_id == saved[1].received_in_account_id


async def test_things_that_changed_since_the_check_stop_the_run_with_nothing_written(async_client, db_session, setup, delivery):
    acme, other, p1, p2 = setup
    await set_start(async_client, "2026-04-01")

    async def prepared(rows):
        job = await start(async_client, len(rows))
        await check(async_client, job["id"], rows)
        return job

    # the project moved to another customer
    job = await prepared([line("R1", "PRJ-1"), line("R2", "PRJ-1", "2026-05-11")])
    delivery.projects[p1.id] = type(p1)(id=p1.id, name=p1.name, client_id=uuid.UUID(other), code=p1.code)
    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 409 and code(res) == "PAYMENT_IMPORT_FAILED" and "another customer" in res.text
    assert await payments(db_session) == []
    assert (await async_client.get(f"{IMPORTS}/{job['id']}")).json()["status"] == "failed"
    delivery.projects[p1.id] = p1

    # the books start date moved
    job = await prepared([line("R4", "PRJ-1", "2026-05-10")])
    await async_client.put(BASE + "/books-start", json={"start_date": "2026-06-01"})
    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 409 and "start date" in res.text
    await async_client.put(BASE + "/books-start", json={"start_date": "2026-04-01"})

    # the month got locked
    job = await prepared([line("R3", "PRJ-1", "2026-05-10")])
    await async_client.put(LOCK, json={"locked_through": "2026-05-31"})
    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 409 and "locked" in res.text.lower()
    await db_session.rollback()
    assert await payments(db_session) == []


async def test_a_reference_taken_since_the_check_is_skipped_not_doubled(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    rows = [line("R1", "PRJ-1"), line("R2", "PRJ-1", "2026-05-11")]
    first, second = await start(async_client, 2), await start(async_client, 2)
    await check(async_client, first["id"], rows)
    await check(async_client, second["id"], rows)
    assert (await async_client.post(f"{IMPORTS}/{first['id']}/run", json={})).json()["created"] == 2
    res = await async_client.post(f"{IMPORTS}/{second['id']}/run", json={})
    assert (res.json()["created"], res.json()["skipped"]) == (0, 2)
    assert len(await payments(db_session)) == 2
    skipped = (await async_client.get(f"{IMPORTS}/{second['id']}/rows")).json()["data"]
    assert "after the file was checked" in skipped[0]["skip_reason"]


async def test_a_failing_write_leaves_nothing_behind(async_client, db_session, setup, monkeypatch):
    await set_start(async_client, "2026-04-01")
    job = await start(async_client, 3)
    await check(async_client, job["id"], [line("R1", "PRJ-1"), line("R2", "PRJ-1", "2026-05-11"), line("R3", "PRJ-1", "2026-05-12")])
    real = payment_import.PaymentService.record_payment
    calls = {"n": 0}

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 3:
            from sqlalchemy.exc import OperationalError
            raise OperationalError("INSERT", {}, Exception("disk full"))
        return await real(*args, **kwargs)

    monkeypatch.setattr(payment_import.PaymentService, "record_payment", flaky)
    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 409 and code(res) == "PAYMENT_IMPORT_FAILED"
    assert await payments(db_session) == []
    assert await db_session.scalar(select(func.count()).select_from(JournalEntry).where(JournalEntry.source_type == "payment")) == 0


async def test_a_big_file_is_checked_in_batches_and_written_with_few_queries_and_no_calls_per_row(async_client, db_session, setup, delivery):
    from sqlalchemy import event

    await set_start(async_client, "2026-04-01")
    job = await start(async_client, 1_500)
    day = date(2026, 5, 1)
    for batch in range(3):
        rows = [
            line(f"R{batch * 500 + i}", "PRJ-1", (day + timedelta(days=(batch * 500 + i) % 60)).isoformat(), str(100 + i))
            for i in range(500)
        ]
        await check(async_client, job["id"], rows, first_row=2 + batch * 500)
    queries = {"n": 0}
    engine = db_session.bind.sync_engine

    def count(*args, **kwargs):
        queries["n"] += 1

    event.listen(engine, "before_cursor_execute", count)
    calls_before = delivery.calls
    try:
        res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert res.status_code == 200, res.text
    assert res.json()["created"] == 1_500
    assert delivery.calls - calls_before <= 2  # one batched lookup, never one per row
    assert queries["n"] / 1_500 < 30  # a fixed handful per payment, whatever the table holds
    saved = await payments(db_session)
    assert len(saved) == 1_500 and len({p.receipt_no for p in saved}) == 1_500
    numbers = sorted(int(p.receipt_no.rsplit("-", 1)[-1]) for p in saved)
    assert numbers == list(range(numbers[0], numbers[0] + 1_500))  # one unbroken sequence
    assert (await async_client.post(IMPORTS, json={"file_name": "x", "total_rows": 10_001})).status_code == 422
