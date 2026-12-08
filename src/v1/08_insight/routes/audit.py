import uuid
from datetime import date, datetime
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, status

import services.audit as service
from dependencies import DatabaseSession, OrgId, require_permission, verify_internal_caller
import permissions
from schemas.audit import (
    AuditEventBatch,
    AuditEventBatchResult,
    AuditEventResponse,
    AuditExportRequest,
    AuditVerifyResult,
    JobResponse,
)
from schemas.common import PageResponse

# Searching, verifying and exporting all read the same trail: one code covers them.
router = APIRouter(
    prefix="/audit", tags=["audit"], dependencies=[Depends(require_permission(permissions.AUDIT_READ))]
)


@router.get("/events", response_model=PageResponse[AuditEventResponse])
async def search_audit_events(
    session: DatabaseSession,
    org_id: OrgId,
    subject_type: Optional[str] = Query(None),
    subject_id: Optional[uuid.UUID] = Query(None),
    actor_id: Optional[uuid.UUID] = Query(None),
    category: Optional[str] = Query(None),
    from_: Optional[datetime] = Query(None, alias="from"),
    to: Optional[datetime] = Query(None),
    event_type: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
) -> PageResponse[AuditEventResponse]:
    """Search the audit trail."""
    return await service.search_audit_events(
        session, org_id, subject_type, subject_id, actor_id,
        category, from_, to, event_type, limit, cursor,
    )


@router.post("/exports", response_model=JobResponse, status_code=status.HTTP_202_ACCEPTED)
async def export_audit_events(
    payload: AuditExportRequest,
    session: DatabaseSession,
    org_id: OrgId,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> JobResponse:
    """Export audit events asynchronously."""
    return await service.export_audit_events(session, org_id, payload, idempotency_key)


@router.get("/verify", response_model=AuditVerifyResult)
async def verify_audit_integrity(
    session: DatabaseSession,
    org_id: OrgId,
    date: date = Query(...),
) -> AuditVerifyResult:
    """Verify audit integrity for a day."""
    return await service.verify_audit_integrity(session, org_id, date)


# Other services record what people did (gap plan F3): approvals decided, access and role changes,
# payroll runs, views of bank details, imports. Internal token only; never read through here.
internal_router = APIRouter(tags=["internal"], dependencies=[Depends(verify_internal_caller)])


@internal_router.post("/internal/audit-events", response_model=AuditEventBatchResult)
async def record_audit_events(payload: AuditEventBatch, session: DatabaseSession) -> AuditEventBatchResult:
    """Append up to 100 events. Each carries the sender's id; one already stored is skipped, so a
    retried send records nothing twice."""
    result = await service.record_events(session, payload)
    await session.commit()
    return result
