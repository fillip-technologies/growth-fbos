"""
A retainer whose end date has passed is finished once nothing on it is left to bill (retainer
plan, after B7): `terminated` when it was ended with notice, else `completed`. A part last month
billed after it (arrears, fees on ad spend) keeps it active until that line is invoiced or
skipped, so the recurring loop still drafts it. Contracts without a recurring fee are left to
people, as before.

Run by the recurring billing loop (RECURRING_BILLING_INTERVAL_SECONDS, live server only).
"""

from datetime import date
import logging

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.billing import BillingSchedule, BillingScheduleLine
from models.contract import Contract, ContractPaymentTerm
from services.contract_term_sync import queue_contract_terms

logger = logging.getLogger("revenue.contract_lifecycle")

LEFT_TO_BILL = ("planned", "ready")


async def close_finished_retainers(session: AsyncSession, today: date) -> int:
    """Moves running retainers that ended before `today` with nothing left to bill to their end status."""
    has_fee = exists().where(
        ContractPaymentTerm.contract_id == Contract.id, ContractPaymentTerm.trigger_type == "recurring"
    )
    left = exists().where(
        BillingSchedule.context_id == Contract.id,
        BillingScheduleLine.schedule_id == BillingSchedule.id,
        BillingScheduleLine.status.in_(LEFT_TO_BILL),
    )
    finished = (await session.execute(
        select(Contract).where(
            Contract.status == "active", Contract.end_date.is_not(None), Contract.end_date < today, has_fee, ~left,
        )
    )).scalars().all()
    for contract in finished:
        contract.status = "terminated" if contract.notice_given_on else "completed"
        contract.version += 1
        await queue_contract_terms(session, contract)
    await session.flush()
    if finished:
        logger.info("Closed %d finished retainers", len(finished))
    return len(finished)
