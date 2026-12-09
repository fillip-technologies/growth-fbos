"""Risk, compliance & internal audit service (M9)."""

from datetime import datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import ComplianceNotFoundError, DuplicateComplianceCodeError
from models.audit import AuditObservation, ComplianceEvidence, ComplianceRequirement, EnterpriseRisk, InternalAudit
from schemas.common import PageMeta, PageResponse
from schemas.compliance import (
    AuditObservationCreate,
    AuditObservationResponse,
    AuditObservationUpdate,
    ComplianceEvidenceCreate,
    ComplianceEvidenceResponse,
    ComplianceEvidenceReview,
    ComplianceRequirementCreate,
    ComplianceRequirementResponse,
    ComplianceRequirementUpdate,
    InternalAuditCreate,
    InternalAuditResponse,
    InternalAuditUpdate,
    RiskCreate,
    RiskResponse,
    RiskSummaryResponse,
    RiskUpdate,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _next_key(session: AsyncSession, model, col, org_id: uuid.UUID, prefix: str) -> str:
    existing = set(
        (await session.execute(select(col).where(model.organization_id == org_id, col.like(f"{prefix}%")))).scalars()
    )
    seq = len(existing) + 1
    while f"{prefix}{seq:04d}" in existing:
        seq += 1
    return f"{prefix}{seq:04d}"


# --- Compliance Requirements & Evidence ---------------------------------------


async def _req_response(session: AsyncSession, req: ComplianceRequirement) -> ComplianceRequirementResponse:
    rows = (
        await session.execute(select(ComplianceEvidence.status).where(ComplianceEvidence.requirement_id == req.id))
    ).scalars().all()
    return ComplianceRequirementResponse(
        id=req.id,
        organization_id=req.organization_id,
        code=req.code,
        framework=req.framework,
        requirement=req.requirement,
        owner_user_id=req.owner_user_id,
        frequency=req.frequency,
        next_due=req.next_due,
        status=req.status,
        evidence_count=len(rows),
        approved_count=sum(1 for s in rows if s == "approved"),
    )


async def list_requirements(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    framework: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 25,
    offset: int = 0,
) -> PageResponse[ComplianceRequirementResponse]:
    q = select(ComplianceRequirement).where(ComplianceRequirement.organization_id == org_id)
    if framework is not None:
        q = q.where(ComplianceRequirement.framework == framework)
    if status is not None:
        q = q.where(ComplianceRequirement.status == status)
    rows = list((await session.execute(q.order_by(ComplianceRequirement.code.asc()).offset(offset).limit(limit + 1))).scalars().all())
    return PageResponse(
        data=[await _req_response(session, r) for r in rows[:limit]],
        page=PageMeta(has_more=len(rows) > limit, limit=limit),
    )


async def create_requirement(
    session: AsyncSession, org_id: uuid.UUID, actor_user_id: uuid.UUID, data: ComplianceRequirementCreate
) -> ComplianceRequirementResponse:
    code = data.code.strip().upper()
    dup = (
        await session.execute(
            select(ComplianceRequirement.id).where(
                ComplianceRequirement.organization_id == org_id, ComplianceRequirement.code == code
            )
        )
    ).scalar_one_or_none()
    if dup is not None:
        raise DuplicateComplianceCodeError(code)
    req = ComplianceRequirement(
        id=uuid.uuid4(),
        organization_id=org_id,
        code=code,
        framework=data.framework.strip(),
        requirement=data.requirement.strip(),
        owner_user_id=data.owner_user_id or actor_user_id,
        frequency=data.frequency.strip(),
        next_due=data.next_due,
        status="active",
    )
    session.add(req)
    await session.flush()
    return await _req_response(session, req)


async def update_requirement(
    session: AsyncSession, org_id: uuid.UUID, req_id: uuid.UUID, data: ComplianceRequirementUpdate
) -> ComplianceRequirementResponse:
    req = (
        await session.execute(
            select(ComplianceRequirement).where(
                ComplianceRequirement.id == req_id, ComplianceRequirement.organization_id == org_id
            )
        )
    ).scalar_one_or_none()
    if req is None:
        raise ComplianceNotFoundError("Compliance requirement", str(req_id))
    for k, v in data.model_dump(exclude_unset=True).items():
        setattr(req, k, v)
    await session.flush()
    return await _req_response(session, req)


async def list_evidence(
    session: AsyncSession, org_id: uuid.UUID, req_id: uuid.UUID
) -> list[ComplianceEvidenceResponse]:
    req = (
        await session.execute(
            select(ComplianceRequirement).where(
                ComplianceRequirement.id == req_id, ComplianceRequirement.organization_id == org_id
            )
        )
    ).scalar_one_or_none()
    if req is None:
        raise ComplianceNotFoundError("Compliance requirement", str(req_id))
    rows = (
        await session.execute(
            select(ComplianceEvidence).where(ComplianceEvidence.requirement_id == req.id).order_by(ComplianceEvidence.period.desc())
        )
    ).scalars().all()
    return [ComplianceEvidenceResponse.model_validate(r) for r in rows]


async def add_evidence(
    session: AsyncSession, org_id: uuid.UUID, req_id: uuid.UUID, data: ComplianceEvidenceCreate
) -> ComplianceEvidenceResponse:
    req = (
        await session.execute(
            select(ComplianceRequirement).where(
                ComplianceRequirement.id == req_id, ComplianceRequirement.organization_id == org_id
            )
        )
    ).scalar_one_or_none()
    if req is None:
        raise ComplianceNotFoundError("Compliance requirement", str(req_id))
    ev = ComplianceEvidence(
        id=uuid.uuid4(),
        requirement_id=req.id,
        period=data.period.strip(),
        document_id=data.document_id,
        status="pending",
    )
    session.add(ev)
    await session.flush()
    return ComplianceEvidenceResponse.model_validate(ev)


async def review_evidence(
    session: AsyncSession, org_id: uuid.UUID, evidence_id: uuid.UUID, reviewer_id: uuid.UUID, data: ComplianceEvidenceReview
) -> ComplianceEvidenceResponse:
    ev = (
        await session.execute(
            select(ComplianceEvidence)
            .join(ComplianceRequirement, ComplianceRequirement.id == ComplianceEvidence.requirement_id)
            .where(ComplianceEvidence.id == evidence_id, ComplianceRequirement.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if ev is None:
        raise ComplianceNotFoundError("Compliance evidence", str(evidence_id))
    ev.status = data.status
    ev.reviewed_by = reviewer_id
    ev.reviewed_at = _now()
    await session.flush()
    return ComplianceEvidenceResponse.model_validate(ev)


# --- Enterprise Risk Register -------------------------------------------------


async def risk_summary(session: AsyncSession, org_id: uuid.UUID) -> RiskSummaryResponse:
    risks = (await session.execute(select(EnterpriseRisk).where(EnterpriseRisk.organization_id == org_id))).scalars().all()
    active = [r for r in risks if r.status != "closed"]
    return RiskSummaryResponse(
        total=len(risks),
        open_count=len(active),
        high_risks=sum(1 for r in active if r.inherent_score >= 15),
        medium_risks=sum(1 for r in active if 8 <= r.inherent_score < 15),
        low_risks=sum(1 for r in active if r.inherent_score < 8),
    )


async def list_risks(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    category: Optional[str] = None,
    status: Optional[str] = None,
    min_score: Optional[int] = None,
    limit: int = 25,
    offset: int = 0,
) -> PageResponse[RiskResponse]:
    q = select(EnterpriseRisk).where(EnterpriseRisk.organization_id == org_id)
    if category is not None:
        q = q.where(EnterpriseRisk.category == category)
    if status is not None:
        q = q.where(EnterpriseRisk.status == status)
    if min_score is not None:
        q = q.where(EnterpriseRisk.inherent_score >= min_score)
    rows = list(
        (await session.execute(q.order_by(EnterpriseRisk.inherent_score.desc(), EnterpriseRisk.risk_key.asc()).offset(offset).limit(limit + 1)))
        .scalars()
        .all()
    )
    return PageResponse(
        data=[RiskResponse.model_validate(r) for r in rows[:limit]],
        page=PageMeta(has_more=len(rows) > limit, limit=limit),
    )


async def create_risk(
    session: AsyncSession, org_id: uuid.UUID, actor_user_id: uuid.UUID, data: RiskCreate
) -> RiskResponse:
    now = _now()
    risk = EnterpriseRisk(
        id=uuid.uuid4(),
        organization_id=org_id,
        risk_key=await _next_key(session, EnterpriseRisk, EnterpriseRisk.risk_key, org_id, "RSK-"),
        title=data.title.strip(),
        description=data.description,
        category=data.category,
        likelihood=data.likelihood,
        impact=data.impact,
        inherent_score=data.likelihood * data.impact,
        mitigation_plan=data.mitigation_plan,
        owner_user_id=data.owner_user_id or actor_user_id,
        review_by=data.review_by,
        status="open",
        created_at=now,
        updated_at=now,
    )
    session.add(risk)
    await session.flush()
    return RiskResponse.model_validate(risk)


async def update_risk(
    session: AsyncSession, org_id: uuid.UUID, risk_id: uuid.UUID, data: RiskUpdate
) -> RiskResponse:
    risk = (
        await session.execute(
            select(EnterpriseRisk).where(EnterpriseRisk.id == risk_id, EnterpriseRisk.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if risk is None:
        raise ComplianceNotFoundError("Risk", str(risk_id))
    for k, v in data.model_dump(exclude_unset=True).items():
        setattr(risk, k, v.strip() if k == "title" and v else v)
    risk.inherent_score = risk.likelihood * risk.impact
    risk.updated_at = _now()
    await session.flush()
    return RiskResponse.model_validate(risk)


# --- Internal Audits & Observations -------------------------------------------


async def _audit_response(
    session: AsyncSession, audit: InternalAudit, *, include_obs: bool = True
) -> InternalAuditResponse:
    obs_rows: list[AuditObservationResponse] = []
    if include_obs:
        rows = (
            await session.execute(
                select(AuditObservation)
                .where(AuditObservation.audit_id == audit.id)
                .order_by(AuditObservation.created_at.asc())
            )
        ).scalars().all()
        obs_rows = [AuditObservationResponse.model_validate(o) for o in rows]
    return InternalAuditResponse(
        id=audit.id,
        organization_id=audit.organization_id,
        audit_no=audit.audit_no,
        title=audit.title,
        framework=audit.framework,
        scope=audit.scope,
        lead_auditor_id=audit.lead_auditor_id,
        scheduled_start=audit.scheduled_start,
        scheduled_end=audit.scheduled_end,
        status=audit.status,
        created_at=audit.created_at,
        observations=obs_rows,
    )


async def list_internal_audits(
    session: AsyncSession, org_id: uuid.UUID, status: Optional[str] = None, limit: int = 25, offset: int = 0
) -> PageResponse[InternalAuditResponse]:
    q = select(InternalAudit).where(InternalAudit.organization_id == org_id)
    if status is not None:
        q = q.where(InternalAudit.status == status)
    rows = list((await session.execute(q.order_by(InternalAudit.created_at.desc()).offset(offset).limit(limit + 1))).scalars().all())
    return PageResponse(
        data=[await _audit_response(session, a, include_obs=False) for a in rows[:limit]],
        page=PageMeta(has_more=len(rows) > limit, limit=limit),
    )


async def create_internal_audit(
    session: AsyncSession, org_id: uuid.UUID, actor_user_id: uuid.UUID, data: InternalAuditCreate
) -> InternalAuditResponse:
    audit = InternalAudit(
        id=uuid.uuid4(),
        organization_id=org_id,
        audit_no=await _next_key(session, InternalAudit, InternalAudit.audit_no, org_id, "AUD-"),
        title=data.title.strip(),
        framework=data.framework,
        scope=data.scope,
        lead_auditor_id=data.lead_auditor_id or actor_user_id,
        scheduled_start=data.scheduled_start,
        scheduled_end=data.scheduled_end,
        status="planned",
        created_at=_now(),
    )
    session.add(audit)
    await session.flush()
    return await _audit_response(session, audit)


async def get_internal_audit(session: AsyncSession, org_id: uuid.UUID, audit_id: uuid.UUID) -> InternalAuditResponse:
    audit = (
        await session.execute(select(InternalAudit).where(InternalAudit.id == audit_id, InternalAudit.organization_id == org_id))
    ).scalar_one_or_none()
    if audit is None:
        raise ComplianceNotFoundError("Internal audit", str(audit_id))
    return await _audit_response(session, audit)


async def update_internal_audit(
    session: AsyncSession, org_id: uuid.UUID, audit_id: uuid.UUID, data: InternalAuditUpdate
) -> InternalAuditResponse:
    audit = (
        await session.execute(select(InternalAudit).where(InternalAudit.id == audit_id, InternalAudit.organization_id == org_id))
    ).scalar_one_or_none()
    if audit is None:
        raise ComplianceNotFoundError("Internal audit", str(audit_id))
    for k, v in data.model_dump(exclude_unset=True).items():
        setattr(audit, k, v.strip() if k == "title" and v else v)
    await session.flush()
    return await _audit_response(session, audit)


async def add_observation(
    session: AsyncSession, org_id: uuid.UUID, actor_user_id: uuid.UUID, audit_id: uuid.UUID, data: AuditObservationCreate
) -> AuditObservationResponse:
    audit = (
        await session.execute(select(InternalAudit).where(InternalAudit.id == audit_id, InternalAudit.organization_id == org_id))
    ).scalar_one_or_none()
    if audit is None:
        raise ComplianceNotFoundError("Internal audit", str(audit_id))
    if data.requirement_id is not None:
        req = (
            await session.execute(
                select(ComplianceRequirement.id).where(
                    ComplianceRequirement.id == data.requirement_id, ComplianceRequirement.organization_id == org_id
                )
            )
        ).scalar_one_or_none()
        if req is None:
            raise ComplianceNotFoundError("Compliance requirement", str(data.requirement_id))
    obs = AuditObservation(
        id=uuid.uuid4(),
        organization_id=org_id,
        audit_id=audit.id,
        requirement_id=data.requirement_id,
        obs_key=await _next_key(session, AuditObservation, AuditObservation.obs_key, org_id, "OBS-"),
        title=data.title.strip(),
        finding=data.finding.strip(),
        recommendation=data.recommendation,
        severity=data.severity,
        owner_user_id=data.owner_user_id or actor_user_id,
        due_date=data.due_date,
        status="open",
        created_at=_now(),
    )
    session.add(obs)
    await session.flush()
    return AuditObservationResponse.model_validate(obs)


async def update_observation(
    session: AsyncSession, org_id: uuid.UUID, obs_id: uuid.UUID, actor_user_id: uuid.UUID, data: AuditObservationUpdate
) -> AuditObservationResponse:
    obs = (
        await session.execute(
            select(AuditObservation).where(AuditObservation.id == obs_id, AuditObservation.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if obs is None:
        raise ComplianceNotFoundError("Audit observation", str(obs_id))
    changes = data.model_dump(exclude_unset=True)
    for k, v in changes.items():
        setattr(obs, k, v)
    if changes.get("status") == "verified":
        obs.verified_by = actor_user_id
        obs.verified_at = _now()
    await session.flush()
    return AuditObservationResponse.model_validate(obs)
