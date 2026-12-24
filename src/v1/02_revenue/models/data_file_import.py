import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class DataFileImport(Base):
    """
    One uploaded file that holds several kinds of data (customers, projects, payments, team cost, other costs).
    It only remembers which import of each owning service each part of the file went to: no rows, no amounts.
    What state it is in is worked out from those imports whenever it is read (`status` here is the last answer).
    """

    __tablename__ = "data_file_imports"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    total_rows: Mapped[int] = mapped_column(Integer, nullable=False)
    # Last status worked out from the parts: checking | ready | importing | partly imported | imported | failed.
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="checking")
    # Set when the browser says it is running the parts; only counts for a short while (see services/data_file_import.py).
    importing_since: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    started_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class DataFileImportPart(Base):
    """One part of the file: the import (in the service that owns that kind of data) that holds its rows."""

    __tablename__ = "data_file_import_parts"
    __table_args__ = (UniqueConstraint("file_import_id", "kind", name="uq_data_file_import_parts_kind"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    file_import_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("data_file_imports.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # customers | projects | payments | team | costs
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    import_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    attached_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)
