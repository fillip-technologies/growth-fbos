"""
Check-first CSV import for organization units (branches, departments, teams — I2):
every row is checked in batches before anything is written in one transaction.
"""
import uuid

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from models.audit import SecurityAuditLog
from models.org_unit import OrgUnit
from services import email_service, org_unit_import
from services.org_unit_import import FORMAT, check_values, column_key
from tests.conftest import TEST_ORG_ID
from tests.test_user_access import act_as, make_user

pytestmark = pytest.mark.asyncio

IMPORTS = "/api/identity/v1/org-unit-imports"


def problems(checked, kind: str = "errors") -> dict:
    return {p.column: p.message for p in getattr(checked, kind)}


async def start(client: httpx.AsyncClient, total_rows: int, **options) -> dict:
    res = await client.post(IMPORTS, json={"file_name": "departments.csv", "total_rows": total_rows, **options})
    assert res.status_code == 201, res.text
    return res.json()


async def check(client: httpx.AsyncClient, import_id: str, rows: list[dict], first_row: int = 2) -> dict:
    body = {"rows": [{"row_no": first_row + i, "values": values} for i, values in enumerate(rows)]}
    res = await client.post(f"{IMPORTS}/{import_id}/rows", json=body)
    assert res.status_code == 200, res.text
    return res.json()


async def org_units(db_session: AsyncSession) -> list[OrgUnit]:
    return list(
        (await db_session.execute(select(OrgUnit).where(OrgUnit.organization_id == TEST_ORG_ID).order_by(OrgUnit.code))).scalars()
    )


async def test_format_and_row_validation_rules():
    assert {column_key(h) for h in ("Parent Code", "head-email", " CODE ")} == {"parent_code", "head_email", "code"}
    header, *rows = FORMAT.template_csv.strip().splitlines()
    keys = header.split(",")
    assert set(keys) <= {c.key for c in FORMAT.columns}
    for line in rows:
        values = dict(zip(keys, line.split(",")))
        assert check_values(values).errors == [], line

    assert problems(check_values({"name": "Sales"})) == {"code": "A code is needed."}
    assert "name" in problems(check_values({"code": "SALES"}))
    assert "code" in problems(check_values({"code": "BAD CODE!", "name": "Bad"}))
    assert "head_email" in problems(check_values({"code": "HO", "name": "Head", "head_email": "not-email"}))
    assert "unit_type" in problems(check_values({"code": "HO", "name": "Head", "unit_type": "division"}))
    assert "parent_code" in problems(check_values({"code": "HO", "name": "Head", "unit_type": "branch", "parent_code": "X"}))
    assert "parent_code" in problems(check_values({"code": "TEAM-1", "name": "Team", "unit_type": "team"}))
    assert "parent_code" in problems(check_values({"code": "DEP", "name": "Self", "parent_code": "dep"}))


async def test_check_first_then_import_tree_regardless_of_row_order(async_client, db_session, monkeypatch):
    sent_mails: list[tuple] = []
    async def fake_send(*a, **kw):
        sent_mails.append(a)
        return False
    monkeypatch.setattr(email_service.email_service, "send", fake_send)

    head = await make_user(db_session, "Ananya@Company.in")
    # Put child rows before branch row within the same batch — topological sort handles it cleanly.
    rows = [
        {"code": "ENT", "name": "Enterprise Sales", "parent_code": "SALES", "unit_type": "team"},
        {"code": "SALES", "name": "Sales Department", "parent_code": "HO", "head_email": "ananya@company.in"},
        {"code": "HO", "name": "Head Office", "head_email": "missing@company.in"},
    ]

    job = await start(async_client, 3)
    checked = await check(async_client, job["id"], rows)
    assert [r["action"] for r in checked["rows"]] == ["create", "create", "create"]
    assert "head_email" in {w["column"] for w in checked["rows"][2]["warnings"]}
    assert await org_units(db_session) == []  # checking writes nothing

    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 200, res.text
    assert (res.json()["status"], res.json()["created"], res.json()["skipped"]) == ("imported", 3, 0)

    by_code = {u.code: u for u in await org_units(db_session)}
    assert set(by_code) == {"ENT", "HO", "SALES"}
    assert by_code["HO"].unit_type == "branch" and by_code["HO"].parent_id is None and by_code["HO"].head_user_id is None
    assert by_code["SALES"].unit_type == "department" and by_code["SALES"].parent_id == by_code["HO"].id
    assert by_code["SALES"].head_user_id == head.id
    assert by_code["ENT"].unit_type == "team" and by_code["ENT"].parent_id == by_code["SALES"].id
    assert by_code["ENT"].path == f"/{by_code['HO'].id}/{by_code['SALES'].id}/{by_code['ENT'].id}/"
    assert sent_mails == []  # zero notifications/emails sent during import

    audits = list(
        (await db_session.execute(select(SecurityAuditLog).where(SecurityAuditLog.event_type == "identity.org_unit.imported"))).scalars()
    )
    assert len(audits) == 3


