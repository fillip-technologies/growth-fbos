"""
A project's money over its whole life, and a customer's projects side by side (data import plan, D).

Built on `project_profit.py`: the same readers (`ScreenReader`), the same `SourceResult` statuses, and the same
rule that anything unread is unknown, never zero, and hides the profit. The month-by-month screen is unchanged.

One calculation, `build_money`, is used for one project and for many. The loader makes a fixed set of calls
whatever the number of projects (at most 200): the projects, contract billing, ad spend, how many projects share each
contract, Money's payments and costs, the team lines, and People's cost of them.

Income (before GST):
- With a contract: the contract's billing over its whole life, shared equally between the projects made from it.
  An agreed price on the project is then not used (`contract_overrides_price`), so nothing counts twice.
- Without one: the agreed price, and GST at the agreed GST % (none when blank).
- Neither: income is "not set" and profit is hidden.

Received and due include GST and count TDS as received; income, costs and profit do not. They are never subtracted
from each other.
- Without a contract: received is what Money attributes to the project (see 11_finance/services/project_money.py);
  due is price + GST - received.
- With a contract: received is what contract billing says was settled (its share) plus payments tagged with the
  project that billing does not hold (old imported payments, advances not yet allocated); due is the contract's
  balance due (its share). Old payments never reduce a contract's current invoices.

Costs (before GST) = books + history-only expenses + ad spend we paid + team cost. Each is one source, so nothing
is counted twice: a history expense posts nothing to the books, payroll posts nothing against a project, and ad
spend is read from campaigns, not from expenses. What the data cannot tell apart is an ad payment that was also
entered by hand as an expense on the project: the note on the answer says so.

Pay: the team total is shown to everyone who sees the money; each person's line only with
`people.compensation.read`. No amount of pay is ever put in a message or a log.
"""
import asyncio
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Optional
import uuid

import httpx

from config import settings
from exceptions import ScreenSourceError
from schemas.project_money import (
    CostFigures, CustomerMoney, CustomerMoneySources, LeftOut, MainProject, MoneyProblem, MoneyProject, MoneySources, MoneyTotal,
    ProjectMoney, TeamCost, TeamLine, UnassignedPayments,
)
from schemas.project_profit import SourceStatus
from services.ceo_sources import SourceResult
from services.project_profit import NOT_APPLICABLE, ScreenReader, _uuid

DELIVERY_LIST_PATH = "/api/delivery/v1/work-units"
REVENUE_CLIENT_PATH = "/api/revenue/v1/clients/{id}"
REVENUE_BILLING_PATH = "/api/revenue/v1/contract-billing-totals"
REVENUE_LIFETIME_SPEND_PATH = "/api/revenue/v1/campaigns/lifetime-spend"
DELIVERY_CONTRACT_COUNTS_PATH = "/api/delivery/v1/internal/contracts/project-counts"
DELIVERY_WORKSTREAMS_PATH = "/api/delivery/v1/internal/work-units/workstreams"
DELIVERY_TEAM_COSTS_PATH = "/api/delivery/v1/internal/work-units/team-costs"
FINANCE_PROJECT_MONEY_PATH = "/api/finance/v1/internal/projects/money"
PEOPLE_TEAM_COSTS_PATH = "/api/people/v1/internal/team-costs"
PEOPLE_NAMES_PATH = "/api/people/v1/internal/workers/names"
MAX_PROJECTS = 200
LIST_PAGE = 100
PEOPLE_BATCH = 500
ID_BATCH = 200  # ids per read: the services take at most 200 projects in one call
CENT = Decimal("0.01")
ZERO = Decimal(0)
DEFAULT_CURRENCY = "INR"
UNREAD: SourceResult = SourceResult("unavailable")


@dataclass(frozen=True)
class Flags:
    """What the caller may see, from what the gateway itself knows of them (never from the website)."""

    see_expenses: bool
    see_pay: bool


@dataclass
class TeamRow:
    worker_id: uuid.UUID
    start: date
    end: Optional[date]
    share_pct: Decimal
    currency: str
    amount: Optional[Decimal]  # the amount typed on the line, used as it is
    cost: Optional[Decimal] = None
    # None: the cost is known. Otherwise why it is not: salary records missing for some days, another currency, or
    # the cost could not be asked for.
    problem: Optional[str] = None


