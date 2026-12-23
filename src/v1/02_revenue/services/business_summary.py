"""Revenue, money owed, pipeline and AMC for one organization over a period (the CEO Command Center).

Billing figures come from Money (`finance_client.revenue_lines` and `finance_client.receivables`),
which already apply the earned-revenue rule (credit notes negative, taxable value before tax).
CRM breakdowns (clients, contracts, offerings, segments, pipeline, AMC, retainers) stay here.
When Money cannot be reached, billing figures are returned unavailable (`billing_available=False`,
None/empty) while the CRM figures still answer.
"""
import asyncio
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Iterable, Optional

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import FinanceServiceUnavailableError
from models.client import Client
from models.contract import Contract
from models.offering import Offering
from models.opportunity import Opportunity
from models.renewal import Renewal
from schemas.business_summary import (
    AmcSummary,
    AmountBucket,
    ClientCounts,
    Period,
    RevenueBusinessSummary,
    SegmentAmount,
    SegmentCount,
    StateCount,
    TopProduct,
    UnitCount,
    WorkUnitSegment,
)
from schemas.summary import MonthAmount
from services import finance_client, retainers
from services.summary_service import DEFAULT_CURRENCY, _money

AMC_CONTRACT_TYPE = "amc"
RENEWAL_WINDOW_DAYS = 30
# The pipeline is every opportunity not yet won or lost: the open stages plus older statuses
# outside the stage list, which the opportunity summary counts as "proposal".
CLOSED_STAGES = ("won", "lost")
NONE_KEY = "none"
HOME_COUNTRY = "IN"
GOVERNMENT_CLIENT_TYPE = "government"
HARDWARE_PRODUCT_LINE = "hardware"
TOP_PRODUCTS = 10
# Business segments (CEO design gaps plan, decision D5): every invoice line lands in the first one
# it matches. "associate" (a project given to an associate company) is decided by the gateway, which
# knows those projects from Delivery; the rest are decided here, in this order.
ASSOCIATE_SEGMENT = "associate"
BUSINESS_SEGMENTS = (
    ASSOCIATE_SEGMENT,
    "amc_hardware",
    "amc_services",
    "hardware_sales",
    "government_india",
    "government_international",
    "private_india",
    "private_international",
    "other",
)


def previous_period(from_date: date, to_date: date) -> tuple[date, date]:
    """The same number of days immediately before the period."""
    days = (to_date - from_date).days + 1
    return from_date - timedelta(days=days), from_date - timedelta(days=1)


def months_between(from_date: date, to_date: date) -> list[str]:
    """Every YYYY-MM from the period's first month to its last, oldest first."""
    keys, year, month = [], from_date.year, from_date.month
    while (year, month) <= (to_date.year, to_date.month):
        keys.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return keys


def _dec(value) -> Decimal:
    return Decimal(str(value or 0))


def _uuid(value) -> Optional[uuid.UUID]:
    return uuid.UUID(str(value)) if value else None


def _totals(rows: Iterable[tuple]) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = {}
    for key, amount in rows:
        name = str(key) if key else NONE_KEY
        totals[name] = totals.get(name, Decimal(0)) + _dec(amount)
    return totals


def _buckets(rows: Iterable[tuple], currency: str) -> list[AmountBucket]:
    ordered = sorted(_totals(rows).items(), key=lambda item: -item[1])
    return [AmountBucket(key=key, amount=_money(amount, currency)) for key, amount in ordered]


def _buckets_with_previous(rows: Iterable[tuple], previous_rows: Iterable[tuple], currency: str) -> list[AmountBucket]:
    """Every key of either period, largest first; a key only the previous period had shows 0 now."""
    current, previous = _totals(rows), _totals(previous_rows)
    keys = sorted(current.keys() | previous.keys(), key=lambda key: (-current.get(key, 0), -previous.get(key, 0), key))
    return [
        AmountBucket(
            key=key,
            amount=_money(current.get(key, 0), currency),
            previous=_money(previous.get(key, 0), currency),
        )
        for key in keys
    ]


def _sector_of(client_type: Optional[str]) -> str:
    return "government" if client_type == GOVERNMENT_CLIENT_TYPE else "private"


def _market_of(country: Optional[str]) -> str:
    return "india" if (country or HOME_COUNTRY).upper() == HOME_COUNTRY else "international"


