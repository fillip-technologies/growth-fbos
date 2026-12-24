"""
Revealing contacts through Apollo: credits are held before the call and settled after, never twice
for one person, bounded by the monthly limit; "find contact" on a lead.
"""

import logging
import uuid
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import select

from config import settings
from models.lead import Lead
from models.prospect import ProspectCreditUse
from services.apollo_client import (
    ApolloAuthError,
    ApolloClient,
    ApolloRateLimitError,
    ApolloRejectedError,
    ApolloResultGone,
    ApolloResultPending,
    ApolloTimeoutError,
    ApolloUnavailableError,
)
from services.prospect_credits import current_month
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
from tests.test_lead_ownership import ASHA, SALES_MANAGER, VIK, _lead, act_as

pytestmark = pytest.mark.asyncio

SPENDER = frozenset({"revenue.prospect.read", "revenue.prospect.write", "revenue.prospect.spend_credits", "revenue.lead.read", "revenue.lead.write"})
MOBILE_REVEALER = SPENDER | {"revenue.prospect.reveal_mobile"}


def _detail(res) -> dict:
    return res.json()["detail"]


async def _uses(db_session) -> list[ProspectCreditUse]:
    db_session.expire_all()
    return list((await db_session.execute(select(ProspectCreditUse).order_by(ProspectCreditUse.created_at))).scalars())


async def _usage(client) -> dict:
    res = await client.get(f"{BASE}/prospects/credit-usage")
    assert res.status_code == 200, res.text
    return res.json()


# ---------------------------------------------------------------- email reveal


async def test_an_email_reveal_holds_credits_before_the_call_and_settles_after(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="US", source_ref="ap-1")
    prospect_id = prospect.id
    seen = {}

    def during_call(request: httpx.Request) -> None:
        # Nothing may be open on the database while Apollo is being asked, and the hold is already committed.
        seen["in_transaction"] = db_session.in_transaction()
        seen["params"] = dict(request.url.params)

    apollo.during = during_call
    apollo.script("match", json_response(match_body()))

    res = await async_client.post(f"{BASE}/prospects/{prospect_id}/email-reveal")

    assert res.status_code == 200, res.text
    assert seen["in_transaction"] is False
    assert seen["params"]["id"] == "ap-1" and "reveal_phone_number" not in seen["params"]
    body = res.json()
    assert (body["already_revealed"], body["credits_spent"]) == (False, 1)
    shown = body["prospect"]
    assert (shown["contact_email"], shown["contact_name"], shown["contact_title"], shown["city"], shown["region"]) == (
        "asha@acme.example", "Asha Rao", "Founder", "Pune", "Maharashtra"
    )
    assert (shown["domain"], shown["industry"], shown["employee_count"], shown["website"]) == (
        "acme.example", "retail", 40, "http://www.acme.example"
    )
    assert shown["email_revealed_at"] is not None and shown["details"]["email_status"] == "verified"
    [use] = await _uses(db_session)
    assert (use.status, use.reserved, use.spent, use.kind, use.prospect_id, use.actor_user_id) == (
        "settled", 1, 1, "email", prospect_id, TEST_USER_ID
    )
    usage = await _usage(async_client)
    assert (usage["month"], usage["limit"], usage["spent"], usage["held"], usage["remaining"]) == (current_month(), 1000, 1, 0, 999)
    assert usage["uses"][0]["status"] == "settled"


async def test_the_same_person_is_never_paid_for_twice(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="US")
    apollo.script("match", json_response(match_body()), json_response(match_body(email="other@acme.example")))
    url = f"{BASE}/prospects/{prospect.id}/email-reveal"

    await async_client.post(url)
    second = await async_client.post(url)

    assert second.status_code == 200
    assert (second.json()["already_revealed"], second.json()["credits_spent"]) == (True, 0)
    assert second.json()["prospect"]["contact_email"] == "asha@acme.example"
    assert apollo.count("match") == 1
    assert len(await _uses(db_session)) == 1


