"""From a company to a person: the website check (free) and the search for people at the company."""

import uuid

import httpx
import pytest
from sqlalchemy import select

from config import settings
from dependencies import get_website_reader
from main import app
from models.prospect import Prospect, ProspectCreditUse
from services.website_reader import SiteReading
from tests.prospect_helpers import BASE, apollo, json_response, make_prospect, person_hit, prospecting_on  # noqa: F401  (fixtures)

pytestmark = pytest.mark.asyncio


class FakeReader:
    def __init__(self, reading: SiteReading) -> None:
        self.reading, self.asked = reading, []

    async def read(self, site: str) -> SiteReading:
        self.asked.append(site)
        return self.reading


@pytest.fixture
def reader():
    fake = FakeReader(SiteReading(domain="acme.in", ok=True, pages_read=2, business_name="Acme Traders", emails=["info@acme.in"], phones=["+919876543210"], country="IN"))
    app.dependency_overrides[get_website_reader] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_website_reader, None)


async def company(db, **fields) -> uuid.UUID:
    """A company prospect; its id (the session's rows are expired by the requests, so tests keep the id)."""
    row = await make_prospect(db, kind="company", source="opencorporates", contact_name=None, country=fields.pop("country", "GB"), **fields)
    return row.id


async def person(db, **fields) -> uuid.UUID:
    return (await make_prospect(db, kind="person", **fields)).id


# ---------------------------------------------------------------- website check


async def test_the_website_check_fills_blank_contacts_only_and_costs_nothing(async_client, db_session, reader):
    rid = await company(db_session, website="https://acme.in", domain="acme.in", contact_email="mine@acme.in")
    res = await async_client.post(f"{BASE}/prospects/{rid}/website-check")

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["filled"] == ["contact_phone"] and body["reason"] is None
    assert (body["pages_read"], body["country_guess"], body["business_name"]) == (2, "IN", "Acme Traders")
    assert body["prospect"]["contact_email"] == "mine@acme.in" and body["prospect"]["contact_phone"] == "+919876543210"
    assert body["prospect"]["country"] == "GB"  # the guess is shown, never stored
    assert reader.asked == ["https://acme.in"]
    assert (await db_session.execute(select(ProspectCreditUse))).scalars().all() == []


async def test_a_prospect_with_both_contacts_is_not_read_for_more(async_client, db_session, reader):
    rid = await company(db_session, domain="acme.in", contact_email="a@acme.in", contact_phone="+911")
    body = (await async_client.post(f"{BASE}/prospects/{rid}/website-check")).json()
    assert (body["filled"], body["reason"]) == ([], "already_has_contact")


async def test_the_website_check_says_why_a_site_could_not_be_used(async_client, db_session, reader):
    rid = await company(db_session, domain="acme.in")
    reader.reading = SiteReading(domain="acme.in", failure="robots_disallowed")
    body = (await async_client.post(f"{BASE}/prospects/{rid}/website-check")).json()
    assert (body["filled"], body["reason"], body["prospect"]["contact_email"]) == ([], "robots_disallowed", None)
    reader.reading = SiteReading(domain="acme.in", ok=True, pages_read=1)
    assert (await async_client.post(f"{BASE}/prospects/{rid}/website-check")).json()["reason"] == "no_contact_found"


async def test_the_website_check_needs_a_website_or_domain_and_a_known_prospect(async_client, db_session, reader):
    rid = await company(db_session)
    res = await async_client.post(f"{BASE}/prospects/{rid}/website-check")
    assert (res.status_code, res.json()["detail"]["code"]) == (409, "PROSPECT_HAS_NO_WEBSITE")
    missing = await async_client.post(f"{BASE}/prospects/0191f3a2-0099-7099-8099-000000000001/website-check")
    assert missing.status_code == 404


async def test_a_listed_email_phone_or_domain_is_not_stored_from_a_website(async_client, db_session, reader):
    for entry in ({"email": "info@acme.in"}, {"phone": "+919876543210"}):
        listed = await async_client.post(f"{BASE}/prospects/do-not-contact", json=entry | {"reason": "asked"})
        assert listed.status_code == 201, listed.text
    rid = await company(db_session, domain="acme.in")
    reader.reading = SiteReading(domain="acme.in", ok=True, pages_read=1, emails=["info@acme.in", "sales@acme.in"], phones=["+919876543210"])
    body = (await async_client.post(f"{BASE}/prospects/{rid}/website-check")).json()
    assert body["filled"] == ["contact_email"] and body["prospect"]["contact_email"] == "sales@acme.in"
    assert body["prospect"]["contact_phone"] is None

    oid = await company(db_session, domain="acme.co.in")
    await async_client.post(f"{BASE}/prospects/do-not-contact", json={"domain": "acme.co.in", "reason": "asked"})
    reader.reading = SiteReading(domain="acme.co.in", ok=True, pages_read=1, emails=["x@acme.co.in"])
    again = (await async_client.post(f"{BASE}/prospects/{oid}/website-check")).json()
    assert (again["filled"], again["reason"]) == ([], "do_not_contact")


