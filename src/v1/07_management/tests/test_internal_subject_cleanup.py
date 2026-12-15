"""Tests for Management internal subject impact & cleanup endpoints (DEL-5)."""

from datetime import date, datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.meeting import Meeting, MeetingActionItem
from models.performance import CorrectiveAction, KPIDefinition, KPIMeasurement, KPIResult
from models.planning import Budget, FiscalYear, Initiative, PlanningPeriod, StrategicGoal
from models.resource import Allocation, AllocationHistory, Resource, ResourceRequirement
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/management/v1/internal/subjects"
OTHER_ORG_ID = uuid.uuid4()


async def test_impact_delete_and_unlink_across_subject_types(async_client, db_session: AsyncSession):
    now = datetime.now(timezone.utc)
    today = date(2026, 4, 1)
    client_id = uuid.uuid4()
    wu_id = uuid.uuid4()
    task_id = uuid.uuid4()

    # Seed planning & KPI foundations
    fy = FiscalYear(
        organization_id=TEST_ORG_ID,
        code="FY26",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
    )
    db_session.add(fy)
    await db_session.flush()
    period = PlanningPeriod(
        fiscal_year_id=fy.id,
        organization_id=TEST_ORG_ID,
        period_type="quarter",
        name="Q2",
        start_date=date(2026, 4, 1),
        end_date=date(2026, 6, 30),
    )
    db_session.add(period)
    await db_session.flush()

    kpi = KPIDefinition(
        organization_id=TEST_ORG_ID,
        code="NPS",
        name="NPS",
        unit="score",
        owner_user_id=TEST_USER_ID,
    )
    db_session.add(kpi)
    await db_session.flush()

    kpi_res = KPIResult(
        kpi_definition_id=kpi.id,
        organization_id=TEST_ORG_ID,
        period_id=period.id,
        actual_value=50.0,
        target_value=60.0,
        achievement_pct=83.3,
        variance_abs=-10.0,
        variance_pct=-16.7,
        inputs_hash="abc",
    )
    db_session.add(kpi_res)
    goal = StrategicGoal(
        organization_id=TEST_ORG_ID,
        period_id=period.id,
        owner_user_id=TEST_USER_ID,
        code="GOAL-1",
        name="Grow Revenue",
    )
    db_session.add(goal)
    resource = Resource(organization_id=TEST_ORG_ID, user_id=TEST_USER_ID, effective_from=today)
    db_session.add(resource)
    await db_session.flush()

    # Client links
    m_client = Meeting(
        organization_id=TEST_ORG_ID,
        code="M-CLI",
        title="Client QBR",
        kind="qbr",
        starts_at=now,
        ends_at=now + timedelta(hours=1),
        chair_user_id=TEST_USER_ID,
        organizer_user_id=TEST_USER_ID,
        client_id=client_id,
        related_type="revenue.client",
        related_id=client_id,
    )
    kpi_m = KPIMeasurement(
        kpi_definition_id=kpi.id,
        organization_id=TEST_ORG_ID,
        measured_on=today,
        value=9.0,
        client_id=client_id,
    )
    # Work unit links + resource allocations
    m_wu = Meeting(
        organization_id=TEST_ORG_ID,
        code="M-WU",
        title="Kickoff",
        kind="review",
        starts_at=now,
        ends_at=now + timedelta(hours=1),
        chair_user_id=TEST_USER_ID,
        organizer_user_id=TEST_USER_ID,
        related_type="delivery.work_unit",
        related_id=wu_id,
    )
    init = Initiative(
        organization_id=TEST_ORG_ID,
        goal_id=goal.id,
        code="INIT-1",
        name="Launch",
        owner_user_id=TEST_USER_ID,
        start_date=today,
        end_date=date(2026, 6, 30),
        linked_work_unit_id=wu_id,
    )
    budget = Budget(
        organization_id=TEST_ORG_ID,
        fiscal_year_id=fy.id,
        code="BUD-1",
        name="Launch Budget",
        linked_work_unit_id=wu_id,
    )
    req = ResourceRequirement(
        organization_id=TEST_ORG_ID,
        subject_type="work_unit",
        subject_id=wu_id,
        start_date=today,
        end_date=date(2026, 5, 1),
    )
    alloc = Allocation(
        resource_id=resource.id,
        organization_id=TEST_ORG_ID,
        subject_type="delivery.project",
        subject_id=wu_id,
        start_date=today,
        end_date=date(2026, 5, 1),
    )
    db_session.add_all([m_client, kpi_m, m_wu, init, budget, req, alloc])
    await db_session.flush()
    db_session.add(AllocationHistory(allocation_id=alloc.id, change_type="created"))

    # Task links (plus other-org isolation check on same task_id)
    action = MeetingActionItem(
        meeting_id=m_wu.id,
        organization_id=TEST_ORG_ID,
        description="Follow up",
        delivery_task_id=task_id,
        task_sync="linked",
    )
    ca = CorrectiveAction(
        kpi_result_id=kpi_res.id,
        organization_id=TEST_ORG_ID,
        title="Fix latency",
        owner_user_id=TEST_USER_ID,
        due_date=today,
        task_id=task_id,
    )
    other_org_req = ResourceRequirement(
        organization_id=OTHER_ORG_ID,
        subject_type="task",
        subject_id=task_id,
        start_date=today,
        end_date=date(2026, 5, 1),
    )
    db_session.add_all([action, ca, other_org_req])
    await db_session.commit()

    # Check work_unit impact
    wu_imp = (await async_client.get(f"{BASE}/work_unit/{wu_id}/impact", params={"organization_id": str(TEST_ORG_ID)})).json()
    assert {r["kind"]: r["count"] for r in wu_imp["deletes"]} == {"resource_requirements": 1, "allocations": 1}
    assert {r["kind"]: r["count"] for r in wu_imp["unlinks"]} == {"meetings": 1, "initiatives": 1, "budgets": 1}

    # Check task impact
    t_imp = (await async_client.get(f"{BASE}/delivery.task/{task_id}/impact", params={"organization_id": str(TEST_ORG_ID)})).json()
    assert t_imp["deletes"] == []
    assert {r["kind"]: r["count"] for r in t_imp["unlinks"]} == {"action_items": 1, "corrective_actions": 1}

    # Check client impact (distinct meeting count = 1 despite both client_id and related_id set)
    c_imp = (await async_client.get(f"{BASE}/client/{client_id}/impact", params={"organization_id": str(TEST_ORG_ID)})).json()
    assert {r["kind"]: r["count"] for r in c_imp["unlinks"]} == {"meetings": 1, "kpi_measurements": 1}

    # Execute deletes
    assert (await async_client.delete(f"{BASE}/work_unit/{wu_id}", params={"organization_id": str(TEST_ORG_ID)})).status_code == 204
    assert (await async_client.delete(f"{BASE}/task/{task_id}", params={"organization_id": str(TEST_ORG_ID)})).status_code == 204
    assert (await async_client.delete(f"{BASE}/client/{client_id}", params={"organization_id": str(TEST_ORG_ID)})).status_code == 204
    # Idempotency check
    assert (await async_client.delete(f"{BASE}/work_unit/{wu_id}", params={"organization_id": str(TEST_ORG_ID)})).status_code == 204

    for obj in (m_client, kpi_m, m_wu, init, budget, action, ca):
        await db_session.refresh(obj)

    assert m_client.client_id is None and m_client.related_id is None and m_client.related_type is None
    assert kpi_m.client_id is None
    assert m_wu.related_type is None and m_wu.related_id is None
    assert init.linked_work_unit_id is None
    assert budget.linked_work_unit_id is None
    assert action.delivery_task_id is None and action.task_sync == "none"
    assert ca.task_id is None

    assert (await db_session.execute(select(func.count()).select_from(Allocation).where(Allocation.organization_id == TEST_ORG_ID))).scalar_one() == 0
    assert (await db_session.execute(select(func.count()).select_from(ResourceRequirement).where(ResourceRequirement.organization_id == TEST_ORG_ID))).scalar_one() == 0
    assert (await db_session.execute(select(func.count()).select_from(ResourceRequirement).where(ResourceRequirement.organization_id == OTHER_ORG_ID))).scalar_one() == 1


async def test_internal_token_required_when_configured(async_client, monkeypatch):
    monkeypatch.setattr(settings, "internal_service_token", "mgmt-secret")
    sid = uuid.uuid4()
    r = await async_client.get(f"{BASE}/task/{sid}/impact", params={"organization_id": str(TEST_ORG_ID)})
    assert r.status_code == 403
    r_ok = await async_client.get(
        f"{BASE}/task/{sid}/impact",
        params={"organization_id": str(TEST_ORG_ID)},
        headers={"X-FBOS-Internal-Token": "mgmt-secret"},
    )
    assert r_ok.status_code == 200
