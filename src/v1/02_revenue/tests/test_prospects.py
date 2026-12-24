"""
Prospects: the organization gate, permissions, saving without duplicates, listing, working them,
matching, adding as a lead, country rules and do-not-contact.
"""

import uuid
from datetime import date

import pytest
from sqlalchemy import func, select

from config import settings
from models.client import Client, ClientContact
from models.lead import Lead
from models.outbox import Outbox
from models.prospect import Prospect
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.prospect_helpers import (  # noqa: F401  (fixtures)
    BASE,
    OTHER_ORG,
    apollo,
    json_response,
    make_prospect,
    person_hit,
    prospecting_on,
)
from tests.test_lead_ownership import ASHA, SALES_MANAGER, VIK, act_as

pytestmark = pytest.mark.asyncio

READER = frozenset({"revenue.prospect.read"})
WORKER = READER | {"revenue.prospect.write", "revenue.lead.read", "revenue.lead.write"}


def _detail(res) -> dict:
    return res.json()["detail"]


# ---------------------------------------------------------------- the organization gate

SOME_ID = str(uuid.uuid4())
EVERY_ROUTE = [
    ("GET", "/prospects"),
    ("GET", f"/prospects/{SOME_ID}"),
    ("PATCH", f"/prospects/{SOME_ID}"),
    ("POST", f"/prospects/{SOME_ID}/shortlist"),
    ("POST", f"/prospects/{SOME_ID}/reject"),
    ("POST", f"/prospects/{SOME_ID}/assign"),
    ("GET", f"/prospects/{SOME_ID}/matches"),
    ("POST", f"/prospects/{SOME_ID}/lead"),
    ("POST", f"/prospects/{SOME_ID}/email-reveal"),
    ("POST", f"/prospects/{SOME_ID}/mobile-reveal"),
    ("POST", f"/prospects/{SOME_ID}/mobile-reveal/poll"),
    ("POST", "/prospects/apollo-search"),
    ("POST", "/prospects/apollo-search/save"),
    ("POST", "/prospects/status-changes"),
    ("GET", "/prospects/credit-usage"),
    ("GET", "/prospects/searches"),
    ("POST", "/prospects/searches"),
    ("PATCH", f"/prospects/searches/{SOME_ID}"),
    ("DELETE", f"/prospects/searches/{SOME_ID}"),
    ("GET", "/prospects/country-rules"),
    ("PUT", "/prospects/country-rules/DE"),
    ("GET", "/prospects/do-not-contact"),
    ("POST", "/prospects/do-not-contact"),
    ("DELETE", f"/prospects/do-not-contact/{SOME_ID}"),
    ("POST", f"/leads/{SOME_ID}/find-contact"),
]


@pytest.mark.parametrize(("method", "path"), EVERY_ROUTE, ids=[f"{m} {p}" for m, p in EVERY_ROUTE])
async def test_every_route_refuses_another_organization(async_client, apollo, method, path):
    res = await async_client.request(method, f"{BASE}{path}", json={}, headers={"X-Organization-Id": str(OTHER_ORG)})

    assert res.status_code == 403
    assert _detail(res)["code"] == "PROSPECTING_NOT_AVAILABLE"


@pytest.mark.parametrize(("method", "path"), EVERY_ROUTE, ids=[f"{m} {p}" for m, p in EVERY_ROUTE])
async def test_every_route_is_refused_while_the_setting_is_blank(async_client, apollo, monkeypatch, method, path):
    monkeypatch.setattr(settings, "prospecting_organization_id", None)

    res = await async_client.request(method, f"{BASE}{path}", json={})

    assert res.status_code == 403
    assert _detail(res)["code"] == "PROSPECTING_NOT_AVAILABLE"


async def test_the_gate_answers_before_the_permission_check(async_client):
    from dependencies import get_actor
    from main import app
    from services.identity_client import Actor

    async def in_another_organization() -> Actor:
        return Actor(user_id=VIK, organization_id=OTHER_ORG, user_type="employee", name="V", permissions=frozenset())

    app.dependency_overrides[get_actor] = in_another_organization
    res = await async_client.get(f"{BASE}/prospects")
    assert _detail(res)["code"] == "PROSPECTING_NOT_AVAILABLE"

    act_as(VIK, frozenset())
    own = await async_client.get(f"{BASE}/prospects")
    assert own.status_code == 403
    assert _detail(own)["code"] == "PERMISSION_DENIED"


async def test_a_blank_setting_in_the_environment_means_unset():
    from config import Settings

    assert Settings(prospecting_organization_id="").prospecting_organization_id is None
    assert Settings().apollo_monthly_credit_limit == 1000


# ---------------------------------------------------------------- permissions

