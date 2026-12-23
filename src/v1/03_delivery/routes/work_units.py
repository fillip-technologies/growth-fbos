from datetime import date
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, Response, status

import permissions
import services.stats as stats
import services.template_deletion as template_deletion
import services.template_installs as installs
import services.work_unit_deletion as work_unit_deletion
import services.work_units as service
from services import project_price
from services.project_categories import prefetch_category_context
from services.revenue_client import CONTRACT_UNAVAILABLE, RevenueUnavailableError
from services.views import project_view
from dependencies import (
    CLIENT_ADMIN,
    CurrentActor,
    DatabaseSession,
    NameUsers,
    OrgId,
    People,
    Revenue,
    SHOW_PRICE,
    SubjectCleanup,
    UserId,
    require_permission,
)
from exceptions import WorkBudgetsMovedError
from schemas.common import PageResponse
from schemas.deletion import DeletionImpact
from schemas.stats import ProjectStats
from schemas.template_installs import InstallPreview, ProjectPlan, TemplateChoice, TemplateInstall
from schemas.work_units import (
    ChangeRequestApprove,
    ChangeRequestCreate,
    ChangeRequestReject,
    ChangeRequestResponse,
    MemberResponse,
    MembersReplace,
    TeamMemberResponse,
    MilestoneAccept,
    MilestoneCreate,
    MilestoneReject,
    MilestoneResponse,
    MilestoneSubmit,
    MilestoneUpdate,
    PeriodResponse,
    ProjectMonthResponse,
    ProgressResponse,
    RiskCreate,
    RiskResponse,
    RiskUpdate,
    WorkTemplateCreate,
    WorkTemplateResponse,
    WorkTemplateUpdate,
    WorkTemplateVersionCreate,
    WorkTemplateVersionResponse,
    WorkPackageResponse,
    WorkUnitCategoryAttributesUpdate,
    WorkUnitContractLink,
    WorkUnitCreate,
    WorkUnitResponse,
    WorkUnitStatusChange,
    WorkUnitSummaryResponse,
    WorkUnitTypeCreate,
    WorkUnitTypeResponse,
    WorkUnitTypeUpdate,
    WorkUnitUpdate,
)

router = APIRouter(tags=["work-units"])

CAN_READ = Depends(require_permission(permissions.WORK_UNIT_READ))
CAN_WRITE = Depends(require_permission(permissions.WORK_UNIT_WRITE))
CAN_MANAGE_TEMPLATES = Depends(require_permission(permissions.TEMPLATE_MANAGE))
CAN_DECIDE_CHANGES = Depends(require_permission(permissions.CHANGE_REQUEST_APPROVE))


async def _work_unit_in_view(work_unit_id: uuid.UUID, actor: CurrentActor, session: DatabaseSession) -> None:
    """A project outside what someone may see (services/views.py) is "not found" for them."""
    view = await project_view(session, actor)
    if view is not None:
        await service.ensure_work_unit_visible(session, actor.organization_id, work_unit_id, view)


# On every /work-units/{work_unit_id} route, after the permission check.
IN_VIEW = Depends(_work_unit_in_view)


# --- Work unit types & templates -------------------------------------------


@router.get("/work-unit-types", response_model=PageResponse[WorkUnitTypeResponse], dependencies=[CAN_READ])
async def list_work_unit_types(
    session: DatabaseSession,
    org_id: OrgId,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
) -> PageResponse[WorkUnitTypeResponse]:
    """List work unit types."""
    return await service.list_work_unit_types(session, org_id, limit, cursor)


@router.get("/templates", response_model=PageResponse[WorkTemplateResponse], dependencies=[CAN_READ])
async def list_templates(
    session: DatabaseSession,
    org_id: OrgId,
    status_: Optional[str] = Query(None, alias="status"),
    owning_unit_id: Optional[list[uuid.UUID]] = Query(None, description="Only these teams' templates (and the company's)"),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
) -> PageResponse[WorkTemplateResponse]:
    """List project templates, optionally only those kept by some teams (plus the company's own)."""
    return await service.list_templates(session, org_id, status_, limit, cursor, owning_unit_ids=owning_unit_id)


