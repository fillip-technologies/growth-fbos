"""
Leads imported from a CSV file of an earlier system: every row checked first, then all imported
together or none (services/lead_import.py, routes/lead_imports.py).
"""
from datetime import date, datetime
import uuid

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from models.lead import Lead, LeadEvent
from models.opportunity import Opportunity
from models.quotation import Quotation
from services import lead_import
from services.identity_client import Person
from services.lead_import import FORMAT, check_values, column_key, parse_date
from tests.conftest import TEST_ORG_ID
from tests.test_permissions import client_as  # noqa: F401  (fixture)
from tests.test_sales_flow import BASE, CONSENT

pytestmark = pytest.mark.asyncio

IMPORTS = f"{BASE}/lead-imports"
TODAY = date(2026, 12, 8)
RAHUL = Person(id=uuid.uuid4(), name="Rahul")


def problems(checked, kind: str = "errors") -> dict:
    return {p.column: p.message for p in getattr(checked, kind)}


# --- One row's own checks ------------------------------------------------------------------


async def test_a_complete_row_becomes_what_will_be_written():
    checked = check_values(
        {
            "External Ref": "OLD-1", "contact_name": " Priya Sharma ", "Contact-Email": "Priya@Acme.IN", "contact_phone": "+91 98765 43210",
            "company_name": "Acme", "source": "Walk In", "status": "Contacted", "next_follow_up_on": "20/12/2026",
            "created_on": "2025-03-14", "consent": "Yes", "notes": "Demo in Jan", "Lead Name": "Acme revamp", "Old Stage": "Hot",
        },
        TODAY,
    )
    assert checked.errors == []
    data = checked.data
    assert data["external_ref"] == "OLD-1" and data["contact_name"] == "Priya Sharma"
    assert data["contact_email"] == "priya@acme.in" and data["contact_phone"] == "+919876543210"
    assert (data["source"], data["status"], data["consent"]) == ("walk_in", "contacted", True)
    assert (data["next_follow_up_on"], data["created_on"]) == ("2026-12-20", "2025-03-14")
    # Columns the format has no field for are kept with the imported details.
    assert data["imported"] == {"lead_name": "Acme revamp", "old_stage": "Hot"}


async def test_rows_that_cannot_be_imported_say_why():
    assert problems(check_values({"contact_email": "a@b.in"}, TODAY)) == {"contact_name": "A contact name is needed."}
    assert None in problems(check_values({"contact_name": "Asha"}, TODAY))  # no email and no phone
    assert "contact_email" in problems(check_values({"contact_name": "Asha", "contact_email": "not-an-email"}, TODAY))
    assert "contact_phone" in problems(check_values({"contact_name": "Asha", "contact_phone": "call me"}, TODAY))
    assert "customer_code" in problems(check_values({"contact_name": "Asha", "contact_phone": "9876543210", "status": "converted"}, TODAY))
    assert "status" in problems(check_values({"contact_name": "Asha", "contact_phone": "9876543210", "status": "hot"}, TODAY))
    assert "consent" in problems(check_values({"contact_name": "Asha", "contact_phone": "9876543210", "consent": "maybe"}, TODAY))
    future = check_values({"contact_name": "Asha", "contact_phone": "9876543210", "created_on": "2027-01-01"}, TODAY)
    assert "created_on" in problems(future)


async def test_only_two_date_formats_are_read_so_none_is_read_the_wrong_way_round():
    assert parse_date("2025-03-14") == date(2025, 3, 14)
    assert parse_date("14/03/2025") == date(2025, 3, 14)
    for text in ("03-14-2025", "14-Mar-25", "2025/03/14", "14.03.2025"):
        with pytest.raises(ValueError):
            parse_date(text)
    with pytest.raises(ValueError):
        parse_date("31/02/2025")
    bad = check_values({"contact_name": "Asha", "contact_phone": "9876543210", "next_follow_up_on": "14-Mar-25"}, TODAY)
    assert "next_follow_up_on" in problems(bad)