async def test_a_reveal_that_finds_no_one_costs_nothing_and_can_be_tried_again(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="US")
    apollo.script("match", json_response({"person": None}), json_response(match_body()))
    url = f"{BASE}/prospects/{prospect.id}/email-reveal"

    none = await async_client.post(url)
    assert (none.json()["credits_spent"], none.json()["prospect"]["email_revealed_at"]) == (0, None)
    [use] = await _uses(db_session)
    assert (use.status, use.spent) == ("settled", 0)

    found = await async_client.post(url)
    assert found.json()["credits_spent"] == 1 and apollo.count("match") == 2


async def test_a_locked_email_is_not_stored(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="US")
    apollo.script("match", json_response(match_body(email="email_not_unlocked@acme.example")))
    res = await async_client.post(f"{BASE}/prospects/{prospect.id}/email-reveal")
    assert res.json()["prospect"]["contact_email"] is None


async def test_only_apollo_people_can_be_revealed(async_client, apollo, db_session):
    registry = await make_prospect(db_session, country="GB", source="companies_house", kind="company")
    res = await async_client.post(f"{BASE}/prospects/{registry.id}/email-reveal")
    assert (res.status_code, _detail(res)["code"]) == (409, "PROSPECT_NOT_REVEALABLE")
    assert apollo.calls == []


async def test_country_rules_and_do_not_contact_stop_a_reveal_before_anything_is_held(async_client, apollo, db_session):
    india = await make_prospect(db_session, country="IN")  # reviewed as call only: no email
    await async_client.put(f"{BASE}/prospects/country-rules/IN", json={"rule": "call_only"})
    unknown = await make_prospect(db_session, country=None)
    germany = await make_prospect(db_session, country="DE")
    listed = await make_prospect(db_session, country="US", domain="blocked.example")
    await async_client.post(f"{BASE}/prospects/do-not-contact", json={"domain": "blocked.example"})

    for prospect, code in ((india, "COUNTRY_BLOCKED"), (unknown, "COUNTRY_BLOCKED"), (germany, "COUNTRY_BLOCKED"), (listed, "DO_NOT_CONTACT")):
        res = await async_client.post(f"{BASE}/prospects/{prospect.id}/email-reveal")
        assert (res.status_code, _detail(res)["code"]) == (409, code)
    assert apollo.calls == [] and await _uses(db_session) == []


async def test_the_monthly_limit_holds(async_client, apollo, db_session, monkeypatch):
    monkeypatch.setattr(settings, "apollo_monthly_credit_limit", 2)
    first, second, third = [(await make_prospect(db_session, country="US")).id for _ in range(3)]
    apollo.script("match", json_response(match_body()), json_response(match_body()))

    assert (await async_client.post(f"{BASE}/prospects/{first}/email-reveal")).status_code == 200
    assert (await async_client.post(f"{BASE}/prospects/{second}/email-reveal")).status_code == 200
    refused = await async_client.post(f"{BASE}/prospects/{third}/email-reveal")

    assert (refused.status_code, _detail(refused)["code"]) == (409, "CREDIT_LIMIT_REACHED")
    assert _detail(refused)["meta"] == {"limit": 2, "used": 2, "needed": 1}
    assert apollo.count("match") == 2 and len(await _uses(db_session)) == 2
    assert (await _usage(async_client))["remaining"] == 0


async def test_credits_held_by_an_unfinished_reveal_count_against_the_limit(async_client, apollo, db_session, monkeypatch):
    """A reveal still running holds its worst case, so a second click at the same moment can't pass the limit."""
    monkeypatch.setattr(settings, "apollo_monthly_credit_limit", 9)
    mobile_prospect = (await make_prospect(db_session, country="IN")).id
    email_prospect = (await make_prospect(db_session, country="US")).id
    apollo.script("match", json_response(match_body(phone_status="pending", request_id="req-1")))

    started = await async_client.post(f"{BASE}/prospects/{mobile_prospect}/mobile-reveal")
    assert started.json()["phone_status"] == "pending"
    assert (await _usage(async_client))["held"] == 9

    refused = await async_client.post(f"{BASE}/prospects/{email_prospect}/email-reveal")
    assert _detail(refused)["code"] == "CREDIT_LIMIT_REACHED"
    assert _detail(refused)["meta"] == {"limit": 9, "used": 9, "needed": 1}


