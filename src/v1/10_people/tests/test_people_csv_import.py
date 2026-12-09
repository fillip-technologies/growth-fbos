"""
People CSV import (I6): check-first, records only by default, create_login=yes creates Identity
user without an invite, exited staff never get a login (Q2), manager resolved in a second pass,
writes timeline event, and sends zero notifications.
"""
from datetime import date
import uuid

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from dependencies import get_actor
from main import app
from models.worker import Worker, WorkerTimelineEvent
import permissions
from services import notification_client, worker_import
from services.identity_client import Actor
from services.worker_import import PEOPLE_FORMAT, check_people_values, column_key, parse_date
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

IMPORTS = "/v1/worker-imports"
TODAY = date(2026, 12, 9)


def problems(checked, kind: str = "errors") -> dict:
    return {p.column: p.message for p in getattr(checked, kind)}


async def start(client: httpx.AsyncClient, total_rows: int, **options) -> dict:
    res = await client.post(
        IMPORTS,
        json={"kind": "people", "file_name": "employees.csv", "total_rows": total_rows, **options},
    )
    assert res.status_code == 201, res.text
    return res.json()


async def check(client: httpx.AsyncClient, import_id: str, rows: list[dict], first_row: int = 2) -> dict:
    body = {"rows": [{"row_no": first_row + i, "values": values} for i, values in enumerate(rows)]}
    res = await client.post(f"{IMPORTS}/{import_id}/rows", json=body)
    assert res.status_code == 200, res.text
    return res.json()


async def test_format_template_and_row_validation():
    assert {column_key(h) for h in ("Work Email", "date-of-joining", " CREATE_LOGIN ")} == {
        "work_email",
        "date_of_joining",
        "create_login",
    }
    assert parse_date("2024-06-15") == date(2024, 6, 15)
    assert parse_date("15/06/2024") == date(2024, 6, 15)

    header, *rows = PEOPLE_FORMAT.template_csv.strip().splitlines()
    keys = header.split(",")
    assert set(keys) <= {c.key for c in PEOPLE_FORMAT.columns}
    for line in rows:
        assert check_people_values(dict(zip(keys, line.split(","))), TODAY).errors == [], line

    assert "first_name" in problems(check_people_values({"work_email": "a@b.in", "designation": "Dev", "date_of_joining": "2024-01-01"}, TODAY))
    assert "work_email" in problems(check_people_values({"first_name": "A", "designation": "Dev", "date_of_joining": "2024-01-01"}, TODAY))
    assert "work_email" in problems(check_people_values({"first_name": "A", "work_email": "not-email", "designation": "Dev", "date_of_joining": "2024-01-01"}, TODAY))
    assert "date_of_joining" in problems(check_people_values({"first_name": "A", "work_email": "a@b.in", "designation": "Dev", "date_of_joining": "2027-01-01"}, TODAY))
    assert "status" in problems(check_people_values({"first_name": "A", "work_email": "a@b.in", "designation": "Dev", "date_of_joining": "2024-01-01", "status": "retired"}, TODAY))
    assert "manager_code" in problems(check_people_values({"worker_code": "EMP-1", "first_name": "A", "work_email": "a@b.in", "designation": "Dev", "date_of_joining": "2024-01-01", "manager_code": "emp-1"}, TODAY))

    # Exited staff + create_login=yes warns and disables login creation (Q2).
    exited = check_people_values(
        {"first_name": "Ex", "work_email": "ex@b.in", "designation": "Dev", "date_of_joining": "2020-01-01", "status": "exited", "create_login": "yes"},
        TODAY,
    )
    assert exited.errors == [] and exited.data["create_login"] is False
    assert "create_login" in problems(exited, "warnings")


