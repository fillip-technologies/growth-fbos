"""
Each company's own provider keys: saving and reading them, that a key never leaves its company or the server's
storage, that every path uses the caller's company key only, separate limits, and the loops over all companies.
"""

import asyncio
from datetime import date, timedelta
import logging
import uuid

from cryptography.fernet import Fernet
import httpx
import pytest
from sqlalchemy import func, select

from config import settings
from dependencies import get_run_session_factory
from main import app
from models.prospect import Prospect, ProspectDomainCandidate, ProspectProviderKey, ProspectRun, ProspectSourceSetting
from services import crypto, prospect_credits, prospect_domains, prospect_runs
from services.audit_client import audit_client
from services.company_sources import CompanyConnectors, install_log_redaction
from services.provider_clients import connectors_for
from tests.conftest import TEST_ORG_ID
from tests.prospect_helpers import (  # noqa: F401  (fixtures)
    BASE,
    OTHER_ORG,
    apollo,
    json_response,
    make_prospect,
    match_body,
    prospecting_on,
    set_limit,
)
from tests.prospect_run_helpers import FakeConnector, factory, rec, serving  # noqa: F401  (fixtures)
from tests.test_lead_ownership import CONSENT, VIK, act_as
from tests.test_prospect_domains import ScriptedFeed, new

pytestmark = pytest.mark.asyncio

KEY_A = "apollo-key-of-company-A-9A9A"
KEY_B = "apollo-key-of-company-B-7B7B"
OC_A = "oc-token-company-A-AAAA"
OC_B = "oc-token-company-B-BBBB"
AS_B = {"X-Organization-Id": str(OTHER_ORG)}
THIRD_ORG = uuid.UUID("0191f3a2-0099-7099-8099-000000000098")


@pytest.fixture(autouse=True)
def one_company_at_a_time(monkeypatch):
    """The tests' in-memory database takes one connection; the bounded concurrency has its own test and a MariaDB run."""
    monkeypatch.setattr(settings, "prospect_run_organizations_at_once", 1)


def _detail(res) -> dict:
    return res.json()["detail"]


async def _save(client, provider, key=None, headers=None, **fields):
    body = ({"key": key} if key is not None else {}) | fields
    return await client.put(f"{BASE}/prospects/keys/{provider}", json=body, headers=headers)


# ---------------------------------------------------------------- the four routes


async def test_the_list_always_has_the_three_providers_with_the_default_limits(async_client):
    res = await async_client.get(f"{BASE}/prospects/keys")

    assert res.status_code == 200
    assert [(i["provider"], i["configured"], i["last4"], i["monthly_limit"], i["needs_reentry"]) for i in res.json()] == [
        ("apollo", False, None, 1000, False), ("opencorporates", False, None, 500, False),
        ("companies_house", False, None, None, False),
    ]


async def test_saving_returns_only_the_last_4_and_keeps_the_key_when_only_the_limit_changes(async_client, db_session):
    saved = await _save(async_client, "apollo", f"  {KEY_A}  ", monthly_limit=40)  # trimmed
    assert saved.status_code == 200
    body = saved.json()
    assert (body["provider"], body["configured"], body["last4"], body["monthly_limit"]) == ("apollo", True, "9A9A", 40)
    assert body["updated_by"] and body["updated_at"] and KEY_A not in saved.text

    kept = await _save(async_client, "apollo", monthly_limit=0)  # no key sent: the saved one stays
    assert (kept.json()["configured"], kept.json()["last4"], kept.json()["monthly_limit"]) == (True, "9A9A", 0)
    assert KEY_A not in (await async_client.get(f"{BASE}/prospects/keys")).text

    row = (await db_session.execute(select(ProspectProviderKey))).scalars().one()
    assert KEY_A not in row.key_encrypted and row.key_encrypted != KEY_A  # encrypted at rest
    assert crypto.decrypt_key(TEST_ORG_ID, "apollo", row.key_encrypted) == KEY_A


async def test_companies_house_has_no_limit_and_a_key_only(async_client):
    assert (await _save(async_client, "companies_house", monthly_limit=5)).status_code == 422
    ok = await _save(async_client, "companies_house", "ch-key-123456")
    assert (ok.json()["configured"], ok.json()["monthly_limit"]) == (True, None)


