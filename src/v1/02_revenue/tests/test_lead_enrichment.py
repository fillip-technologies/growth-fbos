"""
Tests for Part E: enriching leads with Apollo (`lead_enrichments`, preview, enrich, mobile polling,
background pass, permissions, multi-company isolation, and migration up/down/up).
"""

import asyncio
from datetime import datetime, timedelta, timezone
import uuid

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
import httpx
import pytest
from sqlalchemy import create_engine, event, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from database.base import Base
from dependencies import get_actor
from main import app
import models  # noqa: F401
from models.lead import Lead, LeadEnrichment, LeadEvent
from models.prospect import ProspectCreditUse, ProspectProviderKey
from services import lead_enrichment
from services.crypto import encrypt_key
from services.identity_client import Actor
from services.provider_clients import ProviderHttp
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.prospect_helpers import (  # noqa: F401 (fixtures)
    BASE,
    OTHER_ORG,
    apollo,
    json_response,
    match_body,
    prospecting_on,
    set_limit,
)
from tests.test_lead_ownership import ASHA, VIK, _lead, act_as
from tests.test_migrations import DATA_FILE_REV, LEAD_ENRICH_REV, _alembic_config, _run

pytestmark = pytest.mark.asyncio

READER = frozenset({"revenue.lead.read"})
WRITER = frozenset({"revenue.lead.read", "revenue.lead.write"})
SPENDER = WRITER | {"revenue.prospect.read", "revenue.prospect.write", "revenue.prospect.spend_credits"}
MOBILE_REVEALER = SPENDER | {"revenue.prospect.reveal_mobile"}


def _detail(res) -> dict:
    return res.json()["detail"]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def act_in_org(user_id: uuid.UUID, org_id: uuid.UUID, permissions: frozenset[str] = MOBILE_REVEALER) -> None:
    async def actor() -> Actor:
        return Actor(user_id=user_id, organization_id=org_id, user_type="employee", name=str(user_id), permissions=permissions)

    app.dependency_overrides[get_actor] = actor


async def _uses(db_session: AsyncSession, org_id: uuid.UUID = TEST_ORG_ID) -> list[ProspectCreditUse]:
    db_session.expire_all()
    return list(
        (
            await db_session.execute(
                select(ProspectCreditUse)
                .where(ProspectCreditUse.organization_id == org_id)
                .order_by(ProspectCreditUse.created_at)
            )
        ).scalars()
    )


async def _save_key(db: AsyncSession, org_id: uuid.UUID, key: str) -> None:
    row = (
        await db.execute(
            select(ProspectProviderKey).where(
                ProspectProviderKey.organization_id == org_id, ProspectProviderKey.provider == "apollo"
            )
        )
    ).scalars().first()
    if row is None:
        row = ProspectProviderKey(organization_id=org_id, provider="apollo")
        db.add(row)
    row.key_encrypted = encrypt_key(org_id, "apollo", key)
    row.last4 = key[-4:]
    await db.commit()


# ---------------------------------------------------------------- skip reasons (preview + call agree)


async def test_every_skip_reason_in_preview_and_enrich_call(async_client, apollo, db_session):
    act_as(TEST_USER_ID, MOBILE_REVEALER | {"revenue.lead.assign"})
    # 3. not_allowed (owned by ASHA, actor will be VIK)
    not_allowed = await _lead(async_client, contact_name="Priya", company_name="Co", owner_user_id=str(ASHA))
    act_as(VIK, MOBILE_REVEALER)

    # 1. eligible (by email)
    eligible = await _lead(async_client, contact_name="Asha Rao", contact_email="asha@ok.example")
    # 2. not_found
    missing_id = str(uuid.uuid4())
    # 4. closed: qualified, converted, disqualified
    qualified = await _lead(async_client, contact_name="Q", company_name="Co")
    converted = await _lead(async_client, contact_name="C", company_name="Co")
    disqualified = await _lead(async_client, contact_name="D", company_name="Co")
    for lid, st in ((qualified["id"], "qualified"), (converted["id"], "converted"), (disqualified["id"], "disqualified")):
        row = await db_session.get(Lead, uuid.UUID(lid))
        row.status = st
    # 5. already_enriched (settled email use with spent > 0)
    already = await _lead(async_client, contact_name="A", company_name="Co")
    db_session.add(ProspectCreditUse(
        organization_id=TEST_ORG_ID, provider="apollo", month="2026-12", kind="email",
        reserved=1, spent=1, lead_id=uuid.UUID(already["id"]), actor_user_id=VIK, status="settled",
    ))
    # 6. in_progress (open reserved mobile use)
    in_prog = await _lead(async_client, contact_name="I", company_name="Co")
    db_session.add(ProspectCreditUse(
        organization_id=TEST_ORG_ID, provider="apollo", month="2026-12", kind="mobile",
        reserved=9, spent=0, lead_id=uuid.UUID(in_prog["id"]), actor_user_id=VIK, status="reserved",
    ))
    # 7. needs_details (no email, and no company/website)
    needs_details = await _lead(async_client, contact_name="Only Name", company_name=None)
    # 8. country_blocked (DE starts blocked)
    blocked = await _lead(async_client, contact_name="Hans", company_name="Berlin GmbH", attributes={"country": "DE"})
    # 9. do_not_contact
    dnc = await _lead(async_client, contact_name="Stop", contact_email="stop@dnc.example")
    act_as(TEST_USER_ID, MOBILE_REVEALER | {"revenue.prospect.manage"})
    await async_client.post(f"{BASE}/prospects/do-not-contact", json={"email": "stop@dnc.example"})
    act_as(VIK, MOBILE_REVEALER)
    await db_session.commit()

    all_ids = [
        eligible["id"], missing_id, not_allowed["id"], qualified["id"], converted["id"],
        disqualified["id"], already["id"], in_prog["id"], needs_details["id"], blocked["id"], dnc["id"],
    ]
    preview = await async_client.post(f"{BASE}/leads/enrichment-preview", json={"lead_ids": all_ids, "mobile": False})
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["eligible"] == [eligible["id"]]
    assert body["max_credits"] == 1
    assert body["limit"] == 1000
    assert body["remaining"] == 1000 - 1 - 9
    reasons = {item["lead_id"]: item["reason"] for item in body["skipped"]}
    assert reasons == {
        missing_id: "not_found",
        not_allowed["id"]: "not_allowed",
        qualified["id"]: "closed",
        converted["id"]: "closed",
        disqualified["id"]: "closed",
        already["id"]: "already_enriched",
        in_prog["id"]: "in_progress",
        needs_details["id"]: "needs_details",
        blocked["id"]: "country_blocked",
        dnc["id"]: "do_not_contact",
    }

    # Same outcomes on single-lead /enrich call, with zero Apollo calls for skipped leads.
    assert (await async_client.post(f"{BASE}/leads/{missing_id}/enrich", json={})).status_code == 404
    assert _detail(await async_client.post(f"{BASE}/leads/{not_allowed['id']}/enrich", json={}))["code"] == "NOT_LEAD_OWNER"
    assert _detail(await async_client.post(f"{BASE}/leads/{qualified['id']}/enrich", json={}))["code"] == "LEAD_DETAILS_FROZEN"
    assert _detail(await async_client.post(f"{BASE}/leads/{converted['id']}/enrich", json={}))["code"] == "LEAD_DETAILS_FROZEN"
    assert _detail(await async_client.post(f"{BASE}/leads/{disqualified['id']}/enrich", json={}))["code"] == "INVALID_STATE_TRANSITION"
    already_res = await async_client.post(f"{BASE}/leads/{already['id']}/enrich", json={})
    assert already_res.status_code == 200 and already_res.json()["already_enriched"] is True and already_res.json()["credits_spent"] == 0
    assert _detail(await async_client.post(f"{BASE}/leads/{in_prog['id']}/enrich", json={}))["code"] == "REVEAL_IN_PROGRESS"
    assert _detail(await async_client.post(f"{BASE}/leads/{needs_details['id']}/enrich", json={}))["code"] == "FIND_CONTACT_NEEDS_DETAILS"
    assert _detail(await async_client.post(f"{BASE}/leads/{blocked['id']}/enrich", json={}))["code"] == "COUNTRY_BLOCKED"
    assert _detail(await async_client.post(f"{BASE}/leads/{dnc['id']}/enrich", json={}))["code"] == "DO_NOT_CONTACT"
    assert apollo.calls == []


