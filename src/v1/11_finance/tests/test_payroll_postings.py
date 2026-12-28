"""Tests for internal payroll postings: accrued (month-end) + paid (disbursement), idempotency, claim mapping (step 4.11)."""
from decimal import Decimal
import uuid

import pytest

from tests.conftest import BASE, TEST_ORG_ID

pytestmark = pytest.mark.asyncio


async def _codes(admin, entry_id: str) -> dict[str, tuple[Decimal, Decimal]]:
    lines = (await admin.get(f"{BASE}/journal-entries/{entry_id}")).json()["lines"]
    assert sum(Decimal(l["debit"]) for l in lines) == sum(Decimal(l["credit"]) for l in lines)
    return {l.get("account_code") or l.get("account", {}).get("code"): (Decimal(l["debit"]), Decimal(l["credit"])) for l in lines}


async def test_payroll_posting_accrued_and_paid_idempotent(admin):
    run_id = str(uuid.uuid4())
    payload = {
        "run_id": run_id,
        "organization_id": str(TEST_ORG_ID),
        "payroll_code": "PAY-2026-11",
        "year": 2026,
        "month": 11,
        "disbursed_date": "2026-12-02",
        "total_gross": "105000.00",
        "reimbursements_by_category": {
            "travel": "2000.00",
            "office_supplies": "1000.00",
            "broadband": "1500.00",
            "medical": "500.00",
        },
        "total_bonus": "0.00",
        "total_pf": "3600.00",
        "total_pt": "200.00",
        "total_tds": "5000.00",
        "total_net": "96200.00",
        "workers_count": 3,
    }

    res = await admin.post(f"{BASE}/internal/payroll-postings", json=payload)
    assert res.status_code == 201, res.text
    entries = res.json()
    assert len(entries) == 2

    accrued, paid = entries[0], entries[1]
    assert accrued["entry_date"] == "2026-11-30"
    assert paid["entry_date"] == "2026-12-02"

    ac = await _codes(admin, accrued["id"])
    assert ac["5000"] == (Decimal("100000.00"), Decimal("0.00"))
    assert ac["5120"] == (Decimal("2000.00"), Decimal("0.00"))
    assert ac["5160"] == (Decimal("1000.00"), Decimal("0.00"))
    assert ac["5110"] == (Decimal("1500.00"), Decimal("0.00"))
    assert ac["5900"] == (Decimal("500.00"), Decimal("0.00"))
    assert ac["2200"] == (Decimal("0.00"), Decimal("96200.00"))
    assert ac["2110-192"] == (Decimal("0.00"), Decimal("5000.00"))
    assert ac["2210"] == (Decimal("0.00"), Decimal("3600.00"))
    assert ac["2212"] == (Decimal("0.00"), Decimal("200.00"))

    pc = await _codes(admin, paid["id"])
    assert pc["2200"] == (Decimal("96200.00"), Decimal("0.00"))
    assert pc["1010"] == (Decimal("0.00"), Decimal("96200.00"))

    # Idempotent replay returns 200 with same entries
    again = await admin.post(f"{BASE}/internal/payroll-postings", json=payload)
    assert again.status_code == 200
    assert [e["id"] for e in again.json()] == [e["id"] for e in entries]

    # Lookup endpoint for People's payroll run page
    fetched = await admin.get(f"{BASE}/internal/payroll-postings/{run_id}", params={"organization_id": str(TEST_ORG_ID)})
    assert fetched.status_code == 200
    assert [e["id"] for e in fetched.json()] == [e["id"] for e in entries]


@pytest.mark.parametrize(
    "gross, pf, pt, tds, net, salaries",
    [
        # Pay of 45,500 less 750 for lates and 1,000 one-off, plus the 500 claim: the cuts lower salary expense.
        ("44250.00", "1740.00", "200.00", "1000.00", "41310.00", "43750.00"),
        # The cuts took all of the pay: only the claim is paid, and there is no salary line.
        ("500.00", "0.00", "0.00", "0.00", "500.00", None),
    ],
)
async def test_payroll_lowered_by_late_and_one_off_deductions_still_balances(admin, gross, pf, pt, tds, net, salaries):
    res = await admin.post(
        f"{BASE}/internal/payroll-postings",
        json={
            "run_id": str(uuid.uuid4()),
            "organization_id": str(TEST_ORG_ID),
            "payroll_code": "PAY-2026-11",
            "year": 2026,
            "month": 11,
            "disbursed_date": "2026-12-02",
            "total_gross": gross,
            "reimbursements_by_category": {"travel": "500.00"},
            "total_bonus": "0.00",
            "total_pf": pf,
            "total_pt": pt,
            "total_tds": tds,
            "total_net": net,
            "workers_count": 1,
        },
    )
    assert res.status_code == 201, res.text
    accrued, paid = res.json()
    ac = await _codes(admin, accrued["id"])  # also checks debits equal credits
    assert ac.get("5000") == ((Decimal(salaries), Decimal("0.00")) if salaries else None)
    assert ac["5120"] == (Decimal("500.00"), Decimal("0.00"))
    assert ac["2200"] == (Decimal("0.00"), Decimal(net))
    assert (await _codes(admin, paid["id"]))["2200"] == (Decimal(net), Decimal("0.00"))
