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


# --- E2: customers already there are skipped ---------------------------------------------------


def add_client(db_session: AsyncSession, code: str, name: str, org=TEST_ORG_ID, **fields) -> Client:
    client = Client(
        id=uuid.uuid4(), organization_id=org, code=code, name=name, client_type="company",
        status="active", owner_user_id=TEST_USER_ID, version=1, **fields,
    )
    db_session.add(client)
    return client


async def run_import(client: httpx.AsyncClient, import_id: str, **body) -> dict:
    res = await client.post(f"{IMPORTS}/{import_id}/run", json=body)
    assert res.status_code == 200, res.text
    return res.json()


async def test_existing_customer_is_skipped_by_each_key_and_row_keeps_the_client_id(async_client, db_session):
    by_ref = add_client(db_session, "CL-0001", "Ref Co", external_ref="OLD-1")
    by_code = add_client(db_session, "ACME-1", "Acme Pvt Ltd")
    by_gstin = add_client(db_session, "CL-0003", "Gst Co", gstin=VALID_GSTIN)
    by_name = add_client(db_session, "CL-0004", "Fashion Hub")
    await db_session.commit()

    job = await start(async_client, 6)
    checked = await check(async_client, job["id"], [
        {"external_ref": "OLD-1", "name": "Ref Co"},
        {"code": "acme-1", "name": "ACME  pvt   ltd"},  # capitals and extra spaces ignored
        {"name": "Another Name", "gstin": VALID_GSTIN.lower()},
        {"name": "  FASHION hub "},
        {"name": "Fashion Hubs"},  # not exact: adds, warning only
        {"external_ref": "NEW-9", "name": "Brand New"},
    ])
    rows = checked["rows"]
    assert [r["action"] for r in rows] == ["skip", "skip", "skip", "skip", "create", "create"]
    assert [r["client_id"] for r in rows[:4]] == [str(c.id) for c in (by_ref, by_code, by_gstin, by_name)]
    assert rows[4]["client_id"] is None
    assert any("Already there as CL-0004 (Fashion Hub): skipped." in w["message"] for w in rows[3]["warnings"])
    assert any("Possible duplicate" in w["message"] for w in rows[4]["warnings"])

    result = await run_import(async_client, job["id"])
    assert (result["created"], result["updated"], result["skipped"]) == (2, 0, 4)
    assert len(await customers(db_session)) == 6
    page = (await async_client.get(f"{IMPORTS}/{job['id']}/rows")).json()["data"]
    assert [r["client_id"] for r in page[:4]] == [str(c.id) for c in (by_ref, by_code, by_gstin, by_name)]
    assert all(r["outcome"] == "skipped" for r in page[:4])
    assert all(r["outcome"] == "created" and r["client_id"] for r in page[4:])


async def test_update_existing_updates_the_matched_customer_and_adds_contact_rows(async_client, db_session):
    target = add_client(db_session, "CL-0001", "Fashion Hub")
    await db_session.commit()

    job = await start(async_client, 3, update_existing=True)
    checked = await check(async_client, job["id"], [
        {"name": "fashion hub", "legal_name": "Fashion Hub LLP", "contact_name": "Ann", "contact_email": "ann@fh.in"},
        {"name": "Fashion Hub", "contact_name": "Bob", "contact_email": "bob@fh.in"},
        {"name": "Fashion Hub"},  # same customer again, nothing to add
    ])
    assert [r["action"] for r in checked["rows"]] == ["update", "update", "skip"]
    assert {r["client_id"] for r in checked["rows"][:2]} == {str(target.id)}
    result = await run_import(async_client, job["id"])
    assert (result["updated"], result["created"]) == (2, 0)
    await db_session.refresh(target)
    assert target.legal_name == "Fashion Hub LLP"
    emails = (await db_session.execute(select(ClientContact.email).where(ClientContact.client_id == target.id))).scalars().all()
    assert sorted(emails) == ["ann@fh.in", "bob@fh.in"]
    assert len(await customers(db_session)) == 1


async def test_contact_rows_for_an_existing_customer_are_left_out_unless_update_existing(async_client, db_session):
    add_client(db_session, "CL-0001", "Fashion Hub")
    await db_session.commit()
    job = await start(async_client, 2)
    checked = await check(async_client, job["id"], [
        {"name": "Fashion Hub", "contact_name": "Ann"},
        {"name": "Fashion Hub", "contact_name": "Bob"},
    ])
    assert [r["action"] for r in checked["rows"]] == ["skip", "skip"]
    await run_import(async_client, job["id"])
    assert (await db_session.execute(select(func.count(ClientContact.id)))).scalar_one() == 0


