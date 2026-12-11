import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, Query, status

from dependencies import CurrentActor, DatabaseSession, OrgId, require_any_permission
import permissions
from schemas.common import PageResponse
from schemas.position import (
    JobProfileCreate,
    JobProfileResponse,
    PayBandCreate,
    PayBandResponse,
    PositionCreate,
    PositionResponse,
)
import services.position_service as service
from services.job_descriptions import can_write, profile_summaries

router = APIRouter(tags=["positions"])

# Salary ranges are pay information: the people who see pay, and the people who make offers.
PAY_BAND_READERS = (permissions.COMPENSATION_READ, permissions.RECRUITMENT_MANAGE)


def _may_read_pay_bands(actor) -> bool:
    return any(actor.has(code) for code in PAY_BAND_READERS)


def _profile_response(profile, show_amounts: bool) -> JobProfileResponse:
    response = JobProfileResponse.model_validate(profile)
    if response.pay_band and not show_amounts:
        response.pay_band = response.pay_band.model_copy(
            update={"minimum_annual": None, "midpoint_annual": None, "maximum_annual": None}
        )
    return response


@router.post("/pay-bands", response_model=PayBandResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_any_permission(permissions.EMPLOYEE_MANAGE, permissions.RECRUITMENT_MANAGE))])
async def create_pay_band(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    payload: PayBandCreate,
):
    """Create a compensation salary grade band."""
    band = await service.create_pay_band(session, org_id, payload)
    await session.commit()
    return band


@router.get("/pay-bands", response_model=List[PayBandResponse], dependencies=[Depends(require_any_permission(*PAY_BAND_READERS))])
async def list_pay_bands(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
):
    """List all corporate salary grade bands."""
    return await service.list_pay_bands(session, org_id)


@router.post("/job-profiles", response_model=JobProfileResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_any_permission(permissions.EMPLOYEE_MANAGE, permissions.RECRUITMENT_MANAGE))])
async def create_job_profile(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    payload: JobProfileCreate,
):
    """Create a corporate job matrix definition (levels L1 to L7, families)."""
    profile = await service.create_job_profile(session, org_id, payload)
    await session.commit()
    return _profile_response(profile, _may_read_pay_bands(actor))


@router.get(
    "/job-profiles",
    response_model=List[JobProfileResponse],
    # Those who write job descriptions read the designations they write them for.
    dependencies=[Depends(require_any_permission(
        permissions.EMPLOYEE_READ, permissions.RECRUITMENT_READ,
        permissions.JOB_DESCRIPTION_WRITE, permissions.JOB_DESCRIPTION_MANAGE,
    ))],
)
async def list_job_profiles(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
):
    """
    List corporate job profiles. A profile's band shows its salary range only to those who may read pay bands.
    Each carries its job description's published (and, for those who write them, draft) version and how many hold it.
    """
    show_amounts = _may_read_pay_bands(actor)
    summaries = await profile_summaries(session, org_id)
    drafts_visible = can_write(actor)
    responses = []
    for profile in await service.list_job_profiles(session, org_id):
        summary = dict(summaries.get(profile.id, {}))
        if not drafts_visible:
            summary.pop("draft_version", None)
        responses.append(_profile_response(profile, show_amounts).model_copy(update=summary))
    return responses


@router.post("/positions", response_model=PositionResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_any_permission(permissions.EMPLOYEE_MANAGE, permissions.RECRUITMENT_MANAGE))])
async def create_position(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    payload: PositionCreate,
):
    """Create a budgeted headcount position seat (POS-YYYY-XXXX)."""
    pos = await service.create_position(session, org_id, payload)
    await session.commit()
    return pos


@router.get("/positions", response_model=PageResponse[PositionResponse], dependencies=[Depends(require_any_permission(permissions.EMPLOYEE_READ, permissions.RECRUITMENT_READ))])
async def list_positions(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    unit_id: Optional[uuid.UUID] = Query(None),
    hiring_status: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
):
    """List positions with vacant/filled status filters."""
    rows, page = await service.list_positions(
        session, org_id, unit_id=unit_id, hiring_status=hiring_status, limit=limit, cursor=cursor
    )
    return PageResponse(data=rows, page=page)