def business_segment(contract_type: Optional[str], product_line: Optional[str], sector: Optional[str], market: str) -> str:
    """The segment of one invoice line, the first that matches (BUSINESS_SEGMENTS, after "associate").
    `sector` is None when the invoice names no customer."""
    if contract_type == AMC_CONTRACT_TYPE:
        return "amc_hardware" if product_line == HARDWARE_PRODUCT_LINE else "amc_services"
    if product_line == HARDWARE_PRODUCT_LINE:
        return "hardware_sales"
    if sector is None:
        return "other"
    return f"{sector}_{market}"


async def _load_maps(
    session: AsyncSession, org_id: uuid.UUID, invoices: list[dict], lines: list[dict]
) -> tuple[dict[uuid.UUID, Client], dict[uuid.UUID, Contract], dict[uuid.UUID, Offering]]:
    client_ids = {_uuid(inv.get("client_id")) for inv in invoices} - {None}
    contract_ids = {_uuid(inv.get("contract_id")) for inv in invoices} - {None}
    offering_ids = {_uuid(line.get("offering_id")) for line in lines} - {None}

    clients: dict[uuid.UUID, Client] = {}
    if client_ids:
        rows = (
            await session.execute(select(Client).where(Client.organization_id == org_id, Client.id.in_(client_ids)))
        ).scalars()
        clients = {row.id: row for row in rows}

    contracts: dict[uuid.UUID, Contract] = {}
    if contract_ids:
        rows = (
            await session.execute(
                select(Contract).where(Contract.organization_id == org_id, Contract.id.in_(contract_ids))
            )
        ).scalars()
        contracts = {row.id: row for row in rows}

    offerings: dict[uuid.UUID, Offering] = {}
    if offering_ids:
        rows = (
            await session.execute(
                select(Offering).where(Offering.organization_id == org_id, Offering.id.in_(offering_ids))
            )
        ).scalars()
        offerings = {row.id: row for row in rows}

    return clients, contracts, offerings