@dataclass
class Inputs:
    project: dict[str, Any]
    billing: Optional[SourceResult]  # None: the project has no contract; data = {"totals": {...}, "projects": n}
    payments: SourceResult  # data = Money's row for the project
    ad_spend: SourceResult  # data = {currency: amount string}
    team_status: SourceStatus = "ok"
    team: list[TeamRow] = field(default_factory=list)
    names: dict[uuid.UUID, tuple[str, str]] = field(default_factory=dict)
    # Delivery's list of the project's workstreams (data = {"workstreams": [{id, contract_id, has_price}], "too_many": bool}).
    # None: the project has none. Their payments, costs, ad spend and team cost are already inside the other inputs.
    streams: Optional[SourceResult] = None


# --------------------------------------------------------------------------- the calculation (pure)


def _dec(value: Any) -> Optional[Decimal]:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _out(value: Optional[Decimal]) -> Optional[float]:
    return float(value.quantize(CENT, rounding=ROUND_HALF_UP)) if value is not None else None


def _by_currency(raw: Any) -> Optional[dict[str, Decimal]]:
    """{"INR": "12.00"} as Decimals; None when it is not that (an answer that cannot be trusted)."""
    if not isinstance(raw, dict):
        return None
    parsed = {}
    for currency, amount in raw.items():
        number = _dec(amount)
        if number is None:
            return None
        parsed[str(currency).upper()] = number
    return parsed


def _in(amounts: dict[str, Decimal], currency: str, other: set[str]) -> Decimal:
    """The part of `amounts` in `currency`; amounts in any other currency are named, never added."""
    total = ZERO
    for code, amount in amounts.items():
        if code == currency:
            total += amount
        elif amount != ZERO:
            other.add(code)
    return total


def _project(project: dict[str, Any]) -> MoneyProject:
    return MoneyProject(
        id=uuid.UUID(str(project["id"])), code=str(project.get("code") or ""), name=str(project.get("name") or ""),
        status=str(project.get("status") or ""), ongoing=bool(project.get("ongoing")),
        client_id=_uuid((project.get("client") or {}).get("id")), contract_id=_uuid((project.get("contract") or {}).get("id")),
    )