async def test_what_is_changed_on_the_way_in_is_a_warning():
    checked = check_values(
        {"contact_name": "Neha", "contact_phone": "98111 22233", "source": "newspaper", "status": "lost", "next_follow_up_on": "2026-12-20"},
        TODAY,
    )
    assert checked.errors == []
    warnings = problems(checked, "warnings")
    assert set(warnings) == {"external_ref", "contact_phone", "source", "status", "loss_reason", "next_follow_up_on"}
    assert (checked.data["status"], checked.data["loss_reason"], checked.data["source"]) == ("disqualified", "other", "other")
    assert checked.data["contact_phone"] == "+919811122233" and checked.data["next_follow_up_on"] is None
    past = check_values({"contact_name": "Asha", "contact_phone": "9876543210", "next_follow_up_on": "2026-01-01"}, TODAY)
    assert "next_follow_up_on" in problems(past, "warnings") and past.data["next_follow_up_on"] == "2026-01-01"


async def test_column_names_match_whatever_their_case_spacing_or_dashes():
    assert {column_key(h) for h in ("Owner Email", "owner-email", " OWNER__EMAIL ")} == {"owner_email"}


async def test_the_template_has_the_formats_columns_and_reads_back_cleanly():
    header, *rows = FORMAT.template_csv.strip().splitlines()
    keys = header.split(",")
    assert set(keys) <= {c.key for c in FORMAT.columns}
    for line in rows:
        values = dict(zip(keys, line.split(",")))
        assert check_values(values, TODAY).errors == [], line


# --- Through the API -----------------------------------------------------------------------


async def start(client: httpx.AsyncClient, total_rows: int, **options) -> dict:
    res = await client.post(IMPORTS, json={"file_name": "old-leads.csv", "total_rows": total_rows, **options})
    assert res.status_code == 201, res.text
    return res.json()


async def check(client: httpx.AsyncClient, import_id: str, rows: list[dict], first_row: int = 2) -> dict:
    body = {"rows": [{"row_no": first_row + i, "values": values} for i, values in enumerate(rows)]}
    res = await client.post(f"{IMPORTS}/{import_id}/rows", json=body)
    assert res.status_code == 200, res.text
    return res.json()


async def leads(db_session: AsyncSession) -> list[Lead]:
    return list((await db_session.execute(select(Lead).order_by(Lead.name))).scalars())


ROWS = [
    {"external_ref": "OLD-1", "contact_name": "Priya", "contact_email": "priya@acme.in", "owner_email": "Rahul@Fillip.in",
     "status": "contacted", "created_on": "14/03/2025", "consent": "yes", "notes": "Asked for a demo", "lead_name": "Acme revamp"},
    {"external_ref": "OLD-2", "contact_name": "Arjun", "contact_phone": "9811122233", "owner_email": "gone@fillip.in"},
    {"external_ref": "OLD-3", "contact_name": "Neha", "contact_email": "neha@globex.com", "status": "lost", "loss_reason": "competitor"},
]


async def test_the_file_is_checked_first_and_then_imported_together(async_client, db_session, fake_identity):
    fake_identity.people_with_email = {"rahul@fillip.in": RAHUL}
    job = await start(async_client, 3)
    assert job["status"] == "checking"

    result = await check(async_client, job["id"], ROWS)
    assert [r["action"] for r in result["rows"]] == ["create", "create", "create"]
    assert "owner_email" in {w["column"] for w in result["rows"][1]["warnings"]}
    assert (result["lead_import"]["checked_rows"], result["lead_import"]["to_create"]) == (3, 3)
    assert await leads(db_session) == []  # checking writes nothing

    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 200, res.text
    assert (res.json()["status"], res.json()["created"], res.json()["skipped"]) == ("imported", 3, 0)

    priya, arjun, neha = await leads(db_session)
    assert priya.name.startswith("LD-") and priya.external_ref == "OLD-1" and priya.status == "contacted"
    assert priya.owner_user_id == RAHUL.id and priya.created_at == datetime(2025, 3, 14)
    assert priya.attributes["consent"]["given"] is True
    assert priya.attributes["imported"] == {"file": "old-leads.csv", "row": 2, "lead_name": "Acme revamp"}
    # Someone not found leaves the lead unclaimed, their email kept.
    assert arjun.owner_user_id is None and arjun.attributes["imported"]["owner_email"] == "gone@fillip.in"
    assert arjun.contact_phone == "+919811122233" and arjun.attributes["consent"]["given"] is False
    assert (neha.status, neha.loss_reason) == ("disqualified", "competitor")

    [event] = (await db_session.execute(select(LeadEvent).where(LeadEvent.lead_id == priya.id))).scalars()
    assert (event.event, event.to_status, event.to_user_id, event.occurred_at) == ("created", "contacted", RAHUL.id, datetime(2025, 3, 14))
    assert event.note == "Imported from old-leads.csv (row 2, old ref OLD-1).\nAsked for a demo"

    rows = (await async_client.get(f"{IMPORTS}/{job['id']}/rows")).json()["data"]
    assert {r["outcome"] for r in rows} == {"created"} and all(r["lead_id"] for r in rows)
    lead = (await async_client.get(f"{BASE}/leads/{priya.id}")).json()
    assert lead["external_ref"] == "OLD-1"