PERMISSION_ROUTES = [
    ("GET", "/prospects", "revenue.prospect.read"),
    ("GET", f"/prospects/{SOME_ID}", "revenue.prospect.read"),
    ("GET", f"/prospects/{SOME_ID}/matches", "revenue.prospect.read"),
    ("GET", "/prospects/credit-usage", "revenue.prospect.read"),
    ("GET", "/prospects/searches", "revenue.prospect.read"),
    ("GET", "/prospects/country-rules", "revenue.prospect.read"),
    ("GET", "/prospects/do-not-contact", "revenue.prospect.read"),
    ("PATCH", f"/prospects/{SOME_ID}", "revenue.prospect.write"),
    ("POST", f"/prospects/{SOME_ID}/shortlist", "revenue.prospect.write"),
    ("POST", f"/prospects/{SOME_ID}/reject", "revenue.prospect.write"),
    ("POST", f"/prospects/{SOME_ID}/assign", "revenue.prospect.write"),
    ("POST", f"/prospects/{SOME_ID}/lead", "revenue.prospect.write"),
    ("POST", "/prospects/apollo-search", "revenue.prospect.write"),
    ("POST", "/prospects/apollo-search/save", "revenue.prospect.write"),
    ("POST", "/prospects/status-changes", "revenue.prospect.write"),
    ("POST", "/prospects/searches", "revenue.prospect.write"),
    ("PATCH", f"/prospects/searches/{SOME_ID}", "revenue.prospect.write"),
    ("DELETE", f"/prospects/searches/{SOME_ID}", "revenue.prospect.write"),
    ("POST", "/prospects/do-not-contact", "revenue.prospect.write"),
    ("POST", f"/prospects/{SOME_ID}/email-reveal", "revenue.prospect.spend_credits"),
    ("POST", f"/leads/{SOME_ID}/find-contact", "revenue.prospect.spend_credits"),
    ("POST", f"/prospects/{SOME_ID}/mobile-reveal", "revenue.prospect.reveal_mobile"),
    ("POST", f"/prospects/{SOME_ID}/mobile-reveal/poll", "revenue.prospect.reveal_mobile"),
    ("PUT", "/prospects/country-rules/DE", "revenue.prospect.manage"),
    ("DELETE", f"/prospects/do-not-contact/{SOME_ID}", "revenue.prospect.manage"),
]


@pytest.mark.parametrize(("method", "path", "code"), PERMISSION_ROUTES, ids=[f"{m} {p}" for m, p, _ in PERMISSION_ROUTES])
async def test_each_route_needs_its_permission(async_client, apollo, method, path, code):
    # Holds everything prospecting offers except the one code this route needs (and lead write, so
    # the lead routes fail on the prospect code).
    everything = {
        "revenue.prospect.read", "revenue.prospect.write", "revenue.prospect.spend_credits",
        "revenue.prospect.reveal_mobile", "revenue.prospect.manage", "revenue.lead.read", "revenue.lead.write",
    }
    act_as(VIK, frozenset(everything - {code}))

    res = await async_client.request(method, f"{BASE}{path}", json={})

    assert res.status_code == 403, res.text
    assert _detail(res)["meta"]["required_permission"] == code


async def test_reading_does_not_allow_working_and_adding_as_a_lead_needs_lead_write(async_client, db_session):
    prospect = await make_prospect(db_session, country="US")
    act_as(VIK, READER)
    assert (await async_client.get(f"{BASE}/prospects")).status_code == 200
    assert (await async_client.post(f"{BASE}/prospects/{prospect.id}/shortlist")).status_code == 403

    act_as(VIK, READER | {"revenue.prospect.write"})
    res = await async_client.post(f"{BASE}/prospects/{prospect.id}/lead")
    assert res.status_code == 403
    assert _detail(res)["meta"]["required_permission"] == "revenue.lead.write"


async def test_apollo_routes_say_503_without_a_key_and_the_rest_still_work(async_client, db_session, monkeypatch):
    import httpx

    from main import app
    from services.apollo_client import ApolloClient

    app.state.apollo_client = ApolloClient(httpx.AsyncClient(), "")
    try:
        search = await async_client.post(
            f"{BASE}/prospects/apollo-search", json={"filters": {"person_titles": ["owner"]}}
        )
        assert search.status_code == 503
        assert _detail(search)["code"] == "APOLLO_NOT_CONFIGURED"
        reveal = await async_client.post(f"{BASE}/prospects/{SOME_ID}/email-reveal")
        assert _detail(reveal)["code"] == "APOLLO_NOT_CONFIGURED"
        assert (await async_client.get(f"{BASE}/prospects")).status_code == 200
        assert (await async_client.get(f"{BASE}/prospects/credit-usage")).status_code == 200
    finally:
        del app.state.apollo_client


# ---------------------------------------------------------------- Apollo search and saving


async def test_search_returns_results_without_saving_and_marks_saved_people(async_client, apollo, db_session):
    saved = await make_prospect(db_session, source_ref="ap-1")
    apollo.script("search", json_response({"total_entries": 2, "people": [person_hit("ap-1"), person_hit("ap-2")]}))

    res = await async_client.post(
        f"{BASE}/prospects/apollo-search",
        json={"filters": {"country": "IN", "person_titles": ["founder"], "organization_locations": ["Pune, India"]}, "per_page": 50},
    )

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total_entries"] == 2 and body["page"] == 1 and body["per_page"] == 50
    assert [(r["apollo_id"], r["prospect_id"]) for r in body["results"]] == [("ap-1", str(saved.id)), ("ap-2", None)]
    assert body["results"][1] == {
        "apollo_id": "ap-2", "first_name": "Asha", "last_name_obfuscated": "Ra***", "title": "Founder",
        "organization_name": "Acme Traders Pvt Ltd", "has_email": True, "has_direct_phone": True, "prospect_id": None,
    }
    sent = apollo.calls[0]
    assert sent.method == "POST" and sent.url.path == "/api/v1/mixed_people/api_search"
    assert sent.headers["x-api-key"] == "test-apollo-secret-key"
    assert sent.url.params.get_list("person_titles[]") == ["founder"]
    assert sent.url.params.get_list("organization_locations[]") == ["Pune, India"]
    assert sent.url.params["per_page"] == "50" and "country" not in sent.url.params
    assert (await db_session.execute(select(func.count()).select_from(Prospect))).scalar_one() == 1