# ---------------------------------------------------------------- people at a company


async def test_people_are_searched_by_the_companys_domain_for_free(async_client, db_session, apollo):
    rid = await company(db_session, domain="acme.in")
    apollo.script("search", json_response({"total_entries": 1, "people": [person_hit("ap-1")]}))
    res = await async_client.post(f"{BASE}/prospects/{rid}/people-search", json={"person_titles": ["Founder"]})

    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["mode"], body["domain"], body["total_entries"], body["credits_spent"]) == ("domain", "acme.in", 1, 0)
    assert [p["apollo_id"] for p in body["people"]] == ["ap-1"]
    sent = str(apollo.calls[0].url)
    assert "acme.in" in sent and "Founder" in sent
    assert apollo.count("/api/v1/mixed_companies/search") == 0
    assert (await db_session.execute(select(ProspectCreditUse))).scalars().all() == []


async def test_without_a_domain_the_search_by_name_is_refused_unless_asked_for(async_client, db_session, apollo):
    rid = await company(db_session)
    res = await async_client.post(f"{BASE}/prospects/{rid}/people-search", json={})
    assert (res.status_code, res.json()["detail"]["code"]) == (409, "PROSPECT_NEEDS_DOMAIN")
    assert apollo.calls == []


async def test_a_search_by_name_costs_a_credit_returns_candidates_and_picks_none(async_client, db_session, apollo):
    rid = await company(db_session, company_name="Acme Traders")
    apollo.script("/api/v1/mixed_companies/search", json_response({
        "organizations": [{"id": "o1", "name": "Acme Traders Pvt Ltd", "primary_domain": "acme.in", "website_url": "http://acme.in"}, {"id": "o2", "name": "Acme Traders LLC", "primary_domain": "acme.com"}],
        "pagination": {"total_entries": 2},
    }))
    res = await async_client.post(f"{BASE}/prospects/{rid}/people-search", json={"search_companies_by_name": True})

    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["mode"], body["credits_spent"], body["people"]) == ("company_search", 1, [])
    assert [c["primary_domain"] for c in body["companies"]] == ["acme.in", "acme.com"]
    request = apollo.calls[0]
    assert request.url.params["q_organization_name"] == "Acme Traders" and request.url.path == "/api/v1/mixed_companies/search"
    db_session.expire_all()
    uses = list((await db_session.execute(select(ProspectCreditUse))).scalars())
    assert [(u.kind, u.status, u.spent, u.prospect_id) for u in uses] == [("company", "settled", 1, rid)]
    assert (await db_session.get(Prospect, rid)).domain is None  # nothing was chosen for the person


async def test_a_search_by_name_goes_through_the_monthly_limit_and_the_credit_permission(async_client, db_session, apollo, monkeypatch):
    from tests.test_lead_ownership import VIK, act_as

    rid = await company(db_session)
    monkeypatch.setattr(settings, "apollo_monthly_credit_limit", 0)
    over = await async_client.post(f"{BASE}/prospects/{rid}/people-search", json={"search_companies_by_name": True})
    assert over.status_code == 409 and apollo.calls == []
    monkeypatch.setattr(settings, "apollo_monthly_credit_limit", 1000)
    act_as(VIK, frozenset({"revenue.prospect.read", "revenue.prospect.write"}))
    denied = await async_client.post(f"{BASE}/prospects/{rid}/people-search", json={"search_companies_by_name": True})
    assert denied.status_code == 403 and apollo.calls == []


async def test_a_failed_name_search_that_certainly_did_not_charge_gives_the_credit_back(async_client, db_session, apollo):
    rid = await company(db_session)
    apollo.script("/api/v1/mixed_companies/search", httpx.ConnectError("no route"))
    res = await async_client.post(f"{BASE}/prospects/{rid}/people-search", json={"search_companies_by_name": True})
    assert (res.status_code, res.json()['detail']['code']) == (502, 'APOLLO_UNAVAILABLE'), res.text
    db_session.expire_all()
    uses = list((await db_session.execute(select(ProspectCreditUse))).scalars())
    assert [u.status for u in uses] == ["released"]


