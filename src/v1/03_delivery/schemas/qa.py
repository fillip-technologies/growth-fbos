"""QA & testing (M8) schemas: test cases, test runs, defects, and release sign-off."""

import uuid
from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

CasePriority = Literal["critical", "high", "medium", "low"]
CaseType = Literal["functional", "regression", "integration", "security", "uat"]
CaseStatus = Literal["draft", "active", "deprecated"]
RunStatus = Literal["planned", "in_progress", "completed", "aborted"]
TestOutcome = Literal["pending", "passed", "failed", "blocked", "skipped"]
DefectSeverity = Literal["blocker", "critical", "major", "minor", "trivial"]
DefectStatus = Literal["open", "triaged", "fixing", "ready_for_qa", "verified", "closed", "wont_fix"]
SignoffDecision = Literal["approved", "rejected", "conditional"]


class QaStepInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_no: int = Field(..., ge=1)
    action: str = Field(..., min_length=1, max_length=2000)
    expected: str = Field(..., min_length=1, max_length=2000)


class QaTestCaseCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    work_unit_id: Optional[uuid.UUID] = None
    requirement_id: Optional[uuid.UUID] = None
    title: str = Field(..., min_length=1, max_length=255)
    preconditions: Optional[str] = Field(None, max_length=5000)
    steps: list[QaStepInput] = Field(default_factory=list, max_length=50)
    expected_result: Optional[str] = Field(None, max_length=5000)
    priority: CasePriority = "medium"
    case_type: CaseType = "functional"
    status: CaseStatus = "active"


class QaTestCaseUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(None, min_length=1, max_length=255)
    preconditions: Optional[str] = Field(None, max_length=5000)
    steps: Optional[list[QaStepInput]] = Field(None, max_length=50)
    expected_result: Optional[str] = Field(None, max_length=5000)
    priority: Optional[CasePriority] = None
    case_type: Optional[CaseType] = None
    status: Optional[CaseStatus] = None


class QaTestCaseResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    work_unit_id: Optional[uuid.UUID] = None
    requirement_id: Optional[uuid.UUID] = None
    case_key: str
    title: str
    preconditions: Optional[str] = None
    steps: list[dict[str, Any]]
    expected_result: Optional[str] = None
    priority: str
    case_type: str
    status: str
    created_by: Optional[uuid.UUID] = None
    created_at: datetime
    updated_at: datetime


class QaTestRunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    work_unit_id: Optional[uuid.UUID] = None
    release_id: Optional[uuid.UUID] = None
    name: str = Field(..., min_length=1, max_length=255)
    environment: Literal["dev", "staging", "uat", "production"] = "staging"
    test_case_ids: list[uuid.UUID] = Field(default_factory=list, max_length=500)


class QaTestRunResultInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    test_case_id: uuid.UUID
    outcome: TestOutcome
    notes: Optional[str] = Field(None, max_length=5000)


class QaTestRunResultsBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    results: list[QaTestRunResultInput] = Field(..., min_length=1, max_length=500)


class QaTestRunResultResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    test_run_id: uuid.UUID
    test_case_id: uuid.UUID
    outcome: str
    notes: Optional[str] = None
    executed_by: Optional[uuid.UUID] = None
    executed_at: Optional[datetime] = None


class QaTestRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    work_unit_id: Optional[uuid.UUID] = None
    release_id: Optional[uuid.UUID] = None
    run_no: str
    name: str
    environment: str
    status: str
    executed_by: Optional[uuid.UUID] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: datetime
    passed_count: int = 0
    failed_count: int = 0
    blocked_count: int = 0
    pending_count: int = 0
    results: list[QaTestRunResultResponse] = []


class QaDefectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    work_unit_id: Optional[uuid.UUID] = None
    test_run_id: Optional[uuid.UUID] = None
    test_case_id: Optional[uuid.UUID] = None
    release_id: Optional[uuid.UUID] = None
    title: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = Field(None, max_length=20000)
    severity: DefectSeverity = "major"
    assignee_user_id: Optional[uuid.UUID] = None


class QaDefectUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = Field(None, max_length=20000)
    severity: Optional[DefectSeverity] = None
    status: Optional[DefectStatus] = None
    assignee_user_id: Optional[uuid.UUID] = None
    resolution_notes: Optional[str] = Field(None, max_length=5000)


class QaDefectResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    work_unit_id: Optional[uuid.UUID] = None
    test_run_id: Optional[uuid.UUID] = None
    test_case_id: Optional[uuid.UUID] = None
    release_id: Optional[uuid.UUID] = None
    defect_key: str
    title: str
    description: Optional[str] = None
    severity: str
    status: str
    assignee_user_id: Optional[uuid.UUID] = None
    reported_by: Optional[uuid.UUID] = None
    resolution_notes: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class QaReleaseSignoffCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: SignoffDecision
    notes: Optional[str] = Field(None, max_length=5000)


class QaReleaseSignoffResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    release_id: uuid.UUID
    decision: str
    passed_count: int
    failed_count: int
    open_blocker_defects: int
    notes: Optional[str] = None
    signed_off_by: uuid.UUID
    signed_off_at: datetime


class QaSummaryResponse(BaseModel):
    total_test_cases: int
    active_test_cases: int
    test_runs_count: int
    open_defects: int
    open_blockers_or_critical: int
    approved_signoffs: int
