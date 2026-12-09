"""C7: Project budgets in Management + mirroring Delivery cost entries as BudgetActual rows."""
from datetime import date
import uuid

import pytest

from services.delivery_cost_pull import _project_lines, open_window, pull
from services.source_clients import DeliveryCostEntry
from tests.conftest import BASE, TEST_ORG_ID
from tests.helpers import fiscal_year, ok
from tests.test_budgets_and_scenarios import _approve, _line

pytestmark = pytest.mark.asyncio

MARCH = (date(2030, 3, 1), date(2030, 3, 31))


class FakeDeliveryCosts:
    def __init__(self, entries):
        self.entries = entries

    async def cost_entries(self, organization_id, from_date, to_date):
        return self.entries


def cost(
    project_id: uuid.UUID,
    day: str,
    amount: float,
    *,
    category: str = "travel",
    currency: str = "INR",
    source_type: str = "manual",
) -> DeliveryCostEntry:
    return DeliveryCostEntry(
        id=uuid.uuid4(),
        project_id=project_id,
        category=category,
        occurred_on=date.fromisoformat(day),
        amount=amount,
        currency=currency,
        source_type=source_type,
        source_event_id=None,
    )


async def _project_budget(
    client, control, year_id: str, project_id: uuid.UUID, *, code: str = "PRJ-30", categories=("travel", 1000)
) -> dict:
    budget = await ok(
        await client.post(
            f"{BASE}/budgets",
            json={
                "fiscal_year_id": year_id,
                "code": code,
                "name": f"Project {code}",
                "currency": "INR",
                "scope": {"project_id": str(project_id)},
            },
        ),
        201,
    )
    assert budget["scope"]["project_id"] == str(project_id)
    assert budget["scope"]["work_unit_id"] == str(project_id)
    for cat, amt in [categories]:
        budget = await ok(
            await client.post(f"{BASE}/budgets/{budget['id']}/lines", json={"category": cat, "planned_amount": amt}),
            201,
        )
    return await _approve(client, control, budget)


async def test_project_budget_filter_and_summary(async_client, control):
    year = (await fiscal_year(async_client))["year"]
    project_id = uuid.uuid4()
    other_project_id = uuid.uuid4()
    budget = await _project_budget(async_client, control, year["id"], project_id, code="PRJ-A")
    await _project_budget(async_client, control, year["id"], other_project_id, code="PRJ-B")

    filtered = await ok(await async_client.get(f"{BASE}/budgets", params={"project_id": str(project_id)}))
    assert [row["id"] for row in filtered["data"]] == [budget["id"]]

    by_alias = await ok(await async_client.get(f"{BASE}/budgets", params={"work_unit_id": str(project_id)}))
    assert [row["id"] for row in by_alias["data"]] == [budget["id"]]

    mismatch = await async_client.get(
        f"{BASE}/budgets", params={"project_id": str(project_id), "work_unit_id": str(other_project_id)}
    )
    assert mismatch.status_code == 422

    summary = await ok(await async_client.get(f"{BASE}/budgets/summary", params={"fiscal_year_id": year["id"]}))
    by_code = {row["code"]: row for row in summary["budgets"]}
    assert by_code["PRJ-A"]["project_id"] == str(project_id)
    assert by_code["PRJ-A"]["work_unit_id"] == str(project_id)


async def test_delivery_cost_entries_mirror_into_project_budget_lines_once(async_client, control, db_session):
    year = (await fiscal_year(async_client))["year"]
    project_exact = uuid.uuid4()
    project_migrated = uuid.uuid4()
    b_exact = await _project_budget(async_client, control, year["id"], project_exact, code="PRJ-EXACT", categories=("travel", 1000))
    b_migrated = await _project_budget(
        async_client, control, year["id"], project_migrated, code="PRJ-MIG", categories=("project_cost", 5000)
    )

    feed = FakeDeliveryCosts([
        cost(project_exact, "2030-03-01", 400, category="travel", source_type="manual"),
        # Migrated legacy WorkBudget has single "project_cost" line -> fallback catches "subcontract".
        cost(project_migrated, "2030-03-05", 1500, category="subcontract", source_type="expense"),
        # Unmatched project / currency / date -> counted in unplaced.
        cost(uuid.uuid4(), "2030-03-02", 99),
        cost(project_exact, "2030-03-02", 50, currency="USD"),
        cost(project_exact, "2031-02-01", 25),
    ])

    result = await pull(db_session, feed, TEST_ORG_ID, *MARCH)
    assert (result.mirrored, result.already_mirrored, result.unplaced) == (2, 0, 3)

    again = await pull(db_session, feed, TEST_ORG_ID, *MARCH)
    assert (again.mirrored, again.already_mirrored) == (0, 2)

    exact_actuals = (await ok(await async_client.get(f"{BASE}/budget-lines/{_line(b_exact, 'travel')['id']}/actuals")))["data"]
    assert [(a["amount"], a["source_type"]) for a in exact_actuals] == [(400.0, "delivery.manual")]

    mig_actuals = (await ok(await async_client.get(f"{BASE}/budget-lines/{_line(b_migrated, 'project_cost')['id']}/actuals")))["data"]
    assert [(a["amount"], a["source_type"]) for a in mig_actuals] == [(1500.0, "delivery.expense")]


async def test_unreachable_delivery_pulls_nothing_and_window_tracks_open_year(async_client, control, db_session):
    assert await pull(db_session, FakeDeliveryCosts(None), TEST_ORG_ID, *MARCH) is None
    year = (await fiscal_year(async_client))["year"]
    await _project_budget(async_client, control, year["id"], uuid.uuid4(), code="PRJ-WIN")
    lines = await _project_lines(db_session, TEST_ORG_ID)
    assert open_window(lines, date(2030, 6, 15)) == (date(2030, 1, 1), date(2030, 6, 15))