async def test_a_timeout_keeps_the_hold_and_blocks_a_second_payment(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="US")
    apollo.script("match", httpx.ReadTimeout("slow"), json_response(match_body()))
    url = f"{BASE}/prospects/{prospect.id}/email-reveal"

    timed_out = await async_client.post(url)

    assert (timed_out.status_code, _detail(timed_out)["code"]) == (504, "APOLLO_TIMEOUT")
    assert _detail(timed_out)["meta"] == {"charge_unknown": True}
    [use] = await _uses(db_session)
    assert (use.status, use.reserved, use.spent) == ("reserved", 1, 0)
    assert (await _usage(async_client))["held"] == 1

    retry = await async_client.post(url)
    assert (retry.status_code, _detail(retry)["code"]) == (409, "REVEAL_IN_PROGRESS")
    assert apollo.count("match") == 1
    assert len(await _uses(db_session)) == 1


@pytest.mark.parametrize(
    ("answer", "code", "http"),
    [
        (json_response({"error_details": {"code": "AUTH.AUTHENTICATION.API_KEY_INVALID"}}, 401), "APOLLO_AUTH_FAILED", 502),
        (json_response({}, 403), "APOLLO_AUTH_FAILED", 502),
        (json_response({}, 422), "APOLLO_REJECTED_REQUEST", 422),
        (json_response({}, 429, {"retry-after": "30"}), "APOLLO_RATE_LIMITED", 429),
        (httpx.ConnectError("refused"), "APOLLO_UNAVAILABLE", 502),
    ],
    ids=["401", "403", "422", "429", "cannot-connect"],
)
async def test_a_call_that_certainly_did_not_charge_releases_the_hold(async_client, apollo, db_session, answer, code, http):
    prospect = await make_prospect(db_session, country="US")
    apollo.script("match", answer, json_response(match_body()))
    url = f"{BASE}/prospects/{prospect.id}/email-reveal"

    res = await async_client.post(url)

    assert (res.status_code, _detail(res)["code"]) == (http, code)
    assert API_KEY not in res.text
    [use] = await _uses(db_session)
    assert (use.status, use.spent) == ("released", 0)
    assert (await _usage(async_client))["held"] == 0
    assert (await async_client.post(url)).status_code == 200  # nothing blocks the next try


async def test_a_server_error_keeps_the_hold_because_the_charge_is_unknown(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="US")
    apollo.script("match", json_response({}, 503))
    res = await async_client.post(f"{BASE}/prospects/{prospect.id}/email-reveal")
    assert (res.status_code, _detail(res)["code"], _detail(res)["meta"]) == (502, "APOLLO_UNAVAILABLE", {"charge_unknown": True})
    [use] = await _uses(db_session)
    assert use.status == "reserved"


async def test_credit_use_is_counted_by_the_india_month(async_client, db_session):
    assert current_month(datetime(2026, 12, 31, 20, 0, tzinfo=timezone.utc)) == "2027-01"
    assert current_month(datetime(2026, 12, 31, 18, 29, tzinfo=timezone.utc)) == "2026-12"

    assert (await async_client.get(f"{BASE}/prospects/credit-usage", params={"month": "2026-11"})).json()["spent"] == 0
    bad = await async_client.get(f"{BASE}/prospects/credit-usage", params={"month": "2026-13"})
    assert _detail(bad)["code"] == "INVALID_FILTER"


async def test_credit_use_of_another_organization_is_not_counted(async_client, apollo, db_session, monkeypatch):
    monkeypatch.setattr(settings, "apollo_monthly_credit_limit", 1)
    db_session.add(ProspectCreditUse(
        organization_id=OTHER_ORG, provider="apollo", month=current_month(), kind="email", reserved=1, spent=1,
        actor_user_id=uuid.uuid4(), status="settled",
    ))
    await db_session.commit()
    prospect = await make_prospect(db_session, country="US")
    apollo.script("match", json_response(match_body()))
    assert (await async_client.post(f"{BASE}/prospects/{prospect.id}/email-reveal")).status_code == 200


# ---------------------------------------------------------------- mobile reveal


