"""Bank reconciliation, P3-j locks, matches lookup, and reconciliation permission tests (steps 3.9 & 3.10)."""
from decimal import Decimal
import uuid

import pytest

import permissions
from services import customers
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID

pytestmark = pytest.mark.asyncio


async def _make_account(admin, kind: str, name: str) -> dict:
    res = await admin.post(f"{BASE}/banking/accounts", json={"kind": kind, "name": name})
    assert res.status_code == 201, res.text
    return res.json()


async def _import_lines(admin, account_id: str, rows: list[dict]) -> dict[str, dict]:
    mapping = {"date": "D", "description": "N", "reference": "R", "debit": "Dr", "credit": "Cr", "balance": "Bal"}
    imp = (
        await admin.post(
            f"{BASE}/banking/accounts/{account_id}/imports",
            json={"file_name": f"{account_id[:8]}.csv", "mapping": mapping, "date_format": "YYYY-MM-DD"},
        )
    ).json()["id"]
    chk = await admin.post(
        f"{BASE}/banking/imports/{imp}/rows",
        json={"rows": [{"row_no": i + 1, "values": r} for i, r in enumerate(rows)]},
    )
    assert chk.status_code == 200, chk.text
    run = await admin.post(f"{BASE}/banking/imports/{imp}/run", json={"skip_errors": False})
    assert run.status_code == 200, run.text
    txns = (await admin.get(f"{BASE}/banking/transactions", params={"account_id": account_id})).json()["data"]
    return {t["reference"]: t for t in txns}


