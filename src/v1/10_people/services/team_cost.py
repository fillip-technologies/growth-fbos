"""
What a person on a project cost over a period, worked out from their salary records (data import plan, C1).

Rules:
- A month's cost for one person is annual_ctc / 12 x share; a period covering part of a month counts the days
  covered over the days in that month. The salary used for a day is the structure with the latest
  `effective_from` on or before that day (the newest record wins when two start the same day).
- `is_current` is never used. It is a flag of the last salary saved, not of the day: a revision dated in the past
  or the future moves the flag to a structure that is not in force for the period asked about.
- Money is Decimal throughout and rounded once, to two places, per item.
- A day with no salary, or whose salary is in another currency than the item's, adds nothing and is reported as a
  date range. Nothing is guessed and nothing in another currency is added.
- No end date means up to today in India. Days after today are never costed (a planned end in the future may be
  stored, but costs nothing yet) and are not reported as missing a salary.
- Days after the person's last working day cost nothing and are not "no salary" days (payroll stops there too). With
  no last working date nothing is capped, whatever the person's exit status.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from calendar import monthrange
from typing import Optional
from zoneinfo import ZoneInfo
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.payroll import SalaryStructure
from models.worker import Worker

_TWO_PLACES = Decimal("0.01")
_MONTHS = Decimal(12)
_HUNDRED = Decimal(100)
INDIA = ZoneInfo("Asia/Kolkata")


def india_today() -> date:
    return datetime.now(INDIA).date()


@dataclass(frozen=True)
class Salary:
    effective_from: date
    annual_ctc: Decimal
    currency: str


@dataclass(frozen=True)
class Item:
    key: str
    worker_id: uuid.UUID
    start: date
    end: Optional[date]
    share_pct: Decimal
    currency: str


@dataclass
class Answer:
    key: str
    total: Decimal = Decimal("0.00")
    currency: str = ""
    no_salary: list[tuple[date, date]] = field(default_factory=list)
    other_currency: list[tuple[date, date]] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.no_salary and not self.other_currency


def _add_range(ranges: list[tuple[date, date]], start: date, end: date) -> None:
    """Add a run of days, joining it to the one before when they touch."""
    if ranges and ranges[-1][1] + timedelta(days=1) == start:
        ranges[-1] = (ranges[-1][0], end)
    else:
        ranges.append((start, end))


def _in_force(history: list[Salary], day: date) -> Optional[Salary]:
    """`history` is oldest first (the newest of two that start together last)."""
    found = None
    for salary in history:
        if salary.effective_from > day:
            break
        found = salary
    return found


def cost_of(item: Item, history: list[Salary], today: date, last_working_date: Optional[date] = None) -> Answer:
    """The cost of one item over its period; the periods with no usable salary come back as ranges."""
    answer = Answer(key=item.key, currency=item.currency)
    end = min(item.end or today, today)
    if last_working_date is not None:
        end = min(end, last_working_date)
    if end < item.start:
        return answer
    # Cut the period where a month ends or a salary starts: inside each piece nothing changes.
    cuts = {item.start}
    day = date(item.start.year, item.start.month, 1)
    while day <= end:
        if day > item.start:
            cuts.add(day)
        day = date(day.year + (day.month == 12), day.month % 12 + 1, 1)
    cuts |= {s.effective_from for s in history if item.start < s.effective_from <= end}
    starts = sorted(cuts)
    total = Decimal(0)
    for index, piece_start in enumerate(starts):
        piece_end = (starts[index + 1] - timedelta(days=1)) if index + 1 < len(starts) else end
        salary = _in_force(history, piece_start)
        if salary is None:
            _add_range(answer.no_salary, piece_start, piece_end)
            continue
        if salary.currency.strip().upper() != item.currency.strip().upper():
            _add_range(answer.other_currency, piece_start, piece_end)
            continue
        days = (piece_end - piece_start).days + 1
        days_in_month = monthrange(piece_start.year, piece_start.month)[1]
        total += salary.annual_ctc / _MONTHS * (item.share_pct / _HUNDRED) * Decimal(days) / Decimal(days_in_month)
    answer.total = total.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)
    return answer


async def salary_histories(
    session: AsyncSession, organization_id: uuid.UUID, worker_ids: set[uuid.UUID], last_day: date
) -> dict[uuid.UUID, list[Salary]]:
    """Each worker's salary records that have started by `last_day`, oldest first."""
    rows = (
        await session.execute(
            select(SalaryStructure.worker_id, SalaryStructure.effective_from, SalaryStructure.annual_ctc, SalaryStructure.currency)
            .where(
                SalaryStructure.organization_id == organization_id,
                SalaryStructure.worker_id.in_(worker_ids),
                SalaryStructure.effective_from <= last_day,
            )
            .order_by(SalaryStructure.effective_from, SalaryStructure.created_at, SalaryStructure.id)
        )
    ).all()
    histories: dict[uuid.UUID, list[Salary]] = {wid: [] for wid in worker_ids}
    for worker_id, effective_from, annual_ctc, currency in rows:
        histories[worker_id].append(Salary(effective_from, Decimal(str(annual_ctc)), currency or ""))
    return histories


async def costs(
    session: AsyncSession, organization_id: uuid.UUID, items: list[Item], today: Optional[date] = None
) -> list[Answer]:
    """One answer per item, in the order given; one query for all the salary records."""
    today = today or india_today()
    if not items:
        return []
    worker_ids = {item.worker_id for item in items}
    last = min(max((item.end or today) for item in items), today)
    histories = await salary_histories(session, organization_id, worker_ids, last)
    left_on = dict(
        (
            await session.execute(
                select(Worker.id, Worker.last_working_date).where(
                    Worker.organization_id == organization_id, Worker.id.in_(worker_ids)
                )
            )
        ).all()
    )
    return [cost_of(item, histories[item.worker_id], today, left_on.get(item.worker_id)) for item in items]