async def test_preview_uses_a_constant_number_of_queries(async_client, test_engine):
    ids_small = [
        (await _lead(async_client, contact_name=f"P{i}", company_name=f"Co{i}", contact_email=f"p{i}@co{i}.example"))["id"]
        for i in range(2)
    ]
    ids_large = ids_small + [
        (await _lead(async_client, contact_name=f"Q{i}", company_name=f"Org{i}", contact_email=f"q{i}@org{i}.example"))["id"]
        for i in range(15)
    ]

    def count_queries(engine):
        counter = {"n": 0}

        def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("SELECT"):
                counter["n"] += 1

        event.listen(engine.sync_engine, "before_cursor_execute", before_cursor_execute)
        return counter, lambda: event.remove(engine.sync_engine, "before_cursor_execute", before_cursor_execute)

    c1, stop1 = count_queries(test_engine)
    try:
        r1 = await async_client.post(f"{BASE}/leads/enrichment-preview", json={"lead_ids": ids_small})
        assert r1.status_code == 200
    finally:
        stop1()
    c2, stop2 = count_queries(test_engine)
    try:
        r2 = await async_client.post(f"{BASE}/leads/enrichment-preview", json={"lead_ids": ids_large})
        assert r2.status_code == 200
    finally:
        stop2()
    assert c2["n"] == c1["n"]


# ---------------------------------------------------------------- lookup, blanks only, extras, events


async def test_enrich_by_email_and_by_name_and_existing_match_person_unchanged(async_client, apollo, db_session):
    # By email (even without company or website), with no transaction open during the Apollo call
    by_email = await _lead(async_client, contact_name="Asha Rao", contact_email="asha@acme.example", company_name=None)
    seen_tx = {}
    apollo.during = lambda req: seen_tx.__setitem__("in_tx", db_session.in_transaction())
    apollo.script("match", json_response(match_body(country="India", email="asha@acme.example")))
    res = await async_client.post(f"{BASE}/leads/{by_email['id']}/enrich", json={})
    apollo.during = None
    assert seen_tx["in_tx"] is False
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["found"] is True and body["credits_spent"] == 1
    assert body["filled"] == ["company_name"]
    assert body["lead"]["company_name"] == "Acme Traders Pvt Ltd"
    assert body["lead"]["version"] == by_email["version"] + 1
    params = dict(apollo.calls[0].url.params)
    assert params["email"] == "asha@acme.example"
    assert body["enrichment"] is not None
    assert body["enrichment"]["title"] == "Founder"
    assert body["enrichment"]["industry"] == "retail"
    assert body["enrichment"]["employee_count"] == 40
    assert body["enrichment"]["website"] == "http://www.acme.example"
    assert body["enrichment"]["city"] == "Pune"
    assert body["enrichment"]["region"] == "Maharashtra"
    assert body["enrichment"]["country"] == "IN"
    assert body["enrichment"]["email_status"] == "verified"

    events = (await async_client.get(f"{BASE}/leads/{by_email['id']}/events")).json()
    assert events[-1]["event"] == "enriched"
    assert events[-1]["changes"]["company_name"] == {"from": None, "to": "Acme Traders Pvt Ltd"}
    assert events[-1]["changes"]["title"] == {"from": None, "to": "Founder"}
    assert events[-1]["changes"]["employee_count"] == {"from": None, "to": "40"}

    # By name + company (no email sent)
    by_name = await _lead(async_client, contact_name="Ravi Kumar", company_name="Beta Co")
    apollo.script("match", json_response(match_body(country="India", name="Ravi Kumar", email="ravi@beta.example")))
    res2 = await async_client.post(f"{BASE}/leads/{by_name['id']}/enrich", json={})
    assert res2.status_code == 200
    params2 = dict(apollo.calls[1].url.params)
    assert "email" not in params2
    assert (params2["first_name"], params2["last_name"], params2["organization_name"]) == ("Ravi", "Kumar", "Beta Co")

    # Direct match_person caller without email sends no email param
    apollo.script("match", json_response(match_body()))
    await apollo.client.match_person(apollo_id="ap-1", organization_name="Acme")
    assert "email" not in dict(apollo.calls[2].url.params)


async def test_blanks_only_event_on_extras_only_version_only_on_lead_change_and_no_empty_overwrite(
    async_client, apollo, db_session
):
    # Lead already has contact_name, contact_email, and company_name: only extra details change.
    lead = await _lead(
        async_client,
        contact_name="My Typed Name",
        contact_email="typed@acme.example",
        company_name="My Typed Co",
    )
    # Seed an enrichment row with a stored city that Apollo will return empty for.
    db_session.add(LeadEnrichment(
        organization_id=TEST_ORG_ID, lead_id=uuid.UUID(lead["id"]), city="Existing City", enriched_at=_utcnow()
    ))
    await db_session.commit()

    body_data = match_body(country="India", name="Apollo Name", email="apollo@acme.example", city="")
    body_data["person"]["linkedin_url"] = "https://linkedin.com/in/asha"
    apollo.script("match", json_response(body_data))

    res = await async_client.post(f"{BASE}/leads/{lead['id']}/enrich", json={})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["filled"] == []
    assert data["lead"]["contact_name"] == "My Typed Name"
    assert data["lead"]["contact_email"] == "typed@acme.example"
    assert data["lead"]["company_name"] == "My Typed Co"
    # Lead version did NOT change because no lead column changed.
    assert data["lead"]["version"] == lead["version"]
    # Stored city was NOT replaced by empty string.
    assert data["enrichment"]["city"] == "Existing City"
    assert data["enrichment"]["linkedin_url"] == "https://linkedin.com/in/asha"
    # Event `enriched` WAS written for the extra details.
    events = (await async_client.get(f"{BASE}/leads/{lead['id']}/events")).json()
    assert events[-1]["event"] == "enriched"
    assert "title" in events[-1]["changes"]
    assert "city" not in events[-1]["changes"]


# ---------------------------------------------------------------- never paid twice + mobile rules