async def test_indian_brs_reconciliation_uncleared_cheque_history_and_undo_latest(admin, client_as):
    bank = await _make_account(admin, "bank", "HDFC BRS")
    accts = {a["system_key"]: a for a in (await admin.get(f"{BASE}/ledger-accounts")).json()["data"] if a["system_key"]}
    cats = (await admin.get(f"{BASE}/expense-categories")).json()

    # Opening balance on Oct 1: Rs 10,000 in HDFC.
    ob = await admin.put(
        f"{BASE}/opening-balances",
        json={"as_of": "2026-10-01", "lines": [{"account_id": bank["ledger_account_id"], "debit": "10000.00"}]},
    )
    assert ob.status_code == 200, ob.text

    # Uncleared cheque (expense paid from bank on Oct 28, NOT on Oct 31 bank statement): Rs 2,000.
    cheque = (
        await admin.post(
            f"{BASE}/expenses",
            json={
                "category_id": cats[0]["id"],
                "description": "Vendor cheque #101",
                "expense_date": "2026-10-28",
                "amount": "2000.00",
                "tax_amount": "0.00",
                "payment_status": "paid",
                "paid_on": "2026-10-28",
                "paid_from_account_id": bank["ledger_account_id"],
            },
        )
    ).json()

    # Statement lines for October: deposit of 5,000 (closing balance 15,000).
    oct_lines = await _import_lines(
        admin,
        bank["id"],
        [{"date": "2026-10-05", "description": "CLIENT DEPOSIT", "reference": "OCT-1", "debit": "", "credit": "5000.00", "balance": "15000.00"}],
    )

    # Start October reconciliation.
    rec_oct_res = await admin.post(
        f"{BASE}/banking/accounts/{bank['id']}/reconciliations",
        json={"statement_date": "2026-10-31", "statement_balance": "15000.00"},
    )
    assert rec_oct_res.status_code == 201, rec_oct_res.text
    rec_oct = rec_oct_res.json()
    assert rec_oct["status"] == "in_progress"
    assert len(rec_oct["bank_only"]) == 1
    assert rec_oct["bank_only"][0]["reason"] == "unreviewed"
    assert rec_oct["can_finish"] is False

    # Cannot start a second in-progress reconciliation on the same account.
    dup = await admin.post(
        f"{BASE}/banking/accounts/{bank['id']}/reconciliations",
        json={"statement_date": "2026-11-30", "statement_balance": "13000.00"},
    )
    assert dup.status_code == 409

    # Finish refused while OCT-1 is still unreviewed.
    bad_finish = await admin.post(f"{BASE}/banking/reconciliations/{rec_oct['id']}/finish")
    assert bad_finish.status_code == 409

    # Categorize OCT-1 as interest income (+5,000).
    cat_res = await admin.put(
        f"{BASE}/banking/transactions/{oct_lines['OCT-1']['id']}/categorize",
        headers={"If-Match": '"1"'},
        json={"splits": [{"ledger_account_id": accts["interest_income"]["id"], "amount": "5000.00"}]},
    )
    assert cat_res.status_code == 200, cat_res.text

    # Re-read reconciliation: books=13,000, books_only=[cheque -2,000], adjusted=15,000, diff=0.00.
    live = (await admin.get(f"{BASE}/banking/reconciliations/{rec_oct['id']}")).json()
    assert live["books_balance"] == "13000.00"
    assert live["uncleared_total"] == "-2000.00"
    assert live["adjusted_books_balance"] == "15000.00"
    assert live["difference"] == "0.00"
    assert len(live["books_only"]) == 1
    assert live["books_only"][0]["source_id"] == cheque["id"]
    assert live["bank_only"] == []
    assert live["can_finish"] is True

    # Finish October reconciliation.
    fin_oct = await admin.post(f"{BASE}/banking/reconciliations/{rec_oct['id']}/finish")
    assert fin_oct.status_code == 200, fin_oct.text
    assert fin_oct.json()["status"] == "finished"
    assert fin_oct.json()["is_latest_finished"] is True
    assert len(fin_oct.json()["books_only"]) == 1

    # OCT-1 is now locked!
    assert (await admin.get(f"{BASE}/banking/transactions/{oct_lines['OCT-1']['id']}")).json()["reconciled"] is True

    # Date on or before last finished reconciliation is refused.
    old_date = await admin.post(
        f"{BASE}/banking/accounts/{bank['id']}/reconciliations",
        json={"statement_date": "2026-10-31", "statement_balance": "15000.00"},
    )
    assert old_date.status_code == 422

    # November: the Rs 2,000 cheque clears on Nov 3 (closing balance 13,000).
    nov_lines = await _import_lines(
        admin,
        bank["id"],
        [{"date": "2026-11-03", "description": "CHQ 101 CLEARED", "reference": "NOV-1", "debit": "2000.00", "credit": "", "balance": "13000.00"}],
    )
    m_chq = await admin.put(
        f"{BASE}/banking/transactions/{nov_lines['NOV-1']['id']}/matches",
        headers={"If-Match": '"1"'},
        json={"matches": [{"record_type": "expense", "record_id": cheque["id"], "amount": "2000.00"}]},
    )
    assert m_chq.status_code == 200, m_chq.text

    rec_nov_wrong = (
        await admin.post(
            f"{BASE}/banking/accounts/{bank['id']}/reconciliations",
            json={"statement_date": "2026-11-30", "statement_balance": "13000.00"},
        )
    ).json()
    assert rec_nov_wrong["books_balance"] == "13000.00"
    assert rec_nov_wrong["books_only"] == []
    assert rec_nov_wrong["difference"] == "0.00"
    assert rec_nov_wrong["can_finish"] is True

    fin_nov = await admin.post(f"{BASE}/banking/reconciliations/{rec_nov_wrong['id']}/finish")
    assert fin_nov.status_code == 200
    assert fin_nov.json()["is_latest_finished"] is True

    # History lists newest first.
    hist = (await admin.get(f"{BASE}/banking/accounts/{bank['id']}/reconciliations")).json()["data"]
    assert [h["id"] for h in hist] == [rec_nov_wrong["id"], rec_oct["id"]]

    # Cannot undo October while November is the latest finished reconciliation.
    undo_old = await admin.post(
        f"{BASE}/banking/reconciliations/{rec_oct['id']}/undo",
        json={"reason": "Trying older one"},
    )
    assert undo_old.status_code == 409

    # Tenant isolation.
    other = client_as(*permissions.ALL, org_id=OTHER_ORG_ID)
    assert (await other.get(f"{BASE}/banking/reconciliations/{rec_nov_wrong['id']}")).status_code == 404
    admin = client_as(*permissions.ALL)

    # Undo November succeeds and unlocks NOV-1 (leaving OCT-1 locked).
    undo_nov = await admin.post(
        f"{BASE}/banking/reconciliations/{rec_nov_wrong['id']}/undo",
        json={"reason": "Need to recheck November"},
    )
    assert undo_nov.status_code == 200, undo_nov.text
    assert undo_nov.json()["status"] == "undone"
    assert undo_nov.json()["undo_reason"] == "Need to recheck November"
    assert (await admin.get(f"{BASE}/banking/transactions/{nov_lines['NOV-1']['id']}")).json()["reconciled"] is False
    assert (await admin.get(f"{BASE}/banking/transactions/{oct_lines['OCT-1']['id']}")).json()["reconciled"] is True


