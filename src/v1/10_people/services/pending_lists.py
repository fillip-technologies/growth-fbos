"""
Company-wide lists of requests waiting on someone (gap plan R8): overtime claims, attendance
regularisations and bonuses, each with the employee's id and name, for the approval dashboard.

Each list is guarded by the permission that decides the request, and covers the employees that
permission reaches (the caller's whole organization, or the units it is granted for).
"""

from typing import Any, Optional
import uuid

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.worker import Worker

MAX_ROWS = 500


def worker_name(first_name: Optional[str], last_name: Optional[str]) -> str:
    return f"{first_name or ''} {last_name or ''}".strip()


async def rows_with_names(
    session: AsyncSession,
    model: Any,
    organization_id: uuid.UUID,
    worker_ids: Optional[Select],
    status: Optional[str],
    limit: int,
) -> list[tuple[Any, str]]:
    """(record, employee name) for the organization's records of `model`, oldest first."""
    query = (
        select(model, Worker.first_name, Worker.last_name)
        .join(Worker, Worker.id == model.worker_id)
        .where(model.organization_id == organization_id)
    )
    if worker_ids is not None:
        query = query.where(model.worker_id.in_(worker_ids))
    if status:
        query = query.where(model.status == status)
    query = query.order_by(model.created_at.asc(), model.id.asc()).limit(min(limit, MAX_ROWS))
    return [(row[0], worker_name(row[1], row[2])) for row in (await session.execute(query)).all()]


def with_name(schema: Any, record: Any, name: str) -> Any:
    return schema.model_validate(record).model_copy(update={"worker_name": name})