async def test_only_company_and_domain_prospects_have_people_to_search(async_client, db_session, apollo):
    pid = await person(db_session, domain="acme.in")
    res = await async_client.post(f"{BASE}/prospects/{pid}/people-search", json={})
    assert (res.status_code, res.json()["detail"]["code"]) == (409, "PARENT_PROSPECT_INVALID")


async def test_a_chosen_domain_from_the_candidates_can_be_searched_for_a_company_without_one(async_client, db_session, apollo):
    rid = await company(db_session)
    apollo.script("search", json_response({"total_entries": 0, "people": []}))
    res = await async_client.post(f"{BASE}/prospects/{rid}/people-search", json={"domain": "https://www.Acme.in/about"})
    assert res.json()["domain"] == "acme.in" and res.json()["credits_spent"] == 0


# ---------------------------------------------------------------- saving people under the company


async def test_people_saved_from_a_company_inherit_its_facts_and_its_country(async_client, db_session, apollo):
    rid = await company(
        db_session, domain="acme.in", website="https://acme.in", city="Pune", region="MH", industry="Retail", employee_count=40,
        registry_number="R1", jurisdiction="gb", country="GB", company_name="Acme Traders Ltd",
    )
    res = await async_client.post(f"{BASE}/prospects/apollo-search/save", json={
        "parent_prospect_id": str(rid), "people": [{"apollo_id": "ap-9", "first_name": "Asha", "organization_name": "Acme Traders Pvt Ltd"}],
    })
    assert res.status_code == 200, res.text
    [created] = res.json()["created"]
    assert (created["parent_prospect_id"], created["country"], created["company_name"]) == (str(rid), "GB", "Acme Traders Ltd")
    assert (created["domain"], created["website"], created["city"], created["industry"], created["employee_count"]) == ("acme.in", "https://acme.in", "Pune", "Retail", 40)
    child = (await db_session.execute(select(Prospect).where(Prospect.source_ref == "ap-9"))).scalar_one()
    assert child.registry_number is None and child.kind == "person"  # the registry number stays the company's


async def test_a_parent_must_exist_and_be_a_company_or_domain(async_client, db_session, apollo):
    pid = await person(db_session)
    pick = [{"apollo_id": "ap-8"}]
    missing = await async_client.post(f"{BASE}/prospects/apollo-search/save", json={"parent_prospect_id": "0191f3a2-0099-7099-8099-000000000001", "people": pick})
    wrong = await async_client.post(f"{BASE}/prospects/apollo-search/save", json={"parent_prospect_id": str(pid), "people": pick})
    assert missing.status_code == 404
    assert (wrong.status_code, wrong.json()["detail"]["code"]) == (409, "PARENT_PROSPECT_INVALID")


# ---------------------------------------------------------------- the country rule applies to what a website gives


async def test_a_blocked_country_stores_nothing_from_the_website(async_client, db_session, reader):
    rid = await company(db_session, domain="acme.in", country="DE")
    body = (await async_client.post(f"{BASE}/prospects/{rid}/website-check")).json()
    assert (body["filled"], body["reason"]) == ([], "country_rule")
    assert (body["prospect"]["contact_email"], body["prospect"]["contact_phone"]) == (None, None)


async def test_a_prospect_with_no_country_stores_nothing_until_a_person_sets_it(async_client, db_session, reader):
    rid = await company(db_session, domain="acme.in", country=None)
    body = (await async_client.post(f"{BASE}/prospects/{rid}/website-check")).json()
    assert (body["filled"], body["reason"], body["country_guess"]) == ([], "country_rule", "IN")
    edit = await async_client.patch(f"{BASE}/prospects/{rid}", json={"country": "IN"}, headers={"If-Match": str(body["prospect"]["version"])})
    assert edit.status_code == 200, edit.text
    again = (await async_client.post(f"{BASE}/prospects/{rid}/website-check")).json()
    assert sorted(again["filled"]) == ["contact_email", "contact_phone"]


async def test_call_only_stores_the_phone_and_not_the_email_and_none_reaches_the_lead_for_a_blocked_one(async_client, db_session, reader):
    await async_client.put(f"{BASE}/prospects/country-rules/AE", json={"rule": "call_only"})
    rid = await company(db_session, domain="acme.in", country="AE")
    body = (await async_client.post(f"{BASE}/prospects/{rid}/website-check")).json()
    assert body["filled"] == ["contact_phone"] and body["reason"] is None
    assert (body["prospect"]["contact_email"], body["prospect"]["contact_phone"]) == (None, "+919876543210")
