"""
Ready-made workflows for tasks, one per common kind of work. A company installs one: it becomes
the company's own task workflow (published as version 1), which a task type can then follow
(services/task_workflows.py) and which the company may change in later versions. The templates
here never change what a company installed.

Every stage names the task status it stands for, and every template ends in done or cancelled,
so each is ready for task types as installed.

A template may say which team does a stage by a logical name (`team_refs`, e.g. DEV_TEAM for
Technical SEO's "Development assistance"). Installing it then needs `team_map`: each name to one
of the company's active units, checked with identity before anything is written. Those stages
are installed owned by that unit (`owner_unit_selector`), so the task moves to that team there.
A stage without a name stays with the task's own team.
"""
from dataclasses import dataclass, field
from typing import Mapping, Optional, Protocol
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import TemplateTeamInvalidError, TemplateTeamsMissingError, WorkflowTemplateNotFoundError
from schemas.workflows import (
    StageDef,
    TransitionDef,
    WorkflowDefinitionCreate,
    WorkflowDefinitionResponse,
    WorkflowTemplateInstall,
    WorkflowTemplateResponse,
    WorkflowTemplateStage,
    WorkflowVersionContent,
)
from services.workflows import (
    create_workflow_definition,
    create_workflow_version,
    definition_response,
    get_definition_by_code,
    publish_workflow_version,
)

TASK_SUBJECT = "task.task"


class UnitDirectory(Protocol):
    """The company's units: identity, through `IdentityClient.org_units`."""

    async def org_units(self, organization_id: uuid.UUID, unit_ids: list[uuid.UUID]) -> dict: ...


@dataclass(frozen=True)
class Template:
    code: str
    name: str
    discipline: str
    summary: str
    # (code, name, stage type, status category), in order.
    stages: tuple[tuple[str, str, str, str], ...]
    # (code, name, from stage, to stage)
    steps: tuple[tuple[str, str, str, str], ...]
    # Stage code -> the logical team doing it (e.g. "DEV_TEAM"), mapped to a unit on install.
    team_refs: Mapping[str, str] = field(default_factory=dict)

    @property
    def required_refs(self) -> list[str]:
        return sorted(set(self.team_refs.values()))

    def content(self, team_map: Optional[Mapping[str, uuid.UUID]] = None) -> WorkflowVersionContent:
        team_map = team_map or {}

        def owner(stage_code: str) -> dict:
            ref = self.team_refs.get(stage_code)
            return {"unit_id": str(team_map[ref])} if ref else {}

        return WorkflowVersionContent(
            stages=[
                StageDef(
                    code=code, name=name, seq=seq, stage_type=stage_type, status_category=category,
                    owner_unit_selector=owner(code),
                )
                for seq, (code, name, stage_type, category) in enumerate(self.stages, start=1)
            ],
            transitions=[
                TransitionDef(code=code, name=name, from_=source, to=target, trigger_type="manual")
                for code, name, source, target in self.steps
            ],
        )