async def test_reconciled_locks_on_every_record_type_and_matches_lookup(admin, crm, db_session):
    bank = await _make_account(admin, "bank", "HDFC Locks")
    cash = await _make_account(admin, "cash", "Cash Locks")
    accts = {a["system_key"]: a for a in (await admin.get(f"{BASE}/ledger-accounts")).json()["data"] if a["system_key"]}
    cats = (await admin.get(f"{BASE}/expense-categories")).json()
    cust = crm.add_customer("Lock Corp")

    # 1. Expense (out 1000)
    exp = (
        await admin.post(
            f"{BASE}/expenses",
            json={
                "category_id": cats[0]["id"],
                "description": "Office rent",
                "expense_date": "2026-10-02",
                "amount": "1000.00",
                "tax_amount": "0.00",
                "payment_status": "paid",
                "paid_on": "2026-10-02",
                "paid_from_account_id": bank["ledger_account_id"],
            },
        )
    ).json()
    # 2. Income (in 500)
    inc = (
        await admin.post(
            f"{BASE}/income-entries",
            json={
                "income_type": "interest",
                "amount": "500.00",
                "tax_deducted": "0.00",
                "received_on": "2026-10-03",
                "received_in_account_id": bank["ledger_account_id"],
                "description": "Savings interest",
            },
        )
    ).json()
    # 3. Investment (out 2000)
    inv = (
        await admin.post(
            f"{BASE}/investments",
            json={
                "name": "FD Lock",
                "investment_type": "fixed_deposit",
                "principal": "2000.00",
                "start_date": "2026-10-04",
                "paid_from_account_id": bank["ledger_account_id"],
            },
        )
    ).json()
    # 4. Transfer (out 300)
    tr = (
        await admin.post(
            f"{BASE}/banking/transfers",
            json={
                "from_account_id": bank["ledger_account_id"],
                "to_account_id": cash["ledger_account_id"],
                "transfer_date": "2026-10-05",
                "amount": "300.00",
                "memo": "Cash top-up",
            },
        )
    ).json()
    # 5. Manual journal entry (in 700)
    je = (
        await admin.post(
            f"{BASE}/journal-entries",
            json={
                "entry_date": "2026-10-06",
                "memo": "Manual adjustment",
                "lines": [
                    {"account_id": bank["ledger_account_id"], "debit": "700.00"},
                    {"account_id": accts["other_income"]["id"], "credit": "700.00"},
                ],
            },
        )
    ).json()
    # 6. Payment (in 1200)
    pay = (
        await admin.post(
            f"{BASE}/payments",
            headers={"Idempotency-Key": str(uuid.uuid4())},
            json={
                "client_id": cust,
                "received_on": "2026-10-07",
                "amount": {"amount": 1200, "currency": "INR"},
                "method": "bank_transfer",
                "received_in_account_id": bank["ledger_account_id"],
            },
        )
    ).json()

    # Books balance = -1000 + 500 - 2000 - 300 + 700 + 1200 = -900.00
    lines = await _import_lines(
        admin,
        bank["id"],
        [
            {"date": "2026-10-02", "description": "EXP", "reference": "L-EXP", "debit": "1000.00", "credit": "", "balance": "-1000.00"},
            {"date": "2026-10-03", "description": "INC", "reference": "L-INC", "debit": "", "credit": "500.00", "balance": "-500.00"},
            {"date": "2026-10-04", "description": "INV", "reference": "L-INV", "debit": "2000.00", "credit": "", "balance": "-2500.00"},
            {"date": "2026-10-05", "description": "TRF", "reference": "L-TRF", "debit": "300.00", "credit": "", "balance": "-2800.00"},
            {"date": "2026-10-06", "description": "JE", "reference": "L-JE", "debit": "", "credit": "700.00", "balance": "-2100.00"},
            {"date": "2026-10-07", "description": "PAY", "reference": "L-PAY", "debit": "", "credit": "1200.00", "balance": "-900.00"},
        ],
    )

    for ref, rtype, rid, amt in (
        ("L-EXP", "expense", exp["id"], "1000.00"),
        ("L-INC", "income", inc["id"], "500.00"),
        ("L-INV", "investment", inv["id"], "2000.00"),
        ("L-TRF", "transfer", tr["id"], "300.00"),
        ("L-JE", "journal_entry", je["id"], "700.00"),
        ("L-PAY", "payment", pay["id"], "1200.00"),
    ):
        res = await admin.put(
            f"{BASE}/banking/transactions/{lines[ref]['id']}/matches",
            headers={"If-Match": '"1"'},
            json={"matches": [{"record_type": rtype, "record_id": rid, "amount": amt}]},
        )
        assert res.status_code == 200, f"{ref}: {res.text}"

    rec = (
        await admin.post(
            f"{BASE}/banking/accounts/{bank['id']}/reconciliations",
            json={"statement_date": "2026-10-31", "statement_balance": "-900.00"},
        )
    ).json()
    fin = await admin.post(f"{BASE}/banking/reconciliations/{rec['id']}/finish")
    assert fin.status_code == 200, fin.text

    # GET /banking/matches lookup returns statement info & reconciled=True.
    lk = await admin.get(f"{BASE}/banking/matches", params={"record_type": "payment", "record_id": pay["id"]})
    assert lk.status_code == 200, lk.text
    assert lk.json()["data"][0]["money_account_name"] == "HDFC Locks"
    assert lk.json()["data"][0]["reconciled"] is True

    # Verify customer record_counts blocks CRM client deletion for this payment.
    counts = await customers.record_counts(db_session, TEST_ORG_ID, uuid.UUID(cust))
    assert counts["payments"] == 1

    # Expense locks: money fields & delete blocked; non-money edit allowed.
    for call in (
        admin.patch(f"{BASE}/expenses/{exp['id']}", json={"amount": "1100.00"}),
        admin.patch(f"{BASE}/expenses/{exp['id']}", json={"paid_on": "2026-10-08"}),
        admin.patch(f"{BASE}/expenses/{exp['id']}", json={"paid_from_account_id": cash["ledger_account_id"]}),
        admin.patch(f"{BASE}/expenses/{exp['id']}", json={"payment_status": "unpaid"}),
        admin.delete(f"{BASE}/expenses/{exp['id']}"),
    ):
        r = await call
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == "RECONCILED_LINE"
    assert (await admin.patch(f"{BASE}/expenses/{exp['id']}", json={"description": "Office rent Oct"})).status_code == 200

    # Income locks.
    for call in (
        admin.patch(f"{BASE}/income-entries/{inc['id']}", json={"amount": "600.00"}),
        admin.patch(f"{BASE}/income-entries/{inc['id']}", json={"received_on": "2026-10-09"}),
        admin.patch(f"{BASE}/income-entries/{inc['id']}", json={"received_in_account_id": cash["ledger_account_id"]}),
        admin.delete(f"{BASE}/income-entries/{inc['id']}"),
    ):
        r = await call
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == "RECONCILED_LINE"
    assert (await admin.patch(f"{BASE}/income-entries/{inc['id']}", json={"description": "Interest Oct"})).status_code == 200

    # Investment locks.
    for call in (
        admin.patch(f"{BASE}/investments/{inv['id']}", json={"principal": "2500.00"}),
        admin.patch(f"{BASE}/investments/{inv['id']}", json={"start_date": "2026-10-10"}),
        admin.patch(f"{BASE}/investments/{inv['id']}", json={"paid_from_account_id": cash["ledger_account_id"]}),
        admin.delete(f"{BASE}/investments/{inv['id']}"),
    ):
        r = await call
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == "RECONCILED_LINE"
    assert (await admin.patch(f"{BASE}/investments/{inv['id']}", json={"notes": "Renewed"})).status_code == 200

    # Transfer locks.
    assert (await admin.patch(f"{BASE}/banking/transfers/{tr['id']}", headers={"If-Match": '"1"'}, json={"memo": "Nope"})).status_code == 409
    assert (await admin.delete(f"{BASE}/banking/transfers/{tr['id']}")).status_code == 409

    # Manual journal entry reversal locked.
    rev = await admin.post(f"{BASE}/journal-entries/{je['id']}/reversals", json={"memo": "Undo"})
    assert rev.status_code == 409
    assert rev.json()["detail"]["code"] == "RECONCILED_LINE"