async def test_people_import_creates_records_resolves_manager_second_pass_and_respects_q2(
    async_client, db_session, identity, monkeypatch
):
    notified: list = []
    monkeypatch.setattr(notification_client.notification_client, "notify", lambda *a, **kw: notified.append(a))
    sales_id = identity.add_unit("SALES", "Sales Dept")

    # Subordinate listed BEFORE her manager in CSV: manager resolved cleanly in pass 2.
    rows = [
        {
            "external_ref": "P-2",
            "worker_code": "EMP-200",
            "first_name": "Vikram",
            "last_name": "Sen",
            "work_email": "vikram@company.in",
            "phone": "9811122233",
            "unit_code": "sales",
            "designation": "Account Executive",
            "manager_code": "EMP-100",
            "date_of_joining": "15/06/2024",
            "create_login": "yes",
        },
        {
            "external_ref": "P-1",
            "worker_code": "EMP-100",
            "first_name": "Asha",
            "last_name": "Rao",
            "work_email": "asha@company.in",
            "unit_code": "SALES",
            "designation": "Head of Sales",
            "date_of_joining": "2022-01-10",
            "create_login": "yes",
        },
        {
            "external_ref": "P-3",
            "first_name": "Karan",
            "last_name": "Mehta",
            "work_email": "karan@company.in",
            "designation": "Former Analyst",
            "status": "exited",
            "date_of_joining": "2021-01-05",
            "resignation_date": "2024-03-01",
            "last_working_date": "2024-03-31",
            "create_login": "yes",
        },
        {
            "external_ref": "P-4",
            "first_name": "Neha",
            "work_email": "neha@company.in",
            "designation": "Contractor",
            "employment_type": "contractor",
            "date_of_joining": "2025-02-01",
        },
    ]

    job = await start(async_client, 4)
    checked = await check(async_client, job["id"], rows)
    assert [r["action"] for r in checked["rows"]] == ["create", "create", "create", "create"]
    assert (await db_session.execute(select(func.count(Worker.id)))).scalar_one() == 0

    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 200, res.text
    assert (res.json()["status"], res.json()["created"], res.json()["skipped"]) == ("imported", 4, 0)

    workers = {w.external_ref: w for w in (await db_session.execute(select(Worker))).scalars()}
    asha, vikram, karan, neha = workers["P-1"], workers["P-2"], workers["P-3"], workers["P-4"]
    assert vikram.manager_id == asha.id
    assert vikram.unit_id == sales_id and vikram.phone == "+919811122233"
    assert asha.user_id is not None and vikram.user_id is not None
    # Exited staff never get a login (Q2), and default create_login=no creates no login either.
    assert karan.user_id is None and neha.user_id is None
    assert {u["email"] for u in identity.provisioned_users} == {"asha@company.in", "vikram@company.in"}
    assert all(u["invited"] is False for u in identity.provisioned_users)
    # Manager's Identity user_id was propagated even though subordinate was listed first in the CSV!
    vikram_login = next(u for u in identity.provisioned_users if u["email"] == "vikram@company.in")
    assert vikram_login["manager_user_id"] == asha.user_id
    assert neha.worker_code.startswith("EMP-")

    events = list((await db_session.execute(select(WorkerTimelineEvent).where(WorkerTimelineEvent.event_category == "imported"))).scalars())
    assert len(events) == 4
    assert notified == []


