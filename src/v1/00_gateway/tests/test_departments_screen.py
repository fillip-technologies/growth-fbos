"""GET /screens/departments: consolidated top-level department rows across active companies."""

import uuid

import httpx
import pytest

from dependencies import get_http_client
from main import app
import permissions
from tests.test_ceo_route import BASE, HOME_ORG, SISTER_ORG, TOKEN, actor_body, api_routes

ENG = uuid.UUID("11111111-1111-1111-1111-111111111111")
SUB_TEAM = uuid.UUID("22222222-2222-2222-2222-222222222222")
SALES = uuid.UUID("33333333-3333-3333-3333-333333333333")
FY_ID = uuid.UUID("44444444-4444-4444-4444-444444444444")
Q3_ID = uuid.UUID("55555555-5555-5555-5555-555555555555")


class DepartmentsDownstream:
    def __init__(
        self,
        actor: dict | None,
        *,
        delivery_status: int = 200,
        people_status: int = 200,
        people_timeout: bool = False,
        kpi_status: int = 200,
        budget_status: int = 200,
    ) -> None:
        self.actor = actor
        self.delivery_status = delivery_status
        self.people_status = people_status
        self.people_timeout = people_timeout
        self.kpi_status = kpi_status
        self.budget_status = budget_status
        self.calls: list[httpx.Request] = []
        self.eng_budget_currency = "INR"
        self.extra_eng_budgets: list[dict] = []
        self.delivery_truncated = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        org = request.headers.get("X-Organization-Id")

        if path.endswith("/internal/authz/actor"):
            return httpx.Response(200, json=self.actor)
        if path.endswith("/auth/me"):
            return httpx.Response(200, json={"organization": {"id": str(HOME_ORG), "code": "FIL", "name": "Fillip"}})
        if path.endswith("/api/identity/v1/organizations"):
            return httpx.Response(200, json={"data": [
                {"id": str(HOME_ORG), "name": "Fillip", "status": "active"},
                {"id": str(SISTER_ORG), "name": "Associate", "status": "active"},
            ], "page": {"has_more": False}})
        if path.endswith("/api/identity/v1/org-units"):
            if org == str(SISTER_ORG):
                return httpx.Response(200, json={"data": [
                    {"id": str(SALES), "name": "Sales", "unit_type": "department", "parent_id": None, "status": "active"},
                ], "page": {"has_more": False}})
            return httpx.Response(200, json={"data": [
                {"id": str(ENG), "name": "Engineering", "unit_type": "department", "parent_id": None, "status": "active"},
                {"id": str(SUB_TEAM), "name": "Backend", "unit_type": "team", "parent_id": str(ENG), "status": "active"},
            ], "page": {"has_more": False}})
        if path.endswith("/summaries/delivery"):
            if self.delivery_status != 200:
                return httpx.Response(self.delivery_status, json={"detail": {"code": "DENIED"}})
            if org == str(SISTER_ORG):
                return httpx.Response(200, json={
                    "currency": "INR", "mixed_currencies": False,
                    "period": {"from_date": "2026-11-01", "to_date": "2026-11-30"},
                    "previous_period": {"from_date": "2026-10-02", "to_date": "2026-10-31"},
                    "projects": {"running": 1, "at_risk": 0, "late": 0},
                    "costs": 0, "costs_previous": 0, "costs_by_category": [], "partners": [],
                    "departments": [
                        {"unit_id": str(SALES), "name": "Sales", "open": 4, "overdue": 3, "finished": 2, "met_pct": 50.0, "open_over_limit": 2},
                    ],
                })
            return httpx.Response(200, json={
                "currency": "INR", "mixed_currencies": False,
                "period": {"from_date": "2026-11-01", "to_date": "2026-11-30"},
                "previous_period": {"from_date": "2026-10-02", "to_date": "2026-10-31"},
                "projects": {"running": 1, "at_risk": 0, "late": 0},
                "costs": 0, "costs_previous": 0, "costs_by_category": [], "partners": [],
                "departments_truncated": self.delivery_truncated,
                "departments": [
                    {"unit_id": str(ENG), "name": "Engineering", "open": 6, "overdue": 1, "finished": 5, "met_pct": 90.0, "open_over_limit": 0},
                ],
            })
        if path.endswith("/workers/summary"):
            if self.people_timeout:
                raise httpx.ReadTimeout("timeout")
            if self.people_status != 200:
                return httpx.Response(self.people_status, json={"detail": {"code": "ERR"}})
            if org == str(SISTER_ORG):
                return httpx.Response(200, json={"by_unit": [{"unit_id": str(SALES), "count": 5}]})
            return httpx.Response(200, json={"by_unit": [{"unit_id": str(ENG), "count": 2}, {"unit_id": str(SUB_TEAM), "count": 8}]})
        if path.endswith("/fiscal-years"):
            return httpx.Response(200, json={"data": [
                {"id": str(FY_ID), "code": "FY26", "start_date": "2026-04-01", "end_date": "2027-03-31"},
            ], "page": {"has_more": False}})
        if path.endswith("/planning-periods"):
            return httpx.Response(200, json={"data": [
                {"id": str(Q3_ID), "name": "Q3", "period_type": "quarter", "start_date": "2026-10-01", "end_date": "2026-12-31"},
            ], "page": {"has_more": False}})
        if path.endswith("/kpi-results"):
            if self.kpi_status != 200:
                return httpx.Response(self.kpi_status, json={"detail": {"code": "DENIED"}})
            unit_id = request.url.params.get("unit_id")
            if unit_id == str(SALES):
                return httpx.Response(200, json={"data": [
                    {"achievement_pct": 60.0, "status": "red", "scope": {"unit_id": str(SALES), "user_id": None}},
                ], "page": {"has_more": False}})
            return httpx.Response(200, json={"data": [
                {"achievement_pct": 95.0, "status": "green", "scope": {"unit_id": str(ENG), "user_id": None}},
                {"achievement_pct": 85.0, "status": "amber", "scope": {"unit_id": str(ENG), "user_id": None}},
                # One person's target filed under the unit: theirs, not the department's.
                {"achievement_pct": 10.0, "status": "red", "scope": {"unit_id": str(ENG), "user_id": str(uuid.uuid4())}},
            ], "page": {"has_more": False}})
        if path.endswith("/budgets/summary"):
            if self.budget_status != 200:
                return httpx.Response(self.budget_status, json={"detail": {"code": "DENIED"}})
            if org == str(SISTER_ORG):
                return httpx.Response(200, json={"budgets": [
                    {"scope_unit_id": str(SALES), "currency": "INR", "approved": 100.0, "actual": 80.0},
                ]})
            return httpx.Response(200, json={"budgets": [
                {"scope_unit_id": str(SUB_TEAM), "currency": self.eng_budget_currency, "approved": 200.0, "actual": 100.0},
                *self.extra_eng_budgets,
            ]})
        return httpx.Response(404)

    def asked(self, suffix: str) -> list[httpx.Request]:
        return [c for c in self.calls if c.url.path.endswith(suffix)]


