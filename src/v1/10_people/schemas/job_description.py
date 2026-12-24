import uuid
from datetime import date, datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from schemas.role_change import RoleSpec

Frequency = Literal["daily", "weekly", "monthly", "quarterly", "yearly", "as_needed"]
RequirementKind = Literal["education", "experience", "skill", "certification", "language", "other"]


class Responsibility(BaseModel):
    # Kept across versions so a comparison can tell a changed duty from a new one; a new duty gets one.
    id: Optional[uuid.UUID] = None
    area: Optional[str] = Field(None, max_length=100)
    text: str = Field(..., min_length=1, max_length=1000)
    frequency: Optional[Frequency] = None
    weight_pct: Optional[float] = Field(None, ge=0, le=100)  # share of the job; optional
    measure: Optional[str] = Field(None, max_length=255)  # how it is measured (the KPI), in plain words
    target: Optional[str] = Field(None, max_length=100)


class Requirement(BaseModel):
    kind: RequirementKind = "other"
    text: str = Field(..., min_length=1, max_length=500)
    years: Optional[int] = Field(None, ge=0, le=60)
    required: bool = True
    skill_code: Optional[str] = Field(None, min_length=1, max_length=100)
    min_level: Optional[int] = Field(None, ge=1, le=5)

    @model_validator(mode="after")
    def _check_skill_fields(self) -> "Requirement":
        if self.skill_code is not None:
            cleaned = self.skill_code.strip()
            self.skill_code = cleaned or None
        if self.min_level is not None and self.skill_code is None:
            raise ValueError("min_level requires skill_code")
        if self.skill_code is not None and self.kind != "skill":
            raise ValueError("skill_code is only allowed on skill requirements")
        return self


class JobDescriptionDraftCreate(BaseModel):
    """A new draft: from a starter template when named, else a copy of the published version (or empty)."""

    template_code: Optional[str] = Field(None, max_length=64)  # a built-in starter template
    template_id: Optional[uuid.UUID] = None  # one of the company's own templates


class JobDescriptionUpdate(BaseModel):
    """Change a draft. Only the fields sent change; a list sent replaces the whole list."""

    purpose: Optional[str] = Field(None, max_length=4000)
    responsibilities: Optional[List[Responsibility]] = Field(None, max_length=100)
    requirements: Optional[List[Requirement]] = Field(None, max_length=50)
    reports_to_job_profile_id: Optional[uuid.UUID] = None
    working_conditions: Optional[str] = Field(None, max_length=4000)


class JobDescriptionPublish(BaseModel):
    change_note: Optional[str] = Field(None, max_length=2000)
    # Ask the people holding the designation to accept this version again (a first version always asks).
    needs_reacceptance: bool = False


class JobDescriptionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    job_profile_id: uuid.UUID
    version: int
    status: str  # draft, published, retired
    purpose: Optional[str] = None
    responsibilities: List[Responsibility] = []
    requirements: List[Requirement] = []
    reports_to_job_profile_id: Optional[uuid.UUID] = None
    working_conditions: Optional[str] = None
    change_note: Optional[str] = None
    needs_reacceptance: bool = False
    published_at: Optional[datetime] = None
    published_by: Optional[uuid.UUID] = None
    created_by: Optional[uuid.UUID] = None
    created_at: datetime
    updated_at: datetime
    # The weights added up, when any are given (a warning sign when not 100); null when none are.
    weight_total: Optional[float] = None


class ResponsibilityChange(BaseModel):
    before: Responsibility
    after: Responsibility


class ResponsibilityDiff(BaseModel):
    added: List[Responsibility] = []
    removed: List[Responsibility] = []
    changed: List[ResponsibilityChange] = []


class RequirementDiff(BaseModel):
    added: List[Requirement] = []
    removed: List[Requirement] = []


class JobDescriptionComparison(BaseModel):
    """What changed from one version (`from_`) to the other (`to`); also across two designations, for a role change."""

    from_id: uuid.UUID
    from_job_profile_id: uuid.UUID
    from_version: int
    to_id: uuid.UUID
    to_job_profile_id: uuid.UUID
    to_version: int
    purpose_changed: bool
    working_conditions_changed: bool
    responsibilities: ResponsibilityDiff
    requirements: RequirementDiff


class JobProfileUpdate(BaseModel):
    """Edit a designation. A new title also renames the posts that hold it (and their holders' designation)."""

    title: Optional[str] = Field(None, min_length=1, max_length=255)
    job_family: Optional[str] = Field(None, min_length=1, max_length=100)
    job_level: Optional[str] = Field(None, min_length=1, max_length=50)
    pay_band_id: Optional[uuid.UUID] = None
    clear_pay_band: bool = False  # set to take the designation out of any pay band
    default_role_codes: Optional[List[RoleSpec]] = Field(None, max_length=20)
    status: Optional[Literal["active", "retired"]] = None


class JobDescriptionHolder(BaseModel):
    worker_id: uuid.UUID
    worker_code: Optional[str] = None
    name: str
    has_login: bool
    post_ref: uuid.UUID
    post_type: str
    unit_id: Optional[uuid.UUID] = None
    start_date: date
    job_description_id: Optional[uuid.UUID] = None  # the version in force when the post was given the designation
    accepted_version: Optional[int] = None  # the latest version they accepted
    accepted_at: Optional[datetime] = None
    needs_acceptance: bool  # the published version (or one since their last acceptance) still waits for them


class JobDescriptionHolders(BaseModel):
    job_profile_id: uuid.UUID
    published_version: Optional[int] = None
    data: List[JobDescriptionHolder]


