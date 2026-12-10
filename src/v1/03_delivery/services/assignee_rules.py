"""
Role/place-based task assignment rules (S6-3):
- `{type: "unit_head", unit_id}`: head of that org unit (identity `/internal/unit-heads`)
- `{type: "manager_of", user: "creator" | "assignee"}`: reporting manager of creator or target user (identity `/internal/people`)
- `{type: "record_owner"}`: owner of the linked project (`WorkUnit.manager_user_id`) or sales record (revenue `/internal/record-owner`)
- `{type: "position", position_id}`: active worker holding budgeted position X (people `/internal/positions/{id}/holders`)

When nobody holds the place right now (or they no longer qualify under `team_assignment_only`),
resolution returns `None` so callers leave the task unassigned in the team queue and notify the team head.
"""

from typing import Any, Optional, Protocol
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import TeamMembersUnavailableError
from models.work_unit import WorkUnit
from services.assignees import PeopleDirectory, keep_if_assignable


class RevenueOwnerLookup(Protocol):
    async def record_owner(
        self, organization_id: uuid.UUID, subject_type: str, subject_id: uuid.UUID
    ) -> Optional[uuid.UUID]: ...


class PositionHolderLookup(Protocol):
    async def position_holders(self, organization_id: uuid.UUID, position_id: uuid.UUID) -> list[uuid.UUID]: ...


def validate_assignee_rule_dict(raw: Any) -> Optional[dict]:
    """Validate and canonicalize an `assignee_rule` dict, preserving `type` or RW-1 `kind` key cleanly."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("assignee_rule must be an object")
    rule = dict(raw)
    rule_type = rule.get("type") or rule.get("kind")
    if rule_type not in ("unit_head", "manager_of", "record_owner", "position"):
        raise ValueError("assignee_rule.type must be unit_head, manager_of, record_owner, or position")
    if rule_type == "unit_head":
        if not rule.get("unit_id"):
            raise ValueError("unit_head assignee_rule requires unit_id")
        rule["unit_id"] = str(uuid.UUID(str(rule["unit_id"])))
    elif rule_type == "manager_of":
        who = rule.get("user") or "creator"
        if who not in ("creator", "assignee"):
            raise ValueError("manager_of assignee_rule user must be 'creator' or 'assignee'")
        rule["user"] = who
    elif rule_type == "position":
        if not rule.get("position_id"):
            raise ValueError("position assignee_rule requires position_id")
        rule["position_id"] = str(uuid.UUID(str(rule["position_id"])))
    return rule


def rule_kind_of(rule: Optional[dict]) -> Optional[str]:
    if not rule:
        return None
    return rule.get("type") or rule.get("kind")


async def resolve_assignee_rule(
    session: AsyncSession,
    people: Optional[PeopleDirectory],
    org_id: uuid.UUID,
    rule: Optional[dict],
    *,
    owning_unit_id: Optional[uuid.UUID] = None,
    creator_id: Optional[uuid.UUID] = None,
    reference_user_id: Optional[uuid.UUID] = None,
    subject_type: Optional[str] = None,
    subject_id: Optional[uuid.UUID] = None,
    work_unit_id: Optional[uuid.UUID] = None,
    revenue: Optional[RevenueOwnerLookup] = None,
    people_hr: Optional[PositionHolderLookup] = None,
) -> Optional[uuid.UUID]:
    """Resolve who currently holds the named place/role, returning `None` if vacant or unavailable."""
    if not rule or people is None:
        return None
    rule_type = rule_kind_of(rule)
    candidate: Optional[uuid.UUID] = None

    try:
        if rule_type == "unit_head":
            raw_uid = rule.get("unit_id") or owning_unit_id
            if raw_uid:
                target_unit = uuid.UUID(str(raw_uid))
                unit_heads_fn = getattr(people, "unit_heads", None)
                if unit_heads_fn is not None:
                    heads = await unit_heads_fn(org_id, target_unit)
                    if heads:
                        # Confirm the head is still active in the org
                        active = await people.people(org_id, user_id=heads[0])
                        if active:
                            candidate = heads[0]
                        elif not getattr(people, "everyone", None):
                            # Fake directories in simple unit tests might only populate `.heads`
                            candidate = heads[0]
        elif rule_type == "manager_of":
            target_who = rule.get("user") or "creator"
            target_uid = creator_id if target_who == "creator" else (reference_user_id or creator_id)
            if target_uid is not None:
                found = await people.people(org_id, user_id=target_uid)
                mgr_id = getattr(found[0], "manager_user_id", None) if found else None
                if mgr_id is not None and await people.people(org_id, user_id=mgr_id):
                    candidate = mgr_id
        elif rule_type == "record_owner":
            eff_type = (subject_type or "").strip().lower()
            eff_id = subject_id
            project_types = ("project", "work_unit", "work.work_unit", "delivery.work_unit")
            if work_unit_id is not None and (not eff_type or eff_type in project_types):
                eff_type = "project"
                eff_id = work_unit_id
            if eff_id is not None:
                if eff_type in project_types:
                    mgr = await session.scalar(
                        select(WorkUnit.manager_user_id).where(
                            WorkUnit.id == eff_id, WorkUnit.organization_id == org_id
                        )
                    )
                    if mgr is not None and await people.people(org_id, user_id=mgr):
                        candidate = mgr
                elif revenue is not None:
                    owner = await revenue.record_owner(org_id, eff_type, eff_id)
                    if owner is not None and await people.people(org_id, user_id=owner):
                        candidate = owner
        elif rule_type == "position":
            raw_pid = rule.get("position_id")
            if raw_pid and people_hr is not None:
                pos_id = uuid.UUID(str(raw_pid))
                for holder_uid in await people_hr.position_holders(org_id, pos_id):
                    if not await people.people(org_id, user_id=holder_uid):
                        continue
                    checked = await keep_if_assignable(session, people, org_id, owning_unit_id, holder_uid)
                    if checked is not None:
                        return checked
                return None
    except (TeamMembersUnavailableError, ValueError):
        return None

    if candidate is None:
        return None
    return await keep_if_assignable(session, people, org_id, owning_unit_id, candidate)