async def test_a_mobile_reveal_is_started_then_polled(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="IN", source_ref="ap-9")
    url = f"{BASE}/prospects/{prospect.id}/mobile-reveal"
    apollo.script("match", json_response(match_body(phone_status="pending", request_id="req-77")))

    started = await async_client.post(url)

    assert started.status_code == 200, started.text
    params = dict(apollo.calls[0].url.params)
    assert (params["reveal_phone_number"], params["poll_only"], params["id"]) == ("true", "true", "ap-9")
    assert "webhook_url" not in params
    body = started.json()
    assert (body["phone_status"], body["retry_after_seconds"], body["credits_spent"]) == ("pending", 10, 0)
    assert body["prospect"]["contact_phone"] is None
    [use] = await _uses(db_session)
    assert (use.status, use.reserved, use.kind, use.provider_request_id) == ("reserved", 9, "mobile", "req-77")

    # A second click returns what is stored: no second hold, no second call.
    again = await async_client.post(url)
    assert (again.json()["already_revealed"], again.json()["phone_status"]) == (True, "pending")
    assert apollo.count("match") == 1 and len(await _uses(db_session)) == 1

    apollo.script("poll", json_response(
        {"error_details": {"code": "WEBHOOK_RESULT.NOT_FOUND.RESULT_PENDING", "suggestions": [{"retry_after_seconds": 7}]}}, 404
    ))
    waiting = await async_client.post(f"{url}/poll")
    assert (waiting.json()["phone_status"], waiting.json()["retry_after_seconds"]) == ("pending", 7)
    assert apollo.calls[-1].method == "GET" and apollo.calls[-1].url.path == "/api/v1/webhook_result/req-77"
    assert (await _usage(async_client))["held"] == 9

    apollo.script("poll", json_response({"webhook_status": "success", "webhook_result": {"status": "success", "credits_consumed": 9, "people": [
        {"id": "ap-9", "phone_numbers": [
            {"raw_number": "+91 98765 43210", "sanitized_number": "+919876543210", "type_cd": "mobile"}]}]}}))
    done = await async_client.post(f"{url}/poll")
    assert done.status_code == 200, done.text
    assert (done.json()["phone_status"], done.json()["credits_spent"], done.json()["prospect"]["contact_phone"]) == ("revealed", 9, "+919876543210")
    [use] = await _uses(db_session)
    assert (use.status, use.spent) == ("settled", 9)
    usage = await _usage(async_client)
    assert (usage["spent"], usage["held"]) == (9, 0)

    polls_before = apollo.count("poll")
    stored = await async_client.post(f"{url}/poll")
    assert (stored.json()["already_revealed"], stored.json()["credits_spent"]) == (True, 0)
    assert apollo.count("poll") == polls_before
    assert (await async_client.post(url)).json()["already_revealed"] is True


async def test_a_mobile_poll_without_numbers_settles_and_a_gone_result_keeps_the_hold(async_client, apollo, db_session):
    none = await make_prospect(db_session, country="IN")
    gone = await make_prospect(db_session, country="IN")
    none_id, gone_id = none.id, gone.id
    apollo.script(
        "match",
        json_response(match_body(phone_status="pending", request_id="req-a")),
        json_response(match_body(phone_status="pending", request_id="req-b")),
    )
    for prospect_id in (none_id, gone_id):
        await async_client.post(f"{BASE}/prospects/{prospect_id}/mobile-reveal")
    apollo.script("poll", json_response({"webhook_result": {"status": "success", "people": [{"id": "x", "phone_numbers": []}]}}))
    apollo.script("poll", json_response({}, 410))

    empty = await async_client.post(f"{BASE}/prospects/{none_id}/mobile-reveal/poll")
    assert (empty.json()["phone_status"], empty.json()["credits_spent"], empty.json()["prospect"]["contact_phone"]) == ("not_found", 1, None)
    expired = await async_client.post(f"{BASE}/prospects/{gone_id}/mobile-reveal/poll")
    assert (expired.json()["phone_status"], expired.json()["credits_spent"]) == ("failed", 0)

    statuses = sorted((u.status, u.spent) for u in await _uses(db_session))
    assert statuses == [("reserved", 0), ("settled", 1)]


async def test_a_mobile_reveal_with_nothing_to_poll_is_settled_at_once(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="IN")
    apollo.script("match", json_response(match_body(phone_status="skipped")))
    res = await async_client.post(f"{BASE}/prospects/{prospect.id}/mobile-reveal")
    assert (res.json()["phone_status"], res.json()["credits_spent"]) == ("not_found", 1)
    [use] = await _uses(db_session)
    assert (use.status, use.spent) == ("settled", 1)


