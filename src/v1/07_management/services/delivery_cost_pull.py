"""
Mirrors Delivery cost entries into Management project budgets (C7, same pull pattern as revenue_pull.py).

Delivery owns actual cost realization rows (`cost_entries`), exposed over `/internal/cost-entries`.
Management pulls them into `budget_actuals` for budgets linked to a project (`linked_work_unit_id`)
whose fiscal year covers the cost date and currency matches. Exact `(project_id, category)` line
matches win; if absent and the matching project budget has a single `project_cost` line (as created
when migrating legacy `work_budgets`), that line receives the actual. Zero or ambiguous matches are
counted in `unplaced`, never guessed.
"""

import asyncio
from dataclasses import dataclass
from datetime import date
import logging
from typing import Optional
import uuid

from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from database.session import AsyncSessionLocal
from exceptions import ManagementServiceError
from models.planning import Budget, BudgetActual, BudgetLine, FiscalYear
from schemas.budget import InternalBudgetActualCreate
from services import budget_service
from services.source_clients import DeliveryCostClient, DeliveryCostEntry

logger = logging.getLogger("management.delivery_cost_pull")

FALLBACK_PROJECT_CATEGORY = "project_cost"
SOURCE_PREFIX = "delivery."
CLOSED_YEAR = "closed"


@dataclass(frozen=True)
class CostPullResult:
    mirrored: int
    already_mirrored: int
    unplaced: int


ProjectBudgetLine = tuple[BudgetLine, Budget, FiscalYear]


def _eligible(*columns):
    """Lines on project-scoped budgets approved at least once."""
    return (
        select(*(columns or (BudgetLine, Budget, FiscalYear)))
        .select_from(BudgetLine)
        .join(Budget, Budget.id == BudgetLine.budget_id)
        .join(FiscalYear, FiscalYear.id == Budget.fiscal_year_id)
        .where(
            Budget.linked_work_unit_id.is_not(None),
            or_(Budget.status == "approved", BudgetLine.approved_amount != 0),
        )
    )


async def _project_lines(session: AsyncSession, organization_id: uuid.UUID) -> list[ProjectBudgetLine]:
    rows = await session.execute(_eligible().where(Budget.organization_id == organization_id))
    return [tuple(row) for row in rows.all()]


def _line_for(entry: DeliveryCostEntry, lines: list[ProjectBudgetLine]) -> Optional[BudgetLine]:
    scoped = [
        line
        for line, budget, year in lines
        if (
            budget.linked_work_unit_id == entry.project_id
            and budget.currency.upper() == entry.currency
            and year.start_date <= entry.occurred_on <= year.end_date
        )
    ]
    exact = [line for line in scoped if line.category == entry.category]
    if len(exact) == 1:
        return exact[0]
    if exact:
        return None
    fallback = [line for line in scoped if line.category == FALLBACK_PROJECT_CATEGORY]
    return fallback[0] if len(fallback) == 1 else None


def _event_id(entry: DeliveryCostEntry) -> uuid.UUID:
    return entry.source_event_id or entry.id


async def _mirrored_ids(session: AsyncSession, organization_id: uuid.UUID, ids: list[uuid.UUID]) -> set[uuid.UUID]:
    if not ids:
        return set()
    rows = await session.execute(
        select(BudgetActual.source_event_id)
        .join(BudgetLine, BudgetLine.id == BudgetActual.budget_line_id)
        .join(Budget, Budget.id == BudgetLine.budget_id)
        .where(
            Budget.organization_id == organization_id,
            BudgetActual.source_type.startswith(SOURCE_PREFIX),
            BudgetActual.source_event_id.in_(ids),
        )
    )
    return set(rows.scalars())


def open_window(lines: list[ProjectBudgetLine], today: date) -> Optional[tuple[date, date]]:
    years = [year for _, _, year in lines if year.status != CLOSED_YEAR and year.start_date <= today]
    if not years:
        return None
    return min(y.start_date for y in years), min(max(y.end_date for y in years), today)


async def pull(
    session: AsyncSession, client: DeliveryCostClient, organization_id: uuid.UUID, from_date: date, to_date: date
) -> Optional[CostPullResult]:
    """Mirror Delivery project cost entries for the window. Returns None if Delivery is unavailable."""
    entries = await client.cost_entries(organization_id, from_date, to_date)
    if entries is None:
        return None
    lines = await _project_lines(session, organization_id)
    done = await _mirrored_ids(session, organization_id, [_event_id(e) for e in entries])
    mirrored = already = unplaced = 0
    for entry in entries:
        event_id = _event_id(entry)
        if event_id in done:
            already += 1
            continue
        line = _line_for(entry, lines)
        if line is None:
            unplaced += 1
            continue
        await budget_service.mirror_actual(
            session,
            InternalBudgetActualCreate(
                organization_id=organization_id,
                budget_line_id=line.id,
                amount=entry.amount,
                occurred_on=entry.occurred_on,
                source_type=f"{SOURCE_PREFIX}{entry.source_type}"[:50],
                source_event_id=event_id,
            ),
        )
        done.add(event_id)
        mirrored += 1
    return CostPullResult(mirrored, already, unplaced)


async def run_once(client: DeliveryCostClient, today: Optional[date] = None) -> int:
    today = today or date.today()
    async with AsyncSessionLocal() as session:
        organizations = list((await session.execute(_eligible(Budget.organization_id).distinct())).scalars())
    pulled = 0
    for organization_id in organizations:
        async with AsyncSessionLocal() as session:
            try:
                window = open_window(await _project_lines(session, organization_id), today)
                if window is None:
                    continue
                result = await pull(session, client, organization_id, *window)
                await session.commit()
            except (ManagementServiceError, SQLAlchemyError) as exc:
                await session.rollback()
                logger.warning("Delivery cost entries not pulled for %s: %s", organization_id, exc)
                continue
        if result is None:
            logger.info("Delivery unavailable for %s; will ask again", organization_id)
            continue
        pulled += 1
        if result.unplaced:
            logger.warning("%d cost entry(ies) of %s match no single project budget line", result.unplaced, organization_id)
    return pulled


async def run_forever(client: DeliveryCostClient) -> None:
    while True:
        pulled = await run_once(client)
        logger.info("Delivery cost entries pulled for %d organization(s)", pulled)
        await asyncio.sleep(settings.delivery_cost_pull_interval_seconds)
