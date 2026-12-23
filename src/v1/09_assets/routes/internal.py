"""Endpoints other FBOS services call (X-FBOS-Internal-Token), never the console."""

import uuid

from fastapi import APIRouter, Depends, Query, Response, status

import services.subject_cleanup as subject_cleanup
import services.vendor_service as vendor_service
from dependencies import DatabaseSession, verify_internal_caller
from schemas.vendors import InternalVendorUpsert, VendorResponse

router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Depends(verify_internal_caller)])


@router.post("/vendors", response_model=VendorResponse)
async def upsert_vendor(
    payload: InternalVendorUpsert,
    session: DatabaseSession,
) -> VendorResponse:
    """Receive a vendor copy from Money (idempotent upsert by id)."""
    vendor = await vendor_service.upsert_vendor(session, payload)
    await session.commit()
    return vendor


@router.get("/subjects/{subject_type}/{subject_id}/impact")
async def get_subject_impact(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
) -> dict:
    return await subject_cleanup.get_subject_impact(session, organization_id, subject_type, subject_id)


@router.delete("/subjects/{subject_type}/{subject_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_subject_records(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
) -> Response:
    await subject_cleanup.delete_subject(session, organization_id, subject_type, subject_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
