"""Internal task report rows (`GET /internal/report-rows/tasks`) and work unit names for RB-4b."""
from datetime import datetime, timezone
import uuid

import httpx
import pytest
from sqlalchemy import select

from database.session import get_db_session
from dependencies import get_identity_client
from main import app
from models.settings import DeliverySettings
from models.task import Task
from models.task_template import TaskType
from models.work_unit import WorkUnit
from models.work_unit_template import WorkUnitType
from services.identity_client import GRANTS_PATH, ORG_UNITS_PATH, PEOPLE_NAMES_PATH, PEOPLE_PATH, IdentityClient
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/delivery/v1"
TASK_ROWS = f"{BASE}/internal/report-rows/tasks"

EXPECTED_COLUMNS = {
    "code",
    "title",
    "project_name",
    "team_name",
    "assignee_name",
    "reviewer_name",
    "task_type_name",
    "priority",
    "status",
    "start_at",
    "due_at",
    "completed_at",
    "on_time",
    "estimate_hours",
    "logged_hours",
    "progress_pct",
}


async def _seed_tasks(db_session):
    db_session.add(DeliverySettings(organization_id=TEST_ORG_ID, team_visibility=True))
    wu_type = WorkUnitType(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        code="project",
        name="Project",
        category="delivery",
    )
    db_session.add(wu_type)
    await db_session.flush()

    project = WorkUnit(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        code="PRJ-1",
        name="ERP Rollout",
        work_unit_type_id=wu_type.id,
        status="active",
    )
    other_org = uuid.uuid4()
    other_wu_type = WorkUnitType(
        id=uuid.uuid4(),
        organization_id=other_org,
        code="project",
        name="Project",
        category="delivery",
    )
    other_project = WorkUnit(
        id=uuid.uuid4(),
        organization_id=other_org,
        code="PRJ-OTH",
        name="Secret Project",
        work_unit_type_id=other_wu_type.id,
        status="active",
    )
    db_session.add_all([project, other_wu_type, other_project])
    await db_session.flush()

    general_type = (
        await db_session.execute(select(TaskType).where(TaskType.code == "general"))
    ).scalars().first()
    if general_type is None:
        general_type = TaskType(id=uuid.uuid4(), organization_id=None, code="general", name="General Task", category="general")
        db_session.add(general_type)
        await db_session.flush()

    team_a = uuid.uuid4()
    team_b = uuid.uuid4()
    lead_a = uuid.UUID("00000000-0000-0000-0000-000000000a01")
    alice = uuid.UUID("00000000-0000-0000-0000-000000000a02")
    bob = uuid.UUID("00000000-0000-0000-0000-000000000b01")
    rev_user = uuid.UUID("00000000-0000-0000-0000-000000000c01")

    t_team_a = Task(
        id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        organization_id=TEST_ORG_ID,
        code="TSK-1",
        title="Build ledger",
        work_unit_id=project.id,
        owning_unit_id=team_a,
        assignee_user_id=alice,
        reviewer_user_id=rev_user,
        task_type_id=general_type.id,
        priority="p1",
        status="done",
        start_at=datetime(2026, 10, 1, 9, 0, tzinfo=timezone.utc),
        due_at=datetime(2026, 10, 5, 18, 0, tzinfo=timezone.utc),
        completed_at=datetime(2026, 10, 4, 15, 0, tzinfo=timezone.utc),
        estimate_minutes=150,
        logged_minutes=120,
        progress_pct=100,
        created_by=lead_a,
    )
    t_team_a_queue = Task(
        id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        organization_id=TEST_ORG_ID,
        code="TSK-2",
        title="Triage queue item",
        work_unit_id=None,
        owning_unit_id=team_a,
        assignee_user_id=None,
        task_type_id=general_type.id,
        priority="p2",
        status="open",
        due_at=datetime(2026, 10, 10, 18, 0, tzinfo=timezone.utc),
        completed_at=None,
        estimate_minutes=60,
        logged_minutes=0,
        progress_pct=0,
        created_by=alice,
    )
    t_team_b_assigned = Task(
        id=uuid.UUID("00000000-0000-0000-0000-000000000003"),
        organization_id=TEST_ORG_ID,
        code="TSK-3",
        title="Team B private task",
        work_unit_id=project.id,
        owning_unit_id=team_b,
        assignee_user_id=bob,
        task_type_id=general_type.id,
        priority="p2",
        status="done",
        due_at=datetime(2026, 10, 2, 18, 0, tzinfo=timezone.utc),
        completed_at=datetime(2026, 10, 3, 18, 0, tzinfo=timezone.utc),  # late -> on_time False
        estimate_minutes=90,
        logged_minutes=100,
        progress_pct=100,
        created_by=bob,
    )
    t_other_org = Task(
        id=uuid.UUID("00000000-0000-0000-0000-000000000004"),
        organization_id=other_org,
        code="TSK-OTH",
        title="Other Org Task",
        work_unit_id=other_project.id,
        owning_unit_id=team_a,
        assignee_user_id=alice,
        task_type_id=general_type.id,
        priority="p3",
        status="open",
        created_by=alice,
    )
    db_session.add_all([t_team_a, t_team_a_queue, t_team_b_assigned, t_other_org])
    await db_session.commit()
    return {
        "project": project,
        "other_project": other_project,
        "team_a": team_a,
        "team_b": team_b,
        "lead_a": lead_a,
        "alice": alice,
        "bob": bob,
        "rev_user": rev_user,
    }


