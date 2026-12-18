"""Tests for SB3: project stakeholders (J2) and lessons learned (J3)."""

from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import select

from models.control_register import Closure
from models.stakeholder_lesson import WorkUnitLesson, WorkUnitStakeholder
import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_own_records import act_as  # noqa: F401 — pytest fixture
from tests.test_smoke import BASE, create_project, if_match, ok

pytestmark = pytest.mark.asyncio


def _own_actor(user_id: uuid.UUID, *perms: str) -> Actor:
    return Actor(
        user_id=user_id,
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="User",
        permissions=frozenset(perms),
        own_records_only=frozenset({permissions.WORK_UNIT_READ, permissions.WORK_UNIT_WRITE}),
    )


async def test_stakeholders_user_or_name_rule_and_sorting(async_client, people):
    proj = await create_project(async_client, name="Website Build")
    wu_id = proj["id"]

    zara = people.add("Zara Internal")
    aaron = people.add("Aaron Internal")

    # Neither user_id nor name -> 422
    bad_none = await async_client.post(f"{BASE}/work-units/{wu_id}/stakeholders", json={"role": "Sponsor"})
    assert bad_none.status_code == 422

    # Both user_id and name -> 422
    bad_both = await async_client.post(
        f"{BASE}/work-units/{wu_id}/stakeholders",
        json={"user_id": str(zara.id), "name": "External Also"},
    )
    assert bad_both.status_code == 422

    # Create mix of influence levels and internal/external names
    s_low = await ok(
        await async_client.post(
            f"{BASE}/work-units/{wu_id}/stakeholders",
            json={"name": "Charlie Vendor", "influence": "low", "interest": "low", "cadence": "as_needed"},
        ),
        201,
    )
    s_med_z = await ok(
        await async_client.post(
            f"{BASE}/work-units/{wu_id}/stakeholders",
            json={"user_id": str(zara.id), "influence": "medium"},
        ),
        201,
    )
    s_high_b = await ok(
        await async_client.post(
            f"{BASE}/work-units/{wu_id}/stakeholders",
            json={
                "name": "Bella Client",
                "client_contact_id": str(uuid.uuid4()),
                "organisation": "Acme Corp",
                "email": "bella@acme.example",
                "role": "Sponsor",
                "influence": "high",
                "interest": "high",
                "how_to_keep_informed": "Monthly executive brief",
                "cadence": "monthly",
            },
        ),
        201,
    )
    await ok(
        await async_client.post(
            f"{BASE}/work-units/{wu_id}/stakeholders",
            json={"user_id": str(aaron.id), "influence": "high", "role": "CTO"},
        ),
        201,
    )

    listed = await ok(await async_client.get(f"{BASE}/work-units/{wu_id}/stakeholders"))
    assert [row["user"]["name"] if row["user"] else row["name"] for row in listed] == [
        "Aaron Internal",  # high, A
        "Bella Client",    # high, B
        "Zara Internal",   # medium
        "Charlie Vendor",  # low
    ]
    assert listed[1]["client_contact_id"] == s_high_b["client_contact_id"]

    # Update external -> invalid both set -> 422
    bad_patch = await async_client.patch(
        f"{BASE}/stakeholders/{s_low['id']}",
        json={"user_id": str(zara.id)},
    )
    assert bad_patch.status_code == 422

    # Clear name and set user_id cleanly -> 200
    switched = await ok(
        await async_client.patch(
            f"{BASE}/stakeholders/{s_low['id']}",
            json={"user_id": str(aaron.id), "name": None, "influence": "medium"},
        )
    )
    assert switched["user_id"] == str(aaron.id)
    assert switched["name"] is None
    assert switched["influence"] == "medium"

    # Delete removes row
    del_res = await async_client.delete(f"{BASE}/stakeholders/{s_med_z['id']}")
    assert del_res.status_code == 204


