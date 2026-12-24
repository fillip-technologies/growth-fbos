"""
Drafting letters from what happened to an employee: database only, no network and no PDF, because an
increment letter is drafted inside the transaction that applies the raise.
"""

from decimal import Decimal
import logging
import uuid
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from models.hr_letter import HrLetter, LetterTemplate
from models.progression import CompensationRevision
from models.worker import Worker
from services.letter_types import LetterType, fill, format_date, format_money, format_percent, get_letter_type

logger = logging.getLogger("people.letters")

REVISION_SOURCE = "compensation_revision"


def revision_key(revision_id: uuid.UUID) -> str:
    return f"{REVISION_SOURCE}:{revision_id}"


async def find_template(session: AsyncSession, organization_id: uuid.UUID, code: str) -> Optional[LetterTemplate]:
    return (
        await session.execute(
            select(LetterTemplate).where(LetterTemplate.organization_id == organization_id, LetterTemplate.letter_type == code)
        )
    ).scalar_one_or_none()


def is_raise(revision: CompensationRevision) -> bool:
    """A first salary or a pay cut is not an increment."""
    return revision.previous_annual_ctc > 0 and revision.new_annual_ctc > revision.previous_annual_ctc


def _increment_values(worker: Worker, revision: CompensationRevision, currency: str) -> dict[str, Optional[str]]:
    increase = revision.new_annual_ctc - revision.previous_annual_ctc
    return {
        "employee_name": f"{worker.first_name} {worker.last_name}".strip(),
        "employee_code": worker.worker_code,
        "designation": worker.designation,
        "effective_date": format_date(revision.effective_date),
        "old_ctc": format_money(revision.previous_annual_ctc, currency),
        "new_ctc": format_money(revision.new_annual_ctc, currency),
        "increment_amount": format_money(increase, currency),
        "increment_percent": format_percent(increase * Decimal(100) / revision.previous_annual_ctc),
    }


async def draft_increment_letter(
    session: AsyncSession, worker: Worker, revision: CompensationRevision, currency: str, created_by: Optional[uuid.UUID] = None
) -> HrLetter:
    letter_type: LetterType = get_letter_type("increment")
    template = await find_template(session, revision.organization_id, letter_type.code)
    values = _increment_values(worker, revision, currency)
    letter = HrLetter(
        organization_id=revision.organization_id,
        worker_id=worker.id,
        letter_type=letter_type.code,
        status="draft",
        subject=fill(template.subject if template else letter_type.subject, values)[:255],
        body=fill(template.body if template else letter_type.body, values),
        fields=values,
        template_version=template.version if template else 0,
        source_type=REVISION_SOURCE,
        source_id=revision.id,
        live_key=revision_key(revision.id),
        created_by=created_by,
    )
    session.add(letter)
    await session.flush()
    return letter


async def draft_increment_letter_safely(
    session: AsyncSession, worker: Worker, revision: CompensationRevision, currency: str
) -> None:
    """For the raise itself: it stands whatever happens to its letter, which HR can still make by hand."""
    if not is_raise(revision):
        return
    try:
        async with session.begin_nested():
            await draft_increment_letter(session, worker, revision, currency)
    except (SQLAlchemyError, HTTPException, ValueError):
        logger.exception("No increment letter was drafted for revision %s", revision.id)
