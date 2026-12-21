"""Bank transaction tests (step 3.5): filters, categorize/splits, exclude, reset, locks."""
from datetime import date
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import select

from models.banking import BankTransaction, Reconciliation
from models.ledger import JournalEntry
import permissions
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID

pytestmark = pytest.mark.asyncio


async def _setup(admin):
    bank = (await admin.post(f"{BASE}/banking/accounts", json={"kind": "bank", "name": "HDFC Main"})).json()
    accts = {a["system_key"]: a for a in (await admin.get(f"{BASE}/ledger-accounts")).json()["data"] if a["system_key"]}
    mapping = {"date": "D", "description": "N", "reference": "R", "debit": "Dr", "credit": "Cr"}
    imp = (
        await admin.post(
            f"{BASE}/banking/accounts/{bank['id']}/imports",
            json={"file_name": "txns.csv", "mapping": mapping, "date_format": "YYYY-MM-DD"},
        )
    ).json()["id"]
    chk = await admin.post(
        f"{BASE}/banking/imports/{imp}/rows",
        json={
            "rows": [
                {"row_no": 1, "values": {"date": "2026-10-05", "description": "RAZORPAY FEE", "reference": "FEE1", "debit": "118.00", "credit": ""}},
                {"row_no": 2, "values": {"date": "2026-10-06", "description": "INTEREST RECEIVED", "reference": "INT1", "debit": "", "credit": "500.00"}},
                {"row_no": 3, "values": {"date": "2026-10-07", "description": "OFFICE SUPPLIES", "reference": "OFF1", "debit": "300.00", "credit": ""}},
            ]
        },
    )
    assert chk.status_code == 200, chk.text
    run = await admin.post(f"{BASE}/banking/imports/{imp}/run", json={"skip_errors": False})
    assert run.status_code == 200, run.text

    txns = (await admin.get(f"{BASE}/banking/transactions", params={"account_id": bank["id"]})).json()["data"]
    by_ref = {t["reference"]: t for t in txns}
    return bank, accts, by_ref


async def _entry_lines(admin, entry_id: str) -> dict[str, tuple[str, str]]:
    res = await admin.get(f"{BASE}/journal-entries/{entry_id}")
    assert res.status_code == 200, res.text
    return {line["account"]["id"]: (line["debit"], line["credit"]) for line in res.json()["lines"]}


async def test_filters_and_paging(admin):
    bank, _, _ = await _setup(admin)
    assert len((await admin.get(f"{BASE}/banking/transactions", params={"status": "unreviewed"})).json()["data"]) == 3
    assert len((await admin.get(f"{BASE}/banking/transactions", params={"direction": "in"})).json()["data"]) == 1
    assert len((await admin.get(f"{BASE}/banking/transactions", params={"q": "razorpay"})).json()["data"]) == 1
    assert len((await admin.get(f"{BASE}/banking/transactions", params={"min_amount": "200", "max_amount": "400"})).json()["data"]) == 1
    assert len((await admin.get(f"{BASE}/banking/transactions", params={"from": "2026-10-06", "to": "2026-10-06"})).json()["data"]) == 1

    paged = (await admin.get(f"{BASE}/banking/transactions", params={"account_id": bank["id"], "page": 1, "limit": 2})).json()
    assert len(paged["data"]) == 2
    assert paged["page"]["total"] == 3 and paged["page"]["has_more"] is True