async def test_other_organizations_customers_never_match(async_client, db_session):
    other_org = uuid.uuid4()
    add_client(db_session, "OTHER-1", "Shared Name", org=other_org, external_ref="X-1", gstin=VALID_GSTIN)
    await db_session.commit()
    job = await start(async_client, 1)
    checked = await check(async_client, job["id"], [
        {"external_ref": "X-1", "code": "OTHER-1", "name": "Shared Name", "gstin": VALID_GSTIN}
    ])
    assert checked["rows"][0]["action"] == "create" and checked["rows"][0]["errors"] == []
    assert (await run_import(async_client, job["id"]))["created"] == 1


async def test_two_matching_customers_is_an_error_naming_them_unless_a_stronger_key_decides(async_client, db_session):
    first = add_client(db_session, "CL-0001", "Twin Co", gstin=VALID_GSTIN, external_ref="T-1")
    add_client(db_session, "CL-0002", "Twin Co", gstin=VALID_GSTIN)
    add_client(db_session, "CL-0003", "Other Co")
    await db_session.commit()

    job = await start(async_client, 3)
    rows = (await check(async_client, job["id"], [
        {"name": "Twin Co"},                                   # two by name and GSTIN-less: error
        {"name": "Different", "gstin": VALID_GSTIN},           # two by GSTIN: error
        {"external_ref": "T-1", "name": "Twin Co"},            # the reference decides: skip
    ]))["rows"]
    assert [r["action"] for r in rows] == ["error", "error", "skip"]
    second = await start(async_client, 3)
    rows += (await check(async_client, second["id"], [
        {"code": "CL-0003", "name": "Twin Co"},                # code belongs to another name: error
        {"external_ref": "T-1", "code": "CL-0003", "name": "Other Co"},  # reference and code disagree
        {"code": "CL-0001", "name": "Twin Co", "external_ref": "NOT-T-1"},  # code is theirs but has another ref
    ]))["rows"]
    assert [r["action"] for r in rows[3:]] == ["error"] * 3
    assert "CL-0001" in rows[0]["errors"][0]["message"] and "CL-0002" in rows[0]["errors"][0]["message"]
    assert "CL-0001" in rows[1]["errors"][0]["message"] and "CL-0002" in rows[1]["errors"][0]["message"]
    assert rows[2]["client_id"] == str(first.id)
    assert "CL-0003" in rows[3]["errors"][0]["message"]
    assert "CL-0001" in rows[4]["errors"][0]["message"] and "CL-0003" in rows[4]["errors"][0]["message"]
    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.json()["detail"]["code"] == "CLIENT_IMPORT_HAS_ERRORS"


async def test_same_customer_across_batches_is_added_once_and_contacts_still_attach(async_client, db_session):
    job = await start(async_client, 6)
    await check(async_client, job["id"], [
        {"external_ref": "N-1", "name": "Nova Ltd", "contact_name": "Ann", "contact_email": "ann@nova.in"},
        {"name": "Plain Co", "gstin": VALID_GSTIN},
    ], first_row=2)
    second = await check(async_client, job["id"], [
        {"external_ref": "N-1", "name": "Nova Ltd", "contact_name": "Bob", "contact_email": "bob@nova.in"},
        {"name": "plain  co"},                       # no key but the name: same customer, added once
        {"name": "Plain Again", "gstin": VALID_GSTIN},  # same GSTIN under another name: an error
        {"name": "Nova Ltd"},                        # no ref, same name: once
    ], first_row=4)
    assert [r["action"] for r in second["rows"]] == ["update", "skip", "error", "skip"]
    assert "row 2" in second["rows"][0]["warnings"][0]["message"].lower()
    result = await run_import(async_client, job["id"], skip_errors=True)
    assert (result["created"], result["updated"], result["skipped"]) == (2, 1, 3)
    clients = await customers(db_session)
    assert sorted(c.name for c in clients) == ["Nova Ltd", "Plain Co"]
    nova = next(c for c in clients if c.name == "Nova Ltd")
    emails = (await db_session.execute(select(ClientContact.email).where(ClientContact.client_id == nova.id))).scalars().all()
    assert sorted(emails) == ["ann@nova.in", "bob@nova.in"]


