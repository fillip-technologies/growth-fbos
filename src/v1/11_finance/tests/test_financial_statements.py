"""Tests for Profit & Loss and Balance Sheet financial statements (Money phase 6, step 6.1)."""
from datetime import date
from decimal import Decimal
import uuid

import pytest

from models.ledger import JournalEntry, JournalLine
import permissions
from services import chart_of_accounts as chart
from services import periods
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio


async def _chart_map(client) -> dict[str, dict]:
    res = await client.get(f"{BASE}/ledger-accounts")
    assert res.status_code == 200, res.text
    return {a["system_key"] or a["code"]: a for a in res.json()["data"]}


async def _post_manual(client, entry_date: str, memo: str, lines: list[dict]) -> dict:
    res = await client.post(
        f"{BASE}/journal-entries",
        json={"entry_date": entry_date, "memo": memo, "lines": lines},
    )
    assert res.status_code == 201, res.text
    return res.json()


async def test_pnl_ties_to_trial_balance_and_compare_modes(admin):
    c = await _chart_map(admin)
    # Previous period (Feb 2026): income 5000, expense 2000 -> net 3000.
    await _post_manual(admin, "2026-02-15", "Feb income", [
        {"account_id": c["bank"]["id"], "debit": "5000.00"},
        {"account_id": c["service_income"]["id"], "credit": "5000.00"},
    ])
    await _post_manual(admin, "2026-02-20", "Feb rent", [
        {"account_id": c["expense_rent"]["id"], "debit": "2000.00"},
        {"account_id": c["bank"]["id"], "credit": "2000.00"},
    ])
    # Current period (Mar 2026): income 10000, expense 3500 -> net 6500.
    work_unit = str(uuid.uuid4())
    org_unit = str(uuid.uuid4())
    await _post_manual(admin, "2026-03-10", "Mar income", [
        {"account_id": c["bank"]["id"], "debit": "10000.00"},
        {
            "account_id": c["service_income"]["id"],
            "credit": "10000.00",
            "work_unit_id": work_unit,
            "org_unit_id": org_unit,
        },
    ])
    await _post_manual(admin, "2026-03-20", "Mar software", [
        {"account_id": c["expense_software"]["id"], "debit": "3500.00"},
        {"account_id": c["bank"]["id"], "credit": "3500.00"},
    ])

    # Cumulative Jan–Mar matches trial balance income - expense as of Mar 31.
    pnl_res = await admin.get(f"{BASE}/reports/profit-and-loss?from=2026-01-01&to=2026-03-31")
    assert pnl_res.status_code == 200, pnl_res.text
    pnl = pnl_res.json()

    tb_res = await admin.get(f"{BASE}/trial-balance?as_of=2026-03-31")
    assert tb_res.status_code == 200, tb_res.text
    tb_rows = tb_res.json()["data"]
    tb_income = sum(
        (Decimal(r["credit"]) - Decimal(r["debit"]) for r in tb_rows if r["account"]["account_type"] == "income"),
        Decimal("0"),
    )
    tb_expense = sum(
        (Decimal(r["debit"]) - Decimal(r["credit"]) for r in tb_rows if r["account"]["account_type"] == "expense"),
        Decimal("0"),
    )
    assert Decimal(pnl["income"]["total"]) == tb_income == Decimal("15000.00")
    assert Decimal(pnl["expenses"]["total"]) == tb_expense == Decimal("5500.00")
    assert Decimal(pnl["net_profit"]) == tb_income - tb_expense == Decimal("9500.00")
    assert pnl["has_cost_of_sales"] is False
    assert pnl["cost_of_sales"] is None
    assert Decimal(pnl["gross_profit"]) == Decimal("15000.00")
    assert pnl["income"]["rows"][0]["account_id"] == c["service_income"]["id"]

    # Previous period comparison (same day span: 2026-02-01..2026-02-28 vs 2026-03-01..2026-03-28).
    cmp_res = await admin.get(
        f"{BASE}/reports/profit-and-loss?from=2026-03-01&to=2026-03-28&compare=previous_period"
    )
    assert cmp_res.status_code == 200, cmp_res.text
    cmp_pnl = cmp_res.json()
    assert cmp_pnl["compare_from"] == "2026-02-01"
    assert cmp_pnl["compare_to"] == "2026-02-28"
    assert cmp_pnl["net_profit"] == "6500.00"
    assert cmp_pnl["compare_net_profit"] == "3000.00"
    assert cmp_pnl["net_profit_change"] == "3500.00"

    # Previous year comparison.
    yoy_res = await admin.get(
        f"{BASE}/reports/profit-and-loss?from=2026-03-01&to=2026-03-31&compare=previous_year"
    )
    assert yoy_res.status_code == 200, yoy_res.text
    yoy = yoy_res.json()
    assert yoy["compare_from"] == "2025-03-01"
    assert yoy["compare_to"] == "2025-03-31"
    assert yoy["compare_net_profit"] == "0.00"

    # Dimension filters (work_unit_id and org_unit_id).
    filtered = await admin.get(
        f"{BASE}/reports/profit-and-loss?from=2026-03-01&to=2026-03-31&work_unit_id={work_unit}&org_unit_id={org_unit}"
    )
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["income"]["total"] == "10000.00"
    assert filtered.json()["expenses"]["total"] == "0.00"
    assert filtered.json()["net_profit"] == "10000.00"


