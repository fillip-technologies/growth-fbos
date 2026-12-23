import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class WorkUnitTeamCost(Base):
    """
    What a person's time on a project cost (data import plan, C1). Only the inputs are kept: the cost is worked
    out from the person's salary records when it is read, unless `amount` is given, which is used as it is.

    Deliberately not a project member: it gives the person no access to the project, never shows in the Team tab,
    needs no login, and saving the project's team never touches it.
    """

    __tablename__ = "work_unit_team_costs"
    __table_args__ = (
        UniqueConstraint("work_unit_id", "worker_id", "valid_from", name="uq_work_unit_team_costs_period"),
        CheckConstraint("share_pct > 0 AND share_pct <= 100", name="ck_work_unit_team_costs_share"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    work_unit_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("work_units.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # The employee record in People (no foreign key across services).
    worker_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    valid_from: Mapped[date] = mapped_column(Date, nullable=False)
    # Blank: still on the project.
    valid_to: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    share_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    # Pay: a cost given instead of the calculation. Never shown in import rows, errors or logs.
    amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2), nullable=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
