"""U1 gaps in Management: combined /plan tree read, corrective-actions filters, org-wide /capacity, /budgets/{id}/actuals."""
import uuid

import pytest

import permissions
from tests.conftest import BASE, TEST_USER_ID
from tests.helpers import approved_target, fiscal_year, kpi, measure, ok, rebuild, resource
from tests.test_budgets_and_scenarios import _approve, _line

pytestmark = pytest.mark.asyncio


async def test_plan_endpoint_combines_goals_kpis_initiatives_and_respects_permissions(
    async_client, client_as, control
):
    setup = await fiscal_year(async_client)
    q1 = setup["periods"]["FY30 Q1"]
    jan = setup["periods"]["FY30 Jan 2030"]
    apr = setup["periods"]["FY30 Apr 2030"]

    await kpi(async_client, "ARR")
    await approved_target(async_client, control, "ARR", jan["id"], 100)
    await measure(async_client, "ARR", "2030-01-15", 90)

    parent = await ok(
        await async_client.post(
            f"{BASE}/goals",
            json={"code": "G-TOP", "name": "Grow Revenue", "owner_user_id": str(TEST_USER_ID), "period_id": q1["id"]},
        ),
        201,
    )
    await ok(
        await async_client.put(f"{BASE}/goals/{parent['id']}/kpis", json={"items": [{"kpi_code": "ARR", "weight": 1}]})
    )
    await ok(
        await async_client.post(
            f"{BASE}/goals/{parent['id']}/check-ins",
            json={"confidence": 0.4, "rag": "red", "narrative": "Behind early Q1 pace"},
        ),
        201,
    )

    other_owner = uuid.uuid4()
    child = await ok(
        await async_client.post(
            f"{BASE}/goals",
            json={
                "code": "G-CHILD",
                "name": "Enterprise Conversions",
                "owner_user_id": str(other_owner),
                "parent_goal_id": parent["id"],
                "period_id": jan["id"],
            },
        ),
        201,
    )
    other_period_goal = await ok(
        await async_client.post(
            f"{BASE}/goals",
            json={"code": "G-APR", "name": "Q2 Prep", "owner_user_id": str(TEST_USER_ID), "period_id": apr["id"]},
        ),
        201,
    )
    assert other_period_goal["code"] == "G-APR"

    init = await ok(
        await async_client.post(
            f"{BASE}/initiatives",
            json={
                "goal_id": parent["id"],
                "code": "INIT-1",
                "name": "Outbound Blitz",
                "owner_user_id": str(TEST_USER_ID),
                "start_date": "2030-01-01",
                "end_date": "2030-03-31",
            },
        ),
        201,
    )
    await ok(
        await async_client.post(
            f"{BASE}/initiatives/{init['id']}/milestones",
            json={"name": "Playbook live", "due_date": "2030-01-20", "progress_pct": 60},
        ),
        201,
    )

    plan = await ok(await async_client.get(f"{BASE}/plan", params={"period_id": jan["id"]}))
    assert plan["period"] == {"id": jan["id"], "name": "FY30 Jan 2030"}
    assert [g["code"] for g in plan["goals"]] == ["G-TOP"]

    top = plan["goals"][0]
    assert top["score_pct"] == 90.0 and top["computed_rag"] == "green" and top["disagreement"] is True
    assert top["kpis"][0]["kpi_code"] == "ARR"
    assert top["kpis"][0]["result"]["actual_value"] == 90.0
    assert [i["code"] for i in top["initiatives"]] == ["INIT-1"]
    assert top["initiatives"][0]["progress_pct"] == 60.0
    assert len(top["initiatives"][0]["milestones"]) == 1
    assert [c["code"] for c in top["children"]] == ["G-CHILD"]

    # Filtering to child's owner promotes matched child cleanly to top-level instead of hiding it.
    filtered = await ok(await async_client.get(f"{BASE}/plan", params={"owner_user_id": str(other_owner)}))
    assert [g["code"] for g in filtered["goals"]] == ["G-CHILD"]

    # Caller with goal.read only (without initiative.read or result.read) still gets goals with empty restricted parts.
    reader = client_as(uuid.uuid4(), permissions.GOAL_READ)
    limited = await ok(await reader.get(f"{BASE}/plan", params={"period_id": jan["id"]}))
    assert limited["goals"][0]["initiatives"] == []
    assert limited["goals"][0]["score_pct"] is None
    assert limited["goals"][0]["kpis"][0]["result"] is None


