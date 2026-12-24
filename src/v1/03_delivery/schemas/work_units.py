import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_serializer, model_validator

from schemas.common import ClientRef, Money, PastDate, UnitRef, UserRef, VerticalRef
from schemas.price_visibility import price_visible
from schemas.stakeholder_lesson import LessonCreate
from schemas.template_structure import TemplateStructure

WorkUnitStatus = Literal["draft", "planned", "active", "on_hold", "completed", "closed", "cancelled"]
WorkUnitPriority = Literal["low", "medium", "high", "critical"]
WorkUnitHealth = Literal["green", "amber", "red", "unknown"]
MilestoneStatus = Literal["pending", "in_progress", "submitted", "accepted", "rejected", "completed"]
RiskStatus = Literal["open", "mitigating", "closed", "occurred"]
# What the customer agreed to pay before GST, and the GST % on it (a project's own currency).
AgreedPrice = Annotated[Decimal, Field(ge=0, max_digits=15, decimal_places=2)]
AgreedGstPct = Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)]


# --- Work unit types & templates -------------------------------------------


CODE_PATTERN = r"^[A-Za-z0-9_\-]+$"


class WorkUnitTypeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    category: str
    requires_client: bool
    built_in: bool = Field(False, description="Shared by every organization; can't be changed.")


class WorkUnitTypeCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=1, max_length=100, pattern=CODE_PATTERN)
    name: str = Field(..., min_length=1, max_length=255)
    category: str = Field(..., min_length=1, max_length=100)
    requires_client: bool = True


class WorkUnitTypeUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(None, min_length=1, max_length=255)
    category: Optional[str] = Field(None, min_length=1, max_length=100)
    requires_client: Optional[bool] = None


class WorkTemplateCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=1, max_length=100, pattern=CODE_PATTERN)
    name: str = Field(..., min_length=1, max_length=255)
    work_unit_type_code: str
    owning_unit_id: uuid.UUID = Field(..., description="The team that keeps the template and installs it")


class WorkTemplateUpdate(BaseModel):
    """Rename a template, give it to another team, or retire it so no new project uses it."""

    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(None, min_length=1, max_length=255)
    owning_unit_id: Optional[uuid.UUID] = None
    status: Optional[Literal["active", "retired"]] = None


class WorkTemplateResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    work_unit_type_code: str
    owning_unit: Optional[UnitRef] = None
    status: Literal["active", "retired"]
    published_version_no: Optional[int] = None


class WorkTemplateVersionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Milestones → stages → tasks (schemas/template_structure.py); checked as it is saved.
    structure: TemplateStructure = Field(default_factory=TemplateStructure)


class WorkTemplateVersionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    template_code: str
    version_no: int
    status: Literal["draft", "published", "retired"]
    structure: dict = Field(default_factory=dict)
    published_at: Optional[datetime] = None


# --- Work units --------------------------------------------------------


