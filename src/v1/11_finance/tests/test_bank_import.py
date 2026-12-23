"""Statement import tests (step 3.3): parsing, amount styles, duplicates, one-transaction run."""
from datetime import date, timedelta
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import func, select

from models.banking import BankTransaction
from models.ledger import JournalEntry
import permissions
from services.bank_import import parse_indian_decimal
from tests.conftest import BASE, OTHER_ORG_ID


async def _make_bank(admin, name="HDFC Current") -> dict:
    res = await admin.post(f"{BASE}/banking/accounts", json={"kind": "bank", "name": name})
    assert res.status_code == 201, res.text
    return res.json()


@pytest.mark.asyncio
async def test_format_endpoint(admin):
    res = await admin.get(f"{BASE}/banking/imports/format")
    assert res.status_code == 200
    body = res.json()
    keys = {f["key"] for f in body["fields"]}
    assert {"date", "description", "reference", "debit", "credit", "amount", "dr_cr", "balance", "value_date"} == keys
    assert body["date_formats"] == ["DD/MM/YYYY", "DD-MM-YYYY", "DD-Mon-YYYY", "DD/MM/YY", "YYYY-MM-DD"]
    assert body["max_batch_rows"] == 500


def test_parse_indian_decimal_formats():
    assert parse_indian_decimal("1,23,456.00") == (Decimal("123456.00"), None, None)
    assert parse_indian_decimal("₹ 1,23,456.5") == (Decimal("123456.50"), None, None)
    assert parse_indian_decimal("(1,234.00)") == (Decimal("-1234.00"), None, None)
    assert parse_indian_decimal("500.25 Dr") == (Decimal("500.25"), "dr", None)
    assert parse_indian_decimal("1,000 Cr.") == (Decimal("1000.00"), "cr", None)
    assert parse_indian_decimal("   ") == (None, None, None)
    assert parse_indian_decimal("-") == (None, None, None)
    assert parse_indian_decimal("Rs. 2,500.000") == (Decimal("2500.00"), None, None)
    _, _, err = parse_indian_decimal("12.345")
    assert err is not None
    _, _, err2 = parse_indian_decimal("abc")
    assert err2 is not None


@pytest.mark.asyncio
async def test_mapping_validation_requires_exactly_one_amount_style(admin):
    bank = await _make_bank(admin)
    for bad_mapping in (
        {"date": "Date", "description": "Narration"},  # missing amount columns
        {"date": "Date", "description": "Narration", "debit": "Dr"},  # missing credit
        {"date": "Date", "description": "Narration", "debit": "Dr", "credit": "Cr", "amount": "Amt"},  # two styles
        {"date": "Date", "debit": "Dr", "credit": "Cr"},  # missing description
        {"date": "Date", "description": "Narration", "unknown": "X", "amount": "Amt"},
    ):
        res = await admin.post(
            f"{BASE}/banking/accounts/{bank['id']}/imports",
            json={"file_name": "stmt.csv", "mapping": bad_mapping, "date_format": "DD/MM/YYYY"},
        )
        assert res.status_code == 422, f"expected 422 for {bad_mapping}: {res.text}"


