import uuid
from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from schemas.common import SubjectRef, SubjectRefInput, UserRef


class PolicyRef(BaseModel):
    code: str
    version_no: int


class StepAssigneeResponse(BaseModel):
    user: UserRef
    status: str
    delegated_from: Optional[UserRef] = None
    acted_at: Optional[datetime] = None


class ApprovalStepResponse(BaseModel):
    seq: int
    name: str
    mode: str
    quorum: str
    status: str
    # Set when anyone holding this permission may decide the step (a pool, or a step escalated to one).
    pool_permission: Optional[str] = None
    assignees: list[StepAssigneeResponse]


class ApprovalRequestResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    subject: SubjectRef
    subject_version: Optional[str] = None
    request_type: str
    title: str
    status: str
    requested_by: UserRef
    reason: Optional[str] = None
    priority: str
    context: dict[str, Any]
    policy: PolicyRef
    steps: list[ApprovalStepResponse]
    created_at: datetime
    decided_at: Optional[datetime] = None


class ApprovalRequestCreate(BaseModel):
    id: Optional[uuid.UUID] = None
    subject: SubjectRefInput
    subject_version: Optional[str] = None
    request_type: str
    title: str
    context: dict[str, Any]
    reason: Optional[str] = None
    priority: str = "normal"


class DecisionCreate(BaseModel):
    decision: str  # approve | reject | request_revision
    comment: Optional[str] = None
    # The subject's version the decider saw; a request raised on another version is refused (409).
    subject_version: Optional[str] = None


class DecisionResult(BaseModel):
    request: ApprovalRequestResponse
    step_completed: bool
    request_completed: bool
    # The named approver the decider stood in for, when they decided under a delegation (C4.5).
    acted_for: Optional[uuid.UUID] = None


class ApprovalCancel(BaseModel):
    reason: str


class DelegationCreate(BaseModel):
    to_user_id: uuid.UUID
    request_types: Optional[list[str]] = None
    valid_from: datetime
    valid_to: datetime
    reason: str


class DelegationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    from_user: UserRef
    to_user: UserRef
    request_types: list[str]
    valid_from: datetime
    valid_to: datetime
    reason: Optional[str] = None


class ApprovalPolicyStepInput(BaseModel):
    seq: int
    name: str
    mode: str = "sequential"
    approver_selector: dict[str, Any]
    quorum: str = "any"  # any: one approval finishes the step; all: every named approver
    min_approvals: int = 1
    skip_condition: Optional[dict[str, Any]] = None
    allow_delegation: bool = True


class ApprovalPolicyInput(BaseModel):
    code: str
    name: str
    subject_type: str
    request_type: str
    condition: dict[str, Any]
    priority: int
    steps: list[ApprovalPolicyStepInput]
    version_no: int
    status: str  # draft | active | retired


class ApprovalPolicyStepResponse(BaseModel):
    seq: int
    name: str
    mode: str
    approver_selector: dict[str, Any]
    quorum: str
    skip_condition: Optional[dict[str, Any]] = None


class ApprovalPolicyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    name: str
    subject_type: str
    request_type: str
    condition: dict[str, Any]
    priority: int
    steps: list[ApprovalPolicyStepResponse]
    version_no: int
    status: str


class InternalRequestCreate(ApprovalRequestCreate):
    """A service raising an approval for its own subject, for the person who asked (C4 point 1)."""

    organization_id: uuid.UUID
    requester_user_id: uuid.UUID
    # "service": decided on the owning service's screen, so the public decision route refuses it
    # (leave, expense, quotation). "control": decided here (budgets and KPI targets have no screen of their own).
    decided_in: Literal["service", "control"] = "service"


class InternalDecisionCreate(DecisionCreate):
    """
    A service recording a decision taken on its own screen, after its own checks (C4 point 2). The
    actor's permissions come from the service, which had them from identity (E7).
    """

    organization_id: uuid.UUID
    actor_user_id: uuid.UUID
    actor_permissions: list[str] = []
    actor_is_superuser: bool = False


class InternalCancel(BaseModel):
    """The owning service withdrawing its request: the subject changed or was deleted (C4.2)."""

    organization_id: uuid.UUID
    reason: str = Field(..., min_length=1, max_length=500)


class InternalEscalation(BaseModel):
    """The owning service opening a stalled step to its pool (C4.5)."""

    organization_id: uuid.UUID


class InternalDelegationCreate(DelegationCreate):
    """A service handing a user's approvals to someone else for them (People's role change delegations, C4.5)."""

    organization_id: uuid.UUID
    from_user_id: uuid.UUID
    reason: Optional[str] = Field(None, max_length=255)


class InternalDelegationList(BaseModel):
    data: list[DelegationResponse]


class InboxItem(BaseModel):
    """One request waiting on the caller (C4.1, R4)."""

    id: uuid.UUID  # the approval request
    kind: str  # the subject type, e.g. revenue.quotation, people.leave_request, finance.expense
    request_type: str
    subject_id: uuid.UUID
    title: str
    requested_by: UserRef
    requested_at: datetime
    amount: Optional[float] = None
    currency: Optional[str] = None
    # The subject's version the request was raised on (send it back when deciding).
    version: Optional[str] = None
    step: str
    # "service": decide it on its own screen (`link`); "control": decide it here.
    decided_in: str
    link: str


class InboxResponse(BaseModel):
    data: list[InboxItem]
    total: int  # everything waiting on the caller, all pages
    limit: int
    offset: int