async def test_run_stays_safe_when_a_customer_changes_after_the_check(async_client, db_session):
    target = add_client(db_session, "CL-0001", "Fashion Hub")
    gone = add_client(db_session, "CL-0002", "Gone Co")
    await db_session.commit()
    job = await start(async_client, 3, update_existing=True)
    await check(async_client, job["id"], [
        {"name": "Fashion Hub", "legal_name": "Renamed Later LLP"},
        {"name": "Gone Co"},
        {"name": "Fresh Co", "code": "FRESH-1"},
    ])
    target.name = "Totally Different"          # renamed after the check: still the same customer
    await db_session.delete(gone)              # deleted after the check
    add_client(db_session, "FRESH-1", "Taken Meanwhile")  # code taken after the check
    await db_session.commit()

    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 500 and res.json()["detail"]["code"] == "CLIENT_IMPORT_FAILED"
    assert len(await customers(db_session)) == 2   # nothing was written

    again = await start(async_client, 2, update_existing=True)
    await check(async_client, again["id"], [{"name": "Totally Different", "legal_name": "L1"}, {"name": "Gone Co"}])
    await db_session.delete(await db_session.get(Client, target.id))
    await db_session.commit()
    result = await run_import(async_client, again["id"])
    assert (result["updated"], result["created"]) == (0, 1)   # the deleted one is left out, the other is new


# --- Review 1 fixes --------------------------------------------------------------------------

OTHER_GSTIN = valid_gstin("27", "AAACB1234C")


async def test_gstin_of_one_customer_and_name_of_another_is_an_error_naming_both(async_client, db_session):
    a = add_client(db_session, "CL-0001", "Alpha Co", gstin=VALID_GSTIN)
    add_client(db_session, "CL-0002", "Beta Co")
    await db_session.commit()
    job = await start(async_client, 1)
    [row] = (await check(async_client, job["id"], [{"name": "Beta Co", "gstin": VALID_GSTIN}]))["rows"]
    assert row["action"] == "error"   # GSTIN is Alpha's, name is Beta's
    assert "CL-0001" in row["errors"][0]["message"] and "CL-0002" in row["errors"][0]["message"]

    for values in ({"name": "Gamma Co", "gstin": VALID_GSTIN}, {"name": "Alpha Co", "gstin": VALID_GSTIN}):
        job = await start(async_client, 1)   # name matches nobody, or agrees: Alpha
        [row] = (await check(async_client, job["id"], [values]))["rows"]
        assert row["action"] == "skip" and row["client_id"] == str(a.id)

    job = await start(async_client, 1)       # a code that agrees with the name decides, even against the GSTIN
    [row] = (await check(async_client, job["id"], [{"code": "CL-0002", "name": "Beta Co", "gstin": VALID_GSTIN}]))["rows"]
    assert row["action"] == "skip" and row["client_id"] != str(a.id)


async def test_gstin_and_name_conflict_inside_the_file_is_an_error(async_client):
    job = await start(async_client, 4)
    rows = (await check(async_client, job["id"], [
        {"name": "Alpha Co", "gstin": VALID_GSTIN},
        {"name": "Beta Co"},
        {"name": "Beta Co", "gstin": VALID_GSTIN},  # GSTIN is row 2's, name is row 3's
    ]))["rows"]
    assert [r["action"] for r in rows] == ["create", "create", "error"]
    assert "2" in rows[2]["errors"][0]["message"] and "3" in rows[2]["errors"][0]["message"]


async def test_generated_codes_never_take_a_code_the_file_names_later(async_client, db_session):
    job = await start(async_client, 2)
    await check(async_client, job["id"], [{"name": "No Code"}, {"name": "Has Code", "code": "CL-0001"}])
    result = await run_import(async_client, job["id"])
    assert result["created"] == 2
    codes = {c.name: c.code for c in await customers(db_session)}
    assert codes["Has Code"] == "CL-0001" and codes["No Code"] != "CL-0001"


async def test_same_file_checked_twice_before_either_runs_adds_the_customer_once(async_client, db_session):
    first = await start(async_client, 1)
    second = await start(async_client, 1)
    await check(async_client, first["id"], [{"name": "Dup Co", "gstin": VALID_GSTIN}])
    await check(async_client, second["id"], [{"name": "Dup Co", "gstin": VALID_GSTIN, "contact_name": "Ann"}])
    assert (await run_import(async_client, first["id"]))["created"] == 1
    result = await run_import(async_client, second["id"])
    assert (result["created"], result["skipped"]) == (0, 1)
    assert len(await customers(db_session)) == 1
    [row] = (await async_client.get(f"{IMPORTS}/{second['id']}/rows")).json()["data"]
    assert row["outcome"] == "skipped" and row["client_id"]
    assert any("Already there" in w["message"] for w in row["warnings"])


async def test_left_out_first_row_also_leaves_out_its_contact_rows(async_client, db_session):
    first = await start(async_client, 1)
    second = await start(async_client, 2)
    await check(async_client, first["id"], [{"name": "Dup Co"}])
    await check(async_client, second["id"], [
        {"name": "Dup Co", "contact_name": "Ann"},
        {"name": "Dup Co", "contact_name": "Bob"},
    ])
    await run_import(async_client, first["id"])
    result = await run_import(async_client, second["id"])
    assert (result["created"], result["updated"], result["skipped"]) == (0, 0, 2)
    assert (await db_session.execute(select(func.count(ClientContact.id)))).scalar_one() == 0