async def test_balance_sheet_balances_mid_year_and_second_fiscal_year(admin):
    c = await _chart_map(admin)
    # FY 2025-26: capital 50000, income 20000, expense 8000 -> prior earnings 12000.
    await _post_manual(admin, "2025-06-01", "Capital", [
        {"account_id": c["bank"]["id"], "debit": "50000.00"},
        {"account_id": c["capital"]["id"], "credit": "50000.00"},
    ])
    await _post_manual(admin, "2025-08-15", "FY25 income", [
        {"account_id": c["bank"]["id"], "debit": "20000.00"},
        {"account_id": c["service_income"]["id"], "credit": "20000.00"},
    ])
    await _post_manual(admin, "2025-11-10", "FY25 rent", [
        {"account_id": c["expense_rent"]["id"], "debit": "8000.00"},
        {"account_id": c["bank"]["id"], "credit": "8000.00"},
    ])
    # FY 2026-27: income 15000, expense 5000 -> current year profit 10000, plus a liability loan 10000.
    await _post_manual(admin, "2026-05-01", "Loan", [
        {"account_id": c["bank"]["id"], "debit": "10000.00"},
        {"account_id": c["loans"]["id"], "credit": "10000.00"},
    ])
    await _post_manual(admin, "2026-07-01", "FY26 income", [
        {"account_id": c["bank"]["id"], "debit": "15000.00"},
        {"account_id": c["service_income"]["id"], "credit": "15000.00"},
    ])
    await _post_manual(admin, "2026-07-15", "FY26 utilities", [
        {"account_id": c["expense_utilities"]["id"], "debit": "5000.00"},
        {"account_id": c["bank"]["id"], "credit": "5000.00"},
    ])

    # Mid-year FY 2025-26: balances with current_year_profit = 20000, prior = 0.
    mid = await admin.get(f"{BASE}/reports/balance-sheet?as_of=2025-09-30")
    assert mid.status_code == 200, mid.text
    b1 = mid.json()
    assert b1["is_balanced"] is True
    assert b1["difference"] == "0.00"
    assert b1["fiscal_year_start"] == "2025-04-01"
    assert b1["assets"]["total"] == "70000.00"
    assert b1["current_year_profit"] == "20000.00"
    assert b1["prior_years_earnings"] == "0.00"
    assert b1["total_liabilities_and_equity"] == "70000.00"

    # Second fiscal year FY 2026-27 with comparison to FY 2025-26 end.
    fy2 = await admin.get(f"{BASE}/reports/balance-sheet?as_of=2026-09-30&compare_as_of=2026-03-31")
    assert fy2.status_code == 200, fy2.text
    b2 = fy2.json()
    assert b2["is_balanced"] is True
    assert b2["difference"] == "0.00"
    assert b2["fiscal_year_start"] == "2026-04-01"
    assert b2["assets"]["total"] == "82000.00"
    assert b2["liabilities"]["total"] == "10000.00"
    assert b2["prior_years_earnings"] == "12000.00"
    assert b2["current_year_profit"] == "10000.00"
    assert b2["compare_current_year_profit"] == "12000.00"
    assert b2["equity"]["total"] == "72000.00"
    assert b2["total_liabilities_and_equity"] == "82000.00"
    assert b2["compare_total_liabilities_and_equity"] == "62000.00"


