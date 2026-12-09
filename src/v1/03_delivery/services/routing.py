"""
Routing: which team a kind of work goes to, and the requests people send to other teams.

A routing rule (models/routing.py) names a task type or a discipline, and the team that does that
work. Legacy rules or lookups carrying a vertical_id ignore vertical_id with a deprecation
warning (C1.3); the most specific active rule decides:

1. the rule for task type T;
2. the rule for discipline D.

Only one active rule may cover the same task type or discipline, so this order alone decides.
Without rules nothing is routed: tasks keep the team they are given.

A request is a task someone asks another team for without managing tasks. It is allowed only
when the rule that routes that work accepts requests, and it lands unassigned in that rule's
team queue (`source="request"`). The person who asked watches it and finds it in "My requests".
"""
from datetime import datetime, timezone
import logging
from typing import Iterable, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import DuplicateRoutingRuleError, NotRequestableError, RoutingRuleNotFoundError, ValidationFailedError
from models.routing import RoutingRule
from models.task import Task, TaskWatcher
from models.task_template import TaskType
from schemas.common import PageResponse
from schemas.routing import (
    RequestableType,
    RequestableTypesResponse,
    RequestCreate,
    RouteResponse,
    RoutingRuleCreate,
    RoutingRuleResponse,
    RoutingRuleUpdate,
)
from schemas.tasks import TaskCreate, TaskResponse
from services.assignees import PeopleDirectory
import services.notifications as notify
from services.pagination import paginate
from services.refs import unit_ref, vertical_ref
from services.settings import team_alerts
from services.task_profiles import load_profiles
from services.tasks import create_task, task_type_by_code, visible_task_types
from services.versions import check_if_match

logger = logging.getLogger(__name__)

# How specifically a rule covers some work: (kind, deprecated_vertical_flag), lower first.
_BY_TYPE, _BY_DISCIPLINE = 0, 1
_UNIT_ONLY, _LEGACY_VERTICAL = 0, 1


def _specificity(rule: RoutingRule, task_type_code: str, discipline: str) -> Optional[tuple[int, int]]:
    """Where `rule` stands for this work in the order above; None when it doesn't cover it."""
    if rule.task_type_code is not None:
        if rule.task_type_code != task_type_code:
            return None
        kind = _BY_TYPE
    elif rule.discipline == discipline:
        kind = _BY_DISCIPLINE
    else:
        return None
    if rule.vertical_id is not None:
        logger.warning(
            "Ignoring deprecated vertical_id=%s on routing_rule %s (C1.3)",
            rule.vertical_id,
            rule.id,
        )
        return kind, _LEGACY_VERTICAL
    return kind, _UNIT_ONLY


def _deciding_rule(rules: Iterable[RoutingRule], task_type_code: str, discipline: str) -> Optional[RoutingRule]:
    """The most specific of the active `rules` covering the work, or None."""
    covering = [(rank, rule) for rule in rules if (rank := _specificity(rule, task_type_code, discipline)) is not None]
    if not covering:
        return None
    # Duplicates are refused, but if legacy vertical rules coexist with a unit-only rule, unit-only decides first, then oldest.
    return min(covering, key=lambda pair: (pair[0], pair[1].created_at, str(pair[1].id)))[1]


async def _active_rules(session: AsyncSession, org_id: uuid.UUID) -> list[RoutingRule]:
    query = select(RoutingRule).where(RoutingRule.organization_id == org_id, RoutingRule.active.is_(True))
    return list((await session.execute(query)).scalars().all())


def _rule_response(rule: RoutingRule) -> RoutingRuleResponse:
    return RoutingRuleResponse(
        id=rule.id,
        task_type_code=rule.task_type_code,
        discipline=rule.discipline,
        vertical=vertical_ref(rule.vertical_id),
        unit=unit_ref(rule.unit_id),
        accepts_requests=rule.accepts_requests,
        active=rule.active,
        version=rule.version,
        created_at=rule.created_at,
        updated_at=rule.updated_at,
    )


# --- Routing -----------------------------------------------------------------


async def route(
    session: AsyncSession, org_id: uuid.UUID, task_type_code: str, vertical_id: Optional[uuid.UUID] = None
) -> RouteResponse:
    """The team this kind of work goes to (none without a rule covering it), for the task forms."""
    if vertical_id is not None:
        logger.warning("Ignoring deprecated vertical_id=%s on task-routing lookup (C1.3)", vertical_id)
    task_type, profile = await task_type_by_code(session, org_id, task_type_code)
    rule = _deciding_rule(await _active_rules(session, org_id), task_type.code, profile.discipline)
    if rule is None:
        return RouteResponse()
    return RouteResponse(unit=unit_ref(rule.unit_id), rule_id=rule.id, accepts_requests=rule.accepts_requests)


# --- Rules -------------------------------------------------------------------


async def list_rules(
    session: AsyncSession, org_id: uuid.UUID, include_inactive: bool, limit: int, cursor: Optional[str]
) -> PageResponse[RoutingRuleResponse]:
    """The organization's rules, oldest first."""
    query = select(RoutingRule).where(RoutingRule.organization_id == org_id)
    if not include_inactive:
        query = query.where(RoutingRule.active.is_(True))
    rows, page = await paginate(session, query, RoutingRule, limit, cursor, order_by=RoutingRule.created_at)
    return PageResponse(data=[_rule_response(rule) for rule in rows], page=page)