async def test_stakeholders_and_lessons_respect_project_view_across_routes(async_client, act_as):  # noqa: F811
    mgr_a = uuid.uuid4()
    mgr_b = uuid.uuid4()

    proj_a = await create_project(async_client, name="Visible Project", manager_user_id=str(mgr_a))
    proj_b = await create_project(async_client, name="Hidden Project", manager_user_id=str(mgr_b))

    s_b = await ok(
        await async_client.post(f"{BASE}/work-units/{proj_b['id']}/stakeholders", json={"name": "Secret"}), 201
    )
    l_a = await ok(
        await async_client.post(
            f"{BASE}/work-units/{proj_a['id']}/lessons",
            json={
                "title": "Early kickoff helped",
                "what_happened": "Aligned stakeholders day one",
                "what_to_do_next_time": "Always run kickoff workshop",
            },
        ),
        201,
    )
    l_b = await ok(
        await async_client.post(
            f"{BASE}/work-units/{proj_b['id']}/lessons",
            json={
                "title": "Hidden project lesson",
                "what_happened": "Secret issue",
                "what_to_do_next_time": "Secret fix",
            },
        ),
        201,
    )

    caller = act_as(_own_actor(mgr_a, permissions.WORK_UNIT_READ, permissions.WORK_UNIT_WRITE))

    # Visible project succeeds
    assert (await caller.get(f"{BASE}/work-units/{proj_a['id']}/stakeholders")).status_code == 200
    assert (await caller.get(f"{BASE}/work-units/{proj_a['id']}/lessons")).status_code == 200

    # Project outside view returns 404 everywhere
    assert (await caller.get(f"{BASE}/work-units/{proj_b['id']}/stakeholders")).status_code == 404
    assert (await caller.post(f"{BASE}/work-units/{proj_b['id']}/stakeholders", json={"name": "X"})).status_code == 404
    assert (await caller.patch(f"{BASE}/stakeholders/{s_b['id']}", json={"role": "Y"})).status_code == 404
    assert (await caller.delete(f"{BASE}/stakeholders/{s_b['id']}")).status_code == 404
    assert (await caller.get(f"{BASE}/work-units/{proj_b['id']}/lessons")).status_code == 404
    assert (
        await caller.post(
            f"{BASE}/work-units/{proj_b['id']}/lessons",
            json={"title": "X", "what_happened": "X", "what_to_do_next_time": "X"},
        )
    ).status_code == 404
    assert (await caller.patch(f"{BASE}/lessons/{l_b['id']}", json={"title": "Updated"})).status_code == 404
    assert (await caller.delete(f"{BASE}/lessons/{l_b['id']}")).status_code == 404

    # Library excludes hidden project's lesson even when filtered by work_unit_id
    lib = await ok(await caller.get(f"{BASE}/lessons"))
    assert [row["id"] for row in lib["data"]] == [l_a["id"]]

    lib_b = await ok(await caller.get(f"{BASE}/lessons", params={"work_unit_id": proj_b["id"]}))
    assert lib_b["data"] == []