async def test_task_rows_visibility_rules_readable_names_filters_and_paging(db_session):
    seeded = await _seed_tasks(db_session)
    org_reader = TEST_USER_ID
    no_access = uuid.UUID("00000000-0000-0000-0000-000000000999")
    alice = seeded["alice"]
    bob = seeded["bob"]
    lead_a = seeded["lead_a"]
    team_a = seeded["team_a"]
    team_b = seeded["team_b"]
    rev_user = seeded["rev_user"]

    async def override_db():
        yield db_session

    def identity(request: httpx.Request) -> httpx.Response:
        if request.url.path == GRANTS_PATH:
            uid = request.url.params["user_id"]
            if uid == str(org_reader):
                return httpx.Response(
                    200,
                    json={
                        "user_id": uid,
                        "organization_id": str(TEST_ORG_ID),
                        "is_superuser": False,
                        "grants": [{"permission": "delivery.task.read", "scope_path": None, "self_only": False}],
                        "own_records_only": [],
                        "unit_scopes": {},
                        "member_unit_ids": [],
                    },
                )
            if uid == str(lead_a):
                return httpx.Response(
                    200,
                    json={
                        "user_id": uid,
                        "organization_id": str(TEST_ORG_ID),
                        "is_superuser": False,
                        "grants": [{"permission": "delivery.task.read", "scope_path": f"/{team_a}/", "self_only": False}],
                        "own_records_only": [],
                        "unit_scopes": {"delivery.task.read": [str(team_a)]},
                        "member_unit_ids": [str(team_a)],
                    },
                )
            if uid == str(alice):
                return httpx.Response(
                    200,
                    json={
                        "user_id": uid,
                        "organization_id": str(TEST_ORG_ID),
                        "is_superuser": False,
                        "grants": [{"permission": "delivery.task.read", "scope_path": None, "self_only": True}],
                        "own_records_only": ["delivery.task.read"],
                        "unit_scopes": {},
                        "member_unit_ids": [],
                    },
                )
            return httpx.Response(
                200,
                json={"user_id": uid, "organization_id": str(TEST_ORG_ID), "is_superuser": False, "grants": []},
            )
        if request.url.path == ORG_UNITS_PATH:
            units = {
                str(team_a): {"id": str(team_a), "code": "CORE", "name": "Core Team", "status": "active"},
                str(team_b): {"id": str(team_b), "code": "OPS", "name": "Ops Team", "status": "active"},
            }
            return httpx.Response(
                200,
                json={"data": [units[uid] for uid in request.url.params.get_list("unit_id") if uid in units]},
            )
        if request.url.path == PEOPLE_PATH:
            return httpx.Response(200, json={"data": []})
        if request.url.path == PEOPLE_NAMES_PATH:
            people_map = {
                str(alice): "Alice Dev",
                str(bob): "Bob Ops",
                str(lead_a): "Lead A",
                str(rev_user): "Ravi Reviewer",
            }
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": uid, "name": people_map[uid]}
                        for uid in request.url.params.get_list("user_id")
                        if uid in people_map
                    ]
                },
            )
        raise AssertionError(f"Unexpected identity path {request.url.path}")

    id_http = httpx.AsyncClient(transport=httpx.MockTransport(identity), base_url="http://identity")
    app.dependency_overrides[get_db_session] = override_db
    app.dependency_overrides[get_identity_client] = lambda: IdentityClient(id_http, "internal-secret")
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            # No delivery.task.read -> 403
            denied = await client.get(TASK_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(no_access)})
            assert denied.status_code == 403

            # Team A lead sees Team A tasks (TSK-1, TSK-2) only, never Team B (TSK-3) or Other Org
            lead_res = await client.get(TASK_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(lead_a)})
            assert lead_res.status_code == 200, lead_res.text
            lead_rows = lead_res.json()["rows"]
            assert [r["code"] for r in lead_rows] == ["TSK-1", "TSK-2"]

            # Verify exact parity with GET /tasks list screen for the same team lead and for self-only Alice
            from services.identity_client import ACTOR_PATH

            def _actor_identity(uid: uuid.UUID, codes: list[str], own_only: list[str], unit_scopes: dict, member_units: list[str]):
                def _handler(request: httpx.Request) -> httpx.Response:
                    if request.url.path == ACTOR_PATH:
                        return httpx.Response(
                            200,
                            json={
                                "user_id": str(uid),
                                "organization_id": str(TEST_ORG_ID),
                                "user_type": "employee",
                                "name": "User",
                                "is_superuser": False,
                                "permissions": codes,
                                "own_records_only": own_only,
                                "unit_scopes": unit_scopes,
                                "member_unit_ids": member_units,
                            },
                        )
                    return identity(request)

                return _handler

            for uid, codes, own_only, u_scopes, m_units, expected_codes in (
                (lead_a, ["delivery.task.read"], [], {"delivery.task.read": [str(team_a)]}, [str(team_a)], {"TSK-1", "TSK-2"}),
                (alice, ["delivery.task.read"], ["delivery.task.read"], {}, [], {"TSK-1", "TSK-2"}),
            ):
                list_http = httpx.AsyncClient(
                    transport=httpx.MockTransport(_actor_identity(uid, codes, own_only, u_scopes, m_units)),
                    base_url="http://identity",
                )
                id_client = IdentityClient(list_http, "internal-secret")
                app.dependency_overrides[get_identity_client] = (lambda c: (lambda: c))(id_client)
                list_res = await client.get(f"{BASE}/tasks", headers={"Authorization": "Bearer t"})
                assert list_res.status_code == 200
                report_res = await client.get(TASK_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(uid)})
                assert {t["code"] for t in list_res.json()["data"]} == {r["code"] for r in report_res.json()["rows"]} == expected_codes
                await list_http.aclose()
            app.dependency_overrides[get_identity_client] = lambda: IdentityClient(id_http, "internal-secret")

            # Inspect exact column set and resolved readable names/metrics on TSK-1
            r1 = lead_rows[0]
            assert set(r1.keys()) == EXPECTED_COLUMNS
            assert r1["project_name"] == "ERP Rollout"
            assert r1["team_name"] == "Core Team"
            assert r1["assignee_name"] == "Alice Dev"
            assert r1["reviewer_name"] == "Ravi Reviewer"
            assert r1["task_type_name"] == "General Task"
            assert r1["on_time"] is True
            assert r1["estimate_hours"] == 2.5
            assert r1["logged_hours"] == 2.0
            assert r1["progress_pct"] == 100

            # Alice (self_only + not in Team A queue) sees TSK-1 (assigned) and TSK-2 (created_by Alice), NOT TSK-3
            alice_res = await client.get(TASK_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(alice)})
            assert [r["code"] for r in alice_res.json()["rows"]] == ["TSK-1", "TSK-2"]

            # Org-wide reader sees TSK-1, TSK-2, TSK-3 (on_time False for TSK-3) and paginates with limit=2
            p1 = await client.get(TASK_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(org_reader), "limit": 2})
            assert [r["code"] for r in p1.json()["rows"]] == ["TSK-1", "TSK-2"]
            assert p1.json()["next_after"] is not None
            p2 = await client.get(
                TASK_ROWS,
                params={"organization_id": str(TEST_ORG_ID), "user_id": str(org_reader), "after": p1.json()["next_after"], "limit": 2},
            )
            assert [r["code"] for r in p2.json()["rows"]] == ["TSK-3"]
            assert p2.json()["rows"][0]["on_time"] is False
            assert p2.json()["next_after"] is None

            # Team name filter ("ops") and assignee name filter ("alice") and date_field="completed"
            by_team = await client.get(
                TASK_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(org_reader), "team": "ops"}
            )
            assert [r["code"] for r in by_team.json()["rows"]] == ["TSK-3"]

            by_assignee = await client.get(
                TASK_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(org_reader), "assignee": "alice"}
            )
            assert [r["code"] for r in by_assignee.json()["rows"]] == ["TSK-1"]

            by_completed = await client.get(
                TASK_ROWS,
                params={
                    "organization_id": str(TEST_ORG_ID),
                    "user_id": str(org_reader),
                    "date_field": "completed",
                    "from_date": "2026-10-04",
                    "to_date": "2026-10-05",
                },
            )
            assert [r["code"] for r in by_completed.json()["rows"]] == ["TSK-1"]

            # Work unit names endpoint respects organization_id isolation
            names_res = await client.get(
                f"{BASE}/internal/work-units/names",
                params=[
                    ("organization_id", str(TEST_ORG_ID)),
                    ("id", str(seeded["project"].id)),
                    ("id", str(seeded["other_project"].id)),
                ],
            )
            assert names_res.status_code == 200
            assert names_res.json()["data"] == [{"id": str(seeded["project"].id), "name": "ERP Rollout"}]

            # Guardrails: unknown source 404, limit > 1000 -> 422
            assert (
                await client.get(
                    f"{BASE}/internal/report-rows/sales",
                    params={"organization_id": str(TEST_ORG_ID), "user_id": str(org_reader)},
                )
            ).status_code == 404
            assert (
                await client.get(
                    TASK_ROWS,
                    params={"organization_id": str(TEST_ORG_ID), "user_id": str(org_reader), "limit": 1001},
                )
            ).status_code == 422
    finally:
        await id_http.aclose()
        app.dependency_overrides.clear()
