from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from database.session import get_db_session
from dependencies import get_actor, require_permission, verify_internal_caller
from exceptions import PreconditionRequiredError
from schemas.common import PaginatedResponse
from schemas.rbac import (
    ActorResponse,
    EmployeesResponse,
    GrantsResponse,
    PeopleByEmailResponse,
    ActivePeopleResponse,
    PeopleContactsResponse,
    PeopleResponse,
    PermissionResponse,
    RoleAssignmentCreate,
    RoleAssignmentResponse,
    RoleCreate,
    RolePermissionsReplace,
    RoleResponse,
    StaffPeopleResponse,
    UnitHeadsResponse,
    UnitsResponse,
    VerticalScopedRoleAssignmentsReport,
)
from services import access_audit
from services.access_control import Actor
from services.employee_directory import active_employees
from services.auth_cache import auth_cache
from services.rbac_service import rbac_service
from services.unit_members import (
    people_contacts,
    NAMES_LIMIT,
    active_people,
    org_units,
    org_units_by_code,
    people_by_email,
    people_names,
    staff_people,
    unit_heads,
    units_at_or_below,
    units_belonged_to,
)
from services.work_calendars import work_calendars
from services.active_organizations import active_organizations
from schemas.calendar import WorkCalendarsResponse
from schemas.organization import ActiveOrganizationsResponse
from schemas.vertical import FormFieldsResponse
from services.vertical_service import vertical_service

# The most people one /internal/people answer carries.
PEOPLE_LIMIT = 1000
# The most employees one /internal/people/employees page carries.
EMPLOYEES_PAGE_LIMIT = 100
# The most staff users one /internal/people/staff page carries.
STAFF_PAGE_LIMIT = 500

roles_router = APIRouter()
permissions_router = APIRouter()
role_assignments_router = APIRouter()
internal_router = APIRouter()


# ---------------------------------------------------------------------------
# Roles Endpoints
# ---------------------------------------------------------------------------

@roles_router.get(
    "",
    response_model=PaginatedResponse[RoleResponse],
    status_code=status.HTTP_200_OK,
    summary="List roles",
)
async def list_roles(
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None, description="Opaque pagination cursor"),
    sort: Optional[str] = Query(None, description="Comma-separated fields, - for descending"),
    actor: Actor = Depends(require_permission("identity.role.read")),
    db: AsyncSession = Depends(get_db_session),
) -> PaginatedResponse[RoleResponse]:
    return await rbac_service.list_roles(
        session=db,
        organization_id=actor.organization_id,
        limit=limit,
        cursor=cursor,
        sort=sort,
    )


@roles_router.post(
    "",
    response_model=RoleResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a custom role",
)
async def create_role(
    body: RoleCreate,
    response: Response,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    actor: Actor = Depends(require_permission("identity.role.create")),
    db: AsyncSession = Depends(get_db_session),
) -> RoleResponse:
    role = await rbac_service.create_role(
        session=db,
        organization_id=actor.organization_id,
        data=body,
        actor=actor,
    )
    access_audit.role_created(actor, role.id, role.code, role.name, role.permissions)
    response.headers["Location"] = f"/api/identity/v1/roles/{role.id}"
    return role


@roles_router.put(
    "/{role_id}/permissions",
    response_model=RoleResponse,
    status_code=status.HTTP_200_OK,
    summary="Replace a role's permissions",
)
async def replace_role_permissions(
    role_id: uuid.UUID,
    body: RolePermissionsReplace,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
    actor: Actor = Depends(require_permission("identity.role.update")),
    db: AsyncSession = Depends(get_db_session),
) -> RoleResponse:
    if not if_match:
        raise PreconditionRequiredError("If-Match header with ETag version is required to replace permissions")

    role = await rbac_service.replace_role_permissions(
        session=db,
        organization_id=actor.organization_id,
        role_id=role_id,
        data=body,
        if_match=if_match,
        actor=actor,
    )
    return role


# ---------------------------------------------------------------------------
# Permissions Endpoints
# ---------------------------------------------------------------------------