async def test_reconciliation_difference_and_credit_card_liability(admin, client_as):
    card = await _make_account(admin, "card", "HDFC Card BRS")
    cats = (await admin.get(f"{BASE}/expense-categories")).json()

    # Expense paid on card (liability increases to +1,500) NOT yet on statement.
    await admin.post(
        f"{BASE}/expenses",
        json={
            "category_id": cats[0]["id"],
            "description": "Cloud spend",
            "expense_date": "2026-10-20",
            "amount": "1500.00",
            "tax_amount": "0.00",
            "payment_status": "paid",
            "paid_on": "2026-10-20",
            "paid_from_account_id": card["ledger_account_id"],
        },
    )

    # Statement balance 0.00 (expense not billed yet): books=1,500, books_only=+1,500, adjusted=0.00, diff=0.00.
    rec = (
        await admin.post(
            f"{BASE}/banking/accounts/{card['id']}/reconciliations",
            json={"statement_date": "2026-10-31", "statement_balance": "0.00"},
        )
    ).json()
    assert rec["books_balance"] == "1500.00"
    assert rec["uncleared_total"] == "1500.00"
    assert rec["adjusted_books_balance"] == "0.00"
    assert rec["difference"] == "0.00"
    assert rec["can_finish"] is True

    # BANK_WRITE alone cannot start/finish/undo reconciliations (needs BANK_RECONCILE).
    writer = client_as(permissions.BANK_READ, permissions.BANK_WRITE)
    assert (
        await writer.post(
            f"{BASE}/banking/accounts/{card['id']}/reconciliations",
            json={"statement_date": "2026-11-30", "statement_balance": "0.00"},
        )
    ).status_code == 403
    assert (await writer.post(f"{BASE}/banking/reconciliations/{rec['id']}/finish")).status_code == 403
    assert (await writer.post(f"{BASE}/banking/reconciliations/{rec['id']}/undo", json={"reason": "x"})).status_code == 403

    # Finish as reconciler (needs only BANK_RECONCILE).
    reconciler = client_as(permissions.BANK_RECONCILE)
    assert (await reconciler.post(f"{BASE}/banking/reconciliations/{rec['id']}/finish")).status_code == 200


