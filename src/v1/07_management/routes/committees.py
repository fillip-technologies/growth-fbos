import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Query, Response, status

import permissions
import services.committee_service as service
from dependencies import DatabaseSession, Names, OrgId, require_permission
from schemas.committee import (
    CommitteeCreate,
    CommitteeDetailResponse,
    CommitteeMemberCreate,
    CommitteeMemberResponse,
    CommitteeMemberUpdate,
    CommitteeStatus,
    CommitteeSummaryResponse,
    CommitteeUpdate,
)
from schemas.common import PageResponse

router = APIRouter(tags=["committees"])

CAN_READ = Depends(require_permission(permissions.COMMITTEE_READ))
CAN_MANAGE = Depends(require_permission(permissions.COMMITTEE_MANAGE))

Limit = Query(25, ge=1, le=100)


@router.get("/committees", response_model=PageResponse[CommitteeSummaryResponse], dependencies=[CAN_READ])
async def list_committees(
    session: DatabaseSession,
    org_id: OrgId,
    names: Names,
    status_: Optional[CommitteeStatus] = Query(None, alias="status"),
    q: Optional[str] = Query(None),
    limit: int = Limit,
    cursor: Optional[str] = Query(None),
) -> PageResponse[CommitteeSummaryResponse]:
    return await service.list_committees(session, org_id, names, status=status_, q=q, limit=limit, cursor=cursor)


@router.post(
    "/committees",
    response_model=CommitteeDetailResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE],
)
async def create_committee(
    payload: CommitteeCreate, session: DatabaseSession, org_id: OrgId, names: Names
) -> CommitteeDetailResponse:
    committee = await service.create_committee(session, org_id, payload, names)
    await session.commit()
    return committee


@router.get("/committees/{committee_id}", response_model=CommitteeDetailResponse, dependencies=[CAN_READ])
async def get_committee(
    committee_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    names: Names,
    include_past: bool = Query(False),
) -> CommitteeDetailResponse:
    return await service.get_committee_detail(session, org_id, committee_id, names, include_past=include_past)


@router.patch("/committees/{committee_id}", response_model=CommitteeDetailResponse, dependencies=[CAN_MANAGE])
async def update_committee(
    committee_id: uuid.UUID,
    payload: CommitteeUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    names: Names,
) -> CommitteeDetailResponse:
    committee = await service.update_committee(session, org_id, committee_id, payload, names)
    await session.commit()
    return committee


@router.post(
    "/committees/{committee_id}/members",
    response_model=CommitteeMemberResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE],
)
async def add_committee_member(
    committee_id: uuid.UUID,
    payload: CommitteeMemberCreate,
    session: DatabaseSession,
    org_id: OrgId,
    names: Names,
) -> CommitteeMemberResponse:
    member = await service.add_committee_member(session, org_id, committee_id, payload, names)
    await session.commit()
    return member


@router.patch("/committee-members/{member_id}", response_model=CommitteeMemberResponse, dependencies=[CAN_MANAGE])
async def update_committee_member(
    member_id: uuid.UUID,
    payload: CommitteeMemberUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    names: Names,
) -> CommitteeMemberResponse:
    member = await service.update_committee_member(session, org_id, member_id, payload, names)
    await session.commit()
    return member


@router.delete("/committee-members/{member_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_MANAGE])
async def delete_committee_member(
    member_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    names: Names,
) -> Response:
    await service.delete_committee_member(session, org_id, member_id, names)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
