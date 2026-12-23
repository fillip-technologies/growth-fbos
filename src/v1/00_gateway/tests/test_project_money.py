"""A project's money over its whole life, and a customer's projects (data import plan, D)."""
from decimal import Decimal
import json
import uuid

import httpx
import pytest

from dependencies import get_http_client
from main import app
import permissions
from services.ceo_sources import SourceResult
from services.project_money import Flags, Inputs, TeamRow, build_money
from datetime import date

BASE = "/api/bff/v1"
ORG = uuid.uuid4()
CLIENT, CONTRACT = uuid.uuid4(), uuid.uuid4()
TOKEN = {"Authorization": "Bearer t"}
ALL = (permissions.PROJECT_PROFIT_READ, permissions.FINANCE_EXPENSE_READ, permissions.PEOPLE_COMPENSATION_READ)
PAY = "73333.33"  # a salary figure that must never appear in an answer to someone who may not see pay
WORKER = uuid.uuid4()
PAY_FLOAT = float(PAY)


def make_project(pid=None, *, contract=None, price="100000.00", gst="18.00", currency="INR", name="Acme site") -> dict:
    return {
        "id": str(pid or uuid.uuid4()), "code": "PRJ-1", "name": name, "status": "ongoing", "ongoing": False,
        "client": {"id": str(CLIENT)}, "contract": {"id": str(contract)} if contract else None, "currency": currency,
        "agreed_price": price, "agreed_gst_pct": gst,
    }


def ok(data=None) -> SourceResult:
    return SourceResult("ok", data)


def billing(**over) -> SourceResult:
    totals = {"contract_id": str(CONTRACT), "currency": "INR", "fees_billed": 80000, "spend_rebilled": 20000, "gst": 18000,
              "drafted": 0, "invoiced": 118000, "paid": 59000, "balance_due": 59000, **over}
    return ok({"totals": totals, "projects": 1})


def money_row(received=None, beyond=None, books="25000.00", history=None, outside=(), costs=True) -> SourceResult:
    return ok({
        "received": received if received is not None else {}, "received_beyond_contract": beyond or {},
        "costs": {"books": books, "history": history or {}, "outside_books_currencies": list(outside)} if costs else None,
    })


def inputs(project=None, *, billing_=None, payments=None, ad=None, team=(), team_status="ok") -> Inputs:
    return Inputs(
        project=project or make_project(), billing=billing_, payments=payments or money_row({"INR": "118000.00"}),
        ad_spend=ad or ok({"INR": "5000.00"}), team_status=team_status, team=list(team),
        names={WORKER: ("Asha Rao", "EMP-1")},
    )


def team_row(cost="30000.00", *, amount=None, problem=None, currency="INR") -> TeamRow:
    return TeamRow(WORKER, date(2026, 1, 1), None, Decimal("50"), currency, Decimal(amount) if amount else None,
                   Decimal(cost) if cost is not None else None, problem)


FLAGS = Flags(see_expenses=True, see_pay=True)


# --------------------------------------------------------------------------- the calculation


def test_an_agreed_price_without_a_contract_gives_income_gst_received_due_costs_and_profit():
    money = build_money(inputs(team=[team_row()], payments=money_row({"INR": "50000.00"}, history={"INR": "2000.00"})), FLAGS)
    assert money.income_source == "agreed_price" and money.contract_overrides_price is False
    assert (money.income, money.gst, money.total_with_gst) == (100000, 18000, 118000)
    assert (money.received, money.due) == (50000, 68000)  # with GST on both sides, never mixed with income
    assert money.costs.model_dump() == {"books": 25000, "history_expenses": 2000, "ad_spend": 5000, "team": 30000, "total": 62000}
    assert (money.profit, money.margin_pct) == (38000, 38)  # before GST on both sides
    assert money.problems == [] and money.other_currencies == []


def test_with_a_contract_billing_wins_over_the_price_and_the_answer_says_so():
    money = build_money(inputs(make_project(contract=CONTRACT), billing_=billing(), payments=money_row(beyond={"INR": "2500.00"})), FLAGS)
    assert money.income_source == "contract" and money.contract_overrides_price is True
    assert (money.income, money.gst) == (100000, 18000)  # not 100000 + the agreed price
    assert (money.received, money.due) == (61500, 59000)  # billing's 59000 + old payments billing doesn't hold
    assert any("agreed price on the project is not used" in n for n in money.notes)