@pytest.mark.asyncio
async def test_debit_credit_indian_formats_balance_warning_and_no_posting(admin, db_session):
    bank = await _make_bank(admin)
    mapping = {
        "date": "Date",
        "description": "Narration",
        "reference": "Ref",
        "debit": "Withdrawal",
        "credit": "Deposit",
        "balance": "Closing Balance",
    }
    started = await admin.post(
        f"{BASE}/banking/accounts/{bank['id']}/imports",
        json={"file_name": "hdfc.csv", "mapping": mapping, "date_format": "DD-Mon-YYYY"},
    )
    assert started.status_code == 201, started.text
    imp_id = started.json()["id"]

    # Mapping is saved on the account for next time.
    acct = (await admin.get(f"{BASE}/banking/accounts/{bank['id']}")).json()
    assert acct["statement_mapping"] == {"mapping": mapping, "date_format": "DD-Mon-YYYY"}

    rows = [
        {"row_no": 1, "values": {"date": "01-Oct-2026", "description": "NEFT ACME", "reference": "UTR1", "debit": "", "credit": "₹ 1,23,456.00", "balance": "1,23,456.00"}},
        {"row_no": 2, "values": {"date": "02-OCT-2026", "description": "RENT", "reference": "UTR2", "debit": "23,456.00", "credit": "", "balance": "1,00,000.00"}},
        # Intentional running balance break: expected 99,500.00, file says 99,000.00.
        {"row_no": 3, "values": {"date": "03-oct-2026", "description": "BANK FEE", "reference": "FEE1", "debit": "500.00", "credit": "", "balance": "99,000.00"}},
    ]
    checked = await admin.post(f"{BASE}/banking/imports/{imp_id}/rows", json={"rows": rows})
    assert checked.status_code == 200, checked.text
    summary = checked.json()["bank_import"]
    assert summary["rows_total"] == 3
    assert summary["rows_new"] == 3
    assert summary["rows_duplicate"] == 0
    assert summary["rows_error"] == 0
    assert summary["rows_warning"] == 1
    assert summary["closing_balance"] == "99000.00"
    assert summary["warnings"]

    warn_rows = (await admin.get(f"{BASE}/banking/imports/{imp_id}/rows", params={"problem": "warning"})).json()
    assert len(warn_rows["data"]) == 1 and warn_rows["data"][0]["row_no"] == 3

    entries_before = await db_session.scalar(select(func.count(JournalEntry.id)))
    run_res = await admin.post(f"{BASE}/banking/imports/{imp_id}/run", json={"skip_errors": False})
    assert run_res.status_code == 200, run_res.text
    assert run_res.json()["status"] == "imported"

    # Re-running a finished import does nothing.
    rerun = await admin.post(f"{BASE}/banking/imports/{imp_id}/run", json={"skip_errors": False})
    assert rerun.status_code == 200 and rerun.json()["status"] == "imported"

    txns = (
        await db_session.execute(
            select(BankTransaction)
            .where(BankTransaction.money_account_id == uuid.UUID(bank["id"]))
            .order_by(BankTransaction.txn_date)
        )
    ).scalars().all()
    assert len(txns) == 3
    assert [(t.direction, t.amount, t.status) for t in txns] == [
        ("in", Decimal("123456.00"), "unreviewed"),
        ("out", Decimal("23456.00"), "unreviewed"),
        ("out", Decimal("500.00"), "unreviewed"),
    ]
    # Nothing posts on import.
    entries_after = await db_session.scalar(select(func.count(JournalEntry.id)))
    assert entries_after == entries_before


@pytest.mark.asyncio
async def test_signed_amount_and_amount_plus_dr_cr_styles(admin, db_session):
    bank = await _make_bank(admin, "ICICI")
    # Style 2: signed amount (negative, parentheses, trailing Dr/Cr).
    imp1 = (
        await admin.post(
            f"{BASE}/banking/accounts/{bank['id']}/imports",
            json={"file_name": "signed.csv", "mapping": {"date": "D", "description": "N", "amount": "A"}, "date_format": "YYYY-MM-DD"},
        )
    ).json()["id"]
    await admin.post(
        f"{BASE}/banking/imports/{imp1}/rows",
        json={
            "rows": [
                {"row_no": 1, "values": {"date": "2026-10-01", "description": "Deposit", "amount": "1,000.00"}},
                {"row_no": 2, "values": {"date": "2026-10-02", "description": "Out neg", "amount": "-200.00"}},
                {"row_no": 3, "values": {"date": "2026-10-03", "description": "Out paren", "amount": "(300.00)"}},
                {"row_no": 4, "values": {"date": "2026-10-04", "description": "Out dr", "amount": "50.00 Dr"}},
                {"row_no": 5, "values": {"date": "2026-10-05", "description": "In cr", "amount": "75.00 Cr"}},
            ]
        },
    )
    run1 = await admin.post(f"{BASE}/banking/imports/{imp1}/run", json={"skip_errors": False})
    assert run1.status_code == 200 and run1.json()["rows_new"] == 5

    # Style 3: amount + dr_cr.
    imp2 = (
        await admin.post(
            f"{BASE}/banking/accounts/{bank['id']}/imports",
            json={
                "file_name": "drcr.csv",
                "mapping": {"date": "D", "description": "N", "amount": "A", "dr_cr": "T"},
                "date_format": "DD/MM/YY",
            },
        )
    ).json()["id"]
    chk2 = await admin.post(
        f"{BASE}/banking/imports/{imp2}/rows",
        json={
            "rows": [
                {"row_no": 1, "values": {"date": "06/10/26", "description": "Card fee", "amount": "99.00", "dr_cr": "DR"}},
                {"row_no": 2, "values": {"date": "07/10/26", "description": "Cashback", "amount": "10.00", "dr_cr": "CR"}},
            ]
        },
    )
    assert chk2.status_code == 200 and chk2.json()["bank_import"]["rows_new"] == 2
    run2 = await admin.post(f"{BASE}/banking/imports/{imp2}/run", json={"skip_errors": False})
    assert run2.status_code == 200

    txns = (
        await db_session.execute(
            select(BankTransaction)
            .where(BankTransaction.money_account_id == uuid.UUID(bank["id"]))
            .order_by(BankTransaction.txn_date)
        )
    ).scalars().all()
    assert [(t.direction, str(t.amount)) for t in txns] == [
        ("in", "1000.00"),
        ("out", "200.00"),
        ("out", "300.00"),
        ("out", "50.00"),
        ("in", "75.00"),
        ("out", "99.00"),
        ("in", "10.00"),
    ]


