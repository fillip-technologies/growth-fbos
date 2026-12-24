"""
Regression tests for the first review of prospecting: credits and Apollo failures, country rules,
do-not-contact, concurrency-minded locking, and the smaller corrections.
"""

import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select, update

from config import settings
from models.lead import Lead
from models.prospect import Prospect, ProspectCreditUse
from services import prospect_credits, prospect_service
from services.apollo_client import ApolloClient
from services.prospect_rules import normalize_email, normalize_phone
from services.versioning import check_version
from tests.conftest import TEST_USER_ID
from tests.prospect_helpers import (  # noqa: F401  (fixtures)
    API_KEY,
    BASE,
    OTHER_ORG,
    apollo,
    json_response,
    make_prospect,
    match_body,
    prospecting_on,
)
from tests.test_lead_ownership import VIK, _lead, act_as
from tests.test_prospect_reveals import MOBILE_REVEALER, SPENDER, _detail, _uses, _usage

pytestmark = pytest.mark.asyncio

MANAGER = SPENDER | {"revenue.prospect.manage", "revenue.prospect.reveal_mobile"}


# ---------------------------------------------------------------- 1 locking reads


async def test_the_reservation_reads_the_totals_and_open_holds_with_a_locking_read(async_client, apollo, db_session, monkeypatch):
    seen = {"totals": [], "open": []}
    real_totals, real_open = prospect_credits.month_totals, prospect_credits.open_use

    async def totals(session, org_id, month, *, lock=False):
        seen["totals"].append(lock)
        return await real_totals(session, org_id, month, lock=lock)

    async def open_use(session, org_id, kind, **kwargs):
        seen["open"].append((kind, kwargs.get("lock", False)))
        return await real_open(session, org_id, kind, **kwargs)

    monkeypatch.setattr(prospect_credits, "month_totals", totals)
    monkeypatch.setattr(prospect_credits, "open_use", open_use)
    prospect = await make_prospect(db_session, country="US")
    lead = await _lead(async_client, contact_name="Asha Rao", company_name="Acme")
    apollo.script("match", json_response(match_body()), json_response(match_body()))

    await async_client.post(f"{BASE}/prospects/{prospect.id}/email-reveal")
    await async_client.post(f"{BASE}/leads/{lead['id']}/find-contact")

    assert seen["totals"] == [True, True]  # both reservations
    assert [lock for _, lock in seen["open"]] == [True, True]


async def test_the_locking_read_is_emitted_as_for_update_on_mariadb():
    from sqlalchemy.dialects import mysql

    from models.prospect import ProspectCreditUse as Use

    query = select(Use.id).where(Use.status == "reserved").with_for_update()
    assert "FOR UPDATE" in str(query.compile(dialect=mysql.dialect()))


# ---------------------------------------------------------------- 2 anything but success is an error


@pytest.mark.parametrize(
    ("status", "code", "http", "released"),
    [(402, "APOLLO_OUT_OF_CREDITS", 502, True), (404, "APOLLO_UNEXPECTED_RESPONSE", 502, True),
     (409, "APOLLO_UNEXPECTED_RESPONSE", 502, True), (302, "APOLLO_UNEXPECTED_RESPONSE", 502, False)],
)
async def test_an_unexpected_status_is_an_error_not_a_not_found(async_client, apollo, db_session, status, code, http, released):
    prospect = await make_prospect(db_session, country="US")
    apollo.script("match", json_response({}, status))

    res = await async_client.post(f"{BASE}/prospects/{prospect.id}/email-reveal")

    assert (res.status_code, _detail(res)["code"]) == (http, code)
    [use] = await _uses(db_session)
    assert use.status == ("released" if released else "reserved")


@pytest.mark.parametrize("status", [402, 404, 409, 302])
async def test_a_search_never_turns_an_unexpected_status_into_no_results(async_client, apollo, status):
    apollo.script("search", json_response({}, status))
    res = await async_client.post(f"{BASE}/prospects/apollo-search", json={"filters": {"q_keywords": "x"}})
    assert res.status_code == 502
    assert _detail(res)["code"] == ("APOLLO_OUT_OF_CREDITS" if status == 402 else "APOLLO_UNEXPECTED_RESPONSE")