async def test_deleting_removes_the_key_and_keeps_the_limit_and_apollo_then_answers_503(async_client):
    await _save(async_client, "apollo", KEY_A, monthly_limit=25)

    gone = await async_client.delete(f"{BASE}/prospects/keys/apollo")
    assert gone.status_code == 204 and gone.content == b""
    item = [i for i in (await async_client.get(f"{BASE}/prospects/keys")).json() if i["provider"] == "apollo"][0]
    assert (item["configured"], item["last4"], item["monthly_limit"]) == (False, None, 25)

    res = await async_client.post(f"{BASE}/prospects/apollo-search", json={"filters": {"q_keywords": "x"}})
    assert (res.status_code, _detail(res)["code"]) == (503, "APOLLO_NOT_CONFIGURED")
    assert (await async_client.delete(f"{BASE}/prospects/keys/apollo")).status_code == 204  # again: nothing to do


async def test_keys_are_for_the_three_providers_only(async_client):
    assert (await _save(async_client, "newreg", KEY_A)).status_code == 422
    assert (await async_client.get(f"{BASE}/prospects/keys/apollo")).status_code in (404, 405)


async def test_a_reader_may_look_but_not_change_keys(async_client):
    await _save(async_client, "apollo", KEY_A)
    act_as(VIK, frozenset({"revenue.prospect.read", "revenue.prospect.write", "revenue.prospect.spend_credits"}))

    assert (await async_client.get(f"{BASE}/prospects/keys")).status_code == 200
    assert (await _save(async_client, "apollo", KEY_B)).status_code == 403
    assert (await async_client.delete(f"{BASE}/prospects/keys/apollo")).status_code == 403
    assert (await async_client.post(f"{BASE}/prospects/keys/apollo/check")).status_code == 403
    act_as(VIK, frozenset())
    assert (await async_client.get(f"{BASE}/prospects/keys")).status_code == 403
    act_as(VIK, frozenset({"revenue.prospect.read", "revenue.prospect.manage"}))
    assert (await _save(async_client, "apollo", KEY_B)).status_code == 200
    shown = (await async_client.get(f"{BASE}/prospects/keys")).json()
    assert [i["last4"] for i in shown if i["provider"] == "apollo"] == ["7B7B"]


# ---------------------------------------------------------------- a bad key is refused without repeating it


@pytest.mark.parametrize("bad", ["", "   ", "zQ1", "1234", "1234567", "  1234567  ", "x" * 501, "has space inside", "tab\tinside", "line\nbreak", "caf\u00e9-key", "\u0000zero"])
async def test_a_bad_key_is_refused_and_the_answer_never_repeats_it(async_client, bad, caplog):
    with caplog.at_level(logging.DEBUG):
        res = await _save(async_client, "apollo", bad)

    assert res.status_code == 422
    assert "8 to 500" in res.text
    if bad.strip():
        assert bad not in res.text and bad.strip() not in caplog.text
    assert (await async_client.get(f"{BASE}/prospects/keys")).json()[0]["configured"] is False


async def test_an_eight_character_key_is_accepted(async_client):
    res = await _save(async_client, "apollo", "12345678")
    assert res.status_code == 200 and res.json()["last4"] == "5678"


@pytest.mark.parametrize("body", [{"key": 12345678901234}, {"key": ["secret-in-a-list-99"]}, {"key": "ok-key-1234", "extra": "secret-extra-77"}, {"monthly_limit": "secret-limit-text"}])
async def test_the_validation_error_for_a_wrongly_shaped_body_does_not_echo_it(async_client, body):
    res = await async_client.put(f"{BASE}/prospects/keys/apollo", json=body)

    assert res.status_code == 422
    for secret in ("12345678901234", "secret-in-a-list-99", "secret-extra-77", "secret-limit-text"):
        assert secret not in res.text


async def test_other_validation_errors_keep_their_usual_body(async_client):
    res = await async_client.get(f"{BASE}/prospects", params={"limit": "many"})
    assert res.status_code == 422 and res.json()["detail"][0]["loc"]


async def test_without_a_valid_server_key_saving_a_key_answers_503_but_a_limit_still_saves(async_client, monkeypatch):
    for bad_server_key in ("", "not-a-fernet-key"):
        monkeypatch.setattr(settings, "field_encryption_key", bad_server_key)
        res = await _save(async_client, "apollo", KEY_A)
        assert (res.status_code, _detail(res)["code"]) == (503, "ENCRYPTION_UNAVAILABLE")
        assert KEY_A not in res.text
        assert (await _save(async_client, "apollo", monthly_limit=7)).status_code == 200
    assert (await async_client.get(f"{BASE}/prospects/keys")).json()[0]["configured"] is False


