"""
What a customer import makes of a customer code (asked by Delivery while it checks the projects of the same file):
the answer for a customer the file adds, one that is there already (also under another code), a row with errors, a
code the file does not use; capitals and spaces; the import after it ran; other companies' imports; the token; the limit.
"""
import uuid

import pytest
from sqlalchemy import delete

from config import settings
from models.client import Client
from tests.conftest import TEST_ORG_ID, valid_gstin
from tests.test_client_import import check, start

pytestmark = pytest.mark.asyncio

BASE = "/api/revenue/v1"
IMPORTS = f"{BASE}/client-imports"
INTERNAL = f"{BASE}/internal/client-imports"
HEADERS = {"X-FBOS-Internal-Token": "s3cret"}
GSTIN = valid_gstin("29", "AABCU9603R")


@pytest.fixture(autouse=True)
def internal_token(monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "s3cret")


async def resolve(client, import_id, *codes: str, org=TEST_ORG_ID) -> dict:
    params = {"organization_id": str(org), "code": list(codes)}
    res = await client.get(f"{INTERNAL}/{import_id}/resolve", params=params, headers=HEADERS)
    assert res.status_code == 200, res.text
    return res.json()


def answer(body: dict, code: str) -> dict:
    return next(a for a in body["data"] if a["code"] == code)


async def run(client, import_id: str, **body) -> dict:
    res = await client.post(f"{IMPORTS}/{import_id}/run", json=body)
    assert res.status_code == 200, res.text
    return res.json()


async def existing_customer(client, code="OLD-1", name="Old Name", **extra) -> str:
    job = await start(client, 1)
    await check(client, job["id"], [{"code": code, "name": name, **extra}])
    await run(client, job["id"])
    return job["id"]


async def test_response_shape(async_client):
    job = await start(async_client, 1)
    await check(async_client, job["id"], [{"code": "C-1", "name": "Acme"}], first_row=7)
    body = await resolve(async_client, job["id"], "C-1")
    assert set(body) == {"import_id", "import_status", "total_rows", "checked_rows", "data"}
    assert body["import_status"] == "checking" and body["checked_rows"] == 1
    assert set(body["data"][0]) == {"code", "status", "row_no", "client_id", "client_code", "client_name", "message"}


async def test_customer_the_file_adds(async_client):
    job = await start(async_client, 2)
    await check(async_client, job["id"], [{"code": "C-1", "name": "Acme"}, {"code": "C-2", "name": "Beta"}], first_row=5)
    body = await resolve(async_client, job["id"], "C-2", "C-9")
    assert answer(body, "C-2") == {
        "code": "C-2", "status": "will_be_added", "row_no": 6, "client_id": None, "client_code": None, "client_name": None, "message": None,
    }
    assert answer(body, "C-9")["status"] == "unknown"


async def test_capitals_and_spaces_do_not_matter_and_an_external_ref_names_the_customer(async_client):
    job = await start(async_client, 2)
    await check(async_client, job["id"], [{"code": "Acme-1", "name": "Acme"}, {"external_ref": "OLD-77", "name": "Beta"}])
    body = await resolve(async_client, job["id"], "  acme-1 ", "old-77 ")
    assert answer(body, "  acme-1 ")["status"] == "will_be_added" and answer(body, "  acme-1 ")["row_no"] == 2
    assert answer(body, "old-77 ")["status"] == "will_be_added" and answer(body, "old-77 ")["row_no"] == 3


async def test_customer_that_exists_under_another_code_is_the_existing_one(async_client, db_session):
    await existing_customer(async_client, code="OLD-1", name="Acme Pvt Ltd", gstin=GSTIN)
    job = await start(async_client, 1)
    await check(async_client, job["id"], [{"code": "NEW-1", "name": "Acme Pvt Ltd", "gstin": GSTIN}])
    [client] = (await db_session.execute(Client.__table__.select().where(Client.organization_id == TEST_ORG_ID))).all()
    got = answer(await resolve(async_client, job["id"], "NEW-1"), "NEW-1")
    assert got["status"] == "exists" and got["client_id"] == str(client.id) and got["client_code"] == "OLD-1"
    assert "Already there as OLD-1" in got["message"]