async def test_only_the_poll_reads_404_and_410(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="IN")
    apollo.script("match", json_response(match_body(phone_status="pending", request_id="r-1")))
    await async_client.post(f"{BASE}/prospects/{prospect.id}/mobile-reveal")
    apollo.script("poll", json_response({}, 500))
    res = await async_client.post(f"{BASE}/prospects/{prospect.id}/mobile-reveal/poll")
    assert _detail(res)["code"] == "APOLLO_UNAVAILABLE"


# ---------------------------------------------------------------- 3 clipping


async def test_external_text_is_cut_to_each_columns_length(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="US")
    long = "x" * 400
    apollo.script("match", json_response(match_body(city=long, state=long, name=long)))

    res = await async_client.post(f"{BASE}/prospects/{prospect.id}/email-reveal")

    shown = res.json()["prospect"]
    assert (len(shown["city"]), len(shown["region"]), len(shown["contact_name"])) == (100, 100, 255)


# ---------------------------------------------------------------- 4 mobile price


@pytest.mark.parametrize(("body", "spent"), [
    ({"credits_consumed": 1, "people": [{"phone_numbers": [{"sanitized_number": "+919876543210", "type_cd": "mobile"}]}]}, 9),
    ({"credits_consumed": 0, "people": [{"phone_numbers": []}]}, 1),
    ({"credits_consumed": 50, "people": [{"phone_numbers": [{"sanitized_number": "+919876543210"}]}]}, 9),
])
async def test_a_mobile_is_settled_at_our_known_price_whatever_apollo_reports(async_client, apollo, db_session, body, spent):
    prospect = await make_prospect(db_session, country="IN")
    apollo.script("match", json_response(match_body(phone_status="pending", request_id="r-2")))
    await async_client.post(f"{BASE}/prospects/{prospect.id}/mobile-reveal")
    apollo.script("poll", json_response({"webhook_result": body}))

    res = await async_client.post(f"{BASE}/prospects/{prospect.id}/mobile-reveal/poll")

    assert res.json()["credits_spent"] == spent
    [use] = await _uses(db_session)
    assert use.spent == spent


# ---------------------------------------------------------------- 5 resolving stuck holds


async def _stuck_email(async_client, apollo, db_session, minutes_old=30):
    prospect = await make_prospect(db_session, country="US")
    prospect_id = prospect.id
    apollo.script("match", httpx.ReadTimeout("slow"))
    await async_client.post(f"{BASE}/prospects/{prospect_id}/email-reveal")
    [use] = await _uses(db_session)
    use_id = use.id
    await db_session.execute(
        update(ProspectCreditUse).where(ProspectCreditUse.id == use_id)
        .values(created_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=minutes_old))
    )
    await db_session.commit()
    return prospect_id, use_id


async def test_a_manager_resolves_a_timed_out_hold_as_not_charged_and_the_reveal_can_be_retried(async_client, apollo, db_session):
    prospect_id, use_id = await _stuck_email(async_client, apollo, db_session)
    url = f"{BASE}/prospects/credit-uses/{use_id}/resolution"

    res = await async_client.post(url, json={"outcome": "not_charged"})

    assert res.status_code == 200, res.text
    assert (res.json()["status"], res.json()["spent"], res.json()["id"]) == ("released", 0, str(use_id))
    assert (await _usage(async_client))["held"] == 0
    apollo.script("match", json_response(match_body()))
    assert (await async_client.post(f"{BASE}/prospects/{prospect_id}/email-reveal")).json()["credits_spent"] == 1
    again = await async_client.post(url, json={"outcome": "charged"})
    assert (again.status_code, _detail(again)["code"]) == (409, "CREDIT_USE_NOT_OPEN")