async def test_never_paid_twice_including_after_find_contact_and_mobile_rules(async_client, apollo, db_session):
    # Lead looked up with find-contact also stores extras and blocks a second email enrich.
    lead = await _lead(async_client, contact_name="Asha Rao", company_name="Acme")
    apollo.script("match", json_response(match_body(country="India", email="asha@acme.example")))
    fc = await async_client.post(f"{BASE}/leads/{lead['id']}/find-contact")
    assert fc.status_code == 200 and fc.json()["credits_spent"] == 1
    enr = (await async_client.get(f"{BASE}/leads/{lead['id']}/enrichment")).json()
    assert enr is not None and enr["title"] == "Founder" and enr["country"] == "IN"

    # Email enrich after find-contact -> already_enriched, 0 calls
    again = await async_client.post(f"{BASE}/leads/{lead['id']}/enrich", json={"mobile": False})
    assert again.status_code == 200 and again.json()["already_enriched"] is True
    assert apollo.count("match") == 1

    # Mobile enrich IS allowed after a paid email lookup (lead has no phone).
    apollo.script("match", json_response(match_body(country="India", phone_status="pending", request_id="req-m1")))
    mob = await async_client.post(f"{BASE}/leads/{lead['id']}/enrich", json={"mobile": True})
    assert mob.status_code == 200 and mob.json()["phone_status"] == "pending"
    assert apollo.count("match") == 2

    # While pending, preview says in_progress and neither email nor mobile can call again.
    prev = (await async_client.post(f"{BASE}/leads/enrichment-preview", json={"lead_ids": [lead["id"]], "mobile": True})).json()
    assert prev["skipped"] == [{"lead_id": lead["id"], "reason": "in_progress"}]

    # Poll reveals the mobile and settles 9 credits.
    apollo.script("poll", json_response({"webhook_result": {"people": [{"phone_numbers": [{"sanitized_number": "+919876543210", "type_cd": "mobile"}]}]}}))
    polled = await async_client.post(f"{BASE}/leads/{lead['id']}/enrich/poll")
    assert polled.status_code == 200
    assert polled.json()["phone_status"] == "revealed"
    assert polled.json()["credits_spent"] == 9
    assert polled.json()["filled"] == ["contact_phone"]
    assert polled.json()["lead"]["contact_phone"] == "+919876543210"

    # Now mobile is already enriched.
    mob_again = await async_client.post(f"{BASE}/leads/{lead['id']}/enrich", json={"mobile": True})
    assert mob_again.json()["already_enriched"] is True and apollo.count("match") == 2

    # A paid mobile lookup alone also counts as the email lookup.
    lead2 = await _lead(async_client, contact_name="Ravi", company_name="Beta")
    apollo.script("match", json_response(match_body(country="India", phone_status="pending", request_id="req-m2")))
    await async_client.post(f"{BASE}/leads/{lead2['id']}/enrich", json={"mobile": True})
    apollo.script("poll", json_response({"webhook_result": {"people": [{"phone_numbers": [{"sanitized_number": "+919811112222", "type_cd": "mobile"}]}]}}))
    await async_client.post(f"{BASE}/leads/{lead2['id']}/enrich/poll")
    email_after = await async_client.post(f"{BASE}/leads/{lead2['id']}/enrich", json={"mobile": False})
    assert email_after.json()["already_enriched"] is True

    # If mobile is asked but lead already has a phone, do the ordinary 1-credit lookup (or already_enriched).
    with_phone = await _lead(async_client, contact_name="Sita", company_name="Gamma", contact_phone="+919900001111")
    prev_phone = (await async_client.post(f"{BASE}/leads/enrichment-preview", json={"lead_ids": [with_phone["id"]], "mobile": True})).json()
    assert prev_phone["eligible"] == [with_phone["id"]] and prev_phone["max_credits"] == 1
    apollo.script("match", json_response(match_body(country="India", email="sita@gamma.example")))
    res_phone = await async_client.post(f"{BASE}/leads/{with_phone['id']}/enrich", json={"mobile": True})
    assert res_phone.status_code == 200 and res_phone.json()["credits_spent"] == 1
    assert "reveal_phone_number" not in dict(apollo.calls[-1].url.params)
    res_phone_again = await async_client.post(f"{BASE}/leads/{with_phone['id']}/enrich", json={"mobile": True})
    assert res_phone_again.json()["already_enriched"] is True


async def test_simultaneous_enrich_calls_only_call_apollo_once(async_client, apollo, test_engine):
    lead = await _lead(async_client, contact_name="Asha", company_name="Acme")
    lead_id = uuid.UUID(lead["id"])
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_during(request: httpx.Request) -> None:
        entered.set()
        await release.wait()

    apollo.during = slow_during
    apollo.script("match", json_response(match_body(country="India")))

    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    actor = Actor(
        user_id=TEST_USER_ID, organization_id=TEST_ORG_ID, user_type="employee",
        name="Tester", permissions=MOBILE_REVEALER,
    )

    async def call_one():
        async with factory() as s:
            return await lead_enrichment.enrich_lead(s, TEST_ORG_ID, lead_id, actor, apollo.client, mobile=False)

    first = asyncio.create_task(call_one())
    await entered.wait()
    with pytest.raises(Exception) as exc_info:
        await call_one()
    assert getattr(exc_info.value, "code", None) == "REVEAL_IN_PROGRESS"
    release.set()
    result = await first
    apollo.during = None
    assert result.credits_spent == 1
    assert apollo.count("match") == 1


# ---------------------------------------------------------------- mobile states


async def test_mobile_not_found_gone_withheld_and_changed_while_waiting(async_client, apollo, db_session):
    # not_found (poll returns no numbers -> settles 1 credit)
    l1 = await _lead(async_client, contact_name="N1", company_name="Co1")
    apollo.script("match", json_response(match_body(country="India", phone_status="pending", request_id="r-nf")))
    await async_client.post(f"{BASE}/leads/{l1['id']}/enrich", json={"mobile": True})
    apollo.script("poll", json_response({"webhook_result": {"people": []}}))
    p1 = await async_client.post(f"{BASE}/leads/{l1['id']}/enrich/poll")
    assert p1.json()["phone_status"] == "not_found" and p1.json()["credits_spent"] == 1

    # gone (poll returns 410 -> phone_status=failed, hold stays reserved)
    l2 = await _lead(async_client, contact_name="N2", company_name="Co2")
    apollo.script("match", json_response(match_body(country="India", phone_status="pending", request_id="r-gone")))
    await async_client.post(f"{BASE}/leads/{l2['id']}/enrich", json={"mobile": True})
    apollo.script("poll", httpx.Response(410))
    p2 = await async_client.post(f"{BASE}/leads/{l2['id']}/enrich/poll")
    assert p2.json()["phone_status"] == "failed"
    open_l2 = [u for u in await _uses(db_session) if u.lead_id == uuid.UUID(l2["id"])]
    assert len(open_l2) == 1 and open_l2[0].status == "reserved" and open_l2[0].reserved == 9

    # withheld by DNC
    l3 = await _lead(async_client, contact_name="N3", company_name="Co3")
    await async_client.post(f"{BASE}/prospects/do-not-contact", json={"phone": "+919999988888"})
    apollo.script("match", json_response(match_body(country="India", phone_status="pending", request_id="r-dnc")))
    await async_client.post(f"{BASE}/leads/{l3['id']}/enrich", json={"mobile": True})
    apollo.script("poll", json_response({"webhook_result": {"people": [{"phone_numbers": [{"sanitized_number": "+919999988888", "type_cd": "mobile"}]}]}}))
    p3 = await async_client.post(f"{BASE}/leads/{l3['id']}/enrich/poll")
    assert p3.json()["phone_status"] == "withheld"
    assert p3.json()["credits_spent"] == 9
    assert p3.json()["not_stored"] == [{"field": "phone", "reason": "do_not_contact"}]
    assert p3.json()["lead"]["contact_phone"] is None

    # lead got a phone while waiting -> settles 9, does NOT overwrite
    l4 = await _lead(async_client, contact_name="N4", company_name="Co4")
    apollo.script("match", json_response(match_body(country="India", phone_status="pending", request_id="r-got")))
    await async_client.post(f"{BASE}/leads/{l4['id']}/enrich", json={"mobile": True})
    row4 = await db_session.get(Lead, uuid.UUID(l4["id"]))
    row4.contact_phone = "+919000000001"
    await db_session.commit()
    apollo.script("poll", json_response({"webhook_result": {"people": [{"phone_numbers": [{"sanitized_number": "+919000000002", "type_cd": "mobile"}]}]}}))
    p4 = await async_client.post(f"{BASE}/leads/{l4['id']}/enrich/poll")
    assert p4.json()["credits_spent"] == 9 and p4.json()["filled"] == []
    assert p4.json()["lead"]["contact_phone"] == "+919000000001"

    # lead closed while waiting -> settles 9, does NOT overwrite
    l5 = await _lead(async_client, contact_name="N5", company_name="Co5")
    apollo.script("match", json_response(match_body(country="India", phone_status="pending", request_id="r-closed")))
    await async_client.post(f"{BASE}/leads/{l5['id']}/enrich", json={"mobile": True})
    row5 = await db_session.get(Lead, uuid.UUID(l5["id"]))
    row5.status = "qualified"
    await db_session.commit()
    apollo.script("poll", json_response({"webhook_result": {"people": [{"phone_numbers": [{"sanitized_number": "+919000000003", "type_cd": "mobile"}]}]}}))
    p5 = await async_client.post(f"{BASE}/leads/{l5['id']}/enrich/poll")
    assert p5.json()["credits_spent"] == 9 and p5.json()["filled"] == []
    assert p5.json()["lead"]["contact_phone"] is None

    # pending poll keeps phone_status pending
    l6 = await _lead(async_client, contact_name="N6", company_name="Co6")
    apollo.script("match", json_response(match_body(country="India", phone_status="pending", request_id="r-wait")))
    await async_client.post(f"{BASE}/leads/{l6['id']}/enrich", json={"mobile": True})
    apollo.script("poll", httpx.Response(404, json={"error_code": "result_pending", "retry_after_seconds": 7}))
    p6 = await async_client.post(f"{BASE}/leads/{l6['id']}/enrich/poll")
    assert p6.json()["phone_status"] == "pending" and p6.json()["retry_after_seconds"] == 7