async def test_a_key_that_cannot_be_decrypted_counts_as_not_configured_never_a_500(async_client, monkeypatch):
    await _save(async_client, "apollo", KEY_A)
    monkeypatch.setattr(settings, "field_encryption_key", Fernet.generate_key().decode())  # the server's key changed

    item = (await async_client.get(f"{BASE}/prospects/keys")).json()[0]
    assert (item["configured"], item["needs_reentry"], item["last4"]) == (False, True, "9A9A")
    res = await async_client.post(f"{BASE}/prospects/apollo-search", json={"filters": {"q_keywords": "x"}})
    assert (res.status_code, _detail(res)["code"]) == (503, "APOLLO_NOT_CONFIGURED")
    assert (await async_client.get(f"{BASE}/prospects/availability")).json()["apollo_configured"] is False

    assert (await _save(async_client, "apollo", KEY_B)).json()["needs_reentry"] is False  # entering it again repairs it
    monkeypatch.setattr(settings, "field_encryption_key", "")
    assert (await async_client.get(f"{BASE}/prospects/keys")).json()[0]["needs_reentry"] is True


async def test_a_row_copied_to_another_company_or_provider_is_not_usable(async_client, db_session):
    await _save(async_client, "apollo", KEY_A)
    sealed = (await db_session.execute(select(ProspectProviderKey.key_encrypted))).scalar_one()
    db_session.add_all([
        ProspectProviderKey(organization_id=OTHER_ORG, provider="apollo", key_encrypted=sealed, last4="9A9A"),
        ProspectProviderKey(organization_id=TEST_ORG_ID, provider="opencorporates", key_encrypted=sealed, last4="9A9A"),
    ])
    await db_session.commit()

    other = (await async_client.get(f"{BASE}/prospects/keys", headers=AS_B)).json()[0]
    assert (other["configured"], other["needs_reentry"]) == (False, True)
    swapped = [i for i in (await async_client.get(f"{BASE}/prospects/keys")).json() if i["provider"] == "opencorporates"][0]
    assert (swapped["configured"], swapped["needs_reentry"]) == (False, True)
    res = await async_client.post(f"{BASE}/prospects/apollo-search", json={"filters": {"q_keywords": "x"}}, headers=AS_B)
    assert (res.status_code, _detail(res)["code"]) == (503, "APOLLO_NOT_CONFIGURED")
    assert crypto.decrypt_key(OTHER_ORG, "apollo", sealed) is None
    assert crypto.decrypt_key(TEST_ORG_ID, "apollo", sealed) == KEY_A


# ---------------------------------------------------------------- the key is nowhere it should not be


async def test_a_key_is_in_no_response_log_audit_entry_error_or_repr(async_client, db_session, caplog, monkeypatch):
    recorded = []
    monkeypatch.setattr(audit_client, "record", lambda *args, **kwargs: recorded.append((args, kwargs)))
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(401, json={})), base_url="https://api.apollo.io")
    app.state.provider_http.apollo = http
    texts = []
    with caplog.at_level(logging.DEBUG):
        for res in (
            await _save(async_client, "apollo", KEY_A), await _save(async_client, "opencorporates", OC_A),
            await _save(async_client, "companies_house", "ch-key-CCCC"),
            await async_client.get(f"{BASE}/prospects/keys"), await async_client.get(f"{BASE}/prospects/sources"),
            await async_client.get(f"{BASE}/prospects/availability"), await async_client.post(f"{BASE}/prospects/keys/apollo/check"),
            await async_client.post(f"{BASE}/prospects/apollo-search", json={"filters": {"q_keywords": "x"}}),
            await async_client.delete(f"{BASE}/prospects/keys/apollo"),
        ):
            texts.append(res.text)
    await http.aclose()

    rows = list((await db_session.execute(select(ProspectProviderKey))).scalars())
    connectors = app.state.provider_http.connectors({"opencorporates": OC_A, "companies_house": "ch-key-CCCC"})
    everything = " ".join(texts + [caplog.text, repr(recorded), repr(rows), repr(connectors.by_source), repr(app.state.provider_http.apollo_client(KEY_A))])
    for secret in (KEY_A, OC_A, "ch-key-CCCC"):
        assert secret not in everything
    assert [(a[1]["event_type"], a[1]["changes"]) for a in recorded][:2] == [
        ("prospect_key.saved", [("last4", None, "9A9A")]), ("prospect_key.saved", [("last4", None, "AAAA")]),
    ]
    assert recorded[-1][1]["event_type"] == "prospect_key.removed" and recorded[-1][1]["changes"] == [("last4", "9A9A", None)]


# ---------------------------------------------------------------- the free check


def _apollo_answering(answer):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.apollo.io"), seen