async def test_a_manager_resolves_a_hold_as_charged_and_it_is_not_paid_again(async_client, apollo, db_session):
    prospect_id, use_id = await _stuck_email(async_client, apollo, db_session)

    res = await async_client.post(f"{BASE}/prospects/credit-uses/{use_id}/resolution", json={"outcome": "charged"})

    assert (res.json()["status"], res.json()["spent"]) == ("settled", 1)
    usage = await _usage(async_client)
    assert (usage["spent"], usage["held"]) == (1, 0)
    again = await async_client.post(f"{BASE}/prospects/{prospect_id}/email-reveal")
    assert again.json()["already_revealed"] is True and apollo.count("match") == 1


async def test_a_recent_hold_and_a_pending_mobile_cannot_be_resolved(async_client, apollo, db_session):
    _, young = await _stuck_email(async_client, apollo, db_session, minutes_old=1)
    res = await async_client.post(f"{BASE}/prospects/credit-uses/{young}/resolution", json={"outcome": "not_charged"})
    assert (res.status_code, _detail(res)["code"]) == (409, "CREDIT_USE_TOO_RECENT")

    prospect = await make_prospect(db_session, country="IN")
    prospect_id = prospect.id
    apollo.script("match", json_response(match_body(phone_status="pending", request_id="r-3")))
    await async_client.post(f"{BASE}/prospects/{prospect_id}/mobile-reveal")
    mobile = (await async_client.get(f"{BASE}/prospects/credit-usage")).json()["uses"]
    mobile_use = next(u["id"] for u in mobile if u["kind"] == "mobile")
    await db_session.execute(update(ProspectCreditUse).where(ProspectCreditUse.id == uuid.UUID(mobile_use)).values(
        created_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)))
    await db_session.commit()
    res = await async_client.post(f"{BASE}/prospects/credit-uses/{mobile_use}/resolution", json={"outcome": "not_charged"})
    assert (res.status_code, _detail(res)["code"]) == (409, "REVEAL_STILL_PENDING")


async def test_a_failed_mobile_is_cleared_by_resolving_so_it_can_be_retried(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="IN")
    prospect_id = prospect.id
    apollo.script("match", json_response(match_body(phone_status="pending", request_id="r-4")))
    await async_client.post(f"{BASE}/prospects/{prospect_id}/mobile-reveal")
    apollo.script("poll", json_response({}, 410))
    assert (await async_client.post(f"{BASE}/prospects/{prospect_id}/mobile-reveal/poll")).json()["phone_status"] == "failed"
    assert (await async_client.post(f"{BASE}/prospects/{prospect_id}/mobile-reveal")).json()["already_revealed"] is True
    [use] = await _uses(db_session)
    use_id = use.id
    await db_session.execute(update(ProspectCreditUse).where(ProspectCreditUse.id == use_id).values(
        created_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)))
    await db_session.commit()

    done = await async_client.post(f"{BASE}/prospects/credit-uses/{use_id}/resolution", json={"outcome": "not_charged"})
    assert done.status_code == 200
    assert (await async_client.get(f"{BASE}/prospects/{prospect_id}")).json()["phone_status"] is None
    apollo.script("match", json_response(match_body(phone_status="pending", request_id="r-5")))
    retry = await async_client.post(f"{BASE}/prospects/{prospect_id}/mobile-reveal")
    assert (retry.json()["phone_status"], retry.json()["already_revealed"]) == ("pending", False)


async def test_resolution_needs_manage_and_stays_in_the_organization(async_client, apollo, db_session):
    _, use_id = await _stuck_email(async_client, apollo, db_session)
    act_as(VIK, SPENDER)
    denied = await async_client.post(f"{BASE}/prospects/credit-uses/{use_id}/resolution", json={"outcome": "charged"})
    assert _detail(denied)["meta"]["required_permission"] == "revenue.prospect.manage"
    act_as(VIK, MANAGER)
    foreign = ProspectCreditUse(
        organization_id=OTHER_ORG, provider="apollo", month="2026-12", kind="email", reserved=1, actor_user_id=uuid.uuid4(),
        status="reserved", created_at=datetime(2026, 1, 1),
    )
    db_session.add(foreign)
    await db_session.commit()
    res = await async_client.post(f"{BASE}/prospects/credit-uses/{foreign.id}/resolution", json={"outcome": "charged"})
    assert (res.status_code, _detail(res)["code"]) == (404, "CREDIT_USE_NOT_FOUND")
    assert (await async_client.post(f"{BASE}/prospects/credit-uses/{use_id}/resolution", json={"outcome": "maybe"})).status_code == 422


