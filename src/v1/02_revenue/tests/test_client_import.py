"""
Customers + contacts CSV import: every row checked first, duplicate checks reuse ClientMatch,
multi-contact rows group cleanly, and all rows commit together or none (I4).
"""
from datetime import date, datetime
import json
import uuid

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from models.activity import Activity
from models.client import Client, ClientContact
from services import client_import, mail_client, notification_client
from services.client_import import FORMAT, check_values, column_key
from services.identity_client import Person
from services.lead_service import now_utc
from tests.conftest import TEST_ORG_ID, TEST_USER_ID, valid_gstin
from tests.test_permissions import client_as  # noqa: F401
from tests.test_sales_flow import BASE

pytestmark = pytest.mark.asyncio

IMPORTS = f"{BASE}/client-imports"
VALID_GSTIN = valid_gstin("29", "AABCU9603R")


def problems(checked, kind: str = "errors") -> dict:
    return {p.column: p.message for p in getattr(checked, kind)}


async def start(client: httpx.AsyncClient, total_rows: int, **options) -> dict:
    res = await client.post(IMPORTS, json={"file_name": "customers.csv", "total_rows": total_rows, **options})
    assert res.status_code == 201, res.text
    return res.json()


async def check(client: httpx.AsyncClient, import_id: str, rows: list[dict], first_row: int = 2) -> dict:
    body = {"rows": [{"row_no": first_row + i, "values": values} for i, values in enumerate(rows)]}
    res = await client.post(f"{IMPORTS}/{import_id}/rows", json=body)
    assert res.status_code == 200, res.text
    return res.json()


async def customers(db_session: AsyncSession) -> list[Client]:
    return list((await db_session.execute(select(Client).where(Client.organization_id == TEST_ORG_ID).order_by(Client.code))).scalars())


async def test_format_template_and_field_validation():
    assert {column_key(h) for h in ("External Ref", "contact-email", " GSTIN ")} == {"external_ref", "contact_email", "gstin"}
    header, *rows = FORMAT.template_csv.strip().splitlines()
    keys = header.split(",")
    assert set(keys) <= {c.key for c in FORMAT.columns}
    for line in rows:
        values = dict(zip(keys, line.split(",")))
        assert check_values(values).errors == [], line

    assert problems(check_values({"gstin": VALID_GSTIN})) == {"name": "A customer name is needed."}
    assert "code" in problems(check_values({"code": "BAD CODE!", "name": "Acme"}))
    assert "status" in problems(check_values({"name": "Acme", "status": "deleted"}))
    assert "gstin" in problems(check_values({"name": "Acme", "gstin": "29AABCU9603R1ZX"}))  # bad checksum
    assert "pan" in problems(check_values({"name": "Acme", "pan": "BADPAN"}))
    assert "pan" in problems(check_values({"name": "Acme", "gstin": VALID_GSTIN, "pan": "ZZZZZ9999Z"}))
    assert "billing_country" in problems(check_values({"name": "Acme", "billing_country": "IND"}))
    assert "billing_state_code" in problems(check_values({"name": "Acme", "billing_state_code": "KA"}))
    assert "contact_email" in problems(check_values({"name": "Acme", "contact_name": "P", "contact_email": "bad"}))
    assert "contact_phone" in problems(check_values({"name": "Acme", "contact_name": "P", "contact_phone": "abc"}))
    assert "contact_name" in problems(check_values({"name": "Acme", "contact_email": "p@acme.in"}))

    inferred = check_values({"name": "Acme", "gstin": VALID_GSTIN, "contact_name": "Priya", "contact_phone": "9876543210"})
    assert inferred.errors == []
    assert inferred.data["pan"] == "AABCU9603R"
    assert inferred.data["state_code"] == "29"
    assert inferred.data["contact_phone"] == "+919876543210"

    today = date(2026, 12, 12)
    assert check_values({"name": "Acme", "created_on": "2024-04-01"}, today).data["created_on"] == "2024-04-01"
    assert check_values({"name": "Acme", "created_on": "01/04/2024"}, today).data["created_on"] == "2024-04-01"
    assert check_values({"name": "Acme"}, today).data["created_on"] is None
    assert "created_on" in problems(check_values({"name": "Acme", "created_on": "April 2024"}, today))
    assert "created_on" in problems(check_values({"name": "Acme", "created_on": "31/02/2024"}, today))
    assert "created_on" in problems(check_values({"name": "Acme", "created_on": "2026-12-13"}, today))


async def test_customer_since_date_is_kept_on_create_and_update(async_client, db_session):
    job = await start(async_client, 2)
    await check(async_client, job["id"], [
        {"external_ref": "C-OLD", "name": "Old Co", "created_on": "15/06/2023"},
        {"external_ref": "C-NEW", "name": "New Co"},
    ])
    assert (await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})).json()["created"] == 2
    old, new = sorted(await customers(db_session), key=lambda c: c.external_ref, reverse=True)
    assert old.created_at == datetime(2023, 6, 15)
    assert new.created_at.date() == now_utc().date()

    again = await start(async_client, 1, update_existing=True)
    await check(async_client, again["id"], [{"external_ref": "C-NEW", "name": "New Co", "created_on": "2022-01-10"}])
    assert (await async_client.post(f"{IMPORTS}/{again['id']}/run", json={})).json()["updated"] == 1
    await db_session.refresh(new)
    assert new.created_at == datetime(2022, 1, 10)


