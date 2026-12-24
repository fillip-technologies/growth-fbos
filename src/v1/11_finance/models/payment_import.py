import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType
from models.finance import utcnow


class PaymentImport(Base):
    """A payment file import job: rows are checked first, then written together in one transaction."""

    __tablename__ = "payment_imports"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # checking | imported | failed
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="checking", index=True)
    total_rows: Mapped[int] = mapped_column(Integer, nullable=False)
    # One-file mode: the projects import (Delivery) of the same file; a project code only that file adds is accepted.
    project_import_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failure: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    started_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class PaymentImportRow(Base):
    """One checked row of a payment file."""

    __tablename__ = "payment_import_rows"
    __table_args__ = (UniqueConstraint("import_id", "row_no", name="uq_payment_import_rows_row"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    import_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("payment_imports.id", ondelete="CASCADE"), nullable=False, index=True
    )
    row_no: Mapped[int] = mapped_column(Integer, nullable=False)
    external_ref: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)
    # "project|date|amount" of a row that can be created: finds the same payment given twice in a file.
    fingerprint: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)
    # What the check understood from the row (project, customer, date, amounts as text, account).
    data: Mapped[dict] = mapped_column(JSON, nullable=False)
    errors: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    warnings: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # create | skip | error
    action: Mapped[str] = mapped_column(String(10), nullable=False)
    # created | skipped, once the job has run
    outcome: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    skip_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    payment_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
