"""Prospect sources, runs, results, the website check and the search for people at a company."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from schemas.prospect import ApolloPerson, ProspectResponse

RunSource = Literal["opencorporates", "companies_house", "colorado"]
SOURCE_NAMES = ("opencorporates", "companies_house", "colorado", "domain_feed", "apollo")
SourceName = Literal["opencorporates", "companies_house", "colorado", "domain_feed", "apollo"]
RunStatus = Literal["running", "done", "failed", "skipped"]


# ---------------------------------------------------------------- source settings


class SourceSettingResponse(BaseModel):
    """One source's settings; a source never saved is all off with these defaults."""

    source: SourceName
    enabled: bool = False
    # ISO-2 countries a daily run asks for (the company sources; a blocked country is skipped).
    countries: list[str] = Field(default_factory=list)
    # A company is kept only when its address mentions one of these (empty: all).
    regions: list[str] = Field(default_factory=list)
    # ... and only when its name or industry contains one of these words (empty: all).
    industry_keywords: list[str] = Field(default_factory=list)
    # Industry codes sent to the registry (OpenCorporates and Companies House; the code format is the registry's own).
    industry_codes: list[str] = Field(default_factory=list)
    # domain_feed only: the domain endings to watch (in, co.in, co.uk, uk...).
    tlds: list[str] = Field(default_factory=list)
    # A run stops after making this many new prospects and the next one continues.
    max_new_per_run: int = 200
    # Typed by a manager, shown beside the source's results; not read from any bill.
    monthly_cost: Optional[float] = None
    cost_currency: Optional[str] = None
    # False when this company saved no key for the source (a run is then skipped).
    configured: Optional[bool] = None
    # True only when this server really runs the source by itself every day: the run loop is on (and, for
    # domain_feed, the feed polling too, since the loop does its website checks). Apollo is always false. When
    # false, `enabled` has no effect until the server's schedule is turned on.
    runs_automatically: Optional[bool] = None
    updated_by: Optional[uuid.UUID] = None
    updated_at: Optional[datetime] = None