# ---------------------------------------------------------------- 6 and 7 country rule meaning


async def test_email_allowed_covers_email_and_mobile_call_only_the_mobile_only_blocked_nothing(async_client, apollo, db_session):
    india_email = (await make_prospect(db_session, country="IN")).id  # default: email_allowed
    india_mobile = (await make_prospect(db_session, country="IN")).id
    apollo.script("match", json_response(match_body()), json_response(match_body(phone_status="pending", request_id="r-6")))
    assert (await async_client.post(f"{BASE}/prospects/{india_email}/email-reveal")).json()["credits_spent"] == 1
    assert (await async_client.post(f"{BASE}/prospects/{india_mobile}/mobile-reveal")).json()["phone_status"] == "pending"

    await async_client.put(f"{BASE}/prospects/country-rules/FR", json={"rule": "call_only"})
    france = (await make_prospect(db_session, country="FR")).id
    refused = await async_client.post(f"{BASE}/prospects/{france}/email-reveal")
    assert _detail(refused)["code"] == "COUNTRY_BLOCKED"
    assert (await async_client.post(f"{BASE}/prospects/{france}/lead")).status_code == 201  # call only still allows a lead

    spain = (await make_prospect(db_session, country="ES")).id
    for route in ("email-reveal", "mobile-reveal"):
        assert _detail(await async_client.post(f"{BASE}/prospects/{spain}/{route}"))["code"] == "COUNTRY_BLOCKED"


async def test_a_mobile_reveal_in_a_call_only_country_does_not_store_the_email_apollo_returns(async_client, apollo, db_session):
    await async_client.put(f"{BASE}/prospects/country-rules/FR", json={"rule": "call_only"})
    prospect = await make_prospect(db_session, country="FR")
    prospect_id = prospect.id
    apollo.script("match", json_response(match_body(phone_status="pending", request_id="r-7", country="France")))

    res = await async_client.post(f"{BASE}/prospects/{prospect_id}/mobile-reveal")

    shown = res.json()["prospect"]
    assert shown["contact_email"] is None and shown["email_revealed_at"] is None
    assert shown["contact_name"] == "Asha Rao"


# ---------------------------------------------------------------- 8 country comes from the server


async def test_a_country_search_sends_the_country_itself_and_qualifies_city_text(async_client, apollo):
    apollo.script("search", json_response({"total_entries": 0, "people": []}))
    res = await async_client.post(
        f"{BASE}/prospects/apollo-search",
        json={"filters": {"country": "US", "person_locations": ["Austin", "Chicago, United States"]}},
    )
    assert res.status_code == 200
    assert apollo.calls[0].url.params.get_list("person_locations[]") == ["Austin, United States", "Chicago, United States"]
    assert (res.json()["country"], res.json()["person_locations"]) == ("US", ["Austin, United States", "Chicago, United States"])

    apollo.script("search", json_response({"total_entries": 0, "people": []}))
    await async_client.post(f"{BASE}/prospects/apollo-search", json={"filters": {"country": "GB"}})
    assert apollo.calls[1].url.params.get_list("person_locations[]") == ["United Kingdom"]


async def test_a_conflicting_or_unsupported_country_is_refused(async_client, apollo):
    for locations in (["United Kingdom"], ["London, UK"], ["Paris, France"]):
        res = await async_client.post(
            f"{BASE}/prospects/apollo-search", json={"filters": {"country": "US", "person_locations": locations}}
        )
        assert (res.status_code, _detail(res)["code"]) == (422, "CONFLICTING_LOCATION"), locations
    res = await async_client.post(f"{BASE}/prospects/apollo-search", json={"filters": {"country": "XX", "q_keywords": "a"}})
    assert _detail(res)["code"] == "COUNTRY_NOT_SUPPORTED"
    assert apollo.calls == []


