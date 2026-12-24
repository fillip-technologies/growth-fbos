"""
Apollo's API (https://docs.apollo.io), the only place that knows its paths, parameters and field
names (checked 2026-12-23 against the people-api-search, people-enrichment, organization-enrichment
and poll-webhook-result reference pages).

The key goes only in the `x-api-key` header of each request. It is never logged, never part of an
error message and never in a response of ours. Each failure is its own exception, and says whether
the call may have been charged (`charge_unknown`): a rejected request was not, a timeout may have been.
"""

from dataclasses import dataclass, field
import logging
from typing import Any, Optional

import httpx

logger = logging.getLogger("revenue.apollo")

PEOPLE_SEARCH_PATH = "/api/v1/mixed_people/api_search"
PEOPLE_MATCH_PATH = "/api/v1/people/match"
USAGE_STATS_PATH = "/api/v1/usage_stats/api_usage_stats"
COMPANY_SEARCH_PATH = "/api/v1/mixed_companies/search"
ORGANIZATION_ENRICH_PATH = "/api/v1/organizations/enrich"
WEBHOOK_RESULT_PATH = "/api/v1/webhook_result/{request_id}"

MAX_PER_PAGE = 100  # people search: 100 records a page
# What Apollo puts in `email` when the address is not unlocked.
LOCKED_EMAIL_MARKER = "email_not_unlocked"


class ApolloError(Exception):
    """Base of every Apollo failure."""

    # False: Apollo certainly did not charge. True: it may have.
    charge_unknown = False


class ApolloAuthError(ApolloError):
    """401 or 403: the key is invalid, or its plan lacks the endpoint."""


class ApolloOutOfCreditsError(ApolloError):
    """402: the Apollo account has no credits left (a plan limit, not FBOS's own monthly limit)."""


class ApolloUnexpectedError(ApolloError):
    """An answer that is neither success nor a documented failure (404, 409, 3xx...)."""

    def __init__(self, status_code: int, charge_unknown: bool) -> None:
        super().__init__(f"unexpected status {status_code}")
        self.status_code = status_code
        self.charge_unknown = charge_unknown


class ApolloRejectedError(ApolloError):
    """400 or 422: Apollo did not accept the parameters."""

    def __init__(self, code: Optional[str] = None) -> None:
        super().__init__(code or "rejected")
        self.code = code


class ApolloRateLimitError(ApolloError):
    """429: wait `retry_after_seconds` (Apollo's `retry-after` header) before trying again."""

    def __init__(self, retry_after_seconds: Optional[int]) -> None:
        super().__init__("rate limited")
        self.retry_after_seconds = retry_after_seconds


class ApolloTimeoutError(ApolloError):
    """No answer in time. Apollo may have processed the request."""

    def __init__(self, charge_unknown: bool) -> None:
        super().__init__("timeout")
        self.charge_unknown = charge_unknown


class ApolloUnavailableError(ApolloError):
    """The request failed before Apollo answered, or Apollo answered 5xx."""

    def __init__(self, charge_unknown: bool) -> None:
        super().__init__("unavailable")
        self.charge_unknown = charge_unknown


class ApolloResultPending(Exception):
    """The mobile number result is not ready yet; try again after `retry_after_seconds`."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__("pending")
        self.retry_after_seconds = retry_after_seconds


class ApolloResultGone(ApolloError):
    """The poll's request id is unknown, expired (after 30 days) or invalid: no result will come."""

    charge_unknown = True


@dataclass(frozen=True)
class PersonHit:
    """One person from a search: no email or phone yet (those cost credits)."""

    apollo_id: str
    first_name: Optional[str]
    last_name_obfuscated: Optional[str]
    title: Optional[str]
    organization_name: Optional[str]
    has_email: bool
    has_direct_phone: bool


@dataclass(frozen=True)
class PeoplePage:
    total_entries: int
    people: list[PersonHit]


@dataclass(frozen=True)
class CompanyHit:
    """One company from a search by name: what is needed to choose between them."""

    apollo_id: str
    name: str
    primary_domain: Optional[str]
    website_url: Optional[str]
    linkedin_url: Optional[str]


@dataclass(frozen=True)
class CompaniesPage:
    total_entries: int
    companies: list[CompanyHit]


@dataclass(frozen=True)
class PersonMatch:
    """What a people/match call answered, reduced to what FBOS keeps."""

    found: bool
    apollo_id: Optional[str] = None
    name: Optional[str] = None
    title: Optional[str] = None
    email: Optional[str] = None  # None when absent or still locked
    email_status: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    country: Optional[str] = None  # the name Apollo gives ("India"), as the person's own location
    organization_name: Optional[str] = None
    organization_domain: Optional[str] = None
    organization_website: Optional[str] = None
    organization_industry: Optional[str] = None
    organization_employees: Optional[int] = None
    linkedin_url: Optional[str] = None
    # people/match with reveal_phone_number: pending | skipped | not_attempted | None
    phone_status: Optional[str] = None
    # The id to poll with (the top-level `request_id_str`, not phone_enrichment.request_id).
    request_id: Optional[str] = None


