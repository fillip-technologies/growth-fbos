"""Ongoing projects (a type of category "retainer"): no due date, never late."""
from datetime import date, timedelta
import uuid

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from models.work_unit import WorkUnit
from services import stats
from services.business_summary import delivery_summary
from tests.conftest import TEST_ORG_ID
from tests.test_own_records import ADMIN, act_as  # noqa: F401  (act_as is a fixture)
from tests.test_smoke import BASE, create_project, if_match, ok

pytestmark = pytest.mark.asyncio

TODAY = date(2026, 11, 18)


async def _retainer(client, **overrides) -> dict:
    body = {"work_unit_type_code": "retainer", "client_id": str(uuid.uuid4()), "planned_end": None, **overrides}
    return await create_project(client, **body)


async def test_an_ongoing_project_needs_no_due_date(act_as):
    admin = act_as(ADMIN)

    project = await _retainer(admin)

    assert project["planned_end"] is None
    assert project["ongoing"] is True
    assert project["type"]["category"] == "retainer"


async def test_a_company_type_of_category_retainer_is_ongoing_too(act_as):
    admin = act_as(ADMIN)
    await ok(
        await admin.post(
            f"{BASE}/work-unit-types",
            json={"code": "smm_retainer", "name": "SMM retainer", "category": "retainer", "requires_client": True},
        ),
        201,
    )

    project = await create_project(admin, work_unit_type_code="smm_retainer", client_id=str(uuid.uuid4()), planned_end=None)

    assert (project["planned_end"], project["ongoing"]) == (None, True)


async def test_a_normal_project_still_needs_a_due_date(act_as):
    admin = act_as(ADMIN)

    res = await admin.post(
        f"{BASE}/work-units",
        json={
            "work_unit_type_code": "internal",
            "name": "Website refresh",
            "owning_unit_id": str(uuid.uuid4()),
            "manager_user_id": str(uuid.uuid4()),
            "planned_start": TODAY.isoformat(),
        },
    )

    assert res.status_code == 422
    assert "planned_end" in res.text
    project = await create_project(admin)
    assert project["ongoing"] is False


async def test_due_date_can_be_cleared_on_an_ongoing_project_only(act_as, db_session: AsyncSession):
    admin = act_as(ADMIN)
    retainer = await _retainer(admin, planned_end=(TODAY + timedelta(days=30)).isoformat())
    normal = await create_project(admin)
    # Running already: changing a due date would need a change request, clearing one doesn't.
    await db_session.execute(update(WorkUnit).where(WorkUnit.id == uuid.UUID(retainer["id"])).values(status="active"))
    await db_session.commit()
    retainer = await ok(await admin.get(f"{BASE}/work-units/{retainer['id']}"))

    cleared = await ok(
        await admin.patch(f"{BASE}/work-units/{retainer['id']}", json={"planned_end": None}, headers=if_match(retainer))
    )
    refused = await admin.patch(f"{BASE}/work-units/{normal['id']}", json={"planned_end": None}, headers=if_match(normal))

    assert cleared["planned_end"] is None
    assert refused.status_code == 422


async def test_an_ongoing_project_with_an_old_due_date_is_never_late(act_as, db_session: AsyncSession):
    admin = act_as(ADMIN)
    retainer = await _retainer(admin, planned_end=(TODAY - timedelta(days=40)).isoformat())
    overdue = await create_project(admin)
    for project in (retainer, overdue):
        await db_session.execute(
            update(WorkUnit)
            .where(WorkUnit.id == uuid.UUID(project["id"]))
            .values(status="active", health="green", planned_end=TODAY - timedelta(days=3))
        )
    await db_session.commit()

    project_stats = await stats.project_stats(db_session, TEST_ORG_ID, view=None, today=TODAY)
    summary = await delivery_summary(db_session, TEST_ORG_ID, TODAY, TODAY, today=TODAY)

    assert project_stats.late == 1
    assert [p.id for p in project_stats.needs_attention] == [uuid.UUID(overdue["id"])]
    assert sum(u.late for u in project_stats.units) == 1
    assert (summary.projects.running, summary.projects.late, summary.projects.at_risk) == (2, 1, 1)
