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

from models.disciplinary_case import DisciplinaryCase
from models.hr_letter import HrLetter, LetterTemplate
from models.progression import CompensationRevision
from models.worker import Worker
from services.discipline_rules import (
    CASE_SOURCE,
    CATEGORY_LABELS,
    DECISION_LABELS,
    format_months,
    notice_key,
    warning_key,
)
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


def _case_common_values(worker: Worker, case: DisciplinaryCase) -> dict[str, Optional[str]]:
    return {
        "employee_name": f"{worker.first_name} {worker.last_name}".strip(),
        "employee_code": worker.worker_code,
        "designation": worker.designation,
        "case_code": case.code,
        "category": CATEGORY_LABELS.get(case.category, case.category),
        "incident_date": format_date(case.incident_date),
        "incident_details": case.description,
    }


def _explanation_notice_values(worker: Worker, case: DisciplinaryCase) -> dict[str, Optional[str]]:
    return {
        **_case_common_values(worker, case),
        "reply_due_date": format_date(case.reply_due_date) if case.reply_due_date else None,
    }


def _warning_values(worker: Worker, case: DisciplinaryCase) -> dict[str, Optional[str]]:
    return {
        **_case_common_values(worker, case),
        "warning_level": DECISION_LABELS.get(case.decision or "", case.decision or ""),
        "decision_reason": case.decision_reason,
        "active_months": format_months(case.active_months) if case.active_months else None,
    }


async def fill_explanation_notice_draft(
    session: AsyncSession, letter: HrLetter, worker: Worker, case: DisciplinaryCase
) -> HrLetter:
    letter_type: LetterType = get_letter_type("explanation_notice")
    template = await find_template(session, case.organization_id, letter_type.code)
    values = _explanation_notice_values(worker, case)
    letter.subject = fill(template.subject if template else letter_type.subject, values)[:255]
    letter.body = fill(template.body if template else letter_type.body, values)
    letter.fields = values
    letter.template_version = template.version if template else 0
    await session.flush()
    return letter


async def draft_explanation_notice_letter(
    session: AsyncSession, worker: Worker, case: DisciplinaryCase, created_by: Optional[uuid.UUID] = None
) -> HrLetter:
    letter = HrLetter(
        organization_id=case.organization_id,
        worker_id=worker.id,
        letter_type="explanation_notice",
        status="draft",
        subject="",
        body="",
        fields={},
        template_version=0,
        source_type=CASE_SOURCE,
        source_id=case.id,
        live_key=notice_key(case.id),
        created_by=created_by,
    )
    session.add(letter)
    return await fill_explanation_notice_draft(session, letter, worker, case)


async def draft_warning_letter(
    session: AsyncSession, worker: Worker, case: DisciplinaryCase, created_by: Optional[uuid.UUID] = None
) -> HrLetter:
    letter_type: LetterType = get_letter_type("warning")
    template = await find_template(session, case.organization_id, letter_type.code)
    values = _warning_values(worker, case)
    letter = HrLetter(
        organization_id=case.organization_id,
        worker_id=worker.id,
        letter_type=letter_type.code,
        status="draft",
        subject=fill(template.subject if template else letter_type.subject, values)[:255],
        body=fill(template.body if template else letter_type.body, values),
        fields=values,
        template_version=template.version if template else 0,
        source_type=CASE_SOURCE,
        source_id=case.id,
        live_key=warning_key(case.id),
        created_by=created_by,
    )
    session.add(letter)
    await session.flush()
    return letter
