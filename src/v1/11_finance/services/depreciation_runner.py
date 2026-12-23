"""Last month's depreciation, posted by the background loop for organizations that switched it on."""
from datetime import timedelta
import logging
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from exceptions import FinanceServiceError
from finance.errors import FinanceError
from models.finance import FinanceSettings
from services import fixed_assets
from services.books_lock import india_today

logger = logging.getLogger("finance.depreciation_runner")


async def run_depreciation(session_factory: async_sessionmaker[AsyncSession]) -> int:
    """Entries posted. One organization's failure (a locked month, say) does not stop the others."""
    month = (india_today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    async with session_factory() as session:
        organizations = list((await session.execute(
            select(FinanceSettings.organization_id).where(FinanceSettings.auto_depreciation.is_(True))
        )).scalars())
    total = 0
    for org_id in organizations:
        async with session_factory() as session:
            try:
                posted, _amount = await fixed_assets.run_month(session, org_id, month, uuid.UUID(int=0))
                await session.commit()
                total += posted
            except IntegrityError:  # another runner posted it first
                await session.rollback()
            except (FinanceServiceError, FinanceError, SQLAlchemyError) as exc:
                await session.rollback()
                logger.warning("Depreciation for organization %s failed: %s", org_id, exc)
    return total
