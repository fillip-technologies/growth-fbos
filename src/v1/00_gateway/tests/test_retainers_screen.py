"""GET /screens/retainers (retainer plan B6): every ongoing contract with its fee, delivery and profit."""
import uuid

import httpx
import pytest

from dependencies import get_http_client
from main import app
import permissions
from services.ceo_sources import SourceResult
from services.retainers_screen import build_screen

BASE = "/api/bff/v1"
ORG = uuid.uuid4()
CONTRACT, OTHER_CONTRACT = str(uuid.uuid4()), str(uuid.uuid4())
PROJECT, OTHER_PROJECT = str(uuid.uuid4()), str(uuid.uuid4())
TOKEN = {"Authorization": "Bearer t"}


def _money(amount: float) -> dict:
    return {"amount": f"{amount:.2f}", "currency": "INR"}


def _row(contract_id: str, fee: float, billed: float, movement: str = "none") -> dict:
    return {
        "contract_id": contract_id, "contract_no": "C-1", "client": {"id": str(uuid.uuid4()), "name": "Acme"},
        "status": "active", "start_date": "2026-10-01", "end_date": None, "currency": "INR",
        "monthly_fee": fee, "monthly_fee_before": fee, "movement": movement, "fees": [],
        "month": {"month": "2027-01", "fees_billed": billed, "spend_rebilled": 0, "drafted": 0, "invoiced": billed * 1.18,
                  "paid": 0, "balance_due": billed * 1.18, "invoice_ids": []},
    }


RETAINERS = {
    "month": "2027-01", "currency": "INR", "mixed_currencies": False,
    "summary": {"mrr": _money(70000), "mrr_previous": _money(40000), "active": 2,
                "new": {"count": 1, "mrr": _money(30000)}, "lost": {"count": 0, "mrr": _money(0)},
                "more": {"count": 0, "mrr": _money(0)}, "less": {"count": 0, "mrr": _money(0)}},
    "data": [_row(CONTRACT, 40000, 40000), _row(OTHER_CONTRACT, 30000, 0, "new")],
}
TASKS = {"total": 12, "done": 9, "cancelled": 0, "open": 3, "missed": 0, "carried_over": 1}
DELIVERY = SourceResult("ok", [  # type: ignore[arg-type]
    {"work_unit_id": PROJECT, "code": "P-1", "name": "Acme SMM", "status": "active", "contract_id": CONTRACT,
     "period": {"label": "January 2027", "tasks": TASKS, "rules": [{"title": "Post", "done": 9, "made": 10, "expected": 12}]}},
    {"work_unit_id": OTHER_PROJECT, "code": "P-2", "name": "Beta SEO", "status": "active", "contract_id": OTHER_CONTRACT,
     "period": None},
])
COSTS = {
    "cost_entries": SourceResult("ok", {"data": [{"work_unit_id": PROJECT, "amount": 10000, "currency": "INR"}]}),
    "expenses": SourceResult("ok", {"data": [
        {"work_unit_id": PROJECT, "amount": "2000.00", "currency": "INR"},
        {"work_unit_id": None, "amount": "999.00", "currency": "INR"},  # not a project's
    ]}),
    "ad_spend": SourceResult("ok", {"months": [{"project_id": OTHER_PROJECT, "currency": "INR", "spend_paid_by_agency": 5000}]}),
}


def test_rows_join_delivery_and_profit():
    screen = build_screen(RETAINERS, DELIVERY, COSTS, with_profit=True)
    first, second = screen.rows
    assert screen.summary.mrr == 70000 and screen.summary.new.count == 1
    assert first.projects[0].tasks["done"] == 9 and first.projects[0].rules[0]["expected"] == 12
    assert (first.costs, first.profit, first.margin_pct) == (12000, 28000, 70)
    assert (second.costs, second.profit, second.margin_pct) == (5000, -5000, None)  # nothing billed yet
    assert second.projects[0].tasks is None
    assert screen.sources.model_dump() == {"delivery": "ok", "profit": "ok"}


def test_profit_only_with_every_part_and_the_permission():
    hidden = build_screen(RETAINERS, DELIVERY, None, with_profit=False)
    assert hidden.sources.profit == "no_access" and hidden.rows[0].profit is None
    partial = build_screen(RETAINERS, DELIVERY, {**COSTS, "expenses": SourceResult("no_access")}, with_profit=True)
    assert partial.sources.profit == "no_access" and partial.rows[0].profit is None
    no_delivery = build_screen(RETAINERS, SourceResult("unavailable"), None, with_profit=True)
    assert no_delivery.sources.model_dump() == {"delivery": "unavailable", "profit": "unavailable"}
    assert no_delivery.rows[0].projects == [] and no_delivery.rows[0].billing.fees_billed == 40000


class Downstream:
    def __init__(self, codes, retainers_status=200) -> None:
        self.codes = codes
        self.retainers_status = retainers_status
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        if path.endswith("/internal/authz/actor"):
            return httpx.Response(200, json={"user_id": str(uuid.uuid4()), "organization_id": str(ORG), "user_type": "employee",
                                             "name": "Asha", "is_superuser": False, "permissions": list(self.codes)})
        if path.endswith("/revenue/v1/retainers"):
            if self.retainers_status != 200:
                return httpx.Response(self.retainers_status, json={"detail": {"code": "PERMISSION_DENIED", "message": "no"}})
            return httpx.Response(200, json=RETAINERS)
        if path.endswith("/work-units/months"):
            return httpx.Response(200, json=DELIVERY.data)
        if path.endswith("/internal/cost-entries"):
            return httpx.Response(200, json=COSTS["cost_entries"].data)
        if path.endswith("/finance/v1/expenses"):
            return httpx.Response(200, json={**COSTS["expenses"].data, "page": {"has_more": False}})
        if path.endswith("/campaigns/monthly-spend"):
            return httpx.Response(200, json=COSTS["ad_spend"].data)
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


async def get(path: str) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(f"{BASE}{path}", headers=TOKEN)


@pytest.mark.asyncio
async def test_the_screen(downstream):
    fake = downstream(codes=(permissions.RETAINERS_READ, permissions.PROJECT_PROFIT_READ))
    res = await get("/screens/retainers?month=2027-01")
    assert res.status_code == 200, res.json()
    assert res.json()["rows"][0]["profit"] == 28000
    [months] = fake.asked("/work-units/months")
    assert months.url.params.get_list("contract_id") == [CONTRACT, OTHER_CONTRACT]
    assert months.headers["Authorization"] == "Bearer t"

    fake = downstream(codes=(permissions.RETAINERS_READ,))
    res = await get("/screens/retainers?month=2027-01")
    assert res.json()["sources"]["profit"] == "no_access" and res.json()["rows"][0]["profit"] is None
    assert not fake.asked("/internal/cost-entries")  # costs aren't read without the permission


@pytest.mark.asyncio
async def test_permission_and_revenue_refusal(downstream):
    downstream(codes=())
    assert (await get("/screens/retainers")).status_code == 403
    downstream(codes=(permissions.RETAINERS_READ,), retainers_status=403)
    refused = await get("/screens/retainers")
    assert refused.status_code == 403 and refused.json()["detail"]["code"] == "PERMISSION_DENIED"
    downstream(codes=(permissions.RETAINERS_READ,))
    assert (await get("/screens/retainers?month=2027-13")).status_code == 422
