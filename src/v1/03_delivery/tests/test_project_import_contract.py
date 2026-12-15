"""The projects CSV import's contract_no column: each imported project can be linked to its
customer's contract once, with the same rules as PUT /work-units/{id}/contract (B1)."""
import uuid

import pytest
from sqlalchemy import select

from models.work_unit import WorkUnit
from models.work_unit_tracking import StatusHistory
from tests.conftest import TEST_ORG_ID
from tests.test_project_import import IMPORTS, check, start

pytestmark = pytest.mark.asyncio


def errors_of(row: dict) -> dict:
    return {p["column"]: p["message"] for p in row["errors"]}


async def test_a_new_project_is_linked_to_its_contract_and_sale(async_client, db_session, fake_revenue):
    acme = fake_revenue.add_customer("ACME")
    deal = uuid.uuid4()
    contract = fake_revenue.add_contract(acme.id, status="pending_signature", contract_no="CT-2026-0007", opportunity_id=deal)

    job = await start(async_client, 1)
    checked = await check(async_client, job["id"], [
        {"external_ref": "P-1", "name": "Acme site", "customer_code": "ACME", "contract_no": "ct-2026-0007"},
    ])
    assert checked["rows"][0]["action"] == "create", checked["rows"][0]
    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 200 and res.json()["created"] == 1, res.text

    unit = (await db_session.execute(select(WorkUnit).where(WorkUnit.external_ref == "P-1"))).scalar_one()
    assert (unit.contract_id, unit.deal_id) == (contract.id, deal)
    note = (await db_session.execute(select(StatusHistory.reason).where(StatusHistory.work_unit_id == unit.id))).scalar_one()
    assert "Linked to contract CT-2026-0007." in note


async def test_each_contract_rule_is_a_row_error(async_client, db_session, fake_revenue):
    acme = fake_revenue.add_customer("ACME")
    beta = fake_revenue.add_customer("BETA", "Beta Ltd")
    fake_revenue.add_contract(acme.id, contract_no="CT-OK")
    fake_revenue.add_contract(beta.id, contract_no="CT-BETA")
    fake_revenue.add_contract(acme.id, status="completed", contract_no="CT-DONE")
    taken = fake_revenue.add_contract(acme.id, contract_no="CT-TAKEN")
    db_session.add(WorkUnit(
        organization_id=TEST_ORG_ID, code="OLD-1", name="Old", work_unit_type_id=(await _project_type(db_session)),
        client_id=acme.id, contract_id=taken.id, status="active", priority="medium", currency="INR", version=1,
    ))
    await db_session.commit()

    job = await start(async_client, 6)
    rows = (await check(async_client, job["id"], [
        {"external_ref": "A", "name": "A", "customer_code": "ACME", "contract_no": "CT-NOPE"},
        {"external_ref": "B", "name": "B", "customer_code": "ACME", "contract_no": "CT-BETA"},
        {"external_ref": "C", "name": "C", "customer_code": "ACME", "contract_no": "CT-DONE"},
        {"external_ref": "D", "name": "D", "customer_code": "ACME", "contract_no": "CT-TAKEN"},
        {"external_ref": "E", "name": "E", "customer_code": "ACME", "contract_no": "CT-OK"},
        {"external_ref": "F", "name": "F", "customer_code": "ACME", "contract_no": "CT-OK"},
    ]))["rows"]
    messages = [errors_of(r).get("contract_no") for r in rows]
    assert messages == [
        "No contract has number 'CT-NOPE'.",
        "Contract CT-BETA is another customer's.",
        "Contract CT-DONE is completed: only a contract waiting for signature or active can be linked.",
        "Contract CT-TAKEN already has a project (OLD-1).",
        None,
        "Row 6 already links contract CT-OK.",
    ]


async def test_a_contract_needs_the_customer(async_client, fake_revenue):
    acme = fake_revenue.add_customer("ACME")
    fake_revenue.add_contract(acme.id, contract_no="CT-1")
    job = await start(async_client, 1)
    row = (await check(async_client, job["id"], [
        {"external_ref": "I", "name": "Internal", "type_code": "internal", "contract_no": "CT-1"},
    ]))["rows"][0]
    assert errors_of(row)["contract_no"] == "A project linked to a contract needs the contract's customer in customer_code."


async def test_reimporting_links_an_earlier_project_and_its_workstreams_once(async_client, db_session, fake_revenue):
    acme = fake_revenue.add_customer("ACME")
    first = await start(async_client, 1)
    await check(async_client, first["id"], [{"external_ref": "P-9", "name": "Acme app", "customer_code": "ACME"}])
    assert (await async_client.post(f"{IMPORTS}/{first['id']}/run", json={})).status_code == 200
    project = (await db_session.execute(select(WorkUnit).where(WorkUnit.external_ref == "P-9"))).scalar_one()
    stream = WorkUnit(
        organization_id=TEST_ORG_ID, code="P-9-WS", name="Design", work_unit_type_id=project.work_unit_type_id,
        client_id=acme.id, parent_work_unit_id=project.id, status="active", priority="medium", currency="INR", version=1,
    )
    db_session.add(stream)
    await db_session.commit()

    deal = uuid.uuid4()
    contract = fake_revenue.add_contract(acme.id, contract_no="CT-9", deal_id=deal)
    other = fake_revenue.add_contract(acme.id, contract_no="CT-10")
    again = await start(async_client, 1, update_existing=True)
    row = (await check(async_client, again["id"], [
        {"external_ref": "P-9", "name": "Acme app", "customer_code": "ACME", "contract_no": "CT-9"},
    ]))["rows"][0]
    assert row["action"] == "update" and row["errors"] == [], row
    assert (await async_client.post(f"{IMPORTS}/{again['id']}/run", json={})).status_code == 200
    db_session.expire_all()
    for unit in (await db_session.execute(select(WorkUnit).where(WorkUnit.client_id == acme.id))).scalars():
        assert (unit.contract_id, unit.deal_id) == (contract.id, deal), unit.code

    # Linked once: another contract for the same project is refused, the same one is fine.
    third = await start(async_client, 1, update_existing=True)
    rows = (await check(async_client, third["id"], [
        {"external_ref": "P-9", "name": "Acme app", "customer_code": "ACME", "contract_no": "CT-10"},
    ]))["rows"]
    assert errors_of(rows[0])["contract_no"] == f"{project.code} is already linked to another contract; it keeps that one."
    assert other.id != contract.id
    fourth = await start(async_client, 1, update_existing=True)
    same = await check(async_client, fourth["id"], [
        {"external_ref": "P-9", "name": "Acme app", "customer_code": "ACME", "contract_no": "CT-9"},
    ])
    assert same["rows"][0]["errors"] == []


async def _project_type(db_session):
    from models.work_unit_template import WorkUnitType

    wt = (await db_session.execute(select(WorkUnitType).where(WorkUnitType.code == "project"))).scalars().first()
    return wt.id
