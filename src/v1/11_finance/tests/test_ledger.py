"""The ledger (Money plan phase 1): chart, posting rules, reversals, periods, internal postings, reports."""
from decimal import Decimal
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, select

import permissions
from models.ledger import JournalEntry, JournalLine
from services import org_fiscal
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID
from tests.test_expenses import APPROVER_ID, category_id, record

pytestmark = pytest.mark.asyncio


async def accounts(client) -> dict[str, dict]:
    res = await client.get(f"{BASE}/ledger-accounts")
    assert res.status_code == 200, res.text
    return {a["system_key"] or a["code"]: a for a in res.json()["data"]}


async def entry(client, entry_id: str) -> dict:
    res = await client.get(f"{BASE}/journal-entries/{entry_id}")
    assert res.status_code == 200, res.text
    return res.json()


def lines_by_key(body: dict, chart: dict[str, dict]) -> dict[str, tuple[str, str]]:
    by_id = {a["id"]: key for key, a in chart.items()}
    return {by_id[line["account"]["id"]]: (line["debit"], line["credit"]) for line in body["lines"]}


async def assert_books_balance(db_session) -> None:
    """Every entry, and so the whole ledger, has debits equal to credits."""
    rows = (
        await db_session.execute(
            select(JournalLine.entry_id, func.sum(JournalLine.debit), func.sum(JournalLine.credit)).group_by(JournalLine.entry_id)
        )
    ).all()
    for _, debit, credit in rows:
        assert Decimal(str(debit)) == Decimal(str(credit))


# --------------------------------------------------------------------------- chart of accounts


async def test_the_template_chart_is_there_on_first_use(admin):
    chart = await accounts(admin)
    assert chart["bank"]["code"] == "1010" and chart["bank"]["is_system"]
    assert chart["expenses_payable"]["account_type"] == "liability"
    assert chart["opening_balance_equity"]["account_type"] == "equity"
    assert len(chart) == len(await accounts(admin))  # seeding twice adds nothing


async def test_a_system_account_can_be_renamed_but_not_retyped_or_switched_off(admin):
    bank = (await accounts(admin))["bank"]
    renamed = await admin.patch(f"{BASE}/ledger-accounts/{bank['id']}", json={"name": "HDFC current account"})
    assert renamed.status_code == 200 and renamed.json()["name"] == "HDFC current account"
    for change in ({"account_type": "expense"}, {"is_active": False}, {"code": "9999"}):
        res = await admin.patch(f"{BASE}/ledger-accounts/{bank['id']}", json=change)
        assert res.status_code == 409, res.text
        assert res.json()["detail"]["code"] == "SYSTEM_ACCOUNT_LOCKED"


async def test_sub_accounts_take_the_parent_type_and_codes_are_unique(admin):
    bank = (await accounts(admin))["bank"]
    made = await admin.post(
        f"{BASE}/ledger-accounts", json={"code": "1011", "name": "ICICI", "account_type": "asset", "parent_id": bank["id"]}
    )
    assert made.status_code == 201, made.text
    assert made.json()["sub_type"] == "bank" and not made.json()["is_system"]
    again = await admin.post(f"{BASE}/ledger-accounts", json={"code": "1011", "name": "x", "account_type": "asset"})
    assert again.status_code == 409
    wrong = await admin.post(
        f"{BASE}/ledger-accounts", json={"code": "1012", "name": "x", "account_type": "expense", "parent_id": bank["id"]}
    )
    assert wrong.status_code == 422
    money = await admin.get(f"{BASE}/money-accounts")
    assert {a["code"] for a in money.json()["data"]} >= {"1000", "1010", "1011"}
    assert money.json()["default_account_id"] == bank["id"]


async def test_another_organizations_account_is_not_found(admin, client_as):
    bank = (await accounts(admin))["bank"]
    other = client_as(*permissions.ALL, org_id=OTHER_ORG_ID)
    assert (await other.get(f"{BASE}/ledger-accounts/{bank['id']}")).status_code == 404


