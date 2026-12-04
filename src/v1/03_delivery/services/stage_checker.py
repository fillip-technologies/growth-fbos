"""
Who checks a review stage (B2). A review stage may name its checker (`Stage.reviewer_selector`,
schemas/workflows.py ReviewerSelector): a person, or a pool (the people of a unit, or below it,
who hold a permission; delivery.task.review by default). Only they move the task on from that
stage, through the task's steps or the workflow's own API alike; the maker-checker rule
(services/maker_checker.py) still applies on top. A stage without a selector works as before.

Pool membership is read from the caller's own units, as identity resolved them for this request
(`Actor.member_unit_ids`: home unit and current extra teams, each with the units above them), so
a pool on a department takes in its teams' people. The units and people a selector names are
checked against identity when a version is published (and so when a template is installed).
"""
import uuid
from typing import Optional, Protocol

import permissions
from exceptions import OrgUnitsUnavailableError
from models.workflow_stage import Stage
from schemas.workflows import ValidationIssue, WorkflowVersionContent
from services.identity_client import Actor

REVIEW_CATEGORY = "in_review"


class SelectorDirectory(Protocol):
    async def org_units(self, organization_id: uuid.UUID, unit_ids: list[uuid.UUID]) -> dict: ...

    async def people(self, organization_id: uuid.UUID, unit_id=None, user_id=None) -> list: ...


def _as_uuid(value) -> Optional[uuid.UUID]:
    return uuid.UUID(str(value)) if value else None


def checker_refusal(actor: Actor, stage_name: str, selector: Optional[dict]) -> Optional[str]:
    """Why `actor` isn't the stage's checker; None when they are (or the stage names none)."""
    if not selector:
        return None
    named = _as_uuid(selector.get("user_id"))
    if named is not None and named == actor.user_id:
        return None
    unit_id = _as_uuid(selector.get("unit_id"))
    permission = selector.get("permission")
    if unit_id is not None or permission:
        in_pool = unit_id is None or unit_id in actor.member_unit_ids
        if in_pool and actor.has(permission or permissions.TASK_REVIEW):
            return None
    return f"Only the checker of '{stage_name}' moves it on from there"


async def selector_issues(
    directory: Optional[SelectorDirectory], org_id: uuid.UUID, content: WorkflowVersionContent
) -> list[ValidationIssue]:
    """
    What's wrong with the version's stage checkers: one on a stage that isn't a review, an empty
    one, or a unit or person that isn't this organization's (and active). ORG_UNITS_UNAVAILABLE
    when identity can't be asked: a checker is never published unchecked.
    """
    issues: list[ValidationIssue] = []
    named_units: dict[uuid.UUID, list[str]] = {}
    named_people: dict[uuid.UUID, list[str]] = {}
    for stage in content.stages:
        selector = stage.reviewer_selector
        if selector is None:
            continue
        path = f"stages.{stage.code}.reviewer_selector"
        if stage.status_category != REVIEW_CATEGORY:
            issues.append(ValidationIssue(
                code="CHECKER_ON_WORK_STAGE", message=f"'{stage.name}' isn't a review stage: only a review stage has a checker", path=path,
            ))
        if selector.user_id is None and selector.unit_id is None and not selector.permission:
            issues.append(ValidationIssue(code="CHECKER_EMPTY", message=f"Say who checks '{stage.name}'", path=path))
        if selector.unit_id is not None:
            named_units.setdefault(selector.unit_id, []).append(stage.name)
        if selector.user_id is not None:
            named_people.setdefault(selector.user_id, []).append(stage.name)
    if not named_units and not named_people:
        return issues
    if directory is None:
        raise OrgUnitsUnavailableError()

    units = await directory.org_units(org_id, list(named_units)) if named_units else {}
    for unit_id, stage_names in named_units.items():
        unit = units.get(unit_id)
        if unit is None or unit.status != "active":
            issues.append(ValidationIssue(
                code="CHECKER_UNIT_INVALID",
                message="The checking team of " + ", ".join(stage_names) + " isn't an active team of this company",
            ))
    for user_id, stage_names in named_people.items():
        # TEAM_MEMBERS_UNAVAILABLE (503) when identity can't answer: nothing is published unchecked.
        if not await directory.people(org_id, user_id=user_id):
            issues.append(ValidationIssue(
                code="CHECKER_PERSON_INVALID",
                message="The checker of " + ", ".join(stage_names) + " isn't an active person of this company",
            ))
    return issues


def is_send_back_transition(from_stage: Optional[Stage], to_stage: Optional[Stage]) -> bool:
    """True when a workflow step sends work backwards (or returns from review to working/open)."""
    if from_stage is None or to_stage is None:
        return False
    if to_stage.status_category in ("done", "cancelled"):
        return False
    if from_stage.status_category == REVIEW_CATEGORY and to_stage.status_category in ("open", "in_progress"):
        return True
    return to_stage.seq < from_stage.seq
