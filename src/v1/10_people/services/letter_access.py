"""
Access rules for HR letters.

On the HR side, letter access and pay access are two separate reaches: for any type in `PAY_TYPES`,
both `people.letter.*` and `people.compensation.*` must cover the employee (not a union).
Anyone outside reach, in another organization, or missing pay access gets 404 `LetterNotFoundError`
and sees nothing in lists. On the HR side a caller never sees a draft or cancelled letter addressed
to themself, and any write on a letter addressed to themself is refused.
"""

from typing import Optional
import uuid

from sqlalchemy import ColumnElement, and_, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import LetterNotFoundError, SelfApprovalError
from models.disciplinary_case import DisciplinaryCase
from models.hr_letter import HrLetter
from models.worker import Worker
import permissions
from services.access_scope import is_own_record, worker_ids_in, worker_scope
from services.discipline_rules import CASE_SOURCE
from services.identity_client import Actor
from services.letter_types import DISCIPLINE_TYPES, PAY_TYPES

HIDDEN_OWN_STATUSES = ("draft", "cancelled")
EMPLOYEE_STATUSES = ("issued", "acknowledged", "refused", "replaced", "filed")


def can_read_worker_letter(actor: Actor, letter_type: str, worker: Worker) -> bool:
    if not worker_scope(actor, permissions.LETTER_READ).covers(worker):
        return False
    if letter_type in PAY_TYPES and not worker_scope(actor, permissions.COMPENSATION_READ).covers(worker):
        return False
    if letter_type in DISCIPLINE_TYPES and not worker_scope(actor, permissions.DISCIPLINE_READ).covers(worker):
        return False
    return True


def can_manage_worker_letter(actor: Actor, letter_type: str, worker: Worker) -> bool:
    if is_own_record(actor, worker):
        return False
    if not worker_scope(actor, permissions.LETTER_MANAGE).covers(worker):
        return False
    if letter_type in PAY_TYPES and not worker_scope(actor, permissions.COMPENSATION_MANAGE).covers(worker):
        return False
    if letter_type in DISCIPLINE_TYPES and not worker_scope(actor, permissions.DISCIPLINE_MANAGE).covers(worker):
        return False
    return True


def require_worker_for_create(actor: Actor, letter_type: str, worker: Worker) -> None:
    """Enforce HR manage + pay/discipline manage (when applicable) and refuse acting on oneself."""
    if not worker_scope(actor, permissions.LETTER_MANAGE).covers(worker):
        raise LetterNotFoundError()
    if letter_type in PAY_TYPES and not worker_scope(actor, permissions.COMPENSATION_MANAGE).covers(worker):
        raise LetterNotFoundError()
    if letter_type in DISCIPLINE_TYPES and not worker_scope(actor, permissions.DISCIPLINE_MANAGE).covers(worker):
        raise LetterNotFoundError()
    if is_own_record(actor, worker):
        raise SelfApprovalError("You cannot create a letter addressed to yourself")


def require_not_warning_reporter(
    actor: Actor, letter: HrLetter, case: Optional[DisciplinaryCase], action: str
) -> None:
    """The person who reported a disciplinary case cannot edit, issue or replace its warning letter."""
    if (
        letter.letter_type == "warning"
        and case is not None
        and case.reported_by == actor.user_id
    ):
        raise SelfApprovalError(f"The person who reported this case cannot {action} its warning letter")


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

    discipline_scope = worker_scope(actor, permissions.DISCIPLINE_READ)
    discipline_ids = worker_ids_in(discipline_scope, actor.organization_id)
    if discipline_ids is not None:
        conditions.append(
            or_(HrLetter.letter_type.notin_(DISCIPLINE_TYPES), HrLetter.worker_id.in_(discipline_ids))
        )

    own_worker_ids = select(Worker.id).where(
        Worker.organization_id == actor.organization_id,
        Worker.user_id == actor.user_id,
    )
    conditions.append(
        not_(and_(HrLetter.status.in_(HIDDEN_OWN_STATUSES), HrLetter.worker_id.in_(own_worker_ids)))
    )
    return conditions


