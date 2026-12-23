"""One month's GST set-off for one GSTIN: what was owed, which credit paid it and what carried forward."""
from datetime import datetime, timezone
from decimal import Decimal
import uuid

from sqlalchemy import JSON, DateTime, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


class GstSetoff(Base):
    __tablename__ = "gst_setoffs"
    __table_args__ = (UniqueConstraint("organization_id", "gstin", "period", name="uq_gst_setoffs_org_gstin_period"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    gstin: Mapped[str] = mapped_column(String(20), nullable=False)
    period: Mapped[str] = mapped_column(String(7), nullable=False)  # YYYY-MM
    # The figures as computed: liability, reverse_charge, opening_credit, used, cash, carried_forward
    detail: Mapped[dict] = mapped_column(JSON, nullable=False)
    cash_payable: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