def test_a_contract_shared_by_two_projects_counts_half_each():
    shared = ok({"totals": billing().data["totals"], "projects": 2})
    money = build_money(inputs(make_project(contract=CONTRACT), billing_=shared), FLAGS)
    assert (money.income, money.gst, money.fee_share, money.projects_on_contract) == (50000, 9000, 0.5, 2)
    assert money.received == 29500 and money.due == 29500


def test_neither_contract_nor_price_hides_profit_and_says_how_to_fix_it():
    money = build_money(inputs(make_project(price=None, gst=None)), FLAGS)
    assert money.income_source == "not_set" and money.income is None and money.profit is None and money.margin_pct is None
    assert any("agreed price" in p.message for p in money.problems if p.part == "income")
    assert money.received == 118000 and money.due is None  # what came in is still shown


def test_a_blank_gst_percent_counts_as_none_with_a_note():
    money = build_money(inputs(make_project(gst=None)), FLAGS)
    assert (money.gst, money.total_with_gst) == (0, 100000) and any("No GST %" in n for n in money.notes)


@pytest.mark.parametrize("part", ["billing", "payments", "expenses", "ad_spend", "team", "team_inputs"])
def test_each_source_down_in_turn_is_unknown_never_zero(part):
    down = SourceResult("unavailable")
    project = make_project(contract=CONTRACT)
    kwargs = {"billing_": billing(), "team": [team_row()]}
    if part == "billing":
        kwargs["billing_"] = down
    if part == "payments":
        kwargs["payments"] = down
    if part == "expenses":
        kwargs["payments"] = money_row(costs=False)
    if part == "ad_spend":
        kwargs["ad"] = down
    if part == "team":
        kwargs["team"] = [team_row(None, problem="unanswered")]
    if part == "team_inputs":
        kwargs["team_status"] = "unavailable"
    money = build_money(inputs(project, **kwargs), FLAGS)
    assert money.profit is None and money.margin_pct is None
    unknown = {
        "billing": [money.income, money.received, money.due], "payments": [money.received],
        "expenses": [money.costs.books, money.costs.total], "ad_spend": [money.costs.ad_spend, money.costs.total],
        "team": [money.costs.team, money.costs.total], "team_inputs": [money.costs.team, money.costs.total],
    }[part]
    assert all(value is None for value in unknown), unknown
    assert money.problems, "it says what is missing"


def test_without_the_expense_permission_costs_and_profit_are_not_shown():
    money = build_money(inputs(), Flags(see_expenses=False, see_pay=True))
    assert money.sources.expenses == "no_access" and money.costs.books is None and money.costs.total is None and money.profit is None
    assert money.costs.ad_spend == 5000 and money.costs.team is not None  # what was readable still shows


def test_a_missing_salary_makes_team_cost_unknown_and_names_no_pay():
    lines = [team_row(), team_row(None, problem="no_salary")]
    money = build_money(inputs(team=lines), FLAGS, with_lines=True)
    assert money.team.total is None and money.costs.team is None and money.costs.total is None and money.profit is None
    assert money.team.lines_unknown == 1 and money.team.people_count == 1
    message = next(p.message for p in money.problems if p.part == "team_cost")
    assert "pay records are missing" in message and "30000" not in message and PAY not in message
    assert [line.cost for line in money.team.people] == [30000, None]  # the known line is still shown to who may see pay


def test_an_amount_typed_on_a_running_line_counts_in_full_and_a_salary_in_another_currency_is_unknown():
    running = team_row("90000.00", amount="90000.00")  # no end date, an amount: used as it is
    money = build_money(inputs(team=[running]), FLAGS, with_lines=True)
    assert money.costs.team == 90000 and money.team.people[0].amount_given is True
    usd = build_money(inputs(team=[team_row("500.00", currency="USD")]), FLAGS)
    assert usd.costs.team is None and usd.other_currencies == ["USD"] and usd.profit is None


