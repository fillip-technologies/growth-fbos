"""
Budgets: approval through control, allocation from approved amounts, actuals from the books for
lines that name ledger accounts (old recorded rows for the rest), and budget vs actual vs committed vs
last year. Scenarios: a baseline from
approved targets with one assumption applied.
"""
from datetime import date
import uuid

import pytest

from tests.conftest import BASE, TEST_ORG_ID, TEST_USER_ID
from tests.helpers import approved_target, fiscal_year, kpi, measure, ok, recorded_actual, resource

pytestmark = pytest.mark.asyncio


async def _budget(client, year_id: str, code: str = "OPS-30", lines=(("salaries", 1000), ("travel", 200))) -> dict:
    budget = await ok(await client.post(f"{BASE}/budgets", json={
        "fiscal_year_id": year_id, "code": code, "name": "Operations", "currency": "INR",
    }), 201)
    for category, amount in lines:
        budget = await ok(await client.post(f"{BASE}/budgets/{budget['id']}/lines", json={
            "category": category, "planned_amount": amount,
        }), 201)
    return budget


async def _approve(client, control, budget: dict) -> dict:
    submitted = await ok(await client.post(f"{BASE}/budgets/{budget['id']}/submit"))
    assert submitted["status"] == "pending_approval"
    control.decide(uuid.UUID(submitted["approval_request_id"]), "approved")
    return await ok(await client.get(f"{BASE}/budgets/{budget['id']}"))


def _line(budget: dict, category: str) -> dict:
    return next(line for line in budget["lines"] if line["category"] == category)


async def _initiative(client, code: str = "I1") -> dict:
    goal = await ok(await client.post(f"{BASE}/goals", json={"code": f"G-{code}", "name": "G", "owner_user_id": str(TEST_USER_ID)}), 201)
    return await ok(await client.post(f"{BASE}/initiatives", json={
        "goal_id": goal["id"], "code": code, "name": code, "owner_user_id": str(TEST_USER_ID),
        "start_date": "2030-01-01", "end_date": "2030-12-31",
    }), 201)


async def test_approval_copies_planned_into_approved_and_locks_the_lines(async_client, control):
    year = (await fiscal_year(async_client))["year"]
    budget = await _budget(async_client, year["id"])
    assert budget["totals"] == {"planned": 1200.0, "approved": 0.0, "actual": 0.0}
    approved = await _approve(async_client, control, budget)
    assert approved["status"] == "approved" and approved["totals"]["approved"] == 1200.0
    assert control.raised[-1]["subject_type"] == "management.budget"

    locked = await async_client.patch(f"{BASE}/budget-lines/{_line(approved, 'travel')['id']}", json={"planned_amount": 1})
    assert locked.status_code == 409

    revision = await ok(await async_client.post(f"{BASE}/budgets/{budget['id']}/revisions"), 201)
    assert (revision["status"], revision["revision_no"]) == ("draft", 2)
    revised = await ok(await async_client.patch(f"{BASE}/budget-lines/{_line(revision, 'travel')['id']}", json={"planned_amount": 300}))
    assert _line(revised, "travel")["approved_amount"] == 200.0  # the last approval stands until this one is approved


async def test_an_empty_budget_cannot_be_submitted(async_client):
    year = (await fiscal_year(async_client))["year"]
    budget = await _budget(async_client, year["id"], lines=())
    assert (await async_client.post(f"{BASE}/budgets/{budget['id']}/submit")).status_code == 422


async def test_allocations_come_out_of_the_approved_amount(async_client, control):
    year = (await fiscal_year(async_client))["year"]
    initiative = await _initiative(async_client)
    budget = await _budget(async_client, year["id"])
    travel = _line(budget, "travel")["id"]
    early = await async_client.post(f"{BASE}/budget-lines/{travel}/allocations", json={"target": {"type": "initiative", "id": initiative["id"]}, "amount": 50})
    assert early.status_code == 409  # not approved yet
    await _approve(async_client, control, budget)
    await ok(await async_client.post(f"{BASE}/budget-lines/{travel}/allocations", json={"target": {"type": "initiative", "id": initiative["id"]}, "amount": 150}), 201)
    over = await async_client.post(f"{BASE}/budget-lines/{travel}/allocations", json={"target": {"type": "initiative", "id": initiative["id"]}, "amount": 60})
    assert over.status_code == 422 and over.json()["detail"]["code"] == "BUDGET_EXCEEDED"
    assert over.json()["detail"]["meta"]["available"] == 50.0