async def test_lessons_edit_delete_d11_author_or_manager_rule(async_client, db_session, act_as):  # noqa: F811
    manager_id = uuid.uuid4()
    author_id = uuid.uuid4()
    other_member_id = uuid.uuid4()

    proj = await create_project(async_client, name="Managed Project", manager_user_id=str(manager_id))
    # Give all three users access via team membership
    await ok(
        await async_client.put(
            f"{BASE}/work-units/{proj['id']}/members",
            headers=if_match(proj),
            json={
                "members": [
                    {"user_id": str(author_id), "member_role": "member"},
                    {"user_id": str(other_member_id), "member_role": "member"},
                ]
            },
        )
    )

    author_actor = Actor(
        user_id=author_id,
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Author",
        permissions=frozenset({permissions.WORK_UNIT_READ, permissions.WORK_UNIT_WRITE}),
    )
    other_actor = Actor(
        user_id=other_member_id,
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Other",
        permissions=frozenset({permissions.WORK_UNIT_READ, permissions.WORK_UNIT_WRITE}),
    )
    mgr_actor = Actor(
        user_id=manager_id,
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Manager",
        permissions=frozenset({permissions.WORK_UNIT_READ, permissions.WORK_UNIT_WRITE}),
    )

    lesson_res = await ok(
        await act_as(author_actor).post(
            f"{BASE}/work-units/{proj['id']}/lessons",
            json={
                "title": "Clarify scope early",
                "what_happened": "Ambiguous deliverable specs",
                "what_to_do_next_time": "Sign off wireframe list",
                "category": "scope",
                "kind": "to_improve",
                "tags": ["Scope", " Sign-off ", "scope"],
            },
        ),
        201,
    )
    assert lesson_res["tags"] == ["scope", "sign-off"]

    # Third party with work_unit.write (neither author nor project manager) -> 403
    denied_patch = await act_as(other_actor).patch(f"{BASE}/lessons/{lesson_res['id']}", json={"title": "Hijacked"})
    assert denied_patch.status_code == 403
    denied_del = await act_as(other_actor).delete(f"{BASE}/lessons/{lesson_res['id']}")
    assert denied_del.status_code == 403

    # Author edits successfully
    edited_by_author = await ok(
        await act_as(author_actor).patch(f"{BASE}/lessons/{lesson_res['id']}", json={"title": "Scope signoff early"})
    )
    assert edited_by_author["title"] == "Scope signoff early"

    # Project manager edits and deletes another author's lesson
    edited_by_mgr = await ok(
        await act_as(mgr_actor).patch(f"{BASE}/lessons/{lesson_res['id']}", json={"kind": "went_well"})
    )
    assert edited_by_mgr["kind"] == "went_well"
    assert (await act_as(mgr_actor).delete(f"{BASE}/lessons/{lesson_res['id']}")).status_code == 204


