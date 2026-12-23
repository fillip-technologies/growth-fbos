"""
A project's money month by month (retainer plan B5): what was billed for it, what it cost, and
the profit, in one answer.

- The project is read from Delivery with the caller's own token, so only someone who can see the
  project gets anything; Delivery's 404 or 403 is relayed.
- Fees and ad spend billed back: Revenue's `/contracts/{id}/monthly-billing`, for the contract the
  project was made from. When several projects were made from it, each counts an equal share.
- Ad spend we paid: Revenue's `/campaigns/monthly-spend` for the project.
- Costs: what Money's books charge to the project (expenses, bills and vendor credits; its internal
  feed, only after the project read above succeeded and for a caller who may see expenses). Delivery's
  old cost entries are no longer read; `cost_entries` stays in the answer as zero.

Each part says whether it was read. Profit is shown only when every part was: a missing part
is unknown, not zero.
"""
import asyncio
from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Optional
import uuid

import httpx

from config import settings
from exceptions import InvalidPeriodError, ScreenSourceError
from schemas.project_profit import (
    ProfitFigures, ProfitMonth, ProfitProject, ProfitSources, ProjectProfit, SourceStatus,
)
from services.ceo_sources import SourceResult, classify_response

DELIVERY_PROJECT_PATH = "/api/delivery/v1/work-units/{id}"
REVENUE_MONTHS_PATH = "/api/revenue/v1/contracts/{id}/monthly-billing"
REVENUE_SPEND_PATH = "/api/revenue/v1/campaigns/monthly-spend"
FINANCE_ACTUALS_PATH = "/api/finance/v1/internal/ledger-actuals"
MAX_MONTHS = 24
DEFAULT_MONTHS = 6
DEFAULT_CURRENCY = "INR"
CENT = Decimal("0.01")
NOT_APPLICABLE = SourceResult("ok")  # stands for a part with nothing to read


# --------------------------------------------------------------------------- months


def month_list(from_month: Optional[str], to_month: Optional[str], today: date) -> list[str]:
    """The months asked for, oldest first; by default the last six through this month."""
    last = _parse(to_month, "to") if to_month else today.replace(day=1)
    first = _parse(from_month, "from") if from_month else _shift(last, -(DEFAULT_MONTHS - 1))
    count = (last.year - first.year) * 12 + last.month - first.month + 1
    if count < 1:
        raise InvalidPeriodError("to", "must be the same month as 'from' or later")
    if count > MAX_MONTHS:
        raise InvalidPeriodError("from", f"at most {MAX_MONTHS} months can be asked for at once")
    return [_shift(first, i).strftime("%Y-%m") for i in range(count)]


def _parse(value: str, field: str) -> date:
    try:
        year, month = (int(part) for part in value.split("-"))
        return date(year, month, 1)
    except ValueError as exc:
        raise InvalidPeriodError(field, "must be a month, YYYY-MM") from exc


def _shift(first: date, months: int) -> date:
    index = first.year * 12 + first.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def month_end(month: str) -> date:
    first = date.fromisoformat(f"{month}-01")
    return first.replace(day=monthrange(first.year, first.month)[1])


# --------------------------------------------------------------------------- reads


