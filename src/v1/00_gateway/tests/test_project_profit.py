"""GET /screens/projects/{id}/profit (retainer plan B5): a project's money month by month."""
from datetime import date
import uuid

import httpx
import pytest

from dependencies import get_http_client
from main import app
import permissions
from services.ceo_sources import SourceResult
from services.project_profit import build_profit, month_list

BASE = "/api/bff/v1"
ORG = uuid.uuid4()
PROJECT, OTHER_PROJECT, CONTRACT = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
TOKEN = {"Authorization": "Bearer t"}
MONTHS = ["2027-01", "2027-02"]


def actor(codes=(permissions.PROJECT_PROFIT_READ,)) -> dict:
    return {"user_id": str(uuid.uuid4()), "organization_id": str(ORG), "user_type": "employee",
            "name": "Asha", "is_superuser": False, "permissions": list(codes)}


def project(contract=True) -> dict:
    return {"id": str(PROJECT), "name": "Acme SMM", "ongoing": True,
            "contract": {"id": str(CONTRACT)} if contract else None, "client": {"id": str(uuid.uuid4())}}


def fees(project_ids=(PROJECT,)) -> SourceResult:
    return SourceResult("ok", {
        "currency": "INR", "project_ids": None if project_ids is None else [str(p) for p in project_ids],
        "months": [
            {"month": "2027-01", "fees_billed": 40000, "spend_rebilled": 10000, "drafted": 0,
             "paid": 59000, "balance_due": 0},
            {"month": "2027-02", "fees_billed": 0, "spend_rebilled": 0, "drafted": 40000, "paid": 0, "balance_due": 0},
        ],
    })


SPEND = SourceResult("ok", {"months": [
    {"month": "2027-01", "project_id": str(PROJECT), "currency": "INR", "spend_paid_by_agency": 10000},
    {"month": "2027-01", "project_id": str(PROJECT), "currency": "USD", "spend_paid_by_agency": 50},
    {"month": "2027-01", "project_id": str(OTHER_PROJECT), "currency": "INR", "spend_paid_by_agency": 999},
]})
COSTS = SourceResult("ok", {"data": [{"occurred_on": "2027-01-20", "amount": 15000, "currency": "INR"}]})
EXPENSES = SourceResult("ok", {"data": [{"expense_date": "2027-02-03", "amount": "2500.00", "currency": "INR"}]})


def test_months_default_to_the_last_six_and_are_checked():
    assert month_list(None, None, date(2027, 2, 14)) == ["2026-09", "2026-10", "2026-11", "2026-12", "2027-01", "2027-02"]
    assert month_list("2026-12", "2027-01", date(2027, 2, 14)) == ["2026-12", "2027-01"]
    for bad in (("2027-02", "2027-01"), ("2025-01", "2027-02"), ("2027-13", "2027-12")):
        with pytest.raises(Exception) as caught:
            month_list(*bad, date(2027, 2, 14))
        assert caught.value.status_code == 422


def test_profit_is_revenue_less_every_cost():
    screen = build_profit(project(), MONTHS, fees(), SPEND, COSTS, EXPENSES)
    january, february = screen.months
    assert (january.revenue, january.costs, january.profit, january.margin_pct) == (50000, 25000, 25000, 50)
    assert (january.ad_spend_paid_by_us, january.cost_entries) == (10000, 15000)  # USD and the other project left out
    assert (february.revenue, february.drafted, february.expenses, february.profit, february.margin_pct) == (0, 40000, 2500, -2500, None)
    assert screen.totals.profit == 22500 and screen.totals.revenue == 50000
    assert screen.other_currencies == ["USD"]
    assert screen.fee_share == 1 and screen.projects_on_contract == 1
    assert screen.sources.model_dump() == {"fees": "ok", "ad_spend": "ok", "cost_entries": "ok", "expenses": "ok"}