# ---------------------------------------------------------------- country rules (call_only & blocked)


async def test_call_only_and_blocked_including_when_only_apollo_shows_country(async_client, apollo, db_session):
    act_as(TEST_USER_ID, MOBILE_REVEALER | {"revenue.prospect.manage"})
    await async_client.put(f"{BASE}/prospects/country-rules/FR", json={"rule": "call_only"})

    # call_only known upfront: STILL looked up, email NOT stored, person+company extras ARE stored
    fr = await _lead(async_client, contact_name="Marie", company_name="Paris Co", attributes={"country": "FR"})
    prev = (await async_client.post(f"{BASE}/leads/enrichment-preview", json={"lead_ids": [fr["id"]]})).json()
    assert prev["eligible"] == [fr["id"]]
    fr_body = match_body(country="France", email="marie@paris.example", city="Paris", state="Ile-de-France")
    fr_body["person"]["linkedin_url"] = "https://linkedin.com/in/marie"
    apollo.script("match", json_response(fr_body))
    res_fr = await async_client.post(f"{BASE}/leads/{fr['id']}/enrich", json={})
    assert res_fr.status_code == 200
    assert res_fr.json()["lead"]["contact_email"] is None
    assert res_fr.json()["not_stored"] == [{"field": "email", "reason": "country_rule"}]
    fr_enr = res_fr.json()["enrichment"]
    assert fr_enr["title"] == "Founder"
    assert fr_enr["linkedin_url"] == "https://linkedin.com/in/marie"
    assert fr_enr["city"] == "Paris"
    assert fr_enr["region"] == "Ile-de-France"
    assert fr_enr["email_status"] == "verified"
    assert fr_enr["industry"] == "retail"
    assert fr_enr["country"] == "FR"

    # blocked only revealed by Apollo's answer on enrich: NO name, email, phone, or person extras stored;
    # existing email means not_stored does NOT report 'email'.
    unknown = await _lead(async_client, contact_name="Hans", company_name="DACH Co")
    row = await db_session.get(Lead, uuid.UUID(unknown["id"]))
    row.contact_name = None
    row.contact_email = "info@dach.example"
    row.attributes = {"prospect": {"website": "https://dach.example"}}
    await db_session.commit()
    de_body = match_body(
        country="Germany", name="Hans Mueller", email="hans@dach.example",
        city="Berlin", state="Berlin", phone_status="pending", request_id="r-de",
    )
    de_body["person"]["linkedin_url"] = "https://linkedin.com/in/hans"
    apollo.script("match", json_response(de_body))
    res_de = await async_client.post(f"{BASE}/leads/{unknown['id']}/enrich", json={"mobile": True})
    assert res_de.status_code == 200
    assert res_de.json()["lead"]["contact_name"] is None
    assert res_de.json()["lead"]["contact_email"] == "info@dach.example"
    assert res_de.json()["not_stored"] == []
    de_enr = res_de.json()["enrichment"]
    assert de_enr["title"] is None
    assert de_enr["linkedin_url"] is None
    assert de_enr["city"] is None
    assert de_enr["region"] is None
    assert de_enr["email_status"] is None
    assert de_enr["country"] == "DE"
    assert de_enr["industry"] == "retail"
    assert de_enr["employee_count"] == 40
    assert de_enr["website"] == "http://www.acme.example"
    assert de_enr["enriched_at"] is not None
    assert de_enr["enriched_by"] == str(TEST_USER_ID)
    # Polling the mobile also withholds phone because DE is blocked
    apollo.script("poll", json_response({"webhook_result": {"people": [{"phone_numbers": [{"sanitized_number": "+49301234567", "type_cd": "mobile"}]}]}}))
    p_de = await async_client.post(f"{BASE}/leads/{unknown['id']}/enrich/poll")
    assert p_de.json()["phone_status"] == "withheld"
    assert p_de.json()["lead"]["contact_phone"] is None
    assert p_de.json()["not_stored"] == [{"field": "phone", "reason": "country_rule"}]

    # blocked only revealed by Apollo's answer on find-contact: NO person extras stored either
    fc_de = await _lead(async_client, contact_name="Greta", company_name="Munich GmbH")
    fc_body = match_body(country="Germany", name="Greta", email="greta@munich.example", city="Munich", state="Bavaria")
    fc_body["person"]["linkedin_url"] = "https://linkedin.com/in/greta"
    apollo.script("match", json_response(fc_body))
    fc_res = await async_client.post(f"{BASE}/leads/{fc_de['id']}/find-contact")
    assert fc_res.status_code == 200
    assert fc_res.json()["not_filled_reason"] == "country_rule"
    assert fc_res.json()["lead"]["contact_email"] is None
    fc_enr = (await async_client.get(f"{BASE}/leads/{fc_de['id']}/enrichment")).json()
    assert fc_enr["title"] is None
    assert fc_enr["linkedin_url"] is None
    assert fc_enr["city"] is None
    assert fc_enr["region"] is None
    assert fc_enr["email_status"] is None
    assert fc_enr["country"] == "DE"
    assert fc_enr["industry"] == "retail"
    assert fc_enr["employee_count"] == 40
    assert fc_enr["website"] == "http://www.acme.example"
    assert fc_enr["enriched_at"] is not None
    assert fc_enr["enriched_by"] == str(TEST_USER_ID)


# ---------------------------------------------------------------- Apollo errors & monthly limit


async def test_apollo_errors_with_and_without_known_charge_and_monthly_limit(async_client, apollo, db_session):
    l1 = await _lead(async_client, contact_name="E1", company_name="Co1")
    apollo.script("match", httpx.Response(429, headers={"retry-after": "5"}))
    r1 = await async_client.post(f"{BASE}/leads/{l1['id']}/enrich", json={})
    assert r1.status_code == 429 and _detail(r1)["code"] == "APOLLO_RATE_LIMITED"
    u1 = [u for u in await _uses(db_session) if u.lead_id == uuid.UUID(l1["id"])]
    assert u1[0].status == "released" and u1[0].spent == 0

    l2 = await _lead(async_client, contact_name="E2", company_name="Co2")
    apollo.script("match", httpx.ReadTimeout("slow"))
    r2 = await async_client.post(f"{BASE}/leads/{l2['id']}/enrich", json={})
    assert r2.status_code == 504 and _detail(r2)["code"] == "APOLLO_TIMEOUT"
    u2 = [u for u in await _uses(db_session) if u.lead_id == uuid.UUID(l2["id"])]
    assert u2[0].status == "reserved"
    # Kept held, so retry is blocked as in_progress
    r2_retry = await async_client.post(f"{BASE}/leads/{l2['id']}/enrich", json={})
    assert r2_retry.status_code == 409 and _detail(r2_retry)["code"] == "REVEAL_IN_PROGRESS"

    # Monthly limit
    await set_limit(db_session, "apollo", 1)  # 1 already held by l2
    l3 = await _lead(async_client, contact_name="E3", company_name="Co3")
    r3 = await async_client.post(f"{BASE}/leads/{l3['id']}/enrich", json={})
    assert r3.status_code == 409 and _detail(r3)["code"] == "CREDIT_LIMIT_REACHED"
    prev = (await async_client.post(f"{BASE}/leads/enrichment-preview", json={"lead_ids": [l3["id"]]})).json()
    assert prev["limit"] == 1 and prev["remaining"] == 0


