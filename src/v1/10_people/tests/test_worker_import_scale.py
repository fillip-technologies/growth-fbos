"""
Scale, batch-limit, and cross-kind verification for People CSV imports (I11):
- 10,000 employees checked in 20 batches of 500 and committed together in one transaction.
- Batched scale + error guards across leave_balances, salary_structures, and bank_details.
"""
from datetime import date
import uuid

import pytest
from sqlalchemy import func, select

from models.absence import LeaveAccrualLedger, LeavePlan
from models.payroll import SalaryStructure
from models.worker import SensitiveAccessLog, Worker, WorkerBankAccount, WorkerTimelineEvent
from models.worker_import import WorkerImportRow
from models.worker_post import WorkerPost
from services import notification_client
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

IMPORTS = "/v1/worker-imports"


async def test_people_ten_thousand_row_import_in_batches_of_500(
    async_client, db_session, identity, monkeypatch
):
    notified: list = []
    monkeypatch.setattr(notification_client.notification_client, "notify", lambda *a, **kw: notified.append(a))
    identity.add_unit("ENG", "Engineering")

    job = (
        await async_client.post(
            IMPORTS, json={"kind": "people", "file_name": "ten_k_staff.csv", "total_rows": 10_000}
        )
    ).json()

    # Batches over 500 rows are rejected before checking.
    oversized = await async_client.post(
        f"{IMPORTS}/{job['id']}/rows",
        json={
            "rows": [
                {
                    "row_no": 2 + i,
                    "values": {
                        "first_name": "Staff",
                        "work_email": f"over{i}@company.in",
                        "designation": "Engineer",
                        "date_of_joining": "2024-01-01",
                    },
                }
                for i in range(501)
            ]
        },
    )
    assert oversized.status_code in (400, 422)

    for batch_idx in range(20):
        offset = batch_idx * 500
        rows = []
        for i in range(500):
            idx = offset + i
            values = {
                "external_ref": f"WK-10K-{idx}",
                "worker_code": f"EMP10K-{idx:05d}",
                "first_name": f"Employee{idx}",
                "last_name": "Test",
                "work_email": f"emp{idx}@company.in",
                "unit_code": "ENG",
                "designation": "Software Engineer",
                "date_of_joining": "2024-01-15",
            }
            if batch_idx > 0:
                values["manager_code"] = f"EMP10K-{idx % 500:05d}"
            rows.append({"row_no": 2 + idx, "values": values})

        chk = await async_client.post(f"{IMPORTS}/{job['id']}/rows", json={"rows": rows})
        assert chk.status_code == 200, chk.text
        assert chk.json()["worker_import"]["error_rows"] == 0

    assert (await db_session.execute(select(func.count(Worker.id)))).scalar_one() == 0

    page = await async_client.get(f"{IMPORTS}/{job['id']}/rows", params={"limit": 100, "after_row": 9901})
    assert page.status_code == 200 and len(page.json()["data"]) == 100

    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 200, res.text
    assert (res.json()["status"], res.json()["created"], res.json()["skipped"]) == ("imported", 10_000, 0)
    assert (await db_session.execute(select(func.count(Worker.id)))).scalar_one() == 10_000
    assert (await db_session.execute(select(func.count(WorkerPost.id)))).scalar_one() == 10_000
    assert (
        await db_session.execute(
            select(func.count(WorkerTimelineEvent.id)).where(WorkerTimelineEvent.event_category == "imported")
        )
    ).scalar_one() == 10_000
    assert identity.provisioned_users == []
    assert notified == []