async def test_search_needs_a_filter_and_reports_apollos_refusals(async_client, apollo):
    empty = await async_client.post(f"{BASE}/prospects/apollo-search", json={"filters": {}})
    assert empty.status_code == 422 and _detail(empty)["code"] == "INVALID_FILTER"

    for status, headers, code, http in (
        (401, {}, "APOLLO_AUTH_FAILED", 502),
        (403, {}, "APOLLO_AUTH_FAILED", 502),
        (422, {}, "APOLLO_REJECTED_REQUEST", 422),
        (429, {"retry-after": "42"}, "APOLLO_RATE_LIMITED", 429),
    ):
        apollo.script("search", json_response({"error_details": {"code": "X"}}, status, headers))
        res = await async_client.post(f"{BASE}/prospects/apollo-search", json={"filters": {"q_keywords": "pune"}})
        assert (res.status_code, _detail(res)["code"]) == (http, code)
    assert res.headers["retry-after"] == "42"
    assert _detail(res)["meta"] == {"retry_after_seconds": 42}
    assert "test-apollo-secret-key" not in res.text


async def test_search_timeouts_and_outages_are_their_own_errors(async_client, apollo):
    import httpx

    apollo.script("search", httpx.ReadTimeout("slow"), httpx.ConnectError("down"), json_response({}, 503))
    codes = []
    for _ in range(3):
        res = await async_client.post(f"{BASE}/prospects/apollo-search", json={"filters": {"q_keywords": "pune"}})
        codes.append((res.status_code, _detail(res)["code"]))
    assert codes == [(504, "APOLLO_TIMEOUT"), (502, "APOLLO_UNAVAILABLE"), (502, "APOLLO_UNAVAILABLE")]


async def test_saving_picked_results_skips_people_already_saved(async_client, db_session):
    await make_prospect(db_session, source_ref="ap-1", company_name="Old Co")
    picks = [
        {"apollo_id": "ap-1", "first_name": "Asha", "organization_name": "Acme"},
        {"apollo_id": "ap-2", "first_name": "Ravi", "last_name_obfuscated": "Ku***", "title": "CEO", "organization_name": "Beta Pvt Ltd", "has_email": True},
        {"apollo_id": "ap-2", "first_name": "Ravi"},
    ]

    res = await async_client.post(f"{BASE}/prospects/apollo-search/save", json={"country": "in", "people": picks})

    assert res.status_code == 200, res.text
    body = res.json()
    assert [p["source_ref"] for p in body["created"]] == ["ap-2"]
    assert [p["source_ref"] for p in body["existing"]] == ["ap-1"]
    created = body["created"][0]
    assert (created["kind"], created["source"], created["status"], created["country"]) == ("person", "apollo", "new", "IN")
    assert (created["contact_name"], created["contact_title"], created["company_name"]) == ("Ravi Ku***", "CEO", "Beta Pvt Ltd")
    assert created["contact_email"] is None and created["version"] == 1
    assert created["country_rule"] == {"country": "IN", "rule": "email_allowed", "origin": "default"}

    again = await async_client.post(f"{BASE}/prospects/apollo-search/save", json={"people": picks[1:2]})
    assert again.json()["created"] == []
    assert (await db_session.execute(select(func.count()).select_from(Prospect))).scalar_one() == 2


async def test_saving_without_a_country_leaves_it_unknown_and_blocked(async_client):
    res = await async_client.post(f"{BASE}/prospects/apollo-search/save", json={"people": [{"apollo_id": "x1"}]})
    created = res.json()["created"][0]
    assert created["country"] is None
    assert created["country_rule"] == {"country": None, "rule": "blocked", "origin": "default"}

    bad = await async_client.post(f"{BASE}/prospects/apollo-search/save", json={"country": "India", "people": [{"apollo_id": "x2"}]})
    assert bad.status_code == 422


# ---------------------------------------------------------------- listing and tenant scoping


async def test_list_filters_and_numbered_pages(async_client, db_session):
    owner = uuid.uuid4()
    await make_prospect(db_session, company_name="Alpha Foods", country="IN", status="shortlisted", contact_email="a@alpha.example",
                        incorporated_on=date(2026, 12, 1), owner_user_id=owner, source="opencorporates", kind="company")
    await make_prospect(db_session, company_name="Bravo Tech", country="US", incorporated_on=date(2026, 11, 1))
    await make_prospect(db_session, company_name="Charlie Labs", country=None, domain="charlie.example")
    await make_prospect(db_session, company_name="Delta Works", country="GB", contact_phone="+442071234567")

    async def names(**params) -> list[str]:
        res = await async_client.get(f"{BASE}/prospects", params=params)
        assert res.status_code == 200, res.text
        return sorted(p["company_name"] for p in res.json()["data"])

    assert len(await names()) == 4
    assert await names(status="shortlisted") == ["Alpha Foods"]
    assert await names(source="opencorporates") == ["Alpha Foods"]
    assert await names(country="us") == ["Bravo Tech"]
    assert await names(country="unknown") == ["Charlie Labs"]
    assert await names(owner_user_id=str(owner)) == ["Alpha Foods"]
    assert await names(q="charlie.ex") == ["Charlie Labs"]
    assert await names(q="BRAVO") == ["Bravo Tech"]
    assert await names(incorporated_from="2026-11-15") == ["Alpha Foods"]
    assert await names(incorporated_to="2026-11-30") == ["Bravo Tech"]
    assert await names(has_contact="true") == ["Alpha Foods", "Delta Works"]
    assert await names(has_contact="false") == ["Bravo Tech", "Charlie Labs"]

    paged = (await async_client.get(f"{BASE}/prospects", params={"limit": 3, "page": 2})).json()
    assert (paged["page"]["total"], paged["page"]["page"], paged["page"]["has_more"], len(paged["data"])) == (4, 2, False, 1)
    first = (await async_client.get(f"{BASE}/prospects", params={"limit": 3})).json()
    assert first["page"]["has_more"] is True

    bad = await async_client.get(f"{BASE}/prospects", params={"incorporated_from": "2026-12-02", "incorporated_to": "2026-12-01"})
    assert _detail(bad)["code"] == "INVALID_FILTER"
    assert (await async_client.get(f"{BASE}/prospects", params={"country": "India"})).status_code == 422