def test_other_currencies_are_named_never_added():
    money = build_money(inputs(payments=money_row({"INR": "1000.00", "USD": "50.00"}, history={"USD": "9.00"})), FLAGS)
    assert money.other_currencies == ["USD"]
    assert money.received == 1000 and money.due is None  # a due that ignored the dollars would be wrong
    assert money.costs.history_expenses is None and money.profit is None
    assert any("USD" in p.message for p in money.problems)


def test_an_expense_the_books_cannot_take_hides_profit():
    money = build_money(inputs(payments=money_row(outside=["INR"])), FLAGS)
    assert money.costs.books is None and money.profit is None


def test_history_and_posted_expenses_add_once_and_ad_spend_gets_a_double_count_note():
    money = build_money(inputs(payments=money_row(history={"INR": "700.00"}, books="300.00")), FLAGS)
    assert (money.costs.books, money.costs.history_expenses, money.costs.ad_spend) == (300, 700, 5000)
    assert any("counted twice" in n for n in money.notes)


def test_no_per_person_figure_without_the_pay_permission():
    money = build_money(inputs(team=[team_row()]), Flags(see_expenses=True, see_pay=False), with_lines=True)
    assert money.team.people is None and money.team.people_count == 1 and money.team.total == 30000
    assert "Asha" not in money.model_dump_json()


# --------------------------------------------------------------------------- the routes


class Downstream:
    def __init__(self, codes=ALL, projects=None, down=(), pages=None) -> None:
        self.codes = codes
        self.projects = projects if projects is not None else [make_project(contract=None)]
        self.down = set(down)  # path fragments that answer 503
        self.denied: set[str] = set()  # path fragments that answer 403
        self.leave_out: set[str] = set()  # answers that come back 200 but without what was asked for
        self.calls: list[httpx.Request] = []
        self.bodies: dict[str, dict] = {}
        self.streams: dict[str, list[dict]] = {}  # project id -> its workstreams as Delivery answers them
        self.too_many: set[str] = set()
        self.spend: dict[str, dict] = {}  # unit id -> ad spend we paid (the first project's 5000 when empty)
        self.team_units: dict[str, list[dict]] = {}  # unit id -> its team lines (every line on the first id when empty)
        self.money_received: dict[str, str] = {}  # project id -> what Money answers as received
        self.pay_rows = [{"id": str(uuid.uuid4()), "work_unit_id": None, "worker_id": str(WORKER), "valid_from": "2026-01-01",
                          "valid_to": None, "share_pct": "50.00", "amount": None, "currency": "INR"}]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        if path.endswith("/internal/authz/actor"):
            return httpx.Response(200, json={"user_id": str(uuid.uuid4()), "organization_id": str(ORG), "user_type": "employee",
                                             "name": "Asha", "is_superuser": False, "permissions": list(self.codes)})
        for fragment in self.down:
            if fragment in path:
                return httpx.Response(503)
        for fragment in self.denied:
            if fragment in path:
                return httpx.Response(403, json={"detail": {"code": "PERMISSION_DENIED"}})
        params = request.url.params
        if path.endswith("/delivery/v1/work-units"):
            cursor = params.get("cursor")
            start, end = (100, 200) if cursor else (0, 100)
            more = len(self.projects) > end
            return httpx.Response(200, json={"data": self.projects[start:end], "page": {"has_more": more, "next_cursor": "c2" if more else None}})
        if "/delivery/v1/work-units/" in path and "/internal/" not in path:
            for project in self.projects:
                if path.endswith(project["id"]):
                    return httpx.Response(200, json=project)
            return httpx.Response(404, json={"detail": {"code": "WORK_UNIT_NOT_FOUND", "message": "nope"}})
        if "/revenue/v1/clients/" in path:
            return httpx.Response(200, json={"id": str(CLIENT)})
        if path.endswith("/contract-billing-totals"):
            ids = params.get_list("contract_id")
            return httpx.Response(200, json={"data": [] if "billing" in self.leave_out else [billing().data["totals"] | {"contract_id": c} for c in ids]})
        if path.endswith("/campaigns/lifetime-spend"):
            if self.spend:
                return httpx.Response(200, json={"data": [{"project_id": u, "spend_paid_by_agency": self.spend[u]} for u in params.get_list("project_id") if u in self.spend]})
            return httpx.Response(200, json={"data": [{"project_id": p["id"], "spend_paid_by_agency": {"INR": 5000}} for p in self.projects[:1]]})
        if path.endswith("/internal/contracts/project-counts"):
            return httpx.Response(200, json={"data": [{"contract_id": c, "projects": 1} for c in params.get_list("contract_id")]})
        if path.endswith("/internal/projects/money"):
            body = json.loads(request.content)
            self.bodies["money"] = body
            rows = [] if "money" in self.leave_out else [{"work_unit_id": p["work_unit_id"], "received": {"INR": self.money_received.get(p["work_unit_id"], "118000.00")}, "received_beyond_contract": {},
                     "costs": {"books": "25000.00", "history": {}, "outside_books_currencies": []} if body["include_costs"] else None}
                    for p in body["projects"]]
            out = {"data": rows}
            if body.get("client_id"):
                out["unassigned_payments"] = {"count": 2, "amounts": {"INR": "4000.00"}}
            return httpx.Response(200, json=out)
        if path.endswith("/internal/work-units/workstreams"):
            return httpx.Response(200, json={"data": [
                {"work_unit_id": i, "workstreams": [] if i in self.too_many else self.streams.get(i, []), "too_many": i in self.too_many}
                for i in params.get_list("work_unit_id")
            ]})
        if path.endswith("/internal/work-units/team-costs"):
            ids = params.get_list("work_unit_id")
            if self.team_units:
                return httpx.Response(200, json={"data": [row | {"work_unit_id": u} for u in ids for row in self.team_units.get(u, [])]})
            return httpx.Response(200, json={"data": [row | {"work_unit_id": ids[0]} for row in self.pay_rows if ids]})
        if path.endswith("/internal/team-costs"):
            body = json.loads(request.content)
            return httpx.Response(200, json={"data": [] if "people" in self.leave_out else [
                {"key": i["key"], "total": PAY, "currency": "INR", "complete": True, "no_salary": [], "other_currency": []}
                for i in body["items"]]})
        if path.endswith("/internal/workers/names"):
            return httpx.Response(200, json={"data": [{"worker_id": str(WORKER), "name": "Asha Rao", "code": "EMP-1"}]})
        return httpx.Response(503)

    def asked(self, suffix: str) -> list[httpx.Request]:
        return [c for c in self.calls if c.url.path.endswith(suffix)]