# --------------------------------------------------------------------------- expenses


async def test_an_unpaid_expense_is_owed_then_paid_from_the_bank(admin, db_session):
    chart = await accounts(admin)
    expense = await record(admin)  # travel 12,000 + GST 600, unpaid, 10 Oct 2026
    assert len(expense["ledger_entries"]) == 1
    recorded = await entry(admin, expense["ledger_entries"][0]["id"])
    assert recorded["entry_no"] == "JV/2026-27/00001"
    assert recorded["source_type"] == "expense" and recorded["source_id"] == expense["id"]
    assert lines_by_key(recorded, chart) == {
        "expense_travel": ("12000.00", "0.00"),
        "gst_input_unclassified": ("600.00", "0.00"),
        "expenses_payable": ("0.00", "12600.00"),
    }

    paid = await admin.patch(f"{BASE}/expenses/{expense['id']}", json={"payment_status": "paid", "paid_on": "2026-10-20"})
    assert paid.status_code == 200, paid.text
    refs = paid.json()["ledger_entries"]
    assert [r["entry_no"] for r in refs] == ["JV/2026-27/00001", "JV/2026-27/00002"]
    payment = await entry(admin, refs[1]["id"])
    assert payment["entry_date"] == "2026-10-20"
    assert lines_by_key(payment, chart) == {"expenses_payable": ("12600.00", "0.00"), "bank": ("0.00", "12600.00")}
    await assert_books_balance(db_session)


async def test_an_expense_paid_on_the_day_comes_straight_from_the_chosen_account(admin):
    chart = await accounts(admin)
    expense = await record(admin, payment_status="paid", tax_amount="0", paid_from_account_id=chart["cash"]["id"])
    assert len(expense["ledger_entries"]) == 1
    body = await entry(admin, expense["ledger_entries"][0]["id"])
    assert lines_by_key(body, chart) == {"expense_travel": ("12000.00", "0.00"), "cash": ("0.00", "12000.00")}


async def test_paid_from_must_be_a_bank_or_cash_account(admin):
    chart = await accounts(admin)
    res = await admin.post(
        f"{BASE}/expenses",
        json={"category_id": await category_id(admin), "description": "x", "expense_date": "2026-10-01", "amount": "1",
              "paid_from_account_id": chart["expense_rent"]["id"]},
    )
    assert res.status_code == 422


async def test_changing_an_expense_reverses_its_entry_and_posts_a_new_one(admin, db_session):
    expense = await record(admin)
    first = expense["ledger_entries"][0]
    changed = await admin.patch(f"{BASE}/expenses/{expense['id']}", json={"amount": "15000"})
    refs = changed.json()["ledger_entries"]
    assert len(refs) == 1 and refs[0]["id"] != first["id"] and refs[0]["total"] == "15600.00"
    old = await entry(admin, first["id"])
    assert old["status"] == "reversed" and old["reversed_by_id"]
    reversal = await entry(admin, old["reversed_by_id"])
    assert reversal["reversal_of_id"] == first["id"] and reversal["source_event"] == f"reversal:{old['entry_no']}"
    new = await entry(admin, refs[0]["id"])
    assert new["source_event"] == "recorded#2"

    # A change that does not touch the money posts nothing new.
    same = await admin.patch(f"{BASE}/expenses/{expense['id']}", json={"notes": "receipt attached"})
    assert same.json()["ledger_entries"] == refs
    await assert_books_balance(db_session)


async def test_deleting_an_expense_reverses_its_entries(admin, db_session):
    chart = await accounts(admin)
    expense = await record(admin)
    assert (await admin.delete(f"{BASE}/expenses/{expense['id']}")).status_code == 204
    rows = (await admin.get(f"{BASE}/journal-entries", params={"source_id": expense["id"]})).json()["data"]
    assert sorted(r["status"] for r in rows) == ["posted", "reversed"]
    travel = (await accounts(admin))["expense_travel"]
    assert travel["balance"] == "0.00" and travel["debit_total"] == "12000.00"
    assert chart  # the chart is still there
    await assert_books_balance(db_session)