async def test_multi_contact_import_with_client_match_warning_and_zero_notifications(
    async_client, db_session, fake_identity, monkeypatch
):
    rahul = Person(id=uuid.uuid4(), name="Rahul")
    fake_identity.people_with_email = {"rahul@company.in": rahul}
    notified: list = []
    monkeypatch.setattr(notification_client.notification_client, "notify", lambda *a, **kw: notified.append(a))

    # Existing customer with matching PAN/name triggers ClientMatch duplicate suggestion warning.
    db_session.add(
        Client(
            organization_id=TEST_ORG_ID,
            code="EXIST-1",
            name="Acme Industries Pvt Ltd",
            client_type="company",
            pan="AABCU9603R",
            status="active",
            owner_user_id=TEST_USER_ID,
        )
    )
    await db_session.commit()

    rows = [
        {
            "external_ref": "C-101",
            "code": "ACME-NEW",
            "name": "Acme Industries",
            "legal_name": "Acme Industries Private Limited",
            "gstin": VALID_GSTIN,
            "billing_line1": "12 MG Road",
            "billing_city": "Bengaluru",
            "billing_country": "IN",
            "owner_email": "Rahul@company.in",
            "contact_name": "Priya Sharma",
            "contact_designation": "CFO",
            "contact_email": "priya@acme.in",
            "contact_phone": "9876543210",
            "is_primary": "yes",
            "legacy_tier": "Gold",
        },
        {
            "external_ref": "C-101",
            "code": "ACME-NEW",
            "name": "Acme Industries",
            "contact_name": "Rajesh Nair",
            "contact_designation": "Buyer",
            "contact_email": "rajesh@acme.in",
            "is_primary": "no",
        },
        {
            "external_ref": "C-102",
            "name": "Globex Traders",
            "billing_address": "14 Park Street, Kolkata",
        },
    ]

    job = await start(async_client, 3)
    checked = await check(async_client, job["id"], rows)
    assert [r["action"] for r in checked["rows"]] == ["create", "update", "create"]
    assert any("EXIST-1" in w["message"] and "pan" in w["message"] for w in checked["rows"][0]["warnings"])
    assert len(await customers(db_session)) == 1  # checking writes nothing

    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 200, res.text
    assert (res.json()["status"], res.json()["created"], res.json()["updated"], res.json()["skipped"]) == ("imported", 2, 1, 0)

    by_code = {c.code: c for c in await customers(db_session)}
    assert set(by_code) == {"ACME-NEW", "CL-0002", "EXIST-1"}
    acme = by_code["ACME-NEW"]
    assert acme.external_ref == "C-101" and acme.owner_user_id == rahul.id
    assert acme.state_code == "29" and json.loads(acme.billing_address)["city"] == "Bengaluru"
    assert acme.attributes["imported"]["legacy_tier"] == "Gold"
    assert by_code["CL-0002"].billing_address == "14 Park Street, Kolkata"

    contacts = list((await db_session.execute(select(ClientContact).where(ClientContact.client_id == acme.id).order_by(ClientContact.name))).scalars())
    assert [(c.name, c.email, c.is_primary) for c in contacts] == [
        ("Priya Sharma", "priya@acme.in", True),
        ("Rajesh Nair", "rajesh@acme.in", False),
    ]

    activities = list(
        (await db_session.execute(select(Activity).where(Activity.subject_type == "client", Activity.activity_type == "imported"))).scalars()
    )
    assert len(activities) == 2
    assert notified == []


