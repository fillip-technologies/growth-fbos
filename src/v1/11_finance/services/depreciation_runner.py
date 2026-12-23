"""
Last month's month-end entries, posted by the background loop: depreciation for organizations that
switched it on, and deferred income wherever some is still waiting.
"""
from datetime import timedelta
import logging
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from exceptions import FinanceServiceError
from finance.errors import FinanceError
from models.finance import FinanceSettings
from models.invoice import Invoice
from services import deferred_income, fixed_assets
from services.books_lock import india_today

logger = logging.getLogger("finance.depreciation_runner")


async def run_month_end(session_factory: async_sessionmaker[AsyncSession]) -> int:
    """Entries posted. One organization's failure (a locked month, say) does not stop the others."""
    month = (india_today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    async with session_factory() as session:
        depreciating = (await session.execute(
            select(FinanceSettings.organization_id).where(FinanceSettings.auto_depreciation.is_(True))
        )).scalars().all()
        deferring = (await session.execute(
            select(Invoice.organization_id).where(
                Invoice.doc_type == "tax_invoice", Invoice.deferred_amount > 0, deferred_income.still_deferred(),
            ).distinct()
        )).scalars().all()
    jobs = [(fixed_assets.run_month, org) for org in depreciating] + [(deferred_income.run_month, org) for org in deferring]
    total = 0
    for run_month, org_id in jobs:
        async with session_factory() as session:
            try:
                posted, _amount = await run_month(session, org_id, month, uuid.UUID(int=0))
                await session.commit()
                total += posted
            except IntegrityError:  # another runner posted it first
                await session.rollback()
            except (FinanceServiceError, FinanceError, SQLAlchemyError) as exc:
                await session.rollback()
                logger.warning("Month-end run for organization %s failed: %s", org_id, exc)
    return total
