"""Combined Plan & Goals query (`GET /plan`): goals -> KPIs (with results) -> initiatives -> milestones."""
from decimal import Decimal
from typing import Optional
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

import permissions
from models.performance import GoalKPI, KPIDefinition
from models.planning import Initiative, InitiativeMilestone, PlanningPeriod, StrategicGoal
from schemas.kpi import KpiScope, ScorecardKpi
from schemas.plan import PlanGoalResponse, PlanInitiativeResponse, PlanResponse
from schemas.planning import GoalScope, PeriodRef
from services import kpi_engine, kpi_service, planning_service
from services.common import Directory
from services.identity_client import Actor


async def get_plan(
    session: AsyncSession,
    actor: Actor,
    directory: Directory,
    period_id: Optional[uuid.UUID],
    status: Optional[str],
    owner_user_id: Optional[uuid.UUID],
) -> PlanResponse:
    """
    Build the nested goals -> KPIs -> initiatives -> milestones tree in one read for Plan & Goals screens.
    Respects `RESULT_READ` (`only_own`) and `INITIATIVE_READ` so callers without those permissions never
    see restricted sub-sections or fail with 403 when browsing goals.
    """
    selected_period: Optional[PlanningPeriod] = None
    if period_id is not None:
        selected_period = await planning_service.period_reference(session, actor.organization_id, period_id)

    query = select(StrategicGoal).where(StrategicGoal.organization_id == actor.organization_id)
    if selected_period is not None:
        overlapping_periods = select(PlanningPeriod.id).where(
            PlanningPeriod.organization_id == actor.organization_id,
            PlanningPeriod.start_date <= selected_period.end_date,
            PlanningPeriod.end_date >= selected_period.start_date,
        )
        query = query.where(or_(StrategicGoal.period_id.is_(None), StrategicGoal.period_id.in_(overlapping_periods)))
    if status is not None:
        query = query.where(StrategicGoal.status == status)
    if owner_user_id is not None:
        query = query.where(StrategicGoal.owner_user_id == owner_user_id)

    goals = list((await session.execute(query.order_by(StrategicGoal.code))).scalars().all())
    if not goals:
        return PlanResponse(
            period=PeriodRef(id=selected_period.id, name=selected_period.name) if selected_period else None,
            goals=[],
        )

    goal_ids = [g.id for g in goals]
    period_ids = {g.period_id for g in goals if g.period_id is not None}
    periods_by_id = {
        p.id: p
        for p in (
            await session.execute(select(PlanningPeriod).where(PlanningPeriod.id.in_(period_ids)))
        ).scalars().all()
    } if period_ids else {}

    # Load all goal -> KPI links upfront.
    kpi_links = (
        await session.execute(
            select(GoalKPI, KPIDefinition)
            .join(KPIDefinition, KPIDefinition.id == GoalKPI.kpi_definition_id)
            .where(GoalKPI.goal_id.in_(goal_ids))
            .order_by(KPIDefinition.code)
        )
    ).all()
    kpis_by_goal: dict[uuid.UUID, list[tuple[GoalKPI, KPIDefinition]]] = {}
    for link, kpi in kpi_links:
        kpis_by_goal.setdefault(link.goal_id, []).append((link, kpi))

    # Load initiatives and their milestones upfront when caller has initiative read permission.
    initiatives_by_goal: dict[uuid.UUID, list[PlanInitiativeResponse]] = {}
    if actor.has(permissions.INITIATIVE_READ):
        init_rows = list(
            (
                await session.execute(
                    select(Initiative)
                    .where(Initiative.organization_id == actor.organization_id, Initiative.goal_id.in_(goal_ids))
                    .order_by(Initiative.code)
                )
            ).scalars().all()
        )
        init_ids = [i.id for i in init_rows]
        milestones_by_init: dict[uuid.UUID, list[InitiativeMilestone]] = {}
        if init_ids:
            ms_rows = (
                await session.execute(
                    select(InitiativeMilestone)
                    .where(InitiativeMilestone.initiative_id.in_(init_ids))
                    .order_by(InitiativeMilestone.due_date, InitiativeMilestone.id)
                )
            ).scalars().all()
            for ms in ms_rows:
                milestones_by_init.setdefault(ms.initiative_id, []).append(ms)

        for init in init_rows:
            ms_list = milestones_by_init.get(init.id, [])
            progress = (
                round(sum(float(m.progress_pct) for m in ms_list) / len(ms_list), 2) if ms_list else None
            )
            init_check_in = await planning_service.latest_check_in(session, initiative_id=init.id)
            initiatives_by_goal.setdefault(init.goal_id, []).append(
                PlanInitiativeResponse(
                    id=init.id,
                    goal_id=init.goal_id,
                    code=init.code,
                    name=init.name,
                    owner=await directory.user(init.owner_user_id),
                    start_date=init.start_date,
                    end_date=init.end_date,
                    status=init.status,
                    linked_work_unit_id=init.linked_work_unit_id,
                    progress_pct=progress,
                    latest_check_in=(
                        await planning_service.check_in_response(init_check_in, directory) if init_check_in else None
                    ),
                    milestones=[planning_service._milestone_response(m) for m in ms_list],
                )
            )

    can_read_results = actor.has(permissions.RESULT_READ)
    own_results_only = actor.only_own(permissions.RESULT_READ) if can_read_results else False
    refs = kpi_service._Refs(session)

    nodes: dict[uuid.UUID, PlanGoalResponse] = {}
    for goal in goals:
        eval_period_id = selected_period.id if selected_period is not None else goal.period_id
        include_results = can_read_results and (not own_results_only or goal.owner_user_id == actor.user_id)
        scope_key = kpi_engine.scope_key(KpiScope(unit_id=goal.scope_unit_id, vertical_id=goal.scope_vertical_id))

        kpi_items: list[ScorecardKpi] = []
        weighted: list[kpi_service._Weighted] = []
        for link, kpi in kpis_by_goal.get(goal.id, []):
            result_resp = None
            if include_results and eval_period_id is not None:
                found = await kpi_engine.find_result(session, kpi.id, eval_period_id, scope_key)
                if found is not None:
                    result_resp = await kpi_service.result_response(found, refs)
                    if result_resp.achievement_pct is not None:
                        weighted.append(kpi_service._Weighted(float(link.weight), result_resp.achievement_pct))
            kpi_items.append(
                ScorecardKpi(kpi_code=kpi.code, name=kpi.name, weight=float(link.weight), result=result_resp)
            )

        score = kpi_service._goal_score(weighted)
        computed = (
            kpi_engine.rag(Decimal(str(score)), kpi_engine.DEFAULT_GREEN, kpi_engine.DEFAULT_AMBER)
            if score is not None
            else None
        )
        goal_check_in = await planning_service.latest_check_in(session, goal_id=goal.id)
        check_in_resp = await planning_service.check_in_response(goal_check_in, directory) if goal_check_in else None
        goal_period = periods_by_id.get(goal.period_id) if goal.period_id else None

        nodes[goal.id] = PlanGoalResponse(
            id=goal.id,
            code=goal.code,
            name=goal.name,
            description=goal.description,
            perspective=goal.perspective,
            period=PeriodRef(id=goal_period.id, name=goal_period.name) if goal_period else None,
            parent_goal_id=goal.parent_goal_id,
            scope=GoalScope(unit_id=goal.scope_unit_id, vertical_id=goal.scope_vertical_id),
            owner=await directory.user(goal.owner_user_id),
            priority=goal.priority,
            status=goal.status,
            version=goal.version,
            score_pct=score,
            computed_rag=computed,
            latest_check_in=check_in_resp,
            disagreement=bool(goal_check_in and computed and goal_check_in.rag != computed),
            kpis=kpi_items,
            initiatives=initiatives_by_goal.get(goal.id, []),
            children=[],
        )

    roots: list[PlanGoalResponse] = []
    for goal in goals:
        node = nodes[goal.id]
        if goal.parent_goal_id and goal.parent_goal_id in nodes:
            nodes[goal.parent_goal_id].children.append(node)
        else:
            roots.append(node)

    return PlanResponse(
        period=PeriodRef(id=selected_period.id, name=selected_period.name) if selected_period else None,
        goals=roots,
    )
