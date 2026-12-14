"""
The Retainers screen (retainer plan B6): one page for running retainer customers. Each ongoing
contract with its monthly fee (MRR) and how it moved, what was billed and paid for the month,
how the month's work is going on its projects, and (with insight.project_profit.read) the month's
profit.

- Revenue's `/retainers` is the list and the totals: without it there is no screen, so its own
  403 is relayed.
- Delivery's `/work-units/months` gives the month of the contracts' ongoing projects that the
  caller may see.
- Profit: the month's fees billed and ad spend billed back, less the costs of those projects:
  their cost entries (Delivery's internal feed, asked only for projects the caller can see),
  approved expenses linked to them (Finance) and the ad spend we paid on them (Revenue). Shown
  only when every part was read; a part that wasn't is unknown, not zero.
"""
import asyncio
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any, Optional
import uuid

import httpx

from config import settings
from schemas.project_profit import SourceStatus
from schemas.retainers import (
    Movement, RetainerBilling, RetainerProject, RetainerRow, RetainerSources, RetainersScreen, RetainersSummary,
)
from services.ceo_screen import money
from services.ceo_sources import SourceResult
from services.project_profit import (
    DELIVERY_COSTS_PATH, REVENUE_SPEND_PATH, ScreenReader, month_list, month_end,
)

REVENUE_RETAINERS_PATH = "/api/revenue/v1/retainers"
DELIVERY_MONTHS_PATH = "/api/delivery/v1/work-units/months"
MAX_CONTRACTS = 200
CENT = Decimal("0.01")


async def load_retainers(
    http: httpx.AsyncClient,
    authorization: str,
    organization_id: uuid.UUID,
    month: Optional[str],
    with_profit: bool,
    today: date,
) -> RetainersScreen:
    month = month_list(month, month, today)[0] if month else today.strftime("%Y-%m")
    first, last = date.fromisoformat(f"{month}-01"), month_end(month)
    reader = ScreenReader(http, authorization, organization_id)
    retainers = await reader.required(
        settings.revenue_service_url, REVENUE_RETAINERS_PATH, {"month": month},
        "RETAINERS_UNAVAILABLE", "Retainers can't be read right now. Try again shortly.",
    )
    contract_ids = [row["contract_id"] for row in retainers.get("data", [])][:MAX_CONTRACTS]
    if contract_ids:
        delivery = await reader.get(
            settings.delivery_service_url, DELIVERY_MONTHS_PATH, [("month", month), *(("contract_id", c) for c in contract_ids)]
        )
    else:
        delivery = SourceResult("ok", [])  # type: ignore[arg-type]

    costs: Optional[dict[str, SourceResult]] = None
    if with_profit and delivery.ok and contract_ids:
        costs = dict(zip(("cost_entries", "expenses", "ad_spend"), await asyncio.gather(
            reader.get(
                settings.delivery_service_url, DELIVERY_COSTS_PATH,
                {"organization_id": str(organization_id), "from": first.isoformat(), "to": last.isoformat()},
                internal=True,
            ),
            reader.expenses(None, first, last),
            reader.get(settings.revenue_service_url, REVENUE_SPEND_PATH, {"from": month, "to": month}),
        )))
    return build_screen(retainers, delivery, costs, with_profit)