# ---------------------------------------------------------------- deleted or qualified during call


async def test_lead_deleted_or_qualified_during_call_still_settles(async_client, apollo, db_session, test_engine):
    # Qualified during call
    l1 = await _lead(async_client, contact_name="Q1", company_name="Co1")
    factory = async_sessionmaker(test_engine, expire_on_commit=False)

    async def qualify_during(request: httpx.Request) -> None:
        async with factory() as s:
            row = await s.get(Lead, uuid.UUID(l1["id"]))
            row.status = "qualified"
            await s.commit()

    apollo.during = qualify_during
    apollo.script("match", json_response(match_body(country="India", email="q1@co1.example")))
    r1 = await async_client.post(f"{BASE}/leads/{l1['id']}/enrich", json={})
    assert r1.status_code == 200
    assert r1.json()["credits_spent"] == 1 and r1.json()["filled"] == []
    assert r1.json()["lead"]["contact_email"] is None

    # Deleted during call
    l2 = await _lead(async_client, contact_name="D1", company_name="Co2")

    async def delete_during(request: httpx.Request) -> None:
        async with factory() as s:
            row = await s.get(Lead, uuid.UUID(l2["id"]))
            await s.delete(row)
            await s.commit()

    apollo.during = delete_during
    apollo.script("match", json_response(match_body(country="India")))
    r2 = await async_client.post(f"{BASE}/leads/{l2['id']}/enrich", json={})
    apollo.during = None
    assert r2.status_code == 404
    u2 = [u for u in await _uses(db_session) if u.lead_id == uuid.UUID(l2["id"])]
    assert u2[0].status == "settled" and u2[0].spent == 1


# ---------------------------------------------------------------- two companies apart + background pass


async def test_two_companies_apart_in_preview_calls_and_background_pass(async_client, apollo, db_session, test_engine):
    no_key_org = uuid.UUID("0191f3a2-0088-7088-8088-000000000088")
    act_in_org(TEST_USER_ID, TEST_ORG_ID)
    lead_a = await _lead(async_client, contact_name="Asha", company_name="Alpha")
    act_in_org(TEST_USER_ID, OTHER_ORG)
    lead_b = await _lead(async_client, contact_name="Bob", company_name="Beta")
    act_in_org(TEST_USER_ID, no_key_org)
    lead_c = await _lead(async_client, contact_name="Cara", company_name="Gamma")

    # Org A previewing Org B's lead sees not_found.
    act_in_org(TEST_USER_ID, TEST_ORG_ID)
    prev = (await async_client.post(f"{BASE}/leads/enrichment-preview", json={"lead_ids": [lead_a["id"], lead_b["id"]]})).json()
    assert prev["eligible"] == [lead_a["id"]]
    assert prev["skipped"] == [{"lead_id": lead_b["id"], "reason": "not_found"}]
    assert (await async_client.post(f"{BASE}/leads/{lead_b['id']}/enrich", json={})).status_code == 404
    assert (await async_client.get(f"{BASE}/leads/{lead_b['id']}/enrichment")).status_code == 404

    # Seed pending mobiles older than 5 minutes for all 3 orgs, plus a fresh one for org A.
    old = _utcnow() - timedelta(minutes=10)
    fresh = _utcnow() - timedelta(minutes=1)
    lead_fresh = await _lead(async_client, contact_name="Fresh", company_name="Alpha2")

    await _save_key(db_session, TEST_ORG_ID, "key-company-a-1234")
    await _save_key(db_session, OTHER_ORG, "key-company-b-5678")
    # no_key_org has no key saved!

    for org_id, lid, req_id, ts in (
        (TEST_ORG_ID, lead_a["id"], "req-a", old),
        (OTHER_ORG, lead_b["id"], "req-b", old),
        (no_key_org, lead_c["id"], "req-c", old),
        (TEST_ORG_ID, lead_fresh["id"], "req-fresh", fresh),
    ):
        db_session.add(LeadEnrichment(
            organization_id=org_id, lead_id=uuid.UUID(lid),
            phone_status="pending", phone_request_id=req_id, created_at=ts, updated_at=ts,
        ))
        db_session.add(ProspectCreditUse(
            organization_id=org_id, provider="apollo", month="2026-12", kind="mobile",
            reserved=9, spent=0, lead_id=uuid.UUID(lid), actor_user_id=TEST_USER_ID,
            status="reserved", provider_request_id=req_id,
        ))
    await db_session.commit()

    seen_polls: dict[str, str] = {}

    async def transport_handler(request: httpx.Request) -> httpx.Response:
        req_id = request.url.path.rsplit("/", 1)[-1]
        seen_polls[req_id] = request.headers["x-api-key"]
        if req_id == "req-a":
            return httpx.Response(500)  # failure on org A must NOT stop org B!
        return json_response({"webhook_result": {"people": [{"phone_numbers": [{"sanitized_number": "+919800000009", "type_cd": "mobile"}]}]}})

    poll_http = httpx.AsyncClient(transport=httpx.MockTransport(transport_handler), base_url="https://api.apollo.io")
    provider_http = ProviderHttp(poll_http, poll_http, poll_http, poll_http, poll_http)
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    try:
        polled = await lead_enrichment.poll_pending_mobiles(factory, provider_http)
    finally:
        await poll_http.aclose()

    assert polled == 1  # req-a failed, req-b succeeded, req-c skipped (no key), req-fresh too young
    assert seen_polls == {"req-a": "key-company-a-1234", "req-b": "key-company-b-5678"}

    # Event on lead_b was written with no actor.
    db_session.expire_all()
    ev = (
        await db_session.execute(
            select(LeadEvent).where(LeadEvent.lead_id == uuid.UUID(lead_b["id"]), LeadEvent.event == "enriched")
        )
    ).scalars().one()
    assert ev.actor_user_id is None
    assert ev.changes["contact_phone"]["to"] == "+919800000009"


# ---------------------------------------------------------------- permissions


async def test_permissions_for_reader_writer_and_spender(async_client, apollo):
    lead = await _lead(async_client, contact_name="Asha", company_name="Acme")

    act_as(TEST_USER_ID, READER)
    assert (await async_client.get(f"{BASE}/leads/{lead['id']}/enrichment")).status_code == 200
    assert (await async_client.get(f"{BASE}/leads/{lead['id']}/enrichment")).json() is None
    assert (await async_client.post(f"{BASE}/leads/enrichment-preview", json={"lead_ids": [lead["id"]]})).status_code == 403
    assert (await async_client.post(f"{BASE}/leads/{lead['id']}/enrich", json={})).status_code == 403
    assert (await async_client.post(f"{BASE}/leads/{lead['id']}/enrich/poll")).status_code == 403

    act_as(TEST_USER_ID, SPENDER)
    # Without reveal_mobile, mobile=true is refused on preview, enrich, and poll.
    assert (await async_client.post(f"{BASE}/leads/enrichment-preview", json={"lead_ids": [lead["id"]], "mobile": True})).status_code == 403
    assert (await async_client.post(f"{BASE}/leads/{lead['id']}/enrich", json={"mobile": True})).status_code == 403
    assert (await async_client.post(f"{BASE}/leads/{lead['id']}/enrich/poll")).status_code == 403
    assert apollo.calls == []