async def test_prospects_of_another_organization_are_invisible(async_client, db_session):
    foreign = await make_prospect(db_session, org_id=OTHER_ORG, company_name="Foreign Co")
    mine = await make_prospect(db_session, company_name="Mine Co")

    listed = (await async_client.get(f"{BASE}/prospects")).json()["data"]
    assert [p["id"] for p in listed] == [str(mine.id)]
    for method, path in (
        ("GET", f"/prospects/{foreign.id}"), ("PATCH", f"/prospects/{foreign.id}"),
        ("POST", f"/prospects/{foreign.id}/shortlist"), ("POST", f"/prospects/{foreign.id}/lead"),
        ("GET", f"/prospects/{foreign.id}/matches"),
    ):
        res = await async_client.request(method, f"{BASE}{path}", json={}, headers={"If-Match": '"1"'})
        assert (res.status_code, _detail(res)["code"]) == (404, "PROSPECT_NOT_FOUND"), path


async def test_the_same_apollo_person_can_be_saved_by_two_organizations(db_session):
    await make_prospect(db_session, org_id=OTHER_ORG, source_ref="shared-1")
    await make_prospect(db_session, source_ref="shared-1")
    assert (await db_session.execute(select(func.count()).select_from(Prospect))).scalar_one() == 2


# ---------------------------------------------------------------- working a prospect


async def test_shortlist_reject_and_correct_details(async_client, db_session):
    prospect = await make_prospect(db_session, country="IN")
    url = f"{BASE}/prospects/{prospect.id}"

    got = await async_client.get(url)
    assert got.headers["etag"] == '"1"'

    short = await async_client.post(f"{url}/shortlist")
    assert (short.json()["status"], short.json()["version"]) == ("shortlisted", 2)

    rejected = await async_client.post(f"{url}/reject", json={"reason": "Too small"})
    assert (rejected.json()["status"], rejected.json()["reject_reason"]) == ("rejected", "Too small")
    assert (await async_client.post(f"{url}/reject", json={"reason": " "})).status_code == 422

    back = await async_client.post(f"{url}/shortlist")
    assert (back.json()["status"], back.json()["reject_reason"]) == ("shortlisted", None)

    no_header = await async_client.patch(url, json={"city": "Pune"})
    assert no_header.status_code == 428
    stale = await async_client.patch(url, json={"city": "Pune"}, headers={"If-Match": '"1"'})
    assert (stale.status_code, _detail(stale)["code"]) == (412, "VERSION_CONFLICT")
    fixed = await async_client.patch(
        url,
        json={"city": "Pune", "country": "gb", "website": "https://www.Acme.example/about", "company_name": "Acme Limited",
              "contact_phone": "00 44 20 7123 4567", "contact_email": " Asha@Acme.Example "},
        headers={"If-Match": '"4"'},
    )
    assert fixed.status_code == 200, fixed.text
    body = fixed.json()
    assert (body["city"], body["country"], body["domain"], body["contact_phone"], body["contact_email"]) == (
        "Pune", "GB", "acme.example", "+442071234567", "asha@acme.example"
    )
    row = (await db_session.execute(select(Prospect).where(Prospect.id == prospect.id))).scalar_one()
    await db_session.refresh(row)
    assert row.name_key == "acme"
    assert body["country_rule"]["rule"] == "email_allowed"

    for bad in ({"contact_phone": "9876543210"}, {"contact_email": "nope"}, {"country": "UK1"}, {"unknown": 1}):
        res = await async_client.patch(url, json=bad, headers={"If-Match": '"5"'})
        assert res.status_code == 422, bad


async def test_a_prospect_somebody_handles_is_worked_by_them_or_a_manager(async_client, db_session):
    prospect = await make_prospect(db_session, owner_user_id=ASHA)
    url = f"{BASE}/prospects/{prospect.id}"

    act_as(VIK, WORKER)
    for method, path, body in (("POST", "/shortlist", None), ("POST", "/reject", {"reason": "x"}), ("POST", "/assign", {"to_user_id": str(VIK)})):
        res = await async_client.request(method, url + path, json=body)
        assert (res.status_code, _detail(res)["code"]) == (403, "PROSPECT_NOT_OWNER"), path

    act_as(ASHA, WORKER)
    assert (await async_client.post(f"{url}/shortlist")).status_code == 200

    act_as(VIK, WORKER | {"revenue.lead.assign"})
    assert (await async_client.post(f"{url}/reject", json={"reason": "Not a fit"})).status_code == 200