async def test_customer_that_exists_under_the_same_code_has_no_message(async_client):
    await existing_customer(async_client, code="OLD-1", name="Acme")
    job = await start(async_client, 1)
    await check(async_client, job["id"], [{"code": "old-1", "name": "Acme"}])
    got = answer(await resolve(async_client, job["id"], "OLD-1"), "OLD-1")
    assert got["status"] == "exists" and got["message"] is None


async def test_row_with_errors_says_so_with_its_line(async_client):
    job = await start(async_client, 1)
    await check(async_client, job["id"], [{"code": "BAD-1", "name": "Bad", "gstin": "NOT-A-GSTIN"}], first_row=9)
    got = answer(await resolve(async_client, job["id"], "BAD-1"), "BAD-1")
    assert got["status"] == "has_errors" and got["row_no"] == 9 and "row 9" in got["message"]


async def test_two_rows_claiming_one_code_is_an_error(async_client):
    job = await start(async_client, 2)
    await check(async_client, job["id"], [{"code": "X-1", "name": "First"}, {"external_ref": "X-1", "code": "Y-1", "name": "Second"}])
    got = answer(await resolve(async_client, job["id"], "X-1"), "X-1")
    assert got["status"] == "has_errors" and "Rows 2 and 3" in got["message"]


async def test_extra_contact_rows_are_the_same_customer_not_a_second_claim(async_client):
    job = await start(async_client, 2)
    await check(async_client, job["id"], [
        {"code": "C-1", "name": "Acme", "contact_name": "Asha", "contact_email": "asha@acme.in"},
        {"code": "C-1", "name": "Acme", "contact_name": "Ben", "contact_email": "ben@acme.in"},
    ])
    got = answer(await resolve(async_client, job["id"], "C-1"), "C-1")
    assert got["status"] == "will_be_added" and got["row_no"] == 2


async def test_after_the_run_the_code_means_the_customer_that_was_made(async_client, db_session):
    job = await start(async_client, 2)
    await check(async_client, job["id"], [{"code": "C-1", "name": "Acme"}, {"code": "BAD", "name": "Bad", "gstin": "nope"}])
    await run(async_client, job["id"], skip_errors=True)
    body = await resolve(async_client, job["id"], "C-1", "BAD")
    created = answer(body, "C-1")
    assert body["import_status"] == "imported"
    assert created["status"] == "exists" and created["client_code"] == "C-1" and created["client_name"] == "Acme"
    assert answer(body, "BAD")["status"] == "has_errors"

    await db_session.execute(delete(Client).where(Client.id == uuid.UUID(created["client_id"])))
    await db_session.commit()
    gone = answer(await resolve(async_client, job["id"], "C-1"), "C-1")
    assert gone["status"] == "unknown" and "no longer there" in gone["message"]


async def test_another_companys_import_answers_like_one_that_does_not_exist(async_client):
    job = await start(async_client, 1)
    await check(async_client, job["id"], [{"code": "C-1", "name": "Acme"}])
    other_org = uuid.uuid4()
    res = await async_client.get(
        f"{INTERNAL}/{job['id']}/resolve", params={"organization_id": str(other_org), "code": ["C-1"]}, headers=HEADERS
    )
    missing = await async_client.get(
        f"{INTERNAL}/{uuid.uuid4()}/resolve", params={"organization_id": str(other_org), "code": ["C-1"]}, headers=HEADERS
    )
    assert res.status_code == missing.status_code == 404
    assert res.json()["detail"]["code"] == missing.json()["detail"]["code"] == "CLIENT_IMPORT_NOT_FOUND"


async def test_it_needs_the_internal_token(async_client):
    job = await start(async_client, 1)
    params = {"organization_id": str(TEST_ORG_ID), "code": ["C-1"]}
    assert (await async_client.get(f"{INTERNAL}/{job['id']}/resolve", params=params)).status_code == 403
    assert (await async_client.get(f"{INTERNAL}/{job['id']}/resolve", params=params, headers={"X-FBOS-Internal-Token": "no"})).status_code == 403


