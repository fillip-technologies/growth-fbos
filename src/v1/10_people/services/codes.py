"""Human-readable references (`EMP-2026-0001`, `POS-2026-0001`), never handed out twice."""

import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.insert_ignore import insert_ignore
from models.platform import CodeSequence
from models.training import TrainingCourse


async def next_number(
    session: AsyncSession,
    organization_id: uuid.UUID,
    sequence_key: str,
    period_key: str = "ALL",
    prefix: str = "",
) -> int:
    """
    Take the next number of the organization's sequence. The series row stays locked
    until the caller's transaction ends, so concurrent requests queue for it instead of
    reading the same number.
    """
    series_filter = (
        CodeSequence.organization_id == organization_id,
        CodeSequence.sequence_key == sequence_key,
        CodeSequence.period_key == period_key,
    )
    series_exists = (await session.execute(select(CodeSequence.next_value).where(*series_filter))).first()
    if not series_exists:
        await session.execute(
            insert_ignore(CodeSequence).values(
                organization_id=organization_id,
                sequence_key=sequence_key,
                period_key=period_key,
                prefix=prefix or sequence_key,
                next_value=1,
            )
        )
    series = (await session.execute(select(CodeSequence).where(*series_filter).with_for_update())).scalar_one()
    number = series.next_value
    series.next_value += 1
    await session.flush()
    return number


async def next_worker_code(session: AsyncSession, organization_id: uuid.UUID, prefix: str = "EMP") -> str:
    year = datetime.now(timezone.utc).year
    num = await next_number(session, organization_id, sequence_key=f"WORKER:{prefix}", period_key=str(year), prefix=prefix)
    return f"{prefix}-{year}-{num:04d}"


async def reserve_worker_codes(
    session: AsyncSession,
    organization_id: uuid.UUID,
    count: int,
    prefix: str = "EMP",
    used_codes: set[str] | None = None,
) -> list[str]:
    """Reserve a contiguous batch of auto-generated worker codes with one sequence lock."""
    if count <= 0:
        return []
    year = datetime.now(timezone.utc).year
    period_key = str(year)
    sequence_key = f"WORKER:{prefix}"
    used = used_codes if used_codes is not None else set()

    first_num = await next_number(
        session, organization_id, sequence_key=sequence_key, period_key=period_key, prefix=prefix
    )
    if count > 1:
        series = (
            await session.execute(
                select(CodeSequence)
                .where(
                    CodeSequence.organization_id == organization_id,
                    CodeSequence.sequence_key == sequence_key,
                    CodeSequence.period_key == period_key,
                )
                .with_for_update()
            )
        ).scalar_one()
        series.next_value += count - 1
        await session.flush()

    codes: list[str] = []
    for num in range(first_num, first_num + count):
        candidate = f"{prefix}-{year}-{num:04d}"
        if candidate.lower() in used:
            continue
        used.add(candidate.lower())
        codes.append(candidate)
    while len(codes) < count:
        candidate = await next_worker_code(session, organization_id, prefix=prefix)
        if candidate.lower() not in used:
            used.add(candidate.lower())
            codes.append(candidate)
    return codes


async def next_position_code(session: AsyncSession, organization_id: uuid.UUID, prefix: str = "POS") -> str:
    year = datetime.now(timezone.utc).year
    num = await next_number(session, organization_id, sequence_key=f"POSITION:{prefix}", period_key=str(year), prefix=prefix)
    return f"{prefix}-{year}-{num:04d}"


async def next_requisition_code(session: AsyncSession, organization_id: uuid.UUID, prefix: str = "REQ") -> str:
    year = datetime.now(timezone.utc).year
    num = await next_number(session, organization_id, sequence_key=f"REQ:{prefix}", period_key=str(year), prefix=prefix)
    return f"{prefix}-{year}-{num:04d}"


async def next_claim_code(session: AsyncSession, organization_id: uuid.UUID, prefix: str = "EXP") -> str:
    year = datetime.now(timezone.utc).year
    num = await next_number(session, organization_id, sequence_key=f"CLAIM:{prefix}", period_key=str(year), prefix=prefix)
    return f"{prefix}-{year}-{num:04d}"


async def next_payroll_code(session: AsyncSession, organization_id: uuid.UUID, year: int, month: int, prefix: str = "PAY") -> str:
    num = await next_number(session, organization_id, sequence_key=f"PAYROLL:{prefix}", period_key=f"{year}-{month:02d}", prefix=prefix)
    return f"{prefix}-{year}-{month:02d}-{num:03d}"


async def next_separation_code(session: AsyncSession, organization_id: uuid.UUID, prefix: str = "SEP") -> str:
    year = datetime.now(timezone.utc).year
    num = await next_number(session, organization_id, sequence_key=f"SEP:{prefix}", period_key=str(year), prefix=prefix)
    return f"{prefix}-{year}-{num:04d}"


async def next_letter_number(session: AsyncSession, organization_id: uuid.UUID, prefix: str, year: int) -> str:
    """The next number of one letter type in a year (INC/2026/0001)."""
    num = await next_number(session, organization_id, sequence_key=f"LETTER:{prefix}", period_key=str(year), prefix=prefix)
    return f"{prefix}/{year}/{num:04d}"


async def next_case_code(
    session: AsyncSession, organization_id: uuid.UUID, year: Optional[int] = None, prefix: str = "CASE"
) -> str:
    """The next disciplinary case code in a year (CASE-2026-0001)."""
    code_year = year if year is not None else datetime.now(timezone.utc).year
    num = await next_number(
        session, organization_id, sequence_key=f"CASE:{prefix}", period_key=str(code_year), prefix=prefix
    )
    return f"{prefix}-{code_year}-{num:04d}"


async def next_course_code(session: AsyncSession, organization_id: uuid.UUID, prefix: str = "TRN") -> str:
    """The next training course code (TRN-0001), skipping any code someone already typed by hand."""
    while True:
        num = await next_number(session, organization_id, sequence_key=f"COURSE:{prefix}", prefix=prefix)
        code = f"{prefix}-{num:04d}"
        taken = (
            await session.execute(
                select(TrainingCourse.id).where(
                    TrainingCourse.organization_id == organization_id, TrainingCourse.code == code
                )
            )
        ).first()
        if taken is None:
            return code