async def _lock_case_if_linked(
    session: AsyncSession, organization_id: uuid.UUID, letter_id: uuid.UUID
) -> Optional[DisciplinaryCase]:
    """Peek at the letter's source without locking so the case row is always locked before the letter."""
    ref = (
        await session.execute(
            select(HrLetter.source_type, HrLetter.source_id).where(
                HrLetter.id == letter_id, HrLetter.organization_id == organization_id
            )
        )
    ).first()
    if ref is None:
        raise LetterNotFoundError()
    source_type, source_id = ref
    if source_type != CASE_SOURCE or source_id is None:
        return None
    return (
        await session.execute(
            select(DisciplinaryCase)
            .where(DisciplinaryCase.id == source_id, DisciplinaryCase.organization_id == organization_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _load_letter_and_worker(
    session: AsyncSession, organization_id: uuid.UUID, letter_id: uuid.UUID, *, for_update: bool = False
) -> tuple[HrLetter, Worker, Optional[DisciplinaryCase]]:
    case: Optional[DisciplinaryCase] = None
    if for_update:
        case = await _lock_case_if_linked(session, organization_id, letter_id)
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
    return letter, worker, case


def _check_write_access(actor: Actor, letter: HrLetter, worker: Worker) -> None:
    if not worker_scope(actor, permissions.LETTER_MANAGE).covers(worker):
        raise LetterNotFoundError()
    if letter.letter_type in PAY_TYPES and not worker_scope(actor, permissions.COMPENSATION_MANAGE).covers(worker):
        raise LetterNotFoundError()
    if letter.letter_type in DISCIPLINE_TYPES and not worker_scope(actor, permissions.DISCIPLINE_MANAGE).covers(worker):
        raise LetterNotFoundError()
    if is_own_record(actor, worker):
        # Hide own draft/cancelled completely on the HR side; refuse edits on visible own letters.
        if letter.status in HIDDEN_OWN_STATUSES:
            raise LetterNotFoundError()
        raise SelfApprovalError("You cannot change a letter addressed to yourself")


async def load_for_read(
    session: AsyncSession, actor: Actor, letter_id: uuid.UUID
) -> tuple[HrLetter, Worker]:
    letter, worker, _ = await _load_letter_and_worker(session, actor.organization_id, letter_id)
    if not can_read_worker_letter(actor, letter.letter_type, worker):
        raise LetterNotFoundError()
    if is_own_record(actor, worker) and letter.status in HIDDEN_OWN_STATUSES:
        raise LetterNotFoundError()
    return letter, worker


async def load_for_write_with_case(
    session: AsyncSession, actor: Actor, letter_id: uuid.UUID, *, for_update: bool = False
) -> tuple[HrLetter, Worker, Optional[DisciplinaryCase]]:
    letter, worker, case = await _load_letter_and_worker(
        session, actor.organization_id, letter_id, for_update=for_update
    )
    _check_write_access(actor, letter, worker)
    return letter, worker, case


async def load_for_write(
    session: AsyncSession, actor: Actor, letter_id: uuid.UUID, *, for_update: bool = False
) -> tuple[HrLetter, Worker]:
    letter, worker, _ = await load_for_write_with_case(session, actor, letter_id, for_update=for_update)
    return letter, worker


async def load_for_employee(
    session: AsyncSession, actor: Actor, letter_id: uuid.UUID, *, for_update: bool = False
) -> tuple[HrLetter, Worker]:
    letter, worker, _ = await _load_letter_and_worker(session, actor.organization_id, letter_id, for_update=for_update)
    if not is_own_record(actor, worker) or letter.status not in EMPLOYEE_STATUSES:
        raise LetterNotFoundError()
    return letter, worker