async def test_assigning_prospects(async_client, db_session, fake_identity):
    prospect = await make_prospect(db_session)
    url = f"{BASE}/prospects/{prospect.id}/assign"

    act_as(VIK, WORKER)
    mine = await async_client.post(url, json={"to_user_id": str(VIK)})
    assert mine.json()["owner_user_id"] == str(VIK)

    # Someone else's name needs lead assign; a manager's choice must be allowed to work prospects.
    act_as(ASHA, SALES_MANAGER | {"revenue.prospect.write", "revenue.prospect.read"})
    fake_identity.allowed = {VIK: "Vik"}
    refused = await async_client.post(url, json={"to_user_id": str(uuid.uuid4())})
    assert (refused.status_code, _detail(refused)["code"]) == (422, "PROSPECT_ASSIGNEE_NOT_ALLOWED")
    given = await async_client.post(url, json={"to_user_id": str(VIK)})
    assert given.json()["owner_user_id"] == str(VIK)
    assert ("revenue.prospect.write", VIK) in fake_identity.asked
    taken = await async_client.post(url, json={"to_user_id": str(ASHA)})
    assert taken.json()["owner_user_id"] == str(ASHA)
    freed = await async_client.post(url, json={})
    assert freed.json()["owner_user_id"] is None


async def test_bulk_status_is_all_or_nothing(async_client, db_session):
    a, b = await make_prospect(db_session), await make_prospect(db_session)
    taken = await make_prospect(db_session, owner_user_id=ASHA)
    lead_made = await make_prospect(db_session, status="added_as_lead")

    act_as(VIK, WORKER)
    refused = await async_client.post(
        f"{BASE}/prospects/status-changes",
        json={"prospect_ids": [str(a.id), str(taken.id), str(lead_made.id), str(uuid.uuid4())], "status": "shortlisted"},
    )
    assert (refused.status_code, _detail(refused)["code"]) == (409, "PROSPECTS_NOT_UPDATABLE")
    assert sorted(item["reason"] for item in _detail(refused)["meta"]["prospects"]) == [
        "already_a_lead", "handled_by_someone_else", "not_found"
    ]
    await db_session.refresh(a)
    assert a.status == "new"

    done = await async_client.post(
        f"{BASE}/prospects/status-changes", json={"prospect_ids": [str(a.id), str(b.id)], "status": "rejected", "reason": "Wrong sector"}
    )
    assert done.status_code == 200, done.text
    assert [(p["status"], p["reject_reason"]) for p in done.json()["updated"]] == [("rejected", "Wrong sector")] * 2

    no_reason = await async_client.post(f"{BASE}/prospects/status-changes", json={"prospect_ids": [str(a.id)], "status": "rejected"})
    assert _detail(no_reason)["code"] == "INVALID_FILTER"


async def test_saved_searches_crud_in_my_organization_only(async_client, db_session):
    created = await async_client.post(
        f"{BASE}/prospects/searches", json={"name": "Pune founders", "filters": {"person_titles": ["founder"]}}
    )
    assert created.status_code == 201, created.text
    search = created.json()
    assert (search["source"], search["created_by"]) == ("apollo", str(TEST_USER_ID))

    from models.prospect import ProspectSearch

    db_session.add(ProspectSearch(organization_id=OTHER_ORG, name="Foreign", source="apollo", filters={}, created_by=uuid.uuid4()))
    await db_session.commit()
    listed = (await async_client.get(f"{BASE}/prospects/searches")).json()
    assert [s["name"] for s in listed] == ["Pune founders"]

    patched = await async_client.patch(f"{BASE}/prospects/searches/{search['id']}", json={"name": "Pune owners", "filters": {"q_keywords": "x"}})
    assert (patched.json()["name"], patched.json()["filters"]) == ("Pune owners", {"q_keywords": "x"})
    assert (await async_client.delete(f"{BASE}/prospects/searches/{search['id']}")).status_code == 204
    missing = await async_client.delete(f"{BASE}/prospects/searches/{search['id']}")
    assert (missing.status_code, _detail(missing)["code"]) == (404, "PROSPECT_SEARCH_NOT_FOUND")


# ---------------------------------------------------------------- matches


async def _existing_business(db_session):
    client = Client(
        organization_id=TEST_ORG_ID, code="CUST-1", name="Acme Traders Limited", client_type="company",
        owner_user_id=TEST_USER_ID, country="GB", attributes={"registry_number": "01234567"},
    )
    db_session.add(client)
    await db_session.flush()
    db_session.add(ClientContact(client_id=client.id, name="Bob", email="bob@acme-traders.example"))
    lead = Lead(
        organization_id=TEST_ORG_ID, name="LD-2026-0001", company_name="Zed Industries", contact_name="Zed",
        contact_email="zed@zedind.example", source="website", status="new", version=1,
        attributes={"registry_number": "U123", "country": "IN"},
    )
    db_session.add(lead)
    await db_session.commit()
    return client, lead


