"""Numbered pages for lists that page by cursor.

A list paged by number (`page=` on the route) skips `(page - 1) * limit` rows of the same order
the cursor walks and answers `page.total`, so a screen can show "26-50 of 312" and jump to a page.
Without `page` the list pages by cursor as before.
"""

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def count_rows(session: AsyncSession, query: Select) -> int:
    """How many rows `query` matches (its filters only: order, limit and offset are ignored)."""
    counted = query.order_by(None).limit(None).offset(None).subquery()
    return (await session.execute(select(func.count()).select_from(counted))).scalar_one()


def page_offset(page: int, limit: int) -> int:
    """Rows before page `page` (from 1) of `limit` rows."""
    return (page - 1) * limit