async def test_r5_1_payment_dated_after_statement_line_reconciles_as_timing_item(admin, crm):
    """R5.1: payment recorded Oct 2 matched to Sep 30 bank line finishes Sep 30 with diff=0 and clears in Oct."""
    bank = await _make_account(admin, "bank", "HDFC Timing")
    cust = crm.add_customer("Timing Corp")

    pay = (
        await admin.post(
            f"{BASE}/payments",
            headers={"Idempotency-Key": str(uuid.uuid4())},
            json={
                "client_id": cust,
                "received_on": "2026-10-02",
                "amount": {"amount": 1000, "currency": "INR"},
                "method": "bank_transfer",
                "received_in_account_id": bank["ledger_account_id"],
                "bank_reference": "TIMING-1",
            },
        )
    ).json()

    sep_lines = await _import_lines(
        admin,
        bank["id"],
        [{"date": "2026-09-30", "description": "TIMING CORP", "reference": "TIMING-1", "debit": "", "credit": "1000.00", "balance": "1000.00"}],
    )
    m = await admin.put(
        f"{BASE}/banking/transactions/{sep_lines['TIMING-1']['id']}/matches",
        headers={"If-Match": '"1"'},
        json={"matches": [{"record_type": "payment", "record_id": pay["id"], "amount": "1000.00"}]},
    )
    assert m.status_code == 200, m.text

    # Reconcile at Sep 30: books=0, bank_only has timing item (+1000), adjusted=1000, diff=0.
    rec_sep = (
        await admin.post(
            f"{BASE}/banking/accounts/{bank['id']}/reconciliations",
            json={"statement_date": "2026-09-30", "statement_balance": "1000.00"},
        )
    ).json()
    assert rec_sep["books_balance"] == "0.00"
    assert rec_sep["books_only"] == []
    assert len(rec_sep["bank_only"]) == 1
    assert rec_sep["bank_only"][0]["reason"] == "in_books_after_statement_date"
    assert rec_sep["bank_only"][0]["record_type"] == "payment"
    assert rec_sep["bank_only"][0]["record_id"] == pay["id"]
    assert rec_sep["bank_only"][0]["record_date"] == "2026-10-02"
    assert rec_sep["adjusted_books_balance"] == "1000.00"
    assert rec_sep["difference"] == "0.00"
    assert rec_sep["can_finish"] is True

    fin_sep = await admin.post(f"{BASE}/banking/reconciliations/{rec_sep['id']}/finish")
    assert fin_sep.status_code == 200, fin_sep.text
    assert len(fin_sep.json()["bank_only"]) == 1
    assert fin_sep.json()["difference"] == "0.00"

    # Reconcile at Oct 31: timing item has cleared into the books -> zero items, diff=0.
    rec_oct = (
        await admin.post(
            f"{BASE}/banking/accounts/{bank['id']}/reconciliations",
            json={"statement_date": "2026-10-31", "statement_balance": "1000.00"},
        )
    ).json()
    assert rec_oct["books_balance"] == "1000.00"
    assert rec_oct["bank_only"] == []
    assert rec_oct["books_only"] == []
    assert rec_oct["difference"] == "0.00"
    assert rec_oct["can_finish"] is True


