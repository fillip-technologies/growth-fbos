"""
Company registries behind one interface: fetch the new companies of ONE country for a window of
incorporation dates, one page at a time, as a common record. Three connectors:

- OpenCorporates (paid; the main source): `GET /companies/search` (docs checked 2026-12-23). The
  API token only travels as the `api_token` query parameter, so httpx's INFO request log (which
  prints the whole URL) is given a filter that blanks it; see `install_log_redaction`.
- Companies House (UK, free, official): `GET /advanced-search/companies`, HTTP basic auth with the
  key as the user name and an empty password. Its date format and ordering are not documented, so the
  runner reads it a day at a time.
- Colorado (US, free, no key): the Socrata dataset 4ykn-tg5h (field names read from its live metadata).

The last two exist so the trial can compare freshness and cost with OpenCorporates.

Each failure is its own exception and never carries a URL, a key or the provider's own text.
"""

from dataclasses import dataclass, field
from datetime import date, datetime
import logging
from typing import Any, Optional, Protocol

import httpx

logger = logging.getLogger("revenue.company_sources")

OPENCORPORATES = "opencorporates"
COMPANIES_HOUSE = "companies_house"
COLORADO = "colorado"
COMPANY_SOURCES = (OPENCORPORATES, COMPANIES_HOUSE, COLORADO)

# newest_first / oldest_first: the connector returns records in that order of incorporation date, so a
# run stopped early leaves a contiguous part of the window to continue. unordered: ask one day at a time.
NEWEST_FIRST = "newest_first"
OLDEST_FIRST = "oldest_first"
UNORDERED = "unordered"


class SourceError(Exception):
    """Base of every failure of a company source."""


class SourceAuthError(SourceError):
    """The key or token was refused (401, or 403 where that means a bad key)."""


class SourceRateLimited(SourceError):
    """The provider is limiting requests (429, or OpenCorporates' 403 while rate limiting)."""

    def __init__(self, retry_after_seconds: Optional[int] = None) -> None:
        super().__init__("rate limited")
        self.retry_after_seconds = retry_after_seconds


class SourceUnavailable(SourceError):
    """Could not connect, timed out, or the provider answered 5xx."""

    # True: the request left, so the provider may have counted it. False: it never reached the provider.
    def __init__(self, request_sent: bool) -> None:
        super().__init__("unavailable")
        self.request_sent = request_sent


class SourceBadResponse(SourceError):
    """An answer that is not what the documentation says (not JSON, wrong shape, an unexpected status)."""


@dataclass(frozen=True)
class CompanyRecord:
    source: str
    jurisdiction: str  # lower case: "in", "gb", "us_co"
    registry_number: str
    name: str
    country: str  # ISO-2, upper case
    incorporated_on: Optional[date]
    dissolved: bool = False
    region: Optional[str] = None
    city: Optional[str] = None
    address: Optional[str] = None
    postal_code: Optional[str] = None
    industry: Optional[str] = None
    industry_codes: tuple[str, ...] = ()
    company_type: Optional[str] = None

    @property
    def source_ref(self) -> str:
        return f"{self.jurisdiction}/{self.registry_number}"


@dataclass(frozen=True)
class CompanyQuery:
    country: str
    date_from: date
    date_to: date
    industry_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class CompanyPage:
    records: list[CompanyRecord]
    # The cursor of the next page, or None when this was the last one the connector can give.
    next_cursor: Optional[int] = None
    # True when the connector stopped at its own page limit with more records left.
    truncated: bool = False


# Registries that cover one country only: asking them about another would be an empty run marked done.
ONLY_COUNTRY = {COMPANIES_HOUSE: "GB", COLORADO: "US"}


class CompanyConnector(Protocol):
    source: str
    order: str
    # True: every page is a call that is counted against the provider's call limit.
    counts_calls: bool
    configured: bool

    async def fetch_page(self, query: CompanyQuery, cursor: int) -> CompanyPage:
        """Page `cursor` (from 1) of the query. Raises SourceError."""
        ...


# ---------------------------------------------------------------- keeping tokens out of logs


