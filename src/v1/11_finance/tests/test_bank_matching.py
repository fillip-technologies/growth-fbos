"""Bank matching, records-from-line, and transfer tests (step 3.6)."""
from datetime import date
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import func, select

from models.banking import BankTransaction, Reconciliation
from models.ledger import JournalEntry
import permissions
from tests.conftest import BASE, TEST_ORG_ID

pytestmark = pytest.mark.asyncio


async def _make_account(admin, kind: str, name: str) -> dict:
    res = await admin.post(f"{BASE}/banking/accounts", json={"kind": kind, "name": name})
    assert res.status_code == 201, res.text
    return res.json()


async def _import_lines(admin, account_id: str, rows: list[dict]) -> dict[str, dict]:
    mapping = {"date": "D", "description": "N", "reference": "R", "debit": "Dr", "credit": "Cr"}
    imp = (
        await admin.post(
            f"{BASE}/banking/accounts/{account_id}/imports",
            json={"file_name": f"{account_id[:8]}.csv", "mapping": mapping, "date_format": "YYYY-MM-DD"},
        )
    ).json()["id"]
    chk = await admin.post(
        f"{BASE}/banking/imports/{imp}/rows",
        json={
            "rows": [
                {
                    "row_no": i + 1,
                    "values": {
                        "date": r["D"],
                        "description": r["N"],
                        "reference": r["R"],
                        "debit": r["Dr"],
                        "credit": r["Cr"],
                    },
                }
                for i, r in enumerate(rows)
            ]
        },
    )
    assert chk.status_code == 200, chk.text
    run = await admin.post(f"{BASE}/banking/imports/{imp}/run", json={"skip_errors": False})
    assert run.status_code == 200, run.text
    txns = (await admin.get(f"{BASE}/banking/transactions", params={"account_id": account_id})).json()["data"]
    return {t["reference"]: t for t in txns}


async def _record_payment(admin, customer_id: str, amount: float, received_on: str, *, account_id=None, ref=None) -> dict:
    body = {
        "client_id": customer_id,
        "received_on": received_on,
        "amount": {"amount": amount, "currency": "INR"},
        "method": "bank_transfer",
        "bank_reference": ref,
    }
    if account_id:
        body["received_in_account_id"] = account_id
    res = await admin.post(f"{BASE}/payments", headers={"Idempotency-Key": str(uuid.uuid4())}, json=body)
    assert res.status_code == 201, res.text
    return res.json()