def build_money(inputs: Inputs, flags: Flags, with_lines: bool = False) -> ProjectMoney:
    """Pure: one project's money from what each service answered. `with_lines` adds each person's line, for a
    caller who may see pay."""
    project = inputs.project
    problems: list[MoneyProblem] = []
    notes: list[str] = []
    other: set[str] = set()

    def problem(part: str, message: str) -> None:
        problems.append(MoneyProblem(part=part, message=message))  # type: ignore[arg-type]

    price = _dec(project.get("agreed_price"))
    gst_pct = _dec(project.get("agreed_gst_pct"))
    contract_id = _uuid((project.get("contract") or {}).get("id"))
    currency = str(project.get("currency") or DEFAULT_CURRENCY).upper()
    parent = project.get("parent") if isinstance(project.get("parent"), dict) and project["parent"].get("id") else None
    is_stream = parent is not None
    unit_contract = contract_id  # the contract on this unit, as the workstreams below it are compared with
    different_contract = False
    if is_stream:
        # A workstream's income is its main project's. Its own contract billing is never read here: the contract is the
        # main project's (workstreams copy it), and reading it again would count the same billing twice.
        known = "contract_id" in parent
        different_contract = contract_id is not None and known and _uuid(parent.get("contract_id")) != contract_id
        contract_id = None

    # ------------------------------------------------------------------ income, and what contract billing says
    income = gst = billing_paid = billing_due = None
    fee_share: Optional[float] = None
    projects_on_contract: Optional[int] = None
    overrides = False
    if is_stream and different_contract:
        source, income_status = "not_set", "not_applicable"
        problem("income", "This workstream bills through a different contract than its main project. Its income isn't worked out here, so profit is not shown.")
    elif is_stream and (unit_contract is not None or price is None):
        source, income_status = "main_project", "not_applicable"
        notes.append("This is a workstream. Its income is counted on the main project, so there is no income, due or profit here: only what was received and what it cost.")
    elif contract_id is not None:
        source = "contract"
        overrides = price is not None
        if overrides:
            notes.append("This project has a contract, so its income comes from the contract's billing. The agreed price on the project is not used.")
        billing = inputs.billing or UNREAD
        income_status: SourceStatus = billing.status
        if billing.ok:
            totals, count = (billing.data or {}).get("totals") or {}, (billing.data or {}).get("projects")
            fees, spend, tax = _dec(totals.get("fees_billed")), _dec(totals.get("spend_rebilled")), _dec(totals.get("gst"))
            paid, owed = _dec(totals.get("paid")), _dec(totals.get("balance_due"))
            if None in (fees, spend, tax, paid, owed) or not isinstance(count, int) or count < 1:
                income_status = "unavailable"
            else:
                currency = str(totals.get("currency") or currency).upper()
                share = Decimal(1) / Decimal(count)
                projects_on_contract, fee_share = count, float(round(share, 6))
                income, gst = (fees + spend) * share, tax * share
                billing_paid, billing_due = paid * share, owed * share
                if count > 1:
                    notes.append(f"{count} projects were made from this contract. Each counts an equal share of its billing.")
        if income is None:
            reason = {
                "no_access": "You don't have access to this contract's billing, so income, received and due are not shown.",
            }.get(income_status, "The contract's billing couldn't be read just now, so income, received and due are unknown. Try again shortly.")
            problem("income", reason)
    elif price is not None:
        source, income_status = "agreed_price", "ok"
        if gst_pct is None:
            notes.append("No GST % is set on this project, so GST on the agreed price is counted as none.")
        income = price
        gst = price * (gst_pct or ZERO) / Decimal(100)
    else:
        source, income_status = "not_set", "not_applicable"
        problem("income", "No agreed price is set and the project has no contract, so income and profit are not shown. Set the agreed price on the project.")

    # ------------------------------------------------------------------ received and due
    payments = inputs.payments
    row = payments.data if payments.ok and isinstance(payments.data, dict) else {}
    received = due = None
    received_other = False
    if payments.ok:
        paid_now, beyond = _by_currency(row.get("received")), _by_currency(row.get("received_beyond_contract"))
        if paid_now is None or beyond is None:
            payments = UNREAD
        else:
            seen: set[str] = set()
            if contract_id is not None:
                if billing_paid is not None:
                    received = billing_paid + _in(beyond, currency, seen)
            else:
                received = _in(paid_now, currency, seen)
            other |= seen
            received_other = bool(seen)
            if seen:
                problem("received", f"Some payments are in {', '.join(sorted(seen))}. They are not added to {currency} figures, so what is due can't be worked out.")
    if not payments.ok:
        problem("received", {
            "no_access": "You don't have access to payments, so what was received is not shown.",
        }.get(payments.status, "Payments couldn't be read just now, so what was received is unknown. Try again shortly."))
    if contract_id is not None:
        due = billing_due
    elif income is not None and received is not None and not received_other:
        due = income + (gst or ZERO) - received

    # ------------------------------------------------------------------ costs
    costs_row = row.get("costs") if payments.ok else None
    if not flags.see_expenses:
        expenses_status: SourceStatus = "no_access"
    elif not payments.ok:
        expenses_status = payments.status if payments.status != "ok" else "unavailable"
    elif not isinstance(costs_row, dict):
        expenses_status = "unavailable"
    else:
        expenses_status = "ok"
    books = history = None
    if expenses_status == "ok":
        seen = set()
        outside = {str(c).upper() for c in costs_row.get("outside_books_currencies") or []}
        books_amount, history_amounts = _dec(costs_row.get("books")), _by_currency(costs_row.get("history"))
        if books_amount is None or history_amounts is None:
            expenses_status = "unavailable"
        else:
            books_in = _in({DEFAULT_CURRENCY: books_amount}, currency, seen)  # the books are in rupees
            history_in = _in(history_amounts, currency, seen)
            seen |= outside - {currency}
            if seen:
                other |= seen
                problem("currency", f"Some expenses are in {', '.join(sorted(seen))}, not {currency}. They are not added, so costs and profit are not shown.")
            elif outside:
                problem("expenses", "An expense on this project is in a currency the books don't take, so costs and profit are not shown.")
            else:
                books, history = books_in, history_in
    if expenses_status == "no_access":
        problem("expenses", "You can't see expenses, so costs and profit are not shown.")
    elif expenses_status != "ok":
        problem("expenses", "Expenses couldn't be read just now, so costs and profit are not shown. Try again shortly.")

    ad = None
    if inputs.ad_spend.ok:
        amounts = _by_currency(inputs.ad_spend.data)
        if amounts is None:
            inputs.ad_spend = UNREAD
        else:
            seen = set()
            spent = _in(amounts, currency, seen)
            if seen:
                other |= seen
                problem("currency", f"Ad spend was paid in {', '.join(sorted(seen))}, not {currency}. It is not added, so costs and profit are not shown.")
            else:
                ad = spent
    if not inputs.ad_spend.ok:
        problem("ad_spend", {
            "no_access": "You don't have access to ad campaigns, so ad spend and profit are not shown.",
        }.get(inputs.ad_spend.status, "Ad spend couldn't be read just now, so costs and profit are not shown. Try again shortly."))
    if ad is not None and ad > ZERO and ((books or ZERO) + (history or ZERO)) > ZERO:
        notes.append("Ad spend we paid is read from campaigns. If the same payment was also entered as an expense on this project, it is counted twice.")

    team_total, unknown_lines, team_other = _team(inputs, currency)
    other |= team_other
    if team_other:
        problem("currency", f"Some team cost lines are in {', '.join(sorted(team_other))}, not {currency}. They are not added, so costs and profit are not shown.")
    if inputs.team_status != "ok":
        problem("team_cost", "Team cost couldn't be worked out just now. Try again shortly.")
    elif unknown_lines:
        problem("team_cost", (
            f"Team cost can't be worked out: pay records are missing for part of the time of {unknown_lines} "
            f"team line{'s' if unknown_lines != 1 else ''}, or are in another currency. Add the pay records, or give an amount on the line."
        ))

    # ------------------------------------------------------------------ workstreams: their money is counted with the project
    streams = inputs.streams
    stream_status: SourceStatus = "ok"
    stream_count = 0
    own_income_streams = 0
    if streams is not None:
        listed = streams.data if streams.ok and isinstance(streams.data, dict) else {}
        raw = listed.get("workstreams")
        if not streams.ok or not isinstance(raw, list) or not isinstance(listed.get("too_many"), bool):
            stream_status = streams.status if not streams.ok else "unavailable"
            problem("workstreams", {
                "no_access": "You don't have access to this project's workstreams, so received, costs and profit are not shown.",
            }.get(stream_status, "The workstreams couldn't be read just now, so received, costs and profit are not shown. Try again shortly."))
        elif listed["too_many"]:
            stream_status = "unavailable"
            problem("workstreams", "This project has too many workstreams to add up here, so received, costs and profit are not shown.")
        else:
            stream_count = len(raw)
            for item in raw:
                item_contract = str(item.get("contract_id") or "").lower() or None
                covered = item_contract is not None and unit_contract is not None and item_contract == str(unit_contract).lower()
                if not covered and (item_contract is not None or item.get("has_price")):
                    own_income_streams += 1
            if stream_count:
                notes.append(f"Payments and costs of its {stream_count} workstream{'s' if stream_count != 1 else ''} are counted here, each once.")
            if own_income_streams:
                problem("workstreams", (
                    f"{own_income_streams} workstream{'s have' if own_income_streams != 1 else ' has'} its own price or a different contract, so "
                    "its income is not in this project's income. Its payments and costs are counted here, so profit is not shown."
                ))
                if source == "agreed_price":
                    due = None
    if stream_status != "ok":
        received = due = books = history = ad = team_total = None  # a part of the money is missing: unknown, never short

    parts = (books, history, ad, team_total)
    total = sum(parts, ZERO) if all(part is not None for part in parts) else None
    hidden = stream_status != "ok" or own_income_streams > 0
    profit = income - total if income is not None and total is not None and not hidden else None
    margin = (profit / income * 100).quantize(CENT, rounding=ROUND_HALF_UP) if profit is not None and income else None
    if profit is None and source not in ("not_set", "main_project") and not hidden and not (is_stream and different_contract):
        problem("profit", "Profit is not shown until every part above can be read.")

    lines = None
    if with_lines and flags.see_pay:
        lines = [
            TeamLine(
                worker_id=r.worker_id, name=inputs.names.get(r.worker_id, ("", ""))[0], code=inputs.names.get(r.worker_id, ("", ""))[1],
                from_date=r.start, to_date=r.end, share_pct=float(r.share_pct), cost=_out(r.cost), amount_given=r.amount is not None,
            )
            for r in inputs.team
        ]
    return ProjectMoney(
        project=_project(project), currency=currency, income_source=source, contract_overrides_price=overrides,  # type: ignore[arg-type]
        income=_out(income), gst=_out(gst), total_with_gst=_out(income + gst) if income is not None and gst is not None else None,
        received=_out(received), due=_out(due),
        costs=CostFigures(books=_out(books), history_expenses=_out(history), ad_spend=_out(ad), team=_out(team_total), total=_out(total)),
        profit=_out(profit), margin_pct=float(margin) if margin is not None else None,
        fee_share=fee_share, projects_on_contract=projects_on_contract,
        sources=MoneySources(
            income=income_status, payments=payments.status, expenses=expenses_status, ad_spend=inputs.ad_spend.status,  # type: ignore[arg-type]
            team_cost="unavailable" if inputs.team_status == "ok" and unknown_lines else inputs.team_status, workstreams=stream_status,
        ),
        other_currencies=sorted(other), problems=problems, notes=notes, workstream_count=stream_count,
        main_project=MainProject(id=uuid.UUID(str(parent["id"])), code=str(parent.get("code") or ""), name=str(parent.get("name") or "")) if parent else None,
        team=TeamCost(total=_out(team_total), people_count=len({r.worker_id for r in inputs.team}), lines_unknown=unknown_lines, people=lines),
    )


