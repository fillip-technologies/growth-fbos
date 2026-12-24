"""Fixes after the first review: "find contact" on a deleted lead and on a country's rule, and the
re-read after a lost insert race (a locking read)."""

import uuid

import pytest
from sqlalchemy import delete, false, select, update
from sqlalchemy.dialects import mysql
from sqlalchemy.sql import Select

from models.lead import Lead
from models.prospect import Prospect, ProspectCountryRule, ProspectCreditUse, ProspectDoNotContact
from schemas.prospect import ApolloPick
from services import prospect_admin, prospect_service
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.prospect_helpers import (  # noqa: F401  (fixtures)
    BASE,
    apollo,
    json_response,
    match_body,
    prospecting_on,
)
from tests.test_lead_ownership import _lead

pytestmark = pytest.mark.asyncio


async def _set_country(db_session, lead_id: str, country: str) -> None:
    await db_session.execute(update(Lead).where(Lead.id == uuid.UUID(lead_id)).values(attributes={"country": country}))
    await db_session.commit()


async def _uses(db_session) -> list[ProspectCreditUse]:
    db_session.expire_all()
    return list((await db_session.execute(select(ProspectCreditUse))).scalars())


# ---------------------------------------------------------------- 1: a lead deleted while Apollo is asked


async def test_a_lead_deleted_during_the_call_is_a_404_and_the_credit_is_settled(async_client, apollo, db_session):
    lead = await _lead(async_client, contact_name="Asha Rao", company_name="Acme")
    lead_id = uuid.UUID(lead["id"])

    async def delete_the_lead(request):
        await db_session.execute(delete(Lead).where(Lead.id == lead_id))
        await db_session.commit()

    apollo.during = delete_the_lead
    apollo.script("match", json_response(match_body()))

    res = await async_client.post(f"{BASE}/leads/{lead['id']}/find-contact")

    assert res.status_code == 404
    uses = await _uses(db_session)
    assert [(u.status, u.spent) for u in uses] == [("settled", 1)]  # not left held, not rolled back


# ---------------------------------------------------------------- 2: country rules in find contact


async def test_find_contact_refuses_before_spending_when_the_leads_country_is_blocked(async_client, apollo, db_session):
    lead = await _lead(async_client, contact_name="Asha Rao", company_name="Acme")
    await _set_country(db_session, lead["id"], "DE")

    res = await async_client.post(f"{BASE}/leads/{lead['id']}/find-contact")

    assert res.status_code == 409 and res.json()["detail"]["code"] == "COUNTRY_BLOCKED"
    assert apollo.count("match") == 0 and await _uses(db_session) == []


async def test_find_contact_allows_a_country_whose_rule_allows_email(async_client, apollo, db_session):
    lead = await _lead(async_client, contact_name="Asha Rao", company_name="Acme")
    await _set_country(db_session, lead["id"], "US")
    apollo.script("match", json_response(match_body(country="United States")))

    res = (await async_client.post(f"{BASE}/leads/{lead['id']}/find-contact")).json()

    assert (res["filled"], res["credits_spent"], res["not_filled_reason"]) == (["contact_email"], 1, None)


async def test_find_contact_does_not_store_an_email_from_a_blocked_country_apollo_names(async_client, apollo, db_session):
    lead = await _lead(async_client, contact_name="Asha Rao", company_name="Acme")
    await _set_country(db_session, lead["id"], "IN")
    apollo.script("match", json_response(match_body(country="Germany")))

    res = (await async_client.post(f"{BASE}/leads/{lead['id']}/find-contact")).json()

    assert (res["filled"], res["credits_spent"], res["not_filled_reason"]) == ([], 1, "country_rule")
    assert res["lead"]["contact_email"] is None and res["lead"]["version"] == lead["version"]


async def test_a_lead_without_a_country_behaves_as_before(async_client, apollo, db_session):
    lead = await _lead(async_client, contact_name="Asha Rao", company_name="Acme")
    apollo.script("match", json_response(match_body()))  # Apollo names no country

    res = (await async_client.post(f"{BASE}/leads/{lead['id']}/find-contact")).json()

    assert (res["filled"], res["not_filled_reason"]) == (["contact_email"], None)


async def test_an_unrecognised_apollo_country_does_not_block_a_stored_contact(async_client, apollo, db_session):
    lead = await _lead(async_client, contact_name="Asha Rao", company_name="Acme")
    await _set_country(db_session, lead["id"], "IN")
    apollo.script("match", json_response(match_body(country="Atlantis")))

    res = (await async_client.post(f"{BASE}/leads/{lead['id']}/find-contact")).json()

    assert res["filled"] == ["contact_email"]


# ---------------------------------------------------------------- 3: the re-read after a lost race


def _first_read_misses(db_session, monkeypatch, statements: list[str]) -> None:
    """The session's first query answers nothing (the other request had not committed yet); later ones are recorded."""
    real = db_session.execute
    calls = {"n": 0}

    async def execute(statement, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1 and isinstance(statement, Select):
            return await real(statement.where(false()), *args, **kwargs)
        if isinstance(statement, Select):
            statements.append(str(statement.compile(dialect=mysql.dialect())))
        return await real(statement, *args, **kwargs)

    monkeypatch.setattr(db_session, "execute", execute)


async def test_saving_an_apollo_person_after_a_lost_race_reads_the_winner_with_a_lock(async_client, db_session, monkeypatch):
    winner = Prospect(organization_id=TEST_ORG_ID, kind="person", source="apollo", source_ref="ap-race", name_key="", status="new", version=1)
    db_session.add(winner)
    await db_session.commit()
    statements: list[str] = []
    _first_read_misses(db_session, monkeypatch, statements)

    created, existing = await prospect_service.save_apollo_people(
        db_session, TEST_ORG_ID, [ApolloPick(apollo_id="ap-race")], "IN"
    )

    assert created == [] and [row.source_ref for row in existing] == ["ap-race"]
    assert any("FOR UPDATE" in sql for sql in statements)


async def test_listing_a_contact_after_a_lost_race_reads_the_winner_with_a_lock(async_client, db_session, monkeypatch):
    from schemas.prospect import DoNotContactCreate

    db_session.add(ProspectDoNotContact(organization_id=TEST_ORG_ID, kind="email", value="x@acme.example", created_by=TEST_USER_ID))
    await db_session.commit()
    statements: list[str] = []
    _first_read_misses(db_session, monkeypatch, statements)

    entries = await prospect_admin.add_do_not_contact(
        db_session, TEST_ORG_ID, TEST_USER_ID, DoNotContactCreate(email="x@acme.example")
    )

    assert [e.value for e in entries] == ["x@acme.example"]
    assert any("FOR UPDATE" in sql for sql in statements)


async def test_two_first_reviews_of_a_country_end_with_one_row_and_the_last_rule(async_client, db_session, monkeypatch):
    from schemas.prospect import CountryRuleUpdate

    db_session.add(ProspectCountryRule(organization_id=TEST_ORG_ID, country="DE", rule="blocked", reviewed_by=TEST_USER_ID))
    await db_session.commit()
    statements: list[str] = []
    _first_read_misses(db_session, monkeypatch, statements)

    response = await prospect_admin.set_country_rule(
        db_session, TEST_ORG_ID, TEST_USER_ID, "de", CountryRuleUpdate(rule="call_only", note="reviewed")
    )
    await db_session.commit()

    assert response.rule == "call_only"
    rows = list((await db_session.execute(select(ProspectCountryRule))).scalars())
    assert [(r.country, r.rule, r.note) for r in rows] == [("DE", "call_only", "reviewed")]
    assert any("FOR UPDATE" in sql for sql in statements)