async def test_matches_find_leads_and_customers_by_registry_domain_email_and_name(async_client, db_session):
    client, lead = await _existing_business(db_session)

    by_registry = await make_prospect(db_session, company_name="Unrelated Name", registry_number="U123", country="IN")
    res = (await async_client.get(f"{BASE}/prospects/{by_registry.id}/matches")).json()
    assert [(m["id"], m["reasons"]) for m in res["leads"]] == [(str(lead.id), ["registry"])]
    assert res["leads"][0]["code"] == "LD-2026-0001" and res["customers"] == []

    wrong_country = await make_prospect(db_session, company_name="Unrelated Name", registry_number="U123", country="US")
    assert (await async_client.get(f"{BASE}/prospects/{wrong_country.id}/matches")).json() == {"leads": [], "customers": []}

    uk = await make_prospect(db_session, company_name="Other Name", registry_number="01234567", country="GB")
    res = (await async_client.get(f"{BASE}/prospects/{uk.id}/matches")).json()
    assert [(m["id"], m["reasons"]) for m in res["customers"]] == [(str(client.id), ["registry"])]

    by_domain = await make_prospect(db_session, company_name="Nothing Alike", domain="zedind.example")
    res = (await async_client.get(f"{BASE}/prospects/{by_domain.id}/matches")).json()
    assert [(m["id"], m["reasons"]) for m in res["leads"]] == [(str(lead.id), ["domain"])]

    by_email = await make_prospect(db_session, company_name="Nothing Alike", contact_email="Bob@Acme-Traders.example")
    res = (await async_client.get(f"{BASE}/prospects/{by_email.id}/matches")).json()
    assert {"email", "domain"} <= set(res["customers"][0]["reasons"])
    assert res["customers"][0]["id"] == str(client.id)

    by_name = await make_prospect(db_session, company_name="ACME Traders Pvt. Ltd.")
    res = (await async_client.get(f"{BASE}/prospects/{by_name.id}/matches")).json()
    assert [(m["id"], m["reasons"]) for m in res["customers"]] == [(str(client.id), ["name"])]
    assert (await async_client.get(f"{BASE}/prospects/{by_name.id}/matches")).status_code == 200

    short = await make_prospect(db_session, company_name="Co")
    assert (await async_client.get(f"{BASE}/prospects/{short.id}/matches")).json() == {"leads": [], "customers": []}


async def test_matches_ignore_other_organizations(async_client, db_session):
    db_session.add(Client(organization_id=OTHER_ORG, code="C", name="Acme Traders Limited", client_type="company", owner_user_id=TEST_USER_ID))
    await db_session.commit()
    prospect = await make_prospect(db_session, company_name="Acme Traders")
    assert (await async_client.get(f"{BASE}/prospects/{prospect.id}/matches")).json() == {"leads": [], "customers": []}


# ---------------------------------------------------------------- add as a lead


async def test_add_as_lead_makes_a_normal_lead_and_a_second_call_returns_it(async_client, db_session):
    prospect = await make_prospect(
        db_session, country="US", region="CA", city="Austin", registry_number="C-77", contact_name="Sam Lee",
        contact_email="sam@acme.example", contact_phone="+15125550100", website="https://acme.example", domain="acme.example",
    )
    url = f"{BASE}/prospects/{prospect.id}/lead"

    first = await async_client.post(url)

    assert first.status_code == 201, first.text
    body = first.json()
    assert body["created"] is True
    lead, shown = body["lead"], body["prospect"]
    assert lead["code"].startswith("LD-") and lead["status"] == "new"
    assert (lead["source"], lead["external_ref"], lead["contact_name"], lead["contact_email"], lead["contact_phone"], lead["company_name"]) == (
        "apollo", f"prospect:{prospect.id}", "Sam Lee", "sam@acme.example", "+15125550100", "Acme Traders Pvt Ltd"
    )
    consent = lead["attributes"]["consent"]
    assert consent["given"] is False and consent["channel"] == "prospect:apollo"
    assert lead["attributes"]["prospect"]["country"] == "US" and lead["attributes"]["registry_number"] == "C-77"
    assert lead["attributes"]["country"] == "US"
    assert (shown["status"], shown["lead_id"], shown["owner_user_id"]) == ("added_as_lead", lead["id"], str(TEST_USER_ID))
    assert lead["owner"]["id"] == str(TEST_USER_ID)

    events = (await async_client.get(f"{BASE}/leads/{lead['id']}/events")).json()
    assert [e["event"] for e in events] == ["created"]
    outbox = (await db_session.execute(select(Outbox).where(Outbox.aggregate_id == uuid.UUID(lead["id"])))).scalars().all()
    assert len(outbox) == 1 and outbox[0].payload["title"] == "Call Sam Lee"

    second = await async_client.post(url)
    assert second.status_code == 200
    assert second.json()["created"] is False and second.json()["lead"]["id"] == lead["id"]
    assert (await db_session.execute(select(func.count()).select_from(Lead))).scalar_one() == 1
    assert (await async_client.post(f"{BASE}/prospects/{prospect.id}/shortlist")).status_code == 409

    # A lead that exists but lost its link from the prospect is found again, not duplicated.
    row = (await db_session.execute(select(Prospect).where(Prospect.id == prospect.id))).scalar_one()
    row.lead_id, row.status = None, "shortlisted"
    await db_session.commit()
    third = await async_client.post(url)
    assert third.json()["lead"]["id"] == lead["id"] and third.json()["prospect"]["status"] == "added_as_lead"
    assert (await db_session.execute(select(func.count()).select_from(Lead))).scalar_one() == 1


async def test_add_as_lead_with_only_a_company_still_has_a_contact_name(async_client, db_session):
    prospect = await make_prospect(db_session, country="GB", kind="company", source="companies_house", contact_name=None, company_name="Newco Ltd")
    res = await async_client.post(f"{BASE}/prospects/{prospect.id}/lead")
    assert res.status_code == 201, res.text
    assert (res.json()["lead"]["contact_name"], res.json()["lead"]["source"]) == ("Newco Ltd", "companies_house")