async def test_hierarchy_cycles_wrong_parents_and_duplicates_are_errors(async_client):
    job = await start(async_client, 6)
    res = await check(
        async_client,
        job["id"],
        [
            {"code": "HO", "name": "Head Office"},
            {"code": "TM", "name": "Team Under Branch", "parent_code": "HO", "unit_type": "team"},
            {"code": "ho", "name": "Duplicate Code"},
            {"code": "MISS", "name": "Missing Parent", "parent_code": "NOPE"},
            {"code": "CYC-A", "name": "Cycle A", "parent_code": "CYC-B"},
            {"code": "CYC-B", "name": "Cycle B", "parent_code": "CYC-A"},
        ],
    )
    assert [r["action"] for r in res["rows"]] == ["create", "error", "error", "error", "error", "error"]
    assert res["org_unit_import"]["error_rows"] == 5

    run_res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert run_res.status_code == 409 and run_res.json()["code"] == "ORG_UNIT_IMPORT_HAS_ERRORS"


async def test_reimport_skips_or_updates_and_respects_skip_errors_and_rollback(async_client, db_session, monkeypatch):
    head2 = await make_user(db_session, "newhead@company.in")
    job1 = await start(async_client, 1)
    await check(async_client, job1["id"], [{"code": "HO", "name": "Head Office"}])
    assert (await async_client.post(f"{IMPORTS}/{job1['id']}/run", json={})).status_code == 200

    # Incomplete check refused.
    incomplete = await start(async_client, 2)
    await check(async_client, incomplete["id"], [{"code": "BR2", "name": "Branch Two"}])
    not_ready = await async_client.post(f"{IMPORTS}/{incomplete['id']}/run", json={})
    assert not_ready.status_code == 409 and not_ready.json()["code"] == "ORG_UNIT_IMPORT_NOT_CHECKED"

    # Skip existing by default.
    skip_job = await start(async_client, 1)
    checked_skip = await check(async_client, skip_job["id"], [{"code": "ho", "name": "Renamed"}])
    assert checked_skip["rows"][0]["action"] == "skip"
    res_skip = await async_client.post(f"{IMPORTS}/{skip_job['id']}/run", json={})
    assert (res_skip.json()["created"], res_skip.json()["skipped"]) == (0, 1)

    # Update existing when requested.
    upd_job = await start(async_client, 2, update_existing=True)
    await check(
        async_client,
        upd_job["id"],
        [
            {"code": "ho", "name": "Head Office Updated", "head_email": "newhead@company.in"},
            {"code": "BAD!", "name": "Broken"},
        ],
    )
    res_upd = await async_client.post(f"{IMPORTS}/{upd_job['id']}/run", json={"skip_errors": True})
    assert (res_upd.json()["updated"], res_upd.json()["skipped"]) == (1, 1)
    [ho] = await org_units(db_session)
    await db_session.refresh(ho)
    assert ho.name == "Head Office Updated" and ho.head_user_id == head2.id

    # Failure during write rolls back cleanly.
    fail_job = await start(async_client, 1)
    await check(async_client, fail_job["id"], [{"code": "BR3", "name": "Branch Three"}])
    real_write = org_unit_import._write_rows

    async def write_then_fail(session, actor, job_obj):
        await real_write(session, actor, job_obj)
        raise OperationalError("INSERT", {}, Exception("disk full"))

    monkeypatch.setattr(org_unit_import, "_write_rows", write_then_fail)
    res_fail = await async_client.post(f"{IMPORTS}/{fail_job['id']}/run", json={})
    assert res_fail.status_code == 500 and res_fail.json()["code"] == "ORG_UNIT_IMPORT_FAILED"
    assert [u.code for u in await org_units(db_session)] == ["HO"]


