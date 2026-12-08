"""
Role changes through Approvals (gap plan C4.5, C9): People plans the steps and names each one's
approvers in the request it raises; Approvals decides who may decide; People mirrors the decision on
its steps. Changes requested before keep People's own rules; delegations are Approvals'.
"""
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from models.role_change import RoleChange, RoleChangeDelegation
from tests.conftest import TEST_ORG_ID, TEST_USER_ID
from tests.test_role_change_approvals import DELEGATE, HEAD_A, UNIT_A, UNIT_B, HEAD_B, FINANCE, decide, new_post
from tests.test_role_changes import APPROVER_ID, act_as, make_worker, request, set_salary


@pytest.mark.asyncio
async def test_a_request_names_each_planned_step_for_approvals(async_client, identity, control):
    identity.heads = {UNIT_A: HEAD_A, UNIT_B: HEAD_B}
    await async_client.put("/v1/role-change-approvers/finance", json={"user_ids": [str(TEST_USER_ID)]})
    worker_id = await make_worker(async_client, unit_id=str(UNIT_A))
    await set_salary(async_client, worker_id)
    change = await new_post(async_client, worker_id, new_monthly_allowance=5000)

    raised = control.raised[-1]
    assert change["approval_request_id"] == str(raised["id"])
    assert (raised["subject_type"], raised["request_type"], raised["subject_id"]) == ("people.role_change", "role_change", uuid.UUID(change["id"]))
    assert raised["title"].startswith("New post: Role Change")
    context = raised["context"]
    assert context["home_head_user_ids"] == [str(HEAD_A)] and context["post_head_user_ids"] == [str(HEAD_B)]
    assert context["hr_head_user_ids"] == [] and context["access_user_ids"] == []
    assert set(context["no_approve_user_ids"]) == {str(TEST_USER_ID)}
    # The requester is the only finance approver: People's step is open to the pool, and Approvals is
    # still told who it was meant for, so it opens the step rather than skipping it.
    if change["steps"][-1]["kind"] == "finance":
        assert change["steps"][-1]["open_to_pool"] is True and context["finance_user_ids"] == [str(TEST_USER_ID)]
    assert len(raised["steps"]) == len(change["steps"])


@pytest.mark.asyncio
async def test_nothing_is_saved_when_approvals_cannot_be_reached(async_client, db_session, control):
    worker_id = await make_worker(async_client)
    control.down = True
    res = await request(async_client, worker_id, new_designation="Senior Engineer")
    assert res.status_code == 503 and res.json()["code"] == "APPROVALS_UNAVAILABLE"
    assert (await db_session.execute(select(func.count()).select_from(RoleChange))).scalar_one() == 0

    control.down = False
    change = (await request(async_client, worker_id, new_designation="Senior Engineer")).json()
    control.down = True
    refused = await decide(async_client, change["id"], APPROVER_ID)
    assert refused.status_code == 503
    shown = (await async_client.get(f"/v1/workers/{worker_id}/role-changes")).json()["data"][0]
    assert shown["status"] == "pending" and shown["steps"][0]["status"] == "active"


@pytest.mark.asyncio
async def test_cancelling_a_waiting_change_withdraws_its_request(async_client, control):
    worker_id = await make_worker(async_client)
    change = (await request(async_client, worker_id, new_designation="Senior Engineer")).json()
    control.down = True
    assert (await async_client.post(f"/v1/role-changes/{change['id']}/cancel")).status_code == 503
    control.down = False
    cancelled = (await async_client.post(f"/v1/role-changes/{change['id']}/cancel")).json()
    assert cancelled["status"] == "cancelled"
    assert control.requests[uuid.UUID(change["approval_request_id"])]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_decisions_are_recorded_in_approvals_and_mirrored_on_the_steps(async_client, identity, control):
    identity.heads = {UNIT_A: HEAD_A, UNIT_B: HEAD_B}
    worker_id = await make_worker(async_client, unit_id=str(UNIT_A))
    change = await new_post(async_client, worker_id)
    await decide(async_client, change["id"], APPROVER_ID)
    rejected = (await decide(async_client, change["id"], HEAD_A, "reject", note="Not now")).json()

    assert [(d["actor"], d["decision"]) for d in control.decisions] == [(APPROVER_ID, "approve"), (HEAD_A, "reject")]
    assert control.decisions[-1]["comment"] == "Not now"
    assert rejected["status"] == "rejected" and [s["status"] for s in rejected["steps"]] == ["approved", "rejected", "skipped"]
    assert rejected["steps"][1]["decided_by"] == str(HEAD_A)