async def test_apollos_country_replaces_ours_after_a_reveal(async_client, apollo, db_session):
    uk_as_us = await make_prospect(db_session, country="US")
    unknown_name = await make_prospect(db_session, country="US")
    same = await make_prospect(db_session, country="US")
    ids = [uk_as_us.id, unknown_name.id, same.id]
    apollo.script(
        "match",
        json_response(match_body(country="United Kingdom")),
        json_response(match_body(country="Atlantis")),
        json_response(match_body(country="United States")),
    )

    first = (await async_client.post(f"{BASE}/prospects/{ids[0]}/email-reveal")).json()
    assert first["country_changed"] is True and first["prospect"]["country"] == "GB"
    assert first["prospect"]["country_rule"]["rule"] == "email_allowed" and first["contact_stored"] is True
    assert first["prospect"]["contact_email"] == "asha@acme.example"

    second = (await async_client.post(f"{BASE}/prospects/{ids[1]}/email-reveal")).json()
    assert (second["prospect"]["country"], second["prospect"]["country_rule"]["rule"]) == (None, "blocked")
    assert (second["contact_stored"], second["withheld_reason"], second["credits_spent"]) == (False, "country_rule", 1)
    assert second["prospect"]["contact_email"] is None and second["prospect"]["email_revealed_at"] is not None

    third = (await async_client.post(f"{BASE}/prospects/{ids[2]}/email-reveal")).json()
    assert third["country_changed"] is False and third["contact_stored"] is True


async def test_a_corrected_country_that_does_not_allow_the_channel_withholds_the_contact(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="US")
    apollo.script("match", json_response(match_body(country="Germany")))
    res = (await async_client.post(f"{BASE}/prospects/{prospect.id}/email-reveal")).json()
    assert (res["prospect"]["country"], res["contact_stored"], res["withheld_reason"]) == ("DE", False, "country_rule")
    assert res["prospect"]["contact_email"] is None


# ---------------------------------------------------------------- 9 and 10 do not contact


async def test_find_contact_does_not_write_a_listed_email_or_domain_but_counts_the_credit(async_client, apollo, db_session):
    lead = await _lead(async_client, contact_name="Asha Rao", company_name="Acme")
    await async_client.post(f"{BASE}/prospects/do-not-contact", json={"email": "asha@acme.example"})
    apollo.script("match", json_response(match_body()))

    res = (await async_client.post(f"{BASE}/leads/{lead['id']}/find-contact")).json()

    assert (res["filled"], res["credits_spent"], res["not_filled_reason"]) == ([], 1, "do_not_contact")
    assert res["lead"]["contact_email"] is None and res["lead"]["version"] == lead["version"]
    assert len(await _uses(db_session)) == 1

    other = await _lead(async_client, contact_name="Ravi Kumar", company_name="Beta")
    await async_client.post(f"{BASE}/prospects/do-not-contact", json={"domain": "listed.example"})
    apollo.script("match", json_response(match_body(email="r@listed.example", domain="listed.example")))
    res = (await async_client.post(f"{BASE}/leads/{other['id']}/find-contact")).json()
    assert (res["filled"], res["not_filled_reason"], res["lead"]["company_name"]) == ([], "do_not_contact", "Beta")


async def test_a_prospect_reveal_does_not_store_a_listed_email(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="US")
    await async_client.post(f"{BASE}/prospects/do-not-contact", json={"email": "asha@acme.example"})
    apollo.script("match", json_response(match_body()))
    res = (await async_client.post(f"{BASE}/prospects/{prospect.id}/email-reveal")).json()
    assert (res["contact_stored"], res["withheld_reason"], res["prospect"]["contact_email"]) == (False, "do_not_contact", None)


def test_local_indian_numbers_are_read_as_plus_91():
    for raw in ("98765 43210", "098765-43210", "91 98765 43210", "919876543210", "+91 98765 43210", "0091 98765 43210"):
        assert normalize_phone(raw, "IN") == "+919876543210", raw
    for raw in ("12345 67890", "98765 4321", "5551234567", "", None):
        assert normalize_phone(raw, "IN") is None, raw
    assert normalize_phone("98765 43210") is None and normalize_phone("98765 43210", "US") is None
    assert normalize_phone("+1 512 555 0100", "IN") == "+15125550100"