async def test_an_expense_waiting_for_approval_posts_only_once_approved(admin, client_as, control):
    await admin.patch(f"{BASE}/settings", json={"expense_approval_threshold": "10000"})
    expense = await record(client_as(*permissions.ALL))
    assert expense["approval_status"] == "pending_approval" and expense["ledger_entries"] == []
    approver = client_as(permissions.EXPENSE_APPROVE, permissions.EXPENSE_READ, user_id=APPROVER_ID)
    decided = await approver.post(f"{BASE}/expenses/{expense['id']}/decisions", json={"decision": "approve"})
    assert decided.status_code == 200, decided.text
    assert decided.json()["approval_status"] == "approved" and len(decided.json()["ledger_entries"]) == 1


async def test_a_foreign_currency_expense_is_not_posted_yet(admin):
    expense = await record(admin, currency="USD")
    assert expense["ledger_entries"] == []


# --------------------------------------------------------------------------- periods


async def test_the_fiscal_year_has_twelve_months_from_the_company_start(admin):
    res = await admin.get(f"{BASE}/accounting-periods", params={"on": "2026-10-10"})
    months = res.json()["data"]
    assert len(months) == 12
    assert months[0]["starts_on"] == "2026-04-01" and months[-1]["ends_on"] == "2027-03-31"
    assert {m["fiscal_year"] for m in months} == {"2026-27"}


async def test_a_company_year_from_identity_is_used(admin, monkeypatch):
    async def january(_organization_id):
        return "01-01"

    monkeypatch.setattr(org_fiscal, "fiscal_year_start", january)
    months = (await admin.get(f"{BASE}/accounting-periods", params={"on": "2026-10-10"})).json()["data"]
    assert months[0]["starts_on"] == "2026-01-01" and months[-1]["ends_on"] == "2026-12-31"
    assert months[0]["fiscal_year"] == "2026"


async def test_a_closed_month_refuses_changes_until_reopened_with_a_reason(admin, control):
    expense = await record(admin)
    october = next(
        m for m in (await admin.get(f"{BASE}/accounting-periods", params={"on": "2026-10-10"})).json()["data"]
        if m["starts_on"] == "2026-10-01"
    )
    closed = await admin.patch(f"{BASE}/accounting-periods/{october['id']}", json={"status": "closed"})
    assert closed.status_code == 200 and closed.json()["status"] == "closed"

    edit = await admin.patch(f"{BASE}/expenses/{expense['id']}", json={"amount": "1"})
    assert edit.status_code == 409 and edit.json()["detail"]["code"] == "PERIOD_CLOSED"
    assert (await admin.delete(f"{BASE}/expenses/{expense['id']}")).status_code == 409
    new = await admin.post(
        f"{BASE}/expenses",
        json={"category_id": await category_id(admin), "description": "x", "expense_date": "2026-10-05", "amount": "1"},
    )
    assert new.status_code == 409
    assert control.raised == []  # refused before anything was asked of approvals

    no_reason = await admin.patch(f"{BASE}/accounting-periods/{october['id']}", json={"status": "open"})
    assert no_reason.status_code == 422
    reopened = await admin.patch(
        f"{BASE}/accounting-periods/{october['id']}", json={"status": "open", "reason": "Missed a hotel bill"}
    )
    assert reopened.status_code == 200 and reopened.json()["reopen_reason"] == "Missed a hotel bill"
    assert (await admin.patch(f"{BASE}/expenses/{expense['id']}", json={"amount": "1"})).status_code == 200


# --------------------------------------------------------------------------- manual journals