async def test_errors_duplicate_identity_email_reimport_and_rollback(async_client, db_session, identity, monkeypatch):
    identity.taken_emails.add("taken@company.in")
    identity.add_unit("OLD", "Old", status="inactive")

    bad = await start(async_client, 5)
    checked = await check(
        async_client,
        bad["id"],
        [
            {"external_ref": "W-1", "worker_code": "E-1", "first_name": "Good", "work_email": "good@company.in", "designation": "Dev", "date_of_joining": "2024-01-01"},
            {"external_ref": "W-2", "first_name": "Taken", "work_email": "taken@company.in", "designation": "Dev", "date_of_joining": "2024-01-01", "create_login": "yes"},
            {"external_ref": "W-3", "first_name": "NoUnit", "work_email": "u@company.in", "unit_code": "OLD", "designation": "Dev", "date_of_joining": "2024-01-01"},
            {"external_ref": "W-4", "first_name": "NoMgr", "work_email": "m@company.in", "manager_code": "MISSING", "designation": "Dev", "date_of_joining": "2024-01-01"},
            {"external_ref": "W-5", "worker_code": "CYC-A", "first_name": "Cycle", "work_email": "c@company.in", "manager_code": "CYC-A", "designation": "Dev", "date_of_joining": "2024-01-01"},
        ],
    )
    assert [r["action"] for r in checked["rows"]] == ["create", "error", "error", "error", "error"]
    assert (await async_client.post(f"{IMPORTS}/{bad['id']}/run", json={})).json()["code"] == "WORKER_IMPORT_HAS_ERRORS"

    res_skip = await async_client.post(f"{IMPORTS}/{bad['id']}/run", json={"skip_errors": True})
    assert res_skip.status_code == 200 and (res_skip.json()["created"], res_skip.json()["skipped"]) == (1, 4)

    # Re-import skips by default, updates with update_existing=True.
    re_skip = await start(async_client, 1)
    assert (await check(async_client, re_skip["id"], [{"external_ref": "W-1", "first_name": "X", "work_email": "good@company.in", "designation": "Lead", "date_of_joining": "2024-01-01"}]))["rows"][0]["action"] == "skip"
    assert (await async_client.post(f"{IMPORTS}/{re_skip['id']}/run", json={})).json()["skipped"] == 1

    re_upd = await start(async_client, 1, update_existing=True)
    assert (await check(async_client, re_upd["id"], [{"external_ref": "W-1", "worker_code": "E-1", "first_name": "Updated", "work_email": "good@company.in", "designation": "Principal", "date_of_joining": "2024-01-01"}]))["rows"][0]["action"] == "update"
    assert (await async_client.post(f"{IMPORTS}/{re_upd['id']}/run", json={})).json()["updated"] == 1
    [good] = (await db_session.execute(select(Worker).where(Worker.external_ref == "W-1"))).scalars()
    assert (good.first_name, good.designation) == ("Updated", "Principal")

    # Failure during write rolls back cleanly.
    fail_job = await start(async_client, 1)
    await check(async_client, fail_job["id"], [{"external_ref": "W-FAIL", "first_name": "Fail", "work_email": "fail@company.in", "designation": "Dev", "date_of_joining": "2024-01-01"}])
    real_write = worker_import._write_rows

    async def fail_write(session, ident, actor, job_obj):
        await real_write(session, ident, actor, job_obj)
        raise OperationalError("INSERT", {}, Exception("connection dropped"))

    monkeypatch.setattr(worker_import, "_write_rows", fail_write)
    res_fail = await async_client.post(f"{IMPORTS}/{fail_job['id']}/run", json={})
    assert res_fail.status_code == 500 and res_fail.json()["code"] == "WORKER_IMPORT_FAILED"
    assert (await db_session.execute(select(func.count(Worker.id)))).scalar_one() == 1


async def test_only_users_with_worker_import_permission_can_import(async_client):
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="HR",
        permissions=frozenset({permissions.EMPLOYEE_READ, permissions.EMPLOYEE_MANAGE}),
    )
    assert (await async_client.get(f"{IMPORTS}/format")).status_code == 403
    assert (await async_client.post(IMPORTS, json={"file_name": "e.csv", "total_rows": 1})).status_code == 403

    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Importer",
        permissions=frozenset({permissions.WORKER_IMPORT}),
    )
    res = await async_client.get(f"{IMPORTS}/format")
    assert res.status_code == 200 and "work_email" in {c["key"] for c in res.json()["columns"]}


async def test_a_run_that_fails_after_logins_were_made_can_be_run_again(async_client, db_session, identity):
    """
    Logins are made in Identity during the run, outside People's transaction. When the run fails
    part-way (here the user quota runs out), People keeps nothing, and a new import of the same file
    takes over the logins already made instead of refusing their emails.
    """
    rows = [
        {"external_ref": f"Q-{n}", "worker_code": f"Q-{n}", "first_name": f"Quota{n}", "work_email": f"q{n}@company.in", "designation": "Dev", "date_of_joining": "2024-01-01", "create_login": "yes"}
        for n in (1, 2)
    ]
    identity.provision_limit = 1

    first = await start(async_client, 2)
    await check(async_client, first["id"], rows)
    failed = await async_client.post(f"{IMPORTS}/{first['id']}/run", json={})
    assert failed.status_code == 500 and failed.json()["code"] == "WORKER_IMPORT_FAILED"
    assert (await db_session.execute(select(func.count(Worker.id)))).scalar_one() == 0
    [made] = identity.provisioned_users  # the first login exists in Identity, with no employee behind it

    identity.provision_limit = None
    second = await start(async_client, 2)
    checked = await check(async_client, second["id"], rows)
    assert [r["action"] for r in checked["rows"]] == ["create", "create"]
    res = await async_client.post(f"{IMPORTS}/{second['id']}/run", json={})
    assert res.status_code == 200 and res.json()["created"] == 2, res.text

    workers = {w.worker_code: w for w in (await db_session.execute(select(Worker))).scalars()}
    assert workers["Q-1"].user_id == made["user_id"]
    assert len(identity.provisioned_users) == 2