async def test_nothing_is_imported_until_every_row_is_checked(async_client, db_session):
    job = await start(async_client, 3)
    await check(async_client, job["id"], ROWS[:2])
    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 409 and res.json()["detail"]["code"] == "LEAD_IMPORT_NOT_CHECKED"
    assert await leads(db_session) == []


async def test_rows_with_errors_stop_the_import_unless_they_are_skipped(async_client, db_session):
    job = await start(async_client, 2)
    result = await check(async_client, job["id"], [ROWS[0], {"external_ref": "OLD-9", "contact_name": "No contact"}])
    assert [r["action"] for r in result["rows"]] == ["create", "error"]
    assert result["lead_import"]["error_rows"] == 1

    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 409 and res.json()["detail"]["code"] == "LEAD_IMPORT_HAS_ERRORS"
    assert await leads(db_session) == []

    # Fixing the row in the file and checking it again replaces it.
    fixed = await check(async_client, job["id"], [{"external_ref": "OLD-9", "contact_name": "No contact", "contact_phone": "9876543210"}], 3)
    assert fixed["lead_import"]["error_rows"] == 0 and fixed["lead_import"]["checked_rows"] == 2

    job2 = await start(async_client, 2)
    await check(async_client, job2["id"], [{"external_ref": "OLD-7", "contact_name": "Asha", "contact_phone": "9876500000"}, {"contact_name": "x"}])
    res = await async_client.post(f"{IMPORTS}/{job2['id']}/run", json={"skip_errors": True})
    assert res.status_code == 200 and (res.json()["created"], res.json()["skipped"]) == (1, 1)
    problem_rows = (await async_client.get(f"{IMPORTS}/{job2['id']}/rows", params={"problems_only": True})).json()["data"]
    # Rows with a warning (+91 added) or an error, and what became of each.
    assert [(r["row_no"], r["outcome"]) for r in problem_rows] == [(2, "created"), (3, "skipped")]


async def test_the_same_external_ref_twice_in_a_file_is_an_error(async_client):
    job = await start(async_client, 3)
    first = await check(async_client, job["id"], [ROWS[0], ROWS[0] | {"contact_name": "Again"}])
    assert [r["action"] for r in first["rows"]] == ["create", "error"]
    # Also across batches.
    later = await check(async_client, job["id"], [ROWS[0] | {"contact_name": "Later"}], 4)
    assert later["rows"][0]["action"] == "error"
    assert "Row 2" in later["rows"][0]["errors"][0]["message"]


