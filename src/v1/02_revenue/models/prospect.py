import uuid
from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import Boolean, Date, DateTime, Index, Integer, JSON, Numeric, String, Text, UniqueConstraint, false, func
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Prospect(Base):
    """
    A business or person found outside FBOS (Apollo, a company registry, a new domain) that the
    team may approach. It becomes a lead only when someone adds it (`lead_id`). Unique per
    organization, source and the source's own id. No foreign keys to other services.
    """

    __tablename__ = "prospects"
    __table_args__ = (
        UniqueConstraint("organization_id", "source", "source_ref", name="uq_prospects_org_source_ref"),
        Index("ix_prospects_org_status", "organization_id", "status"),
        Index("ix_prospects_org_country", "organization_id", "country"),
        Index("ix_prospects_org_name_key", "organization_id", "name_key"),
        Index("ix_prospects_org_domain", "organization_id", "domain"),
        Index("ix_prospects_org_registry", "organization_id", "registry_number"),
        Index("ix_prospects_org_owner", "organization_id", "owner_user_id"),
        # The same company from two sources (OpenCorporates and Companies House) is one prospect. The
        # jurisdiction is part of the key because US registry numbers are only unique within a state.
        Index(
            "uq_prospects_org_registry", "organization_id", "country", "jurisdiction", "registry_number", unique=True
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    # company | person | domain
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    # apollo | opencorporates | companies_house | colorado | domain_feed | manual
    source: Mapped[str] = mapped_column(String(30), nullable=False)
    # The source's own id (Apollo person id, registry number...). 191 characters keeps the unique
    # index within MariaDB's key length on utf8mb4.
    source_ref: Mapped[str] = mapped_column(String(191), nullable=False)
    company_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # The company name as `services/client_matches.name_key` reads it, for matching.
    name_key: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    registry_number: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    jurisdiction: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    # ISO-2; None means unknown (treated as blocked).
    country: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    region: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    city: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    address: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    postal_code: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    time_zone: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    language: Mapped[Optional[str]] = mapped_column(String(35), nullable=True)
    website: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    domain: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    industry: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    employee_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    incorporated_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True, index=True)
    contact_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    contact_title: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    contact_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # E.164 (+ and digits only).
    contact_phone: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # new | shortlisted | rejected | added_as_lead
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="new")
    owner_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    # The company a person was found at (people-search from a company prospect); no foreign key either.
    parent_prospect_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    # The lead made from it (no foreign key: services/lead_deletion.py clears it).
    lead_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    reject_reason: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    # Contact reveals (Apollo credits): when the email was revealed (even if none was found), and
    # the mobile's state: None | pending | revealed | not_found | failed.
    email_revealed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    phone_status: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    phone_request_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # A few source details worth keeping (not the source's whole record).
    details: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, server_default=func.now(), onupdate=_utcnow, nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class ProspectSearch(Base):
    """A saved search (a source and its filters) a person wants to run again."""

    __tablename__ = "prospect_searches"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    source: Mapped[str] = mapped_column(String(30), nullable=False)
    filters: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, server_default=func.now(), onupdate=_utcnow, nullable=False
    )


