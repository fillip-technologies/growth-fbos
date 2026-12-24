"""Employee background verification consents and checks."""

from datetime import datetime
from typing import Any, Optional
import uuid

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType

CHECK_TYPES = ("identity", "address", "education", "employment", "reference")
CHECK_STATUSES = ("open", "verified", "mismatch", "could_not_verify", "not_needed")
FINISHED_STATUSES = ("verified", "mismatch", "could_not_verify", "not_needed")
CONSENT_METHODS = ("in_app", "paper")


class VerificationConsent(Base):
    """One recorded consent grant (in-app or paper). Re-consenting after withdrawal adds a new row."""

    __tablename__ = "verification_consents"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    worker_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("workers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    wording_version: Mapped[str] = mapped_column(String(40), nullable=False)
    method: Mapped[str] = mapped_column(String(20), nullable=False)
    given_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    recorded_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    scan_document_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    scan_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    scan_file_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    scan_mime_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    withdrawn_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    withdrawn_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class VerificationCheck(Base):
    """One background verification check result. For education, item_key holds the WorkerEducation id."""

    __tablename__ = "verification_checks"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "worker_id",
            "check_type",
            "item_key",
            name="uq_verification_checks_org_worker_type_item",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    worker_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("workers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    check_type: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    item_key: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    item_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="open", server_default="open", index=True)
    details: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    result_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    proof_document_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    proof_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    proof_file_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    proof_mime_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    checked_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    provider: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