async def test_investment_maturity_timing_item_shows_maturity_date(admin):
    bank = await _make_account(admin, "bank", "HDFC FD Maturity")

    inv = (
        await admin.post(
            f"{BASE}/investments",
            json={
                "name": "FD May-Oct",
                "investment_type": "fixed_deposit",
                "principal": "10000.00",
                "start_date": "2026-05-01",
                "maturity_date": "2026-10-02",
                "paid_from_account_id": bank["ledger_account_id"],
            },
        )
    ).json()
    matured = await admin.patch(
        f"{BASE}/investments/{inv['id']}",
        json={"status": "matured", "current_value": "10500.00"},
    )
    assert matured.status_code == 200, matured.text

    lines = await _import_lines(
        admin,
        bank["id"],
        [
            {"date": "2026-05-01", "description": "FD BUY", "reference": "FD-BUY", "debit": "10000.00", "credit": "", "balance": "-10000.00"},
            {"date": "2026-09-30", "description": "FD MATURED EARLY", "reference": "FD-MAT", "debit": "", "credit": "10500.00", "balance": "500.00"},
        ],
    )
    assert (
        await admin.put(
            f"{BASE}/banking/transactions/{lines['FD-BUY']['id']}/matches",
            headers={"If-Match": '"1"'},
            json={"matches": [{"record_type": "investment", "record_id": inv["id"], "amount": "10000.00"}]},
        )
    ).status_code == 200
    assert (
        await admin.put(
            f"{BASE}/banking/transactions/{lines['FD-MAT']['id']}/matches",
            headers={"If-Match": '"1"'},
            json={"matches": [{"record_type": "investment", "record_id": inv["id"], "amount": "10500.00"}]},
        )
    ).status_code == 200

    rec_sep = (
        await admin.post(
            f"{BASE}/banking/accounts/{bank['id']}/reconciliations",
            json={"statement_date": "2026-09-30", "statement_balance": "500.00"},
        )
    ).json()
    assert rec_sep["books_balance"] == "-10000.00"
    assert len(rec_sep["bank_only"]) == 1
    assert rec_sep["bank_only"][0]["reason"] == "in_books_after_statement_date"
    assert rec_sep["bank_only"][0]["record_type"] == "investment"
    assert rec_sep["bank_only"][0]["record_date"] == "2026-10-02"
    assert rec_sep["difference"] == "0.00"