@pytest.fixture
def fake_downstream():
    def use(actor: dict | None, **kwargs) -> DepartmentsDownstream:
        fake = DepartmentsDownstream(actor, **kwargs)
        client = httpx.AsyncClient(transport=httpx.MockTransport(fake))
        app.dependency_overrides[get_http_client] = lambda: client
        return fake

    yield use
    app.dependency_overrides.clear()


async def get(path: str) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(f"{BASE}{path}", headers=TOKEN)


def test_departments_screen_route_is_guarded():
    routes = [r for r in api_routes(app.routes) if r.path.endswith("/screens/departments")]
    assert routes
    for route in routes:
        names, pending = [], list(route.dependant.dependencies)
        while pending:
            dep = pending.pop()
            names.append(getattr(dep.call, "__name__", ""))
            pending.extend(dep.dependencies)
        assert "require_insight_ceo_dashboard_read" in names


@pytest.mark.asyncio
async def test_without_permission_is_403(fake_downstream):
    fake_downstream(actor_body(codes=()))
    res = await get("/screens/departments")
    assert res.status_code == 403


@pytest.mark.asyncio
async def test_all_sources_ok_joins_departments_worst_first(fake_downstream):
    fake_downstream(actor_body(user_type="client_admin", superuser=True))
    res = await get("/screens/departments?from=2026-11-01&to=2026-11-30")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["sources"] == {
        "delivery": {"available": True, "reason": None},
        "management": {"available": True, "reason": None},
        "people": {"available": True, "reason": None},
        "budget": {"available": True, "reason": None},
    }
    # Sales (3 overdue, 50% time-limit met) appears before Engineering (1 overdue, 90% met).
    assert [d["name"] for d in body["departments"]] == ["Sales", "Engineering"]
    sales, eng = body["departments"]
    assert sales == {
        "organization_id": str(SISTER_ORG),
        "unit_id": str(SALES),
        "name": "Sales",
        "headcount": 5,
        "open_tasks": 4,
        "overdue": 3,
        "finished": 2,
        "time_limit_met_pct": 50.0,
        "kpi_average_pct": 60.0,
        "kpis_red": 1,
        "budget_spent_pct": 80.0,
    }
    assert eng == {
        "organization_id": str(HOME_ORG),
        "unit_id": str(ENG),
        "name": "Engineering",
        "headcount": 10,  # 2 on Engineering + 8 on Backend rolled up
        "open_tasks": 6,
        "overdue": 1,
        "finished": 5,
        "time_limit_met_pct": 90.0,
        "kpi_average_pct": 90.0,
        "kpis_red": 0,
        "budget_spent_pct": 50.0,  # Backend budget rolled up to Engineering
    }