@dataclass(frozen=True)
class PhoneResult:
    numbers: list[str] = field(default_factory=list)  # E.164 as Apollo sanitized them, best first
    credits_consumed: Optional[int] = None


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _retry_after(response: httpx.Response) -> Optional[int]:
    raw = response.headers.get("retry-after")
    if raw is None:
        return None
    try:
        return max(0, int(float(raw)))
    except ValueError:
        return None


def _error_code(response: httpx.Response) -> Optional[str]:
    try:
        body = response.json()
    except ValueError:
        return None
    details = body.get("error_details") if isinstance(body, dict) else None
    return _text(details.get("code")) if isinstance(details, dict) else None


class ApolloClient:
    def __init__(self, http: httpx.AsyncClient, api_key: str) -> None:
        self._http = http
        self._api_key = api_key

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    def __repr__(self) -> str:  # the key must not leak through a repr in a log or traceback
        return f"ApolloClient(configured={self.configured})"

    async def _send(
        self, method: str, path: str, *, params: Optional[list[tuple[str, str]]] = None, sent_unknown: bool,
        also_ok: tuple[int, ...] = (),
    ) -> Any:
        """
        One request; answers only a 2xx response, or one whose status is in `also_ok` (the poll
        reads 404 and 410 itself). `sent_unknown`: whether a failure after the request left may
        have been charged (a call that spends credits). A failure to connect is never a charge.
        """
        try:
            response = await self._http.request(
                method, path, params=params, headers={"x-api-key": self._api_key}
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            logger.warning("Apollo %s %s: could not connect (%s)", method, path.split("/{")[0], type(exc).__name__)
            raise ApolloUnavailableError(charge_unknown=False) from exc
        except httpx.TimeoutException as exc:
            logger.warning("Apollo %s: timed out (%s)", method, type(exc).__name__)
            raise ApolloTimeoutError(charge_unknown=sent_unknown) from exc
        except httpx.HTTPError as exc:
            logger.warning("Apollo %s: request failed (%s)", method, type(exc).__name__)
            raise ApolloUnavailableError(charge_unknown=sent_unknown) from exc

        status = response.status_code
        if 200 <= status < 300 or status in also_ok:
            return response
        if status in (401, 403):
            raise ApolloAuthError()
        if status == 402:
            raise ApolloOutOfCreditsError()
        if status in (400, 422):
            raise ApolloRejectedError(_error_code(response))
        if status == 429:
            raise ApolloRateLimitError(_retry_after(response))
        if status >= 500:
            logger.warning("Apollo %s answered %s", method, status)
            raise ApolloUnavailableError(charge_unknown=sent_unknown)
        logger.warning("Apollo %s answered unexpected %s", method, status)
        # Another 4xx was refused before any work; a redirect or other answer may have been processed.
        raise ApolloUnexpectedError(status, charge_unknown=sent_unknown and not 400 <= status < 500)

    async def search_people(self, filters: dict[str, Any], page: int, per_page: int) -> PeoplePage:
        """People search (0 credits). `filters` maps Apollo's parameter names (without `[]`) to a value or list."""
        params: list[tuple[str, str]] = [("page", str(page)), ("per_page", str(min(per_page, MAX_PER_PAGE)))]
        for name, value in filters.items():
            if isinstance(value, (list, tuple)):
                params.extend((f"{name}[]", str(item)) for item in value)
            elif value is not None:
                params.append((name, str(value)))
        response = await self._send("POST", PEOPLE_SEARCH_PATH, params=params, sent_unknown=False)
        body = _json(response)
        people = [
            PersonHit(
                apollo_id=str(person["id"]),
                first_name=_text(person.get("first_name")),
                last_name_obfuscated=_text(person.get("last_name_obfuscated")),
                title=_text(person.get("title")),
                organization_name=_text((person.get("organization") or {}).get("name")),
                has_email=bool(person.get("has_email")),
                has_direct_phone=str(person.get("has_direct_phone") or "").lower().startswith("yes"),
            )
            for person in body.get("people") or []
            if isinstance(person, dict) and person.get("id")
        ]
        return PeoplePage(total_entries=int(body.get("total_entries") or 0), people=people)

    async def check_key(self) -> None:
        """
        Whether Apollo accepts the key: POST /api/v1/usage_stats/api_usage_stats, which Apollo documents at
        0 credits (docs.apollo.io/reference/view-api-usage-stats). 401 and 403 raise ApolloAuthError.
        """
        await self._send("POST", USAGE_STATS_PATH, sent_unknown=False)

    async def search_companies(self, name: str, page: int, per_page: int) -> CompaniesPage:
        """
        Companies whose name contains `name` (mixed_companies/search, q_organization_name, parameters in the
        query string as the reference shows). Costs 1 credit a page, so a failure after the request left
        may have been charged.
        """
        params = [("q_organization_name", name), ("page", str(page)), ("per_page", str(min(per_page, MAX_PER_PAGE)))]
        response = await self._send("POST", COMPANY_SEARCH_PATH, params=params, sent_unknown=True)
        body = _json(response)
        pagination = body.get("pagination") if isinstance(body.get("pagination"), dict) else {}
        companies = [
            CompanyHit(
                apollo_id=str(item["id"]), name=_text(item.get("name")) or "",
                primary_domain=_text(item.get("primary_domain")), website_url=_text(item.get("website_url")),
                linkedin_url=_text(item.get("linkedin_url")),
            )
            for item in body.get("organizations") or []
            if isinstance(item, dict) and item.get("id") and _text(item.get("name"))
        ]
        total = pagination.get("total_entries")
        return CompaniesPage(total_entries=total if isinstance(total, int) else len(companies), companies=companies)

    async def match_person(
        self, *, apollo_id: Optional[str] = None, first_name: Optional[str] = None, last_name: Optional[str] = None,
        organization_name: Optional[str] = None, domain: Optional[str] = None, email: Optional[str] = None,
        reveal_phone: bool = False,
    ) -> PersonMatch:
        """
        people/match: 1 credit for the email, plus 8 when a mobile is found. With `reveal_phone` the
        mobile comes later by polling (`poll_only=true`: no public webhook needed).
        """
        params = [
            (name, value)
            for name, value in (
                ("id", apollo_id), ("first_name", first_name), ("last_name", last_name),
                ("organization_name", organization_name), ("domain", domain), ("email", email),
            )
            if value
        ]
        if reveal_phone:
            params += [("reveal_phone_number", "true"), ("poll_only", "true")]
        response = await self._send("POST", PEOPLE_MATCH_PATH, params=params, sent_unknown=True)
        body = _json(response)
        person = body.get("person")
        if not isinstance(person, dict) or person.get("match_confidence") == "none":
            return PersonMatch(found=False, **_phone_part(body))
        organization = person.get("organization") if isinstance(person.get("organization"), dict) else {}
        email = _text(person.get("email"))
        if email and LOCKED_EMAIL_MARKER in email:
            email = None
        employees = organization.get("estimated_num_employees")
        return PersonMatch(
            found=True,
            apollo_id=_text(person.get("id")),
            name=_text(person.get("name")),
            title=_text(person.get("title")),
            email=email,
            email_status=_text(person.get("email_status")),
            city=_text(person.get("city")),
            state=_text(person.get("state")),
            country=_text(person.get("country")),
            organization_name=_text(organization.get("name")),
            organization_domain=_text(organization.get("primary_domain")),
            organization_website=_text(organization.get("website_url")),
            organization_industry=_text(organization.get("industry")),
            organization_employees=employees if isinstance(employees, int) else None,
            linkedin_url=_text(person.get("linkedin_url")),
            **_phone_part(body),
        )

    async def poll_phone(self, request_id: str) -> PhoneResult:
        """
        The mobile numbers of a people/match call (free). Raises ApolloResultPending while Apollo
        is still working, ApolloResultGone when no result will ever come.
        """
        path = WEBHOOK_RESULT_PATH.format(request_id=request_id)
        try:
            response = await self._send("GET", path, sent_unknown=True, also_ok=(404, 410))
        except ApolloRejectedError as exc:  # 400: invalid_request_id
            raise ApolloResultGone() from exc
        status = response.status_code
        if status == 410:
            raise ApolloResultGone()
        if status == 404:
            code = (_error_code(response) or "").upper()
            if code.endswith("RESULT_PENDING") or "RESULT_PENDING" in code or _legacy_pending(response):
                raise ApolloResultPending(_pending_seconds(response))
            raise ApolloResultGone()
        result = _json(response).get("webhook_result") or {}
        numbers: list[tuple[int, str]] = []
        for person in result.get("people") or []:
            for phone in (person or {}).get("phone_numbers") or []:
                number = _text(phone.get("sanitized_number")) or _text(phone.get("raw_number"))
                if number:
                    # Mobiles first.
                    numbers.append((0 if phone.get("type_cd") == "mobile" else 1, number))
        credits = result.get("credits_consumed")
        return PhoneResult(
            numbers=[number for _, number in sorted(numbers, key=lambda pair: pair[0])],
            credits_consumed=credits if isinstance(credits, int) else None,
        )


def _json(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError as exc:
        raise ApolloUnavailableError(charge_unknown=True) from exc
    return body if isinstance(body, dict) else {}


def _phone_part(body: dict) -> dict:
    enrichment = body.get("phone_enrichment") if isinstance(body.get("phone_enrichment"), dict) else {}
    return {"phone_status": _text(enrichment.get("status")), "request_id": _text(body.get("request_id_str"))}


def _legacy_pending(response: httpx.Response) -> bool:
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("error_code") == "result_pending"


def _pending_seconds(response: httpx.Response) -> int:
    try:
        body = response.json()
    except ValueError:
        return 10
    suggestions = ((body.get("error_details") or {}).get("suggestions") or []) if isinstance(body, dict) else []
    for suggestion in suggestions:
        seconds = suggestion.get("retry_after_seconds") if isinstance(suggestion, dict) else None
        if isinstance(seconds, int):
            return seconds
    legacy = body.get("retry_after_seconds") if isinstance(body, dict) else None
    return legacy if isinstance(legacy, int) else 10
