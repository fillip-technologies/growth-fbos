"""
Salary structures CSV import (I8): check-first, writes SalaryStructure with is_current handling,
re-import skip/update by (worker, effective_from), rollback safety, and zero notifications.
"""
from datetime import date
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from dependencies import get_actor
from main import app
from models.payroll import SalaryStructure
from models.worker import Worker
import permissions
from services import notification_client, worker_import
from services.identity_client import Actor
from services.worker_import import SALARY_FORMAT, check_salary_values
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

IMPORTS = "/v1/worker-imports"


async def _seed_worker(db_session):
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
        date_of_joining=date(2023, 1, 1),
    )
    db_session.add(w)
    await db_session.commit()
    return w


async def test_salary_format_template_and_field_validation():
    header, *rows = SALARY_FORMAT.template_csv.strip().splitlines()
    keys = header.split(",")
    assert set(keys) <= {c.key for c in SALARY_FORMAT.columns}
    for line in rows:
        checked = check_salary_values(dict(zip(keys, line.split(","))))
        assert checked.errors == []
        assert (checked.data["gross_monthly"], checked.data["annual_ctc"]) == ("70000.00", "840000.00")

    assert "basic_salary" in {p.column for p in check_salary_values({"worker_code": "EMP-1", "effective_from": "2026-01-01"}).errors}
    assert "basic_salary" in {p.column for p in check_salary_values({"worker_code": "EMP-1", "basic_salary": "-10", "effective_from": "2026-01-01"}).errors}
    assert "currency" in {p.column for p in check_salary_values({"worker_code": "EMP-1", "basic_salary": "100", "currency": "RUPEE", "effective_from": "2026-01-01"}).errors}
    assert "effective_from" in {p.column for p in check_salary_values({"worker_code": "EMP-1", "basic_salary": "100"}).errors}


async def test_salary_import_is_current_reimport_and_rollback(async_client, db_session, monkeypatch):
    w = await _seed_worker(db_session)
    notified: list = []
    monkeypatch.setattr(notification_client.notification_client, "notify", lambda *a, **kw: notified.append(a))

    # Historical + current structure imported together; latest effective_from keeps is_current=True.
    job = (
        await async_client.post(IMPORTS, json={"kind": "salary_structures", "file_name": "sal.csv", "total_rows": 2})
    ).json()
    checked = (
        await async_client.post(
            f"{IMPORTS}/{job['id']}/rows",
            json={
                "rows": [
                    {"row_no": 2, "values": {"worker_code": "EMP-001", "basic_salary": "50000", "hra": "20000", "effective_from": "2026-04-01", "is_current": "yes"}},
                    {"row_no": 3, "values": {"work_email": "asha@company.in", "basic_salary": "35000", "hra": "15000", "effective_from": "01/04/2025", "is_current": "yes"}},
                ]
            },
        )
    ).json()
    assert [r["action"] for r in checked["rows"]] == ["create", "create"]
    assert (await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})).json()["created"] == 2

    structs = list((await db_session.execute(select(SalaryStructure).where(SalaryStructure.worker_id == w.id).order_by(SalaryStructure.effective_from))).scalars())
    assert [(s.effective_from, float(s.gross_monthly), s.is_current) for s in structs] == [
        (date(2025, 4, 1), 50000.0, False),
        (date(2026, 4, 1), 70000.0, True),
    ]
    assert notified == []

    # Re-import skips by default, updates when update_existing=True.
    upd = (
        await async_client.post(IMPORTS, json={"kind": "salary_structures", "file_name": "upd.csv", "total_rows": 1, "update_existing": True})
    ).json()
    upd_chk = (
        await async_client.post(
            f"{IMPORTS}/{upd['id']}/rows",
            json={"rows": [{"row_no": 2, "values": {"worker_code": "EMP-001", "basic_salary": "55000", "hra": "20000", "effective_from": "2026-04-01", "is_current": "yes"}}]},
        )
    ).json()
    assert upd_chk["rows"][0]["action"] == "update"
    assert (await async_client.post(f"{IMPORTS}/{upd['id']}/run", json={})).json()["updated"] == 1
    await db_session.refresh(structs[1])
    assert float(structs[1].gross_monthly) == 75000.0

    # Rollback on DB failure writes nothing.
    fail = (await async_client.post(IMPORTS, json={"kind": "salary_structures", "file_name": "f.csv", "total_rows": 1})).json()
    await async_client.post(
        f"{IMPORTS}/{fail['id']}/rows",
        json={"rows": [{"row_no": 2, "values": {"worker_code": "EMP-001", "basic_salary": "90000", "effective_from": "2026-10-01"}}]},
    )
    real_write = worker_import._write_rows

    async def fail_write(s, ident, actor, j):
        await real_write(s, ident, actor, j)
        raise OperationalError("INSERT", {}, Exception("lost"))

    monkeypatch.setattr(worker_import, "_write_rows", fail_write)
    assert (await async_client.post(f"{IMPORTS}/{fail['id']}/run", json={})).status_code == 500
    count = len(list((await db_session.execute(select(SalaryStructure))).scalars()))
    assert count == 2

    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=uuid.uuid4(), organization_id=TEST_ORG_ID, user_type="employee", name="HR",
        permissions=frozenset({permissions.COMPENSATION_MANAGE}),
    )
    assert (await async_client.get(f"{IMPORTS}/format", params={"kind": "salary_structures"})).status_code == 403