async def test_duplicate_conflicts_incomplete_check_and_rollback(async_client, db_session, monkeypatch):
    bad = await start(async_client, 3)
    checked = await check(
        async_client,
        bad["id"],
        [
            {"external_ref": "C-1", "code": "CODE-1", "name": "Alpha", "contact_name": "One"},
            {"external_ref": "C-1", "code": "CODE-1", "name": "Beta Differ"},
            {"external_ref": "C-2", "name": "Alpha Duplicate Ref", "gstin": "BADGSTIN"},
        ],
    )
    assert [r["action"] for r in checked["rows"]] == ["create", "error", "error"]
    assert (await async_client.post(f"{IMPORTS}/{bad['id']}/run", json={})).json()["detail"]["code"] == "CLIENT_IMPORT_HAS_ERRORS"

    # Incomplete file check refused.
    part = await start(async_client, 2)
    await check(async_client, part["id"], [{"external_ref": "C-1", "name": "Alpha"}])
    res_inc = await async_client.post(f"{IMPORTS}/{part['id']}/run", json={})
    assert res_inc.status_code == 409 and res_inc.json()["detail"]["code"] == "CLIENT_IMPORT_NOT_CHECKED"

    # skip_errors=True skips broken rows.
    res_skip = await async_client.post(f"{IMPORTS}/{bad['id']}/run", json={"skip_errors": True})
    assert res_skip.status_code == 200 and (res_skip.json()["created"], res_skip.json()["skipped"]) == (1, 2)

    # Re-import same external_ref: skip by default, update when update_existing=True.
    re_skip = await start(async_client, 1)
    assert (await check(async_client, re_skip["id"], [{"external_ref": "C-1", "name": "Alpha Renamed"}]))["rows"][0]["action"] == "skip"
    assert (await async_client.post(f"{IMPORTS}/{re_skip['id']}/run", json={})).json()["skipped"] == 1

    re_upd = await start(async_client, 1, update_existing=True)
    assert (await check(async_client, re_upd["id"], [{"external_ref": "C-1", "name": "Alpha Updated", "contact_name": "Two", "contact_email": "two@alpha.in"}]))["rows"][0]["action"] == "update"
    assert (await async_client.post(f"{IMPORTS}/{re_upd['id']}/run", json={})).json()["updated"] == 1
    [alpha] = await customers(db_session)
    await db_session.refresh(alpha)
    assert alpha.name == "Alpha Updated"

    # Rollback on DB failure leaves count untouched.
    fail_job = await start(async_client, 1)
    await check(async_client, fail_job["id"], [{"external_ref": "C-NEW", "name": "Rollback Co"}])
    real_write = client_import._write_rows

    async def fail_write(session, actor, job_obj):
        await real_write(session, actor, job_obj)
        raise OperationalError("INSERT", {}, Exception("lost connection"))

    monkeypatch.setattr(client_import, "_write_rows", fail_write)
    res_fail = await async_client.post(f"{IMPORTS}/{fail_job['id']}/run", json={})
    assert res_fail.status_code == 500 and res_fail.json()["detail"]["code"] == "CLIENT_IMPORT_FAILED"
    assert (await db_session.execute(select(func.count(Client.id)))).scalar_one() == 1


async def test_only_people_with_client_import_permission_can_import(client_as):
    regular = client_as("revenue.client.read", "revenue.client.write", "revenue.lead.import")
    assert (await regular.get(f"{IMPORTS}/format")).status_code == 403
    assert (await regular.post(IMPORTS, json={"file_name": "c.csv", "total_rows": 1})).status_code == 403
    importer = client_as("revenue.client.import")
    res = await importer.get(f"{IMPORTS}/format")
    assert res.status_code == 200 and "gstin" in {c["key"] for c in res.json()["columns"]}


async def test_ten_thousand_customers_in_batches_of_500_with_zero_notifications(
    async_client, db_session, monkeypatch
):
    notified: list = []
    sent_mails: list = []

    async def fake_send_mail(payload):
        sent_mails.append(payload)
        return {}

    monkeypatch.setattr(notification_client.notification_client, "notify", lambda *a, **kw: notified.append(a))
    monkeypatch.setattr(mail_client.mail_client, "send", fake_send_mail)

    job = await start(async_client, 10_000)
    oversized = await async_client.post(
        f"{IMPORTS}/{job['id']}/rows",
        json={"rows": [{"row_no": 2 + i, "values": {"name": f"Client {i}"}} for i in range(501)]},
    )
    assert oversized.status_code in (400, 422)

    for batch_idx in range(20):
        offset = batch_idx * 500
        rows = [
            {
                "external_ref": f"CUST-10K-{offset + i}",
                "name": f"Customer {offset + i}",
                "billing_city": "Bengaluru",
                "billing_country": "IN",
                "contact_name": f"Contact {offset + i}",
                "contact_email": f"c{offset + i}@example.in",
                "is_primary": "yes",
            }
            for i in range(500)
        ]
        checked = await check(async_client, job["id"], rows, first_row=2 + offset)
        assert checked["client_import"]["error_rows"] == 0

    assert (await db_session.execute(select(func.count(Client.id)).where(Client.organization_id == TEST_ORG_ID))).scalar_one() == 0

    page = await async_client.get(f"{IMPORTS}/{job['id']}/rows", params={"limit": 100, "after_row": 9901})
    assert page.status_code == 200 and len(page.json()["data"]) == 100

    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 200, res.text
    assert (res.json()["status"], res.json()["created"], res.json()["skipped"]) == ("imported", 10_000, 0)
    assert (
        await db_session.execute(select(func.count(Client.id)).where(Client.organization_id == TEST_ORG_ID))
    ).scalar_one() == 10_000
    assert (
        await db_session.execute(select(func.count(ClientContact.id)))
    ).scalar_one() == 10_000
    assert (
        await db_session.execute(
            select(func.count(Activity.id)).where(
                Activity.organization_id == TEST_ORG_ID, Activity.subject_type == "client", Activity.activity_type == "imported"
            )
        )
    ).scalar_one() == 10_000
    assert notified == [] and sent_mails == []
