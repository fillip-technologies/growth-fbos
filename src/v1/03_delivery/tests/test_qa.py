"""M8 QA & testing: test cases, test runs with pass/fail counts, defects, and blocker-gated release sign-off."""
import uuid

import pytest

import permissions
from tests.test_permissions import BASE, client_as  # noqa: F401

pytestmark = pytest.mark.asyncio

QA = f"{BASE}/qa"
DEV = f"{BASE}/dev"


async def test_qa_test_cases_runs_defects_and_release_signoff_gate(async_client):
    rel = (
        await async_client.post(
            f"{DEV}/releases",
            json={"version_tag": "v3.0.0-rc1", "environment": "staging"},
        )
    ).json()

    tc1 = (
        await async_client.post(
            f"{QA}/test-cases",
            json={
                "title": "SSO login succeeds with valid SAML assertion",
                "steps": [{"step_no": 1, "action": "Submit SAML response", "expected": "Session cookie issued"}],
                "priority": "critical",
                "case_type": "security",
            },
        )
    ).json()
    tc2 = (
        await async_client.post(
            f"{QA}/test-cases",
            json={"title": "Invalid token returns 401", "priority": "high"},
        )
    ).json()
    assert tc1["case_key"].startswith("TC-")

    # Create test run linked to release -> record results -> complete run.
    run = (
        await async_client.post(
            f"{QA}/test-runs",
            json={
                "release_id": rel["id"],
                "name": "RC1 Smoke & Regression",
                "environment": "staging",
                "test_case_ids": [tc1["id"], tc2["id"]],
            },
        )
    ).json()
    assert run["run_no"].startswith("TR-") and run["pending_count"] == 2

    res_upd = await async_client.post(
        f"{QA}/test-runs/{run['id']}/results",
        json={
            "results": [
                {"test_case_id": tc1["id"], "outcome": "failed", "notes": "500 on empty assertion"},
                {"test_case_id": tc2["id"], "outcome": "passed"},
            ]
        },
    )
    assert res_upd.status_code == 200
    assert (res_upd.json()["passed_count"], res_upd.json()["failed_count"], res_upd.json()["pending_count"]) == (1, 1, 0)
    assert (await async_client.post(f"{QA}/test-runs/{run['id']}/complete")).json()["status"] == "completed"

    # File blocker defect on the release -> approved sign-off must be blocked (409 QA_BLOCKERS_OPEN).
    bug = (
        await async_client.post(
            f"{QA}/defects",
            json={
                "release_id": rel["id"],
                "test_run_id": run["id"],
                "test_case_id": tc1["id"],
                "title": "Empty SAML crashes ACS endpoint",
                "severity": "blocker",
            },
        )
    ).json()
    assert bug["defect_key"].startswith("BUG-") and bug["status"] == "open"

    blocked = await async_client.post(
        f"{QA}/releases/{rel['id']}/signoff",
        json={"decision": "approved", "notes": "Trying early"},
    )
    assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "QA_BLOCKERS_OPEN"

    # Verify/close the blocker defect -> approved sign-off succeeds & promotes release draft -> candidate.
    await async_client.patch(
        f"{QA}/defects/{bug['id']}",
        json={"status": "verified", "resolution_notes": "Added XML schema check"},
    )
    signoff = await async_client.post(
        f"{QA}/releases/{rel['id']}/signoff",
        json={"decision": "approved", "notes": "All checks verified green"},
    )
    assert signoff.status_code == 201
    s = signoff.json()
    assert (s["decision"], s["passed_count"], s["failed_count"], s["open_blocker_defects"]) == ("approved", 1, 1, 0)
    assert (await async_client.get(f"{DEV}/releases/{rel['id']}")).json()["status"] == "candidate"

    summary = (await async_client.get(f"{QA}/summary")).json()
    assert (summary["total_test_cases"], summary["test_runs_count"], summary["approved_signoffs"]) == (2, 1, 1)


async def test_qa_permissions(client_as):
    reader = client_as(uuid.uuid4(), permissions.QA_READ)
    assert (await reader.get(f"{QA}/summary")).status_code == 200
    assert (await reader.get(f"{QA}/test-cases")).status_code == 200
    assert (await reader.post(f"{QA}/test-cases", json={"title": "NoWrite"})).status_code == 403