async def _refuse_duplicate(session: AsyncSession, org_id: uuid.UUID, rule: RoutingRule | RoutingRuleCreate) -> None:
    """Only one active rule may cover the same work: same task type or discipline."""

    def same(column, value):
        return column.is_(None) if value is None else column == value

    query = select(RoutingRule.id).where(
        RoutingRule.organization_id == org_id,
        RoutingRule.active.is_(True),
        same(RoutingRule.task_type_code, rule.task_type_code),
        same(RoutingRule.discipline, rule.discipline),
    )
    if isinstance(rule, RoutingRule):
        query = query.where(RoutingRule.id != rule.id)
    existing = (await session.execute(query.limit(1))).scalar_one_or_none()
    if existing is not None:
        raise DuplicateRoutingRuleError(str(existing))


async def create_rule(session: AsyncSession, org_id: uuid.UUID, data: RoutingRuleCreate) -> RoutingRuleResponse:
    if data.vertical_id is not None:
        logger.warning("Ignoring deprecated vertical_id=%s when creating routing rule (C1.3)", data.vertical_id)
    if data.task_type_code:
        await task_type_by_code(session, org_id, data.task_type_code)
    await _refuse_duplicate(session, org_id, data)
    rule = RoutingRule(
        organization_id=org_id,
        task_type_code=data.task_type_code,
        discipline=data.discipline,
        vertical_id=None,
        unit_id=data.unit_id,
        accepts_requests=data.accepts_requests,
        active=True,
        version=1,
    )
    session.add(rule)
    await session.flush()
    return _rule_response(rule)


async def update_rule(
    session: AsyncSession, org_id: uuid.UUID, rule_id: uuid.UUID, data: RoutingRuleUpdate, if_match: Optional[str]
) -> RoutingRuleResponse:
    """Change a rule's team or whether it takes requests, or turn it off and on (If-Match: its version)."""
    rule = (
        await session.execute(select(RoutingRule).where(RoutingRule.id == rule_id, RoutingRule.organization_id == org_id))
    ).scalars().first()
    if rule is None:
        raise RoutingRuleNotFoundError(str(rule_id))
    check_if_match(if_match, rule.version)
    if data.active and not rule.active:
        await _refuse_duplicate(session, org_id, rule)

    # None means "leave it": none of these can be empty.
    for key, value in data.model_dump(exclude_unset=True, exclude_none=True).items():
        setattr(rule, key, value)
    rule.version += 1
    rule.updated_at = datetime.now(timezone.utc)
    await session.flush()
    return _rule_response(rule)


# --- Requests ----------------------------------------------------------------


async def requestable_types(session: AsyncSession, org_id: uuid.UUID) -> RequestableTypesResponse:
    """
    What people may ask other teams for: each usable task type whose deciding rule takes requests.
    Worked out with the same order as routing, so a type listed here is one a request for it is
    accepted.
    """
    rules = await _active_rules(session, org_id)
    if not any(rule.accepts_requests for rule in rules):
        return RequestableTypesResponse(data=[])

    task_types = list(
        (await session.execute(select(TaskType).where(visible_task_types(org_id)).order_by(TaskType.name))).scalars().all()
    )
    profiles = await load_profiles(session, {t.id for t in task_types})

    offered: list[RequestableType] = []
    for task_type in task_types:
        profile = profiles[task_type.id]
        if profile.archived:
            continue
        rule = _deciding_rule(rules, task_type.code, profile.discipline)
        if rule is None or not rule.accepts_requests:
            continue
        offered.append(
            RequestableType(
                task_type_code=task_type.code,
                name=task_type.name,
                discipline=profile.discipline,
                vertical=None,
                unit=unit_ref(rule.unit_id),
            )
        )
    return RequestableTypesResponse(data=offered)


async def create_request(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    data: RequestCreate,
    people: PeopleDirectory,
    asker_units: frozenset[uuid.UUID] = frozenset(),
) -> TaskResponse:
    """
    Ask the team that does this kind of work for it: a task in that team's queue, which the asker
    watches. `from_unit_id`, one of the asker's own teams (`asker_units`), is the work's origin.
    """
    if data.from_unit_id is not None and data.from_unit_id not in asker_units:
        raise ValidationFailedError("from_unit_id", "Choose one of your own teams")
    task_type, profile = await task_type_by_code(session, org_id, data.task_type_code)
    if data.vertical_id is not None:
        logger.warning("Ignoring deprecated vertical_id=%s when routing request (C1.3)", data.vertical_id)

    rule = _deciding_rule(await _active_rules(session, org_id), task_type.code, profile.discipline)
    if rule is None or not rule.accepts_requests:
        raise NotRequestableError(task_type.code)

    task = await create_task(
        session,
        org_id,
        user_id,
        TaskCreate(
            title=data.title,
            description=data.description,
            task_type_code=task_type.code,
            subject=data.subject,
            owning_unit_id=rule.unit_id,
            priority=data.priority,
            due_at=data.due_at,
            attributes=data.attributes,
            parent_task_id=data.parent_task_id,
        ),
        people,
        source="request",
        origin_unit_id=data.from_unit_id,
    )
    session.add(TaskWatcher(task_id=task.id, user_id=user_id))
    # Nobody has it yet (the team's policy gave it to no one): the team's head hears about it.
    if task.assignee is None and await team_alerts(session, org_id):
        notify.request_for_team(session, await session.get(Task, task.id), user_id)
    await session.flush()
    return task