class BusinessSummaryService:
    @staticmethod
    async def revenue(
        session: AsyncSession, org_id: uuid.UUID, from_date: date, to_date: date, today: Optional[date] = None
    ) -> RevenueBusinessSummary:
        today = today or date.today()
        previous_from, previous_to = previous_period(from_date, to_date)

        billing_available = True
        current_data: dict = {"currency": DEFAULT_CURRENCY, "mixed_currencies": False, "invoices": [], "lines": []}
        previous_data: dict = {"currency": DEFAULT_CURRENCY, "mixed_currencies": False, "invoices": [], "lines": []}
        receivables_data: dict = {"currency": DEFAULT_CURRENCY, "outstanding": 0, "overdue": 0}
        try:
            client = finance_client.current()
            current_data, previous_data, receivables_data = await asyncio.gather(
                client.revenue_lines(org_id, from_date, to_date),
                client.revenue_lines(org_id, previous_from, previous_to),
                client.receivables(org_id, today),
            )
        except FinanceServiceUnavailableError:
            billing_available = False

        currency = current_data.get("currency") or DEFAULT_CURRENCY
        mixed = bool(current_data.get("mixed_currencies", False))
        invoices: list[dict] = current_data.get("invoices") or []
        lines: list[dict] = current_data.get("lines") or []
        prev_invoices: list[dict] = previous_data.get("invoices") or []
        prev_lines: list[dict] = previous_data.get("lines") or []

        clients, contracts, offerings = await _load_maps(
            session, org_id, invoices + prev_invoices, lines + prev_lines
        )

        inv_by_id = {str(inv["id"]): inv for inv in invoices}
        pipeline_amount = await _pipeline(session, org_id)
        client_counts = await _client_counts(session, org_id)
        clients_by_seg = await _clients_by_segment(session, org_id)
        clients_by_st = await _clients_by_state(session, org_id)
        amc_counts = await _amc_counts(session, org_id, today)
        retainer_summary = await retainers.mrr_summary(session, org_id, from_date, to_date, currency)

        if not billing_available:
            return RevenueBusinessSummary(
                currency=currency,
                mixed_currencies=False,
                billing_available=False,
                period=Period(from_date=from_date, to_date=to_date),
                previous_period=Period(from_date=previous_from, to_date=previous_to),
                revenue=None,
                revenue_previous=None,
                receivables=None,
                overdue=None,
                pipeline=_money(pipeline_amount, currency),
                clients=client_counts,
                revenue_by_month=[],
                revenue_by_vertical=[],
                revenue_by_state=[],
                revenue_by_client_type=[],
                revenue_by_contract_type=[],
                revenue_by_segment=[],
                revenue_by_product_line=[],
                clients_by_segment=clients_by_seg,
                clients_by_state=clients_by_st,
                revenue_by_work_unit=[],
                amc=AmcSummary(
                    active_contracts=amc_counts[0],
                    active_value=_money(amc_counts[1], currency),
                    clients=amc_counts[2],
                    renewals_due=amc_counts[3],
                    revenue=None,
                    revenue_previous=None,
                ),
                hardware_units=None,
                top_products=[],
                revenue_by_business_segment=[],
                business_segments_by_work_unit=[],
                retainers=retainer_summary,
            )

        revenue_total = sum((_dec(inv.get("taxable_total")) for inv in invoices), Decimal(0))
        revenue_prev_total = sum((_dec(inv.get("taxable_total")) for inv in prev_invoices), Decimal(0))
        outstanding = _dec(receivables_data.get("outstanding"))
        overdue = _dec(receivables_data.get("overdue"))

        by_month = _by_month(invoices, from_date, to_date, currency)
        by_vertical = _by_vertical(lines, offerings)
        by_state = [(inv.get("place_of_supply"), _dec(inv.get("taxable_total"))) for inv in invoices]
        by_state_prev = [(inv.get("place_of_supply"), _dec(inv.get("taxable_total"))) for inv in prev_invoices]
        by_client_type = _by_client_type(invoices, clients)
        by_contract_type = _by_contract_type(invoices, contracts)
        by_segment = _by_segment(invoices, clients, currency)
        by_product_line = _by_product_line(lines, offerings)
        by_product_line_prev = _by_product_line(prev_lines, offerings)
        by_work_unit = [
            (inv.get("work_unit_id"), _dec(inv.get("taxable_total")))
            for inv in invoices
            if inv.get("work_unit_id")
        ]
        amc_rev = _amc_revenue(invoices, contracts)
        amc_rev_prev = _amc_revenue(prev_invoices, contracts)
        hw_units = _hardware_units(lines, offerings)
        hw_units_prev = _hardware_units(prev_lines, offerings)
        top = _top_products(lines, offerings, currency)
        segments_data = _business_segments(lines, inv_by_id, clients, contracts, offerings, currency)

        return RevenueBusinessSummary(
            currency=currency,
            mixed_currencies=mixed,
            billing_available=True,
            period=Period(from_date=from_date, to_date=to_date),
            previous_period=Period(from_date=previous_from, to_date=previous_to),
            revenue=_money(revenue_total, currency),
            revenue_previous=_money(revenue_prev_total, currency),
            receivables=_money(outstanding, currency),
            overdue=_money(overdue, currency),
            pipeline=_money(pipeline_amount, currency),
            clients=client_counts,
            revenue_by_month=by_month,
            revenue_by_vertical=_buckets(by_vertical, currency),
            revenue_by_state=_buckets_with_previous(by_state, by_state_prev, currency),
            revenue_by_client_type=_buckets(by_client_type, currency),
            revenue_by_contract_type=_buckets(by_contract_type, currency),
            revenue_by_segment=by_segment,
            revenue_by_product_line=_buckets_with_previous(by_product_line, by_product_line_prev, currency),
            clients_by_segment=clients_by_seg,
            clients_by_state=clients_by_st,
            revenue_by_work_unit=_buckets(by_work_unit, currency),
            amc=AmcSummary(
                active_contracts=amc_counts[0],
                active_value=_money(amc_counts[1], currency),
                clients=amc_counts[2],
                renewals_due=amc_counts[3],
                revenue=_money(amc_rev, currency),
                revenue_previous=_money(amc_rev_prev, currency),
            ),
            hardware_units=UnitCount(amount=hw_units, previous=hw_units_prev),
            top_products=top,
            **segments_data,
            retainers=retainer_summary,
        )

    @staticmethod
    async def client_states(session: AsyncSession, org_id: uuid.UUID, client_ids: list[uuid.UUID]) -> dict[str, Optional[str]]:
        """The GST state of each of these customers of the organization; other ids are left out."""
        if not client_ids:
            return {}
        rows = (
            await session.execute(
                select(Client.id, Client.state_code).where(Client.organization_id == org_id, Client.id.in_(client_ids))
            )
        ).all()
        return {str(client_id): state_code for client_id, state_code in rows}


async def _scalar(session: AsyncSession, statement) -> Decimal:
    return Decimal(str((await session.execute(statement)).scalar() or 0))