@pytest.mark.asyncio
async def test_occurrence_based_duplicates_on_reimport(admin, db_session):
    bank = await _make_bank(admin, "SBI")
    mapping = {"date": "Date", "description": "Desc", "debit": "Dr", "credit": "Cr"}
    rows = [
        {"row_no": 1, "values": {"date": "10/10/2026", "description": "ATM FEE", "debit": "50.00", "credit": ""}},
        {"row_no": 2, "values": {"date": "10/10/2026", "description": "ATM FEE", "debit": "50.00", "credit": ""}},
    ]

    # First import: both identical ₹50 lines are new and both import.
    imp1 = (
        await admin.post(
            f"{BASE}/banking/accounts/{bank['id']}/imports",
            json={"file_name": "stmt1.csv", "mapping": mapping, "date_format": "DD/MM/YYYY"},
        )
    ).json()["id"]
    chk1 = (await admin.post(f"{BASE}/banking/imports/{imp1}/rows", json={"rows": rows})).json()["bank_import"]
    assert chk1["rows_new"] == 2 and chk1["rows_duplicate"] == 0
    assert (await admin.post(f"{BASE}/banking/imports/{imp1}/run", json={"skip_errors": False})).status_code == 200

    # Same file again: both are flagged as already imported and none import.
    imp2 = (
        await admin.post(
            f"{BASE}/banking/accounts/{bank['id']}/imports",
            json={"file_name": "stmt2.csv", "mapping": mapping, "date_format": "DD/MM/YYYY"},
        )
    ).json()["id"]
    chk2 = (await admin.post(f"{BASE}/banking/imports/{imp2}/rows", json={"rows": rows})).json()["bank_import"]
    assert chk2["rows_new"] == 0 and chk2["rows_duplicate"] == 2
    dup_rows = (await admin.get(f"{BASE}/banking/imports/{imp2}/rows", params={"problem": "duplicate"})).json()
    assert len(dup_rows["data"]) == 2
    assert (await admin.post(f"{BASE}/banking/imports/{imp2}/run", json={"skip_errors": False})).status_code == 200

    count = await db_session.scalar(
        select(func.count(BankTransaction.id)).where(BankTransaction.money_account_id == uuid.UUID(bank["id"]))
    )
    assert count == 2

    # Three identical lines in overlapping file: 2 duplicates, 1 new.
    imp3 = (
        await admin.post(
            f"{BASE}/banking/accounts/{bank['id']}/imports",
            json={"file_name": "stmt3.csv", "mapping": mapping, "date_format": "DD/MM/YYYY"},
        )
    ).json()["id"]
    three = [*rows, {"row_no": 3, "values": {"date": "10/10/2026", "description": "  atm   fee ", "debit": "50.00", "credit": ""}}]
    chk3 = (await admin.post(f"{BASE}/banking/imports/{imp3}/rows", json={"rows": three})).json()["bank_import"]
    assert chk3["rows_new"] == 1 and chk3["rows_duplicate"] == 2