def test_a_contract_with_several_projects_shares_its_fees():
    screen = build_profit(project(), MONTHS, fees((PROJECT, OTHER_PROJECT)), SPEND, COSTS, EXPENSES)
    assert screen.fee_share == 0.5 and screen.months[0].fees_billed == 20000 and screen.months[0].spend_rebilled == 5000


def test_a_part_not_read_leaves_profit_unknown():
    screen = build_profit(project(), MONTHS, fees(), SPEND, COSTS, SourceResult("no_access"))
    assert screen.sources.expenses == "no_access"
    assert screen.months[0].expenses is None and screen.months[0].costs is None and screen.months[0].profit is None
    assert screen.months[0].revenue == 50000  # what was read still shows

    unknown_projects = build_profit(project(), MONTHS, fees(None), SPEND, COSTS, EXPENSES)
    assert unknown_projects.sources.fees == "unavailable" and unknown_projects.totals.profit is None


def test_a_project_without_a_contract_has_costs_only():
    screen = build_profit(project(contract=False), MONTHS, None, SPEND, COSTS, EXPENSES)
    assert screen.sources.fees == "not_applicable"
    assert screen.totals.revenue == 0 and screen.totals.profit == -27500


# ------------------------------------------------------------------ the route


class Downstream:
    def __init__(self, codes=(permissions.PROJECT_PROFIT_READ,), project_status=200) -> None:
        self.codes = codes
        self.project_status = project_status
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        if path.endswith("/internal/authz/actor"):
            return httpx.Response(200, json=actor(self.codes))
        if path.endswith(f"/work-units/{PROJECT}"):
            if self.project_status != 200:
                return httpx.Response(self.project_status, json={"detail": {"code": "WORK_UNIT_NOT_FOUND", "message": "nope"}})
            return httpx.Response(200, json=project())
        if path.endswith(f"/contracts/{CONTRACT}/monthly-billing"):
            return httpx.Response(200, json=fees().data)
        if path.endswith("/campaigns/monthly-spend"):
            return httpx.Response(200, json=SPEND.data)
        if path.endswith("/internal/cost-entries"):
            return httpx.Response(200, json=COSTS.data)
        if path.endswith("/finance/v1/expenses"):
            page = int(request.url.params["page"])
            rows = EXPENSES.data["data"] if page == 1 else [{"expense_date": "2027-01-09", "amount": "500.00", "currency": "INR"}]
            return httpx.Response(200, json={"data": rows, "page": {"has_more": page == 1}})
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
async def test_the_screen_reads_every_part_with_the_callers_access(downstream):
    fake = downstream()
    res = await get(f"/screens/projects/{PROJECT}/profit?from=2027-01&to=2027-02")
    assert res.status_code == 200, res.json()
    body = res.json()
    assert body["totals"]["expenses"] == 3000 and body["totals"]["profit"] == 22000
    assert len(fake.asked("/finance/v1/expenses")) == 2  # every page
    [expenses] = fake.asked("/finance/v1/expenses")[:1]
    assert expenses.headers["Authorization"] == "Bearer t" and expenses.url.params["approval_status"] == "approved"
    [costs] = fake.asked("/internal/cost-entries")
    assert "Authorization" not in costs.headers and costs.url.params["to"] == "2027-02-28"
    assert costs.url.params["organization_id"] == str(ORG)


@pytest.mark.asyncio
async def test_needs_the_permission_and_relays_a_hidden_project(downstream):
    downstream(codes=())
    denied = await get(f"/screens/projects/{PROJECT}/profit")
    assert denied.status_code == 403 and denied.json()["detail"]["meta"]["required_permission"] == "insight.project_profit.read"

    fake = downstream(project_status=404)
    missing = await get(f"/screens/projects/{PROJECT}/profit")
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "WORK_UNIT_NOT_FOUND"
    assert not fake.asked("/internal/cost-entries")  # nothing else read for a project the caller can't see