@pytest.mark.parametrize("answer, expected", [
    (httpx.Response(200, json={}), "ok"),
    (httpx.Response(401, json={"error_details": {"code": "AUTH.AUTHENTICATION.API_KEY_INVALID"}}), "refused"),
    (httpx.Response(403, json={"error_details": {"code": "AUTH.AUTHORIZATION.ENDPOINT_ACCESS_DENIED"}}), "refused"),
    (httpx.Response(429, json={}), "rate_limited"),
    (httpx.Response(503, json={}), "unavailable"),
    (httpx.ConnectError("down"), "unavailable"),
    (httpx.ReadTimeout("slow"), "unavailable"),
])
async def test_the_check_maps_apollos_answers_to_four_statuses_with_the_free_call_only(async_client, answer, expected):
    await _save(async_client, "apollo", KEY_A)
    http, seen = _apollo_answering(answer)
    app.state.provider_http.apollo = http

    res = await async_client.post(f"{BASE}/prospects/keys/apollo/check")

    assert (res.status_code, res.json()) == (200, {"status": expected})
    [request] = seen
    assert (request.method, request.url.path, request.headers["x-api-key"]) == ("POST", "/api/v1/usage_stats/api_usage_stats", KEY_A)
    await http.aclose()


def _ch_answering(answer):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.company-information.service.gov.uk"), seen


@pytest.mark.parametrize("answer, expected", [
    (httpx.Response(200, json={"items": []}), "ok"),
    (httpx.Response(404, json={}), "ok"),
    (httpx.Response(401, json={}), "refused"),
    (httpx.Response(403, json={}), "refused"),
    (httpx.Response(429, json={}), "rate_limited"),
    (httpx.Response(503, json={}), "unavailable"),
    (httpx.ConnectError("down"), "unavailable"),
    (httpx.ReadTimeout("slow"), "unavailable"),
])
async def test_the_check_maps_companies_houses_answers_to_four_statuses(async_client, answer, expected):
    await _save(async_client, "companies_house", "ch-key-123456")
    http, seen = _ch_answering(answer)
    app.state.provider_http.companies_house = http

    res = await async_client.post(f"{BASE}/prospects/keys/companies_house/check")

    assert (res.status_code, res.json()) == (200, {"status": expected})
    [request] = seen
    assert request.method == "GET" and request.url.path == "/search/companies"
    assert request.url.params["q"] == "company" and request.url.params["items_per_page"] == "1"
    import base64
    assert request.headers["authorization"] == f"Basic {base64.b64encode(b'ch-key-123456:').decode()}"
    await http.aclose()


async def test_the_check_needs_a_saved_key_and_opencorporates_has_no_free_call(async_client):
    for provider in ("apollo", "companies_house"):
        none_saved = await async_client.post(f"{BASE}/prospects/keys/{provider}/check")
        assert (none_saved.status_code, _detail(none_saved)["code"]) == (409, "KEY_NOT_SAVED")
    await _save(async_client, "opencorporates", "some-key-123456")
    res = await async_client.post(f"{BASE}/prospects/keys/opencorporates/check")
    assert (res.status_code, _detail(res)["code"]) == (409, "KEY_CHECK_NOT_AVAILABLE")


# ---------------------------------------------------------------- one company's key is never used for another