class ProspectCountryRule(Base):
    """A reviewed rule for one country: email_allowed | call_only | blocked. No row: the built-in default."""

    __tablename__ = "prospect_country_rules"
    __table_args__ = (UniqueConstraint("organization_id", "country", name="uq_prospect_country_rules_org_country"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    country: Mapped[str] = mapped_column(String(2), nullable=False)
    rule: Mapped[str] = mapped_column(String(20), nullable=False)
    note: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    reviewed_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)


class ProspectDoNotContact(Base):
    """Someone who must not be contacted from any source: a normalized email, phone (E.164) or domain."""

    __tablename__ = "prospect_do_not_contact"
    __table_args__ = (UniqueConstraint("organization_id", "kind", "value", name="uq_prospect_dnc_org_kind_value"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    # email | phone | domain
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    value: Mapped[str] = mapped_column(String(255), nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, server_default=func.now(), nullable=False)


class ProspectCreditUse(Base):
    """
    Provider credits held or used by one reveal. `reserved` is the worst case held before the call,
    `spent` the actual amount once known. reserved rows count their reserved amount against the
    month; settled rows their spent amount; released rows nothing.
    """

    __tablename__ = "prospect_credit_uses"
    __table_args__ = (Index("ix_prospect_credit_uses_org_month", "organization_id", "provider", "month"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    # YYYY-MM by the Asia/Kolkata date.
    month: Mapped[str] = mapped_column(String(7), nullable=False)
    # email | mobile
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    reserved: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    spent: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    prospect_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    lead_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    actor_user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    # reserved | settled | released
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="reserved")
    provider_request_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, server_default=func.now(), onupdate=_utcnow, nullable=False
    )


class ProspectSourceSetting(Base):
    """
    What one source may do for this organization: whether its daily run is on, which countries, and the
    filters and limit of a run. No row: everything off. `monthly_cost` is typed by a manager (the
    results page shows it beside what the source found); it is not read from any bill.
    """

    __tablename__ = "prospect_source_settings"
    __table_args__ = (UniqueConstraint("organization_id", "source", name="uq_prospect_source_settings_org_source"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    # opencorporates | companies_house | colorado | domain_feed | apollo (cost only)
    source: Mapped[str] = mapped_column(String(30), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    countries: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    regions: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    industry_keywords: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    industry_codes: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # domain_feed only: the endings to watch, like in, co.in, co.uk.
    tlds: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    max_new_per_run: Mapped[int] = mapped_column(Integer, nullable=False, default=200, server_default="200")
    monthly_cost: Mapped[Optional[float]] = mapped_column(Numeric(12, 2), nullable=True)
    cost_currency: Mapped[Optional[str]] = mapped_column(String(3), nullable=True)
    updated_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, server_default=func.now(), onupdate=_utcnow, nullable=False
    )


class ProspectProviderKey(Base):
    """
    One company's own key for a provider (apollo | opencorporates | companies_house), encrypted, with its
    monthly limit. The encrypted text also holds the organization and provider (services/crypto.py), so a
    row copied to another company is not usable. `key_encrypted` null: no key saved (the limit may be).
    """

    __tablename__ = "prospect_provider_keys"
    __table_args__ = (UniqueConstraint("organization_id", "provider", name="uq_prospect_provider_keys_org_provider"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(30), nullable=False)
    key_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # The key's last four characters, to recognise it by; never more.
    last4: Mapped[Optional[str]] = mapped_column(String(4), nullable=True)
    # Credits (apollo) or calls (opencorporates) a month; null: the server's default; 0: none allowed.
    monthly_limit: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    updated_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, server_default=func.now(), onupdate=_utcnow, nullable=False
    )

    def __repr__(self) -> str:  # never the key
        return f"ProspectProviderKey(provider={self.provider!r}, saved={self.key_encrypted is not None})"


class ProspectRun(Base):
    """
    One run of one source for one country: the window of incorporation dates it asked for and what it
    found. It is claimed through the database: `uq_prospect_runs_day` allows one scheduled run
    (sequence 0) per source, country and India date, and `running_flag` (1 while running, then NULL)
    allows one running run per source and country, so two server processes never do the same run. The
    domain feed has no runs; its checks add to one tally row a day and country (country `ZZ` = unknown).
    """

    __tablename__ = "prospect_runs"
    __table_args__ = (
        UniqueConstraint("organization_id", "source", "country", "run_date", "sequence", name="uq_prospect_runs_day"),
        UniqueConstraint("organization_id", "source", "country", "running_flag", name="uq_prospect_runs_running"),
        Index("ix_prospect_runs_org_started", "organization_id", "started_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(30), nullable=False)
    country: Mapped[str] = mapped_column(String(2), nullable=False)
    # The India date the run was claimed for; `sequence` 0 is the scheduled run, 1, 2... are started by hand.
    run_date: Mapped[date] = mapped_column(Date, nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    running_flag: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # running | done | failed | skipped
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="running")
    reason: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    trigger: Mapped[str] = mapped_column(String(10), nullable=False, default="schedule")
    started_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    # Incorporation dates asked for. chain_to is the newest date the chain of runs this one belongs to
    # set out to cover; resume_from..resume_to is the part an early stop left unfetched (both None when
    # the whole window was fetched). The next run continues there, so nothing is skipped.
    window_from: Mapped[date] = mapped_column(Date, nullable=False)
    window_to: Mapped[date] = mapped_column(Date, nullable=False)
    chain_to: Mapped[date] = mapped_column(Date, nullable=False)
    resume_from: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    resume_to: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    calls_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Records the source returned that passed the cheap checks (dated, not dissolved, not in the future)
    # and the organization's filters, then: made into new prospects, or already known.
    found: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    already_known: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    filtered_out: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Raised each time a dead process's run is taken over; every write of a run names the one it holds.
    takeovers: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    started_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class ProspectDomainCandidate(Base):
    """
    A newly registered domain waiting for its website to be read (not a prospect: most are not
    businesses). It becomes a prospect only if the site is a real business with an email or phone.
    """

    __tablename__ = "prospect_domain_candidates"
    __table_args__ = (
        UniqueConstraint("organization_id", "domain", name="uq_prospect_domain_candidates_org_domain"),
        Index("ix_prospect_domain_candidates_due", "organization_id", "status", "check_after"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    domain: Mapped[str] = mapped_column(String(255), nullable=False)
    tld: Mapped[str] = mapped_column(String(50), nullable=False)
    detected_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    check_after: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # waiting | checked | dropped
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="waiting")
    reason: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # When a process took it to read; another may take it again after the stale time.
    claimed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    prospect_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, server_default=func.now(), onupdate=_utcnow, nullable=False
    )