@pytest.fixture
def downstream():
    def use(**kwargs) -> Downstream:
        fake = Downstream(**kwargs)
        client = httpx.AsyncClient(transport=httpx.MockTransport(fake))
        app.dependency_overrides[get_http_client] = lambda: client
        return fake

    yield use
    app.dependency_overrides.clear()


async def get(path: str, headers=TOKEN) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(f"{BASE}{path}", headers=headers)


@pytest.mark.asyncio
async def test_a_project_with_a_price_and_the_pay_permission_shows_everything(downstream):
    fake = downstream()
    pid = fake.projects[0]["id"]
    res = await get(f"/screens/projects/{pid}/money")
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["income"], body["gst"], body["received"], body["due"]) == (100000, 18000, 118000, 0)
    assert body["costs"] == {"books": 25000, "history_expenses": 0, "ad_spend": 5000, "team": PAY_FLOAT, "total": round(30000 + PAY_FLOAT, 2)}
    assert body["team"]["people"][0]["name"] == "Asha Rao" and body["team"]["people"][0]["cost"] == PAY_FLOAT
    assert body["profit"] == round(100000 - 30000 - PAY_FLOAT, 2)
    # the internal reads use the internal token, the caller's own reads use their token
    assert "Authorization" not in fake.asked("/internal/projects/money")[0].headers
    assert fake.asked("/internal/projects/money")[0].headers.get("X-FBOS-Internal-Token", "") == ""  # unset in tests