def _team(inputs: Inputs, currency: str) -> tuple[Optional[Decimal], int, set[str]]:
    """(team cost or None when any part is unknown, lines whose cost is unknown, currencies left out). An amount typed
    on a line is used as it is, whether the line is still running or not."""
    if inputs.team_status != "ok":
        return None, 0, set()
    other: set[str] = set()
    unknown = 0
    total = ZERO
    for row in inputs.team:
        if row.problem is not None or row.cost is None:
            unknown += 1
            row.cost = None
            continue
        if row.currency.upper() != currency:
            other.add(row.currency.upper())
            unknown += 1
            row.cost = None
            continue
        total += row.cost
    return (None if unknown else total), unknown, other


# --------------------------------------------------------------------------- the reads


def _money_row(result: SourceResult, project_id: uuid.UUID) -> SourceResult:
    if not result.ok:
        return result
    for row in (result.data or {}).get("data", []):
        if str(row.get("work_unit_id")) == str(project_id):
            return SourceResult("ok", row)
    return SourceResult("unavailable")  # asked for and not answered: unknown, never "nothing came in"


async def _team_rows(reader: ScreenReader, organization_id: uuid.UUID, inputs: SourceResult) -> tuple[SourceStatus, dict[uuid.UUID, list[TeamRow]]]:
    """The team lines of every project, each with its cost: asked of People for the lines with no amount typed."""
    if not inputs.ok:
        return inputs.status, {}
    rows: dict[uuid.UUID, list[TeamRow]] = {}
    pending: dict[str, TeamRow] = {}
    for raw in (inputs.data or {}).get("data", []):
        try:
            row = TeamRow(
                worker_id=uuid.UUID(str(raw["worker_id"])), start=date.fromisoformat(raw["valid_from"]),
                end=date.fromisoformat(raw["valid_to"]) if raw.get("valid_to") else None,
                share_pct=Decimal(str(raw["share_pct"])), currency=str(raw.get("currency") or DEFAULT_CURRENCY),
                amount=Decimal(str(raw["amount"])) if raw.get("amount") is not None else None,
            )
            project_id = uuid.UUID(str(raw["work_unit_id"]))
            key = str(raw["id"])
        except (KeyError, ValueError, TypeError, InvalidOperation):
            return "unavailable", {}
        if row.amount is not None:
            row.cost = row.amount
        else:
            pending[key] = row
        rows.setdefault(project_id, []).append(row)
    keys = list(pending)
    answered: dict[str, dict[str, Any]] = {}
    failed = False
    for start in range(0, len(keys), PEOPLE_BATCH):
        items = [
            {
                "key": key, "worker_id": str(pending[key].worker_id), "from": pending[key].start.isoformat(),
                "to": pending[key].end.isoformat() if pending[key].end else None,
                "share_pct": str(pending[key].share_pct), "currency": pending[key].currency,
            }
            for key in keys[start : start + PEOPLE_BATCH]
        ]
        result = await reader.post_internal(
            settings.people_service_url, PEOPLE_TEAM_COSTS_PATH, {"organization_id": str(organization_id), "items": items}
        )
        if not result.ok:
            failed = True
            break
        answered.update({str(a.get("key")): a for a in (result.data or {}).get("data", []) if isinstance(a, dict)})
    for key, row in pending.items():
        answer = answered.get(key)
        total = _dec(answer.get("total")) if answer else None
        if failed or answer is None or total is None:
            row.problem = "unanswered"
        elif answer.get("complete") is True:
            row.cost = total
        else:
            row.problem = "other_currency" if answer.get("other_currency") and not answer.get("no_salary") else "no_salary"
    return ("unavailable" if failed else "ok"), rows


