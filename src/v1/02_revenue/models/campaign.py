import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class AdCampaign(Base):
    """Digital marketing / ad campaign (company's own lead gen or managed for a customer)."""

    __tablename__ = "ad_campaigns"
    __table_args__ = (
        UniqueConstraint("organization_id", "campaign_no", name="uq_ad_campaigns_org_no"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    campaign_no: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # google | meta | linkedin | youtube | other
    platform: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    # leads | traffic | sales | awareness | engagement | app_promotion (Meta's six objectives)
    objective: Mapped[str] = mapped_column(String(30), nullable=False, default="leads")
    # company | customer
    for_whom: Mapped[str] = mapped_column(String(20), nullable=False, default="company")
    client_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("clients.id", ondelete="SET NULL"), nullable=True, index=True
    )
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    # Points at Money's subscription id after client_services moved (Money plan step 5.11).
    client_service_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    # client (customer pays the platform on their own account) | agency (we pay; may be billed back).
    # Our own campaigns (for_whom = company) are always agency.
    spend_paid_by: Mapped[str] = mapped_column(String(20), nullable=False, default="client", server_default="client")
    ad_account_id: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    # daily | monthly | total
    budget_type: Mapped[str] = mapped_column(String(20), nullable=False, default="monthly")
    budget_amount: Mapped[Decimal] = mapped_column(Numeric(15, 2), nullable=False, default=Decimal("0"))
    approved_budget_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2), nullable=True)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="INR")
    start_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    end_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # draft | pending_approval | live | paused | ended
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="draft", index=True)
    owner_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    team_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    landing_page_url: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True)
    utm_campaign: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)
    checklist: Mapped[Optional[list[str]]] = mapped_column(JSON, nullable=True)
    recurring_rule_ids: Mapped[Optional[list[str]]] = mapped_column(JSON, nullable=True)
    approval_request_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    pending_budget_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class AdCampaignDaily(Base):
    """One day's metrics for a campaign, entered manually or imported from Google/Meta CSV exports."""

    __tablename__ = "ad_campaign_daily"
    __table_args__ = (
        UniqueConstraint("organization_id", "campaign_id", "metric_date", name="uq_ad_campaign_daily_org_camp_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("ad_campaigns.id", ondelete="CASCADE"), nullable=False, index=True
    )
    metric_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    spend: Mapped[Decimal] = mapped_column(Numeric(15, 2), nullable=False, default=Decimal("0"))
    impressions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    clicks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    leads_reported: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    conversions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # manual | csv_import
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="manual")
    created_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class AdCampaignImport(Base):
    """Two-step check-first CSV import run for daily ad campaign results (AD-4)."""

    __tablename__ = "ad_campaign_imports"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    campaign_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("ad_campaigns.id", ondelete="SET NULL"), nullable=True, index=True
    )
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # google_ads | meta | auto
    platform_hint: Mapped[str] = mapped_column(String(20), nullable=False, default="auto")
    # checking | imported | failed
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="checking", index=True)
    total_rows: Mapped[int] = mapped_column(Integer, nullable=False)
    overwrite_existing: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failure: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    started_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class AdCampaignImportRow(Base):
    """One checked row of an ad campaign daily CSV import."""

    __tablename__ = "ad_campaign_import_rows"
    __table_args__ = (UniqueConstraint("import_id", "row_no", name="uq_ad_campaign_import_rows_row"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    import_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("ad_campaign_imports.id", ondelete="CASCADE"), nullable=False, index=True
    )
    row_no: Mapped[int] = mapped_column(Integer, nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    errors: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    warnings: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    # create | update | error
    action: Mapped[str] = mapped_column(String(10), nullable=False)
    # created | updated | skipped | None
    outcome: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    daily_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
