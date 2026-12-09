"""
Leave opening balances CSV import (I7): check-first, writes LeaveAccrualLedger 'opening_balance'
entries, supports re-import skip & immutable adjustment updates, and sends zero notifications.
"""
from datetime import date
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from dependencies import get_actor
from main import app
from models.absence import LeaveAccrualLedger, LeavePlan
from models.worker import Worker
import permissions
from services import notification_client, worker_import
from services.identity_client import Actor
from services.leave_service import get_leave_balance
from services.worker_import import LEAVE_BALANCE_FORMAT, check_leave_balance_values
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

IMPORTS = "/v1/worker-imports"
TODAY = date(2026, 12, 9)


async def _seed_worker_and_plan(db_session):
    w = Worker(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        worker_code="EMP-001",
        first_name="Asha",
        last_name="Rao",
        work_email="asha@company.in",
        designation="Engineer",
        employment_type="full_time",
        status="active",
        date_of_joining=date(2024, 1, 1),
    )
    annual = LeavePlan(organization_id=TEST_ORG_ID, code="ANNUAL", name="Annual Leave", annual_quota=18)
    sick = LeavePlan(organization_id=TEST_ORG_ID, code="SICK", name="Sick Leave", annual_quota=12)
    db_session.add_all([w, annual, sick])
    await db_session.commit()
    return w, annual, sick


async def test_format_template_and_field_checks():
    header, *rows = LEAVE_BALANCE_FORMAT.template_csv.strip().splitlines()
    keys = header.split(",")
    assert set(keys) <= {c.key for c in LEAVE_BALANCE_FORMAT.columns}
    for line in rows:
        assert check_leave_balance_values(dict(zip(keys, line.split(","))), TODAY).errors == []

    assert "worker_code" in {p.column for p in check_leave_balance_values({"leave_plan_code": "ANNUAL", "days": "5", "effective_date": "2026-01-01"}, TODAY).errors}
    assert "days" in {p.column for p in check_leave_balance_values({"worker_code": "EMP-1", "leave_plan_code": "ANNUAL", "days": "-2", "effective_date": "2026-01-01"}, TODAY).errors}
    assert "effective_date" in {p.column for p in check_leave_balance_values({"worker_code": "EMP-1", "leave_plan_code": "ANNUAL", "days": "5", "effective_date": "2027-01-01"}, TODAY).errors}


async def test_leave_balances_import_reimport_and_rollback(async_client, db_session, monkeypatch):
    w, annual, sick = await _seed_worker_and_plan(db_session)
    notified: list = []
    monkeypatch.setattr(notification_client.notification_client, "notify", lambda *a, **kw: notified.append(a))

    job = (
        await async_client.post(IMPORTS, json={"kind": "leave_balances", "file_name": "leave.csv", "total_rows": 2})
    ).json()
    checked = (
        await async_client.post(
            f"{IMPORTS}/{job['id']}/rows",
            json={
                "rows": [
                    {"row_no": 2, "values": {"worker_code": "emp-001", "leave_plan_code": "annual", "days": "12.5", "effective_date": "2026-01-01"}},
                    {"row_no": 3, "values": {"work_email": "asha@company.in", "leave_plan_code": "SICK", "days": "4", "effective_date": "01/01/2026"}},
                ]
            },
        )
    ).json()
    assert [r["action"] for r in checked["rows"]] == ["create", "create"]

    run_res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert run_res.status_code == 200 and run_res.json()["created"] == 2
    assert float(await get_leave_balance(db_session, TEST_ORG_ID, w.id, annual.id)) == 12.5
    assert float(await get_leave_balance(db_session, TEST_ORG_ID, w.id, sick.id)) == 4.0

    ledger = list((await db_session.execute(select(LeaveAccrualLedger))).scalars())
    assert len(ledger) == 2 and all(e.transaction_type == "opening_balance" for e in ledger)
    assert notified == []

    # Unknown worker / unknown plan / duplicate row in file caught cleanly.
    bad = (await async_client.post(IMPORTS, json={"kind": "leave_balances", "file_name": "bad.csv", "total_rows": 3})).json()
    bad_chk = (
        await async_client.post(
            f"{IMPORTS}/{bad['id']}/rows",
            json={
                "rows": [
                    {"row_no": 2, "values": {"worker_code": "NOPE", "leave_plan_code": "ANNUAL", "days": "1", "effective_date": "2026-01-01"}},
                    {"row_no": 3, "values": {"worker_code": "EMP-001", "leave_plan_code": "UNKNOWN", "days": "1", "effective_date": "2026-01-01"}},
                    {"row_no": 4, "values": {"worker_code": "EMP-001", "leave_plan_code": "ANNUAL", "days": "15", "effective_date": "2026-01-01"}},
                ]
            },
        )
    ).json()
    assert [r["action"] for r in bad_chk["rows"]] == ["error", "error", "skip"]

    # Re-import with update_existing=True adjusts immutable ledger balance cleanly to 15.0.
    upd = (
        await async_client.post(
            IMPORTS, json={"kind": "leave_balances", "file_name": "upd.csv", "total_rows": 1, "update_existing": True}
        )
    ).json()
    upd_chk = (
        await async_client.post(
            f"{IMPORTS}/{upd['id']}/rows",
            json={"rows": [{"row_no": 2, "values": {"worker_code": "EMP-001", "leave_plan_code": "ANNUAL", "days": "15", "effective_date": "2026-01-01"}}]},
        )
    ).json()
    assert upd_chk["rows"][0]["action"] == "update"
    assert (await async_client.post(f"{IMPORTS}/{upd['id']}/run", json={})).json()["updated"] == 1
    assert float(await get_leave_balance(db_session, TEST_ORG_ID, w.id, annual.id)) == 15.0

    # Failure rollback keeps balance untouched.
    fail = (await async_client.post(IMPORTS, json={"kind": "leave_balances", "file_name": "f.csv", "total_rows": 1, "update_existing": True})).json()
    await async_client.post(
        f"{IMPORTS}/{fail['id']}/rows",
        json={"rows": [{"row_no": 2, "values": {"worker_code": "EMP-001", "leave_plan_code": "SICK", "days": "9", "effective_date": "2026-01-01"}}]},
    )
    real_write = worker_import._write_rows

    async def fail_write(s, ident, actor, j):
        await real_write(s, ident, actor, j)
        raise OperationalError("INSERT", {}, Exception("lost"))

    monkeypatch.setattr(worker_import, "_write_rows", fail_write)
    assert (await async_client.post(f"{IMPORTS}/{fail['id']}/run", json={})).status_code == 500
    assert float(await get_leave_balance(db_session, TEST_ORG_ID, w.id, sick.id)) == 4.0

    # Permission guard.
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=uuid.uuid4(), organization_id=TEST_ORG_ID, user_type="employee", name="HR",
        permissions=frozenset({permissions.EMPLOYEE_MANAGE}),
    )
    assert (await async_client.get(f"{IMPORTS}/format", params={"kind": "leave_balances"})).status_code == 403