async def test_match_same_account_p3a_resync_two_payments_overmatch_and_unmatch(admin, crm, db_session):
    hdfc = await _make_account(admin, "bank", "HDFC Current")
    cust = crm.add_customer("Acme Corp")

    # 1. Payment on SAME account (no new entry when matched).
    p_same = await _record_payment(admin, cust, 1000, "2026-10-05", account_id=hdfc["ledger_account_id"], ref="UTR-SAME")
    # 2. Payment on DEFAULT account (P3-a: re-sync moves it to HDFC).
    p_def = await _record_payment(admin, cust, 2000, "2026-10-06", ref="UTR-DEF")
    # 3. Two payments settled by ONE deposit.
    p_a = await _record_payment(admin, cust, 400, "2026-10-07", account_id=hdfc["ledger_account_id"], ref="UTR-A")
    p_b = await _record_payment(admin, cust, 600, "2026-10-07", account_id=hdfc["ledger_account_id"], ref="UTR-B")

    by_ref = await _import_lines(
        admin,
        hdfc["id"],
        [
            {"D": "2026-10-05", "N": "NEFT ACME CORP", "R": "UTR-SAME", "Dr": "", "Cr": "1000.00"},
            {"D": "2026-10-06", "N": "NEFT ACME DEFAULT", "R": "UTR-DEF", "Dr": "", "Cr": "2000.00"},
            {"D": "2026-10-08", "N": "BATCH DEPOSIT", "R": "BATCH-1", "Dr": "", "Cr": "1000.00"},
        ],
    )

    # Suggestions score exact amount + reference + customer name.
    sugs = (await admin.get(f"{BASE}/banking/transactions/{by_ref['UTR-SAME']['id']}/suggestions")).json()["data"]
    assert sugs and sugs[0]["record_id"] == p_same["id"]
    assert "reference matches" in sugs[0]["reason"]
    assert by_ref["UTR-SAME"]["suggestions_count"] >= 1

    # Match same account -> journal entry count unchanged!
    je_before = await db_session.scalar(select(func.count(JournalEntry.id)))
    m_same = await admin.put(
        f"{BASE}/banking/transactions/{by_ref['UTR-SAME']['id']}/matches",
        headers={"If-Match": '"1"'},
        json={"matches": [{"record_type": "payment", "record_id": p_same["id"], "amount": "1000.00"}]},
    )
    assert m_same.status_code == 200, m_same.text
    assert m_same.json()["status"] == "matched"
    assert await db_session.scalar(select(func.count(JournalEntry.id))) == je_before

    # Match default-account payment -> P3-a creates reversal + new entry on HDFC; TB stays balanced.
    m_def = await admin.put(
        f"{BASE}/banking/transactions/{by_ref['UTR-DEF']['id']}/matches",
        headers={"If-Match": '"1"'},
        json={"matches": [{"record_type": "payment", "record_id": p_def["id"], "amount": "2000.00"}]},
    )
    assert m_def.status_code == 200, m_def.text
    assert await db_session.scalar(select(func.count(JournalEntry.id))) == je_before + 2
    p_def_after = (await admin.get(f"{BASE}/payments/{p_def['id']}")).json()
    assert p_def_after["received_in_account_id"] == hdfc["ledger_account_id"]
    tb = (await admin.get(f"{BASE}/trial-balance")).json()
    assert tb["total_debit"] == tb["total_credit"]

    # Over-match refused (p_same is already matched in full).
    over = await admin.put(
        f"{BASE}/banking/transactions/{by_ref['BATCH-1']['id']}/matches",
        headers={"If-Match": '"1"'},
        json={"matches": [{"record_type": "payment", "record_id": p_same["id"], "amount": "1000.00"}]},
    )
    assert over.status_code == 422

    # One deposit matching TWO payments.
    m_two = await admin.put(
        f"{BASE}/banking/transactions/{by_ref['BATCH-1']['id']}/matches",
        headers={"If-Match": '"1"'},
        json={
            "matches": [
                {"record_type": "payment", "record_id": p_a["id"], "amount": "400.00"},
                {"record_type": "payment", "record_id": p_b["id"], "amount": "600.00"},
            ]
        },
    )
    assert m_two.status_code == 200, m_two.text
    assert len(m_two.json()["matches"]) == 2

    # Unmatch keeps P3-a move on payment intact and puts line back to unreviewed.
    unm = await admin.delete(
        f"{BASE}/banking/transactions/{by_ref['UTR-DEF']['id']}/matches",
        headers={"If-Match": f'"{m_def.json()["version"]}"'},
    )
    assert unm.status_code == 200, unm.text
    assert unm.json()["status"] == "unreviewed" and unm.json()["matches"] == []
    assert (await admin.get(f"{BASE}/payments/{p_def['id']}")).json()["received_in_account_id"] == hdfc["ledger_account_id"]


async def test_create_payment_expense_above_threshold_and_income_from_line(admin, crm, control, client_as):
    hdfc = await _make_account(admin, "bank", "HDFC Operating")
    # Set approval threshold to 500 so our 1000 expense waits for approval.
    assert (await admin.patch(f"{BASE}/settings", json={"expense_approval_threshold": "500.00"})).status_code == 200
    cats = (await admin.get(f"{BASE}/expense-categories")).json()
    cust = crm.add_customer("Beta Ltd")

    by_ref = await _import_lines(
        admin,
        hdfc["id"],
        [
            {"D": "2026-10-10", "N": "BETA PAYMENT", "R": "PAY-UTR", "Dr": "", "Cr": "1500.00"},
            {"D": "2026-10-11", "N": "BIG EXPENSE", "R": "EXP-UTR", "Dr": "1000.00", "Cr": ""},
            {"D": "2026-10-12", "N": "FD INTEREST", "R": "INT-UTR", "Dr": "", "Cr": "900.00"},
        ],
    )

    # Combined permissions enforced: BANK_WRITE alone cannot create payment/expense/income from a line.
    bank_only = client_as(permissions.BANK_READ, permissions.BANK_WRITE)
    assert (
        await bank_only.post(
            f"{BASE}/banking/transactions/{by_ref['PAY-UTR']['id']}/payment",
            headers={"If-Match": '"1"'},
            json={"client_id": cust, "method": "bank_transfer"},
        )
    ).status_code == 403
    assert (
        await bank_only.post(
            f"{BASE}/banking/transactions/{by_ref['EXP-UTR']['id']}/expense",
            headers={"If-Match": '"1"'},
            json={"category_id": cats[0]["id"], "amount": "1000.00"},
        )
    ).status_code == 403
    assert (
        await bank_only.post(
            f"{BASE}/banking/transactions/{by_ref['INT-UTR']['id']}/income",
            headers={"If-Match": '"1"'},
            json={"income_type": "interest", "amount": "900.00"},
        )
    ).status_code == 403

    admin = client_as(*permissions.ALL)
    # Record payment from line.
    p_res = await admin.post(
        f"{BASE}/banking/transactions/{by_ref['PAY-UTR']['id']}/payment",
        headers={"If-Match": '"1"'},
        json={"client_id": cust, "method": "bank_transfer"},
    )
    assert p_res.status_code == 201, p_res.text
    assert p_res.json()["status"] == "matched"
    pay_id = p_res.json()["matches"][0]["record_id"]
    pay = (await admin.get(f"{BASE}/payments/{pay_id}")).json()
    assert pay["bank_reference"] == "PAY-UTR" and pay["received_in_account_id"] == hdfc["ledger_account_id"]

    # Record expense above threshold from line -> no posting yet, waiting_for_approval=True.
    e_res = await admin.post(
        f"{BASE}/banking/transactions/{by_ref['EXP-UTR']['id']}/expense",
        headers={"If-Match": '"1"'},
        json={"category_id": cats[0]["id"], "amount": "1000.00", "tax_amount": "0.00"},
    )
    assert e_res.status_code == 201, e_res.text
    assert e_res.json()["status"] == "matched"
    assert e_res.json()["matches"][0]["waiting_for_approval"] is True
    exp_id = e_res.json()["matches"][0]["record_id"]
    exp = (await admin.get(f"{BASE}/expenses/{exp_id}")).json()
    assert exp["approval_status"] == "pending_approval" and exp["ledger_entries"] == []

    # Record other income from line (gross 1000, TDS 100 -> net 900 matches line).
    i_res = await admin.post(
        f"{BASE}/banking/transactions/{by_ref['INT-UTR']['id']}/income",
        headers={"If-Match": '"1"'},
        json={"income_type": "interest", "amount": "1000.00", "tax_deducted": "100.00"},
    )
    assert i_res.status_code == 201, i_res.text
    assert i_res.json()["status"] == "matched"