class KeyedApollo:
    """An Apollo that records which key and path each request used, and answers like the real one for the paths used."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str]] = []
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self), base_url="https://api.apollo.io")

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append((request.headers.get("x-api-key", ""), request.url.path))
        if request.url.path == "/api/v1/mixed_people/api_search":
            return json_response({"total_entries": 0, "people": []})
        if request.url.path == "/api/v1/people/match":
            if request.url.params.get("reveal_phone_number") == "true":
                return json_response(match_body(phone_status="pending", request_id="req-1"))
            return json_response(match_body())
        return json_response({"error_details": {"code": "WEBHOOK_RESULT.NOT_FOUND.RESULT_PENDING"}}, 404)

    def keys_used(self) -> set[str]:
        return {key for key, _ in self.seen}


@pytest.fixture
def keyed_apollo():
    fake = KeyedApollo()
    app.state.provider_http.apollo = fake.http
    return fake


async def _lead_in(client, headers):
    res = await client.post(f"{BASE}/leads", headers=headers, json={
        "vertical_id": str(uuid.uuid4()), "contact_name": "Ravi Kumar", "company_name": "Beta Traders",
        "consent": CONSENT,
    })
    assert res.status_code == 201, res.text
    return res.json()["id"]


async def test_every_apollo_path_uses_the_callers_own_key_and_a_company_without_one_gets_503(async_client, db_session, keyed_apollo):
    await _save(async_client, "apollo", KEY_A)
    await _save(async_client, "apollo", KEY_B, headers=AS_B)
    people = {org: [(await make_prospect(db_session, org_id=org, country="US")).id for _ in range(1)] for org in (TEST_ORG_ID, OTHER_ORG)}
    mobiles = {org: (await make_prospect(db_session, org_id=org, country="IN", source_ref=f"m-{org}")).id for org in (TEST_ORG_ID, OTHER_ORG)}
    companies = {org: (await make_prospect(db_session, org_id=org, kind="company", source="opencorporates", contact_name=None, country="GB", domain="acme.in")).id for org in (TEST_ORG_ID, OTHER_ORG)}
    leads = {TEST_ORG_ID: await _lead_in(async_client, {}), OTHER_ORG: await _lead_in(async_client, AS_B)}

    for org, headers, expected in ((TEST_ORG_ID, {}, KEY_A), (OTHER_ORG, AS_B, KEY_B)):
        keyed_apollo.seen.clear()
        calls = [
            ("POST", "/prospects/apollo-search", {"filters": {"q_keywords": "x"}}),
            ("POST", f"/prospects/{people[org][0]}/email-reveal", None),
            ("POST", f"/prospects/{mobiles[org]}/mobile-reveal", None),
            ("POST", f"/prospects/{mobiles[org]}/mobile-reveal/poll", None),
            ("POST", f"/prospects/{companies[org]}/people-search", {}),
            ("POST", f"/leads/{leads[org]}/find-contact", None),
            ("POST", "/prospects/keys/apollo/check", None),
        ]
        for method, path, body in calls:
            res = await async_client.request(method, f"{BASE}{path}", json=body, headers=headers)
            assert res.status_code == 200, (path, res.text)
        paths = {path for _, path in keyed_apollo.seen}
        assert {"/api/v1/mixed_people/api_search", "/api/v1/people/match", "/api/v1/usage_stats/api_usage_stats"} <= paths
        assert keyed_apollo.keys_used() == {expected}  # never the other company's key

    keyed_apollo.seen.clear()
    third = {"X-Organization-Id": str(THIRD_ORG)}  # a company that saved nothing
    for method, path, body in (
        ("POST", "/prospects/apollo-search", {"filters": {"q_keywords": "x"}}),
        ("POST", f"/prospects/{companies[TEST_ORG_ID]}/people-search", {}),
        ("POST", f"/prospects/{mobiles[TEST_ORG_ID]}/mobile-reveal", None),
        ("POST", f"/prospects/{mobiles[TEST_ORG_ID]}/mobile-reveal/poll", None),
        ("POST", f"/leads/{leads[TEST_ORG_ID]}/find-contact", None),
    ):
        res = await async_client.request(method, f"{BASE}{path}", json=body, headers=third)
        assert (res.status_code, _detail(res)["code"]) == (503, "APOLLO_NOT_CONFIGURED"), path
    assert keyed_apollo.seen == []  # not even tried with someone else's key


async def test_a_changed_or_removed_key_takes_effect_on_the_next_call(async_client, keyed_apollo):
    body = {"filters": {"q_keywords": "x"}}
    await _save(async_client, "apollo", KEY_A)
    await async_client.post(f"{BASE}/prospects/apollo-search", json=body)
    await _save(async_client, "apollo", KEY_B)
    await async_client.post(f"{BASE}/prospects/apollo-search", json=body)
    await async_client.delete(f"{BASE}/prospects/keys/apollo")
    gone = await async_client.post(f"{BASE}/prospects/apollo-search", json=body)

    assert [key for key, _ in keyed_apollo.seen] == [KEY_A, KEY_B] and gone.status_code == 503


class KeyedRegistry:
    """OpenCorporates that answers with a company numbered after the token it was asked with, and records the tokens."""

    def __init__(self) -> None:
        self.tokens: list[str] = []
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self), base_url="https://api.opencorporates.com/v0.4")

    def __call__(self, request: httpx.Request) -> httpx.Response:
        token = request.url.params.get("api_token", "")
        self.tokens.append(token)
        company = {"company": {
            "name": f"Company of {token[-4:]} Ltd", "company_number": token[-4:], "jurisdiction_code": "gb",
            "incorporation_date": date.today().isoformat(), "current_status": "Active", "inactive": False,
        }}
        return httpx.Response(200, json={"results": {"companies": [company], "page": 1, "total_pages": 1}})


async def _enable_oc(factory, org_id, countries=("GB",)):
    async with factory() as session:
        session.add(ProspectSourceSetting(
            organization_id=org_id, source="opencorporates", enabled=True, countries=list(countries), regions=[],
            industry_keywords=[], industry_codes=[], tlds=[], max_new_per_run=200,
        ))
        await session.commit()


async def _prospects_of(factory, org_id) -> list[str]:
    async with factory() as session:
        return sorted(
            (await session.execute(select(Prospect.registry_number).where(Prospect.organization_id == org_id))).scalars()
        )


async def test_the_schedule_uses_each_companys_own_token_and_skips_one_without(factory, async_client):
    registry = KeyedRegistry()
    app.state.provider_http.opencorporates = registry.http
    for org, token in ((TEST_ORG_ID, OC_A), (OTHER_ORG, OC_B)):
        await _save(async_client, "opencorporates", token, headers={} if org == TEST_ORG_ID else AS_B)
        await _enable_oc(factory, org)
    await _enable_oc(factory, THIRD_ORG)  # switched on, but saved no token
    recorded = []

    async def for_company(org_id):
        recorded.append(org_id)
        return await connectors_for(factory, app.state.provider_http, org_id)

    assert await prospect_runs.run_all_organizations(factory, for_company) == 2

    assert set(registry.tokens) == {OC_A, OC_B}
    assert await _prospects_of(factory, TEST_ORG_ID) == ["AAAA"] and await _prospects_of(factory, OTHER_ORG) == ["BBBB"]
    assert await _prospects_of(factory, THIRD_ORG) == []
    async with factory() as session:
        third = (await session.execute(select(ProspectRun).where(ProspectRun.organization_id == THIRD_ORG))).scalars().one()
    assert (third.status, third.reason) == ("skipped", "not_configured")


async def test_a_run_started_by_hand_uses_the_callers_token_only(async_client, factory):
    registry = KeyedRegistry()
    app.state.provider_http.opencorporates = registry.http
    app.dependency_overrides[get_run_session_factory] = lambda: factory
    try:
        for token, headers in ((OC_A, {}), (OC_B, AS_B)):
            await _save(async_client, "opencorporates", token, headers=headers)
        assert (await async_client.post(f"{BASE}/prospects/runs", json={"source": "opencorporates", "country": "GB"}, headers=AS_B)).status_code == 202
        refused = await async_client.post(f"{BASE}/prospects/runs", json={"source": "opencorporates", "country": "GB"}, headers={"X-Organization-Id": str(THIRD_ORG)})
        assert (refused.status_code, _detail(refused)["code"]) == (409, "SOURCE_NOT_CONFIGURED")
        for _ in range(100):
            await asyncio.sleep(0.02)
            if registry.tokens:
                break
    finally:
        app.dependency_overrides.pop(get_run_session_factory, None)
    assert set(registry.tokens) == {OC_B}


async def test_the_registry_token_stays_out_of_the_log_when_connectors_are_built_per_company(caplog):
    install_log_redaction()
    registry = KeyedRegistry()
    app.state.provider_http.opencorporates = registry.http
    connector = app.state.provider_http.connectors({"opencorporates": OC_A}).get("opencorporates")
    from services.company_sources import CompanyQuery

    with caplog.at_level(logging.INFO, logger="httpx"):
        await connector.fetch_page(CompanyQuery("GB", date.today() - timedelta(days=3), date.today()), 1)
    assert registry.tokens == [OC_A] and OC_A not in caplog.text


# ---------------------------------------------------------------- separate limits per company


async def test_each_company_has_its_own_monthly_limits(async_client, db_session, factory):
    await _save(async_client, "apollo", KEY_A, monthly_limit=1)
    await _save(async_client, "apollo", KEY_B, monthly_limit=3, headers=AS_B)
    await _save(async_client, "opencorporates", OC_A, monthly_limit=2)

    assert (await async_client.get(f"{BASE}/prospects/credit-usage")).json()["limit"] == 1
    assert (await async_client.get(f"{BASE}/prospects/credit-usage", headers=AS_B)).json()["limit"] == 3
    assert (await async_client.get(f"{BASE}/prospects/credit-usage", headers={"X-Organization-Id": str(THIRD_ORG)})).json()["limit"] == 1000
    async with factory() as session:
        assert [await prospect_credits.provider_limit(session, org, "opencorporates") for org in (TEST_ORG_ID, OTHER_ORG)] == [2, 500]


async def test_one_companys_reveals_do_not_use_up_anothers_limit(async_client, db_session, keyed_apollo):
    await _save(async_client, "apollo", KEY_A, monthly_limit=1)
    await _save(async_client, "apollo", KEY_B, monthly_limit=1, headers=AS_B)
    mine = [(await make_prospect(db_session, country="US")).id for _ in range(2)]
    theirs = (await make_prospect(db_session, org_id=OTHER_ORG, country="US")).id

    assert (await async_client.post(f"{BASE}/prospects/{mine[0]}/email-reveal")).status_code == 200
    over = await async_client.post(f"{BASE}/prospects/{mine[1]}/email-reveal")
    assert (over.status_code, _detail(over)["code"]) == (409, "CREDIT_LIMIT_REACHED")
    assert (await async_client.post(f"{BASE}/prospects/{theirs}/email-reveal", headers=AS_B)).status_code == 200


async def test_a_limit_of_zero_allows_none_and_the_calls_are_counted_per_company(factory):
    await _call_limits(factory, {TEST_ORG_ID: 0, OTHER_ORG: 1})
    async with factory() as session:
        with pytest.raises(prospect_credits.CallLimitReached):
            await prospect_credits.reserve_call(session, TEST_ORG_ID, "opencorporates", monthly_limit=0, daily_limit=200)
    async with factory() as session:
        await prospect_credits.reserve_call(session, OTHER_ORG, "opencorporates", monthly_limit=1, daily_limit=1)
    async with factory() as session:  # the daily limit counts this company's calls only
        await prospect_credits.reserve_call(session, THIRD_ORG, "opencorporates", monthly_limit=5, daily_limit=1)


async def _call_limits(factory, limits):
    for org, limit in limits.items():
        async with factory() as session:
            await set_limit(session, "opencorporates", limit, org)


async def test_the_scheduled_run_stops_at_each_companys_own_call_limit(factory):
    pages = [[rec(str(n), date.today() - timedelta(days=n % 5), name=f"Company {n} Ltd")] for n in range(6)]
    connectors = {TEST_ORG_ID: FakeConnector(pages), OTHER_ORG: FakeConnector([[rec("1", date.today())]])}
    await _call_limits(factory, {TEST_ORG_ID: 2, OTHER_ORG: 500})
    for org in connectors:
        await _enable_oc(factory, org)

    async def for_company(org_id):
        return CompanyConnectors({"opencorporates": connectors[org_id]})

    await prospect_runs.run_all_organizations(factory, for_company)

    assert len(connectors[TEST_ORG_ID].calls) == 2 and len(connectors[OTHER_ORG].calls) == 1


# ---------------------------------------------------------------- the loops over all companies


async def test_one_companys_failing_key_slowness_or_crash_never_stops_another(factory):
    for org in (TEST_ORG_ID, OTHER_ORG, THIRD_ORG):
        await _enable_oc(factory, org)
    good = FakeConnector([[rec("7", date.today())]])

    async def for_company(org_id):
        if org_id == TEST_ORG_ID:
            raise RuntimeError("could not read this company's keys")
        if org_id == OTHER_ORG:
            return CompanyConnectors({"opencorporates": FakeConnector([[]], fail_on={1: __import__("services.company_sources", fromlist=["x"]).SourceAuthError()})})
        return CompanyConnectors({"opencorporates": good})

    assert await prospect_runs.run_all_organizations(factory, for_company) == 2

    assert await _prospects_of(factory, THIRD_ORG) == ["7"]
    async with factory() as session:
        runs = {r.organization_id: r for r in (await session.execute(select(ProspectRun))).scalars()}
    assert runs[OTHER_ORG].status == "failed" and runs[THIRD_ORG].status == "done" and TEST_ORG_ID not in runs


async def test_companies_are_handled_a_few_at_a_time(factory, monkeypatch):
    monkeypatch.setattr(settings, "prospect_run_organizations_at_once", 2)
    running, peak = 0, 0

    async def work(org_id):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1
        return 1

    orgs = [uuid.uuid4() for _ in range(7)]
    results = await prospect_runs.for_each_organization(orgs, work, "test")
    assert peak == 2 and len(results) == 7


async def test_only_companies_with_a_source_on_are_run_and_it_is_one_query(factory):
    await _enable_oc(factory, TEST_ORG_ID)
    async with factory() as session:
        session.add(ProspectSourceSetting(organization_id=OTHER_ORG, source="colorado", enabled=False, countries=[], regions=[], industry_keywords=[], industry_codes=[], tlds=[], max_new_per_run=200))
        await session.commit()
    assert await prospect_runs.organizations_with_a_source_on(factory) == [TEST_ORG_ID]


async def _enable_feed(factory, org_id, tlds, enabled=True):
    async with factory() as session:
        session.add(ProspectSourceSetting(organization_id=org_id, source="domain_feed", enabled=enabled, countries=[], regions=[], industry_keywords=[], industry_codes=[], tlds=list(tlds), max_new_per_run=200))
        await session.commit()


async def test_a_new_domain_list_is_fetched_once_and_shared_with_each_company_that_chose_it(factory):
    await _enable_feed(factory, TEST_ORG_ID, ["in", "co.in"])
    await _enable_feed(factory, OTHER_ORG, ["in"])
    await _enable_feed(factory, THIRD_ORG, ["co.uk"], enabled=False)
    feed = ScriptedFeed({"in": [new("bright-dental.in"), new("acme.in")], "co.in": [new("sharma.co.in", "co.in")]})

    added = await prospect_domains.poll_all_feeds(factory, feed)

    assert feed.asked == ["in", "co.in"]  # each ending once, whatever number of companies chose it
    assert added == {TEST_ORG_ID: 3, OTHER_ORG: 2}
    async with factory() as session:
        rows = (await session.execute(select(ProspectDomainCandidate.organization_id, ProspectDomainCandidate.domain))).all()
    assert sorted((str(o)[-2:], d) for o, d in rows) == sorted(
        [(str(TEST_ORG_ID)[-2:], d) for d in ("bright-dental.in", "acme.in", "sharma.co.in")] + [(str(OTHER_ORG)[-2:], d) for d in ("bright-dental.in", "acme.in")]
    )


async def test_a_company_whose_candidates_cannot_be_stored_does_not_stop_the_other(factory, monkeypatch):
    await _enable_feed(factory, TEST_ORG_ID, ["in"])
    await _enable_feed(factory, OTHER_ORG, ["in"])
    real = prospect_domains._add_candidates

    async def flaky(fact, org_id, domains):
        if org_id == TEST_ORG_ID:
            raise RuntimeError("boom")
        return await real(fact, org_id, domains)

    monkeypatch.setattr(prospect_domains, "_add_candidates", flaky)
    added = await prospect_domains.poll_all_feeds(factory, ScriptedFeed({"in": [new("acme.in")]}))
    assert added == {TEST_ORG_ID: 0, OTHER_ORG: 1}


async def _due_candidates(factory, org_id, count):
    now = prospect_domains._now()
    async with factory() as session:
        for n in range(count):
            session.add(ProspectDomainCandidate(
                organization_id=org_id, domain=f"site{n}.in", tld="in", detected_at=now - timedelta(days=8),
                check_after=now - timedelta(hours=1), status="waiting", attempts=0,
            ))
        await session.commit()


class _Reader:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def read(self, site):
        from services.website_reader import SiteReading

        self.asked.append(site)
        return SiteReading(domain=site, ok=False, failure="unreachable")


async def test_the_servers_daily_total_of_website_reads_is_shared_fairly_between_companies(factory, monkeypatch):
    monkeypatch.setattr(settings, "prospect_domain_check_total_daily_cap", 6)
    monkeypatch.setattr(settings, "prospect_domain_check_daily_cap", 500)
    for org in (TEST_ORG_ID, OTHER_ORG, THIRD_ORG):
        await _enable_feed(factory, org, ["in"])
        await _due_candidates(factory, org, 10)
    reader = _Reader()

    await prospect_domains.checks_and_cleanup_all(factory, reader)

    async with factory() as session:
        read = dict((await session.execute(
            select(ProspectDomainCandidate.organization_id, func.count()).where(ProspectDomainCandidate.last_checked_at.is_not(None)).group_by(ProspectDomainCandidate.organization_id)
        )).all())
    assert read == {TEST_ORG_ID: 2, OTHER_ORG: 2, THIRD_ORG: 2}  # 6 in total, 2 each: the first company cannot use it all
    assert len(reader.asked) == 6

    await prospect_domains.checks_and_cleanup_all(factory, reader)
    assert len(reader.asked) == 6  # the day's total is used up


async def test_a_company_that_switched_everything_off_is_still_cleaned_up(factory):
    await _enable_feed(factory, TEST_ORG_ID, ["in"], enabled=False)
    old = prospect_domains._now() - timedelta(days=settings.prospect_waiting_retention_days + 5)
    async with factory() as session:
        session.add(ProspectDomainCandidate(organization_id=TEST_ORG_ID, domain="old.in", tld="in", detected_at=old, check_after=old, status="waiting", attempts=0))
        session.add(ProspectDomainCandidate(organization_id=THIRD_ORG, domain="stale.in", tld="in", detected_at=old, check_after=old, status="waiting", attempts=0))
        await session.commit()

    assert set(await prospect_domains.organizations_with_rows(factory)) == {TEST_ORG_ID, THIRD_ORG}
    await prospect_domains.checks_and_cleanup_all(factory, _Reader())

    async with factory() as session:
        assert (await session.execute(select(func.count()).select_from(ProspectDomainCandidate))).scalar_one() == 0


async def test_the_loops_depend_on_their_intervals_only(monkeypatch):
    monkeypatch.setattr(settings, "prospect_run_interval_seconds", 0)
    monkeypatch.setattr(settings, "prospect_domain_poll_seconds", 0)
    assert (settings.prospect_runs_enabled, settings.prospect_domain_polling_enabled) == (False, False)
    monkeypatch.setattr(settings, "prospect_run_interval_seconds", 3600)
    monkeypatch.setattr(settings, "prospect_domain_poll_seconds", 60)
    assert (settings.prospect_runs_enabled, settings.prospect_domain_polling_enabled) == (True, True)