async def test_categorize_in_and_out_split_of_three_and_recategorize(admin):
    bank, accts, by_ref = await _setup(admin)

    # Money OUT split of 3 (rent, utilities, GST input).
    out_txn = by_ref["OFF1"]
    res_out = await admin.put(
        f"{BASE}/banking/transactions/{out_txn['id']}/categorize",
        headers={"If-Match": f'"{out_txn["version"]}"'},
        json={
            "splits": [
                {"ledger_account_id": accts["expense_office_supplies"]["id"], "amount": "150.00", "memo": "Paper"},
                {"ledger_account_id": accts["expense_utilities"]["id"], "amount": "100.00", "memo": "Water"},
                {"ledger_account_id": accts["gst_input_unclassified"]["id"], "amount": "50.00", "memo": "GST"},
            ]
        },
    )
    assert res_out.status_code == 200, res_out.text
    body = res_out.json()
    assert body["status"] == "categorized" and body["version"] == 2
    assert len(body["splits"]) == 3 and len(body["ledger_entries"]) == 1

    lines = await _entry_lines(admin, body["ledger_entries"][0]["id"])
    assert lines[bank["ledger_account_id"]] == ("0.00", "300.00")
    assert lines[accts["expense_office_supplies"]["id"]] == ("150.00", "0.00")
    assert lines[accts["expense_utilities"]["id"]] == ("100.00", "0.00")
    assert lines[accts["gst_input_unclassified"]["id"]] == ("50.00", "0.00")

    # Money IN (interest income).
    in_txn = by_ref["INT1"]
    res_in = await admin.put(
        f"{BASE}/banking/transactions/{in_txn['id']}/categorize",
        headers={"If-Match": f'"{in_txn["version"]}"'},
        json={"splits": [{"ledger_account_id": accts["interest_income"]["id"], "amount": "500.00"}]},
    )
    assert res_in.status_code == 200, res_in.text
    in_lines = await _entry_lines(admin, res_in.json()["ledger_entries"][0]["id"])
    assert in_lines[bank["ledger_account_id"]] == ("500.00", "0.00")
    assert in_lines[accts["interest_income"]["id"]] == ("0.00", "500.00")

    # Re-categorize FEE1: split into fee + GST (P3-k), then change to single other expense; one standing entry left.
    fee_txn = by_ref["FEE1"]
    first = await admin.put(
        f"{BASE}/banking/transactions/{fee_txn['id']}/categorize",
        headers={"If-Match": f'"{fee_txn["version"]}"'},
        json={
            "splits": [
                {"ledger_account_id": accts["expense_bank_charges"]["id"], "amount": "100.00"},
                {"ledger_account_id": accts["gst_input_unclassified"]["id"], "amount": "18.00"},
            ]
        },
    )
    assert first.status_code == 200
    first_entry_id = first.json()["ledger_entries"][0]["id"]

    second = await admin.put(
        f"{BASE}/banking/transactions/{fee_txn['id']}/categorize",
        headers={"If-Match": f'"{first.json()["version"]}"'},
        json={"splits": [{"ledger_account_id": accts["expense_other"]["id"], "amount": "118.00"}]},
    )
    assert second.status_code == 200
    assert len(second.json()["ledger_entries"]) == 1
    assert second.json()["ledger_entries"][0]["id"] != first_entry_id

    # Reset nets to zero and removes splits.
    reset_res = await admin.post(
        f"{BASE}/banking/transactions/{fee_txn['id']}/reset",
        headers={"If-Match": f'"{second.json()["version"]}"'},
    )
    assert reset_res.status_code == 200, reset_res.text
    assert reset_res.json()["status"] == "unreviewed"
    assert reset_res.json()["splits"] == []
    assert reset_res.json()["ledger_entries"] == []

    # Account balance of expense_other & bank_charges & gst_input_unclassified should be back to 0 from FEE1.
    other_bal = (await admin.get(f"{BASE}/ledger-accounts/{accts['expense_other']['id']}")).json()["balance"]
    assert other_bal == "0.00"

    # Trial balance still balances.
    tb = (await admin.get(f"{BASE}/trial-balance")).json()
    assert tb["total_debit"] == tb["total_credit"]