async def test_mobile_reveals_follow_the_country_rule_and_are_for_managers(async_client, apollo, db_session):
    germany = await make_prospect(db_session, country="DE")  # blocked
    res = await async_client.post(f"{BASE}/prospects/{germany.id}/mobile-reveal")
    assert (res.status_code, _detail(res)["code"]) == (409, "COUNTRY_BLOCKED")

    india = await make_prospect(db_session, country="IN")
    act_as(VIK, SPENDER)
    denied = await async_client.post(f"{BASE}/prospects/{india.id}/mobile-reveal")
    assert _detail(denied)["meta"]["required_permission"] == "revenue.prospect.reveal_mobile"
    assert apollo.calls == []


async def test_a_mobile_poll_failure_does_not_lose_the_pending_state(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="IN")
    prospect_id = prospect.id
    apollo.script("match", json_response(match_body(phone_status="pending", request_id="req-z")))
    await async_client.post(f"{BASE}/prospects/{prospect_id}/mobile-reveal")
    apollo.script("poll", httpx.ReadTimeout("slow"))

    res = await async_client.post(f"{BASE}/prospects/{prospect_id}/mobile-reveal/poll")

    assert (res.status_code, _detail(res)["code"]) == (504, "APOLLO_TIMEOUT")
    assert (await async_client.get(f"{BASE}/prospects/{prospect_id}")).json()["phone_status"] == "pending"
    assert (await _usage(async_client))["held"] == 9


async def test_a_polled_prospect_that_is_not_pending_answers_as_stored(async_client, apollo, db_session):
    prospect = await make_prospect(db_session, country="IN")
    res = await async_client.post(f"{BASE}/prospects/{prospect.id}/mobile-reveal/poll")
    assert res.status_code == 200 and res.json()["phone_status"] is None
    assert apollo.calls == []


# ---------------------------------------------------------------- find contact on a lead


async def test_find_contact_fills_blank_fields_only_and_records_it(async_client, apollo, db_session):
    lead = await _lead(
        async_client, contact_name="Asha Rao", company_name=None, contact_phone="+911234567890",
        attributes={"prospect": {"website": "https://www.acme.example"}},
    )
    apollo.script("match", json_response(match_body()))

    res = await async_client.post(f"{BASE}/leads/{lead['id']}/find-contact")

    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["filled"], body["credits_spent"], body["already_searched"]) == (["contact_email", "company_name"], 1, False)
    found = body["lead"]
    assert (found["contact_email"], found["company_name"], found["contact_name"], found["contact_phone"]) == (
        "asha@acme.example", "Acme Traders Pvt Ltd", "Asha Rao", "+911234567890"
    )
    assert found["version"] == lead["version"] + 1
    params = dict(apollo.calls[0].url.params)
    assert (params["first_name"], params["last_name"], params["domain"]) == ("Asha", "Rao", "acme.example")
    assert "organization_name" not in params
    events = (await async_client.get(f"{BASE}/leads/{lead['id']}/events")).json()
    changed = events[-1]
    assert changed["event"] == "details_changed" and changed["actor_user_id"] == str(TEST_USER_ID)
    assert changed["changes"] == {
        "contact_email": {"from": None, "to": "asha@acme.example"},
        "company_name": {"from": None, "to": "Acme Traders Pvt Ltd"},
    }
    [use] = await _uses(db_session)
    assert (use.kind, use.status, use.spent, use.lead_id) == ("email", "settled", 1, uuid.UUID(lead["id"]))

    # Searched once: asking again returns the lead as it is, asks nothing and charges nothing.
    again = await async_client.post(f"{BASE}/leads/{lead['id']}/find-contact")
    assert again.status_code == 200
    assert (again.json()["already_searched"], again.json()["credits_spent"], again.json()["filled"]) == (True, 0, [])
    assert apollo.count("match") == 1


