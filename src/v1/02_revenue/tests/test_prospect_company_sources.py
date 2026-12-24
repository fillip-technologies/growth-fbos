"""The three registries, against fake HTTP answers: parameters, auth, mapping, and no secret in any log."""

import base64
import logging
from datetime import date

import httpx
import pytest

from services.company_sources import (
    ColoradoConnector,
    CompaniesHouseConnector,
    CompanyQuery,
    OpenCorporatesConnector,
    SourceAuthError,
    SourceBadResponse,
    SourceRateLimited,
    SourceUnavailable,
    install_log_redaction,
    redact_token,
)

pytestmark = pytest.mark.asyncio

TOKEN = "oc-secret-token-123"
QUERY = CompanyQuery(country="GB", date_from=date(2026, 12, 1), date_to=date(2026, 12, 20))


def client(handler, base="https://api.example.test") -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=base)


def oc_company(number="12345678", name="Acme Ltd", jurisdiction="gb", **extra) -> dict:
    return {"company": {
        "name": name, "company_number": number, "jurisdiction_code": jurisdiction, "incorporation_date": "2026-12-18",
        "dissolution_date": None, "current_status": "Active", "inactive": False, "company_type": "Private Limited Company",
        "registered_address_in_full": "1 High St, Leeds LS1 1AA, United Kingdom", "registered_address": {"locality": "Leeds", "region": "West Yorkshire", "postal_code": "LS1 1AA"},
        **extra,
    }}


def oc_body(companies, page=1, total_pages=1) -> dict:
    return {"api_version": "0.4", "results": {"companies": companies, "page": page, "per_page": 100, "total_pages": total_pages, "total_count": 1}}


# ---------------------------------------------------------------- OpenCorporates


async def test_opencorporates_asks_with_the_documented_parameters_and_maps_a_company():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"], seen["path"], seen["headers"] = dict(request.url.params), request.url.path, request.headers
        return httpx.Response(200, json=oc_body([oc_company(industry_codes=[{"industry_code": {"code": "62012", "description": "Software"}}])]))

    connector = OpenCorporatesConnector(client(handler), TOKEN)
    page = await connector.fetch_page(CompanyQuery("GB", date(2026, 12, 1), date(2026, 12, 20), ("62012", "62020")), 1)

    assert seen["path"] == "/companies/search"
    assert seen["params"] == {
        "country_code": "gb", "incorporation_date": "2026-12-01:2026-12-20", "order": "incorporation_date",
        "per_page": "100", "page": "1", "inactive": "false", "api_token": TOKEN, "industry_codes": "62012|62020",
    }
    record = page.records[0]
    assert (record.registry_number, record.country, record.jurisdiction, record.name) == ("12345678", "GB", "gb", "Acme Ltd")
    assert (record.city, record.region, record.postal_code, record.industry_codes, record.industry) == (
        "Leeds", "West Yorkshire", "LS1 1AA", ("62012",), "Software"
    )
    assert str(record.incorporated_on) == "2026-12-18" and not record.dissolved
    assert page.next_cursor is None and not page.truncated


async def test_opencorporates_pages_and_stops_at_its_page_limit():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=oc_body([oc_company()], page=int(request.url.params["page"]), total_pages=250))

    connector = OpenCorporatesConnector(client(handler), TOKEN)
    assert (await connector.fetch_page(QUERY, 1)).next_cursor == 2
    last = await connector.fetch_page(QUERY, 100)
    assert last.next_cursor is None and last.truncated


async def test_opencorporates_maps_a_us_state_and_a_dissolved_company():
    body = oc_body([oc_company("C1", jurisdiction="us_de"), oc_company("C2", dissolution_date="2026-12-19")])
    connector = OpenCorporatesConnector(client(lambda r: httpx.Response(200, json=body)), TOKEN)
    page = await connector.fetch_page(QUERY, 1)
    assert [(r.country, r.jurisdiction, r.source_ref, r.dissolved) for r in page.records] == [
        ("US", "us_de", "us_de/C1", False), ("GB", "gb", "gb/C2", True),
    ]