async def test_only_users_with_import_permission_can_import(async_client, db_session):
    regular = await make_user(
        db_session,
        "regular@example.com",
        grants=[
            ("identity.org_unit.read", None, False),
            ("identity.org_unit.create", None, False),
            ("identity.org_unit.update", None, False),
        ],
    )
    act_as(regular.id)
    assert (await async_client.get(f"{IMPORTS}/format")).status_code == 403
    assert (await async_client.post(IMPORTS, json={"file_name": "a.csv", "total_rows": 1})).status_code == 403

    importer = await make_user(
        db_session,
        "importer@example.com",
        grants=[("identity.org_unit.import", None, False)],
    )
    act_as(importer.id)
    res = await async_client.get(f"{IMPORTS}/format")
    assert res.status_code == 200 and "code" in {c["key"] for c in res.json()["columns"]}


async def test_ten_thousand_org_units_in_batches_of_500_with_zero_emails(
    async_client, db_session, monkeypatch
):
    sent_mails: list = []

    async def fake_send(*a, **kw):
        sent_mails.append(a)
        return False

    monkeypatch.setattr(email_service.email_service, "send", fake_send)

    # Batch > 500 must be rejected before checking or storing rows.
    job = await start(async_client, 10_000)
    oversized = await async_client.post(
        f"{IMPORTS}/{job['id']}/rows",
        json={"rows": [{"row_no": 2 + i, "values": {"code": f"OU-{i:05d}", "name": f"Unit {i}"}} for i in range(501)]},
    )
    assert oversized.status_code in (400, 422)

    # Check 10,000 rows in 20 batches of 500: batch 1 creates 500 roots, batches 2..20 nest underneath.
    for batch_idx in range(20):
        offset = batch_idx * 500
        rows = []
        for i in range(500):
            idx = offset + i
            if batch_idx == 0:
                rows.append({"code": f"OU-{idx:05d}", "name": f"Branch {idx}", "unit_type": "branch"})
            else:
                parent_idx = idx % 500
                rows.append({
                    "code": f"OU-{idx:05d}",
                    "name": f"Dept {idx}",
                    "parent_code": f"OU-{parent_idx:05d}",
                    "unit_type": "department",
                })
        checked = await check(async_client, job["id"], rows, first_row=2 + offset)
        assert checked["org_unit_import"]["error_rows"] == 0

    assert (await db_session.execute(select(func.count(OrgUnit.id)).where(OrgUnit.organization_id == TEST_ORG_ID))).scalar_one() == 0

    page = await async_client.get(f"{IMPORTS}/{job['id']}/rows", params={"limit": 100, "after_row": 9901})
    assert page.status_code == 200 and len(page.json()["data"]) == 100

    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 200, res.text
    assert (res.json()["status"], res.json()["created"], res.json()["skipped"]) == ("imported", 10_000, 0)
    assert (
        await db_session.execute(select(func.count(OrgUnit.id)).where(OrgUnit.organization_id == TEST_ORG_ID))
    ).scalar_one() == 10_000
    assert sent_mails == []
