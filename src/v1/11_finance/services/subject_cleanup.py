"""Internal subject impact & cleanup for Finance (unlink expenses and invoices from deleted projects)."""

import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.finance import Expense
from models.invoice import Invoice
from models.payment import Payment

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
    invoice_count = int(
        await session.scalar(
            select(func.count()).select_from(Invoice)
            .where(Invoice.organization_id == organization_id, Invoice.work_unit_id == subject_id)
        )
        or 0
    )
    payment_count = int(
        await session.scalar(
            select(func.count()).select_from(Payment)
            .where(Payment.organization_id == organization_id, Payment.work_unit_id == subject_id)
        )
        or 0
    )
    unlinks = [{"kind": "expenses", "label": "Expenses", "count": expense_count}] if expense_count > 0 else []
    if invoice_count > 0:
        unlinks.append({"kind": "invoices", "label": "Invoices", "count": invoice_count})
    if payment_count > 0:
        unlinks.append({"kind": "payments", "label": "Payments", "count": payment_count})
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
    await session.execute(
        update(Invoice)
        .where(Invoice.organization_id == organization_id, Invoice.work_unit_id == subject_id)
        .values(work_unit_id=None)
    )
    # Payments keep their customer and amount; only the project link goes. Their books lines keep the old
    # project tag (closed months are not rewritten).
    await session.execute(
        update(Payment)
        .where(Payment.organization_id == organization_id, Payment.work_unit_id == subject_id)
        .values(work_unit_id=None)
    )