async def test_a_line_naming_accounts_reads_its_actual_from_the_books(async_client, control, books):
    year = (await fiscal_year(async_client))["year"]
    travel_account, other_account = uuid.uuid4(), uuid.uuid4()
    budget = await _approve(async_client, control, await _budget(async_client, year["id"]))
    books.add(travel_account, "2030-03", "80.50")
    books.add(travel_account, "2031-01", 999)  # the next fiscal year
    books.add(other_account, "2030-03", 5)

    # Approved, yet the accounts may be named: they say where the actual comes from, not what was planned.
    named = await ok(await async_client.patch(f"{BASE}/budget-lines/{_line(budget, 'travel')['id']}", json={
        "ledger_account_ids": [str(travel_account), str(travel_account)],
    }))
    travel = _line(named, "travel")
    assert (travel["actual_amount"], travel["actual_source"], travel["ledger_account_ids"]) == (80.5, "books", [str(travel_account)])
    assert _line(named, "salaries")["actual_source"] == "recorded"
    assert named["books_unavailable"] is False
    # A company-wide budget asks for every entry, for its fiscal year.
    assert books.calls[-1] == {"from": date(2030, 1, 1), "to": date(2030, 12, 31),
                               "work_unit_id": None, "org_unit_id": None, "vertical_id": None}

    plan_change = await async_client.patch(f"{BASE}/budget-lines/{travel['id']}", json={"planned_amount": 1})
    assert plan_change.status_code == 409
    assert (await async_client.post(f"{BASE}/budget-lines/{travel['id']}/actuals", json={"amount": 1, "occurred_on": "2030-01-01"})).status_code == 405

    books.down = True
    unreadable = await ok(await async_client.get(f"{BASE}/budgets/{budget['id']}"))
    assert unreadable["books_unavailable"] is True and _line(unreadable, "travel")["actual_amount"] == 0.0

    books.down = False
    cleared = await ok(await async_client.patch(f"{BASE}/budget-lines/{travel['id']}", json={"ledger_account_ids": []}))
    assert (_line(cleared, "travel")["actual_source"], _line(cleared, "travel")["ledger_account_ids"]) == ("recorded", [])


async def test_a_project_budget_reads_the_projects_entries_only(async_client, books):
    year = (await fiscal_year(async_client))["year"]
    project, account = uuid.uuid4(), uuid.uuid4()
    budget = await ok(await async_client.post(f"{BASE}/budgets", json={
        "fiscal_year_id": year["id"], "code": "P-30", "name": "Website", "currency": "INR", "scope": {"project_id": str(project)},
    }), 201)
    books.add(account, "2030-02", 300, work_unit_id=project)
    books.add(account, "2030-02", 700, work_unit_id=uuid.uuid4())

    budget = await ok(await async_client.post(f"{BASE}/budgets/{budget['id']}/lines", json={
        "category": "hosting", "planned_amount": 1000, "ledger_account_ids": [str(account)],
    }), 201)

    assert _line(budget, "hosting")["actual_amount"] == 300.0
    assert books.calls[-1]["work_unit_id"] == project


async def test_variance_shows_actual_committed_and_last_year(async_client, control, db_session, books):
    last = (await fiscal_year(async_client, code="FY29", start="2029-01-01", end="2029-12-31"))["year"]
    old = await _approve(async_client, control, await _budget(async_client, last["id"], code="OPS-29"))
    await recorded_actual(db_session, _line(old, "salaries")["id"], 900, "2029-06-01")

    year = (await fiscal_year(async_client))["year"]
    budget = await _approve(async_client, control, await _budget(async_client, year["id"]))
    salaries = _line(budget, "salaries")["id"]
    await recorded_actual(db_session, salaries, 400, "2030-01-05")
    # Travel reads the books, this year and last.
    travel_account = uuid.uuid4()
    books.add(travel_account, "2029-05", 150)
    books.add(travel_account, "2030-02", 120)
    await ok(await async_client.patch(f"{BASE}/budget-lines/{_line(budget, 'travel')['id']}", json={
        "ledger_account_ids": [str(travel_account)],
    }))

    initiative = await _initiative(async_client)
    await ok(await async_client.post(f"{BASE}/budget-lines/{salaries}/allocations", json={"target": {"type": "initiative", "id": initiative["id"]}, "amount": 500}), 201)
    person = await resource(async_client, internal_cost_rate=60)  # 60 an hour
    unpriced = await resource(async_client)
    for who in (person, unpriced):
        await ok(await async_client.post(f"{BASE}/allocations", json={
            "resource_id": who["id"], "subject": {"type": "initiative", "id": initiative["id"]}, "status": "confirmed",
            "start_date": "2030-01-07", "end_date": "2030-01-11", "minutes_per_day": 120,
        }), 201)

    report = await ok(await async_client.get(f"{BASE}/budgets/{budget['id']}/variance", params={"as_of": "2030-01-09"}))
    line = next(row for row in report["lines"] if row["category"] == "salaries")
    # Wednesday to Friday still to come: 3 days x 2 hours x 60.
    assert (line["approved"], line["actual"], line["committed"]) == (1000.0, 400.0, 360.0)
    assert line["available"] == 240.0 and line["variance_abs"] == -600.0 and line["variance_pct"] == -60.0
    assert line["last_year_actual"] == 900.0
    travel = next(row for row in report["lines"] if row["category"] == "travel")
    assert (travel["actual"], travel["last_year_actual"]) == (120.0, 150.0)
    assert report["unpriced_bookings"] == 1
    assert report["totals"]["committed"] == 360.0
    assert (report["totals"]["actual"], report["totals"]["last_year_actual"]) == (520.0, 1050.0)