async def test_a_leads_local_indian_number_is_checked_against_the_list(async_client, apollo, db_session):
    lead = await _lead(async_client, contact_name="Asha Rao", company_name="Acme", contact_phone="98765 43210")
    added = await async_client.post(f"{BASE}/prospects/do-not-contact", json={"phone": "098765 43210"})
    assert added.json()[0]["value"] == "+919876543210"

    res = await async_client.post(f"{BASE}/leads/{lead['id']}/find-contact")

    assert (res.status_code, _detail(res)["code"]) == (409, "DO_NOT_CONTACT")
    assert apollo.calls == []
    # An explicit country on the lead decides how its local numbers read.
    us_lead = await _lead(async_client, contact_name="Sam Lee", company_name="Acme", contact_phone="98765 43210", attributes={"country": "US"})
    apollo.script("match", json_response(match_body()))
    assert (await async_client.post(f"{BASE}/leads/{us_lead['id']}/find-contact")).status_code == 200


async def test_a_prospects_local_number_is_matched_by_its_country(async_client, db_session):
    prospect = await make_prospect(db_session, country="IN", contact_phone="+919876543210")
    await async_client.post(f"{BASE}/prospects/do-not-contact", json={"phone": "98765 43210"})
    assert (await async_client.get(f"{BASE}/prospects/{prospect.id}")).json()["do_not_contact"] is True
    patched = await async_client.patch(
        f"{BASE}/prospects/{prospect.id}", json={"contact_phone": "09876543211"}, headers={"If-Match": '"1"'}
    )
    assert patched.json()["contact_phone"] == "+919876543211"


# ---------------------------------------------------------------- 11 locking before working


async def test_working_a_prospect_locks_its_row_first(async_client, db_session, monkeypatch):
    prospect = await make_prospect(db_session, country="US")
    locks = []
    real = prospect_service.get_prospect_row

    async def spy(session, org_id, prospect_id, *, for_update=False):
        locks.append(for_update)
        return await real(session, org_id, prospect_id, for_update=for_update)

    monkeypatch.setattr(prospect_service, "get_prospect_row", spy)
    url = f"{BASE}/prospects/{prospect.id}"
    await async_client.post(f"{url}/shortlist")
    await async_client.post(f"{url}/reject", json={"reason": "x"})
    await async_client.post(f"{url}/assign", json={"to_user_id": str(TEST_USER_ID)})
    await async_client.patch(url, json={"city": "Pune"}, headers={"If-Match": '"4"'})
    await async_client.post(f"{url}/lead")
    assert locks and all(locks)


# ---------------------------------------------------------------- 12 free mail


async def test_free_mail_domains_do_not_match_and_cannot_be_listed(async_client, db_session):
    db_session.add(Lead(
        organization_id=prospect_org(), name="LD-1", contact_name="Other", contact_email="someone@gmail.com", status="new", version=1,
    ))
    await db_session.commit()
    prospect = await make_prospect(db_session, country="US", contact_email="asha@gmail.com", company_name="Qwerty Works")
    assert (await async_client.get(f"{BASE}/prospects/{prospect.id}/matches")).json() == {"leads": [], "customers": []}

    same = await make_prospect(db_session, country="US", contact_email="someone@gmail.com", company_name="Qwerty Works")
    matches = (await async_client.get(f"{BASE}/prospects/{same.id}/matches")).json()
    assert [m["reasons"] for m in matches["leads"]] == [["email"]]  # the exact address still matches

    res = await async_client.post(f"{BASE}/prospects/do-not-contact", json={"domain": "GMAIL.com"})
    assert (res.status_code, _detail(res)["code"]) == (422, "FREE_MAIL_DOMAIN")
    await async_client.post(f"{BASE}/prospects/do-not-contact", json={"email": "x@gmail.com"})
    assert (await async_client.get(f"{BASE}/prospects/{prospect.id}")).json()["do_not_contact"] is False


def prospect_org():
    from tests.conftest import TEST_ORG_ID

    return TEST_ORG_ID