@pytest.mark.asyncio
async def test_without_the_pay_permission_there_is_no_per_person_figure_anywhere(downstream):
    fake = downstream(codes=(permissions.PROJECT_PROFIT_READ, permissions.FINANCE_EXPENSE_READ))
    res = await get(f"/screens/projects/{fake.projects[0]['id']}/money")
    body = res.json()
    assert res.status_code == 200 and body["team"]["people"] is None and body["team"]["people_count"] == 1
    assert body["team"]["total"] == PAY_FLOAT  # the total, as agreed
    assert "Asha" not in res.text and str(WORKER) not in res.text
    assert not fake.asked("/internal/workers/names")  # not even asked


@pytest.mark.asyncio
async def test_without_the_profit_permission_nothing_is_read_and_a_hidden_project_is_relayed(downstream):
    fake = downstream(codes=(permissions.FINANCE_EXPENSE_READ,))
    denied = await get(f"/screens/projects/{fake.projects[0]['id']}/money")
    assert denied.status_code == 403 and denied.json()["detail"]["meta"]["required_permission"] == "insight.project_profit.read"
    assert not fake.asked("/internal/projects/money")

    fake = downstream()
    missing = await get(f"/screens/projects/{uuid.uuid4()}/money")
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "WORK_UNIT_NOT_FOUND"
    assert not fake.asked("/internal/projects/money") and not fake.asked("/internal/work-units/team-costs")


@pytest.mark.asyncio
async def test_without_the_expense_permission_money_is_not_asked_for_costs(downstream):
    fake = downstream(codes=(permissions.PROJECT_PROFIT_READ,))
    body = (await get(f"/screens/projects/{fake.projects[0]['id']}/money")).json()
    assert fake.bodies["money"]["include_costs"] is False
    assert body["sources"]["expenses"] == "no_access" and body["profit"] is None and body["costs"]["books"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fragment,field", [
    ("/internal/projects/money", "payments"), ("/campaigns/lifetime-spend", "ad_spend"),
    ("/internal/work-units/team-costs", "team_cost"), ("/internal/team-costs", "team_cost"),
])
async def test_a_source_down_makes_that_part_unknown_and_hides_profit(downstream, fragment, field):
    fake = downstream(down=(fragment,))
    body = (await get(f"/screens/projects/{fake.projects[0]['id']}/money")).json()
    assert body["profit"] is None and body["margin_pct"] is None
    assert body["sources"][field] != "ok" or field == "payments"
    assert body["problems"]


@pytest.mark.asyncio
async def test_contract_billing_down_or_denied_hides_income(downstream):
    project = make_project(contract=CONTRACT)
    fake = downstream(projects=[project], down=("/contract-billing-totals",))
    body = (await get(f"/screens/projects/{project['id']}/money")).json()
    assert body["income"] is None and body["received"] is None and body["due"] is None and body["profit"] is None
    assert body["sources"]["income"] == "unavailable"
    fake = downstream(projects=[project])
    fake.denied.add("/contract-billing-totals")
    body = (await get(f"/screens/projects/{project['id']}/money")).json()
    assert body["sources"]["income"] == "no_access" and body["income"] is None


@pytest.mark.asyncio
async def test_the_other_company_header_is_passed_to_every_caller_read(downstream):
    other = uuid.uuid4()
    fake = downstream()
    await get(f"/screens/projects/{fake.projects[0]['id']}/money", headers={**TOKEN, "X-Organization-Id": str(other)})
    assert fake.bodies["money"]["organization_id"] == str(other)
    for call in fake.asked("/campaigns/lifetime-spend"):
        assert call.headers["X-Organization-Id"] == str(other)


@pytest.mark.asyncio
@pytest.mark.parametrize("left_out", ["money", "billing", "people"])
async def test_an_answer_with_no_row_for_what_was_asked_is_unknown_never_zero(downstream, left_out):
    project = make_project(contract=CONTRACT if left_out == "billing" else None)
    fake = downstream(projects=[project])
    fake.leave_out.add(left_out)
    body = (await get(f"/screens/projects/{project['id']}/money")).json()
    assert body["profit"] is None and body["problems"]
    unknown = {
        "money": [body["received"], body["due"], body["costs"]["books"]],
        "billing": [body["income"], body["received"], body["due"]],
        "people": [body["costs"]["team"], body["team"]["total"]],
    }[left_out]
    assert all(value is None for value in unknown), body


# --------------------------------------------------------------------------- the customer's projects