async def test_a_manual_entry_must_balance(admin, db_session):
    chart = await accounts(admin)
    unbalanced = await admin.post(
        f"{BASE}/journal-entries",
        json={"entry_date": "2026-10-01", "memo": "Capital", "lines": [
            {"account_id": chart["bank"]["id"], "debit": "100000"},
            {"account_id": chart["capital"]["id"], "credit": "90000"},
        ]},
    )
    assert unbalanced.status_code == 422 and unbalanced.json()["detail"]["code"] == "ENTRY_NOT_BALANCED"
    both_sides = await admin.post(
        f"{BASE}/journal-entries",
        json={"entry_date": "2026-10-01", "memo": "x", "lines": [
            {"account_id": chart["bank"]["id"], "debit": "1", "credit": "1"},
            {"account_id": chart["capital"]["id"], "credit": "1"},
        ]},
    )
    assert both_sides.status_code == 422
    made = await admin.post(
        f"{BASE}/journal-entries",
        json={"entry_date": "2026-10-01", "memo": "Owners bring in capital", "lines": [
            {"account_id": chart["bank"]["id"], "debit": "100000"},
            {"account_id": chart["capital"]["id"], "credit": "100000"},
        ]},
    )
    assert made.status_code == 201, made.text
    assert made.json()["source_type"] == "manual_journal" and made.json()["total"] == "100000.00"
    assert (await accounts(admin))["capital"]["balance"] == "100000.00"
    await assert_books_balance(db_session)


async def test_manual_entries_are_reversed_by_hand_and_record_entries_are_not(admin):
    chart = await accounts(admin)
    made = (await admin.post(
        f"{BASE}/journal-entries",
        json={"entry_date": "2026-10-01", "memo": "Capital", "lines": [
            {"account_id": chart["bank"]["id"], "debit": "500"},
            {"account_id": chart["capital"]["id"], "credit": "500"},
        ]},
    )).json()
    first = await admin.post(f"{BASE}/journal-entries/{made['id']}/reversals", json={})
    again = await admin.post(f"{BASE}/journal-entries/{made['id']}/reversals", json={})
    assert first.status_code == 201 and again.json()["id"] == first.json()["id"]
    assert (await admin.post(f"{BASE}/journal-entries/{first.json()['id']}/reversals", json={})).status_code == 409

    expense = await record(admin)
    refused = await admin.post(f"{BASE}/journal-entries/{expense['ledger_entries'][0]['id']}/reversals", json={})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "ENTRY_NOT_REVERSIBLE"


async def test_a_switched_off_account_takes_no_postings(admin):
    made = (await admin.post(f"{BASE}/ledger-accounts", json={"code": "5999", "name": "Old", "account_type": "expense"})).json()
    await admin.patch(f"{BASE}/ledger-accounts/{made['id']}", json={"is_active": False})
    bank = (await accounts(admin))["bank"]
    res = await admin.post(
        f"{BASE}/journal-entries",
        json={"entry_date": "2026-10-01", "memo": "x", "lines": [
            {"account_id": made["id"], "debit": "1"}, {"account_id": bank["id"], "credit": "1"},
        ]},
    )
    assert res.status_code == 422


# --------------------------------------------------------------------------- reports


async def test_trial_balance_and_account_transactions(admin):
    chart = await accounts(admin)
    await record(admin, expense_date="2026-10-10", payment_status="paid", tax_amount="0", amount="1000")
    await record(admin, expense_date="2026-11-10", payment_status="paid", tax_amount="0", amount="500")
    trial = (await admin.get(f"{BASE}/trial-balance", params={"as_of": "2026-12-31"})).json()
    assert trial["total_debit"] == trial["total_credit"] == "1500.00"
    rows = {row["account"]["code"]: row for row in trial["data"]}
    assert rows["1010"]["credit"] == "1500.00" and rows["5120"]["debit"] == "1500.00"
    october_only = (await admin.get(f"{BASE}/trial-balance", params={"as_of": "2026-10-31"})).json()
    assert october_only["total_debit"] == "1000.00"

    ledger = (await admin.get(
        f"{BASE}/ledger-accounts/{chart['bank']['id']}/transactions", params={"from": "2026-11-01"}
    )).json()
    assert ledger["opening_balance"] == "-1000.00"
    assert [row["balance"] for row in ledger["data"]] == ["-1500.00"]
    assert ledger["closing_balance"] == "-1500.00"