# ---------------------------------------------------------------- 13 and 14 header and address shape


@pytest.mark.parametrize("header", ["abc", '"3a"', "", "W/", "1 2", "99999999999999999999"])
async def test_a_malformed_if_match_is_a_400_not_a_500(async_client, db_session, header):
    prospect = await make_prospect(db_session, country="US")
    res = await async_client.patch(f"{BASE}/prospects/{prospect.id}", json={"city": "x"}, headers={"If-Match": header})
    assert (res.status_code, _detail(res)["code"]) == (400, "INVALID_IF_MATCH")
    shortlist = await async_client.post(f"{BASE}/prospects/{prospect.id}/shortlist", headers={"If-Match": header})
    assert shortlist.status_code == 400


async def test_a_well_formed_if_match_still_works_and_the_shared_check_is_untouched(async_client, db_session):
    prospect = await make_prospect(db_session, country="US")
    ok = await async_client.patch(f"{BASE}/prospects/{prospect.id}", json={"city": "x"}, headers={"If-Match": 'W/"1"'})
    assert ok.status_code == 200
    with pytest.raises(ValueError):
        check_version("abc", 1)  # others' behaviour is as it was


def test_email_shape():
    good = ["a@b.co", "Asha.Rao+x@Sub.Acme.example", "o'neil@acme.example", "a_b-c@acme-corp.com"]
    bad = ["a@b", "@b.com", "a@@b.com", "a b@c.com", "a@b..com", ".a@b.com", "a.@b.com", "a@-b.com", "a@b.c", "a@b.com.", "", None, "x" * 70 + "@a.com"]
    assert [normalize_email(e) for e in good] == [e.lower() for e in good]
    assert [normalize_email(e) for e in bad] == [None] * len(bad)


# ---------------------------------------------------------------- 15 rejected and linked leads


async def test_a_rejected_prospect_is_not_revealed(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="US", status="rejected")
    for route in ("email-reveal", "mobile-reveal"):
        res = await async_client.post(f"{BASE}/prospects/{prospect.id}/{route}")
        assert (res.status_code, _detail(res)["code"]) == (409, "PROSPECT_REJECTED")
    assert apollo.calls == [] and await _uses(db_session) == []


async def test_a_reveal_for_a_prospect_that_is_a_lead_fills_the_leads_blanks_and_its_history(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="US", contact_name="Asha Ra***")
    prospect_id = prospect.id
    lead = (await async_client.post(f"{BASE}/prospects/{prospect_id}/lead")).json()["lead"]
    apollo.script("match", json_response(match_body()))

    res = await async_client.post(f"{BASE}/prospects/{prospect_id}/email-reveal")
    assert res.status_code == 200
    db_session.expire_all()

    filled = (await async_client.get(f"{BASE}/leads/{lead['id']}")).json()
    assert filled["contact_email"] == "asha@acme.example" and filled["version"] == lead["version"] + 1
    events = (await async_client.get(f"{BASE}/leads/{lead['id']}/events")).json()
    assert events[-1]["event"] == "details_changed"
    assert events[-1]["changes"] == {"contact_email": {"from": None, "to": "asha@acme.example"}}