async def test_find_contact_never_overwrites_what_is_there(async_client, apollo, db_session):
    lead = await _lead(async_client, contact_name="Asha Rao", company_name="My Own Co")
    apollo.script("match", json_response(match_body()))

    res = await async_client.post(f"{BASE}/leads/{lead['id']}/find-contact")

    assert res.json()["filled"] == ["contact_email"]
    assert res.json()["lead"]["company_name"] == "My Own Co"

    with_email = await _lead(async_client, contact_name="Ravi Kumar", company_name="Beta", contact_email="ravi@beta.example")
    nothing = await async_client.post(f"{BASE}/leads/{with_email['id']}/find-contact")
    assert (nothing.status_code, _detail(nothing)["code"]) == (409, "FIND_CONTACT_NOTHING_TO_FILL")
    assert apollo.count("match") == 1


async def test_find_contact_that_finds_no_one_costs_nothing_and_changes_nothing(async_client, apollo, db_session):
    lead = await _lead(async_client, contact_name="Asha Rao", company_name="Acme")
    apollo.script("match", json_response({"person": None}))
    res = await async_client.post(f"{BASE}/leads/{lead['id']}/find-contact")
    assert (res.json()["filled"], res.json()["credits_spent"]) == ([], 0)
    assert (await async_client.get(f"{BASE}/leads/{lead['id']}")).json()["version"] == lead["version"]


async def test_find_contact_needs_a_name_and_company_or_site(async_client, apollo):
    lead = await _lead(async_client, contact_name="Asha Rao", company_name=None)
    res = await async_client.post(f"{BASE}/leads/{lead['id']}/find-contact")
    assert (res.status_code, _detail(res)["code"]) == (422, "FIND_CONTACT_NEEDS_DETAILS")
    assert apollo.calls == []


async def test_find_contact_follows_the_lead_edit_rules(async_client, apollo, db_session):
    owned = await _lead(async_client, contact_name="Asha Rao", company_name="Acme", owner_user_id=str(ASHA))
    act_as(VIK, SPENDER)
    res = await async_client.post(f"{BASE}/leads/{owned['id']}/find-contact")
    assert (res.status_code, _detail(res)["code"]) == (403, "NOT_LEAD_OWNER")

    act_as(ASHA, SPENDER)
    apollo.script("match", json_response(match_body()))
    assert (await async_client.post(f"{BASE}/leads/{owned['id']}/find-contact")).status_code == 200

    act_as(TEST_USER_ID, SALES_MANAGER | {"revenue.prospect.spend_credits"})
    other = await _lead(async_client, contact_name="Ravi Kumar", company_name="Beta", owner_user_id=str(ASHA))
    apollo.script("match", json_response(match_body()))
    assert (await async_client.post(f"{BASE}/leads/{other['id']}/find-contact")).status_code == 200

    missing = await async_client.post(f"{BASE}/leads/{uuid.uuid4()}/find-contact")
    assert (missing.status_code, _detail(missing)["code"]) == (404, "LEAD_NOT_FOUND")


async def test_find_contact_is_frozen_after_qualify(async_client, apollo, db_session):
    lead = await _lead(async_client, contact_name="Asha Rao", company_name="Acme")
    row = (await db_session.execute(select(Lead).where(Lead.id == uuid.UUID(lead["id"])))).scalar_one()
    row.status = "qualified"
    await db_session.commit()

    res = await async_client.post(f"{BASE}/leads/{lead['id']}/find-contact")

    assert (res.status_code, _detail(res)["code"]) == (409, "LEAD_DETAILS_FROZEN")
    assert apollo.calls == [] and await _uses(db_session) == []


async def test_find_contact_respects_do_not_contact_and_the_credit_limit_and_timeouts(async_client, apollo, db_session, monkeypatch):
    listed = await _lead(async_client, contact_name="Asha Rao", company_name="Acme", contact_phone="+911234567890")
    await async_client.post(f"{BASE}/prospects/do-not-contact", json={"phone": "+91 1234567890"})
    res = await async_client.post(f"{BASE}/leads/{listed['id']}/find-contact")
    assert (res.status_code, _detail(res)["code"]) == (409, "DO_NOT_CONTACT")

    monkeypatch.setattr(settings, "apollo_monthly_credit_limit", 0)
    capped = await _lead(async_client, contact_name="Ravi Kumar", company_name="Beta")
    res = await async_client.post(f"{BASE}/leads/{capped['id']}/find-contact")
    assert (res.status_code, _detail(res)["code"]) == (409, "CREDIT_LIMIT_REACHED")
    assert apollo.calls == []

    monkeypatch.setattr(settings, "apollo_monthly_credit_limit", 1000)
    apollo.script("match", httpx.ReadTimeout("slow"))
    res = await async_client.post(f"{BASE}/leads/{capped['id']}/find-contact")
    assert _detail(res)["code"] == "APOLLO_TIMEOUT"
    retry = await async_client.post(f"{BASE}/leads/{capped['id']}/find-contact")
    assert retry.json()["already_searched"] is True and apollo.count("match") == 1


