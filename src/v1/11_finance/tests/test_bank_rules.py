"""Banking rule tests (step 3.7): priority, auto vs suggest, account scope, inactive target."""
import pytest

import permissions
from tests.conftest import BASE, OTHER_ORG_ID

pytestmark = pytest.mark.asyncio


async def _make_bank(admin, name: str) -> dict:
    res = await admin.post(f"{BASE}/banking/accounts", json={"kind": "bank", "name": name})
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
        json={"rows": [{"row_no": i + 1, "values": r} for i, r in enumerate(rows)]},
    )
    assert chk.status_code == 200, chk.text
    run = await admin.post(f"{BASE}/banking/imports/{imp}/run", json={"skip_errors": False})
    assert run.status_code == 200, run.text
    txns = (await admin.get(f"{BASE}/banking/transactions", params={"account_id": account_id})).json()["data"]
    return {t["reference"]: t for t in txns}


async def test_rules_priority_auto_vs_suggest_account_scope_and_auto_on_import(admin):
    hdfc = await _make_bank(admin, "HDFC")
    icici = await _make_bank(admin, "ICICI")
    accts = {a["system_key"]: a for a in (await admin.get(f"{BASE}/ledger-accounts")).json()["data"] if a["system_key"]}

    # Lower priority number wins (10 beats 20).
    r_low = (
        await admin.post(
            f"{BASE}/banking/rules",
            json={
                "name": "Broad AWS rule",
                "text_contains": "aws",
                "direction": "out",
                "priority": 20,
                "ledger_account_id": accts["expense_other"]["id"],
                "apply_automatically": False,
            },
        )
    ).json()
    r_high = (
        await admin.post(
            f"{BASE}/banking/rules",
            json={
                "name": "AWS auto software",
                "text_contains": "aws",
                "direction": "out",
                "amount_max": "5000.00",
                "priority": 10,
                "ledger_account_id": accts["expense_software"]["id"],
                "apply_automatically": True,
            },
        )
    ).json()
    r_hdfc_only = (
        await admin.post(
            f"{BASE}/banking/rules",
            json={
                "name": "HDFC bank fee",
                "money_account_id": hdfc["id"],
                "text_contains": "sms charge",
                "direction": "out",
                "priority": 30,
                "ledger_account_id": accts["expense_bank_charges"]["id"],
                "apply_automatically": False,
            },
        )
    ).json()

    # List is ordered by ascending priority.
    listed = (await admin.get(f"{BASE}/banking/rules")).json()["data"]
    assert [r["id"] for r in listed] == [r_high["id"], r_low["id"], r_hdfc_only["id"]]

    # Import auto-applies rules immediately!
    hdfc_lines = await _import_lines(
        admin,
        hdfc["id"],
        [
            {"date": "2026-10-05", "description": "AWS INDIA CLOUD", "reference": "AWS1", "debit": "1200.00", "credit": ""},
            {"date": "2026-10-06", "description": "AWS ENTERPRISE", "reference": "AWS2", "debit": "9000.00", "credit": ""},
            {"date": "2026-10-07", "description": "SMS CHARGE", "reference": "SMS1", "debit": "25.00", "credit": ""},
        ],
    )
    # Priority 10 auto rule matched AWS1 (amount <= 5000) -> categorized + posted + times_used bumped.
    assert hdfc_lines["AWS1"]["status"] == "categorized"
    assert hdfc_lines["AWS1"]["rule_id"] == r_high["id"]
    assert hdfc_lines["AWS1"]["splits"][0]["ledger_account_id"] == accts["expense_software"]["id"]
    assert len(hdfc_lines["AWS1"]["ledger_entries"]) == 1

    # AWS2 exceeded amount_max of r_high -> fell through to r_low (suggest only!).
    assert hdfc_lines["AWS2"]["status"] == "unreviewed"
    assert hdfc_lines["AWS2"]["rule_id"] == r_low["id"]
    assert hdfc_lines["AWS2"]["splits"] == []

    # HDFC-only rule suggested on HDFC...
    assert hdfc_lines["SMS1"]["status"] == "unreviewed"
    assert hdfc_lines["SMS1"]["rule_id"] == r_hdfc_only["id"]

    # ...but did NOT touch ICICI!
    icici_lines = await _import_lines(
        admin,
        icici["id"],
        [{"date": "2026-10-07", "description": "SMS CHARGE", "reference": "IC-SMS", "debit": "25.00", "credit": ""}],
    )
    assert icici_lines["IC-SMS"]["rule_id"] is None

    # times_used bumped only for auto-applied rule.
    assert (await admin.get(f"{BASE}/banking/rules/{r_high['id']}")).json()["times_used"] == 1
    assert (await admin.get(f"{BASE}/banking/rules/{r_low['id']}")).json()["times_used"] == 0

    # Deleting a rule clears rule_id on referencing transactions.
    assert (await admin.delete(f"{BASE}/banking/rules/{r_hdfc_only['id']}")).status_code == 204
    assert (await admin.get(f"{BASE}/banking/transactions/{hdfc_lines['SMS1']['id']}")).json()["rule_id"] is None