class _RedactTokens(logging.Filter):
    """Blanks `api_token=...` in a log line. httpx logs every request's full URL at INFO."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = redact_token(message)
        if redacted != message:
            record.msg, record.args = redacted, None
        return True


def redact_token(text: str) -> str:
    """Replaces the value of every `api_token=` with `***`; linear, no regular expression."""
    marker = "api_token="
    out, position = [], 0
    while True:
        start = text.find(marker, position)
        if start < 0:
            out.append(text[position:])
            return "".join(out)
        value_start = start + len(marker)
        end = value_start
        while end < len(text) and text[end] not in '&" \t\r\n\'':
            end += 1
        out.append(text[position:value_start])
        out.append("***")
        position = end


def install_log_redaction() -> None:
    """Idempotent: puts the filter on the loggers that print request URLs."""
    for name in ("httpx", "httpcore"):
        target = logging.getLogger(name)
        if not any(isinstance(existing, _RedactTokens) for existing in target.filters):
            target.addFilter(_RedactTokens())


install_log_redaction()


# ---------------------------------------------------------------- shared helpers


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_date(value: Any) -> Optional[date]:
    text = _text(value)
    if not text:
        return None
    try:
        return datetime.fromisoformat(text[:10]).date() if len(text) >= 10 else None
    except ValueError:
        return None


def json_object(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError as exc:
        raise SourceBadResponse("not JSON") from exc
    if not isinstance(body, dict):
        raise SourceBadResponse("unexpected JSON shape")
    return body


def _retry_after(response: httpx.Response) -> Optional[int]:
    raw = response.headers.get("retry-after")
    try:
        return max(0, int(float(raw))) if raw is not None else None
    except ValueError:
        return None


async def http_get(
    http: httpx.AsyncClient, url: str, *, params: dict, headers: Optional[dict] = None,
    auth: Optional[httpx.Auth | tuple[str, str]] = None, forbidden_is_rate_limit: bool = False,
    not_found_is_empty: bool = False,
) -> Optional[httpx.Response]:
    """
    One GET. Returns the 2xx response (None for a 404 when `not_found_is_empty`). The exceptions
    carry no URL: `from None` keeps the transport error, whose text may name it, out of tracebacks.
    """
    try:
        response = await http.get(url, params=params, headers=headers, auth=auth)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        logger.warning("%s: could not connect", _host_of(http))
        raise SourceUnavailable(request_sent=False) from None
    except httpx.TimeoutException:
        logger.warning("%s: timed out", _host_of(http))
        raise SourceUnavailable(request_sent=True) from None
    except httpx.HTTPError:
        logger.warning("%s: request failed", _host_of(http))
        raise SourceUnavailable(request_sent=True) from None
    status = response.status_code
    if 200 <= status < 300:
        return response
    if status == 404 and not_found_is_empty:
        return None
    if status == 401 or (status == 403 and not forbidden_is_rate_limit):
        raise SourceAuthError()
    if status == 429 or (status == 403 and forbidden_is_rate_limit):
        raise SourceRateLimited(_retry_after(response))
    if status >= 500:
        logger.warning("%s answered %s", _host_of(http), status)
        raise SourceUnavailable(request_sent=True)
    logger.warning("%s answered unexpected %s", _host_of(http), status)
    raise SourceBadResponse(f"unexpected status {status}")


def _host_of(http: httpx.AsyncClient) -> str:
    return http.base_url.host or "company source"


# ---------------------------------------------------------------- OpenCorporates


class OpenCorporatesConnector:
    """
    `GET {base}/companies/search?country_code=..&incorporation_date=from:to&order=incorporation_date
    &per_page=100&page=n&api_token=..`. `order=incorporation_date` is newest first. `page` is capped at
    100 by OpenCorporates, so a window with more than 10,000 companies is `truncated` and continues
    in a later run.
    """

    source = OPENCORPORATES
    order = NEWEST_FIRST
    counts_calls = True
    PER_PAGE = 100
    MAX_PAGE = 100

    def __init__(self, http: httpx.AsyncClient, api_token: str) -> None:
        self._http = http
        self._token = api_token

    @property
    def configured(self) -> bool:
        return bool(self._token)

    def __repr__(self) -> str:
        return f"OpenCorporatesConnector(configured={self.configured})"

    async def fetch_page(self, query: CompanyQuery, cursor: int) -> CompanyPage:
        params = {
            "country_code": query.country.lower(),
            "incorporation_date": f"{query.date_from.isoformat()}:{query.date_to.isoformat()}",
            "order": "incorporation_date",
            "per_page": str(self.PER_PAGE),
            "page": str(cursor),
            "inactive": "false",
            "api_token": self._token,
        }
        if query.industry_codes:
            params["industry_codes"] = "|".join(query.industry_codes)  # pipe: match any
        response = await http_get(self._http, "/companies/search", params=params, forbidden_is_rate_limit=True)
        results = json_object(response).get("results")
        if not isinstance(results, dict):
            raise SourceBadResponse("no results object")
        companies = results.get("companies")
        if not isinstance(companies, list):
            raise SourceBadResponse("no companies list")
        records = [record for item in companies if (record := self._record(item)) is not None]
        total_pages = results.get("total_pages")
        more = isinstance(total_pages, int) and cursor < total_pages
        if more and cursor >= self.MAX_PAGE:
            return CompanyPage(records, next_cursor=None, truncated=True)
        return CompanyPage(records, next_cursor=cursor + 1 if more else None)

    @staticmethod
    def _record(item: Any) -> Optional[CompanyRecord]:
        company = item.get("company") if isinstance(item, dict) else None
        if not isinstance(company, dict):
            return None
        number, name = _text(company.get("company_number")), _text(company.get("name"))
        jurisdiction = (_text(company.get("jurisdiction_code")) or "").lower()
        if not number or not name or not jurisdiction:
            return None
        address = company.get("registered_address") if isinstance(company.get("registered_address"), dict) else {}
        status = (_text(company.get("current_status")) or "").lower()
        codes, descriptions = _industry_of(company.get("industry_codes"))
        return CompanyRecord(
            source=OPENCORPORATES, jurisdiction=jurisdiction, registry_number=number, name=name,
            country=jurisdiction.split("_", 1)[0].upper(),
            incorporated_on=_parse_date(company.get("incorporation_date")),
            dissolved=bool(
                company.get("inactive") or _text(company.get("dissolution_date")) or "dissol" in status
            ),
            region=_text(address.get("region")), city=_text(address.get("locality")),
            address=_text(company.get("registered_address_in_full")), postal_code=_text(address.get("postal_code")),
            industry="; ".join(descriptions)[:255] or None, industry_codes=codes,
            company_type=_text(company.get("company_type")),
        )


def _industry_of(raw: Any) -> tuple[tuple[str, ...], list[str]]:
    codes: list[str] = []
    descriptions: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        entry = item.get("industry_code") if isinstance(item, dict) else None
        if not isinstance(entry, dict):
            continue
        if code := _text(entry.get("code")):
            codes.append(code)
        if description := _text(entry.get("description")):
            descriptions.append(description)
    return tuple(codes), descriptions


# ---------------------------------------------------------------- Companies House


class CompaniesHouseConnector:
    """
    `GET {base}/advanced-search/companies?incorporated_from=..&incorporated_to=..&size=100&start_index=n
    &company_status=active` (`YYYY-MM-DD` dates: the page does not state the format, so the first
    trial must confirm it). The order of results is not documented, hence one day at a time.
    """

    source = COMPANIES_HOUSE
    order = UNORDERED
    counts_calls = False
    SIZE = 100

    def __init__(self, http: httpx.AsyncClient, api_key: str) -> None:
        self._http = http
        self._key = api_key

    @property
    def configured(self) -> bool:
        return bool(self._key)

    def __repr__(self) -> str:
        return f"CompaniesHouseConnector(configured={self.configured})"

    async def check_key(self) -> None:
        """
        Whether Companies House accepts the key: one small free call to `GET /search/companies`
        with `q=company` and `items_per_page=1`. Raises SourceError (SourceAuthError on 401/403).
        """
        await http_get(
            self._http, "/search/companies", params={"q": "company", "items_per_page": "1"},
            auth=(self._key, ""), not_found_is_empty=True,
        )

    async def fetch_page(self, query: CompanyQuery, cursor: int) -> CompanyPage:
        if query.country != "GB":
            return CompanyPage([])
        offset = (cursor - 1) * self.SIZE
        params = {
            "incorporated_from": query.date_from.isoformat(), "incorporated_to": query.date_to.isoformat(),
            "company_status": "active", "size": str(self.SIZE), "start_index": str(offset),
        }
        if query.industry_codes:
            params["sic_codes"] = ",".join(query.industry_codes)
        response = await http_get(
            self._http, "/advanced-search/companies", params=params, auth=(self._key, ""), not_found_is_empty=True
        )
        if response is None:  # 404 "No companies found"
            return CompanyPage([])
        body = json_object(response)
        items = body.get("items")
        if items is None:
            return CompanyPage([])
        if not isinstance(items, list):
            raise SourceBadResponse("items is not a list")
        records = [record for item in items if (record := self._record(item)) is not None]
        hits = body.get("hits")
        try:
            total = int(hits)
        except (TypeError, ValueError):
            total = offset + len(items)
        more = len(items) >= self.SIZE and offset + len(items) < total
        return CompanyPage(records, next_cursor=cursor + 1 if more else None)

    @staticmethod
    def _record(item: Any) -> Optional[CompanyRecord]:
        if not isinstance(item, dict):
            return None
        number, name = _text(item.get("company_number")), _text(item.get("company_name"))
        if not number or not name:
            return None
        office = item.get("registered_office_address") if isinstance(item.get("registered_office_address"), dict) else {}
        status = (_text(item.get("company_status")) or "").lower()
        sic = item.get("sic_codes")
        parts = [_text(office.get(key)) for key in ("address_line_1", "address_line_2", "locality", "region", "postal_code")]
        return CompanyRecord(
            source=COMPANIES_HOUSE, jurisdiction="gb", registry_number=number, name=name, country="GB",
            incorporated_on=_parse_date(item.get("date_of_creation")),
            dissolved=bool(_text(item.get("date_of_cessation")) or "dissol" in status or status in ("closed", "removed")),
            region=_text(office.get("region")), city=_text(office.get("locality")),
            address=", ".join(part for part in parts if part) or None, postal_code=_text(office.get("postal_code")),
            industry_codes=tuple(str(code) for code in sic) if isinstance(sic, list) else (),
            company_type=_text(item.get("company_type")),
        )


# ---------------------------------------------------------------- Colorado


class ColoradoConnector:
    """
    `GET {base}/resource/4ykn-tg5h.json?$where=entityformdate between 'from' and 'to'
    &$order=entityformdate,entityid&$limit=1000&$offset=n`; oldest first. It has no industry, so
    industry codes do not apply. Dates in the future are skipped by the runner.
    """

    source = COLORADO
    order = OLDEST_FIRST
    counts_calls = False
    LIMIT = 1000
    DATASET = "/resource/4ykn-tg5h.json"

    def __init__(self, http: httpx.AsyncClient, app_token: str = "") -> None:
        self._http = http
        self._app_token = app_token

    @property
    def configured(self) -> bool:  # needs no key
        return True

    def __repr__(self) -> str:
        return "ColoradoConnector()"

    async def fetch_page(self, query: CompanyQuery, cursor: int) -> CompanyPage:
        if query.country != "US":
            return CompanyPage([])
        offset = (cursor - 1) * self.LIMIT
        params = {
            "$where": (
                f"entityformdate between '{query.date_from.isoformat()}T00:00:00' "
                f"and '{query.date_to.isoformat()}T23:59:59'"
            ),
            "$order": "entityformdate, entityid",
            "$limit": str(self.LIMIT),
            "$offset": str(offset),
        }
        headers = {"X-App-Token": self._app_token} if self._app_token else None
        response = await http_get(self._http, self.DATASET, params=params, headers=headers)
        try:
            rows = response.json()
        except ValueError:
            raise SourceBadResponse("not JSON") from None
        if not isinstance(rows, list):
            raise SourceBadResponse("unexpected JSON shape")
        records = [record for row in rows if (record := self._record(row)) is not None]
        return CompanyPage(records, next_cursor=cursor + 1 if len(rows) >= self.LIMIT else None)

    @staticmethod
    def _record(row: Any) -> Optional[CompanyRecord]:
        if not isinstance(row, dict):
            return None
        number, name = _text(row.get("entityid")), _text(row.get("entityname"))
        if not number or not name:
            return None
        status = (_text(row.get("entitystatus")) or "").lower()
        return CompanyRecord(
            source=COLORADO, jurisdiction="us_co", registry_number=number, name=name, country="US",
            incorporated_on=_parse_date(row.get("entityformdate")),
            dissolved=any(word in status for word in ("dissol", "withdrawn", "cancel", "revoked", "expired")),
            region=_text(row.get("principalstate")), city=_text(row.get("principalcity")),
            address=", ".join(p for p in (_text(row.get("principaladdress1")), _text(row.get("principalcity")), _text(row.get("principalstate"))) if p) or None,
            postal_code=_text(row.get("principalzipcode")), company_type=_text(row.get("entitytype")),
        )


@dataclass
class CompanyConnectors:
    """The connectors this server was set up with, by source name."""

    by_source: dict[str, CompanyConnector] = field(default_factory=dict)

    def get(self, source: str) -> Optional[CompanyConnector]:
        return self.by_source.get(source)