# ---------------------------------------------------------------- migration & lead deletion


def test_lead_enrichments_migration_up_down_up(tmp_path):
    config, script = _alembic_config()
    engine = create_engine(f"sqlite:///{tmp_path / 'lead_enrich.db'}")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
        conn.exec_driver_sql(f"INSERT INTO alembic_version (version_num) VALUES ('{LEAD_ENRICH_REV}')")
        assert "lead_enrichments" in set(inspect(conn).get_table_names())

        _run(config, script, conn, lambda rev, ctx: script._downgrade_revs(DATA_FILE_REV, rev), DATA_FILE_REV)
        assert "lead_enrichments" not in set(inspect(conn).get_table_names())

        _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(LEAD_ENRICH_REV, rev), LEAD_ENRICH_REV)
        assert "lead_enrichments" in set(inspect(conn).get_table_names())
        uniques = {u["name"] for u in inspect(conn).get_unique_constraints("lead_enrichments")}
        assert "uq_lead_enrichments_lead_id" in uniques
        context = MigrationContext.configure(conn, opts={"compare_type": False})
        assert compare_metadata(context, Base.metadata) == []

        _run(config, script, conn, lambda rev, ctx: script._downgrade_revs(DATA_FILE_REV, rev), DATA_FILE_REV)
        _run(config, script, conn, lambda rev, ctx: script._upgrade_revs(LEAD_ENRICH_REV, rev), LEAD_ENRICH_REV)
        assert "lead_enrichments" in set(inspect(conn).get_table_names())
    engine.dispose()


async def test_deleting_lead_removes_enrichment_row(async_client, db_session):
    lead = await _lead(async_client, contact_name="Del", company_name="Del Co")
    db_session.add(LeadEnrichment(organization_id=TEST_ORG_ID, lead_id=uuid.UUID(lead["id"]), title="CTO"))
    await db_session.commit()

    impact = (await async_client.get(f"{BASE}/leads/{lead['id']}/deletion-impact")).json()
    assert {r["kind"]: r["count"] for r in impact["deletes"]}["lead_enrichments"] == 1

    res = await async_client.delete(f"{BASE}/leads/{lead['id']}")
    assert res.status_code == 204
    left = (
        await db_session.execute(select(LeadEnrichment).where(LeadEnrichment.lead_id == uuid.UUID(lead["id"])))
    ).scalars().all()
    assert left == []


# ---------------------------------------------------------------- review fixes tests


async def test_not_stored_email_reported_only_when_lead_email_is_blank(async_client, apollo):
    # Lead already has an email; Apollo returns a DNC email -> not_stored must be empty
    with_email = await _lead(async_client, contact_name="A", company_name="Co", contact_email="existing@ok.example")
    await async_client.post(f"{BASE}/prospects/do-not-contact", json={"email": "blocked@dnc.example"})
    apollo.script("match", json_response(match_body(country="India", email="blocked@dnc.example")))
    r1 = await async_client.post(f"{BASE}/leads/{with_email['id']}/enrich", json={})
    assert r1.status_code == 200
    assert r1.json()["not_stored"] == []
    assert r1.json()["lead"]["contact_email"] == "existing@ok.example"

    # Lead has blank email; Apollo returns a DNC email -> not_stored reports email/do_not_contact
    blank_email = await _lead(async_client, contact_name="B", company_name="Co2")
    apollo.script("match", json_response(match_body(country="India", email="blocked@dnc.example")))
    r2 = await async_client.post(f"{BASE}/leads/{blank_email['id']}/enrich", json={})
    assert r2.status_code == 200
    assert r2.json()["not_stored"] == [{"field": "email", "reason": "do_not_contact"}]
    assert r2.json()["lead"]["contact_email"] is None


async def test_enrichment_row_created_with_enriched_at_even_with_no_extra_details(async_client, apollo):
    minimal = {"person": {"id": "ap-min", "name": "No Extras", "match_confidence": "high"}}

    # enrich_lead: found with no extras -> row created with enriched_at & enriched_by
    l1 = await _lead(async_client, contact_name="No Extras", company_name="Plain Co")
    apollo.script("match", json_response(minimal))
    r1 = await async_client.post(f"{BASE}/leads/{l1['id']}/enrich", json={})
    assert r1.status_code == 200 and r1.json()["found"] is True
    e1 = r1.json()["enrichment"]
    assert e1 is not None and e1["enriched_at"] is not None and e1["enriched_by"] == str(TEST_USER_ID)
    assert e1["title"] is None and e1["industry"] is None and e1["country"] is None

    # find_lead_contact: found with no extras -> row created with enriched_at & enriched_by
    l2 = await _lead(async_client, contact_name="No Extras Two", company_name="Plain Co 2")
    apollo.script("match", json_response(minimal))
    r2 = await async_client.post(f"{BASE}/leads/{l2['id']}/find-contact")
    assert r2.status_code == 200 and r2.json()["credits_spent"] == 1
    e2 = (await async_client.get(f"{BASE}/leads/{l2['id']}/enrichment")).json()
    assert e2 is not None and e2["enriched_at"] is not None and e2["enriched_by"] == str(TEST_USER_ID)

    # Not found: NO enrichment row created on either route
    l3 = await _lead(async_client, contact_name="Nobody", company_name="Ghost Co")
    apollo.script("match", json_response({"person": None}))
    r3 = await async_client.post(f"{BASE}/leads/{l3['id']}/enrich", json={})
    assert r3.status_code == 200 and r3.json()["found"] is False and r3.json()["enrichment"] is None
    assert (await async_client.get(f"{BASE}/leads/{l3['id']}/enrichment")).json() is None

    l4 = await _lead(async_client, contact_name="Nobody Two", company_name="Ghost Co 2")
    apollo.script("match", json_response({"person": None}))
    r4 = await async_client.post(f"{BASE}/leads/{l4['id']}/find-contact")
    assert r4.status_code == 200 and r4.json()["credits_spent"] == 0
    assert (await async_client.get(f"{BASE}/leads/{l4['id']}/enrichment")).json() is None


async def test_find_contact_stops_when_mobile_enrichment_is_held(async_client, apollo, db_session):
    lead = await _lead(async_client, contact_name="Held Mobile", company_name="Co")
    db_session.add(ProspectCreditUse(
        organization_id=TEST_ORG_ID, provider="apollo", month="2026-12", kind="mobile",
        reserved=9, spent=0, lead_id=uuid.UUID(lead["id"]), actor_user_id=TEST_USER_ID, status="reserved",
    ))
    await db_session.commit()

    res = await async_client.post(f"{BASE}/leads/{lead['id']}/find-contact")
    assert res.status_code == 200
    assert res.json()["already_searched"] is True
    assert res.json()["credits_spent"] == 0
    assert res.json()["filled"] == []
    assert apollo.calls == []