@pytest.mark.parametrize("status, error", [(401, SourceAuthError), (403, SourceRateLimited), (429, SourceRateLimited), (503, SourceUnavailable), (400, SourceBadResponse)])
async def test_opencorporates_failures_are_their_own_exceptions(status, error):
    connector = OpenCorporatesConnector(client(lambda r: httpx.Response(status)), TOKEN)
    with pytest.raises(error) as raised:
        await connector.fetch_page(QUERY, 1)
    assert TOKEN not in repr(raised.value) and TOKEN not in str(raised.value)


async def test_a_connection_failure_never_reaches_the_provider_and_a_timeout_may_have():
    def refuse(request):
        raise httpx.ConnectError("no route", request=request)

    def slow(request):
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(SourceUnavailable) as refused:
        await OpenCorporatesConnector(client(refuse), TOKEN).fetch_page(QUERY, 1)
    with pytest.raises(SourceUnavailable) as timed_out:
        await OpenCorporatesConnector(client(slow), TOKEN).fetch_page(QUERY, 1)
    assert (refused.value.request_sent, timed_out.value.request_sent) == (False, True)
    assert refused.value.__cause__ is None and TOKEN not in str(refused.value.__context__ or "")


async def test_the_opencorporates_token_is_kept_out_of_httpxs_request_log(caplog):
    """httpx logs every request URL at INFO; the token only travels in the URL, so the log line must be blanked."""
    install_log_redaction()
    connector = OpenCorporatesConnector(client(lambda r: httpx.Response(200, json=oc_body([]))), TOKEN)
    with caplog.at_level(logging.INFO, logger="httpx"):
        await connector.fetch_page(QUERY, 1)
    lines = [r.getMessage() for r in caplog.records if r.name == "httpx"]
    assert lines and all(TOKEN not in line for line in lines)
    assert any("api_token=***" in line for line in lines)
    assert TOKEN not in caplog.text


async def test_redact_token_blanks_every_value_and_leaves_other_text():
    assert redact_token('GET /x?a=1&api_token=SECRET&b=2 "HTTP/1.1 200"') == 'GET /x?a=1&api_token=***&b=2 "HTTP/1.1 200"'
    assert redact_token("api_token=A and api_token=B") == "api_token=*** and api_token=***"
    assert redact_token("nothing to hide") == "nothing to hide"
    assert redact_token("api_token=") == "api_token=***"


async def test_an_unconfigured_opencorporates_says_so_and_does_not_print_its_token():
    assert not OpenCorporatesConnector(client(lambda r: httpx.Response(200)), "").configured
    assert TOKEN not in repr(OpenCorporatesConnector(client(lambda r: httpx.Response(200)), TOKEN))


# ---------------------------------------------------------------- Companies House


async def test_companies_house_uses_basic_auth_with_the_key_as_user_name():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"], seen["params"], seen["path"] = request.headers["authorization"], dict(request.url.params), request.url.path
        return httpx.Response(200, json={"hits": "1", "kind": "search#advanced-search", "items": [{
            "company_name": "NEW CO LIMITED", "company_number": "00000006", "company_status": "active", "company_type": "ltd",
            "date_of_creation": "2026-12-20", "sic_codes": ["62012"],
            "registered_office_address": {"address_line_1": "1 High St", "locality": "Leeds", "region": "Yorkshire", "postal_code": "LS1 1AA"},
        }]})

    connector = CompaniesHouseConnector(client(handler), "ch-key")
    page = await connector.fetch_page(CompanyQuery("GB", date(2026, 12, 20), date(2026, 12, 20), ("62012",)), 1)

    assert seen["auth"] == "Basic " + base64.b64encode(b"ch-key:").decode()
    assert seen["path"] == "/advanced-search/companies"
    assert seen["params"] == {
        "incorporated_from": "2026-12-20", "incorporated_to": "2026-12-20", "company_status": "active", "size": "100",
        "start_index": "0", "sic_codes": "62012",
    }
    record = page.records[0]
    assert (record.registry_number, record.name, record.country, record.city, record.industry_codes) == (
        "00000006", "NEW CO LIMITED", "GB", "Leeds", ("62012",)
    )
    assert record.address == "1 High St, Leeds, Yorkshire, LS1 1AA" and page.next_cursor is None


