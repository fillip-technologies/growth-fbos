import uuid
from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from schemas.lead import LeadResponse

ProspectKind = Literal["company", "person", "domain"]
ProspectSource = Literal["apollo", "opencorporates", "companies_house", "colorado", "domain_feed", "manual"]
ProspectStatus = Literal["new", "shortlisted", "rejected", "added_as_lead"]
CountryRuleName = Literal["email_allowed", "call_only", "blocked"]


def _blank_to_none(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


class CountryRuleRef(BaseModel):
    country: Optional[str] = None
    rule: CountryRuleName
    # default: built-in starting rule; reviewed: set by a person for this organization.
    origin: Literal["default", "reviewed"]


class ProspectResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: ProspectKind
    source: str
    source_ref: str
    company_name: Optional[str] = None
    registry_number: Optional[str] = None
    jurisdiction: Optional[str] = None
    country: Optional[str] = None
    region: Optional[str] = None
    city: Optional[str] = None
    address: Optional[str] = None
    postal_code: Optional[str] = None
    time_zone: Optional[str] = None
    language: Optional[str] = None
    website: Optional[str] = None
    domain: Optional[str] = None
    industry: Optional[str] = None
    employee_count: Optional[int] = None
    incorporated_on: Optional[date] = None
    contact_name: Optional[str] = None
    contact_title: Optional[str] = None
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    status: ProspectStatus
    owner_user_id: Optional[uuid.UUID] = None
    lead_id: Optional[uuid.UUID] = None
    # The company or domain prospect a person was found at (people-search); null otherwise.
    parent_prospect_id: Optional[uuid.UUID] = None
    reject_reason: Optional[str] = None
    email_revealed_at: Optional[datetime] = None
    # None | pending | revealed | not_found | failed
    phone_status: Optional[str] = None
    details: dict = Field(default_factory=dict)
    # What the country's rule allows for this prospect (an unknown country is blocked).
    country_rule: CountryRuleRef
    # True when its email, phone or domain is on the do-not-contact list.
    do_not_contact: bool = False
    created_at: datetime
    updated_at: datetime
    version: int


class ProspectUpdate(BaseModel):
    """Corrections to a prospect's details. `null` or blank clears an optional one."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    company_name: Optional[str] = Field(None, max_length=255)
    country: Optional[str] = Field(None, max_length=2, description="Two-letter ISO code; blank = unknown")
    region: Optional[str] = Field(None, max_length=100)
    city: Optional[str] = Field(None, max_length=100)
    address: Optional[str] = Field(None, max_length=500)
    postal_code: Optional[str] = Field(None, max_length=20)
    time_zone: Optional[str] = Field(None, max_length=64)
    language: Optional[str] = Field(None, max_length=35)
    website: Optional[str] = Field(None, max_length=255)
    industry: Optional[str] = Field(None, max_length=255)
    employee_count: Optional[int] = Field(None, ge=0)
    contact_name: Optional[str] = Field(None, max_length=255)
    contact_title: Optional[str] = Field(None, max_length=255)
    contact_email: Optional[str] = Field(None, max_length=255)
    contact_phone: Optional[str] = Field(None, max_length=50, description="With its country code (+91...)")


class ProspectReject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=1, max_length=512)

    @field_validator("reason")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Must not be blank.")
        return cleaned


class ProspectAssign(BaseModel):
    """Give the prospect to someone who may work prospects, or with no `to_user_id` free it."""

    model_config = ConfigDict(extra="forbid")

    to_user_id: Optional[uuid.UUID] = None


class ProspectBulkStatus(BaseModel):
    """Shortlist or reject up to 100 prospects at once; all or none."""

    model_config = ConfigDict(extra="forbid")

    prospect_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=100)
    status: Literal["shortlisted", "rejected"]
    reason: Optional[str] = Field(None, max_length=512, description="Required when rejecting")


class ProspectBulkResult(BaseModel):
    updated: list[ProspectResponse]


class ProspectMatch(BaseModel):
    id: uuid.UUID
    code: Optional[str] = None
    name: str
    status: str
    # registry (number + country) | domain | email | name
    reasons: list[str]


class ProspectMatches(BaseModel):
    leads: list[ProspectMatch]
    customers: list[ProspectMatch]


class ProspectToLead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Add it although existing leads or customers look like it.
    confirm_matches: bool = False


class ProspectToLeadResult(BaseModel):
    prospect: ProspectResponse
    lead: LeadResponse
    # False when the prospect was already a lead (the same lead comes back).
    created: bool


# ---------------------------------------------------------------- Apollo search


class ApolloSearchFilters(BaseModel):
    """
    Apollo's people search filters (names as in its docs). `country` is not an Apollo filter: it is
    the ISO code of the country being searched, kept with the results so saved prospects know theirs.
    """

    model_config = ConfigDict(extra="forbid")

    country: Optional[str] = Field(None, max_length=2)
    person_titles: list[str] = Field(default_factory=list, max_length=50)
    person_seniorities: list[str] = Field(default_factory=list, max_length=20)
    person_locations: list[str] = Field(default_factory=list, max_length=50)
    organization_locations: list[str] = Field(default_factory=list, max_length=50)
    organization_num_employees_ranges: list[str] = Field(default_factory=list, max_length=20)
    q_organization_domains_list: list[str] = Field(default_factory=list, max_length=100)
    q_keywords: Optional[str] = Field(None, max_length=255)
    include_similar_titles: Optional[bool] = None


class ApolloSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filters: ApolloSearchFilters
    page: int = Field(1, ge=1, le=500)
    per_page: int = Field(25, ge=1, le=100)


class ApolloPerson(BaseModel):
    """One search result. `prospect_id` is set when the person is already saved."""

    apollo_id: str
    first_name: Optional[str] = None
    last_name_obfuscated: Optional[str] = None
    title: Optional[str] = None
    organization_name: Optional[str] = None
    has_email: bool = False
    has_direct_phone: bool = False
    prospect_id: Optional[uuid.UUID] = None


class ApolloSearchResult(BaseModel):
    total_entries: int
    page: int
    per_page: int
    # Set when the search was limited to a country: the code, and the locations actually sent to Apollo.
    country: Optional[str] = None
    person_locations: list[str] = Field(default_factory=list)
    results: list[ApolloPerson]


class ApolloPick(BaseModel):
    """A search result the person picked, as the search returned it."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    apollo_id: str = Field(..., min_length=1, max_length=191)
    first_name: Optional[str] = Field(None, max_length=100)
    last_name_obfuscated: Optional[str] = Field(None, max_length=100)
    title: Optional[str] = Field(None, max_length=255)
    organization_name: Optional[str] = Field(None, max_length=255)
    has_email: bool = False
    has_direct_phone: bool = False


class ApolloSaveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The country searched (ISO-2); blank saves them with an unknown country.
    country: Optional[str] = Field(None, max_length=2)
    # Link the people to the company or domain prospect they were found at (people-search). They then
    # take that company's facts (name, place, website, domain, industry, size); a blank country becomes its.
    parent_prospect_id: Optional[uuid.UUID] = None
    people: list[ApolloPick] = Field(..., min_length=1, max_length=100)


class ApolloSaveResult(BaseModel):
    created: list[ProspectResponse]
    # Already saved earlier (the same Apollo person): not saved again.
    existing: list[ProspectResponse]


# ---------------------------------------------------------------- reveals


class RevealResult(BaseModel):
    prospect: ProspectResponse
    # True when the stored contact was returned and nothing was spent or asked of Apollo.
    already_revealed: bool = False
    # Credits settled by this call (a mobile's are settled when its poll finishes).
    credits_spent: int = 0
    # Mobile only: pending (poll again) | revealed | not_found | failed
    phone_status: Optional[str] = None
    retry_after_seconds: Optional[int] = None
    # False when Apollo found the contact but it was not stored (see withheld_reason); the credit is spent.
    contact_stored: bool = True
    # country_rule: the country's rule (after Apollo's answer corrected it) does not allow the channel;
    # do_not_contact: what Apollo returned is on the do-not-contact list.
    withheld_reason: Optional[Literal["country_rule", "do_not_contact"]] = None
    # True when Apollo's answer replaced the prospect's country (prospect.country is the new one).
    country_changed: bool = False


class FindContactResult(BaseModel):
    lead: LeadResponse
    # The lead's fields filled by this call (only blank ones).
    filled: list[str]
    credits_spent: int = 0
    # True when this lead was searched before: nothing was asked or spent.
    already_searched: bool = False
    # Why nothing was written although Apollo answered (the credit is spent): do_not_contact | nothing_found
    # | country_rule (Apollo says the person is in a country whose rule does not allow email).
    not_filled_reason: Optional[Literal["do_not_contact", "nothing_found", "country_rule"]] = None


# ---------------------------------------------------------------- saved searches, rules, do not contact, usage


class SavedSearchCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(..., min_length=1, max_length=255)
    source: ProspectSource = "apollo"
    filters: dict = Field(default_factory=dict)


class SavedSearchUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: Optional[str] = Field(None, min_length=1, max_length=255)
    filters: Optional[dict] = None


class SavedSearchResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    source: str
    filters: dict
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime


class CountryRuleResponse(BaseModel):
    country: str
    rule: CountryRuleName
    origin: Literal["default", "reviewed"]
    note: Optional[str] = None
    reviewed_by: Optional[uuid.UUID] = None
    reviewed_at: Optional[datetime] = None


class CountryRuleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    rule: CountryRuleName
    note: Optional[str] = Field(None, max_length=512)


class CountryRulesResponse(BaseModel):
    # Any country not listed (and an unknown one) is blocked.
    default_rule: CountryRuleName = "blocked"
    rules: list[CountryRuleResponse]


class DoNotContactCreate(BaseModel):
    """At least one of email, phone or domain (not a free mail provider's)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    email: Optional[str] = Field(None, max_length=255)
    phone: Optional[str] = Field(None, max_length=50, description="With its country code; an Indian local number is read as +91")
    domain: Optional[str] = Field(None, max_length=255)
    reason: Optional[str] = Field(None, max_length=512)


class DoNotContactResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: Literal["email", "phone", "domain"]
    value: str
    reason: Optional[str] = None
    created_by: uuid.UUID
    created_at: datetime


class CreditUseResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: str
    reserved: int
    spent: int
    status: str
    prospect_id: Optional[uuid.UUID] = None
    lead_id: Optional[uuid.UUID] = None
    actor_user_id: uuid.UUID
    created_at: datetime


class CreditUseResolution(BaseModel):
    """What really happened to a hold that never finished: Apollo charged for it, or it did not."""

    model_config = ConfigDict(extra="forbid")

    outcome: Literal["charged", "not_charged"]


class AvailabilityResponse(BaseModel):
    # Always true: prospecting is open to every company (kept so an older website keeps working).
    available: bool
    # The caller's company has saved its own Apollo key.
    apollo_configured: bool


class CreditUsageResponse(BaseModel):
    provider: str
    month: str
    limit: int
    spent: int
    # Held by reveals still running or with an unknown result.
    held: int
    remaining: int
    uses: list[CreditUseResponse]