def build_screen(
    retainers: dict[str, Any], delivery: SourceResult, costs: Optional[dict[str, SourceResult]], with_profit: bool
) -> RetainersScreen:
    """Pure: the screen from what each service answered. `costs` is None when profit wasn't read."""
    currency = str(retainers.get("currency") or "INR")
    projects_by_contract: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if delivery.ok:
        for row in delivery.data or []:  # type: ignore[union-attr]
            projects_by_contract[str(row.get("contract_id"))].append(row)

    profit_status = _profit_status(delivery, costs, with_profit)
    project_costs = _costs_by_project(costs, currency) if profit_status == "ok" else {}

    rows = []
    for row in retainers.get("data", []):
        month = row.get("month") or {}
        projects = projects_by_contract.get(str(row["contract_id"]), [])
        billing = RetainerBilling(**{key: float(month.get(key) or 0) for key in RetainerBilling.model_fields})
        cost = profit = margin = None
        if profit_status == "ok" and row.get("currency", currency) == currency:
            total = sum((project_costs.get(str(p["work_unit_id"]), Decimal(0)) for p in projects), Decimal(0))
            revenue = Decimal(str(billing.fees_billed)) + Decimal(str(billing.spend_rebilled))
            cost, profit = float(total.quantize(CENT)), float((revenue - total).quantize(CENT))
            margin = float(((revenue - total) / revenue * 100).quantize(CENT)) if revenue else None
        rows.append(RetainerRow(
            contract_id=row["contract_id"], contract_no=row.get("contract_no", ""), client=row.get("client") or {},
            status=row.get("status", ""), start_date=row["start_date"], end_date=row.get("end_date"),
            currency=row.get("currency", currency), monthly_fee=float(row.get("monthly_fee") or 0),
            monthly_fee_before=float(row.get("monthly_fee_before") or 0), movement=row.get("movement", "none"),
            fees=row.get("fees") or [], billing=billing,
            projects=[_project(p) for p in projects],
            costs=cost, profit=profit, margin_pct=margin,
        ))
    return RetainersScreen(
        month=str(retainers.get("month")),
        currency=currency,
        mixed_currencies=bool(retainers.get("mixed_currencies")),
        summary=_summary(retainers.get("summary") or {}),
        sources=RetainerSources(delivery=delivery.status, profit=profit_status),  # type: ignore[arg-type]
        rows=rows,
    )


def _profit_status(delivery: SourceResult, costs: Optional[dict[str, SourceResult]], with_profit: bool) -> SourceStatus:
    if not with_profit:
        return "no_access"
    if not delivery.ok:
        return "unavailable"  # without the projects, their costs can't be put against the fees
    if costs is None:
        return "ok"  # no retainers: nothing to read
    statuses = {result.status for result in costs.values()}
    if "no_access" in statuses:
        return "no_access"
    return "ok" if statuses == {"ok"} else "unavailable"


def _costs_by_project(costs: Optional[dict[str, SourceResult]], currency: str) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = defaultdict(Decimal)
    if not costs:
        return totals

    def add(project: Any, amount: Any, row_currency: Any) -> None:
        if project and (not row_currency or str(row_currency).upper() == currency.upper()):
            totals[str(project)] += Decimal(str(amount or 0))

    for row in (costs["cost_entries"].data or {}).get("data", []):
        add(row.get("work_unit_id") or row.get("project_id"), row.get("amount"), row.get("currency"))
    for row in (costs["expenses"].data or {}).get("data", []):
        add(row.get("work_unit_id") or row.get("project_id"), row.get("amount"), row.get("currency"))
    for row in (costs["ad_spend"].data or {}).get("months", []):
        add(row.get("project_id"), row.get("spend_paid_by_agency"), row.get("currency"))
    return totals


def _project(row: dict[str, Any]) -> RetainerProject:
    period = row.get("period") or None
    return RetainerProject(
        work_unit_id=row["work_unit_id"], code=row.get("code", ""), name=row.get("name", ""), status=row.get("status", ""),
        tasks=period.get("tasks") if period else None, rules=(period or {}).get("rules") or [],
    )


def _summary(summary: dict[str, Any]) -> RetainersSummary:
    def move(key: str) -> Movement:
        part = summary.get(key) or {}
        return Movement(count=int(part.get("count") or 0), mrr=money(part.get("mrr")))

    return RetainersSummary(
        mrr=money(summary.get("mrr")), mrr_previous=money(summary.get("mrr_previous")),
        active=int(summary.get("active") or 0),
        new=move("new"), lost=move("lost"), more=move("more"), less=move("less"),
    )
