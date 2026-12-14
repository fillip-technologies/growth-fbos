"""Makes recurring fee lines ahead as time passes (retainer plan B1), and drafts the invoice of
each one whose billing day has come (B2, when the company's `recurring_fee_drafts` is on), then
closes retainers that ended with nothing left to bill (services/contract_lifecycle.py).

A contract's recurring payment term bills every calendar period for as long as the contract runs.
Its schedule holds this period's line and the next; this loop adds the next ones as months pass.
Off unless RECURRING_BILLING_INTERVAL_SECONDS is set (dev and live share databases: turn it on
where the live service runs only).
"""

import asyncio
from datetime import date
import logging
from typing import Optional

from sqlalchemy.exc import SQLAlchemyError

from database.session import async_session_factory
from services.billing_schedule_service import draft_due_fees, extend_recurring_lines
from services.contract_lifecycle import close_finished_retainers
from services.delivery_client import DeliveryClient

logger = logging.getLogger("revenue.recurring_billing")


async def extend_once(today: date, delivery: Optional[DeliveryClient] = None) -> int:
    try:
        async with async_session_factory() as session:
            added = await extend_recurring_lines(session, today)
            drafted = await draft_due_fees(session, today, delivery)
            await session.commit()
            # After drafting: a last line drafted just now no longer keeps its contract running.
            await close_finished_retainers(session, today)
            await session.commit()
    except SQLAlchemyError as exc:
        logger.warning("Recurring fee lines not made: %s", exc)
        return 0
    if added or drafted:
        logger.info("Made %d recurring fee lines and drafted %d invoices", added, drafted)
    return added


async def run_loop(interval_seconds: int, delivery: Optional[DeliveryClient] = None) -> None:
    while True:
        await extend_once(date.today(), delivery)
        await asyncio.sleep(interval_seconds)


def _report_stopped(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.error("Recurring billing stopped", exc_info=task.exception())


def start_loop(interval_seconds: int, delivery: Optional[DeliveryClient] = None) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(run_loop(interval_seconds, delivery))
    task.add_done_callback(_report_stopped)
    return task