async def test_reversed_entry_nets_to_zero_and_tenant_isolation(admin, client_as):
    c = await _chart_map(admin)
    posted = await _post_manual(admin, "2026-05-05", "Mistake income", [
        {"account_id": c["bank"]["id"], "debit": "4000.00"},
        {"account_id": c["service_income"]["id"], "credit": "4000.00"},
    ])
    rev = await admin.post(f"{BASE}/journal-entries/{posted['id']}/reversals", json={"memo": "Reverse"})
    assert rev.status_code == 201, rev.text

    other = client_as(*permissions.ALL, user_id=TEST_USER_ID, org_id=OTHER_ORG_ID)
    oc = await _chart_map(other)
    await _post_manual(other, "2026-05-05", "Other org income", [
        {"account_id": oc["bank"]["id"], "debit": "99000.00"},
        {"account_id": oc["service_income"]["id"], "credit": "99000.00"},
    ])

    # Switch back to the primary org (`client_as` reuses one client).
    primary = client_as(*permissions.ALL, user_id=TEST_USER_ID, org_id=TEST_ORG_ID)
    pnl = (await primary.get(f"{BASE}/reports/profit-and-loss?from=2026-05-01&to=2026-05-31")).json()
    assert pnl["income"]["total"] == "0.00"
    assert pnl["net_profit"] == "0.00"

    bs = (await primary.get(f"{BASE}/reports/balance-sheet?as_of=2026-05-31")).json()
    assert bs["assets"]["total"] == "0.00"
    assert bs["is_balanced"] is True


async def test_non_inr_lines_not_mixed_into_inr_reports(admin, db_session):
    c = await _chart_map(admin)
    await _post_manual(admin, "2026-06-01", "INR sale", [
        {"account_id": c["bank"]["id"], "debit": "1000.00"},
        {"account_id": c["service_income"]["id"], "credit": "1000.00"},
    ])

    period = await periods.period_on(db_session, TEST_ORG_ID, date(2026, 6, 1))
    usd_entry = JournalEntry(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        entry_no="JV/2026-27/99901",
        entry_date=date(2026, 6, 2),
        period_id=period.id,
        source_service="finance",
        source_type="manual_journal",
        source_id=uuid.uuid4(),
        source_event="posted",
        memo="USD sale",
        currency="USD",
        total=Decimal("500.00"),
        status="posted",
    )
    db_session.add(usd_entry)
    db_session.add_all([
        JournalLine(
            entry_id=usd_entry.id, line_no=1, account_id=uuid.UUID(c["bank"]["id"]),
            debit=Decimal("500.00"), credit=Decimal("0.00"), currency="USD",
        ),
        JournalLine(
            entry_id=usd_entry.id, line_no=2, account_id=uuid.UUID(c["service_income"]["id"]),
            debit=Decimal("0.00"), credit=Decimal("500.00"), currency="USD",
        ),
    ])
    # Draft entry should never be counted even if present.
    draft_entry = JournalEntry(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        entry_no="JV/2026-27/99902",
        entry_date=date(2026, 6, 3),
        period_id=period.id,
        source_service="finance",
        source_type="manual_journal",
        source_id=uuid.uuid4(),
        source_event="draft",
        memo="Draft sale",
        currency="INR",
        total=Decimal("777.00"),
        status="draft",
    )
    db_session.add(draft_entry)
    db_session.add_all([
        JournalLine(
            entry_id=draft_entry.id, line_no=1, account_id=uuid.UUID(c["bank"]["id"]),
            debit=Decimal("777.00"), credit=Decimal("0.00"), currency="INR",
        ),
        JournalLine(
            entry_id=draft_entry.id, line_no=2, account_id=uuid.UUID(c["service_income"]["id"]),
            debit=Decimal("0.00"), credit=Decimal("777.00"), currency="INR",
        ),
    ])
    await db_session.commit()

    pnl = (await admin.get(f"{BASE}/reports/profit-and-loss?from=2026-06-01&to=2026-06-30")).json()
    assert pnl["income"]["total"] == "1000.00"
    assert pnl["net_profit"] == "1000.00"
    assert len(pnl["other_currencies"]) == 1
    assert pnl["other_currencies"][0]["currency"] == "USD"
    assert pnl["other_currencies"][0]["credit"] == "500.00"

    bs = (await admin.get(f"{BASE}/reports/balance-sheet?as_of=2026-06-30")).json()
    assert bs["assets"]["total"] == "1000.00"
    assert bs["current_year_profit"] == "1000.00"
    assert bs["is_balanced"] is True
    assert len(bs["other_currencies"]) == 1
    assert bs["other_currencies"][0]["currency"] == "USD"


async def test_reports_require_ledger_read(client_as):
    no_ledger = client_as(permissions.EXPENSE_READ)
    assert (await no_ledger.get(f"{BASE}/reports/profit-and-loss")).status_code == 403
    assert (await no_ledger.get(f"{BASE}/reports/balance-sheet")).status_code == 403
