"""U3 read endpoints for Reports page (`GET /reports` and `GET /report-runs`). Execution worker remains blocked on A3."""
import uuid

import pytest

import permissions
from models.analytics import ReportDefinition
from tests.conftest import BASE, TEST_ORG_ID

pytestmark = pytest.mark.asyncio


async def test_list_reports_and_report_runs_filtered_by_org_and_params(client_as, db_session):
    db_session.add_all(
        [
            ReportDefinition(
                organization_id=TEST_ORG_ID,
                code="rev-summary",
                name="Revenue Summary",
                dataset="fact_revenue",
                parameters_schema={"from": "date", "to": "date"},
                schedule_rule="monthly",
            ),
            ReportDefinition(
                organization_id=TEST_ORG_ID,
                code="sla-health",
                name="SLA Health",
                dataset="fact_tasks",
            ),
            ReportDefinition(
                organization_id=uuid.uuid4(),
                code="other-org-rep",
                name="Other Org",
                dataset="fact_revenue",
            ),
        ]
    )
    await db_session.commit()

    client = client_as(permissions.ANALYTICS_READ, permissions.REPORT_RUN)

    defs = await client.get(f"{BASE}/reports")
    assert defs.status_code == 200, defs.text
    assert [r["code"] for r in defs.json()["data"]] == ["rev-summary", "sla-health"]

    q1 = await client.post(
        f"{BASE}/reports/rev-summary/runs",
        json={"parameters": {"month": "2026-10"}, "format": "csv"},
    )
    assert q1.status_code == 202
    q2 = await client.post(
        f"{BASE}/reports/sla-health/runs",
        json={"parameters": {}, "format": "pdf"},
    )
    assert q2.status_code == 202

    all_runs = await client.get(f"{BASE}/report-runs")
    assert all_runs.status_code == 200 and len(all_runs.json()["data"]) == 2

    filtered = await client.get(f"{BASE}/report-runs", params={"report_code": "rev-summary", "status": "queued"})
    assert filtered.status_code == 200
    assert [r["report_code"] for r in filtered.json()["data"]] == ["rev-summary"]
    assert filtered.json()["data"][0]["id"] == q1.json()["id"]
