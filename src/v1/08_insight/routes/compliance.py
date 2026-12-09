import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Query, status

import permissions
from dependencies import DatabaseSession, OrgId, UserId, require_permission
from schemas.common import PageResponse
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
import services.compliance as service

router = APIRouter(tags=["risk-compliance-audit"])

CAN_READ = Depends(require_permission(permissions.COMPLIANCE_READ))
CAN_MANAGE = Depends(require_permission(permissions.COMPLIANCE_MANAGE))


# --- Compliance Requirements & Evidence ---------------------------------------


@router.get("/compliance/requirements", response_model=PageResponse[ComplianceRequirementResponse], dependencies=[CAN_READ])
async def list_requirements(
    session: DatabaseSession,
    org_id: OrgId,
    framework: Optional[str] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> PageResponse[ComplianceRequirementResponse]:
    return await service.list_requirements(session, org_id, framework=framework, status=status_, limit=limit, offset=offset)


@router.post("/compliance/requirements", response_model=ComplianceRequirementResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_MANAGE])
async def create_requirement(
    payload: ComplianceRequirementCreate, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> ComplianceRequirementResponse:
    req = await service.create_requirement(session, org_id, user_id, payload)
    await session.commit()
    return req


@router.patch("/compliance/requirements/{req_id}", response_model=ComplianceRequirementResponse, dependencies=[CAN_MANAGE])
async def update_requirement(
    req_id: uuid.UUID, payload: ComplianceRequirementUpdate, session: DatabaseSession, org_id: OrgId
) -> ComplianceRequirementResponse:
    req = await service.update_requirement(session, org_id, req_id, payload)
    await session.commit()
    return req


@router.get("/compliance/requirements/{req_id}/evidence", response_model=list[ComplianceEvidenceResponse], dependencies=[CAN_READ])
async def list_requirement_evidence(
    req_id: uuid.UUID, session: DatabaseSession, org_id: OrgId
) -> list[ComplianceEvidenceResponse]:
    return await service.list_evidence(session, org_id, req_id)


@router.post("/compliance/requirements/{req_id}/evidence", response_model=ComplianceEvidenceResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_MANAGE])
async def add_requirement_evidence(
    req_id: uuid.UUID, payload: ComplianceEvidenceCreate, session: DatabaseSession, org_id: OrgId
) -> ComplianceEvidenceResponse:
    ev = await service.add_evidence(session, org_id, req_id, payload)
    await session.commit()
    return ev


@router.post("/compliance/evidence/{evidence_id}/review", response_model=ComplianceEvidenceResponse, dependencies=[CAN_MANAGE])
async def review_requirement_evidence(
    evidence_id: uuid.UUID, payload: ComplianceEvidenceReview, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> ComplianceEvidenceResponse:
    ev = await service.review_evidence(session, org_id, evidence_id, user_id, payload)
    await session.commit()
    return ev


# --- Enterprise Risk Register -------------------------------------------------


@router.get("/risks/summary", response_model=RiskSummaryResponse, dependencies=[CAN_READ])
async def risk_summary(session: DatabaseSession, org_id: OrgId) -> RiskSummaryResponse:
    return await service.risk_summary(session, org_id)


@router.get("/risks", response_model=PageResponse[RiskResponse], dependencies=[CAN_READ])
async def list_risks(
    session: DatabaseSession,
    org_id: OrgId,
    category: Optional[str] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
    min_score: Optional[int] = Query(None, ge=1, le=25),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> PageResponse[RiskResponse]:
    return await service.list_risks(session, org_id, category=category, status=status_, min_score=min_score, limit=limit, offset=offset)


@router.post("/risks", response_model=RiskResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_MANAGE])
async def create_risk(
    payload: RiskCreate, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> RiskResponse:
    risk = await service.create_risk(session, org_id, user_id, payload)
    await session.commit()
    return risk


@router.patch("/risks/{risk_id}", response_model=RiskResponse, dependencies=[CAN_MANAGE])
async def update_risk(
    risk_id: uuid.UUID, payload: RiskUpdate, session: DatabaseSession, org_id: OrgId
) -> RiskResponse:
    risk = await service.update_risk(session, org_id, risk_id, payload)
    await session.commit()
    return risk


# --- Internal Audits & Observations -------------------------------------------


@router.get("/internal-audits", response_model=PageResponse[InternalAuditResponse], dependencies=[CAN_READ])
async def list_internal_audits(
    session: DatabaseSession,
    org_id: OrgId,
    status_: Optional[str] = Query(None, alias="status"),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> PageResponse[InternalAuditResponse]:
    return await service.list_internal_audits(session, org_id, status=status_, limit=limit, offset=offset)


@router.post("/internal-audits", response_model=InternalAuditResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_MANAGE])
async def create_internal_audit(
    payload: InternalAuditCreate, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> InternalAuditResponse:
    audit = await service.create_internal_audit(session, org_id, user_id, payload)
    await session.commit()
    return audit


@router.get("/internal-audits/{audit_id}", response_model=InternalAuditResponse, dependencies=[CAN_READ])
async def get_internal_audit(
    audit_id: uuid.UUID, session: DatabaseSession, org_id: OrgId
) -> InternalAuditResponse:
    return await service.get_internal_audit(session, org_id, audit_id)


@router.patch("/internal-audits/{audit_id}", response_model=InternalAuditResponse, dependencies=[CAN_MANAGE])
async def update_internal_audit(
    audit_id: uuid.UUID, payload: InternalAuditUpdate, session: DatabaseSession, org_id: OrgId
) -> InternalAuditResponse:
    audit = await service.update_internal_audit(session, org_id, audit_id, payload)
    await session.commit()
    return audit


@router.post("/internal-audits/{audit_id}/observations", response_model=AuditObservationResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_MANAGE])
async def add_audit_observation(
    audit_id: uuid.UUID, payload: AuditObservationCreate, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> AuditObservationResponse:
    obs = await service.add_observation(session, org_id, user_id, audit_id, payload)
    await session.commit()
    return obs


@router.patch("/audit-observations/{obs_id}", response_model=AuditObservationResponse, dependencies=[CAN_MANAGE])
async def update_audit_observation(
    obs_id: uuid.UUID, payload: AuditObservationUpdate, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> AuditObservationResponse:
    obs = await service.update_observation(session, org_id, obs_id, user_id, payload)
    await session.commit()
    return obs