@pytest.mark.asyncio
async def test_every_unknown_row_is_explained_with_all_its_reasons_and_its_code(downstream):
    project = make_project(name="No price", price=None, gst=None)
    downstream(codes=(permissions.PROJECT_PROFIT_READ,), projects=[project])  # no expense access either
    body = (await get(f"/screens/customers/{CLIENT}/project-money")).json()
    (item,) = body["left_out"]
    assert item["code"] == "PRJ-1" and item["name"] == "No price" and item["project_id"] == project["id"]
    assert "agreed price" in item["message"] and "expenses" in item["message"]  # both reasons, not only the first


@pytest.mark.asyncio
async def test_a_customers_projects_with_a_total_and_payments_with_no_project(downstream):
    fake = downstream(projects=[make_project(name="One"), make_project(name="Two")])
    res = await get(f"/screens/customers/{CLIENT}/project-money")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["project_count"] == 2 and body["truncated"] is False
    assert all(p["team"]["people"] is None for p in body["projects"])  # never a person's figure here
    assert body["total"]["income"] == 200000 and body["total"]["received"] == 236000 and body["left_out"] == []
    assert body["unassigned_payments"] == {"count": 2, "amounts": {"INR": 4000.0}}


@pytest.mark.asyncio
async def test_a_total_is_only_given_when_every_row_is_known_and_the_rest_is_named(downstream):
    fake = downstream(projects=[make_project(name="Priced"), make_project(name="No price", price=None, gst=None)])
    body = (await get(f"/screens/customers/{CLIENT}/project-money")).json()
    assert body["total"] is None
    assert [item["name"] for item in body["left_out"]] == ["No price"] and "agreed price" in body["left_out"][0]["message"]
    assert body["projects"][0]["profit"] is not None  # the known row still shows its own figures


@pytest.mark.asyncio
async def test_one_and_fifty_projects_make_the_same_calls(downstream):
    seen = {}
    for count in (1, 50):  # half of them with a contract, so the contract reads are in play for 50
        fake = downstream(projects=[make_project(contract=CONTRACT if i % 2 else None) for i in range(count)])
        assert (await get(f"/screens/customers/{CLIENT}/project-money")).status_code == 200
        seen[count] = len(fake.calls)
    # one project has no contract, so it skips three reads; both must still be a fixed, small number
    assert seen[50] <= 10 and seen[1] <= seen[50]
    plain = {}
    for count in (1, 50):
        fake = downstream(projects=[make_project() for _ in range(count)])
        await get(f"/screens/customers/{CLIENT}/project-money")
        plain[count] = len(fake.calls)
    contracts = {}
    for count in (2, 50):
        fake = downstream(projects=[make_project(contract=CONTRACT) for _ in range(count)])
        await get(f"/screens/customers/{CLIENT}/project-money")
        contracts[count] = len(fake.calls)
    assert plain[1] == plain[50] and contracts[2] == contracts[50]


@pytest.mark.asyncio
async def test_more_than_200_projects_are_cut_and_say_so(downstream):
    fake = downstream(projects=[make_project() for _ in range(230)])
    body = (await get(f"/screens/customers/{CLIENT}/project-money")).json()
    assert body["truncated"] is True and body["project_count"] == 200
    assert len(fake.bodies["money"]["projects"]) == 200


@pytest.mark.asyncio
async def test_a_customer_screen_needs_the_profit_permission(downstream):
    fake = downstream(codes=(permissions.FINANCE_EXPENSE_READ,))
    assert (await get(f"/screens/customers/{CLIENT}/project-money")).status_code == 403
    assert not fake.asked("/internal/projects/money")


# --------------------------------------------------------------------------- internal routes stay internal


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [
    "/api/finance/v1/internal/projects/money", "/api/finance/v1/internal/ledger-actuals", "/api/finance/v1/internal/postings",
    "/api/people/v1/internal/team-costs", "/api/people/v1/internal/workers/by-code", "/api/people/v1/internal/workers/names",
    "/api/delivery/v1/internal/work-units/team-costs", "/api/delivery/v1/internal/contracts/project-counts",
    "/api/revenue/v1/internal/anything", "/api/finance/v1/INTERNAL/projects/money",
])
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_internal_routes_are_not_reachable_through_the_proxy(path, method):
    seen: list[httpx.Request] = []
    app.state.http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: (seen.append(r), httpx.Response(200, json={}))[1]))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            res = await client.request(method, path, json={} if method == "POST" else None, headers={"X-FBOS-Internal-Token": "guess"})
    finally:
        app.state.http_client = None
    assert res.status_code == 404 and seen == []


