"""Tests for statutory payments: TDS (per section + interest/late fee), PF, ESI, PT and delete (step 4.9)."""
from decimal import Decimal

import pytest

from tests.conftest import BASE

pytestmark = pytest.mark.asyncio


async def _codes(admin, entry_id: str) -> dict[str, tuple[Decimal, Decimal]]:
    lines = (await admin.get(f"{BASE}/journal-entries/{entry_id}")).json()["lines"]
    assert sum(Decimal(l["debit"]) for l in lines) == sum(Decimal(l["credit"]) for l in lines)
    return {l.get("account_code") or l.get("account", {}).get("code"): (Decimal(l["debit"]), Decimal(l["credit"])) for l in lines}


async def test_statutory_payments_tds_pf_esi_pt_and_delete(admin):
    # TDS requires tds_section
    bad = await admin.post(f"{BASE}/statutory-payments", json={
        "kind": "tds", "period_month": "2026-11", "payment_date": "2026-12-07", "amount": "1000.00",
    })
    assert bad.status_code == 422

    # TDS 194J with interest and late fee
    tds = await admin.post(f"{BASE}/statutory-payments", json={
        "kind": "tds", "tds_section": "PROFESSIONAL_FEES", "period_month": "2026-11",
        "challan_no": "CHL-281-01", "bsr_code": "0510001", "payment_date": "2026-12-07",
        "amount": "1000.00", "interest": "15.00", "late_fee": "200.00",
    })
    assert tds.status_code == 201, tds.text
    t = tds.json()
    assert t["total_paid"] == "1215.00"
    tc = await _codes(admin, t["ledger_entries"][0]["id"])
    assert tc["2110-194J"] == (Decimal("1000.00"), Decimal("0.00"))
    assert tc["5200"] == (Decimal("215.00"), Decimal("0.00"))
    assert tc["1010"] == (Decimal("0.00"), Decimal("1215.00"))

    # PF, ESI, PT
    for kind, expected_code in (("pf", "2210"), ("esi", "2211"), ("pt", "2212")):
        res = await admin.post(f"{BASE}/statutory-payments", json={
            "kind": kind, "period_month": "2026-11", "payment_date": "2026-12-10", "amount": "500.00",
        })
        assert res.status_code == 201, res.text
        c = await _codes(admin, res.json()["ledger_entries"][0]["id"])
        assert c[expected_code] == (Decimal("500.00"), Decimal("0.00"))
        assert c["1010"] == (Decimal("0.00"), Decimal("500.00"))

    # Delete reverses entry
    assert (await admin.delete(f"{BASE}/statutory-payments/{t['id']}")).status_code == 204
    orig = (await admin.get(f"{BASE}/journal-entries/{t['ledger_entries'][0]['id']}")).json()
    assert orig["status"] == "reversed"
