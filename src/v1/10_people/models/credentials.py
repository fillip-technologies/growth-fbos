"""Education entries, certificates, additional documents, and their uploaded files."""

from datetime import date, datetime
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType

EDUCATION_LEVELS = (
    "class_10",
    "class_12",
    "iti",
    "diploma",
    "graduation",
    "post_graduation",
    "phd",
    "other",
)
MARKS_TYPES = ("percent", "cgpa")
EXTRA_DOCUMENT_TYPES = ("medical", "previous_job", "family", "other")
CREDENTIAL_STATUSES = ("to_verify", "verified", "rejected")
ENTRY_KINDS = ("education", "certificate", "document")
EDUCATION_FILE_LABELS = ("marksheet", "degree", "provisional", "transfer_certificate", "other")
OTHER_FILE_LABELS = ("file",)


class WorkerEducation(Base):
    """One education qualification on an employee's record; soft-deleted via removed_at."""

    __tablename__ = "worker_education"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    worker_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("workers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    level: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    institution: Mapped[str] = mapped_column(String(255), nullable=False)
    board: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    stream: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    degree: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    specialisation: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    start_year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    end_year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    still_studying: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    marks_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    marks_value: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    marks_out_of: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2), nullable=True)
    roll_number: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    status: Mapped[str] = mapped_column(String(20), nullable=False, default="to_verify", index=True)
    rejection_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    checked_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set by a verification, cleared by a rejection, kept through later changes: the employee may not remove it.
    was_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    removed_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    removed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)


class WorkerCertificate(Base):
    """One external certificate on an employee's record; soft-deleted via removed_at."""

    __tablename__ = "worker_certificates"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    worker_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("workers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    issued_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    certificate_number: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    issued_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    expires_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    link: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    status: Mapped[str] = mapped_column(String(20), nullable=False, default="to_verify", index=True)
    rejection_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    checked_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set by a verification, cleared by a rejection, kept through later changes: the employee may not remove it.
    was_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    removed_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    removed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)


class WorkerExtraDocument(Base):
    """One additional employee document outside the fixed onboarding checklist."""

    __tablename__ = "worker_extra_documents"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    worker_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("workers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    document_type: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    issued_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    expires_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    hr_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")

    status: Mapped[str] = mapped_column(String(20), nullable=False, default="to_verify", index=True)
    rejection_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    checked_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set by a verification, cleared by a rejection, kept through later changes: the employee may not remove it.
    was_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    removed_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    removed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)


class WorkerCredentialFile(Base):
    """One file attached to an education, certificate, or extra document entry; never hard-deleted."""

    __tablename__ = "worker_credential_files"
    __table_args__ = (
        Index("ix_worker_credential_files_entry", "organization_id", "entry_kind", "entry_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    worker_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("workers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    entry_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    entry_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    label: Mapped[str] = mapped_column(String(40), nullable=False)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    was_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    uploaded_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    removed_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    removed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
