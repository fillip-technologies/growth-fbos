"""Internal subject impact & cleanup for Finance (unlink expenses from deleted projects)."""

import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.finance import Expense

WORK_UNIT_ALIASES = frozenset({"delivery.work_unit", "delivery.project", "work.work_unit", "work_unit", "project"})


async def get_subject_impact(
    session: AsyncSession,
    organization_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
) -> dict[str, list[dict]]:
    if subject_type.strip().lower() not in WORK_UNIT_ALIASES:
        return {"deletes": [], "unlinks": []}
    expense_count = int(
        (
            await session.execute(
                select(func.count())
                .select_from(Expense)
                .where(Expense.organization_id == organization_id, Expense.work_unit_id == subject_id)
            )
        ).scalar_one()
        or 0
    )
    unlinks = [{"kind": "expenses", "label": "Expenses", "count": expense_count}] if expense_count > 0 else []
    return {"deletes": [], "unlinks": unlinks}


async def delete_subject(
    session: AsyncSession,
    organization_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
) -> None:
    if subject_type.strip().lower() not in WORK_UNIT_ALIASES:
        return
    await session.execute(
        update(Expense)
        .where(Expense.organization_id == organization_id, Expense.work_unit_id == subject_id)
        .values(work_unit_id=None)
    )