async def test_validation_rules_for_splits_and_exclude(admin):
    _, accts, by_ref = await _setup(admin)
    txn = by_ref["OFF1"]

    # Wrong split total -> 422.
    bad_sum = await admin.put(
        f"{BASE}/banking/transactions/{txn['id']}/categorize",
        headers={"If-Match": '"1"'},
        json={"splits": [{"ledger_account_id": accts["expense_other"]["id"], "amount": "200.00"}]},
    )
    assert bad_sum.status_code == 422

    # Disallowed accounts: money account, receivables, payables.
    for key in ("cash", "bank", "gateway", "credit_cards", "receivables", "payables"):
        bad = await admin.put(
            f"{BASE}/banking/transactions/{txn['id']}/categorize",
            headers={"If-Match": '"1"'},
            json={"splits": [{"ledger_account_id": accts[key]["id"], "amount": "300.00"}]},
        )
        assert bad.status_code == 422, f"expected 422 for {key}: {bad.text}"

    # Exclude with reason posts nothing.
    exc = await admin.post(
        f"{BASE}/banking/transactions/{txn['id']}/exclude",
        headers={"If-Match": '"1"'},
        json={"reason": "Duplicate bank reversal"},
    )
    assert exc.status_code == 200, exc.text
    assert exc.json()["status"] == "excluded"
    assert exc.json()["exclude_reason"] == "Duplicate bank reversal"
    assert exc.json()["ledger_entries"] == []

    # Missing If-Match -> 428; stale -> 412.
    assert (await admin.post(f"{BASE}/banking/transactions/{txn['id']}/reset")).status_code == 428
    assert (await admin.post(f"{BASE}/banking/transactions/{txn['id']}/reset", headers={"If-Match": '"1"'})).status_code == 412


async def test_closed_month_and_reconciled_line_refused_and_tenant_isolation(admin, db_session, client_as):
    bank, accts, by_ref = await _setup(admin)
    txn = by_ref["OFF1"]

    # Close October 2026 -> categorize refused with PERIOD_CLOSED.
    periods = (await admin.get(f"{BASE}/accounting-periods", params={"on": "2026-10-07"})).json()["data"]
    oct_period = next(p for p in periods if p["starts_on"] == "2026-10-01")
    close = await admin.patch(f"{BASE}/accounting-periods/{oct_period['id']}", json={"status": "closed"})
    assert close.status_code == 200
    closed_res = await admin.put(
        f"{BASE}/banking/transactions/{txn['id']}/categorize",
        headers={"If-Match": '"1"'},
        json={"splits": [{"ledger_account_id": accts["expense_other"]["id"], "amount": "300.00"}]},
    )
    assert closed_res.status_code == 409
    assert closed_res.json()["detail"]["code"] == "PERIOD_CLOSED"

    # Mark line as reconciled -> categorize / exclude / reset all refused with RECONCILED_LINE.
    recon = Reconciliation(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        money_account_id=uuid.UUID(bank["id"]),
        statement_date=date(2026, 10, 31),
        statement_balance=Decimal("0.00"),
        status="finished",
    )
    db_session.add(recon)
    await db_session.flush()
    db_txn = await db_session.get(BankTransaction, uuid.UUID(txn["id"]))
    db_txn.reconciliation_id = recon.id
    await db_session.commit()

    for call in (
        admin.put(
            f"{BASE}/banking/transactions/{txn['id']}/categorize",
            headers={"If-Match": '"1"'},
            json={"splits": [{"ledger_account_id": accts["expense_other"]["id"], "amount": "300.00"}]},
        ),
        admin.post(
            f"{BASE}/banking/transactions/{txn['id']}/exclude",
            headers={"If-Match": '"1"'},
            json={"reason": "test"},
        ),
        admin.post(
            f"{BASE}/banking/transactions/{txn['id']}/reset",
            headers={"If-Match": '"1"'},
        ),
    ):
        r = await call
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == "RECONCILED_LINE"

    # Tenant isolation.
    other = client_as(*permissions.ALL, org_id=OTHER_ORG_ID)
    assert (await other.get(f"{BASE}/banking/transactions/{txn['id']}")).status_code == 404