async def test_find_contact_is_for_the_prospecting_organization_only(async_client, apollo):
    res = await async_client.post(f"{BASE}/leads/{uuid.uuid4()}/find-contact", headers={"X-Organization-Id": str(OTHER_ORG)})
    assert _detail(res)["code"] == "PROSPECTING_NOT_AVAILABLE"


# ---------------------------------------------------------------- the client itself


def _client(handler) -> ApolloClient:
    return ApolloClient(httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.apollo.io"), API_KEY)


async def test_the_key_is_sent_only_as_a_header_and_never_shown(caplog):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(401, json={"error_details": {"code": "AUTH.AUTHENTICATION.API_KEY_INVALID"}})

    client = _client(handler)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ApolloAuthError) as raised:
            await client.search_people({"person_titles": ["ceo"]}, 1, 10)

    assert seen[0].headers["x-api-key"] == API_KEY
    assert API_KEY not in str(seen[0].url) and API_KEY not in repr(client) and API_KEY not in str(raised.value)
    assert API_KEY not in caplog.text


async def test_each_failure_is_its_own_error_and_says_whether_a_charge_is_possible():
    def failing(answer):
        def handler(request: httpx.Request) -> httpx.Response:
            if isinstance(answer, Exception):
                raise answer
            return answer
        return _client(handler)

    cases = [
        (httpx.Response(403), ApolloAuthError, False),
        (httpx.Response(422, json={"error_details": {"code": "BAD"}}), ApolloRejectedError, False),
        (httpx.Response(429, headers={"retry-after": "12"}), ApolloRateLimitError, False),
        (httpx.Response(502), ApolloUnavailableError, True),
        (httpx.ReadTimeout("slow"), ApolloTimeoutError, True),
        (httpx.WriteError("broken"), ApolloUnavailableError, True),
        (httpx.ConnectTimeout("slow"), ApolloUnavailableError, False),
        (httpx.ConnectError("refused"), ApolloUnavailableError, False),
    ]
    for answer, error, unknown in cases:
        with pytest.raises(error) as raised:
            await failing(answer).match_person(apollo_id="x")
        assert raised.value.charge_unknown is unknown, answer
    with pytest.raises(ApolloRateLimitError) as limited:
        await failing(httpx.Response(429, headers={"retry-after": "12"})).match_person(apollo_id="x")
    assert limited.value.retry_after_seconds == 12
    # A search never charges, even when it times out.
    with pytest.raises(ApolloTimeoutError) as slow:
        await failing(httpx.ReadTimeout("slow")).search_people({"q_keywords": "x"}, 1, 10)
    assert slow.value.charge_unknown is False


async def test_poll_states():
    def with_response(response: httpx.Response) -> ApolloClient:
        return _client(lambda request: response)

    with pytest.raises(ApolloResultPending) as pending:
        await with_response(httpx.Response(404, json={"error_code": "result_pending", "retry_after_seconds": 5})).poll_phone("r")
    assert pending.value.retry_after_seconds == 5
    for status in (404, 410, 400):
        with pytest.raises(ApolloResultGone):
            await with_response(httpx.Response(status, json={"error_details": {"code": "WEBHOOK_RESULT.NOT_FOUND.REQUEST_ID_UNKNOWN"}})).poll_phone("r")
    result = await with_response(httpx.Response(200, json={"webhook_result": {"credits_consumed": 9, "people": [{"phone_numbers": [
        {"sanitized_number": "+1555", "type_cd": "other"}, {"raw_number": "+91 99999 11111", "type_cd": "mobile"}]}]}})).poll_phone("r")
    assert result.numbers == ["+91 99999 11111", "+1555"] and result.credits_consumed == 9
