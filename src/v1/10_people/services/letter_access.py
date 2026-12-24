"""
Access rules for HR letters.

On the HR side, letter access and pay access are two separate reaches: for any type in `PAY_TYPES`,
both `people.letter.*` and `people.compensation.*` must cover the employee (not a union).
Anyone outside reach, in another organization, or missing pay access gets 404 `LetterNotFoundError`
and sees nothing in lists. On the HR side a caller never sees a draft or cancelled letter addressed
to themself, and any write on a letter addressed to themself is refused.
"""

import uuid

from sqlalchemy import ColumnElement, and_, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import LetterNotFoundError, SelfApprovalError
from models.hr_letter import HrLetter
from models.worker import Worker
import permissions
from services.access_scope import is_own_record, worker_ids_in, worker_scope
from services.identity_client import Actor
from services.letter_types import PAY_TYPES

HIDDEN_OWN_STATUSES = ("draft", "cancelled")
EMPLOYEE_STATUSES = ("issued", "acknowledged", "refused", "replaced", "filed")


def can_read_worker_letter(actor: Actor, letter_type: str, worker: Worker) -> bool:
    if not worker_scope(actor, permissions.LETTER_READ).covers(worker):
        return False
    if letter_type in PAY_TYPES and not worker_scope(actor, permissions.COMPENSATION_READ).covers(worker):
        return False
    return True


def can_manage_worker_letter(actor: Actor, letter_type: str, worker: Worker) -> bool:
    if is_own_record(actor, worker):
        return False
    if not worker_scope(actor, permissions.LETTER_MANAGE).covers(worker):
        return False
    if letter_type in PAY_TYPES and not worker_scope(actor, permissions.COMPENSATION_MANAGE).covers(worker):
        return False
    return True


def require_worker_for_create(actor: Actor, letter_type: str, worker: Worker) -> None:
    """Enforce HR manage + pay manage (when applicable) and refuse acting on oneself."""
    if not worker_scope(actor, permissions.LETTER_MANAGE).covers(worker):
        raise LetterNotFoundError()
    if letter_type in PAY_TYPES and not worker_scope(actor, permissions.COMPENSATION_MANAGE).covers(worker):
        raise LetterNotFoundError()
    if is_own_record(actor, worker):
        raise SelfApprovalError("You cannot create a letter addressed to yourself")


def list_filters(actor: Actor) -> list[ColumnElement[bool]]:
    """SQL conditions matching `load_for_read` so list pages and cursors never leak hidden letters."""
    conditions: list[ColumnElement[bool]] = [HrLetter.organization_id == actor.organization_id]

    letter_ids = worker_ids_in(worker_scope(actor, permissions.LETTER_READ), actor.organization_id)
    if letter_ids is not None:
        conditions.append(HrLetter.worker_id.in_(letter_ids))

    pay_scope = worker_scope(actor, permissions.COMPENSATION_READ)
    pay_ids = worker_ids_in(pay_scope, actor.organization_id)
    if pay_ids is not None:
        conditions.append(
            or_(HrLetter.letter_type.notin_(PAY_TYPES), HrLetter.worker_id.in_(pay_ids))
        )

    own_worker_ids = select(Worker.id).where(
        Worker.organization_id == actor.organization_id,
        Worker.user_id == actor.user_id,
    )
    conditions.append(
        not_(and_(HrLetter.status.in_(HIDDEN_OWN_STATUSES), HrLetter.worker_id.in_(own_worker_ids)))
    )
    return conditions


async def _load_letter_and_worker(
    session: AsyncSession, organization_id: uuid.UUID, letter_id: uuid.UUID, *, for_update: bool = False
) -> tuple[HrLetter, Worker]:
    stmt = select(HrLetter).where(HrLetter.id == letter_id, HrLetter.organization_id == organization_id)
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    letter = (await session.execute(stmt)).scalar_one_or_none()
    if letter is None:
        raise LetterNotFoundError()
    worker = (
        await session.execute(
            select(Worker).where(Worker.id == letter.worker_id, Worker.organization_id == organization_id)
        )
    ).scalar_one_or_none()
    if worker is None:
        raise LetterNotFoundError()
    return letter, worker


async def load_for_read(
    session: AsyncSession, actor: Actor, letter_id: uuid.UUID
) -> tuple[HrLetter, Worker]:
    letter, worker = await _load_letter_and_worker(session, actor.organization_id, letter_id)
    if not can_read_worker_letter(actor, letter.letter_type, worker):
        raise LetterNotFoundError()
    if is_own_record(actor, worker) and letter.status in HIDDEN_OWN_STATUSES:
        raise LetterNotFoundError()
    return letter, worker


async def load_for_write(
    session: AsyncSession, actor: Actor, letter_id: uuid.UUID, *, for_update: bool = False
) -> tuple[HrLetter, Worker]:
    letter, worker = await _load_letter_and_worker(session, actor.organization_id, letter_id, for_update=for_update)
    if not worker_scope(actor, permissions.LETTER_MANAGE).covers(worker):
        raise LetterNotFoundError()
    if letter.letter_type in PAY_TYPES and not worker_scope(actor, permissions.COMPENSATION_MANAGE).covers(worker):
        raise LetterNotFoundError()
    if is_own_record(actor, worker):
        # Hide own draft/cancelled completely on the HR side; refuse edits on visible own letters.
        if letter.status in HIDDEN_OWN_STATUSES:
            raise LetterNotFoundError()
        raise SelfApprovalError("You cannot change a letter addressed to yourself")
    return letter, worker


async def load_for_employee(
    session: AsyncSession, actor: Actor, letter_id: uuid.UUID, *, for_update: bool = False
) -> tuple[HrLetter, Worker]:
    letter, worker = await _load_letter_and_worker(session, actor.organization_id, letter_id, for_update=for_update)
    if not is_own_record(actor, worker) or letter.status not in EMPLOYEE_STATUSES:
        raise LetterNotFoundError()
    return letter, worker
