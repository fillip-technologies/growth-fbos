"""
Pieces every Money file import shares (payments, other project costs): reading dates and amounts, one row's
problems, matching an account or a reference, and asking whether a month is open.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
import re
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import FinanceServiceError
from models.ledger import LedgerAccount
from schemas.payment_import import RowProblem
from services import chart_of_accounts, periods

DATE_FORMATS = ["YYYY-MM-DD", "DD/MM/YYYY"]
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_INDIAN_DATE = re.compile(r"^\d{2}/\d{2}/\d{4}$")
_AMOUNT = re.compile(r"^\d+(\.\d{1,2})?$")
_MAX_DIGITS = 15  # Numeric(15, 2) and what a float carries exactly
_TWO_PLACES = Decimal("0.01")


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def column_key(header: str) -> str:
    return re.sub(r"_+", "_", re.sub(r"[\s\-]+", "_", header.strip().lower())).strip("_")


def parse_date(text: str) -> date:
    if _ISO_DATE.match(text):
        return date.fromisoformat(text)
    if _INDIAN_DATE.match(text):
        day, month, year = (int(p) for p in text.split("/"))
        return date(year, month, day)
    raise ValueError(text)


def parse_amount(text: str) -> Decimal:
    """"1,50,000" or "150000.50" as a Decimal with two places; ValueError when it is not an amount."""
    cleaned = text.replace(",", "")
    if not _AMOUNT.match(cleaned) or len(cleaned.replace(".", "")) > _MAX_DIGITS:
        raise ValueError(text)
    return Decimal(cleaned).quantize(_TWO_PLACES)


@dataclass
class CheckedRow:
    data: dict = field(default_factory=dict)
    errors: list[RowProblem] = field(default_factory=list)
    warnings: list[RowProblem] = field(default_factory=list)

    def error(self, column: Optional[str], message: str) -> None:
        self.errors.append(RowProblem(column=column, message=message))

    def warn(self, column: Optional[str], message: str) -> None:
        self.warnings.append(RowProblem(column=column, message=message))


def _cells(values: dict[str, Optional[str]]) -> dict[str, str]:
    cells: dict[str, str] = {}
    for header, value in values.items():
        text = (value or "").strip()
        if text:
            cells[column_key(header)] = text
    return cells


async def _money_accounts(session: AsyncSession, org_id: uuid.UUID) -> list[LedgerAccount]:
    await chart_of_accounts.ensure_chart(session, org_id)
    return list(
        (
            await session.execute(
                select(LedgerAccount)
                .where(
                    LedgerAccount.organization_id == org_id,
                    LedgerAccount.is_active.is_(True),
                    LedgerAccount.sub_type.in_(chart_of_accounts.MONEY_SUB_TYPES),
                    LedgerAccount.account_type.in_(("asset", "liability")),
                )
                .order_by(LedgerAccount.code)
            )
        ).scalars()
    )


async def _month_problem(session: AsyncSession, org_id: uuid.UUID, day: date, cache: dict[date, Optional[str]]) -> Optional[str]:
    """Why something dated `day` cannot be posted (closed month, locked books), or None."""
    if day not in cache:
        try:
            await periods.open_period_on(session, org_id, day)
            cache[day] = None
        except FinanceServiceError as exc:
            cache[day] = exc.detail["message"] if isinstance(exc.detail, dict) else str(exc.detail)
    return cache[day]


def norm_ref(reference: str) -> str:
    """References are the same when they differ only in capitals or surrounding spaces (as the database sees them)."""
    return reference.strip().lower()


def _find_account(accounts: list[LedgerAccount], text: str) -> tuple[Optional[LedgerAccount], Optional[str]]:
    """The account written as its code, its name or the listed "code name"; (None, why not) when it is not one."""
    wanted = " ".join(text.lower().split())
    by_code = [a for a in accounts if a.code.strip().lower() == wanted]
    if by_code:
        return by_code[0], None
    listed = [a for a in accounts if " ".join(f"{a.code} {a.name}".lower().split()) == wanted]
    if listed:
        return listed[0], None
    named = [a for a in accounts if " ".join(a.name.lower().split()) == wanted]
    if len(named) == 1:
        return named[0], None
    if len(named) > 1:
        codes = ", ".join(sorted(a.code for a in named))
        return None, f"More than one account is called '{text}' (codes {codes}): write the code instead."
    return None, f"'{text}' is not an active bank or cash account: use its code or name."
