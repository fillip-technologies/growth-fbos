import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class LeadImport(Base):
    """
    One CSV file of leads from an earlier system, imported in two stages. First every row is
    checked and kept here (`checking`); nothing is written to leads. Once every row is checked
    and none has an error (or rows with errors are to be skipped), all rows are written in one
    transaction (`imported`). If that fails, nothing is written (`failed`, with the reason).
    """

    __tablename__ = "lead_imports"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # checking | imported | failed
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="checking", index=True)
    # Rows the file has, as the person starting the import said; the import waits for all of them.
    total_rows: Mapped[int] = mapped_column(Integer, nullable=False)
    # A lead already imported (same external ref) is updated (contact details, follow-up date,
    # imported details), never its status or owner; otherwise it is skipped.
    update_existing: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Why the import failed, when it did.
    failure: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    started_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class LeadImportRow(Base):
    """
    One checked row of an import: its values as they will be written (`data`), what stops it
    (`errors`) and what is worth knowing (`warnings`), and once imported what became of it.
    Checking the same row again replaces it.
    """

    __tablename__ = "lead_import_rows"
    __table_args__ = (UniqueConstraint("import_id", "row_no", name="uq_lead_import_rows_row"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    import_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("lead_imports.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # The row's number in the file, the header being row 1: what the person sees in a spreadsheet.
    row_no: Mapped[int] = mapped_column(Integer, nullable=False)
    external_ref: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)
    data: Mapped[dict] = mapped_column(JSON, nullable=False)
    # [{"column": "contact_email", "message": "..."}]
    errors: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    warnings: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # What the import will do with it: create | update | skip.
    action: Mapped[str] = mapped_column(String(10), nullable=False)
    # Once imported: created | updated | skipped, and the lead it made or changed.
    outcome: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    lead_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