async def _get_in_batches(
    reader: ScreenReader, base: str, path: str, key: str, ids: list[str], extra: list[tuple[str, str]], *, internal: bool = False
) -> SourceResult:
    """One read per ID_BATCH ids (the services take at most 200), answers joined. Any batch that fails fails the read."""
    if not ids:
        return NOT_APPLICABLE
    results = await asyncio.gather(*(
        reader.get(base, path, [*extra, *((key, i) for i in ids[start : start + ID_BATCH])], internal=internal)
        for start in range(0, len(ids), ID_BATCH)
    ))
    for result in results:
        if not result.ok:
            return result
    return SourceResult("ok", {"data": [row for result in results for row in (result.data or {}).get("data", [])]})


def _streams_of(result: SourceResult, project_id: str) -> SourceResult:
    if not result.ok:
        return result
    for row in (result.data or {}).get("data", []):
        if str(row.get("work_unit_id")) == project_id:
            return SourceResult("ok", {"workstreams": row.get("workstreams"), "too_many": row.get("too_many")})
    return SourceResult("unavailable")


async def _load(
    reader: ScreenReader, organization_id: uuid.UUID, projects: list[dict[str, Any]], flags: Flags,
    *, client_id: Optional[uuid.UUID] = None, with_lines: bool = False,
) -> tuple[list[ProjectMoney], SourceResult]:
    """Every project's money, and (with `client_id`) Money's total of the customer's payments with no project.

    A project's workstreams (every depth) are read first, whoever may see them; their payments, costs, ad spend and
    team cost are asked for with the project's own and counted under it."""
    org = str(organization_id)

    async def nothing() -> SourceResult:
        return NOT_APPLICABLE

    ids = [str(p["id"]) for p in projects]
    streams_read = await reader.get(
        settings.delivery_service_url, DELIVERY_WORKSTREAMS_PATH, [("organization_id", org), *(("work_unit_id", i) for i in ids)], internal=True,
    ) if ids else NOT_APPLICABLE
    streams = {i: _streams_of(streams_read, i) for i in ids} if ids else {}
    members: dict[str, list[str]] = {}
    for i, found in streams.items():
        listed = (found.data or {}).get("workstreams") if found.ok else None
        members[i] = [str(w["id"]) for w in listed if isinstance(w, dict) and w.get("id")] if isinstance(listed, list) else []
    units = list(dict.fromkeys([*ids, *(m for ms in members.values() for m in ms)]))
    # A workstream's contract billing is its main project's: only a project that is not a workstream reads one.
    contracts = list(dict.fromkeys(
        str((p.get("contract") or {}).get("id")) for p in projects if (p.get("contract") or {}).get("id") and not p.get("parent")
    ))

    billing, spend, counts, money, team_inputs = await asyncio.gather(
        reader.get(settings.revenue_service_url, REVENUE_BILLING_PATH, [("contract_id", c) for c in contracts]) if contracts else nothing(),
        _get_in_batches(reader, settings.revenue_service_url, REVENUE_LIFETIME_SPEND_PATH, "project_id", units, []),
        reader.get(
            settings.delivery_service_url, DELIVERY_CONTRACT_COUNTS_PATH,
            [("organization_id", org), *(("contract_id", c) for c in contracts)], internal=True,
        ) if contracts else nothing(),
        reader.post_internal(settings.finance_service_url, FINANCE_PROJECT_MONEY_PATH, {
            "organization_id": org, "include_costs": flags.see_expenses, **({"client_id": str(client_id)} if client_id else {}),
            "projects": [
                {
                    "work_unit_id": str(p["id"]),
                    "contract_id": None if p.get("parent") else (p.get("contract") or {}).get("id"),
                    "members": members.get(str(p["id"]), []),
                }
                for p in projects
            ],
        }) if ids or client_id else nothing(),
        _get_in_batches(reader, settings.delivery_service_url, DELIVERY_TEAM_COSTS_PATH, "work_unit_id", units, [("organization_id", org)], internal=True),
    )
    team_status, team_rows = await _team_rows(reader, organization_id, team_inputs) if ids else ("ok", {})
    names: dict[uuid.UUID, tuple[str, str]] = {}
    if with_lines and flags.see_pay and team_rows:
        workers = list(dict.fromkeys(r.worker_id for rows in team_rows.values() for r in rows))
        found = await reader.get(
            settings.people_service_url, PEOPLE_NAMES_PATH, [("organization_id", org), *(("worker_id", str(w)) for w in workers)], internal=True,
        )
        for row in (found.data or {}).get("data", []) if found.ok else []:
            names[uuid.UUID(str(row["worker_id"]))] = (str(row.get("name") or ""), str(row.get("code") or ""))

    totals_by_contract = {str(r.get("contract_id")): r for r in (billing.data or {}).get("data", [])} if billing.ok else {}
    counts_by_contract = {str(r.get("contract_id")): r.get("projects") for r in (counts.data or {}).get("data", [])} if counts.ok else {}
    spend_by_unit = {str(r.get("project_id")): r.get("spend_paid_by_agency") or {} for r in (spend.data or {}).get("data", [])} if spend.ok else {}

    built = []
    for project in projects:
        project_id = uuid.UUID(str(project["id"]))
        contract_id = (project.get("contract") or {}).get("id")
        contract: Optional[SourceResult] = None
        if contract_id and not project.get("parent"):
            key = str(contract_id)
            if not billing.ok:
                contract = billing
            elif not counts.ok or key not in totals_by_contract:
                contract = SourceResult("unavailable")
            else:
                contract = SourceResult("ok", {"totals": totals_by_contract[key], "projects": counts_by_contract.get(key)})
        payments = _money_row(money, project_id)
        counted = [str(project_id), *members.get(str(project_id), [])]
        ad_total: dict[str, Any] = {}
        for unit in counted:
            for currency, amount in (spend_by_unit.get(unit) or {}).items():
                ad_total[currency] = float(Decimal(str(ad_total.get(currency, 0))) + Decimal(str(amount)))
        team = [row for unit in counted for row in team_rows.get(uuid.UUID(unit), [])]
        built.append(build_money(
            Inputs(
                project=project, billing=contract, payments=payments,
                ad_spend=SourceResult("ok", ad_total) if spend.ok else spend,
                team_status=team_status, team=team, names=names, streams=streams.get(str(project_id)),
            ),
            flags, with_lines,
        ))
    unassigned = money if not money.ok else SourceResult("ok", (money.data or {}).get("unassigned_payments"))
    return built, unassigned


