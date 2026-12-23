"""Counts and money per resource for one organization, for the console's overview.

Each summary is a handful of GROUP BY queries; nothing is loaded row by row. Month series cover
the last `months` calendar months including the current one, oldest first, with empty months
present so a chart's axis never skips.
"""
import uuid
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from typing import Iterable, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.contract import Contract
from models.lead import Lead
from models.opportunity import Opportunity
from schemas.common import Money
from schemas.summary import (
    ContractSummary,
    CountBucket,
    LeadSummary,
    OpportunitySummary,
    OwnerCount,
    OwnerPipeline,
    StageValue,
    StatusValue,
)

DEFAULT_CURRENCY = "INR"
OPEN_LEAD_STATUSES = ("new", "contacted", "qualified")
OPPORTUNITY_STAGES = ("qualification", "proposal", "negotiation", "won", "lost")
OPEN_STAGES = ("qualification", "proposal", "negotiation")


def _amount(value) -> float:
    return float(value or 0)


def _money(value, currency: str) -> Money:
    return Money(amount=round(_amount(value), 2), currency=currency)


def _month_keys(months: int, today: date) -> list[str]:
    """The last `months` months as YYYY-MM, oldest first."""
    year, month = today.year, today.month
    keys = []
    for _ in range(months):
        keys.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return list(reversed(keys))


def _window_start(months: int, today: date) -> date:
    first = _month_keys(months, today)[0]
    return date(int(first[:4]), int(first[5:]), 1)


def _month_of(day) -> str:
    return f"{day.year:04d}-{day.month:02d}"


async def _main_currency(session: AsyncSession, model, org_id: uuid.UUID, *where) -> tuple[str, bool]:
    """The currency most of the records use, and whether any use another one."""
    rows = (
        await session.execute(
            select(model.currency, func.count()).where(model.organization_id == org_id, *where).group_by(model.currency)
        )
    ).all()
    if not rows:
        return DEFAULT_CURRENCY, False
    currency = max(rows, key=lambda row: row[1])[0] or DEFAULT_CURRENCY
    return currency, len(rows) > 1


def _buckets(rows: Iterable[tuple], order: Optional[Iterable[str]] = None) -> list[CountBucket]:
    counts = {str(key or "unknown"): int(count) for key, count in rows}
    keys = [k for k in (order or []) if k in counts] + sorted(k for k in counts if k not in (order or []))
    return [CountBucket(key=k, count=counts[k]) for k in keys]


class SummaryService:
    @staticmethod
    async def leads(session: AsyncSession, org_id: uuid.UUID, months: int, today: Optional[date] = None) -> LeadSummary:
        today = today or date.today()
        in_org = Lead.organization_id == org_id
        by_status = (await session.execute(select(Lead.status, func.count()).where(in_org).group_by(Lead.status))).all()
        by_source = (await session.execute(select(Lead.source, func.count()).where(in_org).group_by(Lead.source))).all()
        by_owner = (
            await session.execute(
                select(Lead.owner_user_id, func.count())
                .where(in_org, Lead.status.in_(OPEN_LEAD_STATUSES))
                .group_by(Lead.owner_user_id)
            )
        ).all()
        start = datetime.combine(_window_start(months, today), datetime.min.time())
        created_days = (
            await session.execute(
                select(func.date(Lead.created_at), func.count())
                .where(in_org, Lead.created_at >= start)
                .group_by(func.date(Lead.created_at))
            )
        ).all()
        per_month: Counter = Counter()
        for day, count in created_days:
            per_month[str(day)[:7]] += int(count)
        return LeadSummary(
            total=sum(int(count) for _, count in by_status),
            by_status=_buckets(by_status, ("new", "contacted", "qualified", "converted", "disqualified")),
            by_source=sorted(_buckets(by_source), key=lambda b: -b.count),
            by_owner=[OwnerCount(user_id=user_id, count=int(count)) for user_id, count in sorted(by_owner, key=lambda r: -r[1])],
            created_by_month=[CountBucket(key=key, count=per_month.get(key, 0)) for key in _month_keys(months, today)],
        )

    @staticmethod
    async def opportunities(session: AsyncSession, org_id: uuid.UUID) -> OpportunitySummary:
        currency, mixed = await _main_currency(session, Opportunity, org_id)
        # Older records may carry a status outside the stages; the API shows those as "proposal".
        stage = Opportunity.status
        rows = (
            await session.execute(
                select(
                    stage,
                    Opportunity.owner_user_id,
                    func.count(),
                    func.coalesce(func.sum(Opportunity.expected_value), 0),
                    func.coalesce(func.sum(Opportunity.expected_value * func.coalesce(Opportunity.probability, 0)), 0),
                )
                .where(Opportunity.organization_id == org_id)
                .group_by(stage, Opportunity.owner_user_id)
            )
        ).all()
        stages: dict[str, list] = {s: [0, Decimal(0)] for s in OPPORTUNITY_STAGES}
        owners: dict[uuid.UUID, list] = {}
        weighted = Decimal(0)
        for status, owner, count, value, value_x_probability in rows:
            key = status if status in OPPORTUNITY_STAGES else "proposal"
            stages[key][0] += int(count)
            stages[key][1] += Decimal(str(value))
            owner_row = owners.setdefault(owner, [0, Decimal(0), 0, Decimal(0)])
            if key in OPEN_STAGES:
                weighted += Decimal(str(value_x_probability)) / 100
                owner_row[0] += int(count)
                owner_row[1] += Decimal(str(value))
            elif key == "won":
                owner_row[2] += int(count)
                owner_row[3] += Decimal(str(value))
        open_value = sum((stages[s][1] for s in OPEN_STAGES), Decimal(0))
        return OpportunitySummary(
            currency=currency,
            mixed_currencies=mixed,
            by_stage=[StageValue(stage=s, count=c, value=_money(v, currency)) for s, (c, v) in stages.items()],
            open_value=_money(open_value, currency),
            weighted_value=_money(weighted, currency),
            by_owner=[
                OwnerPipeline(
                    user_id=user_id,
                    open_count=open_count,
                    open_value=_money(open_value_, currency),
                    won_count=won_count,
                    won_value=_money(won_value, currency),
                )
                for user_id, (open_count, open_value_, won_count, won_value) in sorted(
                    owners.items(), key=lambda item: (-item[1][1], -item[1][3])
                )
            ],
        )

    @staticmethod
    async def contracts(session: AsyncSession, org_id: uuid.UUID) -> ContractSummary:
        currency, mixed = await _main_currency(session, Contract, org_id)
        rows = (
            await session.execute(
                select(Contract.status, func.count(), func.coalesce(func.sum(Contract.total_value), 0))
                .where(Contract.organization_id == org_id)
                .group_by(Contract.status)
            )
        ).all()
        order = ("draft", "pending_signature", "active", "completed", "terminated", "expired", "cancelled")
        by_key = {status: (int(count), value) for status, count, value in rows}
        keys = [k for k in order if k in by_key] + sorted(k for k in by_key if k not in order)
        return ContractSummary(
            currency=currency,
            mixed_currencies=mixed,
            by_status=[StatusValue(status=k, count=by_key[k][0], value=_money(by_key[k][1], currency)) for k in keys],
            active_value=_money(by_key.get("active", (0, 0))[1], currency),
        )