async def test_a_mobile_poll_fills_the_linked_leads_phone_unless_the_lead_is_frozen(async_client, apollo, db_session):
    open_prospect = await make_prospect(db_session, country="IN")
    frozen_prospect = await make_prospect(db_session, country="IN", company_name="Zenith Mills")
    ids = [open_prospect.id, frozen_prospect.id]
    leads = []
    for i in ids:
        res = await async_client.post(f"{BASE}/prospects/{i}/lead")
        assert res.status_code == 201, res.text
        leads.append(res.json()["lead"])
    frozen_row = (await db_session.execute(select(Lead).where(Lead.id == uuid.UUID(leads[1]["id"])))).scalar_one()
    frozen_row.status = "qualified"
    await db_session.commit()
    apollo.script(
        "match", json_response(match_body(phone_status="pending", request_id="r-8")),
        json_response(match_body(phone_status="pending", request_id="r-9")),
    )
    for prospect_id in ids:
        await async_client.post(f"{BASE}/prospects/{prospect_id}/mobile-reveal")
    number = {"webhook_result": {"people": [{"phone_numbers": [{"sanitized_number": "+919876543210", "type_cd": "mobile"}]}]}}
    apollo.script("poll", json_response(number), json_response(number))
    for prospect_id in ids:
        assert (await async_client.post(f"{BASE}/prospects/{prospect_id}/mobile-reveal/poll")).json()["phone_status"] == "revealed"
    db_session.expire_all()

    assert (await async_client.get(f"{BASE}/leads/{leads[0]['id']}")).json()["contact_phone"] == "+919876543210"
    assert (await async_client.get(f"{BASE}/leads/{leads[1]['id']}")).json()["contact_phone"] is None
    # The mobile reveal also gave the email (India is email_allowed): the open lead has it too.
    assert (await async_client.get(f"{BASE}/leads/{leads[0]['id']}")).json()["contact_email"] == "asha@acme.example"


async def test_a_blank_only_fill_never_overwrites_the_linked_lead(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="US")
    prospect_id = prospect.id
    lead = (await async_client.post(f"{BASE}/prospects/{prospect_id}/lead")).json()["lead"]
    await async_client.patch(f"{BASE}/leads/{lead['id']}", json={"contact_email": "mine@own.example"}, headers={"If-Match": f'"{lead["version"]}"'})
    apollo.script("match", json_response(match_body()))
    await async_client.post(f"{BASE}/prospects/{prospect_id}/email-reveal")
    db_session.expire_all()
    assert (await async_client.get(f"{BASE}/leads/{lead['id']}")).json()["contact_email"] == "mine@own.example"


# ---------------------------------------------------------------- 16 to 18 smaller corrections


async def test_the_consent_text_names_the_source(async_client, db_session):
    prospect = await make_prospect(db_session, country="US")
    lead = (await async_client.post(f"{BASE}/prospects/{prospect.id}/lead")).json()["lead"]
    consent = lead["attributes"]["consent"]
    assert consent["text"] == "Found through apollo; not asked for consent."
    assert consent["given"] is False


async def test_unknown_status_and_source_filters_are_422(async_client):
    for params in ({"status": "bogus"}, {"source": "bogus"}):
        res = await async_client.get(f"{BASE}/prospects", params=params)
        assert res.status_code == 422, params
    assert (await async_client.get(f"{BASE}/prospects", params={"status": "new", "source": "apollo"})).status_code == 200


async def test_availability_is_open_to_any_signed_in_person(async_client, monkeypatch):
    from dependencies import get_actor
    from main import app
    from services.identity_client import Actor

    own = (await async_client.get(f"{BASE}/prospects/availability")).json()
    assert own == {"available": True, "apollo_configured": True}

    monkeypatch.setattr(settings, "apollo_api_key", "")
    assert (await async_client.get(f"{BASE}/prospects/availability")).json() == {"available": True, "apollo_configured": False}
    monkeypatch.setattr(settings, "apollo_api_key", API_KEY)

    async def other_org_nobody() -> Actor:
        return Actor(user_id=VIK, organization_id=OTHER_ORG, user_type="employee", name="V", permissions=frozenset())

    app.dependency_overrides[get_actor] = other_org_nobody
    assert (await async_client.get(f"{BASE}/prospects/availability")).json() == {"available": False, "apollo_configured": False}

    monkeypatch.setattr(settings, "prospecting_organization_id", None)
    assert (await async_client.get(f"{BASE}/prospects/availability")).json() == {"available": False, "apollo_configured": False}

    async def own_org_nobody() -> Actor:
        from tests.conftest import TEST_ORG_ID

        return Actor(user_id=VIK, organization_id=TEST_ORG_ID, user_type="employee", name="V", permissions=frozenset())

    monkeypatch.setattr(settings, "prospecting_organization_id", OTHER_ORG)
    app.dependency_overrides[get_actor] = own_org_nobody
    assert (await async_client.get(f"{BASE}/prospects/availability")).json()["available"] is False