TEMPLATES = (
    Template(
        code="bug-fix",
        name="Bug fix",
        discipline="software",
        summary="Reported, fixed, then verified by someone else before it counts as fixed.",
        stages=(
            ("reported", "Reported", "start", "open"),
            ("fixing", "Fixing", "normal", "in_progress"),
            ("verifying", "Verifying", "normal", "in_review"),
            ("fixed", "Fixed", "end", "done"),
            ("wont_fix", "Won't fix", "end", "cancelled"),
        ),
        steps=(
            ("start_fix", "Start fixing", "reported", "fixing"),
            ("decline", "Won't fix", "reported", "wont_fix"),
            ("ready", "Ready to verify", "fixing", "verifying"),
            ("still_broken", "Still broken", "verifying", "fixing"),
            ("verified", "Verified", "verifying", "fixed"),
        ),
    ),
    Template(
        code="feature",
        name="Feature",
        discipline="software",
        summary="Planned, built, code-reviewed and tested before it ships.",
        stages=(
            ("planned", "Planned", "start", "open"),
            ("building", "Building", "normal", "in_progress"),
            ("code_review", "Code review", "normal", "in_review"),
            ("testing", "Testing", "normal", "in_review"),
            ("shipped", "Shipped", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start building", "planned", "building"),
            ("drop", "Drop", "planned", "dropped"),
            ("request_review", "Request review", "building", "code_review"),
            ("request_changes", "Request changes", "code_review", "building"),
            ("approve", "Approve", "code_review", "testing"),
            ("failed", "Failed testing", "testing", "building"),
            ("ship", "Ship", "testing", "shipped"),
        ),
    ),
    Template(
        code="creative-deliverable",
        name="Creative deliverable",
        discipline="creative",
        summary="From the brief to a draft, reviewed inside the team and then by the client.",
        stages=(
            ("brief", "Brief", "start", "open"),
            ("drafting", "Drafting", "normal", "in_progress"),
            ("internal_review", "Internal review", "normal", "in_review"),
            ("client_review", "Client review", "normal", "in_review"),
            ("approved", "Approved", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start drafting", "brief", "drafting"),
            ("drop", "Drop", "brief", "dropped"),
            ("share", "Share for review", "drafting", "internal_review"),
            ("needs_changes", "Needs changes", "internal_review", "drafting"),
            ("send_to_client", "Send to the client", "internal_review", "client_review"),
            ("client_changes", "Client wants changes", "client_review", "drafting"),
            ("client_approved", "Client approved", "client_review", "approved"),
        ),
    ),
    Template(
        code="service-ticket",
        name="Service ticket",
        discipline="operations",
        summary="Picked up, worked and resolved; or closed when there is nothing to do.",
        stages=(
            ("new", "New", "start", "open"),
            ("working", "Working on it", "normal", "in_progress"),
            ("resolved", "Resolved", "end", "done"),
            ("closed", "Closed without action", "end", "cancelled"),
        ),
        steps=(
            ("pick_up", "Pick up", "new", "working"),
            ("close", "Close without action", "new", "closed"),
            ("resolve", "Resolve", "working", "resolved"),
        ),
    ),
    Template(
        code="field-work-order",
        name="Field work order",
        discipline="operations",
        summary="Scheduled, worked on site, then signed off by the customer.",
        stages=(
            ("scheduled", "Scheduled", "start", "open"),
            ("on_site", "On site", "normal", "in_progress"),
            ("sign_off", "Customer sign-off", "normal", "in_review"),
            ("completed", "Completed", "end", "done"),
            ("cancelled", "Cancelled", "end", "cancelled"),
        ),
        steps=(
            ("arrive", "Arrive on site", "scheduled", "on_site"),
            ("cancel", "Cancel the visit", "scheduled", "cancelled"),
            ("finish", "Work finished", "on_site", "sign_off"),
            ("another_visit", "Needs another visit", "sign_off", "on_site"),
            ("signed", "Signed off", "sign_off", "completed"),
        ),
    ),
    Template(
        code="do-and-review",
        name="Do and review",
        discipline="general",
        summary="Any work someone else checks before it is done.",
        stages=(
            ("to_do", "To do", "start", "open"),
            ("doing", "Doing", "normal", "in_progress"),
            ("review", "Review", "normal", "in_review"),
            ("done", "Done", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start", "to_do", "doing"),
            ("drop", "Drop", "to_do", "dropped"),
            ("hand_in", "Hand in", "doing", "review"),
            ("send_back", "Send back", "review", "doing"),
            ("approve", "Approve", "review", "done"),
        ),
    ),
)
_BY_CODE = {template.code: template for template in TEMPLATES}


def _response(template: Template) -> WorkflowTemplateResponse:
    return WorkflowTemplateResponse(
        code=template.code,
        name=template.name,
        discipline=template.discipline,
        summary=template.summary,
        stages=[
            WorkflowTemplateStage(code=c, name=n, status_category=category, team_ref=template.team_refs.get(c))
            for c, n, _, category in template.stages
        ],
        steps=[name for _, name, _, _ in template.steps],
        required_refs=template.required_refs,
    )


def list_templates(discipline: Optional[str]) -> list[WorkflowTemplateResponse]:
    return [_response(t) for t in TEMPLATES if discipline is None or t.discipline == discipline]


async def _checked_team_map(
    units: UnitDirectory, org_id: uuid.UUID, template: Template, team_map: Mapping[str, uuid.UUID]
) -> dict[str, uuid.UUID]:
    """
    The template's teams as the company's units: every required name mapped (TEMPLATE_TEAMS_MISSING
    otherwise), each to an active unit of this organization (TEMPLATE_TEAM_INVALID otherwise).
    Names the template doesn't use are ignored.
    """
    required = template.required_refs
    missing = [ref for ref in required if ref not in team_map]
    if missing:
        raise TemplateTeamsMissingError(missing)
    if not required:
        return {}
    wanted = {ref: team_map[ref] for ref in required}
    found = await units.org_units(org_id, list(set(wanted.values())))
    invalid = [ref for ref, unit_id in wanted.items() if unit_id not in found or found[unit_id].status != "active"]
    if invalid:
        raise TemplateTeamInvalidError(invalid)
    return wanted


async def install_template(
    session: AsyncSession, units: UnitDirectory, org_id: uuid.UUID, template_code: str, data: WorkflowTemplateInstall
) -> WorkflowDefinitionResponse:
    """
    The template as the company's own task workflow, published as version 1, its teams' stages
    owned by the units mapped to them (409 when its code is taken). Everything is checked before
    anything is written, and the caller commits once: nothing half-installed is left behind.
    """
    template = _BY_CODE.get(template_code)
    if template is None:
        raise WorkflowTemplateNotFoundError(template_code)
    team_map = await _checked_team_map(units, org_id, template, data.team_map)
    code = data.code or template.code
    await create_workflow_definition(
        session, org_id, WorkflowDefinitionCreate(code=code, name=data.name or template.name, subject_type=TASK_SUBJECT)
    )
    await create_workflow_version(session, org_id, code, template.content(team_map))
    await publish_workflow_version(session, org_id, code, 1, '"1"')
    return await definition_response(session, await get_definition_by_code(session, org_id, code))