@router.post(
    "/templates/{template_code}/versions",
    response_model=WorkTemplateVersionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE_TEMPLATES],
)
async def create_template_version(
    template_code: str,
    payload: WorkTemplateVersionCreate,
    session: DatabaseSession,
    org_id: OrgId,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> WorkTemplateVersionResponse:
    """Create a draft template version."""
    version = await service.create_template_version(session, org_id, template_code, payload)
    await session.commit()
    return version


@router.post(
    "/templates/{template_code}/versions/{version_no}/publish",
    response_model=WorkTemplateVersionResponse,
    dependencies=[CAN_MANAGE_TEMPLATES],
)
async def publish_template_version(
    template_code: str,
    version_no: int,
    session: DatabaseSession,
    org_id: OrgId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> WorkTemplateVersionResponse:
    """Publish a template version."""
    version = await service.publish_template_version(session, org_id, template_code, version_no, if_match)
    await session.commit()
    return version


# --- Work units --------------------------------------------------------


@router.get("/work-units", response_model=PageResponse[WorkUnitResponse], dependencies=[CAN_READ, SHOW_PRICE])
async def list_work_units(
    names: NameUsers,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    status_: Optional[str] = Query(None, alias="status"),
    owning_unit_id: Optional[uuid.UUID] = Query(None),
    vertical_id: Optional[uuid.UUID] = Query(None),
    client_id: Optional[uuid.UUID] = Query(None),
    contract_id: Optional[uuid.UUID] = Query(None, description="Projects delivering this contract (Revenue's id)"),
    manager_user_id: Optional[uuid.UUID] = Query(None),
    health: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    page: Optional[int] = Query(
        None, ge=1, description="Page number (from 1). Pages by number instead of cursor and answers page.total"
    ),
    sort: Optional[str] = Query(None),
    top_level: bool = Query(False, description="Projects only: their workstreams show under them"),
    parent_id: Optional[uuid.UUID] = Query(None, description="One project's workstreams"),
    needs_setup: Optional[bool] = Query(None, description="Only projects waiting for their team head to install a template"),
) -> PageResponse[WorkUnitResponse]:
    """List work units: only those the caller may see (services/views.py)."""
    return await names(await service.list_work_units(
        session, org_id, status_, owning_unit_id, vertical_id, client_id, manager_user_id, health, q, limit, cursor,
        view=await project_view(session, actor), contract_id=contract_id, top_level=top_level, parent_id=parent_id,
        setup_needed=needs_setup, page=page,
    ))


@router.post("/work-units", response_model=WorkUnitResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE, SHOW_PRICE])
async def create_work_unit(
    names: NameUsers,
    payload: WorkUnitCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    people: People,
    response: Response,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> WorkUnitResponse:
    """
    Create a work unit, from a template or of a given type: a project, with `workstreams` (one per
    department or team, each with its own manager), or a workstream of a project (`parent_work_unit_id`).
    """
    project_price.require_rights(actor, payload, nulls_count=False)
    category_ctx = await prefetch_category_context(people, org_id) if payload.parent_work_unit_id is None else None
    work_unit = await service.create_work_unit(
        session, org_id, actor.user_id, payload, category_ctx=category_ctx
    )
    await session.commit()
    response.headers["ETag"] = f'"{work_unit.version}"'
    return await names(work_unit)


@router.get("/work-units/stats", response_model=ProjectStats, dependencies=[CAN_READ])
async def get_project_stats(session: DatabaseSession, org_id: OrgId, actor: CurrentActor) -> ProjectStats:
    """Counts over the projects the caller may see: per status and health, progress, and the ones needing attention."""
    return await stats.project_stats(session, org_id, view=await project_view(session, actor))


@router.get("/work-units/months", response_model=list[ProjectMonthResponse], dependencies=[CAN_READ])
async def list_project_months(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$", description="YYYY-MM"),
    contract_id: list[uuid.UUID] = Query(..., description="Repeat for several contracts (at most 200)"),
) -> list[ProjectMonthResponse]:
    """The ongoing projects made from these contracts that the caller may see, each with how the
    month went (its tasks and repeating work, as in /work-units/{id}/periods)."""
    year, number = (int(part) for part in month.split("-"))
    return await service.list_project_months(
        session, org_id, date(year, number, 1), contract_id, view=await project_view(session, actor)
    )


@router.get("/work-units/{work_unit_id}", response_model=WorkUnitResponse, dependencies=[CAN_READ, IN_VIEW, SHOW_PRICE])
async def get_work_unit(
    names: NameUsers,
    work_unit_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
) -> WorkUnitResponse:
    """Get a work unit."""
    work_unit = await service.get_work_unit(session, org_id, work_unit_id)
    response.headers["ETag"] = f'"{work_unit.version}"'
    return await names(work_unit)


@router.get("/work-units/{work_unit_id}/deletion-impact", response_model=DeletionImpact, dependencies=[CLIENT_ADMIN])
async def get_work_unit_deletion_impact(
    work_unit_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    cleanup: SubjectCleanup,
) -> DeletionImpact:
    """Preview everything deleted, unlinked, or blocking if this project is permanently deleted (client admin only)."""
    return await work_unit_deletion.work_unit_deletion_impact(session, org_id, work_unit_id, cleanup)


@router.delete("/work-units/{work_unit_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CLIENT_ADMIN])
async def delete_work_unit(
    work_unit_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    cleanup: SubjectCleanup,
) -> Response:
    """Permanently delete a project, its sub-projects, tasks, and linked records (client admin only)."""
    await work_unit_deletion.delete_work_unit(session, actor, work_unit_id, cleanup)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch("/work-units/{work_unit_id}", response_model=WorkUnitResponse, dependencies=[CAN_WRITE, IN_VIEW, SHOW_PRICE])
async def update_work_unit(
    names: NameUsers,
    work_unit_id: uuid.UUID,
    payload: WorkUnitUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    people: People,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> WorkUnitResponse:
    """Update a work unit."""
    project_price.require_rights(actor, payload, nulls_count=True)
    category_ctx = await prefetch_category_context(people, org_id) if payload.attributes is not None else None
    work_unit = await service.update_work_unit(
        session,
        org_id,
        work_unit_id,
        payload,
        if_match,
        actor_user_id=actor.user_id,
        category_ctx=category_ctx,
    )
    await session.commit()
    response.headers["ETag"] = f'"{work_unit.version}"'
    return await names(work_unit)


@router.put("/work-units/{work_unit_id}/contract", response_model=WorkUnitResponse, dependencies=[CAN_WRITE, IN_VIEW, SHOW_PRICE])
async def link_work_unit_contract(
    names: NameUsers,
    work_unit_id: uuid.UUID,
    payload: WorkUnitContractLink,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    revenue: Revenue,
    response: Response,
    authorization: str = Header(...),
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> WorkUnitResponse:
    """
    Link a project made without its contract to it, once: the project and its workstreams then
    deliver that contract, as if made from it. The contract is read as the caller, so someone who
    may not see it can't link it; it must be the project's customer's, waiting for signature or
    running, and no other project's.
    """
    work_unit = await service.project_to_link(session, org_id, work_unit_id, if_match)
    if revenue is None:
        raise RevenueUnavailableError(CONTRACT_UNAVAILABLE)
    contract = await revenue.contract(authorization, org_id, payload.contract_id)
    linked = await service.link_contract(session, org_id, work_unit, payload, contract, actor_user_id=actor.user_id)
    await session.commit()
    response.headers["ETag"] = f'"{linked.version}"'
    return await names(linked)


@router.patch(
    "/work-units/{work_unit_id}/attribute-categories/{category_key}",
    response_model=WorkUnitResponse,
    dependencies=[CAN_WRITE, IN_VIEW, SHOW_PRICE],
)
async def update_work_unit_category_attributes(
    names: NameUsers,
    work_unit_id: uuid.UUID,
    category_key: str,
    payload: WorkUnitCategoryAttributesUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    people: People,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> WorkUnitResponse:
    """Save one detail category card's fields on a project without touching other categories (PD-2)."""
    category_ctx = await prefetch_category_context(people, org_id)
    work_unit = await service.update_work_unit_category_attributes(
        session,
        org_id,
        work_unit_id,
        category_key,
        payload,
        if_match,
        people,
        actor_user_id=actor.user_id,
        category_ctx=category_ctx,
    )
    await session.commit()
    response.headers["ETag"] = f'"{work_unit.version}"'
    return await names(work_unit)


@router.post("/work-units/{work_unit_id}/status", response_model=WorkUnitResponse, dependencies=[CAN_WRITE, IN_VIEW, SHOW_PRICE])
async def change_work_unit_status(
    names: NameUsers,
    work_unit_id: uuid.UUID,
    payload: WorkUnitStatusChange,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> WorkUnitResponse:
    """Change a work unit's status."""
    work_unit = await service.change_work_unit_status(session, org_id, user_id, work_unit_id, payload, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{work_unit.version}"'
    return await names(work_unit)


@router.get("/work-units/{work_unit_id}/summary", response_model=WorkUnitSummaryResponse, dependencies=[CAN_READ, IN_VIEW, SHOW_PRICE])
async def get_work_unit_summary(
    names: NameUsers,
    work_unit_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> WorkUnitSummaryResponse:
    """Get the work unit dashboard summary."""
    return await names(await service.get_work_unit_summary(session, org_id, work_unit_id))


@router.get("/work-units/{work_unit_id}/periods", response_model=list[PeriodResponse], dependencies=[CAN_READ, IN_VIEW])
async def list_work_unit_periods(
    work_unit_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    limit: int = Query(12, ge=1, le=60),
) -> list[PeriodResponse]:
    """An ongoing project's months, newest first, with how each month's tasks went."""
    return await service.list_work_unit_periods(session, org_id, work_unit_id, limit)


# --- Milestones ----------------------------------------------------------


@router.get("/work-units/{work_unit_id}/milestones", response_model=PageResponse[MilestoneResponse], dependencies=[CAN_READ, IN_VIEW])
async def list_milestones(
    work_unit_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
) -> PageResponse[MilestoneResponse]:
    """List milestones."""
    return await service.list_milestones(session, org_id, work_unit_id, limit, cursor)


@router.get("/work-units/{work_unit_id}/work-packages", response_model=list[WorkPackageResponse], dependencies=[CAN_READ, IN_VIEW])
async def list_work_packages(work_unit_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> list[WorkPackageResponse]:
    """The project's work packages, phase by phase."""
    return await service.list_work_packages(session, org_id, work_unit_id)


@router.patch("/milestones/{milestone_id}", response_model=MilestoneResponse, dependencies=[CAN_WRITE])
async def update_milestone(
    milestone_id: uuid.UUID,
    payload: MilestoneUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> MilestoneResponse:
    """Update milestone dates."""
    milestone = await service.update_milestone(session, org_id, milestone_id, payload, if_match)
    await session.commit()
    return milestone


@router.post("/milestones/{milestone_id}/submit", response_model=MilestoneResponse, dependencies=[CAN_WRITE])
async def submit_milestone(
    milestone_id: uuid.UUID,
    payload: MilestoneSubmit,
    session: DatabaseSession,
    org_id: OrgId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> MilestoneResponse:
    """Submit a milestone for client acceptance."""
    milestone = await service.submit_milestone(session, org_id, milestone_id, payload, if_match)
    await session.commit()
    return milestone


@router.post("/milestones/{milestone_id}/accept", response_model=MilestoneResponse, dependencies=[CAN_WRITE])
async def accept_milestone(
    milestone_id: uuid.UUID,
    payload: MilestoneAccept,
    session: DatabaseSession,
    org_id: OrgId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> MilestoneResponse:
    """Record milestone acceptance."""
    milestone = await service.accept_milestone(session, org_id, milestone_id, payload, if_match)
    await session.commit()
    return milestone


@router.post("/milestones/{milestone_id}/reject", response_model=MilestoneResponse, dependencies=[CAN_WRITE])
async def reject_milestone(
    milestone_id: uuid.UUID,
    payload: MilestoneReject,
    session: DatabaseSession,
    org_id: OrgId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> MilestoneResponse:
    """Record milestone rejection."""
    milestone = await service.reject_milestone(session, org_id, milestone_id, payload, if_match)
    await session.commit()
    return milestone


# --- Risks & change requests ------------------------------------------------


@router.post(
    "/work-units/{work_unit_id}/risks", response_model=RiskResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE, IN_VIEW]
)
async def create_risk(
    names: NameUsers,
    work_unit_id: uuid.UUID,
    payload: RiskCreate,
    session: DatabaseSession,
    org_id: OrgId,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> RiskResponse:
    """Register a risk."""
    risk = await service.create_risk(session, org_id, work_unit_id, payload)
    await session.commit()
    return await names(risk)


@router.post(
    "/work-units/{work_unit_id}/change-requests",
    response_model=ChangeRequestResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE, IN_VIEW],
)
async def create_change_request(
    names: NameUsers,
    work_unit_id: uuid.UUID,
    payload: ChangeRequestCreate,
    session: DatabaseSession,
    org_id: OrgId,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> ChangeRequestResponse:
    """Create a change request."""
    change_request = await service.create_change_request(session, org_id, work_unit_id, payload)
    await session.commit()
    return await names(change_request)


@router.post("/change-requests/{change_request_id}/submit", response_model=ChangeRequestResponse, dependencies=[CAN_WRITE])
async def submit_change_request(
    names: NameUsers,
    change_request_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> ChangeRequestResponse:
    """Submit a change request for approval."""
    change_request = await service.submit_change_request(session, org_id, change_request_id, if_match)
    await session.commit()
    return await names(change_request)


# --- Members & progress ------------------------------------------------------


@router.put("/work-units/{work_unit_id}/members", response_model=WorkUnitResponse, dependencies=[CAN_WRITE, IN_VIEW, SHOW_PRICE])
async def replace_members(
    names: NameUsers,
    work_unit_id: uuid.UUID,
    payload: MembersReplace,
    session: DatabaseSession,
    org_id: OrgId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> WorkUnitResponse:
    """Replace the work unit team."""
    work_unit = await service.replace_members(session, org_id, work_unit_id, payload, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{work_unit.version}"'
    return await names(work_unit)


@router.get("/work-units/{work_unit_id}/progress", response_model=ProgressResponse, dependencies=[CAN_READ, IN_VIEW])
async def get_progress(
    work_unit_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> ProgressResponse:
    """Get progress and health trend."""
    return await service.get_progress(session, org_id, work_unit_id)


# --- Setup: project types and templates ---------------------------------------


@router.post(
    "/work-unit-types", response_model=WorkUnitTypeResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE_TEMPLATES],
)
async def create_work_unit_type(
    payload: WorkUnitTypeCreate, session: DatabaseSession, org_id: OrgId
) -> WorkUnitTypeResponse:
    """Add a project type of the organization's own."""
    unit_type = await service.create_work_unit_type(session, org_id, payload)
    await session.commit()
    return unit_type


@router.patch("/work-unit-types/{type_id}", response_model=WorkUnitTypeResponse, dependencies=[CAN_MANAGE_TEMPLATES])
async def update_work_unit_type(
    type_id: uuid.UUID, payload: WorkUnitTypeUpdate, session: DatabaseSession, org_id: OrgId
) -> WorkUnitTypeResponse:
    """Change one of the organization's project types (built-in types can't be changed)."""
    unit_type = await service.update_work_unit_type(session, org_id, type_id, payload)
    await session.commit()
    return unit_type


@router.post(
    "/templates", response_model=WorkTemplateResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE_TEMPLATES],
)
async def create_template(payload: WorkTemplateCreate, session: DatabaseSession, org_id: OrgId) -> WorkTemplateResponse:
    """Add a project template; its content goes in versions."""
    template = await service.create_template(session, org_id, payload)
    await session.commit()
    return template


@router.patch("/templates/{template_code}", response_model=WorkTemplateResponse, dependencies=[CAN_MANAGE_TEMPLATES])
async def update_template(
    template_code: str, payload: WorkTemplateUpdate, session: DatabaseSession, org_id: OrgId
) -> WorkTemplateResponse:
    """Rename a project template, give it to another team, or retire it so no new project starts from it."""
    template = await service.update_template(session, org_id, template_code, payload)
    await session.commit()
    return template


@router.get("/templates/{template_id}/deletion-impact", response_model=DeletionImpact, dependencies=[CLIENT_ADMIN])
async def get_template_deletion_impact(
    template_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> DeletionImpact:
    """Preview template versions deleted and projects unlinked if this project template is deleted (client admin only)."""
    return await template_deletion.work_template_deletion_impact(session, org_id, template_id)


@router.delete("/templates/{template_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CLIENT_ADMIN])
async def delete_template(
    template_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
) -> Response:
    """Permanently delete a project template and its versions; projects keep everything (client admin only)."""
    await template_deletion.delete_work_template(session, actor, template_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/templates/{template_code}/versions", response_model=PageResponse[WorkTemplateVersionResponse],
    dependencies=[CAN_READ],
)
async def list_template_versions(
    template_code: str,
    session: DatabaseSession,
    org_id: OrgId,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[WorkTemplateVersionResponse]:
    """A template's versions, newest first."""
    return await service.list_template_versions(session, org_id, template_code, limit, cursor)


# --- Project parts: team, milestones, risks, change requests ---------------------


@router.get("/work-units/{work_unit_id}/members", response_model=list[MemberResponse], dependencies=[CAN_READ, IN_VIEW])
async def list_members(names: NameUsers, work_unit_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> list[MemberResponse]:
    """The work unit's team."""
    return await names(await service.list_members(session, org_id, work_unit_id))


@router.get("/work-units/{work_unit_id}/team", response_model=list[TeamMemberResponse], dependencies=[CAN_READ, IN_VIEW])
async def list_team(names: NameUsers, work_unit_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> list[TeamMemberResponse]:
    """The project's team: its manager, people added by hand, and everyone with a task of the
    project, each with what they did in it (tasks, hours, reviews)."""
    return await names(await service.list_team(session, org_id, work_unit_id))


@router.post(
    "/work-units/{work_unit_id}/milestones", response_model=MilestoneResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE, IN_VIEW],
)
async def create_milestone(
    work_unit_id: uuid.UUID, payload: MilestoneCreate, session: DatabaseSession, org_id: OrgId
) -> MilestoneResponse:
    """Add a milestone after the existing ones."""
    milestone = await service.create_milestone(session, org_id, work_unit_id, payload)
    await session.commit()
    return milestone


@router.get("/work-units/{work_unit_id}/risks", response_model=PageResponse[RiskResponse], dependencies=[CAN_READ, IN_VIEW])
async def list_risks(
    names: NameUsers,
    work_unit_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[RiskResponse]:
    """The risk register, highest score first."""
    return await names(await service.list_risks(session, org_id, work_unit_id, limit, cursor))


@router.patch("/risks/{risk_id}", response_model=RiskResponse, dependencies=[CAN_WRITE])
async def update_risk(names: NameUsers, risk_id: uuid.UUID, payload: RiskUpdate, session: DatabaseSession, org_id: OrgId) -> RiskResponse:
    """Re-assess, re-assign or close a risk."""
    risk = await service.update_risk(session, org_id, risk_id, payload)
    await session.commit()
    return await names(risk)


@router.get(
    "/work-units/{work_unit_id}/change-requests", response_model=PageResponse[ChangeRequestResponse],
    dependencies=[CAN_READ, IN_VIEW],
)
async def list_change_requests(
    names: NameUsers,
    work_unit_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[ChangeRequestResponse]:
    """The work unit's change requests, by number."""
    return await names(await service.list_change_requests(session, org_id, work_unit_id, limit, cursor))


@router.get("/change-requests", response_model=PageResponse[ChangeRequestResponse], dependencies=[CAN_DECIDE_CHANGES])
async def list_change_requests_across_projects(
    names: NameUsers,
    session: DatabaseSession,
    actor: CurrentActor,
    status_: Optional[str] = Query(None, alias="status", description="e.g. submitted: waiting for a decision"),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[ChangeRequestResponse]:
    """
    Change requests of every project the caller may see, each with its project: for whoever may
    approve them (the same permission as approving).
    """
    view = await project_view(session, actor)
    return await names(
        await service.list_change_requests_across_projects(session, actor.organization_id, view, status_, limit, cursor)
    )


@router.post(
    "/change-requests/{change_request_id}/approve", response_model=ChangeRequestResponse,
    dependencies=[CAN_DECIDE_CHANGES],
)
async def approve_change_request(
    names: NameUsers,
    change_request_id: uuid.UUID,
    payload: ChangeRequestApprove,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> ChangeRequestResponse:
    """Approve a submitted change request with the decided impact: the due date moves and the budget grows."""
    change_request = await service.approve_change_request(session, org_id, user_id, change_request_id, payload, if_match)
    await session.commit()
    return await names(change_request)


@router.post(
    "/change-requests/{change_request_id}/reject", response_model=ChangeRequestResponse,
    dependencies=[CAN_DECIDE_CHANGES],
)
async def reject_change_request(
    names: NameUsers,
    change_request_id: uuid.UUID,
    payload: ChangeRequestReject,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> ChangeRequestResponse:
    """Reject a submitted change request, with the reason."""
    change_request = await service.reject_change_request(session, org_id, user_id, change_request_id, payload.reason, if_match)
    await session.commit()
    return await names(change_request)


# --- Setting a project up from its team's template (T5) -------------------------------------

CAN_INSTALL_TEMPLATE = Depends(require_permission(permissions.WORK_UNIT_INSTALL_TEMPLATE))


@router.post(
    "/work-units/{work_unit_id}/template-installs/preview", response_model=InstallPreview,
    dependencies=[CAN_INSTALL_TEMPLATE, CAN_READ],
)
async def preview_template_install(
    names: NameUsers, work_unit_id: uuid.UUID, payload: TemplateChoice, session: DatabaseSession, actor: CurrentActor, people: People
) -> InstallPreview:
    """What installing the template would make: milestones, stages and tasks with their dates and suggested people. Saves nothing."""
    return await names(await installs.preview_install(session, actor, people, work_unit_id, payload))


@router.post(
    "/work-units/{work_unit_id}/template-installs", response_model=ProjectPlan, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_INSTALL_TEMPLATE, CAN_READ],
)
async def install_template(
    names: NameUsers, work_unit_id: uuid.UUID, payload: TemplateInstall, session: DatabaseSession, actor: CurrentActor, people: People
) -> ProjectPlan:
    """Install the template once, with the team head's people and dates: the project's milestones, stage boards and tasks."""
    plan = await installs.install_template(session, actor, people, work_unit_id, payload)
    await session.commit()
    return await names(plan)


@router.get("/work-units/{work_unit_id}/plan", response_model=ProjectPlan, dependencies=[CAN_READ])
async def get_project_plan(
    names: NameUsers, work_unit_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor, people: People
) -> ProjectPlan:
    """The project's milestones with their progress, each with its board of stages and task cards."""
    return await names(await installs.project_plan(session, actor, people, work_unit_id))


@router.post(
    "/work-units/{work_unit_id}/budgets",
    status_code=status.HTTP_410_GONE,
    dependencies=[CAN_WRITE],
    summary="Retired: project budgets live in Management (C7)",
)
@router.post(
    "/work-units/{work_unit_id}/budget",
    status_code=status.HTTP_410_GONE,
    dependencies=[CAN_WRITE],
    summary="Retired: project budgets live in Management (C7)",
)
@router.post(
    "/work-budgets",
    status_code=status.HTTP_410_GONE,
    dependencies=[CAN_WRITE],
    summary="Retired: project budgets live in Management (C7)",
)
async def create_work_budget_retired(work_unit_id: Optional[uuid.UUID] = None) -> None:
    """Delivery no longer accepts WorkBudget creation; point callers to Management `/api/management/v1/budgets`."""
    raise WorkBudgetsMovedError()