# --------------------------------------------------------------------------- opening balances


async def test_opening_balances_balance_against_the_adjustments_account(admin, db_session):
    chart = await accounts(admin)
    body = {"as_of": "2026-03-31", "lines": [
        {"account_id": chart["bank"]["id"], "debit": "250000"},
        {"account_id": chart["cash"]["id"], "debit": "5000"},
        {"account_id": chart["loans"]["id"], "credit": "100000"},
    ]}
    res = await admin.put(f"{BASE}/opening-balances", json=body)
    assert res.status_code == 200, res.text
    assert res.json()["as_of"] == "2026-03-31" and res.json()["balancing_amount"] == "-155000.00"
    assert len(res.json()["data"]) == 3
    assert (await accounts(admin))["opening_balance_equity"]["balance"] == "155000.00"

    replaced = await admin.put(f"{BASE}/opening-balances", json={"as_of": "2026-03-31", "lines": body["lines"][:1]})
    assert replaced.json()["balancing_amount"] == "-250000.00"
    after = await accounts(admin)
    assert after["cash"]["balance"] == "0.00" and after["loans"]["balance"] == "0.00"
    cleared = await admin.put(f"{BASE}/opening-balances", json={"as_of": "2026-03-31", "lines": []})
    assert cleared.json()["entry"] is None
    await assert_books_balance(db_session)


# --------------------------------------------------------------------------- investments and income


async def test_an_investment_bought_matured_and_its_interest(admin, db_session):
    chart = await accounts(admin)
    made = await admin.post(
        f"{BASE}/investments",
        json={"name": "FD 1 year", "investment_type": "fixed_deposit", "principal": "100000", "start_date": "2026-04-10"},
    )
    assert made.status_code == 201, made.text
    bought = await entry(admin, made.json()["ledger_entries"][0]["id"])
    assert lines_by_key(bought, chart) == {"investments": ("100000.00", "0.00"), "bank": ("0.00", "100000.00")}

    income = await admin.post(
        f"{BASE}/income-entries",
        json={"income_type": "interest", "amount": "7000", "tax_deducted": "700", "received_on": "2027-01-10",
              "investment_id": made.json()["id"]},
    )
    assert income.status_code == 201, income.text
    received = await entry(admin, income.json()["ledger_entries"][0]["id"])
    assert lines_by_key(received, chart) == {
        "bank": ("6300.00", "0.00"), "tds_receivable": ("700.00", "0.00"), "interest_income": ("0.00", "7000.00"),
    }

    matured = await admin.patch(
        f"{BASE}/investments/{made.json()['id']}",
        json={"status": "matured", "maturity_date": "2027-02-10", "current_value": "101000"},
    )
    refs = matured.json()["ledger_entries"]
    assert len(refs) == 2
    closing = await entry(admin, refs[1]["id"])
    assert lines_by_key(closing, chart) == {
        "bank": ("101000.00", "0.00"), "investments": ("0.00", "100000.00"), "investment_gains": ("0.00", "1000.00"),
    }
    after = await accounts(admin)
    assert after["investments"]["balance"] == "0.00"
    await assert_books_balance(db_session)


# --------------------------------------------------------------------------- postings from other services


def posting(**overrides) -> dict:
    return {
        "organization_id": str(TEST_ORG_ID),
        "source_service": "people",
        "source_type": "payroll_run",
        "source_id": "0191f3a2-0099-7099-8099-000000000001",
        "source_event": "approved",
        "entry_date": "2026-10-31",
        "memo": "October payroll",
        "lines": [
            {"system_key": "salaries", "debit": "300000"},
            {"system_key": "tds_payable", "credit": "30000"},
            {"account_code": "2200", "credit": "270000", "party_type": "employee"},
        ],
        **overrides,
    }


