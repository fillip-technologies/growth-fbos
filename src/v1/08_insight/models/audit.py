import uuid
from datetime import date, datetime
from typing import Optional

from sqlalchemy import BigInteger, Boolean, Date, DateTime, ForeignKey, func, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from database.types import UUIDType


class AuditEvent(Base):
    """
    Append-only immutable audit trail record capturing security-critical actions and data modifications.
    """

    __tablename__ = "audit_events"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    category: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    source_service: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    actor_type: Mapped[str] = mapped_column(String(50), nullable=False, default="user")
    actor_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    subject_type: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    subject_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(50), nullable=False)
    changes: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    context: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    severity: Mapped[str] = mapped_column(String(50), nullable=False, default="info")
    row_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)


class AuditAnchor(Base):
    """
    Cryptographic integrity anchor representing a Merkle tree root over batched audit logs for tamper evidence.
    """

    __tablename__ = "audit_anchors"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    anchor_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    event_count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    merkle_root: Mapped[str] = mapped_column(String(64), nullable=False)
    archive_object_key: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    anchored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class GovernancePolicy(Base):
    """
    Organizational policy, standard, or guideline with versioning, review schedule, and document link.
    """

    __tablename__ = "governance_policies"
    __table_args__ = (UniqueConstraint("organization_id", "code", name="uq_governance_policies_org_code"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="policy", index=True)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    document_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, nullable=True, index=True
    )
    effective_from: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    review_by: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    owner_unit_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    audience_unit_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    acknowledgement_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="draft", index=True)


class PolicyAcknowledgement(Base):
    """
    Employee or stakeholder sign-off and acknowledgement for a specific governance policy revision.
    """

    __tablename__ = "policy_acknowledgements"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    policy_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("governance_policies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    acknowledged_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ComplianceRequirement(Base):
    """
    Regulatory or certification control requirement (SOC2, ISO 27001, GDPR, HIPAA, etc.).
    """

    __tablename__ = "compliance_requirements"
    __table_args__ = (UniqueConstraint("organization_id", "code", name="uq_compliance_requirements_org_code"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    framework: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    requirement: Mapped[str] = mapped_column(Text, nullable=False)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    frequency: Mapped[str] = mapped_column(String(50), nullable=False, default="annual")
    next_due: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="active", index=True)


class ComplianceEvidence(Base):
    """
    Fulfillment artifact or document proof satisfying a periodic compliance requirement review.
    """

    __tablename__ = "compliance_evidence"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    requirement_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("compliance_requirements.id", ondelete="CASCADE"), nullable=False, index=True
    )
    period: Mapped[str] = mapped_column(String(50), nullable=False)
    document_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="pending", index=True)
    reviewed_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class GovernancePolicyVersion(Base):
    """Revision history for a Policy or SOP stored beside GovernancePolicy (M5)."""

    __tablename__ = "governance_policy_versions"
    __table_args__ = (UniqueConstraint("policy_id", "version_no", name="uq_policy_versions_num"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    policy_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("governance_policies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="policy")  # policy | sop
    category: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    content: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    steps: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    document_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True, index=True)
    effective_from: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    review_by: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # draft | published | superseded
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="draft", index=True)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    published_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class PolicyLink(Base):
    """Link from a Policy or SOP to the task type or workflow definition it governs."""

    __tablename__ = "policy_links"
    __table_args__ = (UniqueConstraint("policy_id", "target_type", "target_id", name="uq_policy_links_target"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    policy_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("governance_policies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    target_type: Mapped[str] = mapped_column(String(50), nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    label: Mapped[str] = mapped_column(String(255), nullable=False)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class EnterpriseRisk(Base):
    """Company risk register item scored on 1-5 likelihood x impact (M9)."""

    __tablename__ = "enterprise_risks"
    __table_args__ = (UniqueConstraint("organization_id", "risk_key", name="uq_enterprise_risks_org_key"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    risk_key: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    category: Mapped[str] = mapped_column(String(50), nullable=False, default="operational")
    likelihood: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    impact: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    inherent_score: Mapped[int] = mapped_column(Integer, nullable=False, default=9)
    residual_likelihood: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    residual_impact: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    mitigation_plan: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    review_by: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # open | mitigating | accepted | closed
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="open", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class InternalAudit(Base):
    """Scheduled or active internal audit engagement (M9)."""

    __tablename__ = "internal_audits"
    __table_args__ = (UniqueConstraint("organization_id", "audit_no", name="uq_internal_audits_org_no"),)

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    audit_no: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    framework: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    scope: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    lead_auditor_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False)
    scheduled_start: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    scheduled_end: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # planned | in_progress | completed | cancelled
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="planned", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class AuditObservation(Base):
    """Finding/observation recorded during an internal audit with remediation lifecycle (M9)."""

    __tablename__ = "audit_observations"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    audit_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("internal_audits.id", ondelete="CASCADE"), nullable=False, index=True
    )
    requirement_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType, ForeignKey("compliance_requirements.id", ondelete="SET NULL"), nullable=True, index=True
    )
    obs_key: Mapped[str] = mapped_column(String(50), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    finding: Mapped[str] = mapped_column(Text, nullable=False)
    recommendation: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    severity: Mapped[str] = mapped_column(String(20), nullable=False, default="medium")
    owner_user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, nullable=False, index=True)
    due_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    remediation_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # open | remediated | verified | closed
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="open", index=True)
    verified_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUIDType, nullable=True)
    verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