@permissions_router.get(
    "",
    response_model=PaginatedResponse[PermissionResponse],
    status_code=status.HTTP_200_OK,
    summary="List the permission catalog",
)
async def list_permissions(
    service: Optional[str] = Query(None, description="Filter by owning service"),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None, description="Opaque pagination cursor"),
    sort: Optional[str] = Query(None, description="Comma-separated fields, - for descending"),
    actor: Actor = Depends(require_permission("identity.role.read")),
    db: AsyncSession = Depends(get_db_session),
) -> PaginatedResponse[PermissionResponse]:
    return await rbac_service.list_permissions(
        session=db,
        service=service,
        limit=limit,
        cursor=cursor,
        sort=sort,
    )


# ---------------------------------------------------------------------------
# Role Assignments Endpoints
# ---------------------------------------------------------------------------

@role_assignments_router.get(
    "",
    response_model=PaginatedResponse[RoleAssignmentResponse],
    status_code=status.HTTP_200_OK,
    summary="List role assignments",
)
async def list_role_assignments(
    user_id: Optional[uuid.UUID] = Query(None, description="Filter by user id"),
    scope_unit_id: Optional[uuid.UUID] = Query(None, description="Filter by scope unit id"),
    active: Optional[bool] = Query(None, description="Filter active assignments"),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None, description="Opaque pagination cursor"),
    sort: Optional[str] = Query(None, description="Comma-separated fields, - for descending"),
    actor: Actor = Depends(require_permission("identity.role_assignment.read")),
    db: AsyncSession = Depends(get_db_session),
) -> PaginatedResponse[RoleAssignmentResponse]:
    return await rbac_service.list_role_assignments(
        session=db,
        organization_id=actor.organization_id,
        user_id=user_id,
        scope_unit_id=scope_unit_id,
        active=active,
        limit=limit,
        cursor=cursor,
        sort=sort,
    )


@role_assignments_router.post(
    "",
    response_model=RoleAssignmentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Grant a role within a scope",
)
async def create_role_assignment(
    body: RoleAssignmentCreate,
    response: Response,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    actor: Actor = Depends(require_permission("identity.role_assignment.create")),
    db: AsyncSession = Depends(get_db_session),
) -> RoleAssignmentResponse:
    assignment = await rbac_service.create_role_assignment(session=db, actor=actor, data=body)
    response.headers["Location"] = f"/api/identity/v1/role-assignments/{assignment.id}"
    return assignment


@role_assignments_router.delete(
    "/{assignment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke a role assignment",
)
async def revoke_role_assignment(
    assignment_id: uuid.UUID,
    reason: str = Query(..., description="Recorded in the audit trail"),
    actor: Actor = Depends(require_permission("identity.role_assignment.delete")),
    db: AsyncSession = Depends(get_db_session),
) -> None:
    await rbac_service.revoke_role_assignment(
        session=db, actor=actor, assignment_id=assignment_id, reason=reason
    )


# ---------------------------------------------------------------------------
# Internal Grants Endpoint (Service-to-service)
# ---------------------------------------------------------------------------

@internal_router.get(
    "/authz/grants",
    response_model=GrantsResponse,
    status_code=status.HTTP_200_OK,
    summary="Get effective grants for a user (internal)",
)
async def get_effective_grants(
    user_id: uuid.UUID = Query(..., description="User ID to compute grants for"),
    organization_id: Optional[uuid.UUID] = Query(None, description="Target organization (enforces membership / client ownership)"),
    with_units: bool = Query(False, description="Include unit_scopes and member_unit_ids for unit-scoped services"),
    x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token"),
    db: AsyncSession = Depends(get_db_session),
) -> GrantsResponse:
    verify_internal_caller(x_fbos_internal_token)
    return await rbac_service.get_effective_grants(
        session=db, user_id=user_id, organization_id=organization_id, with_units=with_units
    )