@pytest.mark.asyncio
async def test_half_bad_file_refused_unless_skip_errors(admin, db_session, client_as):
    bank = await _make_bank(admin, "Kotak")
    mapping = {"date": "Date", "description": "Desc", "debit": "Dr", "credit": "Cr"}
    # R1.2: UTC tomorrow is accepted (early IST downloads); +2 days is refused.
    tomorrow = (date.today() + timedelta(days=1)).strftime("%d-%m-%Y")
    day_after = (date.today() + timedelta(days=2)).strftime("%d-%m-%Y")
    imp_id = (
        await admin.post(
            f"{BASE}/banking/accounts/{bank['id']}/imports",
            json={"file_name": "mixed.csv", "mapping": mapping, "date_format": "DD-MM-YYYY"},
        )
    ).json()["id"]
    rows = [
        {"row_no": 1, "values": {"date": tomorrow, "description": "Good IST line", "debit": "100.00", "credit": ""}},
        {"row_no": 2, "values": {"date": "10-10-2026", "description": "Both sides", "debit": "10.00", "credit": "20.00"}},
        {"row_no": 3, "values": {"date": "10-10-2026", "description": "Zero", "debit": "0", "credit": ""}},
        {"row_no": 4, "values": {"date": "bad-date", "description": "Bad date", "debit": "10.00", "credit": ""}},
        {"row_no": 5, "values": {"date": day_after, "description": "Future", "debit": "10.00", "credit": ""}},
    ]
    chk = (await admin.post(f"{BASE}/banking/imports/{imp_id}/rows", json={"rows": rows})).json()["bank_import"]
    assert chk["rows_new"] == 1 and chk["rows_error"] == 4

    # skip_errors=false -> 422, nothing written.
    refused = await admin.post(f"{BASE}/banking/imports/{imp_id}/run", json={"skip_errors": False})
    assert refused.status_code == 422
    assert refused.json()["detail"]["code"] == "BANK_IMPORT_HAS_ERRORS"
    assert (
        await db_session.scalar(
            select(func.count(BankTransaction.id)).where(BankTransaction.money_account_id == uuid.UUID(bank["id"]))
        )
        == 0
    )

    # Another org cannot read or run the import (restore admin actor after switching shared client).
    other = client_as(*permissions.ALL, org_id=OTHER_ORG_ID)
    assert (await other.get(f"{BASE}/banking/imports/{imp_id}")).status_code == 404
    assert (await other.post(f"{BASE}/banking/imports/{imp_id}/run", json={"skip_errors": True})).status_code == 404

    # skip_errors=true -> only the 1 valid line imports.
    admin = client_as(*permissions.ALL)
    ok = await admin.post(f"{BASE}/banking/imports/{imp_id}/run", json={"skip_errors": True})
    assert ok.status_code == 200 and ok.json()["status"] == "imported"
    assert (
        await db_session.scalar(
            select(func.count(BankTransaction.id)).where(BankTransaction.money_account_id == uuid.UUID(bank["id"]))
        )
        == 1
    )


@pytest.mark.asyncio
async def test_multi_batch_occurrences_and_reverse_chronological_balance(admin, db_session):
    bank = await _make_bank(admin, "Axis Reverse")
    mapping = {"date": "Date", "description": "Desc", "debit": "Dr", "credit": "Cr", "balance": "Bal"}
    imp_id = (
        await admin.post(
            f"{BASE}/banking/accounts/{bank['id']}/imports",
            json={"file_name": "desc.csv", "mapping": mapping, "date_format": "YYYY-MM-DD"},
        )
    ).json()["id"]

    # Batch 1: newest row first (reverse chronological).
    b1 = await admin.post(
        f"{BASE}/banking/imports/{imp_id}/rows",
        json={
            "rows": [
                {"row_no": 1, "values": {"date": "2026-10-03", "description": "Fee", "debit": "50.00", "credit": "", "balance": "900.00"}},
            ]
        },
    )
    assert b1.status_code == 200

    # Batch 2: identical ₹50 line on same date + older deposit row.
    b2 = await admin.post(
        f"{BASE}/banking/imports/{imp_id}/rows",
        json={
            "rows": [
                {"row_no": 2, "values": {"date": "2026-10-03", "description": "Fee", "debit": "50.00", "credit": "", "balance": "950.00"}},
                {"row_no": 3, "values": {"date": "2026-10-01", "description": "Open", "debit": "", "credit": "1000.00", "balance": "1000.00"}},
            ]
        },
    )
    assert b2.status_code == 200
    summary = b2.json()["bank_import"]
    assert summary["rows_total"] == 3
    assert summary["rows_new"] == 3
    assert summary["rows_warning"] == 0
    assert summary["closing_balance"] == "900.00"

    run = await admin.post(f"{BASE}/banking/imports/{imp_id}/run", json={"skip_errors": False})
    assert run.status_code == 200
    fps = (
        await db_session.execute(
            select(BankTransaction.fingerprint).where(BankTransaction.money_account_id == uuid.UUID(bank["id"]))
        )
    ).scalars().all()
    assert len(set(fps)) == 3