async def test_add_as_lead_is_refused_for_a_blocked_or_unknown_country(async_client, db_session):
    unknown = await make_prospect(db_session, country=None)
    germany = await make_prospect(db_session, country="DE")
    for prospect in (unknown, germany):
        res = await async_client.post(f"{BASE}/prospects/{prospect.id}/lead")
        assert (res.status_code, _detail(res)["code"]) == (409, "COUNTRY_BLOCKED")
    assert (await db_session.execute(select(func.count()).select_from(Lead))).scalar_one() == 0

    reviewed = await async_client.put(f"{BASE}/prospects/country-rules/de", json={"rule": "email_allowed", "note": "Counsel OK 2027-01"})
    assert reviewed.status_code == 200
    assert (await async_client.post(f"{BASE}/prospects/{germany.id}/lead")).status_code == 201


async def test_add_as_lead_is_refused_for_do_not_contact(async_client, db_session):
    prospect = await make_prospect(db_session, country="US", contact_email="Sam@Acme.example", domain="acme.example")
    added = await async_client.post(f"{BASE}/prospects/do-not-contact", json={"email": " SAM@acme.example ", "reason": "Asked to stop"})
    assert added.status_code == 201

    res = await async_client.post(f"{BASE}/prospects/{prospect.id}/lead")

    assert (res.status_code, _detail(res)["code"]) == (409, "DO_NOT_CONTACT")
    assert _detail(res)["meta"]["entries"][0]["value"] == "sam@acme.example"
    assert (await db_session.execute(select(func.count()).select_from(Lead))).scalar_one() == 0


async def test_add_as_lead_lists_matches_unless_confirmed(async_client, db_session):
    await _existing_business(db_session)
    prospect = await make_prospect(db_session, country="US", company_name="Zed Industries Inc")
    url = f"{BASE}/prospects/{prospect.id}/lead"

    refused = await async_client.post(url)
    assert (refused.status_code, _detail(refused)["code"]) == (409, "PROSPECT_MATCHES_FOUND")
    assert [m["reasons"] for m in _detail(refused)["meta"]["leads"]] == [["name"]]
    assert (await db_session.execute(select(func.count()).select_from(Lead))).scalar_one() == 1

    confirmed = await async_client.post(url, json={"confirm_matches": True})
    assert confirmed.status_code == 201
    assert (await db_session.execute(select(func.count()).select_from(Lead))).scalar_one() == 2
    # Its own lead is not a match for a later call.
    assert (await async_client.get(f"{BASE}/prospects/{prospect.id}/matches")).json()["leads"][0]["name"] == "Zed Industries"


async def test_adding_for_someone_else_needs_lead_assign(async_client, db_session):
    prospect = await make_prospect(db_session, country="US", owner_user_id=ASHA)
    act_as(VIK, WORKER)
    res = await async_client.post(f"{BASE}/prospects/{prospect.id}/lead")
    assert (res.status_code, _detail(res)["code"]) == (403, "NOT_LEAD_OWNER")

    act_as(VIK, WORKER | {"revenue.lead.assign"})
    ok = await async_client.post(f"{BASE}/prospects/{prospect.id}/lead")
    assert ok.status_code == 201 and ok.json()["lead"]["owner"]["id"] == str(ASHA)


async def test_deleting_the_lead_frees_the_prospect(async_client, db_session):
    prospect = await make_prospect(db_session, country="US")
    prospect_id = prospect.id
    lead_id = (await async_client.post(f"{BASE}/prospects/{prospect_id}/lead")).json()["lead"]["id"]

    impact = (await async_client.get(f"{BASE}/leads/{lead_id}/deletion-impact")).json()
    assert {r["kind"]: r["count"] for r in impact["unlinks"]}["prospects"] == 1

    assert (await async_client.delete(f"{BASE}/leads/{lead_id}")).status_code == 204

    db_session.expire_all()  # the test shares one session; each real request has its own
    shown = (await async_client.get(f"{BASE}/prospects/{prospect_id}")).json()
    assert (shown["status"], shown["lead_id"], shown["version"]) == ("shortlisted", None, 3)
    again = await async_client.post(f"{BASE}/prospects/{prospect_id}/lead")
    assert again.status_code == 201 and again.json()["lead"]["id"] != lead_id


async def test_an_old_leads_numbering_and_listing_are_unchanged(async_client, db_session):
    """A prospect lead takes the next number in the same series as a hand-made one."""
    made = await async_client.post(
        f"{BASE}/leads",
        json={"contact_name": "Hand", "consent": {"given": True, "text": "t", "channel": "web"}, "source": "referral"},
    )
    prospect = await make_prospect(db_session, country="US")
    from_prospect = (await async_client.post(f"{BASE}/prospects/{prospect.id}/lead")).json()["lead"]
    assert int(from_prospect["code"].rsplit("-", 1)[1]) == int(made.json()["code"].rsplit("-", 1)[1]) + 1
    listed = (await async_client.get(f"{BASE}/leads", params={"source": "apollo"})).json()["data"]
    assert [lead["id"] for lead in listed] == [from_prospect["id"]]


# ---------------------------------------------------------------- country rules and do not contact


