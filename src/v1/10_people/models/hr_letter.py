"""HR letters: a company's templates, the letters themselves, and how each was acknowledged."""

import uuid
from datetime import date, datetime
from typing import Optional

from sqlalchemy import JSON, Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


class LetterTemplate(Base):
    """A company's own wording of one letter type; without a row the built-in wording is used."""

    __tablename__ = "letter_templates"
    __table_args__ = (UniqueConstraint("organization_id", "letter_type", name="uq_letter_templates_org_type"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    letter_type: Mapped[str] = mapped_column(String(30), nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class HrLetter(Base):
    """
    One letter to one employee. A draft's text can change; once issued the text, the number and the
    stored PDF never do. A correction is a new letter that replaces it.
    """

    __tablename__ = "hr_letters"
    __table_args__ = (
        UniqueConstraint("organization_id", "number", name="uq_hr_letters_org_number"),
        # At most one live letter per source (a salary revision, or the letter it replaces). Emptied when
        # the letter is cancelled or replaced, so another can take its place.
        UniqueConstraint("organization_id", "live_key", name="uq_hr_letters_org_live_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    worker_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("workers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    letter_type: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    # draft -> issued -> acknowledged / refused; cancelled (from draft), replaced (after issue);
    # filed: an old letter kept as a scan, written before FBOS.
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="draft", index=True)
    number: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    fields: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)  # the values the text was filled with
    template_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 0: the built-in wording
    letter_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)  # the date printed on it

    source_type: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)  # compensation_revision
    source_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    live_key: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    replaces_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)

    document_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)  # in 05_documents
    file_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    issued_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    issued_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class LetterAcknowledgement(Base):
    """The employee received a letter: in the app, on paper, or HR noted that they refused to sign."""

    __tablename__ = "letter_acknowledgements"
    __table_args__ = (UniqueConstraint("letter_id", "method", name="uq_letter_acknowledgements_letter_method"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    letter_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("hr_letters.id", ondelete="CASCADE"), nullable=False, index=True
    )
    method: Mapped[str] = mapped_column(String(20), nullable=False)  # in_app, paper, refused
    recorded_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)  # the employee, or HR
    file_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)  # the exact file it was about
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    witness_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    scan_document_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    acknowledged_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