class ScreenReader:
    def __init__(
        self, http: httpx.AsyncClient, authorization: str, organization_id: uuid.UUID, see_costs: bool = False,
    ) -> None:
        self._http = http
        self._see_costs = see_costs
        self._caller = {"Authorization": authorization, "X-Organization-Id": str(organization_id)}
        self.organization_id = organization_id

    async def get(self, base_url: str, path: str, params: Any = None, internal: bool = False) -> SourceResult:
        if internal:
            token = settings.internal_service_token
            headers = {"X-FBOS-Internal-Token": token} if token else {}
        else:
            headers = self._caller
        try:
            response = await self._http.get(
                f"{base_url.rstrip('/')}{path}", params=params, headers=headers,
                timeout=settings.project_profit_timeout_seconds,
            )
        except httpx.HTTPError:
            return SourceResult("unavailable")
        result = classify_response(response)
        # A refused internal call is the gateway's token, not the caller's access.
        if internal and result.status == "no_access":
            return SourceResult("unavailable")
        return result

    async def post_internal(self, base_url: str, path: str, body: Any) -> SourceResult:
        """An internal lookup that needs a body, with the gateway's internal token (never the caller's). Asked only
        after the caller's access to the projects in it was checked. The answer is never logged here."""
        token = settings.internal_service_token
        try:
            response = await self._http.post(
                f"{base_url.rstrip('/')}{path}", json=body, headers={"X-FBOS-Internal-Token": token} if token else {},
                timeout=settings.project_profit_timeout_seconds,
            )
        except httpx.HTTPError:
            return SourceResult("unavailable")
        result = classify_response(response)
        return SourceResult("unavailable") if result.status == "no_access" else result

    async def required(self, base_url: str, path: str, params: Any, code: str, message: str) -> Any:
        """A read the screen can't do without, with the caller's token. The service's own 401, 403
        or 404 is relayed; anything else is a 503 `code`."""
        try:
            response = await self._http.get(
                f"{base_url.rstrip('/')}{path}", params=params, headers=self._caller,
                timeout=settings.project_profit_timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise ScreenSourceError(503, code, message) from exc
        if response.status_code == 200:
            try:
                return response.json()
            except ValueError as exc:
                raise ScreenSourceError(503, code, message) from exc
        if response.status_code in (401, 403, 404):
            problem = _problem(response)
            raise ScreenSourceError(response.status_code, problem.get("code", code), problem.get("message", message))
        raise ScreenSourceError(503, code, message)

    async def project(self, project_id: uuid.UUID) -> dict[str, Any]:
        return await self.required(
            settings.delivery_service_url, DELIVERY_PROJECT_PATH.format(id=project_id), None,
            "PROJECT_UNAVAILABLE", "The project can't be read right now. Try again shortly.",
        )

    async def expenses(self, project_id: Optional[uuid.UUID], first: date, last: date) -> SourceResult:
        """What the books charge in [first, last] to one project, or (None) to every project and unit."""
        if not self._see_costs:
            return SourceResult("no_access")
        params = {
            "organization_id": str(self.organization_id), "from": first.isoformat(), "to": last.isoformat(),
            "account_type": "expense",
        }
        if project_id is not None:
            params["work_unit_id"] = str(project_id)
        return await self.get(settings.finance_service_url, FINANCE_ACTUALS_PATH, params, internal=True)


def _problem(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    if not isinstance(body, dict):
        return {}
    detail = body.get("detail")
    return detail if isinstance(detail, dict) else body


# --------------------------------------------------------------------------- the screen


@dataclass
class _Sums:
    """One figure per month, in the screen's currency; `other` collects any other currency seen."""

    months: list[str]
    currency: str

    def __post_init__(self) -> None:
        self.values: dict[str, Decimal] = {month: Decimal(0) for month in self.months}
        self.other: set[str] = set()

    def add(self, month: str, amount: Any, currency: Optional[str]) -> None:
        if month not in self.values:
            return
        if currency and currency.upper() != self.currency.upper():
            self.other.add(currency.upper())
            return
        self.values[month] += Decimal(str(amount or 0))


async def load_project_profit(
    http: httpx.AsyncClient,
    authorization: str,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    from_month: Optional[str],
    to_month: Optional[str],
    today: date,
    see_costs: bool = False,
) -> ProjectProfit:
    months = month_list(from_month, to_month, today)
    first, last = date.fromisoformat(f"{months[0]}-01"), month_end(months[-1])
    reader = ScreenReader(http, authorization, organization_id, see_costs)
    project = await reader.project(project_id)
    contract_id = _uuid((project.get("contract") or {}).get("id"))
    window = {"from": months[0], "to": months[-1]}

    async def no_contract() -> SourceResult:
        return NOT_APPLICABLE

    fees, spend, expenses = await asyncio.gather(
        reader.get(settings.revenue_service_url, REVENUE_MONTHS_PATH.format(id=contract_id), window)
        if contract_id else no_contract(),
        reader.get(settings.revenue_service_url, REVENUE_SPEND_PATH, {**window, "project_id": str(project_id)}),
        reader.expenses(project_id, first, last),
    )
    return build_profit(project, months, fees if contract_id else None, spend, expenses)


def build_profit(
    project: dict[str, Any],
    months: list[str],
    fees: Optional[SourceResult],
    spend: SourceResult,
    expenses: SourceResult,
) -> ProjectProfit:
    """Pure: the screen from what each service answered (`fees` is None without a contract)."""
    project_id = uuid.UUID(str(project["id"]))
    fee_data = (fees.data or {}) if fees is not None and fees.ok else {}
    currency = str(fee_data.get("currency") or DEFAULT_CURRENCY)

    fee_status: SourceStatus = "not_applicable" if fees is None else fees.status  # type: ignore[assignment]
    projects_on_contract: Optional[int] = None
    fee_share: Optional[float] = None
    share = Decimal(1)
    if fees is not None and fees.ok:
        project_ids = fee_data.get("project_ids")
        if project_ids is None:
            fee_status = "unavailable"  # the fees can't be shared out without knowing the projects
        else:
            projects_on_contract = len(project_ids)
            share = Decimal(1) / Decimal(projects_on_contract) if projects_on_contract > 1 else Decimal(1)
            fee_share = float(round(share, 6))

    fee_parts = {key: _Sums(months, currency) for key in ("fees_billed", "spend_rebilled", "drafted", "paid", "balance_due")}
    if fee_status == "ok":
        for row in fee_data.get("months", []):
            for key, sums in fee_parts.items():
                sums.add(row.get("month"), Decimal(str(row.get(key) or 0)) * share, currency)

    agency_spend = _Sums(months, currency)
    if spend.ok:
        for row in (spend.data or {}).get("months", []):
            if str(row.get("project_id")) == str(project_id):
                agency_spend.add(row.get("month"), row.get("spend_paid_by_agency"), row.get("currency"))

    cost_entries = _Sums(months, currency)  # no longer read: the books are the one source of costs

    expense_sums = _Sums(months, currency)
    if expenses.ok:
        for row in (expenses.data or {}).get("data", []):
            expense_sums.add(row.get("month"), row.get("amount"), row.get("currency"))

    sources = ProfitSources(
        fees=fee_status, ad_spend=spend.status, cost_entries="not_applicable", expenses=expenses.status,  # type: ignore[arg-type]
    )
    known = {
        "fees": fee_status in ("ok", "not_applicable"),
        "ad_spend": spend.ok,
        "expenses": expenses.ok,
    }

    def figures(pick) -> dict[str, Optional[float]]:
        fees_billed = pick(fee_parts["fees_billed"]) if known["fees"] else None
        rebilled = pick(fee_parts["spend_rebilled"]) if known["fees"] else None
        revenue = _add(fees_billed, rebilled)
        entry_cost = pick(cost_entries)
        expense_cost = pick(expense_sums) if known["expenses"] else None
        ad_cost = pick(agency_spend) if known["ad_spend"] else None
        total_cost = _add(entry_cost, expense_cost, ad_cost)
        profit = revenue - total_cost if revenue is not None and total_cost is not None else None
        margin = (profit / revenue * 100).quantize(CENT) if profit is not None and revenue else None
        return {
            "fees_billed": _out(fees_billed), "spend_rebilled": _out(rebilled), "revenue": _out(revenue),
            "drafted": _out(pick(fee_parts["drafted"]) if known["fees"] else None),
            "paid": _out(pick(fee_parts["paid"]) if known["fees"] else None),
            "balance_due": _out(pick(fee_parts["balance_due"]) if known["fees"] else None),
            "cost_entries": _out(entry_cost), "expenses": _out(expense_cost), "ad_spend_paid_by_us": _out(ad_cost),
            "costs": _out(total_cost), "profit": _out(profit), "margin_pct": _out(margin),
        }

    rows = [ProfitMonth(month=month, **figures(lambda sums, m=month: sums.values[m])) for month in months]
    totals = ProfitFigures(**figures(lambda sums: sum(sums.values.values(), Decimal(0))))
    other = set().union(*(sums.other for sums in (*fee_parts.values(), agency_spend, cost_entries, expense_sums)))
    return ProjectProfit(
        project=ProfitProject(
            id=project_id,
            name=str(project.get("name") or ""),
            ongoing=bool(project.get("ongoing")),
            contract_id=_uuid((project.get("contract") or {}).get("id")),
            client_id=_uuid((project.get("client") or {}).get("id")),
        ),
        currency=currency,
        from_month=months[0],
        to_month=months[-1],
        fee_share=fee_share,
        projects_on_contract=projects_on_contract,
        sources=sources,
        other_currencies=sorted(other),
        months=rows,
        totals=totals,
    )


def _add(*parts: Optional[Decimal]) -> Optional[Decimal]:
    return None if any(part is None for part in parts) else sum(parts, Decimal(0))  # type: ignore[arg-type]


def _out(value: Optional[Decimal]) -> Optional[float]:
    return float(value.quantize(CENT)) if value is not None else None


def _uuid(value: Any) -> Optional[uuid.UUID]:
    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        return None