async def test_country_rules_list_defaults_and_reviews(async_client):
    listed = (await async_client.get(f"{BASE}/prospects/country-rules")).json()
    assert listed["default_rule"] == "blocked"
    assert [(r["country"], r["rule"], r["origin"]) for r in listed["rules"]] == [
        ("GB", "email_allowed", "default"), ("IN", "email_allowed", "default"), ("US", "email_allowed", "default")
    ]

    put = await async_client.put(f"{BASE}/prospects/country-rules/ae", json={"rule": "call_only", "note": "Checked"})
    assert put.status_code == 200
    assert (put.json()["country"], put.json()["origin"], put.json()["reviewed_by"]) == ("AE", "reviewed", str(TEST_USER_ID))
    await async_client.put(f"{BASE}/prospects/country-rules/IN", json={"rule": "blocked"})  # reviewed: stricter than the default

    after = {r["country"]: (r["rule"], r["origin"]) for r in (await async_client.get(f"{BASE}/prospects/country-rules")).json()["rules"]}
    assert after == {"AE": ("call_only", "reviewed"), "GB": ("email_allowed", "default"), "IN": ("blocked", "reviewed"), "US": ("email_allowed", "default")}
    bad = await async_client.put(f"{BASE}/prospects/country-rules/India", json={"rule": "blocked"})
    assert _detail(bad)["code"] == "INVALID_COUNTRY"
    assert (await async_client.put(f"{BASE}/prospects/country-rules/IN", json={"rule": "maybe"})).status_code == 422


async def test_a_country_review_does_not_change_existing_leads(async_client, db_session):
    prospect = await make_prospect(db_session, country="US")
    lead = (await async_client.post(f"{BASE}/prospects/{prospect.id}/lead")).json()["lead"]

    await async_client.put(f"{BASE}/prospects/country-rules/US", json={"rule": "blocked"})

    assert (await async_client.get(f"{BASE}/leads/{lead['id']}")).json()["status"] == "new"
    other = await make_prospect(db_session, country="US")
    assert _detail(await async_client.post(f"{BASE}/prospects/{other.id}/lead"))["code"] == "COUNTRY_BLOCKED"


async def test_do_not_contact_list_add_remove_and_flag(async_client, db_session):
    prospect = await make_prospect(db_session, country="US", contact_phone="+15125550100", domain="blocked.example")
    other = await make_prospect(db_session, country="US", contact_email="x@fine.example", domain="fine.example")

    res = await async_client.post(
        f"{BASE}/prospects/do-not-contact", json={"phone": "0015125550100", "domain": "https://www.Blocked.example/x", "reason": "Asked"}
    )
    assert res.status_code == 201, res.text
    assert sorted((e["kind"], e["value"]) for e in res.json()) == [("domain", "blocked.example"), ("phone", "+15125550100")]
    again = await async_client.post(f"{BASE}/prospects/do-not-contact", json={"domain": "blocked.example"})
    assert again.status_code == 201
    assert len((await async_client.get(f"{BASE}/prospects/do-not-contact")).json()) == 2

    assert (await async_client.get(f"{BASE}/prospects/{prospect.id}")).json()["do_not_contact"] is True
    assert (await async_client.get(f"{BASE}/prospects/{other.id}")).json()["do_not_contact"] is False
    page = (await async_client.get(f"{BASE}/prospects")).json()["data"]
    assert {p["id"]: p["do_not_contact"] for p in page} == {str(prospect.id): True, str(other.id): False}

    for body in ({}, {"phone": "12345"}, {"email": "nope"}, {"domain": "localhost"}):
        assert (await async_client.post(f"{BASE}/prospects/do-not-contact", json=body)).status_code == 422, body

    entry_id = res.json()[0]["id"]
    act_as(VIK, WORKER)
    denied = await async_client.delete(f"{BASE}/prospects/do-not-contact/{entry_id}")
    assert _detail(denied)["meta"]["required_permission"] == "revenue.prospect.manage"
    act_as(VIK, WORKER | {"revenue.prospect.manage"})
    assert (await async_client.delete(f"{BASE}/prospects/do-not-contact/{entry_id}")).status_code == 204
    missing = await async_client.delete(f"{BASE}/prospects/do-not-contact/{entry_id}")
    assert (missing.status_code, _detail(missing)["code"]) == (404, "DO_NOT_CONTACT_ENTRY_NOT_FOUND")


async def test_do_not_contact_entries_of_another_organization_do_not_count(async_client, db_session):
    from models.prospect import ProspectDoNotContact

    db_session.add(ProspectDoNotContact(organization_id=OTHER_ORG, kind="email", value="sam@acme.example", created_by=uuid.uuid4()))
    await db_session.commit()
    prospect = await make_prospect(db_session, country="US", contact_email="sam@acme.example")
    assert (await async_client.post(f"{BASE}/prospects/{prospect.id}/lead")).status_code == 201
    assert (await async_client.get(f"{BASE}/prospects/do-not-contact")).json() == []


# ---------------------------------------------------------------- the normal forms


async def test_normal_forms():
    from services.prospect_rules import email_domain, normalize_country, normalize_domain, normalize_email, normalize_phone

    assert normalize_phone("+91 98765-43210") == "+919876543210"
    assert normalize_phone("0044 20 7123 4567") == "+442071234567"
    assert normalize_phone("98765 43210") is None and normalize_phone("+12") is None and normalize_phone(None) is None
    assert normalize_domain("HTTPS://WWW.Acme.example:8080/a?b#c") == "acme.example"
    assert normalize_domain("someone@Acme.example") == "acme.example"
    assert normalize_domain("localhost") is None
    assert normalize_email(" A@B.com ") == "a@b.com" and normalize_email("ab") is None
    assert email_domain("A@Sub.Acme.example") == "sub.acme.example"
    assert normalize_country(" in ") == "IN" and normalize_country("") is None