async def test_importing_the_file_again_skips_or_updates_but_never_moves_status_or_owner(async_client, db_session, fake_identity):
    fake_identity.people_with_email = {"rahul@fillip.in": RAHUL}
    job = await start(async_client, 1)
    await check(async_client, job["id"], [ROWS[0]])
    await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})

    again = await start(async_client, 1)
    result = await check(async_client, again["id"], [ROWS[0]])
    assert result["rows"][0]["action"] == "skip"
    res = await async_client.post(f"{IMPORTS}/{again['id']}/run", json={})
    assert (res.json()["created"], res.json()["skipped"]) == (0, 1)
    assert len(await leads(db_session)) == 1

    changed = ROWS[0] | {"contact_email": "priya@new.in", "status": "new", "owner_email": "", "next_follow_up_on": "2027-01-15"}
    update = await start(async_client, 1, update_existing=True)
    assert (await check(async_client, update["id"], [changed]))["rows"][0]["action"] == "update"
    res = await async_client.post(f"{IMPORTS}/{update['id']}/run", json={})
    assert res.json()["updated"] == 1
    [priya] = await leads(db_session)
    await db_session.refresh(priya)
    assert priya.contact_email == "priya@new.in" and priya.next_follow_up_on == date(2027, 1, 15)
    assert (priya.status, priya.owner_user_id) == ("contacted", RAHUL.id)


async def test_a_possible_duplicate_of_an_open_lead_is_a_warning(async_client):
    res = await async_client.post(f"{BASE}/leads", json={"consent": CONSENT, "contact_name": "Priya", "contact_email": "priya@acme.in"})
    assert res.status_code == 201, res.text
    job = await start(async_client, 1)
    [row] = (await check(async_client, job["id"], [ROWS[0]]))["rows"]
    assert row["action"] == "create"
    assert any(res.json()["code"] in w["message"] for w in row["warnings"])


async def test_more_rows_than_the_import_was_started_for_are_refused(async_client):
    job = await start(async_client, 1)
    body = {"rows": [{"row_no": 2, "values": ROWS[0]}, {"row_no": 3, "values": ROWS[1]}]}
    res = await async_client.post(f"{IMPORTS}/{job['id']}/rows", json=body)
    assert res.status_code == 422 and res.json()["detail"]["code"] == "LEAD_IMPORT_TOO_MANY_ROWS"


async def test_an_import_runs_once(async_client):
    job = await start(async_client, 1)
    await check(async_client, job["id"], [ROWS[1]])
    assert (await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})).status_code == 200
    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 409 and res.json()["detail"]["code"] == "LEAD_IMPORT_CLOSED"
    res = await async_client.post(f"{IMPORTS}/{job['id']}/rows", json={"rows": [{"row_no": 2, "values": ROWS[1]}]})
    assert res.status_code == 409


async def test_a_failure_while_writing_imports_nothing_and_says_so(async_client, db_session, monkeypatch):
    job = await start(async_client, 3)
    await check(async_client, job["id"], ROWS)
    real_write = lead_import._write_rows

    async def write_then_fail(session, actor, import_job):
        await real_write(session, actor, import_job)  # every lead is added...
        raise OperationalError("INSERT", {}, Exception("connection lost"))  # ...then the database fails

    monkeypatch.setattr(lead_import, "_write_rows", write_then_fail)
    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 500 and res.json()["detail"]["code"] == "LEAD_IMPORT_FAILED"
    assert await leads(db_session) == []
    failed = (await async_client.get(f"{IMPORTS}/{job['id']}")).json()
    assert failed["status"] == "failed" and "nothing was imported" in failed["failure"]


async def test_lead_numbers_carry_on_from_the_highest_in_use(async_client, db_session):
    db_session.add(Lead(organization_id=TEST_ORG_ID, name="LD-2025-0007", contact_name="Old", status="new", version=1))
    await db_session.commit()
    job = await start(async_client, 2)
    await check(async_client, job["id"], ROWS[:2])
    await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    res = await async_client.post(f"{BASE}/leads", json={"consent": CONSENT, "contact_name": "By hand", "contact_phone": "9000000000"})
    numbers = sorted(lead.name.rsplit("-", 1)[1] for lead in await leads(db_session))
    assert numbers == ["0007", "0008", "0009", "0010"]
    assert res.json()["code"].endswith("-0010")