async def test_at_most_200_codes_a_call(async_client):
    job = await start(async_client, 1)
    ok = await async_client.get(
        f"{INTERNAL}/{job['id']}/resolve", params={"organization_id": str(TEST_ORG_ID), "code": [f"C-{i}" for i in range(200)]}, headers=HEADERS
    )
    too_many = await async_client.get(
        f"{INTERNAL}/{job['id']}/resolve", params={"organization_id": str(TEST_ORG_ID), "code": [f"C-{i}" for i in range(201)]}, headers=HEADERS
    )
    assert ok.status_code == 200 and len(ok.json()["data"]) == 200
    assert too_many.status_code == 422


async def test_no_codes_still_tells_whether_the_import_ran(async_client):
    job = await start(async_client, 1)
    assert (await resolve(async_client, job["id"]))["import_status"] == "checking"
    await check(async_client, job["id"], [{"code": "C-1", "name": "Acme"}])
    await run(async_client, job["id"])
    assert (await resolve(async_client, job["id"]))["import_status"] == "imported"


@pytest.mark.parametrize(
    "how, row",
    [
        ("code", {"code": "old-1", "name": "acme PVT ltd"}),
        ("gstin", {"code": "NEW-1", "name": "Another Name Entirely", "gstin": GSTIN}),
        ("name", {"code": "NEW-1", "name": "  ACME   pvt ltd "}),
    ],
)
async def test_a_customer_that_already_exists_is_skipped_unchanged_and_its_code_still_means_it(async_client, db_session, how, row):
    """The user's rule: same code, GSTIN or exact name -> skipped, saved details untouched, the code names the existing customer."""
    await existing_customer(async_client, code="OLD-1", name="Acme Pvt Ltd", gstin=GSTIN)
    before = (await db_session.execute(Client.__table__.select().where(Client.organization_id == TEST_ORG_ID))).one()

    job = await start(async_client, 1)
    checked = await check(async_client, job["id"], [row])
    assert checked["rows"][0]["action"] == "skip" and checked["rows"][0]["errors"] == []
    asked = row["code"]
    planned = answer(await resolve(async_client, job["id"], asked), asked)
    assert planned["status"] == "exists" and planned["client_id"] == str(before.id) and planned["client_code"] == "OLD-1"

    done = await run(async_client, job["id"])
    assert (done["created"], done["updated"], done["skipped"]) == (0, 0, 1)
    after = (await db_session.execute(Client.__table__.select().where(Client.organization_id == TEST_ORG_ID))).all()
    assert len(after) == 1 and after[0] == before  # one customer, every saved detail as it was
    ran = answer(await resolve(async_client, job["id"], asked), asked)
    assert ran["status"] == "exists" and ran["client_id"] == str(before.id), how


async def test_a_known_code_with_a_different_name_stays_an_error_never_a_guess(async_client):
    """Existing rule kept: a code that points to one customer while the name is another's is not silently skipped."""
    await existing_customer(async_client, code="OLD-1", name="Acme Pvt Ltd")
    job = await start(async_client, 1)
    row = (await check(async_client, job["id"], [{"code": "OLD-1", "name": "A Different Name"}]))["rows"][0]
    assert row["action"] == "error"
    assert "this row has a different name" in row["errors"][0]["message"]
    assert answer(await resolve(async_client, job["id"], "OLD-1"), "OLD-1")["status"] == "has_errors"


async def test_a_later_row_that_clashes_with_the_customer_above_is_an_error_not_an_unknown_code(async_client):
    job = await start(async_client, 2)
    rows = [{"code": "C-1", "name": "Acme", "gstin": GSTIN}, {"code": "C-2", "name": "Beta", "gstin": GSTIN}]
    await check(async_client, job["id"], rows)
    got = answer(await resolve(async_client, job["id"], "C-2"), "C-2")
    assert got["status"] == "has_errors" and got["row_no"] == 3