async def test_attached_worker_import_kinds_scale_and_error_guards(
    async_client, db_session, monkeypatch
):
    notified: list = []
    monkeypatch.setattr(notification_client.notification_client, "notify", lambda *a, **kw: notified.append(a))

    # Unknown import kind rejected cleanly.
    bad_kind = await async_client.post(IMPORTS, json={"kind": "unknown_kind", "file_name": "x.csv", "total_rows": 1})
    assert bad_kind.status_code in (400, 422)

    # Seed 1,000 workers in 2 batches of 500.
    w_job = (await async_client.post(IMPORTS, json={"kind": "people", "file_name": "base.csv", "total_rows": 1000})).json()
    for b in range(2):
        offset = b * 500
        await async_client.post(
            f"{IMPORTS}/{w_job['id']}/rows",
            json={
                "rows": [
                    {
                        "row_no": 2 + offset + i,
                        "values": {
                            "worker_code": f"BAT-{offset + i:04d}",
                            "first_name": "Staff",
                            "last_name": str(offset + i),
                            "work_email": f"bat{offset + i}@company.in",
                            "designation": "Analyst",
                            "date_of_joining": "2024-01-01",
                        },
                    }
                    for i in range(500)
                ]
            },
        )
    assert (await async_client.post(f"{IMPORTS}/{w_job['id']}/run", json={})).json()["created"] == 1000

    db_session.add(LeavePlan(organization_id=TEST_ORG_ID, code="ANNUAL", name="Annual Leave", annual_quota=18))
    await db_session.commit()

    # 1,000 leave opening balances in 2 batches of 500.
    l_job = (await async_client.post(IMPORTS, json={"kind": "leave_balances", "file_name": "leave.csv", "total_rows": 1000})).json()
    for b in range(2):
        offset = b * 500
        res = await async_client.post(
            f"{IMPORTS}/{l_job['id']}/rows",
            json={
                "rows": [
                    {
                        "row_no": 2 + offset + i,
                        "values": {
                            "worker_code": f"BAT-{offset + i:04d}",
                            "leave_plan_code": "ANNUAL",
                            "days": "12.5",
                            "effective_date": "2026-01-01",
                        },
                    }
                    for i in range(500)
                ]
            },
        )
        assert res.json()["worker_import"]["error_rows"] == 0
    assert (await async_client.post(f"{IMPORTS}/{l_job['id']}/run", json={})).json()["created"] == 1000
    assert (
        await db_session.execute(
            select(func.count(LeaveAccrualLedger.id)).where(LeaveAccrualLedger.transaction_type == "opening_balance")
        )
    ).scalar_one() == 1000

    # 1,000 salary structures in 2 batches of 500.
    s_job = (await async_client.post(IMPORTS, json={"kind": "salary_structures", "file_name": "sal.csv", "total_rows": 1000})).json()
    for b in range(2):
        offset = b * 500
        res = await async_client.post(
            f"{IMPORTS}/{s_job['id']}/rows",
            json={
                "rows": [
                    {
                        "row_no": 2 + offset + i,
                        "values": {
                            "worker_code": f"BAT-{offset + i:04d}",
                            "basic_salary": "50000",
                            "hra": "20000",
                            "effective_from": "2026-04-01",
                            "is_current": "yes",
                        },
                    }
                    for i in range(500)
                ]
            },
        )
        assert res.json()["worker_import"]["error_rows"] == 0
    assert (await async_client.post(f"{IMPORTS}/{s_job['id']}/run", json={})).json()["created"] == 1000
    assert (await db_session.execute(select(func.count(SalaryStructure.id)).where(SalaryStructure.is_current == True))).scalar_one() == 1000

    # 1,000 bank accounts in 2 batches of 500, verifying raw numbers are masked everywhere.
    b_job = (await async_client.post(IMPORTS, json={"kind": "bank_details", "file_name": "bank.csv", "total_rows": 1000})).json()
    for b in range(2):
        offset = b * 500
        res = await async_client.post(
            f"{IMPORTS}/{b_job['id']}/rows",
            json={
                "rows": [
                    {
                        "row_no": 2 + offset + i,
                        "values": {
                            "worker_code": f"BAT-{offset + i:04d}",
                            "account_holder_name": f"Staff {offset + i}",
                            "bank_name": "HDFC Bank",
                            "account_number": f"5010099{offset + i:05d}",
                            "ifsc": "HDFC0001234",
                            "account_type": "savings",
                        },
                    }
                    for i in range(500)
                ]
            },
        )
        assert res.json()["worker_import"]["error_rows"] == 0
        assert "5010099" not in res.text

    stored_bank_rows = list(
        (await db_session.execute(select(WorkerImportRow).where(WorkerImportRow.import_id == uuid.UUID(b_job["id"])))).scalars()
    )
    assert all("5010099" not in repr(r.data) for r in stored_bank_rows)

    assert (await async_client.post(f"{IMPORTS}/{b_job['id']}/run", json={})).json()["created"] == 1000
    assert (await db_session.execute(select(func.count(WorkerBankAccount.id)))).scalar_one() == 1000
    assert (await db_session.execute(select(func.count(SensitiveAccessLog.id)))).scalar_one() == 1000
    assert notified == []