class JobDescriptionSettings(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    # Off: HR can prepare job descriptions, but nothing reaches employees.
    job_descriptions_enabled: bool = False
    # Employees are asked to read and accept their job description (with job descriptions on).
    job_description_acceptance: bool = True
    # How many calendar months an issued warning stays active.
    warning_active_months: int = 12
    # Require background verification checks to finish before onboarding is complete (D7).
    verification_required: bool = False


class JobDescriptionSettingsUpdate(BaseModel):
    job_descriptions_enabled: Optional[bool] = None
    job_description_acceptance: Optional[bool] = None
    warning_active_months: Optional[int] = Field(None, ge=1, le=60)
    verification_required: Optional[bool] = None


class JobDescriptionTemplate(BaseModel):
    """A template to start a draft from: a built-in starter (`code`) or one of the company's own (`id`)."""

    source: Literal["builtin", "company"] = "builtin"
    code: Optional[str] = None  # built-in only
    id: Optional[uuid.UUID] = None  # company only
    title: str
    job_family: Optional[str] = None
    job_level: Optional[str] = None
    purpose: Optional[str] = None
    responsibilities: List[Responsibility] = []
    requirements: List[Requirement] = []
    working_conditions: Optional[str] = None
    created_by: Optional[uuid.UUID] = None
    updated_at: Optional[datetime] = None


class JobDescriptionTemplateCreate(BaseModel):
    """
    A company template. Start it from a built-in starter (`from_code`) or a job description version
    (`from_job_description_id`), or write it from scratch; fields sent alongside replace the copied ones.
    """

    from_code: Optional[str] = Field(None, max_length=64)
    from_job_description_id: Optional[uuid.UUID] = None
    title: Optional[str] = Field(None, min_length=1, max_length=255)
    job_family: Optional[str] = Field(None, max_length=100)
    job_level: Optional[str] = Field(None, max_length=50)
    purpose: Optional[str] = Field(None, max_length=4000)
    responsibilities: Optional[List[Responsibility]] = Field(None, max_length=100)
    requirements: Optional[List[Requirement]] = Field(None, max_length=50)
    working_conditions: Optional[str] = Field(None, max_length=4000)


class JobDescriptionTemplateUpdate(BaseModel):
    """Change a company template. Only the fields sent change; a list sent replaces the whole list."""

    title: Optional[str] = Field(None, min_length=1, max_length=255)
    job_family: Optional[str] = Field(None, max_length=100)
    job_level: Optional[str] = Field(None, max_length=50)
    purpose: Optional[str] = Field(None, max_length=4000)
    responsibilities: Optional[List[Responsibility]] = Field(None, max_length=100)
    requirements: Optional[List[Requirement]] = Field(None, max_length=50)
    working_conditions: Optional[str] = Field(None, max_length=4000)


class MyJobDescriptionPost(BaseModel):
    post_ref: uuid.UUID
    post_type: str
    title: str
    job_profile_id: Optional[uuid.UUID] = None
    job_description: Optional[JobDescriptionResponse] = None  # the published version; null when none yet
    accepted_version: Optional[int] = None
    accepted_at: Optional[datetime] = None
    needs_acceptance: bool = False


class WorkerSkillRequirementItem(BaseModel):
    worker_id: uuid.UUID
    user_id: Optional[uuid.UUID] = None
    unit_id: Optional[uuid.UUID] = None
    job_profile_id: uuid.UUID
    skill_code: str
    min_level: Optional[int] = None
    text: str
    required: bool = True


class WorkerSkillRequirements(BaseModel):
    data: List[WorkerSkillRequirementItem] = []


class MyJobDescriptions(BaseModel):
    enabled: bool  # the company switch; off: `posts` is empty
    acceptance: bool
    posts: List[MyJobDescriptionPost] = []


class JobDescriptionAcknowledgementCreate(BaseModel):
    job_description_id: uuid.UUID


class JobDescriptionAcknowledgementResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    worker_id: uuid.UUID
    job_description_id: uuid.UUID
    job_profile_id: uuid.UUID
    version: int
    acknowledged_at: datetime


class PostJobProfileUpdate(BaseModel):
    """Give a post a designation (or take it away with null). A primary post takes the designation's title."""

    job_profile_id: Optional[uuid.UUID] = None


class TitleMatch(BaseModel):
    worker_id: uuid.UUID
    name: str
    post_ref: uuid.UUID
    post_type: str
    title: str
    job_profile_id: uuid.UUID
    job_profile_title: str


class TitleMatches(BaseModel):
    """Posts with no designation whose title is a designation's title (ignoring case), and what linking them does."""

    data: List[TitleMatch]
    linked: int = 0  # how many were linked (0 on a preview)


class JobDescriptionImportRow(BaseModel):
    designation_code: Optional[str] = None
    designation: Optional[str] = None
    job_family: Optional[str] = None
    level: Optional[str] = None
    area: Optional[str] = None
    responsibility: Optional[str] = None
    frequency: Optional[str] = None
    weight_pct: Optional[str] = None
    measure: Optional[str] = None
    target: Optional[str] = None

    @field_validator("*", mode="before")
    @classmethod
    def _blank_is_none(cls, value):
        if value is None:
            return None
        text = str(value).strip()
        return text or None


class JobDescriptionImportCreate(BaseModel):
    """One row per responsibility; rows with the same designation code make one draft."""

    rows: List[JobDescriptionImportRow] = Field(..., min_length=1, max_length=5000)
    apply: bool = False  # false: check only; true: check, then write everything or nothing


class JobDescriptionImportRowResult(BaseModel):
    row: int  # 1-based, as in the file after the header
    designation_code: Optional[str] = None
    errors: List[str] = []


class JobDescriptionImportResult(BaseModel):
    applied: bool
    rows: List[JobDescriptionImportRowResult]
    error_rows: int
    designations_created: int  # new designations (would be made, on a check)
    drafts_written: int  # designations whose draft gets these responsibilities