@internal_router.get(
    "/authz/actor",
    response_model=ActorResponse,
    status_code=status.HTTP_200_OK,
    summary="Resolve the caller of another service (internal)",
)
async def resolve_actor(
    with_units: bool = Query(
        False, description="Also name the units each code covers and the units the user belongs to (two extra queries)"
    ),
    x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token"),
    actor: Actor = Depends(get_actor),
    db: AsyncSession = Depends(get_db_session),
) -> ActorResponse:
    """
    Other services forward the user's `Authorization` and `X-Organization-Id` headers here
    instead of trusting them: this runs the same checks as identity's own endpoints (token,
    revoked session, client lock, active user, organization within the client) and returns
    the organization the request acts in with the user's permission codes.
    """
    verify_internal_caller(x_fbos_internal_token)
    own_records_only: list[str] = []
    if actor.is_superuser:
        permissions = await _permission_catalog(db)
    else:
        permissions = sorted({grant.permission for grant in actor.grants})
        # One grant beyond the user's own records (a unit or the whole company) lifts the limit.
        own_records_only = [code for code in permissions if all(g.self_only for g in actor.grants_for(code))]
    response = ActorResponse(
        user_id=actor.user_id,
        organization_id=actor.organization_id,
        user_type=actor.user_type,
        name=actor.name,
        is_superuser=actor.is_superuser,
        permissions=permissions,
        own_records_only=own_records_only,
    )
    if with_units:
        response.unit_scopes = await _unit_scopes(db, actor)
        response.member_unit_ids = await units_belonged_to(db, actor.organization_id, actor.user_id)
    return response


async def _unit_scopes(db: AsyncSession, actor: Actor) -> dict[str, list[uuid.UUID]]:
    """The codes held within units and never company-wide, each with every unit it covers."""
    if actor.is_superuser:
        return {}
    paths_by_code: dict[str, set[str]] = {}
    for code in {grant.permission for grant in actor.grants}:
        grants = actor.grants_for(code)
        if any(g.scope_path is None and not g.self_only for g in grants):
            continue  # company-wide
        unit_paths = {g.scope_path for g in grants if g.scope_path is not None and not g.self_only}
        if unit_paths:
            paths_by_code[code] = unit_paths
    covered = await units_at_or_below(db, actor.organization_id, set().union(*paths_by_code.values()))
    return {
        code: sorted({unit_id for path in paths for unit_id in covered[path]}, key=str)
        for code, paths in sorted(paths_by_code.items())
    }


@internal_router.get(
    "/people",
    response_model=ActivePeopleResponse,
    status_code=status.HTTP_200_OK,
    summary="Active people of an organization, or of one of its units (internal)",
)
async def list_people(
    organization_id: uuid.UUID = Query(..., description="The organization the caller acts in"),
    unit_id: Optional[uuid.UUID] = Query(
        None, description="Only people who work in this unit or below it (home unit, or a current extra team membership)"
    ),
    user_id: Optional[uuid.UUID] = Query(None, description="Only this person: answers whether they qualify"),
    permission: Optional[str] = Query(
        None, max_length=200, description="Only people who hold this permission code, in any scope (revenue: who may take a lead)"
    ),
    x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token"),
    db: AsyncSession = Depends(get_db_session),
) -> ActivePeopleResponse:
    """
    Other services ask who may be given work in a unit (delivery) or who holds a permission
    (revenue hands leads only to people who may work them), and whether one person may.
    The caller already checked the signed-in user's permission; this answers ids and names only.
    """
    verify_internal_caller(x_fbos_internal_token)
    return await active_people(db, organization_id, unit_id, user_id, PEOPLE_LIMIT, permission)


@internal_router.get(
    "/people/staff",
    response_model=StaffPeopleResponse,
    status_code=status.HTTP_200_OK,
    summary="Paged active staff users of an organization, optionally within units (internal)",
)
async def list_staff_people(
    organization_id: uuid.UUID = Query(..., description="The organization the caller acts in"),
    unit_id: Optional[list[uuid.UUID]] = Query(
        None, max_length=500, description="Only staff belonging to any of these units or below them"
    ),
    limit: int = Query(200, ge=1, le=STAFF_PAGE_LIMIT),
    offset: int = Query(0, ge=0),
    x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token"),
    db: AsyncSession = Depends(get_db_session),
) -> StaffPeopleResponse:
    """
    Communication resolves announcement audiences from this: active employees, contractors and
    client admins (never customer portal users or platform operators), paged with no hard cap.
    When units are given, their descendants are included and returned as `expanded_unit_ids`.
    """
    verify_internal_caller(x_fbos_internal_token)
    return await staff_people(db, organization_id, unit_id or [], limit, offset)