@pytest.mark.asyncio
async def test_public_routes_still_go_through_the_proxy():
    seen: list[httpx.Request] = []
    app.state.http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: (seen.append(r), httpx.Response(200, json={}))[1]))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            res = await client.get("/api/insight/v1/internal-audits")  # a name that only starts with "internal"
    finally:
        app.state.http_client = None
    assert res.status_code == 200 and len(seen) == 1


# --------------------------------------------------------------------------- workstreams (review 4, item 2)


def stream(pid, *, contract=None, price=False) -> dict:
    return {"id": str(pid), "contract_id": str(contract) if contract else None, "has_price": price}


def pay_row(amount="1000.00") -> dict:
    return {"id": str(uuid.uuid4()), "worker_id": str(WORKER), "valid_from": "2026-01-01", "valid_to": None,
            "share_pct": "100.00", "amount": amount, "currency": "INR"}


@pytest.mark.asyncio
async def test_a_main_projects_costs_include_its_workstreams_ad_spend_and_team_each_once(downstream):
    main, one, two = make_project(), uuid.uuid4(), uuid.uuid4()
    fake = downstream(projects=[main])
    fake.streams[main["id"]] = [stream(one), stream(two)]
    fake.spend = {main["id"]: {"INR": 5000}, str(one): {"INR": 1000}}
    fake.team_units = {main["id"]: [pay_row("2000.00")], str(two): [pay_row("3000.00")]}
    body = (await get(f"/screens/projects/{main['id']}/money")).json()
    sent = fake.bodies["money"]["projects"][0]
    assert sent["work_unit_id"] == main["id"] and sorted(sent["members"]) == sorted([str(one), str(two)])
    asked_spend = sorted(fake.asked("/campaigns/lifetime-spend")[0].url.params.get_list("project_id"))
    assert asked_spend == sorted([main["id"], str(one), str(two)])
    assert body["costs"]["ad_spend"] == 6000 and body["costs"]["team"] == 5000
    assert body["income"] == 100000 and body["profit"] == 100000 - 25000 - 6000 - 5000
    assert body["problems"] == []