async def test_corrective_actions_filter_by_period_kpi_code_and_result(async_client, control):
    setup = await fiscal_year(async_client)
    jan = setup["periods"]["FY30 Jan 2030"]
    feb = setup["periods"]["FY30 Feb 2030"]
    await kpi(async_client, "REV")
    await kpi(async_client, "CSAT")
    await approved_target(async_client, control, "REV", jan["id"], 100)
    await approved_target(async_client, control, "REV", feb["id"], 100)
    await approved_target(async_client, control, "CSAT", jan["id"], 100)
    await measure(async_client, "REV", "2030-01-10", 50)
    await measure(async_client, "REV", "2030-02-10", 50)
    await measure(async_client, "CSAT", "2030-01-10", 50)

    a1 = await ok(
        await async_client.post(
            f"{BASE}/corrective-actions",
            json={"kpi_code": "REV", "period_id": jan["id"], "title": "Fix Jan REV", "owner_user_id": str(TEST_USER_ID), "due_date": "2030-02-01"},
        ),
        201,
    )
    await ok(
        await async_client.post(
            f"{BASE}/corrective-actions",
            json={"kpi_code": "REV", "period_id": feb["id"], "title": "Fix Feb REV", "owner_user_id": str(TEST_USER_ID), "due_date": "2030-03-01"},
        ),
        201,
    )
    await ok(
        await async_client.post(
            f"{BASE}/corrective-actions",
            json={"kpi_code": "CSAT", "period_id": jan["id"], "title": "Fix Jan CSAT", "owner_user_id": str(TEST_USER_ID), "due_date": "2030-02-01"},
        ),
        201,
    )

    by_period_kpi = await ok(
        await async_client.get(f"{BASE}/corrective-actions", params={"period_id": jan["id"], "kpi_code": "REV"})
    )
    assert [x["title"] for x in by_period_kpi["data"]] == ["Fix Jan REV"]

    by_result = await ok(
        await async_client.get(f"{BASE}/corrective-actions", params={"kpi_result_id": a1["kpi_result_id"]})
    )
    assert [x["id"] for x in by_result["data"]] == [a1["id"]]


async def test_org_wide_capacity_without_unit_id_and_budget_level_actuals(async_client, control):
    # Org-wide /capacity works without unit_id.
    unit_a, unit_b = uuid.uuid4(), uuid.uuid4()
    await resource(async_client, unit_id=str(unit_a))
    await resource(async_client, user_id=str(uuid.uuid4()), unit_id=str(unit_b))
    await rebuild(async_client, "2030-01-07", "2030-01-11")

    org_cap = await ok(await async_client.get(f"{BASE}/capacity", params={"from": "2030-01-07", "to": "2030-01-11"}))
    assert org_cap["unit"] is None and org_cap["capacity_minutes"] == 4800

    unit_cap = await ok(
        await async_client.get(f"{BASE}/capacity", params={"unit_id": str(unit_a), "from": "2030-01-07", "to": "2030-01-11"})
    )
    assert unit_cap["unit"]["id"] == str(unit_a) and unit_cap["capacity_minutes"] == 2400

    # Budget-level GET /budgets/{id}/actuals returns actuals across all lines with line/source filters.
    year = (await fiscal_year(async_client))["year"]
    budget = await ok(
        await async_client.post(
            f"{BASE}/budgets",
            json={"fiscal_year_id": year["id"], "code": "ORG-B1", "name": "Ops", "currency": "INR"},
        ),
        201,
    )
    budget = await ok(
        await async_client.post(f"{BASE}/budgets/{budget['id']}/lines", json={"category": "travel", "planned_amount": 5000}),
        201,
    )
    budget = await ok(
        await async_client.post(f"{BASE}/budgets/{budget['id']}/lines", json={"category": "software", "planned_amount": 3000}),
        201,
    )
    budget = await _approve(async_client, control, budget)
    travel_line = _line(budget, "travel")
    sw_line = _line(budget, "software")

    await ok(
        await async_client.post(
            f"{BASE}/budget-lines/{travel_line['id']}/actuals",
            json={"amount": 1200, "occurred_on": "2030-01-10", "source_type": "manual"},
        ),
        201,
    )
    await ok(
        await async_client.post(
            f"{BASE}/budget-lines/{sw_line['id']}/actuals",
            json={"amount": 800, "occurred_on": "2030-01-12", "source_type": "manual"},
        ),
        201,
    )

    all_actuals = await ok(await async_client.get(f"{BASE}/budgets/{budget['id']}/actuals"))
    assert len(all_actuals["data"]) == 2
    assert {float(a["amount"]) for a in all_actuals["data"]} == {1200.0, 800.0}

    line_filtered = await ok(
        await async_client.get(f"{BASE}/budgets/{budget['id']}/actuals", params={"line_id": travel_line["id"]})
    )
    assert [float(a["amount"]) for a in line_filtered["data"]] == [1200.0]
