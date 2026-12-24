from datetime import date, datetime
from typing import Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field


class RoleRef(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str


class OrgUnitRef(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str


class VerticalRef(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str


class UserRef(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    avatar_url: Optional[str] = None


class RoleCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., pattern=r"^[A-Za-z0-9_\-]+$", description="Unique per organization. Letters, digits, underscores, dash.")
    name: str = Field(..., min_length=1, max_length=255)
    permissions: list[str] = Field(default_factory=list)


class RolePermissionsReplace(BaseModel):
    model_config = ConfigDict(extra="forbid")

    permissions: list[str] = Field(..., description="Array of permission codes")


class RoleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    is_system: bool
    assignable_by_people: bool = True
    permissions: list[str] = Field(default_factory=list)
    version: int = 1


class PermissionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    service: str
    description: Optional[str] = None


class RoleAssignmentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID
    role_id: uuid.UUID
    scope_unit_id: Optional[uuid.UUID] = Field(None, description="Omit for organization-wide scope")
    scope_vertical_id: Optional[uuid.UUID] = Field(
        None,
        description="Deprecated (C1.2): vertical-scoped role assignments are no longer allowed and return 422.",
    )
    self_only: bool = False
    valid_to: Optional[datetime] = Field(None, description="Optional expiry for temporary access")
    reason: str = Field(..., min_length=1)


class RoleAssignmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    user: UserRef
    role: RoleRef
    scope_unit: Optional[OrgUnitRef] = None
    scope_vertical: Optional[VerticalRef] = None
    self_only: bool
    valid_from: datetime
    valid_to: Optional[datetime] = None
    granted_by: Optional[UserRef] = None
    source: Optional[str] = None  # "people": it comes from the person's post and is changed there, not under Users


class GrantItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    permission: str
    scope_path: Optional[str] = None
    vertical_id: Optional[uuid.UUID] = None
    self_only: bool = False


class ActorResponse(BaseModel):
    """The caller of another service, resolved from their access token (internal)."""

    user_id: uuid.UUID
    organization_id: uuid.UUID
    user_type: str
    name: str
    is_superuser: bool
    # Permission codes held in at least one scope; client admins hold the full catalog.
    permissions: list[str]
    # Of those, the codes held only for the user's own records (every grant is "own records
    # only"): services limit what they show under them to records the user owns or works on.
    own_records_only: list[str] = Field(default_factory=list)
    # Only with `with_units=true`. The codes held within units and never company-wide, each
    # with every unit its grants cover (the granted units and all below them). A code missing
    # here is held company-wide, or only for the user's own records.
    unit_scopes: Optional[dict[str, list[uuid.UUID]]] = None
    # Only with `with_units=true`: the units the user belongs to (their home unit and current
    # extra teams, each with every unit above it), so a service can show them their teams' work.
    member_unit_ids: Optional[list[uuid.UUID]] = None


class GrantsResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    user_id: uuid.UUID
    organization_id: uuid.UUID
    user_type: Optional[str] = None
    name: Optional[str] = None
    is_superuser: bool = False
    grants: list[GrantItem]
    own_records_only: list[str] = Field(default_factory=list)
    unit_scopes: Optional[dict[str, list[uuid.UUID]]] = None
    member_unit_ids: Optional[list[uuid.UUID]] = None
    computed_at: datetime
    ttl_seconds: int = 300


class PersonRef(BaseModel):
    id: uuid.UUID
    name: str


class UnitHead(BaseModel):
    unit_id: uuid.UUID
    name: str
    # Who heads the unit, when someone active does.
    head_user_id: Optional[uuid.UUID] = None


class UnitRefInternal(BaseModel):
    """An org unit as other services check it: is it this organization's, and is it active."""

    id: uuid.UUID
    code: str
    name: str
    unit_type: Optional[str] = None
    status: str
    path: Optional[str] = None


class UnitsResponse(BaseModel):
    """Some org units of one organization (internal)."""

    data: list[UnitRefInternal]


class UnitHeadsResponse(BaseModel):
    """A unit and each unit above it, nearest first, with who heads each (internal)."""

    data: list[UnitHead]


class PeopleResponse(BaseModel):
    """Active people of an organization, or of one of its units (internal)."""

    data: list[PersonRef]
    # More people matched than one answer carries; the caller should narrow its question.
    has_more: bool = False


class ActivePerson(PersonRef):
    # The person's home unit (revenue sends a quotation to the head of its owner's unit)
    # and direct reporting manager (delivery resolves "manager_of" rules and My team view).
    home_unit_id: Optional[uuid.UUID] = None
    manager_user_id: Optional[uuid.UUID] = None


class ActivePeopleResponse(BaseModel):
    """Active people of an organization, or of one of its units, with their home units (internal)."""

    data: list[ActivePerson]
    has_more: bool = False


class StaffPeopleResponse(BaseModel):
    """A page of active staff users (client admins included, non-staff excluded) and expanded unit ids (internal)."""

    data: list[PersonRef]
    has_more: bool = False
    expanded_unit_ids: list[uuid.UUID] = Field(default_factory=list)


class PersonByEmail(BaseModel):
    id: uuid.UUID
    name: str
    email: str


class PeopleByEmailResponse(BaseModel):
    """Active people of an organization found by their emails (internal: revenue's lead import names owners so)."""

    data: list[PersonByEmail]


class PersonContact(BaseModel):
    """How to reach one active user: communication addresses email, SMS and WhatsApp with it."""

    id: uuid.UUID
    name: str
    email: str
    phone: Optional[str] = None
    user_type: str


class PeopleContactsResponse(BaseModel):
    """Contact details of some active users of an organization, any type, client admins included (internal)."""

    data: list[PersonContact]


class EmployeeRole(BaseModel):
    """A role preset applied to the user (hand-granted ones; the access People adds for a job is not a role of theirs)."""

    code: str
    name: str


class EmployeeRef(BaseModel):
    """An active employee-type user, with what another service needs to give them a record of its own."""

    id: uuid.UUID
    name: str
    email: str
    phone: Optional[str] = None
    employee_code: Optional[str] = None
    manager_user_id: Optional[uuid.UUID] = None
    home_unit_id: Optional[uuid.UUID] = None
    date_of_joining: Optional[date] = None
    invitation_accepted_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    # In the order they were applied, so the first is the user's main role.
    roles: list[EmployeeRole] = []


class EmployeesResponse(BaseModel):
    """A page of an organization's active employee users (internal)."""

    data: list[EmployeeRef]
    has_more: bool = False


class OrganizationVerticalScopeCount(BaseModel):
    organization_id: uuid.UUID
    count: int


class VerticalScopedRoleAssignmentsReport(BaseModel):
    """Count of legacy role assignments scoped by vertical (C1.2)."""

    total: int
    by_organization: list[OrganizationVerticalScopeCount] = Field(default_factory=list)
