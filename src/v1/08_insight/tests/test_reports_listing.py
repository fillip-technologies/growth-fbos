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


async def test_runs_by_someone_else_are_hidden_unless_the_caller_manages_reports(client_as, db_session):
    # A run's rows follow the visibility of whoever ran it, so a reader sees only their own runs.
    from models.analytics import ReportRun

    report = ReportDefinition(organization_id=TEST_ORG_ID, code="team-tasks", name="Team tasks", dataset="tasks")
    db_session.add(report)
    await db_session.flush()
    theirs = ReportRun(report_id=report.id, requested_by=uuid.uuid4(), parameters={}, format="csv", status="done")
    db_session.add(theirs)
    await db_session.commit()

    reader = client_as(permissions.REPORT_READ)
    mine = await reader.post(f"{BASE}/reports/team-tasks/runs", json={"parameters": {}, "format": "csv"})
    assert mine.status_code == 202, mine.text
    listed = await reader.get(f"{BASE}/report-runs")
    assert [r["id"] for r in listed.json()["data"]] == [mine.json()["id"]]
    assert (await reader.get(f"{BASE}/report-runs/{theirs.id}")).status_code == 404
    assert (await reader.get(f"{BASE}/report-runs/{mine.json()['id']}")).status_code == 200

    manager = client_as(permissions.REPORT_MANAGE)
    listed = await manager.get(f"{BASE}/report-runs")
    assert {r["id"] for r in listed.json()["data"]} == {str(theirs.id), mine.json()["id"]}
    assert (await manager.get(f"{BASE}/report-runs/{theirs.id}")).status_code == 200