@pytest.mark.asyncio
async def test_a_change_requested_before_finishes_under_peoples_rules(async_client, db_session, control):
    worker_id = await make_worker(async_client)
    change = (await request(async_client, worker_id, new_designation="Senior Engineer")).json()
    older = await db_session.get(RoleChange, uuid.UUID(change["id"]))
    older.approval_request_id = None
    await db_session.flush()

    done = (await decide(async_client, change["id"], APPROVER_ID)).json()
    assert done["status"] == "applied" and control.decisions == []


@pytest.mark.asyncio
async def test_delegations_are_made_in_approvals_for_whole_local_days(async_client, db_session, identity, control):
    identity.timezones = {TEST_ORG_ID: "Asia/Kolkata"}
    act_as(HEAD_A)
    body = {"to_user_id": str(DELEGATE), "valid_from": "2026-12-10", "valid_to": "2026-12-12", "reason": " Away "}
    made = await async_client.post("/v1/role-change-delegations", json=body)
    assert made.status_code == 201, made.text
    assert {k: made.json()[k] for k in ("valid_from", "valid_to", "reason")} == {
        "valid_from": "2026-12-10", "valid_to": "2026-12-12", "reason": "Away"
    }
    kept = control.delegations[uuid.UUID(made.json()["id"])]
    # Midnight in India is 18:30 UTC the day before; the end is the midnight after the last day.
    assert kept.valid_from == datetime(2026, 12, 9, 18, 30, tzinfo=timezone.utc)
    assert kept.valid_to == datetime(2026, 12, 12, 18, 30, tzinfo=timezone.utc)
    assert kept.request_types == ["role_change"]

    one_day = await async_client.post("/v1/role-change-delegations", json={**body, "valid_from": "2026-12-20", "valid_to": "2026-12-20"})
    assert one_day.json()["valid_to"] == "2026-12-20"
    assert (await async_client.post("/v1/role-change-delegations", json=body)).json()["code"] == "DELEGATION_OVERLAP"
    assert (await async_client.post("/v1/role-change-delegations", json={**body, "to_user_id": str(HEAD_A)})).status_code == 422
    assert (await async_client.post("/v1/role-change-delegations", json={**body, "valid_to": "2026-12-01"})).status_code == 422

    # One made in People before is listed with them, and can be ended here too
    older = RoleChangeDelegation(
        organization_id=TEST_ORG_ID, from_user_id=HEAD_A, to_user_id=FINANCE, valid_from=date(2026, 1, 1), valid_to=date(2026, 1, 5)
    )
    db_session.add(older)
    await db_session.flush()
    listed = (await async_client.get("/v1/role-change-delegations")).json()["data"]
    assert [row["valid_from"] for row in listed] == ["2026-12-20", "2026-12-10", "2026-01-01"]

    assert (await async_client.delete(f"/v1/role-change-delegations/{older.id}")).status_code == 204
    assert (await async_client.delete(f"/v1/role-change-delegations/{made.json()['id']}")).status_code == 204
    assert (await async_client.delete(f"/v1/role-change-delegations/{made.json()['id']}")).status_code == 404
    act_as(DELEGATE)
    assert (await async_client.delete(f"/v1/role-change-delegations/{one_day.json()['id']}")).status_code == 404  # not theirs
    assert len(control.delegations) == 1


@pytest.mark.asyncio
async def test_a_delegate_in_approvals_decides_and_the_step_shows_for_whom(async_client, identity, control):
    identity.heads = {UNIT_A: HEAD_A}
    worker_id = await make_worker(async_client, unit_id=str(UNIT_A))
    change = await new_post(async_client, worker_id, new_unit_id=str(UNIT_A))
    await decide(async_client, change["id"], APPROVER_ID)

    act_as(HEAD_A)
    today = date.today()
    week = {"to_user_id": str(DELEGATE), "valid_from": (today - timedelta(days=1)).isoformat(), "valid_to": (today + timedelta(days=1)).isoformat()}
    assert (await async_client.post("/v1/role-change-delegations", json=week)).status_code == 201
    done = (await decide(async_client, change["id"], DELEGATE)).json()
    assert done["status"] == "applied"
    assert (done["steps"][1]["decided_by"], done["steps"][1]["acted_for"]) == (str(DELEGATE), str(HEAD_A))