@internal_router.get(
    "/people/names",
    response_model=PeopleResponse,
    status_code=status.HTTP_200_OK,
    summary="Names of some users of an organization, active or not (internal)",
)
async def list_people_names(
    organization_id: uuid.UUID = Query(..., description="The organization the caller acts in"),
    user_id: list[uuid.UUID] = Query(..., description=f"The users to name (at most {NAMES_LIMIT})"),
    x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token"),
    db: AsyncSession = Depends(get_db_session),
) -> PeopleResponse:
    """
    Other services (delivery) name the people on records they return: who created a task, who
    does and who checks it. Only users of `organization_id` are named; ids and names only.
    """
    verify_internal_caller(x_fbos_internal_token)
    return await people_names(db, organization_id, user_id)


@internal_router.get(
    "/people/contacts",
    response_model=PeopleContactsResponse,
    status_code=status.HTTP_200_OK,
    summary="Name, email and phone of some active users of an organization (internal)",
)
async def list_people_contacts(
    organization_id: uuid.UUID = Query(..., description="The organization the users belong to"),
    user_id: list[uuid.UUID] = Query(default_factory=list, description=f"The users to look up (at most {NAMES_LIMIT})"),
    admins: bool = Query(False, description="Also answer the organization's admins: client admins and holders of the admin role"),
    x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token"),
    db: AsyncSession = Depends(get_db_session),
) -> PeopleContactsResponse:
    """
    Communication addresses a notification by email, SMS or WhatsApp from this. Unlike
    `/people/employees` it answers every active user type, client admins too. Only users of
    `organization_id` are answered, and only with what is needed to reach them.
    """
    verify_internal_caller(x_fbos_internal_token)
    if not user_id and not admins:
        raise HTTPException(status_code=422, detail="Give at least one user_id, or admins=true")
    return await people_contacts(db, organization_id, user_id, admins)


@internal_router.get(
    "/people/by-email",
    response_model=PeopleByEmailResponse,
    status_code=status.HTTP_200_OK,
    summary="Active people of an organization found by email (internal)",
)
async def list_people_by_email(
    organization_id: uuid.UUID = Query(..., description="The organization the caller acts in"),
    email: list[str] = Query(..., description=f"The emails to look up, any case (at most {NAMES_LIMIT})"),
    permission: Optional[str] = Query(None, max_length=200, description="Only people who hold this permission code, in any scope"),
    x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token"),
    db: AsyncSession = Depends(get_db_session),
) -> PeopleByEmailResponse:
    """
    Revenue's lead import names each lead's owner by email: which of these emails belong to
    active people of `organization_id` (who may work leads, with `permission`). The caller
    already checked the signed-in user's permission.
    """
    verify_internal_caller(x_fbos_internal_token)
    return await people_by_email(db, organization_id, email, permission)


@internal_router.get(
    "/people/employees",
    response_model=EmployeesResponse,
    status_code=status.HTTP_200_OK,
    summary="Active employee users of an organization, with contact and placement details (internal)",
)
async def list_employees(
    organization_id: uuid.UUID = Query(..., description="The organization the caller acts in"),
    search: Optional[str] = Query(None, description="Matches name, email or employee code"),
    user_id: Optional[list[uuid.UUID]] = Query(None, description="Only these users: answers which of them qualify"),
    limit: int = Query(50, ge=1, le=EMPLOYEES_PAGE_LIMIT),
    offset: int = Query(0, ge=0),
    x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token"),
    db: AsyncSession = Depends(get_db_session),
) -> EmployeesResponse:
    """
    People (HR) asks who it may create employee records for. The caller already checked the
    signed-in user's permission; only active users of type `employee` are ever answered.
    """
    verify_internal_caller(x_fbos_internal_token)
    return await active_employees(db, organization_id, search, user_id, limit, offset)


@internal_router.get(
    "/unit-heads",
    response_model=UnitHeadsResponse,
    status_code=status.HTTP_200_OK,
    summary="A unit and the units above it, with their heads (internal)",
)
async def list_unit_heads(
    organization_id: uuid.UUID = Query(..., description="The organization the unit belongs to"),
    unit_id: uuid.UUID = Query(..., description="The unit whose heads to name, nearest first"),
    x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token"),
    db: AsyncSession = Depends(get_db_session),
) -> UnitHeadsResponse:
    """Other services (delivery) ask whom to tell about a team's work, and whom to escalate to above it."""
    verify_internal_caller(x_fbos_internal_token)
    return await unit_heads(db, organization_id, unit_id)