async def _pipeline(session: AsyncSession, org_id: uuid.UUID) -> Decimal:
    return await _scalar(
        session,
        select(func.coalesce(func.sum(Opportunity.expected_value), 0)).where(
            Opportunity.organization_id == org_id, Opportunity.status.not_in(CLOSED_STAGES)
        ),
    )


async def _client_counts(session: AsyncSession, org_id: uuid.UUID) -> ClientCounts:
    rows = (
        await session.execute(
            select(Client.status, func.count()).where(Client.organization_id == org_id).group_by(Client.status)
        )
    ).all()
    counts = {status: int(count) for status, count in rows}
    return ClientCounts(total=sum(counts.values()), active=counts.get("active", 0))


def _by_month(invoices: list[dict], from_date: date, to_date: date, currency: str) -> list[MonthAmount]:
    per_month: dict[str, list] = {}
    for inv in invoices:
        month_key = str(inv.get("issue_date") or "")[:7]
        if not month_key:
            continue
        entry = per_month.setdefault(month_key, [0, Decimal(0)])
        entry[0] += 1
        entry[1] += _dec(inv.get("taxable_total"))
    return [
        MonthAmount(month=key, count=per_month.get(key, [0])[0], amount=_money(per_month.get(key, [0, 0])[1], currency))
        for key in months_between(from_date, to_date)
    ]


def _by_vertical(lines: list[dict], offerings: dict[uuid.UUID, Offering]) -> list[tuple]:
    rows = []
    for line in lines:
        offering = offerings.get(_uuid(line.get("offering_id"))) if line.get("offering_id") else None
        rows.append((offering.vertical_id if offering else None, _dec(line.get("taxable_value"))))
    return rows


def _by_client_type(invoices: list[dict], clients: dict[uuid.UUID, Client]) -> list[tuple]:
    rows = []
    for inv in invoices:
        client = clients.get(_uuid(inv.get("client_id"))) if inv.get("client_id") else None
        if client is None:
            continue
        rows.append((client.client_type, _dec(inv.get("taxable_total"))))
    return rows


def _by_contract_type(invoices: list[dict], contracts: dict[uuid.UUID, Contract]) -> list[tuple]:
    rows = []
    for inv in invoices:
        contract = contracts.get(_uuid(inv.get("contract_id"))) if inv.get("contract_id") else None
        rows.append((contract.contract_type if contract else None, _dec(inv.get("taxable_total"))))
    return rows


def _by_segment(invoices: list[dict], clients: dict[uuid.UUID, Client], currency: str) -> list[SegmentAmount]:
    totals: dict[tuple[str, str], Decimal] = {}
    for inv in invoices:
        client = clients.get(_uuid(inv.get("client_id"))) if inv.get("client_id") else None
        if client is None:
            continue
        key = (_sector_of(client.client_type), _market_of(inv.get("country")))
        totals[key] = totals.get(key, Decimal(0)) + _dec(inv.get("taxable_total"))
    ordered = sorted(totals.items(), key=lambda item: -item[1])
    return [SegmentAmount(sector=sector, market=market, amount=_money(amount, currency)) for (sector, market), amount in ordered]


def _by_product_line(lines: list[dict], offerings: dict[uuid.UUID, Offering]) -> list[tuple]:
    rows = []
    for line in lines:
        offering = offerings.get(_uuid(line.get("offering_id"))) if line.get("offering_id") else None
        rows.append((offering.product_line if offering else None, _dec(line.get("taxable_value"))))
    return rows


async def _amc_counts(session: AsyncSession, org_id: uuid.UUID, today: date) -> tuple[int, Decimal, int, int]:
    active_amc = (
        Contract.organization_id == org_id,
        Contract.contract_type == AMC_CONTRACT_TYPE,
        Contract.status == "active",
    )
    count, value, clients = (
        await session.execute(
            select(
                func.count(),
                func.coalesce(func.sum(Contract.total_value), 0),
                func.count(func.distinct(Contract.client_id)),
            ).where(*active_amc)
        )
    ).one()
    renewals_due = (
        await session.execute(
            select(func.count())
            .select_from(Renewal)
            .join(Contract, Contract.id == Renewal.contract_id)
            .where(
                Contract.organization_id == org_id,
                Renewal.status == "pending",
                Renewal.date >= today,
                Renewal.date <= today + timedelta(days=RENEWAL_WINDOW_DAYS),
            )
        )
    ).scalar()
    return int(count), _dec(value), int(clients), int(renewals_due or 0)