async def test_another_service_posts_once_per_event(admin):
    from main import app
    import httpx

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as internal:
        first = await internal.post(f"{BASE}/internal/postings", json=posting())
        assert first.status_code == 201, first.text
        again = await internal.post(f"{BASE}/internal/postings", json=posting())
        assert again.status_code == 200 and again.json()["id"] == first.json()["id"]
        different = await internal.post(
            f"{BASE}/internal/postings",
            json=posting(lines=[{"system_key": "salaries", "debit": "1"}, {"system_key": "salary_payable", "credit": "1"}]),
        )
        assert different.status_code == 409 and different.json()["detail"]["code"] == "SOURCE_ALREADY_POSTED"
        reserved = await internal.post(f"{BASE}/internal/postings", json=posting(source_service="finance"))
        assert reserved.status_code == 422
        unknown = await internal.post(
            f"{BASE}/internal/postings",
            json=posting(source_event="x", lines=[{"account_code": "0000", "debit": "1"}, {"system_key": "bank", "credit": "1"}]),
        )
        assert unknown.status_code == 422

        key = {k: posting()[k] for k in ("organization_id", "source_service", "source_type", "source_id", "source_event")}
        reversal = await internal.post(f"{BASE}/internal/postings/reversals", json=key)
        assert reversal.status_code == 201 and reversal.json()["reversal_of_id"] == first.json()["id"]
        missing = await internal.post(f"{BASE}/internal/postings/reversals", json={**key, "source_event": "paid"})
        assert missing.status_code == 404

    salaries = (await accounts(admin))["salaries"]
    assert salaries["balance"] == "0.00" and salaries["debit_total"] == "300000.00"


async def test_entries_are_numbered_in_order_per_fiscal_year(admin, db_session):
    await record(admin, expense_date="2026-10-01")
    await record(admin, expense_date="2027-04-02")
    numbers = (await db_session.execute(select(JournalEntry.entry_no).order_by(JournalEntry.entry_no))).scalars().all()
    assert numbers == ["JV/2026-27/00001", "JV/2027-28/00001"]


async def test_reading_the_books_needs_its_own_permission(client_as):
    expenses_only = client_as(permissions.EXPENSE_READ, permissions.EXPENSE_WRITE)
    assert (await expenses_only.get(f"{BASE}/ledger-accounts")).status_code == 403
    assert (await expenses_only.get(f"{BASE}/money-accounts")).status_code == 200


async def test_setting_the_default_account_needs_ledger_manage(client_as, admin):
    bank = (await accounts(admin))["bank"]
    setup_only = client_as(permissions.SETUP_MANAGE)
    res = await setup_only.patch(f"{BASE}/settings", json={"default_money_account_id": bank["id"]})
    assert res.status_code == 403
    ok = await client_as(*permissions.ALL).patch(f"{BASE}/settings", json={"default_money_account_id": bank["id"]})
    assert ok.status_code == 200 and ok.json()["default_money_account_id"] == bank["id"]
    assert uuid.UUID(ok.json()["default_money_account_id"])


async def test_changing_a_code_taken_meanwhile_is_a_conflict(admin, monkeypatch):
    """The code is taken between the check and the write, so the unique index is what refuses it."""
    made = []
    for code in ("5901", "5902"):  # no parent: the test session autoflushes on a parent lookup, live does not
        res = await admin.post(f"{BASE}/ledger-accounts", json={"code": code, "name": code, "account_type": "expense"})
        assert res.status_code == 201, res.text
        made.append(res.json())

    async def nothing_taken(self, statement, *args, **kwargs):
        return None

    monkeypatch.setattr(AsyncSession, "scalar", nothing_taken)
    res = await admin.patch(f"{BASE}/ledger-accounts/{made[1]['id']}", json={"code": "5901"})
    assert res.status_code == 409, res.text