async def test_rule_with_switched_off_account_or_closed_month_is_skipped_and_reported(admin, client_as):
    hdfc = await _make_bank(admin, "HDFC Skip")
    custom = (
        await admin.post(
            f"{BASE}/ledger-accounts",
            json={"code": "5950", "name": "Temp Misc", "account_type": "expense", "sub_type": "expense"},
        )
    ).json()
    accts = {a["system_key"]: a for a in (await admin.get(f"{BASE}/ledger-accounts")).json()["data"] if a["system_key"]}

    # Create rule targeting custom account, then switch custom account off.
    rule_bad = (
        await admin.post(
            f"{BASE}/banking/rules",
            json={
                "name": "Temp Misc rule",
                "text_contains": "misc",
                "priority": 5,
                "ledger_account_id": custom["id"],
                "apply_automatically": True,
            },
        )
    ).json()
    assert (await admin.patch(f"{BASE}/ledger-accounts/{custom['id']}", json={"is_active": False})).status_code == 200

    # Fallback rule at lower priority.
    rule_ok = (
        await admin.post(
            f"{BASE}/banking/rules",
            json={
                "name": "Fallback other",
                "text_contains": "misc",
                "priority": 50,
                "ledger_account_id": accts["expense_other"]["id"],
                "apply_automatically": False,
            },
        )
    ).json()

    lines = await _import_lines(
        admin,
        hdfc["id"],
        [{"date": "2026-10-08", "description": "MISC CHARGE", "reference": "M1", "debit": "50.00", "credit": ""}],
    )
    # Switched-off rule skipped, fallback rule suggested!
    assert lines["M1"]["status"] == "unreviewed"
    assert lines["M1"]["rule_id"] == rule_ok["id"]

    # Explicit apply reports the skipped inactive rule.
    applied = await admin.post(f"{BASE}/banking/rules/apply", json={"account_id": hdfc["id"]})
    assert applied.status_code == 200, applied.text
    assert any(s["rule_id"] == rule_bad["id"] and "switched off" in s["reason"] for s in applied.json()["skipped"])

    # Closed month skips auto-apply without failing import, leaves 0 splits & 0 entries, while open-month line still auto-applies.
    periods = (await admin.get(f"{BASE}/accounting-periods", params={"on": "2026-09-10"})).json()["data"]
    sep_period = next(p for p in periods if p["starts_on"] == "2026-09-01")
    assert (await admin.patch(f"{BASE}/accounting-periods/{sep_period['id']}", json={"status": "closed"})).status_code == 200
    r_hosting = (
        await admin.post(
            f"{BASE}/banking/rules",
            json={
                "name": "Closed month auto",
                "text_contains": "hosting",
                "priority": 1,
                "ledger_account_id": accts["expense_software"]["id"],
                "apply_automatically": True,
            },
        )
    ).json()
    mixed_lines = await _import_lines(
        admin,
        hdfc["id"],
        [
            {"date": "2026-09-10", "description": "HOSTING FEE", "reference": "H1", "debit": "100.00", "credit": ""},
            {"date": "2026-10-10", "description": "HOSTING FEE OCT", "reference": "H2", "debit": "200.00", "credit": ""},
        ],
    )
    assert mixed_lines["H1"]["status"] == "unreviewed"
    assert mixed_lines["H1"]["rule_id"] == r_hosting["id"]
    assert mixed_lines["H1"]["splits"] == []
    assert mixed_lines["H1"]["ledger_entries"] == []
    assert mixed_lines["H2"]["status"] == "categorized"
    assert mixed_lines["H2"]["rule_id"] == r_hosting["id"]
    assert len(mixed_lines["H2"]["splits"]) == 1
    assert len(mixed_lines["H2"]["ledger_entries"]) == 1

    # Tenant isolation.
    other = client_as(*permissions.ALL, org_id=OTHER_ORG_ID)
    assert (await other.get(f"{BASE}/banking/rules/{rule_ok['id']}")).status_code == 404
