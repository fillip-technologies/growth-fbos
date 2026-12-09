import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, Response, status

from dependencies import CurrentActor, DatabaseSession, OrgId, require_permission
from permissions import DEV_READ, DEV_WRITE
from schemas.common import PageResponse
from schemas.software_dev import (
    AssignSprintInput,
    DevReleaseCreate,
    DevReleaseResponse,
    DevReleaseUpdate,
    DevRequirementCreate,
    DevRequirementResponse,
    DevRequirementUpdate,
    DevSprintCreate,
    DevSprintResponse,
    DevSprintUpdate,
    DevSummaryResponse,
    LinkPrInput,
)
from services import software_dev as service

router = APIRouter(prefix="/dev", tags=["software-dev"])

CAN_READ = Depends(require_permission(DEV_READ))
CAN_WRITE = Depends(require_permission(DEV_WRITE))


def _etag(response: Response, item: DevRequirementResponse) -> DevRequirementResponse:
    response.headers["ETag"] = f'"{item.version}"'
    return item


@router.get("/summary", response_model=DevSummaryResponse, dependencies=[CAN_READ])
async def dev_summary(
    session: DatabaseSession,
    org_id: OrgId,
    work_unit_id: Optional[uuid.UUID] = Query(None),
) -> DevSummaryResponse:
    """Backlog, active sprint, story point, and production release counts."""
    return await service.summary(session, org_id, work_unit_id)


# --- Sprints ------------------------------------------------------------------


@router.get("/sprints", response_model=PageResponse[DevSprintResponse], dependencies=[CAN_READ])
async def list_sprints(
    session: DatabaseSession,
    org_id: OrgId,
    work_unit_id: Optional[uuid.UUID] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> PageResponse[DevSprintResponse]:
    return await service.list_sprints(session, org_id, work_unit_id, status_, limit, offset)


@router.post("/sprints", response_model=DevSprintResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_sprint(
    payload: DevSprintCreate, session: DatabaseSession, org_id: OrgId, actor: CurrentActor
) -> DevSprintResponse:
    sprint = await service.create_sprint(session, org_id, actor.user_id, payload)
    await session.commit()
    return sprint


@router.patch("/sprints/{sprint_id}", response_model=DevSprintResponse, dependencies=[CAN_WRITE])
async def update_sprint(
    sprint_id: uuid.UUID, payload: DevSprintUpdate, session: DatabaseSession, org_id: OrgId
) -> DevSprintResponse:
    sprint = await service.update_sprint(session, org_id, sprint_id, payload)
    await session.commit()
    return sprint


@router.post("/sprints/{sprint_id}/start", response_model=DevSprintResponse, dependencies=[CAN_WRITE])
async def start_sprint(sprint_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> DevSprintResponse:
    sprint = await service.start_sprint(session, org_id, sprint_id)
    await session.commit()
    return sprint


@router.post("/sprints/{sprint_id}/complete", response_model=DevSprintResponse, dependencies=[CAN_WRITE])
async def complete_sprint(sprint_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> DevSprintResponse:
    sprint = await service.complete_sprint(session, org_id, sprint_id)
    await session.commit()
    return sprint


# --- Requirements & Backlog ---------------------------------------------------


@router.get("/requirements", response_model=PageResponse[DevRequirementResponse], dependencies=[CAN_READ])
async def list_requirements(
    session: DatabaseSession,
    org_id: OrgId,
    work_unit_id: Optional[uuid.UUID] = Query(None),
    sprint_id: Optional[uuid.UUID] = Query(None),
    item_type: Optional[str] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
    priority: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> PageResponse[DevRequirementResponse]:
    return await service.list_requirements(
        session,
        org_id,
        work_unit_id=work_unit_id,
        sprint_id=sprint_id,
        item_type=item_type,
        status=status_,
        priority=priority,
        q=q,
        limit=limit,
        offset=offset,
    )


@router.post("/requirements", response_model=DevRequirementResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_requirement(
    payload: DevRequirementCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    response: Response,
) -> DevRequirementResponse:
    req = await service.create_requirement(session, org_id, actor.user_id, payload)
    await session.commit()
    return _etag(response, req)


@router.get("/requirements/{req_id}", response_model=DevRequirementResponse, dependencies=[CAN_READ])
async def get_requirement(
    req_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, response: Response
) -> DevRequirementResponse:
    return _etag(response, await service.get_requirement_response(session, org_id, req_id))


@router.patch("/requirements/{req_id}", response_model=DevRequirementResponse, dependencies=[CAN_WRITE])
async def update_requirement(
    req_id: uuid.UUID,
    payload: DevRequirementUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> DevRequirementResponse:
    req = await service.update_requirement(session, org_id, req_id, payload, if_match)
    await session.commit()
    return _etag(response, req)


@router.post("/requirements/{req_id}/assign-sprint", response_model=DevRequirementResponse, dependencies=[CAN_WRITE])
async def assign_sprint(
    req_id: uuid.UUID, payload: AssignSprintInput, session: DatabaseSession, org_id: OrgId, response: Response
) -> DevRequirementResponse:
    req = await service.assign_sprint(session, org_id, req_id, payload)
    await session.commit()
    return _etag(response, req)


@router.post("/requirements/{req_id}/link-pr", response_model=DevRequirementResponse, dependencies=[CAN_WRITE])
async def link_pr(
    req_id: uuid.UUID, payload: LinkPrInput, session: DatabaseSession, org_id: OrgId, response: Response
) -> DevRequirementResponse:
    req = await service.link_pr(session, org_id, req_id, payload)
    await session.commit()
    return _etag(response, req)


# --- Releases & Environments --------------------------------------------------


@router.get("/releases", response_model=PageResponse[DevReleaseResponse], dependencies=[CAN_READ])
async def list_releases(
    session: DatabaseSession,
    org_id: OrgId,
    work_unit_id: Optional[uuid.UUID] = Query(None),
    environment: Optional[str] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> PageResponse[DevReleaseResponse]:
    return await service.list_releases(
        session, org_id, work_unit_id=work_unit_id, environment=environment, status=status_, limit=limit, offset=offset
    )


@router.post("/releases", response_model=DevReleaseResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_release(
    payload: DevReleaseCreate, session: DatabaseSession, org_id: OrgId, actor: CurrentActor
) -> DevReleaseResponse:
    rel = await service.create_release(session, org_id, actor.user_id, payload)
    await session.commit()
    return rel


@router.get("/releases/{release_id}", response_model=DevReleaseResponse, dependencies=[CAN_READ])
async def get_release(release_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> DevReleaseResponse:
    return await service.get_release_response(session, org_id, release_id)


@router.patch("/releases/{release_id}", response_model=DevReleaseResponse, dependencies=[CAN_WRITE])
async def update_release(
    release_id: uuid.UUID, payload: DevReleaseUpdate, session: DatabaseSession, org_id: OrgId
) -> DevReleaseResponse:
    rel = await service.update_release(session, org_id, release_id, payload)
    await session.commit()
    return rel


@router.post("/releases/{release_id}/deploy", response_model=DevReleaseResponse, dependencies=[CAN_WRITE])
async def deploy_release(
    release_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, actor: CurrentActor
) -> DevReleaseResponse:
    rel = await service.deploy_release(session, org_id, actor.user_id, release_id)
    await session.commit()
    return rel


@router.post("/releases/{release_id}/rollback", response_model=DevReleaseResponse, dependencies=[CAN_WRITE])
async def rollback_release(release_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> DevReleaseResponse:
    rel = await service.rollback_release(session, org_id, release_id)
    await session.commit()
    return rel
