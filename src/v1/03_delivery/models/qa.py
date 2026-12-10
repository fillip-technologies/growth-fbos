import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


def _utcnow() -> datetime:
    # Set in Python too: MySQL (local dev) has no INSERT..RETURNING, so a server-only default
    # would be lazily loaded after the insert and fail under asyncio (MissingGreenlet).
    return datetime.now(timezone.utc)


class QaTestCase(Base):
    """QA test case linked optionally to a project and software requirement (M8)."""

    __tablename__ = "qa_test_cases"
    __table_args__ = (UniqueConstraint("organization_id", "case_key", name="uq_qa_test_cases_org_key"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    work_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("work_units.id", ondelete="SET NULL"), nullable=True, index=True
    )
    requirement_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("dev_requirements.id", ondelete="SET NULL"), nullable=True, index=True
    )
    case_key: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    preconditions: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    steps: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    expected_result: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    priority: Mapped[str] = mapped_column(String(20), nullable=False, default="medium")
    case_type: Mapped[str] = mapped_column(String(30), nullable=False, default="functional")
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="active", index=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False)


class QaTestRun(Base):
    """Execution cycle of test cases against an environment or release (M8)."""

    __tablename__ = "qa_test_runs"
    __table_args__ = (UniqueConstraint("organization_id", "run_no", name="uq_qa_test_runs_org_no"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    work_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("work_units.id", ondelete="SET NULL"), nullable=True, index=True
    )
    release_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("dev_releases.id", ondelete="SET NULL"), nullable=True, index=True
    )
    run_no: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    environment: Mapped[str] = mapped_column(String(30), nullable=False, default="staging")
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="planned", index=True)
    executed_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False)


class QaTestRunResult(Base):
    """Individual test case result within a test run (M8)."""

    __tablename__ = "qa_test_run_results"
    __table_args__ = (UniqueConstraint("test_run_id", "test_case_id", name="uq_qa_run_case"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    test_run_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("qa_test_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    test_case_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("qa_test_cases.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # pending | passed | failed | blocked | skipped
    outcome: Mapped[str] = mapped_column(String(30), nullable=False, default="pending")
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    executed_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    executed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class QaDefect(Base):
    """Software defect/bug found during QA testing or customer usage (M8)."""

    __tablename__ = "qa_defects"
    __table_args__ = (UniqueConstraint("organization_id", "defect_key", name="uq_qa_defects_org_key"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    work_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("work_units.id", ondelete="SET NULL"), nullable=True, index=True
    )
    test_run_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("qa_test_runs.id", ondelete="SET NULL"), nullable=True, index=True
    )
    test_case_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("qa_test_cases.id", ondelete="SET NULL"), nullable=True, index=True
    )
    release_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("dev_releases.id", ondelete="SET NULL"), nullable=True, index=True
    )
    defect_key: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # blocker | critical | major | minor | trivial
    severity: Mapped[str] = mapped_column(String(20), nullable=False, default="major", index=True)
    # open | triaged | fixing | ready_for_qa | verified | closed | wont_fix
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="open", index=True)
    assignee_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    reported_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    resolution_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False)


class QaReleaseSignoff(Base):
    """Formal QA release readiness sign-off decision capturing run counts & blocker gate (M8)."""

    __tablename__ = "qa_release_signoffs"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    release_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("dev_releases.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # approved | rejected | conditional
    decision: Mapped[str] = mapped_column(String(30), nullable=False)
    passed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    open_blocker_defects: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    signed_off_by: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    signed_off_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False)