# --------------------------------------------------------------------------- the screens


async def load_project_money(
    http: httpx.AsyncClient, authorization: str, organization_id: uuid.UUID, project_id: uuid.UUID, flags: Flags,
) -> ProjectMoney:
    """The project is read with the caller's own token first: only someone who may see it gets anything, and the
    service's 401, 403 or 404 is relayed (the same rule as the month-by-month screen)."""
    reader = ScreenReader(http, authorization, organization_id, flags.see_expenses)
    project = await reader.project(project_id)
    parent = project.get("parent")
    if isinstance(parent, dict) and parent.get("id"):
        # Is this workstream on the main project's contract? Asked with the caller's own token: if they may not open the
        # main project the answer is simply not known, and the workstream's income stays "on the main project".
        try:
            main = await reader.project(uuid.UUID(str(parent["id"])))
            project = {**project, "parent": {**parent, "contract_id": (main.get("contract") or {}).get("id")}}
        except ScreenSourceError:
            pass
    built, _ = await _load(reader, organization_id, [project], flags, with_lines=True)
    return built[0]


async def load_customer_money(
    http: httpx.AsyncClient, authorization: str, organization_id: uuid.UUID, client_id: uuid.UUID, flags: Flags,
) -> CustomerMoney:
    """The customer's projects the caller may see (up to 200), each with the same figures, in a fixed number of calls."""
    reader = ScreenReader(http, authorization, organization_id, flags.see_expenses)
    await reader.required(
        settings.revenue_service_url, REVENUE_CLIENT_PATH.format(id=client_id), None,
        "CUSTOMER_UNAVAILABLE", "The customer can't be read right now. Try again shortly.",
    )
    projects: list[dict[str, Any]] = []
    cursor: Optional[str] = None
    truncated = False
    while True:
        params: dict[str, Any] = {"client_id": str(client_id), "top_level": "true", "limit": LIST_PAGE}
        if cursor:
            params["cursor"] = cursor
        page = await reader.required(
            settings.delivery_service_url, DELIVERY_LIST_PATH, params, "PROJECTS_UNAVAILABLE",
            "The projects can't be read right now. Try again shortly.",
        )
        projects += list(page.get("data") or [])
        meta = page.get("page") or {}
        cursor = meta.get("next_cursor") if meta.get("has_more") else None
        if cursor is None:
            break
        if len(projects) >= MAX_PROJECTS:
            truncated = True
            break
    projects = projects[:MAX_PROJECTS]
    rows, unassigned = await _load(reader, organization_id, projects, flags, client_id=client_id)
    total, left_out = _total(rows)
    amounts = (unassigned.data or {}) if unassigned.ok else {}
    return CustomerMoney(
        client_id=client_id, projects=rows, project_count=len(rows), truncated=truncated, total=total, left_out=left_out,
        unassigned_payments=UnassignedPayments(
            count=int(amounts.get("count") or 0), amounts={c: float(Decimal(str(a))) for c, a in (amounts.get("amounts") or {}).items()},
        ) if unassigned.ok and isinstance(unassigned.data, dict) else None,
        sources=CustomerMoneySources(payments=unassigned.status),  # type: ignore[arg-type]
    )