@internal_router.get(
    "/work-calendars",
    response_model=WorkCalendarsResponse,
    status_code=status.HTTP_200_OK,
    summary="Which working calendar each unit of an organization follows (internal)",
)
async def list_work_calendars(
    organization_id: uuid.UUID = Query(..., description="The organization whose calendars to name"),
    x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token"),
    db: AsyncSession = Depends(get_db_session),
) -> WorkCalendarsResponse:
    """Other services (delivery) count working time with these: time limits in working hours."""
    verify_internal_caller(x_fbos_internal_token)
    return await work_calendars(db, organization_id)


@internal_router.get(
    "/org-units",
    response_model=UnitsResponse,
    status_code=status.HTTP_200_OK,
    summary="Some org units of an organization, with their status (internal)",
)
async def list_org_units_internal(
    organization_id: uuid.UUID = Query(..., description="The organization the caller acts in"),
    unit_id: list[uuid.UUID] = Query(..., description=f"The units to look up (at most {NAMES_LIMIT})"),
    x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token"),
    db: AsyncSession = Depends(get_db_session),
) -> UnitsResponse:
    """
    Other services (delivery) check that units they are told to use are this organization's
    and active, e.g. the teams a workflow template's stages are mapped to. Units of other
    organizations are left out.
    """
    verify_internal_caller(x_fbos_internal_token)
    return await org_units(db, organization_id, unit_id)


@internal_router.get(
    "/org-units/by-code",
    response_model=UnitsResponse,
    status_code=status.HTTP_200_OK,
    summary="Org units of an organization looked up by code (internal)",
)
async def list_org_units_by_code_internal(
    organization_id: uuid.UUID = Query(..., description="The organization the caller acts in"),
    code: list[str] = Query(..., description=f"The unit codes to look up, any case (at most {NAMES_LIMIT})"),
    x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token"),
    db: AsyncSession = Depends(get_db_session),
) -> UnitsResponse:
    """Delivery checks imported projects' owning_unit_code against active organization units."""
    verify_internal_caller(x_fbos_internal_token)
    return await org_units_by_code(db, organization_id, code)


@internal_router.get(
    "/organizations",
    response_model=ActiveOrganizationsResponse,
    status_code=status.HTTP_200_OK,
    summary="Every active organization of every active client (internal)",
)
async def list_active_organizations(
    x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token"),
    db: AsyncSession = Depends(get_db_session),
) -> ActiveOrganizationsResponse:
    """For jobs that run per company with no one signed in (the gateway's nightly snapshots)."""
    verify_internal_caller(x_fbos_internal_token)
    return ActiveOrganizationsResponse(data=await active_organizations(db))


@internal_router.get(
    "/forms/{object_type}",
    response_model=FormFieldsResponse,
    status_code=status.HTTP_200_OK,
    summary="Live custom field categories and fields of a form for an organization (internal)",
)
async def get_form_fields_internal(
    object_type: str,
    organization_id: uuid.UUID = Query(..., description="Target organization"),
    x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token"),
    db: AsyncSession = Depends(get_db_session),
) -> FormFieldsResponse:
    verify_internal_caller(x_fbos_internal_token)
    return await vertical_service.get_form_fields(
        session=db, organization_id=organization_id, object_type=object_type
    )


@internal_router.get(
    "/role-assignments/vertical-scoped-count",
    response_model=VerticalScopedRoleAssignmentsReport,
    status_code=status.HTTP_200_OK,
    summary="Count legacy vertical-scoped role assignments (internal)",
)
async def get_vertical_scoped_role_assignments_count(
    organization_id: Optional[uuid.UUID] = Query(None, description="Optional organization to scope the count to"),
    x_fbos_internal_token: Optional[str] = Header(None, alias="X-FBOS-Internal-Token"),
    db: AsyncSession = Depends(get_db_session),
) -> VerticalScopedRoleAssignmentsReport:
    """Reports legacy vertical-scoped role assignments ahead of future C1.7 column removal."""
    verify_internal_caller(x_fbos_internal_token)
    return await rbac_service.count_vertical_scoped_assignments(db, organization_id=organization_id)


async def _permission_catalog(db: AsyncSession) -> list[str]:
    """Every permission code (what a client admin holds); it only changes with a deploy."""
    epoch, cached = await auth_cache.permission_codes()
    if cached is not None:
        return cached
    codes = await rbac_service.list_permission_codes(session=db)
    await auth_cache.remember_permission_codes(epoch, codes)
    return codes