async def test_ambiguity_that_appears_after_the_check_fails_cleanly(async_client, db_session):
    job = await start(async_client, 1)
    await check(async_client, job["id"], [{"name": "Late Co", "gstin": VALID_GSTIN}])
    add_client(db_session, "CL-0001", "Late Co")
    add_client(db_session, "CL-0002", "Other Co", gstin=VALID_GSTIN)
    await db_session.commit()
    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 500 and res.json()["detail"]["code"] == "CLIENT_IMPORT_FAILED"
    assert len(await customers(db_session)) == 2


async def test_later_rows_wait_for_a_first_row_with_an_error_and_clashes_are_not_first_rows(async_client, db_session):
    job = await start(async_client, 4)
    await check(async_client, job["id"], [
        {"name": "Broken Co", "gstin": "BADGSTIN"},
        {"name": "Fine Co"},
    ], first_row=2)
    later = await check(async_client, job["id"], [
        {"name": "Broken Co", "contact_name": "Ann"},   # contact row of the broken customer
        {"name": "Fine Co", "contact_name": "Bob"},
    ], first_row=4)
    assert [r["action"] for r in later["rows"]] == ["skip", "update"]
    assert "row 2" in later["rows"][0]["warnings"][0]["message"]
    other = await start(async_client, 3)
    await check(async_client, other["id"], [
        {"name": "Broken Co", "gstin": "BADGSTIN"},
        {"name": "Broken Co", "contact_name": "Ann"},
        {"name": "Fine Co"},
    ])
    done = await run_import(async_client, other["id"], skip_errors=True)
    assert (done["created"], done["skipped"]) == (1, 2)
    assert [c.name for c in await customers(db_session)] == ["Fine Co"]

    add_client(db_session, "CL-0009", "Alpha Co", gstin=VALID_GSTIN)
    add_client(db_session, "CL-0010", "Beta Co")
    await db_session.commit()
    clash = await start(async_client, 2)
    rows = (await check(async_client, clash["id"], [
        {"name": "Beta Co", "gstin": VALID_GSTIN},            # error: it clashes with existing customers
        {"name": "Beta Co", "contact_name": "Ann"},           # not a contact row of that clash: it is Beta Co itself
    ]))["rows"]
    assert rows[0]["action"] == "error"
    assert rows[1]["action"] == "skip" and rows[1]["client_id"]


async def test_same_name_with_a_different_gstin_is_explained_or_refused(async_client, db_session):
    add_client(db_session, "CL-0001", "Fashion Hub", gstin=VALID_GSTIN)
    await db_session.commit()
    job = await start(async_client, 3)
    rows = (await check(async_client, job["id"], [
        {"name": "Fashion Hub", "gstin": OTHER_GSTIN},
        {"name": "Branch Co", "gstin": valid_gstin("07", "AAACB1234C")},
        {"name": "branch co", "gstin": valid_gstin("29", "AAACB1234C")},
    ]))["rows"]
    assert rows[0]["action"] == "skip"
    text = rows[0]["warnings"][0]["message"]
    assert VALID_GSTIN in text and OTHER_GSTIN in text and "distinct name" in text
    assert rows[1]["action"] == "create"
    assert rows[2]["action"] == "error"
    assert "distinct name" in rows[2]["errors"][0]["message"]


async def test_missing_external_ref_no_longer_warns_about_adding_twice():
    assert "external_ref" not in problems(check_values({"name": "Acme"}), "warnings")


async def test_external_references_ignore_capitals_and_spaces(async_client, db_session):
    """uq_clients_org_external_ref treats 'c-1' and 'C-1' as one, so the check must too."""
    db_session.add(Client(
        organization_id=TEST_ORG_ID, code="OLD-1", name="Old Customer Ltd", client_type="company", status="active",
        owner_user_id=TEST_USER_ID, external_ref="C-1",
    ))
    await db_session.commit()

    job = await start(async_client, 3)
    checked = await check(async_client, job["id"], [
        {"external_ref": " c-1 ", "name": "Old Customer Ltd"},          # the stored C-1
        {"external_ref": "N-7", "code": "NEW-7", "name": "New Seven Ltd"},
        {"external_ref": "n-7", "code": "NEW-8", "name": "Another Ltd"},  # N-7 again, in lower case
    ])
    actions = [r["action"] for r in checked["rows"]]
    assert actions[0] in ("skip", "update"), checked["rows"][0]
    assert checked["rows"][0]["client_id"] == str((await customers(db_session))[0].id)
    assert actions[1] == "create" and actions[2] == "error"
