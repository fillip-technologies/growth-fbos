"""Other project costs file import (data import plan, step C2)."""
from datetime import date
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

import permissions
from models.finance import Expense, ExpenseCategory
from models.ledger import JournalEntry, JournalLine, LedgerAccount
from services.expense_import import check_values
from tests.conftest import BASE, FakeCrm, FakeDelivery, OTHER_ORG_ID, TEST_ORG_ID, TEST_USER_ID
from tests.test_books_start import LOCK, code, set_start

pytestmark = pytest.mark.asyncio

IMPORTS = BASE + "/expense-imports"
TODAY = date(2026, 12, 9)


async def start(client, total_rows: int, name: str = "costs.csv") -> dict:
    res = await client.post(IMPORTS, json={"file_name": name, "total_rows": total_rows})
    assert res.status_code == 201, res.text
    return res.json()


async def check(client, import_id: str, rows: list[dict], first_row: int = 2) -> dict:
    body = {"rows": [{"row_no": first_row + i, "values": values} for i, values in enumerate(rows)]}
    res = await client.post(f"{IMPORTS}/{import_id}/rows", json=body)
    assert res.status_code == 200, res.text
    return res.json()


def line(reference: str, project: str = "PRJ-1", day: str = "2026-05-10", amount: str = "45,000", **extra) -> dict:
    return {
        "reference": reference, "project_code": project, "date": day, "amount": amount, "category": "software",
        "description": "Freelance designer", **extra,
    }


async def run(client, job_id: str, **body):
    return await client.post(f"{IMPORTS}/{job_id}/run", json=body)


async def expenses(db) -> list[Expense]:
    return list((await db.execute(select(Expense).order_by(Expense.expense_date, Expense.external_ref))).scalars())


async def entries_of(db, expense_id) -> int:
    return int(await db.scalar(select(func.count()).select_from(JournalEntry).where(JournalEntry.source_id == expense_id)) or 0)


@pytest.fixture
def setup(crm: FakeCrm, delivery: FakeDelivery):
    acme = crm.add_customer("Acme")
    return delivery.add_project(acme, "Acme site", "PRJ-1"), delivery.add_project(None, "In-house", "PRJ-2")


async def test_row_rules():
    start_day = date(2026, 4, 1)
    ok = check_values(line("R1", day="15/05/2026", gst="8,100"), TODAY, start_day)
    assert ok.errors == [] and ok.data["expense_date"] == "2026-05-15" and ok.data["gst"] == "8100.00" and ok.data["amount"] == "45000.00"
    assert check_values(line("R1", day="2026-03-31"), TODAY, start_day).data["before_books_start"] is True
    assert check_values(line("R1", day="2026-04-01"), TODAY, start_day).data["before_books_start"] is False
    bad = check_values({"date": "2026-12-10", "amount": "0", "gst": "x"}, TODAY, None)
    assert {e.column for e in bad.errors} == {"reference", "project_code", "date", "amount", "gst", "category", "description"}
    assert {e.column for e in check_values(line("R1", amount="1.234"), TODAY, None).errors} == {"amount"}


async def test_it_needs_its_own_admin_permission_and_the_books_start_date(async_client, client_as):
    admin = client_as(*permissions.ALL)
    res = await admin.post(IMPORTS, json={"file_name": "p.csv", "total_rows": 1})
    assert res.status_code == 409 and code(res) == "BOOKS_START_NOT_SET", res.text
    regular = client_as(permissions.EXPENSE_READ, permissions.EXPENSE_WRITE, permissions.PAYMENT_IMPORT)
    assert (await regular.get(f"{IMPORTS}/format")).status_code == 403
    assert (await regular.post(IMPORTS, json={"file_name": "p.csv", "total_rows": 1})).status_code == 403
    assert (await regular.get(IMPORTS)).status_code == 403
    importer = client_as(permissions.EXPENSE_IMPORT)
    res = await importer.get(f"{IMPORTS}/format")
    assert res.status_code == 200
    fmt = res.json()
    assert {c["key"] for c in fmt["columns"]} == {"reference", "project_code", "date", "amount", "gst", "category", "description", "account"}
    assert any("GST" in rule and "classified" in rule for rule in fmt["rules"])
    assert "software Software & cloud" in next(c for c in fmt["columns"] if c["key"] == "category")["allowed"]