async def test_scenarios_start_from_approved_company_targets(async_client, control):
    periods = (await fiscal_year(async_client))["periods"]
    jan = periods["FY30 Jan 2030"]["id"]
    await kpi(async_client, "REV", unit="currency")
    await kpi(async_client, "COST", unit="currency", direction="lower_is_better")
    await approved_target(async_client, control, "REV", jan, 1000)
    await approved_target(async_client, control, "COST", jan, 400)
    await approved_target(async_client, control, "REV", jan, 10, scope={"user_id": str(uuid.uuid4())})
    await measure(async_client, "REV", "2030-01-10", 950)

    scenario = await ok(await async_client.post(f"{BASE}/scenarios", json={
        "name": "Price cut", "base_period_id": jan, "assumption": {"type": "pct_change", "value": -10, "kpi_codes": ["REV"]},
    }), 201)
    values = {v["kpi_code"]: v for v in scenario["values"]}
    assert set(values) == {"COST", "REV"}
    assert (values["REV"]["baseline_value"], values["REV"]["scenario_value"], values["REV"]["delta_pct"]) == (1000.0, 900.0, -10.0)
    assert values["REV"]["actual_value"] == 950.0
    assert values["COST"]["scenario_value"] == 400.0

    edited = await ok(await async_client.patch(f"{BASE}/scenarios/{scenario['id']}/values/{values['COST']['id']}", json={"scenario_value": 380}))
    assert {v["kpi_code"]: v["delta"] for v in edited["values"]}["COST"] == -20.0
    await ok(await async_client.patch(f"{BASE}/scenarios/{scenario['id']}", json={"status": "archived"}))
    frozen = await async_client.patch(f"{BASE}/scenarios/{scenario['id']}/values/{values['COST']['id']}", json={"scenario_value": 1})
    assert frozen.status_code == 409

    empty = await async_client.post(f"{BASE}/scenarios", json={
        "name": "x", "base_period_id": periods["FY30 Feb 2030"]["id"], "assumption": {"type": "absolute_change", "value": 1},
    })
    assert empty.status_code == 422


async def test_budget_summary_per_budget_category_and_month(async_client, control, db_session, books):
    year = (await fiscal_year(async_client))["year"]
    sales = uuid.uuid4()
    ops = await _approve(async_client, control, await _budget(async_client, year["id"], code="OPS-30"))
    draft = await ok(await async_client.post(f"{BASE}/budgets", json={
        "fiscal_year_id": year["id"], "code": "SALES-30", "name": "Sales", "currency": "INR", "scope": {"unit_id": str(sales)},
    }), 201)
    await ok(await async_client.post(f"{BASE}/budgets/{draft['id']}/lines", json={"category": "travel", "planned_amount": 500}), 201)
    await recorded_actual(db_session, _line(ops, "salaries")["id"], 300, "2030-01-15", "revenue")
    travel_account = uuid.uuid4()
    books.add(travel_account, "2030-03", 100)
    await ok(await async_client.patch(f"{BASE}/budget-lines/{_line(ops, 'travel')['id']}", json={
        "ledger_account_ids": [str(travel_account)],
    }))

    body = await ok(await async_client.get(f"{BASE}/budgets/summary", params={"fiscal_year_id": year["id"]}))

    assert (body["fiscal_year_code"], body["currency"], body["mixed_currencies"]) == ("FY30", "INR", False)
    assert (body["planned"], body["approved"], body["actual"]) == (1700.0, 1200.0, 400.0)
    rows = {r["code"]: r for r in body["budgets"]}
    assert (rows["OPS-30"]["approved"], rows["OPS-30"]["actual"], rows["OPS-30"]["status"]) == (1200.0, 400.0, "approved")
    assert (rows["SALES-30"]["planned"], rows["SALES-30"]["approved"], rows["SALES-30"]["scope_unit_id"]) == (500.0, 0.0, str(sales))
    assert body["budgets"][0]["code"] == "OPS-30"  # most spent first
    assert {c["category"]: (c["planned"], c["actual"]) for c in body["by_category"]} == {"salaries": (1000.0, 300.0), "travel": (700.0, 100.0)}
    months = {m["month"]: m["actual"] for m in body["actual_by_month"]}
    assert len(months) == 12 and months["2030-01"] == 300.0 and months["2030-03"] == 100.0 and months["2030-02"] == 0.0
    assert rows["OPS-30"]["scope_unit_id"] is None


async def test_budget_summary_picks_the_year_today_is_in_and_refuses_an_unknown_one(async_client):
    await fiscal_year(async_client, code="FY29", start="2029-01-01", end="2029-12-31")
    await fiscal_year(async_client, code="FY30", start="2030-01-01", end="2030-12-31")
    body = await ok(await async_client.get(f"{BASE}/budgets/summary"))
    # No year contains today (tests run before 2029): the latest one.
    assert body["fiscal_year_code"] == "FY30" and body["budgets"] == [] and body["actual"] == 0.0
    missing = await async_client.get(f"{BASE}/budgets/summary", params={"fiscal_year_id": str(uuid.uuid4())})
    assert missing.status_code == 404