async def test_poll_pending_mobiles_not_starved_by_nokey_company(async_client, db_session, test_engine):
    no_key_org = uuid.UUID("0191f3a2-0077-7077-8077-000000000077")
    await _save_key(db_session, TEST_ORG_ID, "key-good-org-1234")
    old = _utcnow() - timedelta(minutes=30)
    newer = _utcnow() - timedelta(minutes=10)

    # 5 older rows (> max_per_pass=2) for a company without a key
    for i in range(5):
        act_in_org(TEST_USER_ID, no_key_org)
        l = await _lead(async_client, contact_name=f"NoKey{i}", company_name="NoKeyCo")
        ts = old + timedelta(seconds=i)
        db_session.add(LeadEnrichment(
            organization_id=no_key_org, lead_id=uuid.UUID(l["id"]),
            phone_status="pending", phone_request_id=f"nk-{i}", created_at=ts, updated_at=ts,
        ))
    # 1 newer row for a company WITH a key
    act_in_org(TEST_USER_ID, TEST_ORG_ID)
    good = await _lead(async_client, contact_name="Good", company_name="GoodCo")
    db_session.add(LeadEnrichment(
        organization_id=TEST_ORG_ID, lead_id=uuid.UUID(good["id"]),
        phone_status="pending", phone_request_id="good-1", created_at=newer, updated_at=newer,
    ))
    db_session.add(ProspectCreditUse(
        organization_id=TEST_ORG_ID, provider="apollo", month="2026-12", kind="mobile",
        reserved=9, spent=0, lead_id=uuid.UUID(good["id"]), actor_user_id=TEST_USER_ID,
        status="reserved", provider_request_id="good-1",
    ))
    await db_session.commit()

    seen = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path.rsplit("/", 1)[-1])
        return json_response({"webhook_result": {"people": [{"phone_numbers": [{"sanitized_number": "+919800001111", "type_cd": "mobile"}]}]}})

    poll_http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.apollo.io")
    provider_http = ProviderHttp(poll_http, poll_http, poll_http, poll_http, poll_http)
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    try:
        polled = await lead_enrichment.poll_pending_mobiles(factory, provider_http, max_per_pass=2)
    finally:
        await poll_http.aclose()

    assert polled == 1
    assert seen == ["good-1"]
    db_session.expire_all()
    good_enr = (
        await db_session.execute(select(LeadEnrichment).where(LeadEnrichment.lead_id == uuid.UUID(good["id"])))
    ).scalars().one()
    assert good_enr.phone_status == "revealed"
    # No-key rows were bumped past cutoff so they don't keep blocking the front
    nk_rows = (
        await db_session.execute(select(LeadEnrichment).where(LeadEnrichment.organization_id == no_key_org))
    ).scalars().all()
    assert all(row.updated_at > newer for row in nk_rows)


async def test_poll_pending_mobiles_not_starved_by_staying_pending_rows(async_client, db_session, test_engine):
    await _save_key(db_session, TEST_ORG_ID, "key-org-a-1234")
    await _save_key(db_session, OTHER_ORG, "key-org-b-5678")
    old = _utcnow() - timedelta(minutes=30)
    newer = _utcnow() - timedelta(minutes=10)

    # 5 older rows (> max_per_pass=2) for org A that stay pending
    act_in_org(TEST_USER_ID, TEST_ORG_ID)
    org_a_ids = []
    for i in range(5):
        l = await _lead(async_client, contact_name=f"Wait{i}", company_name="WaitCo")
        org_a_ids.append(uuid.UUID(l["id"]))
        ts = old + timedelta(seconds=i)
        db_session.add(LeadEnrichment(
            organization_id=TEST_ORG_ID, lead_id=uuid.UUID(l["id"]),
            phone_status="pending", phone_request_id=f"wait-{i}", created_at=ts, updated_at=ts,
        ))
    # 1 newer row for org B that resolves immediately
    act_in_org(TEST_USER_ID, OTHER_ORG)
    good = await _lead(async_client, contact_name="Ready", company_name="ReadyCo")
    db_session.add(LeadEnrichment(
        organization_id=OTHER_ORG, lead_id=uuid.UUID(good["id"]),
        phone_status="pending", phone_request_id="ready-1", created_at=newer, updated_at=newer,
    ))
    db_session.add(ProspectCreditUse(
        organization_id=OTHER_ORG, provider="apollo", month="2026-12", kind="mobile",
        reserved=9, spent=0, lead_id=uuid.UUID(good["id"]), actor_user_id=TEST_USER_ID,
        status="reserved", provider_request_id="ready-1",
    ))
    await db_session.commit()

    seen = []

    async def handler(request: httpx.Request) -> httpx.Response:
        req_id = request.url.path.rsplit("/", 1)[-1]
        seen.append(req_id)
        if req_id.startswith("wait-"):
            return httpx.Response(404, json={"error_code": "result_pending", "retry_after_seconds": 10})
        return json_response({"webhook_result": {"people": [{"phone_numbers": [{"sanitized_number": "+919800002222", "type_cd": "mobile"}]}]}})

    poll_http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.apollo.io")
    provider_http = ProviderHttp(poll_http, poll_http, poll_http, poll_http, poll_http)
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    try:
        polled = await lead_enrichment.poll_pending_mobiles(factory, provider_http, max_per_pass=2)
    finally:
        await poll_http.aclose()

    assert polled == 2
    assert "ready-1" in seen
    db_session.expire_all()
    good_enr = (
        await db_session.execute(select(LeadEnrichment).where(LeadEnrichment.lead_id == uuid.UUID(good["id"])))
    ).scalars().one()
    assert good_enr.phone_status == "revealed"
    # The tried pending row from org A was moved behind untouched rows
    wait_0 = (
        await db_session.execute(select(LeadEnrichment).where(LeadEnrichment.lead_id == org_a_ids[0]))
    ).scalars().one()
    assert wait_0.updated_at > newer