async def test_a_file_is_checked_then_imported_as_approved_paid_expenses(async_client, db_session, setup, control):
    acme_project, inhouse = setup
    await set_start(async_client, "2026-04-01")
    job = await start(async_client, 3)
    checked = await check(async_client, job["id"], [
        line("R1", "PRJ-1", "2026-05-10", "45,000", gst="8,100", category="Software & Cloud"),
        line("R2", "prj-2", "2026-03-15", "2,500.50", category="TRAVEL"),
        line("R3", "PRJ-2", "2026-05-11", "1000"),
    ])
    assert [r["action"] for r in checked["rows"]] == ["create"] * 3
    assert checked["rows"][1]["before_books_start"] is True and checked["rows"][1]["project_name"] == "In-house"
    assert checked["rows"][0]["category_code"] == "software" and checked["rows"][0]["gst"] == "8100.00"
    assert await expenses(db_session) == []  # checking records nothing

    res = await run(async_client, job["id"])
    assert res.status_code == 200, res.text
    assert (res.json()["status"], res.json()["created"], res.json()["skipped"]) == ("imported", 3, 0)
    saved = {e.external_ref: e for e in await expenses(db_session)}
    first = saved["R1"]
    assert (first.amount, first.tax_amount, first.expense_date, first.payment_status, first.paid_on) == (
        Decimal("45000.00"), Decimal("8100.00"), date(2026, 5, 10), "paid", date(2026, 5, 10))
    assert first.approval_status == "approved" and first.approval_request_id is None and first.work_unit_id == acme_project.id
    assert first.created_by == TEST_USER_ID and first.decided_by == TEST_USER_ID and "costs.csv" in first.decision_comment
    assert saved["R2"].history_only is True and saved["R3"].history_only is False and saved["R2"].work_unit_id == inhouse.id
    assert control.raised == []  # no approval request
    # posted ones have entries with the project on the cost line; the history one has none
    assert await entries_of(db_session, first.id) == 1 and await entries_of(db_session, saved["R2"].id) == 0
    lines = (await db_session.execute(
        select(JournalLine, LedgerAccount.code).join(LedgerAccount, LedgerAccount.id == JournalLine.account_id)
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id).where(JournalEntry.source_id == first.id)
    )).all()
    assert all(l.work_unit_id == acme_project.id for l, _ in lines if l.debit > 0)
    # no split is given, so the GST posts as an expense typed without one does
    assert [(c, l.debit) for l, c in lines if c == "1209"] == [("1209", Decimal("8100.00"))]
    assert sum(l.debit for l, _ in lines) == sum(l.credit for l, _ in lines) == Decimal("53100.00")
    rows = (await async_client.get(f"{IMPORTS}/{job['id']}/rows")).json()["data"]
    assert [r["outcome"] for r in rows] == ["created"] * 3 and all(r["expense_id"] for r in rows)
    shown = (await async_client.get(f"{BASE}/expenses/{first.id}")).json()
    assert shown["external_ref"] == "R1" and shown["approval_status"] == "approved"
    assert (await run(async_client, job["id"])).status_code == 409


async def test_a_cost_above_the_approval_threshold_is_still_approved_with_no_request(async_client, db_session, setup, control):
    await async_client.patch(f"{BASE}/settings", json={"expense_approval_threshold": "10000"})
    await set_start(async_client, "2026-04-01")
    job = await start(async_client, 1)
    await check(async_client, job["id"], [line("BIG", amount="5,00,000")])
    assert (await run(async_client, job["id"])).status_code == 200
    (expense,) = await expenses(db_session)
    assert expense.approval_status == "approved" and expense.approval_request_id is None and control.raised == []
    # a typed one of the same size would have waited
    typed = await async_client.post(BASE + "/expenses", json={
        "category_id": str(expense.category_id), "description": "x", "expense_date": "2026-05-10", "amount": "500000",
    })
    assert typed.json()["approval_status"] == "pending_approval"