async def test_companies_house_pages_by_start_index_and_a_404_is_an_empty_day():
    items = [{"company_name": f"C{n}", "company_number": str(n), "company_status": "active", "date_of_creation": "2026-12-20"} for n in range(100)]
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params["start_index"])
        if request.url.params["start_index"] == "200":
            return httpx.Response(404, json={"errors": [{"error": "company-search-not-found"}]})
        return httpx.Response(200, json={"hits": "300", "items": items})

    connector = CompaniesHouseConnector(client(handler), "k")
    first = await connector.fetch_page(QUERY, 1)
    second = await connector.fetch_page(QUERY, 2)
    third = await connector.fetch_page(QUERY, 3)
    assert (first.next_cursor, second.next_cursor, third.records, third.next_cursor) == (2, 3, [], None)
    assert seen == ["0", "100", "200"]


async def test_companies_house_answers_only_for_the_uk():
    connector = CompaniesHouseConnector(client(lambda r: pytest.fail("asked for another country")), "k")
    assert (await connector.fetch_page(CompanyQuery("IN", date(2026, 12, 1), date(2026, 12, 2)), 1)).records == []


# ---------------------------------------------------------------- Colorado


async def test_colorado_asks_oldest_first_and_maps_a_row():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"], seen["headers"] = dict(request.url.params), request.headers
        return httpx.Response(200, json=[{
            "entityid": "20268532067", "entityname": "Golden Monarch Home Services LLC", "principaladdress1": "485 14th St SE",
            "principalcity": "Loveland", "principalstate": "CO", "principalzipcode": "80537", "entitystatus": "Good Standing",
            "entitytype": "DLLC", "entityformdate": "2026-12-23T00:00:00.000",
        }, {"entityid": "1", "entityname": "Old Co", "entitystatus": "Dissolved", "entityformdate": "2026-12-01T00:00:00.000"}])

    connector = ColoradoConnector(client(handler), "app-token")
    page = await connector.fetch_page(CompanyQuery("US", date(2026, 12, 1), date(2026, 12, 23)), 1)

    assert seen["params"]["$order"] == "entityformdate, entityid" and seen["params"]["$limit"] == "1000"
    assert seen["params"]["$where"] == "entityformdate between '2026-12-01T00:00:00' and '2026-12-23T23:59:59'"
    assert seen["headers"]["x-app-token"] == "app-token"
    first, second = page.records
    assert (first.jurisdiction, first.country, first.region, first.postal_code, str(first.incorporated_on)) == ("us_co", "US", "CO", "80537", "2026-12-23")
    assert first.address == "485 14th St SE, Loveland, CO" and not first.dissolved and second.dissolved
    assert page.next_cursor is None


async def test_colorado_pages_when_a_page_is_full_and_needs_no_key():
    rows = [{"entityid": str(n), "entityname": f"C{n}", "entityformdate": "2026-12-23T00:00:00.000"} for n in range(1000)]
    connector = ColoradoConnector(client(lambda r: httpx.Response(200, json=rows)))
    assert connector.configured and (await connector.fetch_page(CompanyQuery("US", date(2026, 12, 23), date(2026, 12, 23)), 1)).next_cursor == 2


async def test_a_body_that_is_not_json_is_a_bad_response():
    connector = ColoradoConnector(client(lambda r: httpx.Response(200, text="<html>")))
    with pytest.raises(SourceBadResponse):
        await connector.fetch_page(CompanyQuery("US", date(2026, 12, 23), date(2026, 12, 23)), 1)