def _amc_revenue(invoices: list[dict], contracts: dict[uuid.UUID, Contract]) -> Decimal:
    total = Decimal(0)
    for inv in invoices:
        contract = contracts.get(_uuid(inv.get("contract_id"))) if inv.get("contract_id") else None
        if contract is not None and contract.contract_type == AMC_CONTRACT_TYPE:
            total += _dec(inv.get("taxable_total"))
    return total


def _sector():
    return case((Client.client_type == GOVERNMENT_CLIENT_TYPE, "government"), else_="private")


def _market():
    """India or abroad from the customer's billing address (tax profiles live in Money)."""
    return case((func.upper(func.coalesce(Client.country, HOME_COUNTRY)) == HOME_COUNTRY, "india"), else_="international")


async def _clients_by_segment(session: AsyncSession, org_id: uuid.UUID) -> list[SegmentCount]:
    rows = (
        await session.execute(
            select(_sector(), _market(), func.count())
            .where(Client.organization_id == org_id)
            .group_by(_sector(), _market())
        )
    ).all()
    return [SegmentCount(sector=sector, market=market, count=int(count)) for sector, market, count in sorted(rows, key=lambda r: -r[2])]


async def _clients_by_state(session: AsyncSession, org_id: uuid.UUID) -> list[StateCount]:
    rows = (
        await session.execute(
            select(Client.state_code, func.count()).where(Client.organization_id == org_id).group_by(Client.state_code)
        )
    ).all()
    return [StateCount(key=state or NONE_KEY, count=int(count)) for state, count in sorted(rows, key=lambda r: -r[1])]


def _hardware_units(lines: list[dict], offerings: dict[uuid.UUID, Offering]) -> float:
    total = Decimal(0)
    for line in lines:
        offering = offerings.get(_uuid(line.get("offering_id"))) if line.get("offering_id") else None
        if offering is not None and offering.product_line == HARDWARE_PRODUCT_LINE:
            total += _dec(line.get("quantity"))
    return float(total)


def _top_products(lines: list[dict], offerings: dict[uuid.UUID, Offering], currency: str) -> list[TopProduct]:
    grouped: dict[uuid.UUID, list] = {}
    for line in lines:
        offering = offerings.get(_uuid(line.get("offering_id"))) if line.get("offering_id") else None
        if offering is None:
            continue
        entry = grouped.setdefault(offering.id, [offering.name, Decimal(0), Decimal(0)])
        entry[1] += _dec(line.get("quantity"))
        entry[2] += _dec(line.get("taxable_value"))
    ordered = sorted(grouped.items(), key=lambda item: (-item[1][2], item[1][0]))[:TOP_PRODUCTS]
    return [
        TopProduct(offering_id=offering_id, name=name, units=float(units), revenue=_money(amount, currency))
        for offering_id, (name, units, amount) in ordered
    ]


def _business_segments(
    lines: list[dict],
    inv_by_id: dict[str, dict],
    clients: dict[uuid.UUID, Client],
    contracts: dict[uuid.UUID, Contract],
    offerings: dict[uuid.UUID, Offering],
    currency: str,
) -> dict:
    """`revenue_by_business_segment` and, for invoices that name a project, the same per project."""
    totals: dict[str, Decimal] = {}
    per_project: dict[tuple[uuid.UUID, str], Decimal] = {}
    for line in lines:
        inv = inv_by_id.get(str(line.get("invoice_id")))
        if inv is None:
            continue
        client = clients.get(_uuid(inv.get("client_id"))) if inv.get("client_id") else None
        contract = contracts.get(_uuid(inv.get("contract_id"))) if inv.get("contract_id") else None
        offering = offerings.get(_uuid(line.get("offering_id"))) if line.get("offering_id") else None
        client_sector = _sector_of(client.client_type) if client is not None else None
        market = _market_of(inv.get("country"))
        key = business_segment(
            contract.contract_type if contract else None,
            offering.product_line if offering else None,
            client_sector,
            market,
        )
        amount = _dec(line.get("taxable_value"))
        totals[key] = totals.get(key, Decimal(0)) + amount
        work_unit_id = _uuid(inv.get("work_unit_id"))
        if work_unit_id is not None:
            per_project[(work_unit_id, key)] = per_project.get((work_unit_id, key), Decimal(0)) + amount
    return {
        "revenue_by_business_segment": _buckets(totals.items(), currency),
        "business_segments_by_work_unit": [
            WorkUnitSegment(work_unit_id=work_unit_id, key=key, amount=_money(amount, currency))
            for (work_unit_id, key), amount in per_project.items()
        ],
    }
