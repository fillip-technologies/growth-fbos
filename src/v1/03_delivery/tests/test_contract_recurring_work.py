"""S-3: a project made from a contract gets its offerings' repeating work as recurring rules."""

from datetime import datetime, timezone
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.task_template import RecurringTaskRule, TaskTemplate
from models.work_unit import WorkUnit
from models.work_unit_template import WorkUnitType
from services.builtins import BUILTIN_TASK_TYPE_IDS
from services.contract_recurring_work import source_key, sync_contract_recurring_work
from tests.conftest import TEST_ORG_ID
from tests.test_smoke import BASE, ok

pytestmark = pytest.mark.asyncio

TEAM = uuid.uuid4()
OTHER_TEAM = uuid.uuid4()
TERM = uuid.uuid4()


def _work(contract_id: uuid.UUID, items: list[dict]) -> dict:
    return {
        "contract_id": str(contract_id),
        "status": "active",
        "start_date": "2026-01-01",
        "end_date": "2099-12-31",
        "lines": [
            {
                "contract_term_id": str(TERM),
                "offering_id": str(uuid.uuid4()),
                "offering_name": "SMM Monthly",
                "items": items,
            }
        ],
    }


def _item(code: str = "monthly-posts", **over) -> dict:
    return {
        "code": code,
        "title": "Monthly social posts",
        "rrule": "FREQ=MONTHLY;BYMONTHDAY=1",
        "due_in_days": 3,
        "assignee_rule": {"type": "record_owner"},
        **over,
    }


class FakeRevenue:
    """Revenue's /internal/contracts/{id}/recurring-work, answering `status` with `body`."""

    def __init__(self, status: int = 200, body: dict | None = None) -> None:
        self.status, self.body, self.calls = status, body, []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        return httpx.Response(self.status, json=self.body or {})

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle), base_url="http://revenue")


@pytest.fixture
def sessions(test_engine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)


async def _project(db_session, *, contract: bool = True) -> WorkUnit:
    wu_type = WorkUnitType(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, code=f"project-{uuid.uuid4().hex[:4]}", name="Project",
        category="delivery",
    )
    db_session.add(wu_type)
    await db_session.flush()
    project = WorkUnit(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, code=f"PRJ-{uuid.uuid4().hex[:4]}", name="Apex SMM",
        work_unit_type_id=wu_type.id, status="active", owning_unit_id=TEAM,
        contract_id=uuid.uuid4() if contract else None,
    )
    db_session.add(project)
    await db_session.commit()
    return project


async def _rules(db_session, project: WorkUnit) -> list[RecurringTaskRule]:
    query = select(RecurringTaskRule).where(RecurringTaskRule.subject_id == project.id)
    return list((await db_session.execute(query.execution_options(populate_existing=True))).scalars().all())


async def _checked_at(db_session, project: WorkUnit):
    return await db_session.scalar(select(WorkUnit.recurring_work_checked_at).where(WorkUnit.id == project.id))


async def test_rules_made_once_with_their_source(db_session, sessions):
    project = await _project(db_session)
    revenue = FakeRevenue(body=_work(project.contract_id, [_item(), _item("weekly-report", owning_unit_id=str(OTHER_TEAM), rrule="FREQ=WEEKLY;BYDAY=MO")]))

    async with revenue.client() as http:
        assert await sync_contract_recurring_work(sessions, http, "tok") == 2
        assert await sync_contract_recurring_work(sessions, http, "tok") == 0
    assert len(revenue.calls) == 1  # the project is checked once
    assert revenue.calls[0].url.path == f"/api/revenue/v1/internal/contracts/{project.contract_id}/recurring-work"
    assert revenue.calls[0].url.params["organization_id"] == str(TEST_ORG_ID)
    assert revenue.calls[0].headers["X-FBOS-Internal-Token"] == "tok"

    rules = {r.labels[1]: r for r in await _rules(db_session, project)}
    monthly = rules["monthly-posts"]
    assert (monthly.subject_type, monthly.subject_id) == ("work.work_unit", project.id)
    assert (monthly.source_type, monthly.source_id, monthly.source_label) == ("revenue.contract_term", TERM, "SMM Monthly")
    assert monthly.source_key == source_key(TERM, "monthly-posts", project.id)
    assert (monthly.rrule, monthly.mode, monthly.on_non_working_day, monthly.status) == (
        "FREQ=MONTHLY;BYMONTHDAY=1", "schedule", "move_next", "active",
    )
    assert monthly.assignee_rule == {"type": "record_owner"}
    assert (monthly.due_in_days, monthly.labels, monthly.owning_unit_id) == (3, ["offering", "monthly-posts"], TEAM)
    assert monthly.ends_at.replace(tzinfo=timezone.utc) == datetime(2099, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
    assert monthly.next_run_at.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc)
    assert monthly.blueprint["title"] == "Monthly social posts"
    assert monthly.blueprint["subject"] == {"type": "work.work_unit", "id": str(project.id)}
    assert rules["weekly-report"].owning_unit_id == OTHER_TEAM
    assert await _checked_at(db_session, project) is not None


async def test_revenue_down_leaves_the_project_for_later(db_session, sessions):
    project = await _project(db_session)
    async with FakeRevenue(status=503).client() as http:
        assert await sync_contract_recurring_work(sessions, http, "tok") == 0
    assert await _checked_at(db_session, project) is None
    assert await _rules(db_session, project) == []


async def test_contract_not_found_marks_it_checked(db_session, sessions):
    project = await _project(db_session)
    async with FakeRevenue(status=404).client() as http:
        assert await sync_contract_recurring_work(sessions, http, "tok") == 0
    assert await _checked_at(db_session, project) is not None


async def test_projects_without_a_contract_are_not_asked(db_session, sessions):
    await _project(db_session, contract=False)
    revenue = FakeRevenue(status=500)
    async with revenue.client() as http:
        await sync_contract_recurring_work(sessions, http, "tok")
    assert revenue.calls == []


async def test_unknown_template_skips_that_item_only(db_session, sessions):
    db_session.add(
        TaskTemplate(organization_id=TEST_ORG_ID, task_type_id=BUILTIN_TASK_TYPE_IDS["task"], code="SMM-POST", title_template="Post")
    )
    project = await _project(db_session)
    items = [_item("known", template_code="SMM-POST"), _item("unknown", template_code="NOPE"), _item("plain")]
    async with FakeRevenue(body=_work(project.contract_id, items)).client() as http:
        assert await sync_contract_recurring_work(sessions, http, "tok") == 2

    rules = {r.labels[1]: r for r in await _rules(db_session, project)}
    assert set(rules) == {"known", "plain"}
    assert rules["known"].template_id is not None and rules["known"].blueprint is None
    assert await _checked_at(db_session, project) is not None


async def test_rule_list_shows_the_source(async_client, db_session, sessions):
    project = await _project(db_session)
    async with FakeRevenue(body=_work(project.contract_id, [_item()])).client() as http:
        await sync_contract_recurring_work(sessions, http, "tok")

    listed = await ok(await async_client.get(f"{BASE}/recurring-task-rules", params={"subject_id": str(project.id)}))
    assert listed["data"][0]["source"] == {"type": "revenue.contract_term", "id": str(TERM), "label": "SMM Monthly"}

    other = await ok(
        await async_client.post(
            f"{BASE}/recurring-task-rules",
            json={
                "rrule": "FREQ=DAILY",
                "starts_at": datetime.now(timezone.utc).isoformat(),
                "blueprint": {"title": "Daily check", "task_type_code": "task"},
            },
        ),
        201,
    )
    assert other["source"] is None