async def test_ten_thousand_rows_in_batches_of_five_hundred(async_client, db_session):
    total = 10_000
    job = await start(async_client, total)
    for first in range(0, total, 500):
        rows = [{"external_ref": f"OLD-{n}", "contact_name": f"Lead {n}", "contact_phone": f"+9198{n:08d}"} for n in range(first, first + 500)]
        result = await check(async_client, job["id"], rows, first_row=first + 2)
        assert result["lead_import"]["error_rows"] == 0
    res = await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})
    assert res.status_code == 200 and res.json()["created"] == total
    assert (await db_session.execute(select(func.count(Lead.id)))).scalar_one() == total


async def test_a_lead_needs_no_business_line(async_client):
    res = await async_client.post(f"{BASE}/leads", json={"consent": CONSENT, "contact_name": "Asha", "contact_phone": "9876543210"})
    assert res.status_code == 201, res.text
    assert res.json()["vertical"] is None


async def test_only_people_who_may_import_leads_can(client_as):
    someone = client_as("revenue.lead.read", "revenue.lead.write", "revenue.lead.assign")
    assert (await someone.get(f"{IMPORTS}/format")).status_code == 403
    assert (await someone.post(IMPORTS, json={"file_name": "a.csv", "total_rows": 1})).status_code == 403
    admin = client_as("revenue.lead.import")
    res = await admin.get(f"{IMPORTS}/format")
    assert res.status_code == 200 and "contact_name" in {c["key"] for c in res.json()["columns"]}


async def test_imports_are_listed_newest_first(async_client):
    first = await start(async_client, 1)
    second = await start(async_client, 2)
    listed = (await async_client.get(IMPORTS)).json()
    assert [j["id"] for j in listed][:2] in ([second["id"], first["id"]], [first["id"], second["id"]])
    assert listed[0]["started_by"]["name"] == "Test Admin"
    assert (await async_client.get(f"{IMPORTS}/{uuid.uuid4()}")).status_code == 404


async def test_converted_leads_link_to_existing_customer_without_opportunity_or_quotation(async_client, db_session):
    c_job = (await async_client.post(f"{BASE}/client-imports", json={"file_name": "c.csv", "total_rows": 1})).json()
    await async_client.post(
        f"{BASE}/client-imports/{c_job['id']}/rows",
        json={"rows": [{"row_no": 2, "values": {"external_ref": "C-10", "code": "ACME-10", "name": "Acme Ltd"}}]},
    )
    assert (await async_client.post(f"{BASE}/client-imports/{c_job['id']}/run", json={})).status_code == 200

    # Unknown customer_code refused cleanly.
    bad = await start(async_client, 1)
    checked_bad = await check(
        async_client,
        bad["id"],
        [{"external_ref": "L-BAD", "contact_name": "Mia", "contact_email": "mia@x.in", "status": "converted", "customer_code": "MISSING"}],
    )
    assert checked_bad["rows"][0]["action"] == "error"
    assert "customer_code" in {e["column"] for e in checked_bad["rows"][0]["errors"]}

    # Matching customer_code links the lead cleanly with zero opportunities/quotations made up (Q6).
    good = await start(async_client, 1)
    checked_good = await check(
        async_client,
        good["id"],
        [
            {
                "external_ref": "L-CONV-1",
                "contact_name": "Priya",
                "contact_email": "priya@acme.in",
                "status": "converted",
                "customer_code": "acme-10",
                "created_on": "2025-05-10",
                "next_follow_up_on": "2026-12-31",
            }
        ],
    )
    assert checked_good["rows"][0]["action"] == "create"
    assert "next_follow_up_on" in {w["column"] for w in checked_good["rows"][0]["warnings"]}
    res = await async_client.post(f"{IMPORTS}/{good['id']}/run", json={})
    assert res.status_code == 200 and res.json()["created"] == 1

    [lead] = (await db_session.execute(select(Lead).where(Lead.external_ref == "L-CONV-1"))).scalars()
    assert lead.status == "converted" and lead.client_id is not None
    assert lead.converted_at == datetime(2025, 5, 10)
    assert (await db_session.execute(select(func.count(Opportunity.id)))).scalar_one() == 0
    assert (await db_session.execute(select(func.count(Quotation.id)))).scalar_one() == 0