@pytest.mark.asyncio
async def test_workstreams_of_the_same_contract_do_not_add_income_again(downstream):
    main_id, one = uuid.uuid4(), uuid.uuid4()
    main = make_project(main_id, contract=CONTRACT, price=None)
    fake = downstream(projects=[main])
    fake.streams[str(main_id)] = [stream(one, contract=CONTRACT)]
    body = (await get(f"/screens/projects/{main_id}/money")).json()
    assert body["income_source"] == "contract" and body["income"] == 100000 and body["projects_on_contract"] == 1
    assert not any(p["part"] == "workstreams" for p in body["problems"]) and body["profit"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("own", [stream(uuid.uuid4(), price=True), stream(uuid.uuid4(), contract=uuid.uuid4())])
async def test_a_workstream_with_its_own_price_or_contract_is_named_and_hides_profit(downstream, own):
    main = make_project()
    fake = downstream(projects=[main])
    fake.streams[main["id"]] = [own]
    body = (await get(f"/screens/projects/{main['id']}/money")).json()
    assert body["income"] == 100000 and body["profit"] is None and body["due"] is None  # its income is not in this one
    assert body["costs"]["total"] is not None  # its costs still are
    assert [p["part"] for p in body["problems"] if p["part"] == "workstreams"] == ["workstreams"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["too_many", "down"])
async def test_workstreams_that_cannot_be_listed_make_the_figures_unknown_never_short(downstream, failure):
    main = make_project()
    fake = downstream(projects=[main])
    if failure == "too_many":
        fake.too_many.add(main["id"])
    else:
        fake.down.add("/internal/work-units/workstreams")
    body = (await get(f"/screens/projects/{main['id']}/money")).json()
    assert body["received"] is None and body["due"] is None and body["costs"]["total"] is None and body["profit"] is None
    assert any(p["part"] == "workstreams" for p in body["problems"])


@pytest.mark.asyncio
async def test_a_workstreams_own_tab_shows_its_own_money_and_points_to_the_main_project(downstream):
    main_id, one = uuid.uuid4(), uuid.uuid4()
    child = make_project(one, contract=CONTRACT, price=None, name="Phase 2") | {"parent": {"id": str(main_id), "code": "PRJ-9", "name": "Whole site"}}
    fake = downstream(projects=[make_project(main_id, contract=CONTRACT, price=None), child])
    fake.money_received[str(one)] = "4000.00"
    body = (await get(f"/screens/projects/{one}/money")).json()
    assert body["income_source"] == "main_project" and body["income"] is None and body["due"] is None and body["profit"] is None
    assert body["main_project"] == {"id": str(main_id), "code": "PRJ-9", "name": "Whole site"}
    assert body["received"] == 4000 and body["costs"]["total"] is not None
    assert body["problems"] == [] and any("main project" in n for n in body["notes"])
    assert fake.bodies["money"]["projects"][0]["contract_id"] is None  # contract billing is the main project's


@pytest.mark.asyncio
async def test_a_workstream_with_its_own_price_shows_its_own_profit(downstream):
    main_id, one = uuid.uuid4(), uuid.uuid4()
    child = make_project(one, price="50000.00") | {"parent": {"id": str(main_id), "code": "PRJ-9", "name": "Whole site"}}
    downstream(projects=[make_project(main_id, price=None), child])
    body = (await get(f"/screens/projects/{one}/money")).json()
    assert body["income_source"] == "agreed_price" and body["income"] == 50000 and body["profit"] is not None
    assert body["main_project"]["id"] == str(main_id)


@pytest.mark.asyncio
async def test_totals_include_a_workstream_the_caller_cannot_open_and_never_name_it(downstream):
    main = make_project(name="Whole site")
    fake = downstream(projects=[main])  # the workstream is not in what the caller may read: its page would 404
    secret = uuid.uuid4()
    fake.streams[main["id"]] = [stream(secret)]
    fake.spend = {str(secret): {"INR": 700}}
    res = await get(f"/screens/projects/{main['id']}/money")
    assert res.json()["costs"]["ad_spend"] == 700 and str(secret) not in res.text


@pytest.mark.asyncio
async def test_the_customer_table_asks_for_workstreams_once_and_in_bounded_batches(downstream):
    mains = [make_project() for _ in range(3)]
    fake = downstream(projects=mains)
    extra = [uuid.uuid4() for _ in range(220)]
    fake.streams[mains[0]["id"]] = [stream(u) for u in extra[:50]]
    fake.streams[mains[1]["id"]] = [stream(u) for u in extra[50:100]]
    fake.streams[mains[2]["id"]] = [stream(u) for u in extra[100:150]]
    res = await get(f"/screens/customers/{CLIENT}/project-money")
    assert res.status_code == 200, res.text
    assert len(fake.asked("/internal/work-units/workstreams")) == 1 and len(fake.asked("/internal/projects/money")) == 1
    for call in (*fake.asked("/campaigns/lifetime-spend"), *fake.asked("/internal/work-units/team-costs")):
        assert len(call.url.params.get_list("project_id") + call.url.params.get_list("work_unit_id")) <= 200
    assert len(fake.asked("/campaigns/lifetime-spend")) == 1 and len(fake.asked("/internal/work-units/team-costs")) == 1  # 153 ids fit one batch


@pytest.mark.asyncio
async def test_a_workstream_whose_main_project_the_caller_cannot_open_still_answers(downstream):
    main_id, one = uuid.uuid4(), uuid.uuid4()
    child = make_project(one, contract=CONTRACT, price=None) | {"parent": {"id": str(main_id), "code": "PRJ-9", "name": "Whole site"}}
    downstream(projects=[child])  # the main project is not readable by this caller: 404
    res = await get(f"/screens/projects/{one}/money")
    assert res.status_code == 200 and res.json()["income_source"] == "main_project"