class WorkstreamCreate(BaseModel):
    """
    One department's or team's part of a project: a sub-project run by its own team and manager.
    It shares the project's customer, contract and dates; without a template or type, it is of
    the project's type.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    owning_unit_id: uuid.UUID
    manager_user_id: uuid.UUID
    vertical_id: Optional[uuid.UUID] = None
    template_code: Optional[str] = None
    work_unit_type_code: Optional[str] = None
    objective: Optional[str] = None


class WorkUnitCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template_code: Optional[str] = Field(None, description="Shape the project from a template...")
    template_version_no: Optional[int] = Field(None, description="Defaults to the published version.")
    work_unit_type_code: Optional[str] = Field(None, description="...or start an empty project of this type.")
    name: str = Field(..., min_length=1, max_length=255)
    objective: Optional[str] = None
    owning_unit_id: uuid.UUID
    vertical_id: Optional[uuid.UUID] = None
    client_id: Optional[uuid.UUID] = Field(None, description="Required when the work unit type requires a client.")
    contract_id: Optional[uuid.UUID] = None
    # An associate company of the client doing the work (another organization, never this one).
    partner_organization_id: Optional[uuid.UUID] = None
    manager_user_id: uuid.UUID
    planned_start: date
    # Required, except for an ongoing project (a type of category "retainer"), which has none.
    planned_end: Optional[date] = None
    priority: Optional[WorkUnitPriority] = "medium"
    billable: Optional[bool] = True
    attributes: Optional[dict] = None
    # The project this is a workstream of (one level only), or the workstreams to create with it.
    parent_work_unit_id: Optional[uuid.UUID] = None
    workstreams: list[WorkstreamCreate] = Field(default_factory=list, max_length=20)
    # The sale it delivers (revenue's deal), carried to its workstreams.
    deal_id: Optional[uuid.UUID] = None
    # Needs insight.project_profit.read; left out, they stay empty.
    agreed_price: Optional[AgreedPrice] = None
    agreed_gst_pct: Optional[AgreedGstPct] = None

    @model_validator(mode="after")
    def _template_or_type(self) -> "WorkUnitCreate":
        if not self.template_code and not self.work_unit_type_code:
            raise ValueError("Give template_code or work_unit_type_code")
        return self


class WorkUnitUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(None, min_length=1, max_length=255)
    objective: Optional[str] = None
    manager_user_id: Optional[uuid.UUID] = None
    # An explicit null clears it, only on an ongoing project.
    planned_end: Optional[date] = None
    priority: Optional[WorkUnitPriority] = None
    attributes: Optional[dict] = None
    # An explicit null removes the associate.
    partner_organization_id: Optional[uuid.UUID] = None
    # Need insight.project_profit.read; an explicit null clears, leaving them out changes nothing.
    agreed_price: Optional[AgreedPrice] = None
    agreed_gst_pct: Optional[AgreedGstPct] = None


class WorkUnitContractLink(BaseModel):
    """The contract a project delivers, for a project made without one (B1)."""

    model_config = ConfigDict(extra="forbid")

    contract_id: uuid.UUID


class WorkUnitCategoryAttributesUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    values: dict[str, object] = Field(default_factory=dict)


class WorkUnitStatusChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to_status: WorkUnitStatus
    reason: str = Field(..., min_length=1)
    # Back-dating support: the actual start/end date recorded by this change.
    # When omitted, today is used.
    effective_on: Optional[PastDate] = None
    # Optional lessons captured when closing a project.
    lessons: list[LessonCreate] = Field(default_factory=list)


class WorkUnitResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    objective: Optional[str] = None
    type: WorkUnitTypeResponse
    template: Optional[WorkTemplateResponse] = None
    status: WorkUnitStatus
    priority: WorkUnitPriority
    health: WorkUnitHealth
    progress_pct: float
    # The team, manager and start are None on a project imported without them.
    owning_unit: Optional[UnitRef] = None
    vertical: Optional[VerticalRef] = None
    client: Optional[ClientRef] = None
    contract: Optional[dict] = None
    partner_organization_id: Optional[uuid.UUID] = None
    manager: Optional[UserRef] = None
    planned_start: Optional[date] = None
    # None for an ongoing project (a retainer): it has no due date.
    planned_end: Optional[date] = None
    ongoing: bool = False
    actual_start: Optional[date] = None
    actual_end: Optional[date] = None
    billable: bool
    budget: dict = Field(default_factory=dict)
    # The currency of the project's agreed price. The price and GST % are null for everyone without
    # insight.project_profit.read, whatever is stored (see price_visibility).
    currency: str = "INR"
    agreed_price: Optional[Decimal] = None
    agreed_gst_pct: Optional[Decimal] = None
    # Its plan (T5/T6): when its template was installed, and whether its team head still has to.
    plan_installed_at: Optional[datetime] = None
    needs_setup: bool = False
    attributes: dict = Field(default_factory=dict)
    # The project this is a workstream of, and how many workstreams this one has.
    parent: Optional["WorkUnitRef"] = None
    workstream_count: int = 0
    version: int
    created_at: datetime
    updated_at: datetime

    @field_serializer("agreed_price", "agreed_gst_pct")
    def _price_only_for_those_who_may_see_it(self, value: Optional[Decimal]) -> Optional[Decimal]:
        return value.quantize(Decimal("0.01")) if value is not None and price_visible.get() else None


class WorkUnitRef(BaseModel):
    id: uuid.UUID
    code: str
    name: str


class WorkUnitSummaryResponse(BaseModel):
    """Everything a work-unit dashboard needs in one call. sla/tasks_by_status
    are eventually-consistent projections served by other services (Task, and
    the Control service's SLA clocks); this service does not maintain that
    projection, so they are computed here from locally-owned data only."""

    work_unit: WorkUnitResponse
    phases: list[dict] = Field(default_factory=list)
    milestones: list["MilestoneResponse"] = Field(default_factory=list)
    tasks_by_status: dict = Field(default_factory=dict)
    current_period: Optional["PeriodResponse"] = None
    current_month_tasks_by_status: dict = Field(default_factory=dict)
    sla: dict = Field(default_factory=dict)
    risks_open: int
    issues_open: int
    pending_approvals: int

    @computed_field
    @property
    def project(self) -> WorkUnitResponse:
        return self.work_unit


class PeriodTaskCounts(BaseModel):
    """How a month's tasks went. A closed month's open tasks are `missed`; the open month shows
    how many tasks are `carried_over` into it, still open from months that are over."""

    total: int = 0
    done: int = 0
    cancelled: int = 0
    open: int = 0
    missed: int = 0
    carried_over: int = 0
    expected_total: int = 0


class PeriodRuleCounts(BaseModel):
    """One repeating rule in a month: `done` of the `made` tasks, out of the `expected` ("9 of 12 posts")."""

    rule_id: uuid.UUID
    title: str
    done: int = 0
    made: int = 0
    expected: int = 0
    # A rule made from a project template's repeating task: that task's key, which a contract's
    # inclusion names to count it against its quantity ("9 of 12 posts").
    task_key: Optional[str] = None


class PeriodResponse(BaseModel):
    """One calendar month of an ongoing project."""

    id: uuid.UUID
    month: date
    label: str
    starts_on: date
    ends_on: date
    status: Literal["open", "closed"]
    delivery_status: Literal["in_progress", "paused", "completed", "incomplete"]
    closed_at: Optional[datetime] = None
    tasks: PeriodTaskCounts
    rules: list[PeriodRuleCounts] = Field(default_factory=list)


class ProjectMonthResponse(BaseModel):
    """One ongoing project and how one of its months went (the Retainers screen, B6)."""

    work_unit_id: uuid.UUID
    code: str
    name: str
    status: str
    contract_id: Optional[uuid.UUID] = None
    client_id: Optional[uuid.UUID] = None
    period: Optional[PeriodResponse] = None  # None when the month has no period (not started, or before periods)


class ProgressResponse(BaseModel):
    as_of: date
    planned_pct: float
    actual_pct: float
    spi: float
    cpi: float
    health: dict = Field(default_factory=dict)
    trend: list[dict] = Field(default_factory=list)


# --- Milestones ----------------------------------------------------------


class DeliverableResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    document_id: Optional[uuid.UUID] = None
    status: Literal["pending", "submitted", "accepted", "rejected"]


class MilestoneResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    phase_id: Optional[uuid.UUID] = None
    seq: int
    weight: float
    ongoing: bool = False
    planned_start: Optional[date] = None
    planned_date: Optional[date] = None
    forecast_date: Optional[date] = None
    actual_date: Optional[date] = None
    is_billing_milestone: bool
    requires_client_acceptance: bool
    status: MilestoneStatus
    deliverables: list[DeliverableResponse] = Field(default_factory=list)


class WorkPackageResponse(BaseModel):
    id: uuid.UUID
    phase_id: Optional[uuid.UUID] = None
    name: str
    owner_unit: Optional[UnitRef] = None
    estimated_hours: float
    status: str


class MilestoneCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=1, max_length=100)
    name: str = Field(..., min_length=1, max_length=255)
    ongoing: bool = False
    planned_date: Optional[date] = None
    phase_id: Optional[uuid.UUID] = None
    weight: float = Field(0, ge=0, le=100)
    is_billing_milestone: bool = False
    requires_client_acceptance: bool = False


class MilestoneUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    forecast_date: Optional[date] = None
    planned_date: Optional[date] = Field(
        None, description="Changing planned_date after baseline requires an approved change request."
    )


class MilestoneSubmit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deliverable_document_ids: list[uuid.UUID]
    note: Optional[str] = None


class MilestoneAccept(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accepted_by_name: str = Field(..., min_length=1)
    accepted_on: date
    acceptance_document_id: Optional[uuid.UUID] = None
    note: Optional[str] = None


class MilestoneReject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=1)


# --- Risks & change requests ------------------------------------------------


class RiskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=1, max_length=255)
    probability: int = Field(..., ge=1, le=5)
    impact: int = Field(..., ge=1, le=5)
    mitigation: Optional[str] = None
    owner_user_id: uuid.UUID


RiskStatus = Literal["open", "mitigating", "closed", "occurred"]


class RiskResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    probability: int
    impact: int
    score: int
    mitigation: Optional[str] = None
    owner: UserRef
    status: RiskStatus


class RiskUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(None, min_length=1, max_length=255)
    probability: Optional[int] = Field(None, ge=1, le=5)
    impact: Optional[int] = Field(None, ge=1, le=5)
    mitigation: Optional[str] = None
    owner_user_id: Optional[uuid.UUID] = None
    status: Optional[RiskStatus] = None


class ChangeRequestCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=1, max_length=255)
    reason: str = Field(..., min_length=1)
    scope_impact: str = Field(..., min_length=1)
    schedule_impact_days: int
    cost_impact: Money
    amends_contract: bool


class ChangeRequestProject(BaseModel):
    """The project a change request belongs to, as company-wide lists show it."""

    id: uuid.UUID
    code: str
    name: str


class ChangeRequestResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    work_unit_id: Optional[uuid.UUID] = None
    # Filled on the company-wide list (GET /change-requests).
    project: Optional[ChangeRequestProject] = None
    cr_no: str
    title: str
    reason: str
    scope_impact: str
    schedule_impact_days: int
    cost_impact: Money
    status: Literal["draft", "submitted", "approved", "rejected", "implemented", "withdrawn"]
    approval_request_id: Optional[uuid.UUID] = None
    amends_contract: bool
    decided_by: Optional[UserRef] = None
    decided_at: Optional[datetime] = None
    decision_note: Optional[str] = None
    # What the approver decided; schedule_impact_days / cost_impact keep what was asked for.
    approved_schedule_impact_days: Optional[int] = None
    approved_cost_impact: Optional[Money] = None

    @computed_field
    @property
    def project_id(self) -> Optional[uuid.UUID]:
        return self.work_unit_id


class ChangeRequestApprove(BaseModel):
    """The approver decides the impact from the change in work; omitted values approve what was asked."""

    model_config = ConfigDict(extra="forbid")

    note: Optional[str] = None
    schedule_impact_days: Optional[int] = None
    cost_impact: Optional[Money] = None


class ChangeRequestReject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=1)


# --- Members ---------------------------------------------------------------


class MemberInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID
    member_role: Literal["manager", "lead", "member", "viewer"]
    allocation_pct: Optional[float] = None


class MembersReplace(BaseModel):
    model_config = ConfigDict(extra="forbid")

    members: list[MemberInput]


class MemberResponse(BaseModel):
    user: UserRef
    member_role: str
    allocation_pct: float
    valid_from: date
    valid_to: Optional[date] = None


TeamSource = Literal["manager", "manual", "tasks"]


class TeamMemberResponse(BaseModel):
    """One person on a project's team and what they did in it. Someone is on the team because they
    manage the project, were added by hand, or have a task of the project (assigned to them, or time
    logged on it). The counts cover only tasks linked to this project; cancelled tasks don't count."""

    user: UserRef
    sources: list[TeamSource]
    # Set only for people added by hand.
    member_role: Optional[str] = None
    allocation_pct: Optional[float] = None
    valid_from: Optional[date] = None
    tasks_total: int = 0
    tasks_done: int = 0
    tasks_open: int = 0
    tasks_late: int = 0
    logged_minutes: int = 0
    reviews_done: int = 0
    last_active_at: Optional[datetime] = None


WorkUnitResponse.model_rebuild()
WorkUnitSummaryResponse.model_rebuild()