async def test_before_on_and_after_the_start_date(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    job = await start(async_client, 3)
    await check(async_client, job["id"], [
        line("B", day="2026-03-31"), line("O", day="2026-04-01"), line("A", day="2026-04-02"),
    ])
    await run(async_client, job["id"])
    saved = {e.external_ref: e for e in await expenses(db_session)}
    assert (saved["B"].history_only, saved["O"].history_only, saved["A"].history_only) == (True, False, False)
    assert [await entries_of(db_session, saved[k].id) for k in "BOA"] == [0, 1, 1]


async def test_running_a_file_twice_adds_nothing_and_says_what_differs(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    rows = [line("R1"), line("R2", day="2026-05-11")]
    first = await start(async_client, 2)
    await check(async_client, first["id"], rows)
    assert (await run(async_client, first["id"])).json()["created"] == 2
    existing = {e.external_ref: e for e in await expenses(db_session)}

    again = await start(async_client, 3)
    checked = await check(async_client, again["id"], [*rows, line("R2", amount="9", day="2026-05-12")][:2] + [line("r1 ", amount="46,000")], first_row=2)
    assert [r["action"] for r in checked["rows"]][:2] == ["skip", "skip"]
    assert checked["rows"][0]["expense_id"] == str(existing["R1"].id)
    assert checked["rows"][2]["action"] == "error"  # r1 again in the same file
    third = await start(async_client, 1)
    differing = (await check(async_client, third["id"], [line("R1", amount="46,000", day="2026-05-12", category="travel")]))["rows"][0]
    assert differing["action"] == "skip" and differing["expense_id"] == str(existing["R1"].id)
    text = " ".join(w["message"] for w in differing["warnings"])
    assert "amount" in text and "date" in text and "category" in text
    done = (await run(async_client, third["id"])).json()
    assert (done["created"], done["skipped"]) == (0, 1) and len(await expenses(db_session)) == 2


async def test_two_jobs_checked_before_either_runs_add_each_cost_once(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    rows = [line("R1"), line("R2", day="2026-05-11")]
    one, two = await start(async_client, 2), await start(async_client, 2)
    await check(async_client, one["id"], rows)
    await check(async_client, two["id"], rows)
    assert (await run(async_client, one["id"])).json()["created"] == 2
    res = await run(async_client, two["id"])
    assert (res.json()["created"], res.json()["skipped"]) == (0, 2)
    assert len(await expenses(db_session)) == 2
    skipped = (await async_client.get(f"{IMPORTS}/{two['id']}/rows")).json()["data"]
    assert "after the file was checked" in skipped[0]["skip_reason"]


async def test_references_ignore_capitals_and_spaces_and_each_company_has_its_own(async_client, db_session, setup, delivery):
    await set_start(async_client, "2026-04-01")
    first = await start(async_client, 1)
    await check(async_client, first["id"], [line("INV-1")])
    await run(async_client, first["id"])
    job = await start(async_client, 3)
    await check(async_client, job["id"], [line("inv-2", day="2026-05-11")], first_row=2)
    checked = await check(async_client, job["id"], [line(" INV-2 ", day="2026-05-12"), line(" inv-1", day="2026-05-13")], first_row=3)
    assert checked["rows"][0]["action"] == "error" and "Row 2" in checked["rows"][0]["errors"][0]["message"]
    assert checked["rows"][1]["action"] == "skip"
    # another company's cost with the same reference is not this company's
    db_session.add(Expense(
        id=uuid.uuid4(), organization_id=OTHER_ORG_ID, category_id=(await expenses(db_session))[0].category_id, description="x",
        expense_date=date(2026, 5, 1), amount=Decimal("1"), tax_amount=Decimal("0"), currency="INR", created_by=TEST_USER_ID,
        external_ref="OTHER-ORG-REF",
    ))
    await db_session.commit()
    job2 = await start(async_client, 1)
    assert (await check(async_client, job2["id"], [line("other-org-ref")]))["rows"][0]["action"] == "create"


async def test_the_same_project_date_and_amount_under_another_reference_only_warns(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    first = await start(async_client, 1)
    await check(async_client, first["id"], [line("R1")])
    await run(async_client, first["id"])
    job = await start(async_client, 2)
    rows = (await check(async_client, job["id"], [line("R2"), line("R3")]))["rows"]
    assert [r["action"] for r in rows] == ["create", "create"]
    assert "R1" in rows[0]["warnings"][0]["message"] and "Row 2" in rows[1]["warnings"][0]["message"]


async def test_categories_by_code_or_name_and_the_ways_they_go_wrong(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    org = TEST_ORG_ID
    db_session.add_all([
        ExpenseCategory(organization_id=org, code="twin_a", name="Twin", is_active=True),
        ExpenseCategory(organization_id=org, code="twin_b", name="Twin", is_active=True),
        ExpenseCategory(organization_id=org, code="old", name="Old stuff", is_active=False),
    ])
    await db_session.commit()
    job = await start(async_client, 6)
    rows = (await check(async_client, job["id"], [
        line("C1", category="SOFTWARE"), line("C2", category=" professional fees "), line("C3", category="twin"),
        line("C4", category="old"), line("C5", category="nothing like it"), line("C6", category="twin_a"),
    ]))["rows"]
    assert [r["action"] for r in rows] == ["create", "create", "error", "error", "error", "create"]
    assert rows[1]["category_code"] == "professional_fees"
    assert "twin_a" in rows[2]["errors"][0]["message"] and "twin_b" in rows[2]["errors"][0]["message"]
    assert "switched off" in rows[3]["errors"][0]["message"] and "software Software & cloud" in rows[3]["errors"][0]["message"]
    assert "software Software & cloud" in rows[4]["errors"][0]["message"] and "old" not in rows[4]["errors"][0]["message"].split("Use one of:")[1]


async def test_the_category_text_listed_in_the_format_is_accepted_and_errors_list_the_same_form(async_client, setup):
    await set_start(async_client, "2026-04-01")
    allowed = next(c for c in (await async_client.get(f"{IMPORTS}/format")).json()["columns"] if c["key"] == "category")["allowed"]
    listed = next(a for a in allowed if a.startswith("bank_charges"))
    job = await start(async_client, 3)
    rows = (await check(async_client, job["id"], [
        line("L1", category=listed), line("L2", day="2026-05-11", category=listed.upper()), line("L3", day="2026-05-12", category="nope"),
    ]))["rows"]
    assert [r["action"] for r in rows] == ["create", "create", "error"], rows
    assert rows[0]["category_code"] == "bank_charges"
    message = rows[2]["errors"][0]["message"]
    assert all(item in message for item in allowed)  # every usable one, written as the format lists it


async def test_the_account_is_found_by_code_or_name_like_payments(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    allowed = next(c for c in (await async_client.get(f"{IMPORTS}/format")).json()["columns"] if c["key"] == "account")["allowed"]
    code_, name = allowed[0].split(" ", 1)
    job = await start(async_client, 3)
    rows = (await check(async_client, job["id"], [
        line("A1", account=code_), line("A2", day="2026-05-11", account=name.upper()), line("A3", day="2026-05-12", account="nope"),
    ]))["rows"]
    assert [r["action"] for r in rows] == ["create", "create", "error"]
    await run(async_client, job["id"], skip_errors=True)
    saved = await expenses(db_session)
    assert saved[0].paid_from_account_id is not None and saved[0].paid_from_account_id == saved[1].paid_from_account_id


async def test_a_project_without_a_customer_is_fine_and_an_unknown_project_is_not(async_client, setup):
    await set_start(async_client, "2026-04-01")
    job = await start(async_client, 2)
    rows = (await check(async_client, job["id"], [line("P1", "PRJ-2"), line("P2", "PRJ-NOPE", day="2026-05-11")]))["rows"]
    assert [r["action"] for r in rows] == ["create", "error"] and rows[1]["errors"][0]["column"] == "project_code"


async def test_a_closed_or_locked_month_is_an_error_at_check_and_stops_a_run_if_it_changed(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    await async_client.put(LOCK, json={"locked_through": "2026-05-31"})
    job = await start(async_client, 3)
    rows = (await check(async_client, job["id"], [line("L1", day="2026-05-10"), line("L2", day="2026-06-10"), line("L3", day="2026-03-10")]))["rows"]
    assert [r["action"] for r in rows] == ["error", "create", "create"]  # history before the start is free
    assert "locked" in rows[0]["errors"][0]["message"].lower()

    fresh = await start(async_client, 1)
    await check(async_client, fresh["id"], [line("L4", day="2026-06-15")])
    await async_client.put(LOCK, json={"locked_through": "2026-06-30"})
    res = await run(async_client, fresh["id"])
    assert res.status_code == 409 and code(res) == "EXPENSE_IMPORT_FAILED" and "locked" in res.text.lower()
    await db_session.rollback()
    assert await expenses(db_session) == []
    assert (await async_client.get(f"{IMPORTS}/{fresh['id']}")).json()["status"] == "failed"


async def test_a_failure_part_way_writes_nothing(async_client, db_session, setup, monkeypatch):
    from services import ledger_postings

    await set_start(async_client, "2026-04-01")
    job = await start(async_client, 3)
    await check(async_client, job["id"], [line("F1"), line("F2", day="2026-05-11"), line("F3", day="2026-05-12")])
    real = ledger_postings.sync_expense
    calls = {"n": 0}

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            from finance.errors import TaxConfigError

            raise TaxConfigError("SERIES_TEMPLATE_MISSING", "No number format is set")
        return await real(*args, **kwargs)

    monkeypatch.setattr(ledger_postings, "sync_expense", flaky)
    res = await run(async_client, job["id"])
    assert res.status_code == 409 and code(res) == "EXPENSE_IMPORT_FAILED", res.text
    monkeypatch.undo()
    await db_session.rollback()
    assert await expenses(db_session) == []
    assert (await db_session.scalar(select(func.count()).select_from(JournalEntry))) == 0
    assert (await async_client.get(f"{IMPORTS}/{job['id']}")).json()["status"] == "failed"


async def test_a_reference_clash_at_the_database_says_a_reference_is_used_twice(async_client, db_session, setup, monkeypatch):
    from services import ledger_postings

    await set_start(async_client, "2026-04-01")
    job = await start(async_client, 1)
    await check(async_client, job["id"], [line("R1")])

    async def clash(*args, **kwargs):
        raise IntegrityError("INSERT", {}, Exception("Duplicate entry 'x' for key 'uq_expenses_org_external_ref'"))

    monkeypatch.setattr(ledger_postings, "sync_expense", clash)
    res = await run(async_client, job["id"])
    assert res.status_code == 409 and "used twice" in res.json()["detail"]["message"].lower()


async def test_the_database_holds_one_expense_per_reference_in_a_company(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    job = await start(async_client, 1)
    await check(async_client, job["id"], [line("R1")])
    await run(async_client, job["id"])
    (first,) = await expenses(db_session)
    db_session.add(Expense(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, category_id=first.category_id, description="x", expense_date=date(2026, 5, 1),
        amount=Decimal("1"), tax_amount=Decimal("0"), currency="INR", created_by=TEST_USER_ID, external_ref="R1",
    ))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_delivery_down_refuses_and_a_file_is_limited_to_2000_rows(async_client, setup, delivery):
    await set_start(async_client, "2026-04-01")
    assert (await async_client.post(IMPORTS, json={"file_name": "x", "total_rows": 2000})).status_code == 201
    res = await async_client.post(IMPORTS, json={"file_name": "x", "total_rows": 2001})
    assert res.status_code == 422 and "2,000" in res.text
    fmt = (await async_client.get(f"{IMPORTS}/format")).json()
    assert fmt["max_rows"] == 2000 and fmt["max_batch_rows"] == 500 and any("2,000" in r for r in fmt["rules"])
    job = await start(async_client, 1)
    delivery.down = True
    res = await async_client.post(f"{IMPORTS}/{job['id']}/rows", json={"rows": [{"row_no": 2, "values": line("R1")}]})
    assert res.status_code == 503 and code(res) == "DELIVERY_UNAVAILABLE"
    res = await async_client.post(f"{IMPORTS}/{job['id']}/rows", json={"rows": [{"row_no": 2 + i, "values": line(f"R{i}")} for i in range(501)]})
    assert res.status_code == 422


async def test_history_costs_stay_out_of_the_books_and_blocks_moving_the_date(async_client, db_session, setup):
    await set_start(async_client, "2026-04-01")
    job = await start(async_client, 1)
    await check(async_client, job["id"], [line("H1", day="2026-02-01")])
    await run(async_client, job["id"])
    res = await async_client.put(BASE + "/books-start", json={"start_date": "2026-01-01"})
    assert res.status_code == 422  # the history cost would fall on or after the new date