def _total(rows: list[ProjectMoney]) -> tuple[Optional[MoneyTotal], list[LeftOut]]:
    """The projects added up, only when every one is fully known and in one currency; otherwise nothing is added and
    each project that is not fully known is named with why."""
    left_out: list[LeftOut] = []
    for row in rows:
        figures = (row.income, row.gst, row.received, row.due, row.costs.total, row.profit)
        if any(f is None for f in figures):
            reasons = list(dict.fromkeys(p.message for p in row.problems if p.part != "profit")) or [
                next((p.message for p in row.problems), "Some figures can't be read.")
            ]
            left_out.append(LeftOut(project_id=row.project.id, code=row.project.code, name=row.project.name, message=" ".join(reasons)))
    currencies = {row.currency for row in rows}
    if not rows or left_out:
        return None, left_out
    if len(currencies) > 1:
        return None, [LeftOut(project_id=rows[0].project.id, name="", message="The projects are in different currencies, so they are not added together.")]
    total = {
        "income": sum((Decimal(str(r.income)) for r in rows), ZERO), "gst": sum((Decimal(str(r.gst)) for r in rows), ZERO),
        "received": sum((Decimal(str(r.received)) for r in rows), ZERO), "due": sum((Decimal(str(r.due)) for r in rows), ZERO),
        "costs": sum((Decimal(str(r.costs.total)) for r in rows), ZERO), "profit": sum((Decimal(str(r.profit)) for r in rows), ZERO),
    }
    margin = (total["profit"] / total["income"] * 100).quantize(CENT, rounding=ROUND_HALF_UP) if total["income"] else None
    return MoneyTotal(
        currency=currencies.pop(), margin_pct=float(margin) if margin is not None else None, **{k: _out(v) for k, v in total.items()},  # type: ignore[arg-type]
    ), []