@pytest.mark.asyncio
async def test_newest_first_last_statement_balance_on_account(admin):
    """R1.1: lines 1,000 -> 1,100 -> 1,050 across two days, newest first, report 1,050.00."""
    bank = await _make_bank(admin, "HDFC Newest First")
    mapping = {"date": "Date", "description": "Desc", "debit": "Dr", "credit": "Cr", "balance": "Bal"}
    imp_id = (
        await admin.post(
            f"{BASE}/banking/accounts/{bank['id']}/imports",
            json={"file_name": "newest_first.csv", "mapping": mapping, "date_format": "YYYY-MM-DD"},
        )
    ).json()["id"]
    chk = await admin.post(
        f"{BASE}/banking/imports/{imp_id}/rows",
        json={
            "rows": [
                {"row_no": 1, "values": {"date": "2026-10-02", "description": "Bank fee", "debit": "50.00", "credit": "", "balance": "1050.00"}},
                {"row_no": 2, "values": {"date": "2026-10-02", "description": "Client receipt", "debit": "", "credit": "100.00", "balance": "1100.00"}},
                {"row_no": 3, "values": {"date": "2026-10-01", "description": "Opening deposit", "debit": "", "credit": "1000.00", "balance": "1000.00"}},
            ]
        },
    )
    assert chk.status_code == 200, chk.text
    summary = chk.json()["bank_import"]
    assert summary["rows_warning"] == 0
    assert summary["closing_balance"] == "1050.00"

    run = await admin.post(f"{BASE}/banking/imports/{imp_id}/run", json={"skip_errors": False})
    assert run.status_code == 200

    acct = (await admin.get(f"{BASE}/banking/accounts/{bank['id']}")).json()
    assert acct["last_statement_date"] == "2026-10-02"
    assert acct["last_statement_balance"] == "1050.00"


@pytest.mark.asyncio
async def test_import_into_switched_off_account_refused(admin):
    """R1.4: cannot start a statement import into a switched-off account."""
    bank = await _make_bank(admin, "Old Bank")
    off = await admin.patch(
        f"{BASE}/banking/accounts/{bank['id']}", headers={"If-Match": '"1"'}, json={"is_active": False}
    )
    assert off.status_code == 200

    res = await admin.post(
        f"{BASE}/banking/accounts/{bank['id']}/imports",
        json={"file_name": "stmt.csv", "mapping": {"date": "D", "description": "N", "amount": "A"}, "date_format": "YYYY-MM-DD"},
    )
    assert res.status_code == 409, res.text
    assert res.json()["detail"]["code"] == "MONEY_ACCOUNT_IN_USE"


@pytest.mark.asyncio
async def test_second_batch_does_not_rewrite_unchanged_rows(admin, test_engine):
    """R1.5: checking batch 2 does not issue UPDATE on unchanged batch 1 rows."""
    from sqlalchemy import event

    bank = await _make_bank(admin, "Batch Bank")
    mapping = {"date": "Date", "description": "Desc", "debit": "Dr", "credit": "Cr"}
    imp_id = (
        await admin.post(
            f"{BASE}/banking/accounts/{bank['id']}/imports",
            json={"file_name": "batches.csv", "mapping": mapping, "date_format": "YYYY-MM-DD"},
        )
    ).json()["id"]

    b1 = await admin.post(
        f"{BASE}/banking/imports/{imp_id}/rows",
        json={
            "rows": [
                {"row_no": 1, "values": {"date": "2026-10-01", "description": "Alpha", "debit": "", "credit": "100.00"}},
                {"row_no": 2, "values": {"date": "2026-10-02", "description": "Beta", "debit": "20.00", "credit": ""}},
            ]
        },
    )
    assert b1.status_code == 200
    batch1_ids = {r["id"] for r in b1.json()["rows"]}

    updated_ids: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("UPDATE BANK_IMPORT_ROWS"):
            updated_ids.append(parameters[-1])

    event.listen(test_engine.sync_engine, "before_cursor_execute", _capture)
    try:
        b2 = await admin.post(
            f"{BASE}/banking/imports/{imp_id}/rows",
            json={
                "rows": [
                    {"row_no": 3, "values": {"date": "2026-10-03", "description": "Gamma", "debit": "30.00", "credit": ""}},
                ]
            },
        )
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", _capture)

    assert b2.status_code == 200
    assert not (set(updated_ids) & batch1_ids)
