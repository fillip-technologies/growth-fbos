"""GET /internal/kpi-targets: a person's approved KPI targets over a date range, for People's appraisals."""

from datetime import date
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from models.performance import KPIDefinition, KPITarget
from models.planning import FiscalYear, PlanningPeriod
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

URL = "/api/management/v1/internal/kpi-targets"
PERSON = uuid.uuid4()
OTHER_PERSON = uuid.uuid4()
UNIT = uuid.uuid4()


async def seed(db: AsyncSession, org_id=TEST_ORG_ID) -> dict:
    fy = FiscalYear(organization_id=org_id, code=f"FY26-{uuid.uuid4().hex[:4]}", start_date=date(2026, 1, 1), end_date=date(2026, 12, 31))
    db.add(fy)
    await db.flush()
    periods = {}
    for name, start, end in (("Q1", date(2026, 1, 1), date(2026, 3, 31)), ("Q2", date(2026, 4, 1), date(2026, 6, 30)), ("Q3", date(2026, 7, 1), date(2026, 9, 30))):
        period = PlanningPeriod(organization_id=org_id, fiscal_year_id=fy.id, period_type="quarter", name=name, start_date=start, end_date=end)
        db.add(period)
        periods[name] = period
    kpi = KPIDefinition(organization_id=org_id, code=f"DEALS-{uuid.uuid4().hex[:4]}", name="Deals won", unit="count", direction="higher_is_better", owner_user_id=TEST_USER_ID)
    db.add(kpi)
    await db.flush()

    def target(period, status="approved", user=PERSON, unit=None, value=10, stretch=None):
        row = KPITarget(
            organization_id=org_id, kpi_definition_id=kpi.id, period_id=periods[period].id, scope_user_id=user,
            scope_unit_id=unit, target_value=value, stretch_value=stretch, status=status,
        )
        db.add(row)
        return row

    rows = {
        "q1": target("Q1", value=10, stretch=12),
        "q2": target("Q2", value=11),
        "q3": target("Q3", value=12),
        "draft": target("Q2", status="draft"),
        "superseded": target("Q1", status="superseded"),
        "unit_only": target("Q2", user=None, unit=UNIT),
        "other": target("Q2", user=OTHER_PERSON),
    }
    await db.flush()
    return {"kpi": kpi, "rows": rows}


async def test_returns_approved_person_targets_whose_period_overlaps(async_client, db_session):
    seeded = await seed(db_session)
    res = await async_client.get(URL, params={"organization_id": str(TEST_ORG_ID), "from": "2026-03-15", "to": "2026-06-30"})
    assert res.status_code == 200, res.text
    body = res.json()
    rows = seeded["rows"]
    assert {item["id"] for item in body} == {str(rows["q1"].id), str(rows["q2"].id), str(rows["other"].id)}
    assert body[0]["id"] == str(rows["q1"].id)  # oldest period first
    first = body[0]
    assert first["user_id"] == str(PERSON)
    assert first["kpi"] == {"code": seeded["kpi"].code, "name": "Deals won", "unit": "count", "direction": "higher_is_better"}
    assert first["period"]["name"] == "Q1" and first["period"]["start_date"] == "2026-01-01"
    assert first["target_value"] == 10 and first["stretch_value"] == 12


async def test_filters_to_one_person(async_client, db_session):
    seeded = await seed(db_session)
    res = await async_client.get(
        URL, params={"organization_id": str(TEST_ORG_ID), "from": "2026-01-01", "to": "2026-12-31", "user_id": str(PERSON)}
    )
    assert res.status_code == 200, res.text
    rows = seeded["rows"]
    assert [item["id"] for item in res.json()] == [str(rows["q1"].id), str(rows["q2"].id), str(rows["q3"].id)]


async def test_other_organizations_targets_are_not_returned(async_client, db_session):
    await seed(db_session, org_id=uuid.uuid4())
    res = await async_client.get(URL, params={"organization_id": str(TEST_ORG_ID), "from": "2026-01-01", "to": "2026-12-31"})
    assert res.status_code == 200, res.text
    assert res.json() == []


async def test_range_must_not_end_before_it_starts(async_client):
    res = await async_client.get(URL, params={"organization_id": str(TEST_ORG_ID), "from": "2026-06-01", "to": "2026-05-01"})
    assert res.status_code == 422
