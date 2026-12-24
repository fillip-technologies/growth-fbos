import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class ProjectImport(Base):
    """CSV import job for projects and milestones (checked first, written in one transaction, I1/I5)."""

    __tablename__ = "project_imports"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    # projects | milestones
    kind: Mapped[str] = mapped_column(String(30), nullable=False, default="projects", index=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="checking", index=True)
    total_rows: Mapped[int] = mapped_column(Integer, nullable=False)
    update_existing: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # One-file mode (all three are off for an ordinary import). A projects import may take its customers from a customer
    # import of the same file, and may skip a project that is already there exactly as the file says; a team import may
    # take its projects from a projects import of the same file.
    customer_import_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    project_import_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    skip_existing: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failure: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    started_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class ProjectImportRow(Base):
    """One checked row of a project or milestone CSV import."""

    __tablename__ = "project_import_rows"
    __table_args__ = (UniqueConstraint("import_id", "row_no", name="uq_project_import_rows_row"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    import_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("project_imports.id", ondelete="CASCADE"), nullable=False, index=True
    )
    row_no: Mapped[int] = mapped_column(Integer, nullable=False)
    external_ref: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)
    data: Mapped[dict] = mapped_column(JSON, nullable=False)
    errors: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    warnings: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    action: Mapped[str] = mapped_column(String(10), nullable=False)
    outcome: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    work_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    milestone_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
