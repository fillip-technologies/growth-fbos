"""M9 Risk register, compliance calendar/evidence, and internal audits & observations."""
import uuid

import pytest

import permissions
from tests.conftest import BASE

pytestmark = pytest.mark.asyncio


async def test_risks_compliance_evidence_and_internal_audits(client_as):
    client = client_as(permissions.COMPLIANCE_READ, permissions.COMPLIANCE_MANAGE)

    # Compliance requirement & evidence review.
    req = (
        await client.post(
            f"{BASE}/compliance/requirements",
            json={"code": "ISO-A12", "framework": "ISO27001", "requirement": "Backup testing quarterly", "frequency": "quarterly", "next_due": "2027-03-31"},
        )
    )
    assert req.status_code == 201, req.text
    req_id = req.json()["id"]

    ev = (
        await client.post(
            f"{BASE}/compliance/requirements/{req_id}/evidence",
            json={"period": "2026-Q4", "document_id": str(uuid.uuid4())},
        )
    ).json()
    assert ev["status"] == "pending"

    rev = (await client.post(f"{BASE}/compliance/evidence/{ev['id']}/review", json={"status": "approved"})).json()
    assert rev["status"] == "approved"

    listed_req = (await client.get(f"{BASE}/compliance/requirements", params={"framework": "ISO27001"})).json()["data"][0]
    assert (listed_req["evidence_count"], listed_req["approved_count"]) == (1, 1)

    # Risk register + summary matrix.
    r1 = (
        await client.post(
            f"{BASE}/risks",
            json={"title": "Key cloud region outage", "category": "operational", "likelihood": 4, "impact": 5, "mitigation_plan": "Multi-region failover"},
        )
    ).json()
    assert r1["risk_key"].startswith("RSK-") and r1["inherent_score"] == 20

    r2 = (
        await client.post(
            f"{BASE}/risks",
            json={"title": "Office lease hike", "category": "financial", "likelihood": 2, "impact": 3},
        )
    ).json()
    assert r2["inherent_score"] == 6

    summary = (await client.get(f"{BASE}/risks/summary")).json()
    assert (summary["total"], summary["high_risks"], summary["low_risks"]) == (2, 1, 1)

    # Internal audit & observation remediation -> verification.
    aud = (
        await client.post(
            f"{BASE}/internal-audits",
            json={"title": "Q4 Security Audit", "framework": "ISO27001", "scheduled_start": "2026-12-01", "scheduled_end": "2026-12-10"},
        )
    ).json()
    assert aud["audit_no"].startswith("AUD-")

    obs = (
        await client.post(
            f"{BASE}/internal-audits/{aud['id']}/observations",
            json={"requirement_id": req_id, "title": "Restore drill log unsigned", "finding": "Missing sign-off", "severity": "high"},
        )
    ).json()
    assert obs["obs_key"].startswith("OBS-") and obs["status"] == "open"

    upd_obs = (
        await client.patch(
            f"{BASE}/audit-observations/{obs['id']}",
            json={"status": "verified", "remediation_notes": "Signed off by SRE lead"},
        )
    ).json()
    assert upd_obs["status"] == "verified" and upd_obs["verified_at"] is not None