async def test_transfer_both_sides_card_bill_and_reconciled_lock(admin, db_session):
    bank = await _make_account(admin, "bank", "HDFC Bank")
    card = await _make_account(admin, "card", "HDFC Card")

    bank_lines = await _import_lines(
        admin, bank["id"], [{"D": "2026-10-15", "N": "CARD BILL PAYMENT", "R": "TRF-1", "Dr": "5000.00", "Cr": ""}]
    )
    card_lines = await _import_lines(
        admin, card["id"], [{"D": "2026-10-15", "N": "PAYMENT RECEIVED", "R": "TRF-1", "Dr": "", "Cr": "5000.00"}]
    )

    # Create transfer from bank line (out).
    je_before = await db_session.scalar(select(func.count(JournalEntry.id)))
    t_res = await admin.post(
        f"{BASE}/banking/transactions/{bank_lines['TRF-1']['id']}/transfer",
        headers={"If-Match": '"1"'},
        json={"other_account_id": card["ledger_account_id"]},
    )
    assert t_res.status_code == 201, t_res.text
    assert t_res.json()["status"] == "transfer"
    transfer_id = t_res.json()["matches"][0]["record_id"]
    assert await db_session.scalar(select(func.count(JournalEntry.id))) == je_before + 1

    # On card line (in), suggestions offer that transfer FIRST.
    sugs = (await admin.get(f"{BASE}/banking/transactions/{card_lines['TRF-1']['id']}/suggestions")).json()["data"]
    assert sugs and sugs[0]["record_type"] == "transfer" and sugs[0]["record_id"] == transfer_id

    # Match card line -> still ONE journal entry, TWO matched lines!
    m_card = await admin.put(
        f"{BASE}/banking/transactions/{card_lines['TRF-1']['id']}/matches",
        headers={"If-Match": '"1"'},
        json={"matches": [{"record_type": "transfer", "record_id": transfer_id, "amount": "5000.00"}]},
    )
    assert m_card.status_code == 200, m_card.text
    assert m_card.json()["status"] == "transfer"
    assert await db_session.scalar(select(func.count(JournalEntry.id))) == je_before + 1

    # Account balances: bank -5000 (asset), card -5000 (liability reduced).
    assert (await admin.get(f"{BASE}/banking/accounts/{bank['id']}")).json()["books_balance"] == "-5000.00"
    assert (await admin.get(f"{BASE}/banking/accounts/{card['id']}")).json()["books_balance"] == "-5000.00"

    # Reconcile bank line -> editing/deleting transfer is refused!
    recon = Reconciliation(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        money_account_id=uuid.UUID(bank["id"]),
        statement_date=date(2026, 10, 31),
        statement_balance=Decimal("-5000.00"),
        status="finished",
    )
    db_session.add(recon)
    await db_session.flush()
    db_txn = await db_session.get(BankTransaction, uuid.UUID(bank_lines["TRF-1"]["id"]))
    db_txn.reconciliation_id = recon.id
    await db_session.commit()

    assert (
        await admin.patch(
            f"{BASE}/banking/transfers/{transfer_id}",
            headers={"If-Match": '"1"'},
            json={"memo": "Blocked"},
        )
    ).status_code == 409
    assert (await admin.delete(f"{BASE}/banking/transfers/{transfer_id}")).status_code == 409