class SourceSettingUpdate(BaseModel):
    """
    Replaces the source's settings (send every field). The domain feed uses only `enabled` and `tlds` (plus the
    typed cost): `countries`, `regions`, `industry_keywords`, `industry_codes` and `max_new_per_run` are not read
    for it.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    enabled: bool = False
    countries: list[str] = Field(default_factory=list, max_length=60)
    regions: list[str] = Field(default_factory=list, max_length=50)
    industry_keywords: list[str] = Field(default_factory=list, max_length=50)
    industry_codes: list[str] = Field(default_factory=list, max_length=50)
    tlds: list[str] = Field(default_factory=list, max_length=30)
    max_new_per_run: int = Field(200, ge=1, le=5000)
    monthly_cost: Optional[Decimal] = Field(None, ge=0, max_digits=12, decimal_places=2)
    cost_currency: Optional[str] = Field(None, min_length=3, max_length=3)


# ---------------------------------------------------------------- runs


class RunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    source: str
    # ISO-2; ZZ on the domain feed's daily tally rows (the country was not known).
    country: str
    # The India date the run was claimed for; sequence 0 is the scheduled run, others were started by hand.
    run_date: date
    sequence: int
    status: RunStatus
    # Why it did not run, stopped early or failed. skipped: country_blocked (the country's rule), not_configured
    # (this company saved no key), country_not_supported (the registry does not cover it), call_limit (no call left
    # today or this month). done: cap_reached (max_new_per_run), page_limit (the registry's page limit), call_limit
    # (stopped part-way; the next run continues). failed: auth_failed, rate_limited, unavailable, bad_response,
    # error (unexpected). running: taken_over (another process took over a run that had stopped).
    reason: Optional[str] = None
    trigger: Literal["schedule", "manual"]
    started_by: Optional[uuid.UUID] = None
    # The incorporation dates asked for.
    window_from: date
    window_to: date
    # What an early stop left unfetched; the next run continues there (both null when nothing was left).
    resume_from: Optional[date] = None
    resume_to: Optional[date] = None
    calls_used: int
    # Companies that passed the filters: created + already_known.
    found: int
    created: int
    already_known: int
    # Dropped before they could be a prospect: dissolved, no or future date, outside the region or industry filter.
    filtered_out: int
    started_at: datetime
    finished_at: Optional[datetime] = None


class RunStart(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source: RunSource
    country: str = Field(..., min_length=2, max_length=2, description="ISO-2, like IN, GB or US")


# ---------------------------------------------------------------- results


class ResultRow(BaseModel):
    """One source in one country (`country` null: unknown), for prospects created in the dates asked."""

    source: str
    country: Optional[str] = None
    # New prospects the source made. Run sources count the runs' `created` (so prospects later deleted by the
    # cleanup still count); apollo and manual count the prospects themselves.
    found: int
    # Of the prospects created in the period: shortlisted at some point is not recorded, so this counts those
    # now shortlisted or beyond (shortlisted + added as a lead).
    shortlisted: int
    rejected: int
    added_as_lead: int
    # Of those leads: ever qualified (a qualified lead that later converted or was disqualified still counts).
    leads_qualified: int
    # Of those leads: converted (won).
    leads_converted: int
    # Apollo credits settled in the period (by the day they were used) for people of this country.
    apollo_credits_spent: int
    # Calls made to the source's API in the period: runs' calls_used; for apollo, the reveals made.
    api_calls_used: int
    # The source's monthly cost as typed by a manager, with its currency (null when none was typed).
    monthly_cost: Optional[float] = None
    cost_currency: Optional[str] = None


class ResultsResponse(BaseModel):
    # The India dates asked for, both included.
    date_from: date
    date_to: date
    rows: list[ResultRow]


# ---------------------------------------------------------------- from a company to a person


class WebsiteCheckResult(BaseModel):
    prospect: ProspectResponse
    # The blank fields filled (contact_email, contact_phone).
    filled: list[str]
    # Why nothing was filled: no_contact_found, do_not_contact, already_has_contact, country_rule (the prospect's
    # country is blocked, unknown, or call_only and only an email was found: set the country, then check again), or
    # why the site could not be read: unreachable, timeout, dns_failed, server_error, http_error, not_html,
    # robots_disallowed, robots_unreachable, blocked_address, blocked_port, bad_address, redirected_elsewhere,
    # too_many_redirects, too_large, unsupported_encoding, bad_encoding, unreadable, and the pages that are not a
    # business: parked, for_sale, coming_soon, default_page, too_little_content.
    reason: Optional[str] = None
    pages_read: int = 0
    # Where the site seems to be (ISO-2), from its phone code, address or domain ending; null when unknown.
    # Not stored: edit the prospect to set its country.
    country_guess: Optional[str] = None
    business_name: Optional[str] = None


class ApolloCompany(BaseModel):
    """A company Apollo found by name: to pick from, never picked automatically."""

    apollo_organization_id: str
    name: str
    primary_domain: Optional[str] = None
    website_url: Optional[str] = None
    linkedin_url: Optional[str] = None


class PeopleSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    # Job titles and seniorities to look for (Apollo's own values).
    person_titles: list[str] = Field(default_factory=list, max_length=50)
    person_seniorities: list[str] = Field(default_factory=list, max_length=20)
    # A company domain to search, taken from a candidate of an earlier name search; default is the prospect's own.
    domain: Optional[str] = Field(None, max_length=255)
    # Needed when the prospect has no domain: asks Apollo for companies with this name (1 credit a page; needs
    # spend_credits). Returns candidates only; send the chosen one's domain in `domain` to search its people.
    search_companies_by_name: bool = False
    page: int = Field(1, ge=1, le=500)
    per_page: int = Field(25, ge=1, le=100)


class PeopleSearchResult(BaseModel):
    # domain: people of the company's domain (free). company_search: candidate companies (1 credit), no people yet.
    mode: Literal["domain", "company_search"]
    domain: Optional[str] = None
    total_entries: int = 0
    page: int
    per_page: int
    people: list[ApolloPerson] = Field(default_factory=list)
    companies: list[ApolloCompany] = Field(default_factory=list)
    credits_spent: int = 0
