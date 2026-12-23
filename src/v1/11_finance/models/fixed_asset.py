"""The fixed-asset register and the depreciation posted from it (Money plan phase 8, P8-f)."""
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import Date, DateTime, ForeignKey, Index, Integer, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType

MONEY = Numeric(14, 2)


class FixedAsset(Base):
    __tablename__ = "fixed_assets"
    __table_args__ = (Index("ix_fixed_assets_org_status", "organization_id", "status"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    account_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("ledger_accounts.id"), nullable=False)
    cost: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    salvage_value: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    put_to_use_on: Mapped[date] = mapped_column(Date, nullable=False)
    method: Mapped[str] = mapped_column(String(3), nullable=False)  # slm | wdv
    rate_percent: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2), nullable=True)  # a year
    life_months: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # For an asset the books already held: depreciation up to the end of `opening_month`.
    opening_depreciation: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.00"))
    opening_month: Mapped[Optional[str]] = mapped_column(String(7), nullable=True)  # YYYY-MM
    org_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    asset_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)  # the Assets service's record
    bill_line_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, unique=True)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="in_use")  # in_use | disposed
    disposed_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    disposal_proceeds: Mapped[Optional[Decimal]] = mapped_column(MONEY, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))


class DepreciationRun(Base):
    """One asset's depreciation for one month; the unique pair is what stops a month posting twice."""

    __tablename__ = "depreciation_runs"
    __table_args__ = (UniqueConstraint("asset_id", "month", name="uq_depreciation_runs_asset_month"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    asset_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("fixed_assets.id", ondelete="CASCADE"), nullable=False)
    month: Mapped[str] = mapped_column(String(7), nullable=False)
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
