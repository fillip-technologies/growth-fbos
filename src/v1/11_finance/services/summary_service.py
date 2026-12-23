"""Invoices and payments in numbers for one organization, for the console's overview (moved from the CRM).

Each summary is a handful of GROUP BY queries; nothing is loaded row by row. Month series cover
the last `months` calendar months including the current one, oldest first, with empty months
present so a chart's axis never skips.
"""
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Iterable, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.customer import Client
from models.invoice import Invoice
from models.payment import Payment
from schemas.common import Money
from schemas.summary import (
    AgingBucket,
    ClientBalance,
    CountBucket,
    InvoiceStatusRow,
    InvoiceSummary,
    MonthAmount,
    PaymentSummary,
)
# Sales and receivables count tax invoices and debit notes: not credit notes, not proformas.
from services.revenue_rules import BILLED_DOC_TYPES

DEFAULT_CURRENCY = "INR"
# Invoices that still ask the customer for money.
RECEIVABLE_STATUSES = ("issued", "partially_paid", "overdue")
COLLECTED_PAYMENT_STATUSES = ("confirmed", "partially_refunded")
AGING_BUCKETS = (("current", None, 0), ("1_30", 1, 30), ("31_60", 31, 60), ("61_90", 61, 90), ("90_plus", 91, None))
TOP_BALANCES = 5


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
    async def invoices(
        session: AsyncSession, org_id: uuid.UUID, months: int, today: Optional[date] = None
    ) -> InvoiceSummary:
        today = today or date.today()
        sales = (Invoice.organization_id == org_id, Invoice.doc_type.in_(BILLED_DOC_TYPES))
        currency, mixed = await _main_currency(session, Invoice, org_id, Invoice.doc_type.in_(BILLED_DOC_TYPES))

        status_rows = (
            await session.execute(
                select(
                    Invoice.status,
                    func.count(),
                    func.coalesce(func.sum(Invoice.grand_total), 0),
                    func.coalesce(func.sum(Invoice.balance_due), 0),
                )
                .where(*sales)
                .group_by(Invoice.status)
            )
        ).all()
        order = ("draft", "pending_approval", "issued", "partially_paid", "overdue", "paid", "written_off", "cancelled")
        by_key = {status: (int(c), total, balance) for status, c, total, balance in status_rows}
        keys = [k for k in order if k in by_key] + sorted(k for k in by_key if k not in order)

        receivable = (*sales, Invoice.status.in_(RECEIVABLE_STATUSES), Invoice.balance_due > 0)
        due_rows = (
            await session.execute(
                select(Invoice.due_date, func.count(), func.coalesce(func.sum(Invoice.balance_due), 0))
                .where(*receivable)
                .group_by(Invoice.due_date)
            )
        ).all()
        aging = {key: [0, Decimal(0)] for key, _, _ in AGING_BUCKETS}
        overdue = Decimal(0)
        outstanding = Decimal(0)
        for due, count, balance in due_rows:
            balance = Decimal(str(balance))
            outstanding += balance
            late = (today - due).days if due else 0
            if late > 0:
                overdue += balance
            for key, low, high in AGING_BUCKETS:
                if (low is None and late <= high) or (low is not None and late >= low and (high is None or late <= high)):
                    aging[key][0] += int(count)
                    aging[key][1] += balance
                    break

        start = _window_start(months, today)
        issued_rows = (
            await session.execute(
                select(Invoice.issue_date, func.count(), func.coalesce(func.sum(Invoice.grand_total), 0))
                .where(*sales, Invoice.issue_date >= start, Invoice.status.notin_(("draft", "pending_approval", "cancelled")))
                .group_by(Invoice.issue_date)
            )
        ).all()
        per_month: dict[str, list] = {}
        for day, count, total in issued_rows:
            row = per_month.setdefault(_month_of(day), [0, Decimal(0)])
            row[0] += int(count)
            row[1] += Decimal(str(total))

        top_rows = (
            await session.execute(
                select(Invoice.client_id, Client.name, func.sum(Invoice.balance_due).label("balance"))
                .join(Client, Client.id == Invoice.client_id)
                .where(*receivable)
                .group_by(Invoice.client_id, Client.name)
                .order_by(func.sum(Invoice.balance_due).desc())
                .limit(TOP_BALANCES)
            )
        ).all()

        return InvoiceSummary(
            currency=currency,
            mixed_currencies=mixed,
            as_of=today,
            by_status=[
                InvoiceStatusRow(
                    status=k, count=by_key[k][0], total=_money(by_key[k][1], currency), balance=_money(by_key[k][2], currency)
                )
                for k in keys
            ],
            outstanding=_money(outstanding, currency),
            overdue=_money(overdue, currency),
            aging=[AgingBucket(key=k, count=c, amount=_money(v, currency)) for k, (c, v) in aging.items()],
            invoiced_by_month=[
                MonthAmount(month=key, count=per_month.get(key, [0])[0], amount=_money(per_month.get(key, [0, 0])[1], currency))
                for key in _month_keys(months, today)
            ],
            top_balances=[
                ClientBalance(client_id=client_id, name=name, balance=_money(balance, currency)) for client_id, name, balance in top_rows
            ],
        )

    @staticmethod
    async def payments(
        session: AsyncSession, org_id: uuid.UUID, months: int, today: Optional[date] = None
    ) -> PaymentSummary:
        today = today or date.today()
        # History payments (before the books start date) are not money collected in these books.
        collected = (
            Payment.organization_id == org_id, Payment.status.in_(COLLECTED_PAYMENT_STATUSES), Payment.history_only.is_(False)
        )
        currency, mixed = await _main_currency(
            session, Payment, org_id, Payment.status.in_(COLLECTED_PAYMENT_STATUSES), Payment.history_only.is_(False)
        )
        start = datetime.combine(_window_start(months, today), datetime.min.time())
        # The window ends with today; a receipt dated later (a clock ahead) still counts in its month.
        end = datetime.combine(today + timedelta(days=1), datetime.min.time())
        day_rows = (
            await session.execute(
                select(func.date(Payment.received_at), func.count(), func.coalesce(func.sum(Payment.amount), 0))
                .where(*collected, Payment.received_at >= start)
                .group_by(func.date(Payment.received_at))
            )
        ).all()
        per_month: dict[str, list] = {}
        for day, count, amount in day_rows:
            row = per_month.setdefault(str(day)[:7], [0, Decimal(0)])
            row[0] += int(count)
            row[1] += Decimal(str(amount))
        method_rows = (
            await session.execute(
                select(Payment.method, func.count())
                .where(*collected, Payment.received_at >= start, Payment.received_at < end)
                .group_by(Payment.method)
            )
        ).all()
        keys = _month_keys(months, today)
        return PaymentSummary(
            currency=currency,
            mixed_currencies=mixed,
            collected_by_month=[
                MonthAmount(month=key, count=per_month.get(key, [0])[0], amount=_money(per_month.get(key, [0, 0])[1], currency))
                for key in keys
            ],
            by_method=sorted(_buckets(method_rows), key=lambda b: -b.count),
            collected=_money(sum((per_month[k][1] for k in keys if k in per_month), Decimal(0)), currency),
        )