@pytest.mark.asyncio
async def test_one_source_403_leaves_its_columns_null_only(fake_downstream):
    fake_downstream(
        actor_body(user_type="client_admin", codes=(permissions.CEO_DASHBOARD_READ, permissions.CEO_DASHBOARD_FINANCIALS)),
        kpi_status=403,
    )
    res = await get("/screens/departments?from=2026-11-01&to=2026-11-30")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["sources"]["management"] == {"available": False, "reason": "no_access"}
    assert body["sources"]["delivery"]["available"] is True
    assert body["sources"]["people"]["available"] is True
    for dept in body["departments"]:
        assert dept["kpi_average_pct"] is None and dept["kpis_red"] is None
        assert dept["open_tasks"] is not None and dept["headcount"] is not None


@pytest.mark.asyncio
async def test_one_source_timeout_leaves_its_columns_null_only(fake_downstream):
    fake_downstream(actor_body(user_type="client_admin", superuser=True), people_timeout=True)
    res = await get("/screens/departments?from=2026-11-01&to=2026-11-30")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["sources"]["people"] == {"available": False, "reason": "unavailable"}
    assert body["sources"]["delivery"]["available"] is True
    for dept in body["departments"]:
        assert dept["headcount"] is None
        assert dept["open_tasks"] is not None


@pytest.mark.asyncio
async def test_financials_off_hides_budget_without_asking_budget_service(fake_downstream):
    fake = fake_downstream(actor_body(codes=(permissions.CEO_DASHBOARD_READ,)))
    res = await get("/screens/departments?from=2026-11-01&to=2026-11-30")
    assert res.status_code == 200, res.text
    body = res.json()
    assert not fake.asked("/budgets/summary")
    assert body["sources"]["budget"] == {"available": False, "reason": "no_access"}
    assert all(d["budget_spent_pct"] is None for d in body["departments"])


@pytest.mark.asyncio
async def test_asks_delivery_for_departments_and_budgets_of_the_periods_year(fake_downstream):
    fake = fake_downstream(actor_body(user_type="client_admin", superuser=True))
    res = await get("/screens/departments?from=2026-11-01&to=2026-11-30")
    assert res.status_code == 200, res.text
    assert all(c.url.params.get("departments") == "true" for c in fake.asked("/summaries/delivery"))
    assert all(c.url.params.get("fiscal_year_id") == str(FY_ID) for c in fake.asked("/budgets/summary"))
    assert res.json()["time_limits_truncated"] is False


@pytest.mark.asyncio
async def test_budget_share_left_out_across_currencies_and_truncation_passed_on(fake_downstream):
    fake = fake_downstream(actor_body(user_type="client_admin", superuser=True))
    fake.extra_eng_budgets = [{"scope_unit_id": str(ENG), "currency": "USD", "approved": 10.0, "actual": 5.0}]
    fake.delivery_truncated = True
    body = (await get("/screens/departments?from=2026-11-01&to=2026-11-30")).json()
    eng = next(d for d in body["departments"] if d["name"] == "Engineering")
    assert eng["budget_spent_pct"] is None
    assert body["time_limits_truncated"] is True