async def test_lessons_at_closure_and_library_search_filters_and_pagination(async_client, db_session, people):
    proj = await create_project(async_client, name="Closure Project")

    # Passing lessons on non-closed status transitions is rejected (422)
    bad_transition = await async_client.post(
        f"{BASE}/work-units/{proj['id']}/status",
        headers=if_match(proj),
        json={
            "to_status": "active",
            "reason": "Kickoff",
            "lessons": [
                {
                    "title": "Premature",
                    "what_happened": "Too early",
                    "what_to_do_next_time": "Wait for closure",
                }
            ],
        },
    )
    assert bad_transition.status_code == 422

    # Move draft -> active -> completed -> closed with two lessons
    proj = await ok(
        await async_client.post(
            f"{BASE}/work-units/{proj['id']}/status",
            headers=if_match(proj),
            json={"to_status": "active", "reason": "Start"},
        )
    )
    proj = await ok(
        await async_client.post(
            f"{BASE}/work-units/{proj['id']}/status",
            headers=if_match(proj),
            json={"to_status": "completed", "reason": "All delivered"},
        )
    )
    closed = await ok(
        await async_client.post(
            f"{BASE}/work-units/{proj['id']}/status",
            headers=if_match(proj),
            json={
                "to_status": "closed",
                "reason": "Signed off by client",
                "lessons": [
                    {
                        "title": "Automated smoke tests saved time",
                        "what_happened": "Caught regression before UAT",
                        "what_to_do_next_time": "Add API smoke tests in week 1",
                        "category": "quality",
                        "kind": "went_well",
                        "tags": ["api", "qa"],
                    },
                    {
                        "title": "Rapid API spec changes caused rework",
                        "what_happened": "Endpoints changed twice during build",
                        "what_to_do_next_time": "Freeze contract before sprint 2",
                        "category": "technical",
                        "kind": "to_improve",
                        "tags": ["rapid", "backend"],
                    },
                ],
            },
        )
    )
    assert closed["status"] == "closed"

    closure_row = (await db_session.execute(select(Closure).where(Closure.work_unit_id == uuid.UUID(proj["id"])))).scalar_one()
    assert closure_row.summary == "Signed off by client"

    # Also add a third lesson with distinct timestamp for ordering & pagination check
    proj2 = await create_project(async_client, name="Other Project")
    third = await ok(
        await async_client.post(
            f"{BASE}/work-units/{proj2['id']}/lessons",
            json={
                "title": "Weekly client demo kept trust high",
                "what_happened": "Stakeholders gave feedback every Friday",
                "what_to_do_next_time": "Schedule Friday demo recurring invite",
                "category": "customer",
                "kind": "went_well",
                "tags": ["demo", "api"],
            },
        ),
        201,
    )

    # Search q across what_to_do_next_time / what_happened / title in SQL
    search_res = await ok(await async_client.get(f"{BASE}/lessons", params={"q": "REGRESSION"}))
    assert [row["title"] for row in search_res["data"]] == ["Automated smoke tests saved time"]
    assert search_res["data"][0]["work_unit_code"] == proj["code"]
    assert search_res["data"][0]["work_unit_name"] == "Closure Project"

    # Tag exact match ("api" does NOT match "rapid")
    tag_res = await ok(await async_client.get(f"{BASE}/lessons", params={"tag": "api"}))
    assert len(tag_res["data"]) == 2
    assert all("api" in row["tags"] for row in tag_res["data"])

    # Kind + category filter
    cat_res = await ok(
        await async_client.get(f"{BASE}/lessons", params={"category": "technical", "kind": "to_improve"})
    )
    assert len(cat_res["data"]) == 1
    assert cat_res["data"][0]["work_unit_id"] == proj["id"]

    # Cursor pagination with limit=2 across all 3 lessons
    p1 = await ok(await async_client.get(f"{BASE}/lessons", params={"limit": 2}))
    assert len(p1["data"]) == 2
    assert p1["page"]["has_more"] is True
    assert p1["page"]["next_cursor"] is not None

    p2 = await ok(await async_client.get(f"{BASE}/lessons", params={"limit": 2, "cursor": p1["page"]["next_cursor"]}))
    assert len(p2["data"]) == 1
    assert p2["page"]["has_more"] is False
    seen_ids = {r["id"] for r in [*p1["data"], *p2["data"]]}
    assert len(seen_ids) == 3
    assert third["id"] in seen_ids

    # Adjust timestamps cleanly check newest-first sorting on project endpoint
    lessons = (
        await db_session.execute(select(WorkUnitLesson).where(WorkUnitLesson.work_unit_id == uuid.UUID(proj["id"])))
    ).scalars().all()
    lessons[0].recorded_at = datetime.now(timezone.utc) - timedelta(days=5)
    lessons[1].recorded_at = datetime.now(timezone.utc) - timedelta(days=1)
    await db_session.commit()

    proj_lessons = await ok(await async_client.get(f"{BASE}/work-units/{proj['id']}/lessons"))
    assert proj_lessons[0]["id"] == str(lessons[1].id)
    assert proj_lessons[1]["id"] == str(lessons[0].id)


async def test_project_deletion_counts_and_removes_stakeholders_and_lessons(
    async_client, db_session, fake_subject_cleanup
):
    proj = await create_project(async_client, name="Purge Target")
    wu_id = uuid.UUID(proj["id"])

    await ok(await async_client.post(f"{BASE}/work-units/{wu_id}/stakeholders", json={"name": "External S1"}), 201)
    await ok(await async_client.post(f"{BASE}/work-units/{wu_id}/stakeholders", json={"name": "External S2"}), 201)
    await ok(
        await async_client.post(
            f"{BASE}/work-units/{wu_id}/lessons",
            json={"title": "L1", "what_happened": "W1", "what_to_do_next_time": "N1"},
        ),
        201,
    )

    impact = await ok(await async_client.get(f"{BASE}/work-units/{wu_id}/deletion-impact"))
    deletes = {r["kind"]: r["count"] for r in impact["deletes"]}
    assert deletes["stakeholders"] == 2
    assert deletes["lessons"] == 1

    del_res = await async_client.delete(f"{BASE}/work-units/{wu_id}")
    assert del_res.status_code == 204, del_res.text

    assert (
        await db_session.execute(select(WorkUnitStakeholder).where(WorkUnitStakeholder.work_unit_id == wu_id))
    ).scalars().all() == []
    assert (
        await db_session.execute(select(WorkUnitLesson).where(WorkUnitLesson.work_unit_id == wu_id))
    ).scalars().all() == []