async def test_resolve_credit_use_for_leads(async_client, apollo, db_session):
    old = _utcnow() - timedelta(minutes=10)
    act_as(TEST_USER_ID, MOBILE_REVEALER | {"revenue.prospect.manage"})

    # 1. Pending mobile with request_id -> refused with REVEAL_STILL_PENDING
    l_pending = await _lead(async_client, contact_name="Pend", company_name="Co")
    db_session.add(LeadEnrichment(
        organization_id=TEST_ORG_ID, lead_id=uuid.UUID(l_pending["id"]),
        phone_status="pending", phone_request_id="req-wait", created_at=old, updated_at=old,
    ))
    u_pending = ProspectCreditUse(
        organization_id=TEST_ORG_ID, provider="apollo", month="2026-12", kind="mobile",
        reserved=9, spent=0, lead_id=uuid.UUID(l_pending["id"]), actor_user_id=TEST_USER_ID,
        status="reserved", provider_request_id="req-wait", created_at=old, updated_at=old,
    )
    db_session.add(u_pending)
    await db_session.commit()
    r_pend = await async_client.post(f"{BASE}/prospects/credit-uses/{u_pending.id}/resolution", json={"outcome": "not_charged"})
    assert r_pend.status_code == 409 and _detail(r_pend)["code"] == "REVEAL_STILL_PENDING"

    # 2. Failed mobile resolved not_charged -> clears state, can ask mobile again
    l_retry = await _lead(async_client, contact_name="Retry", company_name="Co")
    db_session.add(LeadEnrichment(
        organization_id=TEST_ORG_ID, lead_id=uuid.UUID(l_retry["id"]),
        phone_status="failed", phone_request_id="req-fail-1", phone_block_reason="country_rule",
        created_at=old, updated_at=old,
    ))
    u_retry = ProspectCreditUse(
        organization_id=TEST_ORG_ID, provider="apollo", month="2026-12", kind="mobile",
        reserved=9, spent=0, lead_id=uuid.UUID(l_retry["id"]), actor_user_id=TEST_USER_ID,
        status="reserved", provider_request_id="req-fail-1", created_at=old, updated_at=old,
    )
    db_session.add(u_retry)
    await db_session.commit()
    r_nc = await async_client.post(f"{BASE}/prospects/credit-uses/{u_retry.id}/resolution", json={"outcome": "not_charged"})
    assert r_nc.status_code == 200 and r_nc.json()["status"] == "released"
    db_session.expire_all()
    e_retry = (
        await db_session.execute(select(LeadEnrichment).where(LeadEnrichment.lead_id == uuid.UUID(l_retry["id"])))
    ).scalars().one()
    assert e_retry.phone_status is None and e_retry.phone_request_id is None
    assert e_retry.phone_block_reason is None and e_retry.updated_at > old
    apollo.script("match", json_response(match_body(country="India", phone_status="pending", request_id="req-retry-ok")))
    asked_again = await async_client.post(f"{BASE}/leads/{l_retry['id']}/enrich", json={"mobile": True})
    assert asked_again.status_code == 200 and asked_again.json()["phone_status"] == "pending"

    # 3. Failed mobile resolved charged -> phone_status='not_found', never paid again
    l_chg = await _lead(async_client, contact_name="Charged", company_name="Co")
    db_session.add(LeadEnrichment(
        organization_id=TEST_ORG_ID, lead_id=uuid.UUID(l_chg["id"]),
        phone_status="failed", phone_request_id="req-fail-2", created_at=old, updated_at=old,
    ))
    u_chg = ProspectCreditUse(
        organization_id=TEST_ORG_ID, provider="apollo", month="2026-12", kind="mobile",
        reserved=9, spent=0, lead_id=uuid.UUID(l_chg["id"]), actor_user_id=TEST_USER_ID,
        status="reserved", provider_request_id="req-fail-2", created_at=old, updated_at=old,
    )
    db_session.add(u_chg)
    await db_session.commit()
    r_ch = await async_client.post(f"{BASE}/prospects/credit-uses/{u_chg.id}/resolution", json={"outcome": "charged"})
    assert r_ch.status_code == 200 and r_ch.json()["status"] == "settled" and r_ch.json()["spent"] == 9
    db_session.expire_all()
    e_chg = (
        await db_session.execute(select(LeadEnrichment).where(LeadEnrichment.lead_id == uuid.UUID(l_chg["id"])))
    ).scalars().one()
    assert e_chg.phone_status == "not_found" and e_chg.phone_request_id is None and e_chg.updated_at > old
    again_chg = await async_client.post(f"{BASE}/leads/{l_chg['id']}/enrich", json={"mobile": True})
    assert again_chg.status_code == 200 and again_chg.json()["already_enriched"] is True

    # 4. Email hold resolved charged -> already_enriched; not_charged -> allowed again
    l_em = await _lead(async_client, contact_name="EmailChg", company_name="Co")
    u_em = ProspectCreditUse(
        organization_id=TEST_ORG_ID, provider="apollo", month="2026-12", kind="email",
        reserved=1, spent=0, lead_id=uuid.UUID(l_em["id"]), actor_user_id=TEST_USER_ID,
        status="reserved", created_at=old, updated_at=old,
    )
    db_session.add(u_em)
    await db_session.commit()
    assert (await async_client.post(f"{BASE}/prospects/credit-uses/{u_em.id}/resolution", json={"outcome": "charged"})).status_code == 200
    em_again = await async_client.post(f"{BASE}/leads/{l_em['id']}/enrich", json={"mobile": False})
    assert em_again.status_code == 200 and em_again.json()["already_enriched"] is True

    l_em_nc = await _lead(async_client, contact_name="EmailNc", company_name="Co")
    u_em_nc = ProspectCreditUse(
        organization_id=TEST_ORG_ID, provider="apollo", month="2026-12", kind="email",
        reserved=1, spent=0, lead_id=uuid.UUID(l_em_nc["id"]), actor_user_id=TEST_USER_ID,
        status="reserved", created_at=old, updated_at=old,
    )
    db_session.add(u_em_nc)
    await db_session.commit()
    assert (await async_client.post(f"{BASE}/prospects/credit-uses/{u_em_nc.id}/resolution", json={"outcome": "not_charged"})).status_code == 200
    prev_nc = (await async_client.post(f"{BASE}/leads/enrichment-preview", json={"lead_ids": [l_em_nc["id"]]})).json()
    assert prev_nc["eligible"] == [l_em_nc["id"]]

    # 5. Deleted lead meanwhile (no lead or enrichment row) -> still resolves cleanly
    u_gone = ProspectCreditUse(
        organization_id=TEST_ORG_ID, provider="apollo", month="2026-12", kind="mobile",
        reserved=9, spent=0, lead_id=uuid.uuid4(), actor_user_id=TEST_USER_ID,
        status="reserved", created_at=old, updated_at=old,
    )
    db_session.add(u_gone)
    await db_session.commit()
    r_gone = await async_client.post(f"{BASE}/prospects/credit-uses/{u_gone.id}/resolution", json={"outcome": "not_charged"})
    assert r_gone.status_code == 200 and r_gone.json()["status"] == "released"


async def test_unrecognized_country_with_pending_mobile_withholds_on_route_and_background_pass(
    async_client, apollo, db_session, test_engine
):
    await _save_key(db_session, TEST_ORG_ID, "key-atlantis-1234")
    phone_body = {"webhook_result": {"people": [{"phone_numbers": [{"sanitized_number": "+919876500001", "type_cd": "mobile"}]}]}}

    # Route poll
    l1 = await _lead(async_client, contact_name="Atl1", company_name="Myth Co")
    apollo.script("match", json_response(match_body(country="Atlantis", phone_status="pending", request_id="r-atl-1")))
    r1 = await async_client.post(f"{BASE}/leads/{l1['id']}/enrich", json={"mobile": True})
    assert r1.status_code == 200 and r1.json()["phone_status"] == "pending"
    assert "phone_block_reason" not in r1.json()["enrichment"]
    db_session.expire_all()
    e1 = (
        await db_session.execute(select(LeadEnrichment).where(LeadEnrichment.lead_id == uuid.UUID(l1["id"])))
    ).scalars().one()
    assert e1.country is None and e1.phone_block_reason == "country_rule"

    apollo.script("poll", json_response(phone_body))
    p1 = await async_client.post(f"{BASE}/leads/{l1['id']}/enrich/poll")
    assert p1.status_code == 200
    assert p1.json()["phone_status"] == "withheld"
    assert p1.json()["not_stored"] == [{"field": "phone", "reason": "country_rule"}]
    assert p1.json()["credits_spent"] == 9
    assert p1.json()["lead"]["contact_phone"] is None
    assert "phone_block_reason" not in p1.json()["enrichment"]
    enr_get = (await async_client.get(f"{BASE}/leads/{l1['id']}/enrichment")).json()
    assert "phone_block_reason" not in enr_get

    # Background pass
    l2 = await _lead(async_client, contact_name="Atl2", company_name="Myth Co 2")
    apollo.script("match", json_response(match_body(country="Atlantis", phone_status="pending", request_id="r-atl-2")))
    r2 = await async_client.post(f"{BASE}/leads/{l2['id']}/enrich", json={"mobile": True})
    assert r2.status_code == 200 and r2.json()["phone_status"] == "pending"
    old = _utcnow() - timedelta(minutes=10)
    e2 = (
        await db_session.execute(select(LeadEnrichment).where(LeadEnrichment.lead_id == uuid.UUID(l2["id"])))
    ).scalars().one()
    e2.updated_at = old
    await db_session.commit()

    poll_http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: json_response(phone_body)), base_url="https://api.apollo.io"
    )
    provider_http = ProviderHttp(poll_http, poll_http, poll_http, poll_http, poll_http)
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    try:
        polled = await lead_enrichment.poll_pending_mobiles(factory, provider_http)
    finally:
        await poll_http.aclose()

    assert polled == 1
    db_session.expire_all()
    e2_after = (
        await db_session.execute(select(LeadEnrichment).where(LeadEnrichment.lead_id == uuid.UUID(l2["id"])))
    ).scalars().one()
    l2_after = await db_session.get(Lead, uuid.UUID(l2["id"]))
    assert e2_after.phone_status == "withheld"
    assert l2_after.contact_phone is None
    u2 = [u for u in await _uses(db_session) if u.lead_id == uuid.UUID(l2["id"])]
    assert len(u2) == 1 and u2[0].status == "settled" and u2[0].spent == 9
