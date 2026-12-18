"""Standing committees, membership lifecycles, and committee-linked meetings."""
from datetime import date, datetime, timedelta, timezone
import uuid

import pytest

import permissions
from tests.conftest import BASE, TEST_ORG_ID
from tests.helpers import ok

pytestmark = pytest.mark.asyncio


def _today_ist() -> date:
    return (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).date()


async def test_committee_crud_code_uniqueness_and_cursor_pagination(async_client, identity):
    chair, sec, member = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    identity.names[chair] = "Chair One"
    identity.names[sec] = "Sec One"
    identity.names[member] = "Mem One"

    created = await ok(
        await async_client.post(
            f"{BASE}/committees",
            json={
                "code": "EXEC",
                "name": "Executive Committee",
                "mandate": "Weekly operating cadence",
                "kind": "management",
                "meeting_frequency": "Weekly",
                "chair_user_id": str(chair),
                "secretary_user_id": str(sec),
            },
        ),
        201,
    )
    assert created["code"] == "EXEC"
    assert created["status"] == "active"
    assert created["version"] == 1
    assert created["chair"] == {"id": str(chair), "name": "Chair One", "avatar_url": None}
    assert created["secretary"] == {"id": str(sec), "name": "Sec One", "avatar_url": None}
    assert created["member_count"] == 2
    assert {m["role"] for m in created["members"]} == {"chair", "secretary"}

    # Duplicate code in the same org -> 409 COMMITTEE_CODE_TAKEN
    dup = await async_client.post(f"{BASE}/committees", json={"code": "EXEC", "name": "Dup"})
    assert dup.status_code == 409
    assert dup.json()["detail"]["code"] == "COMMITTEE_CODE_TAKEN"

    # Same code in another org is allowed
    other_org = str(uuid.uuid4())
    await ok(
        await async_client.post(
            f"{BASE}/committees",
            json={"code": "EXEC", "name": "Other Org Exec"},
            headers={"X-Organization-Id": other_org},
        ),
        201,
    )

    # Second committee for pagination & search
    audit = await ok(
        await async_client.post(
            f"{BASE}/committees",
            json={"code": "AUDIT", "name": "Audit & Risk Committee", "kind": "audit"},
        ),
        201,
    )
    await ok(
        await async_client.post(
            f"{BASE}/committees/{audit['id']}/members",
            json={"user_id": str(member), "role": "member"},
        ),
        201,
    )

    page1 = await ok(await async_client.get(f"{BASE}/committees", params={"limit": 1}))
    assert len(page1["data"]) == 1 and page1["page"]["has_more"] is True
    page2 = await ok(
        await async_client.get(f"{BASE}/committees", params={"limit": 1, "cursor": page1["page"]["next_cursor"]})
    )
    assert len(page2["data"]) == 1 and page2["page"]["has_more"] is False
    assert {page1["data"][0]["id"], page2["data"][0]["id"]} == {created["id"], audit["id"]}

    searched = await ok(await async_client.get(f"{BASE}/committees", params={"q": "Risk"}))
    assert [c["code"] for c in searched["data"]] == ["AUDIT"]


async def test_committee_code_is_assigned_when_left_out(async_client):
    # A hand-typed COM- code counts: the next one follows the highest in use.
    typed = await async_client.post(f"{BASE}/committees", json={"code": "COM-0005", "name": "Typed"})
    assert typed.status_code == 201, typed.text

    codes = []
    for body in ({"name": "No code"}, {"code": "  ", "name": "Blank"}, {"code": None, "name": "Null"}):
        res = await async_client.post(f"{BASE}/committees", json=body)
        assert res.status_code == 201, res.text
        codes.append(res.json()["code"])
    assert codes == ["COM-0006", "COM-0007", "COM-0008"]


async def test_committee_members_rules_past_visibility_and_delete(async_client, identity):
    today = _today_ist()
    yesterday = (today - timedelta(days=1)).isoformat()
    tomorrow = (today + timedelta(days=1)).isoformat()
    next_week = (today + timedelta(days=7)).isoformat()

    u1, u2, u3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    committee = await ok(
        await async_client.post(
            f"{BASE}/committees",
            json={"code": "FIN", "name": "Finance Committee", "kind": "management"},
        ),
        201,
    )
    cid = committee["id"]

    five_days_ago = (today - timedelta(days=5)).isoformat()
    # Add chair (started 5 days ago)
    m1 = await ok(
        await async_client.post(
            f"{BASE}/committees/{cid}/members",
            json={"user_id": str(u1), "role": "chair", "from_date": five_days_ago},
        ),
        201,
    )
    # Second current chair refused (409)
    res_chair = await async_client.post(
        f"{BASE}/committees/{cid}/members",
        json={"user_id": str(u2), "role": "chair"},
    )
    assert res_chair.status_code == 409

    # Same person cannot hold a second overlapping role
    res_same = await async_client.post(
        f"{BASE}/committees/{cid}/members",
        json={"user_id": str(u1), "role": "member"},
    )
    assert res_same.status_code == 409

    # Add secretary, then verify second current secretary refused (409)
    await ok(
        await async_client.post(
            f"{BASE}/committees/{cid}/members",
            json={"user_id": str(u2), "role": "secretary"},
        ),
        201,
    )
    res_sec = await async_client.post(
        f"{BASE}/committees/{cid}/members",
        json={"user_id": str(u3), "role": "secretary"},
    )
    assert res_sec.status_code == 409

    # Started membership cannot be deleted (409)
    del_started = await async_client.delete(f"{BASE}/committee-members/{m1['id']}")
    assert del_started.status_code == 409

    # Future membership can be deleted (204)
    future_mem = await ok(
        await async_client.post(
            f"{BASE}/committees/{cid}/members",
            json={"user_id": str(u3), "role": "member", "from_date": tomorrow, "to_date": next_week},
        ),
        201,
    )
    assert (await async_client.delete(f"{BASE}/committee-members/{future_mem['id']}")).status_code == 204

    # Past membership hidden by default, shown on ?include_past=true
    past_mem = await ok(
        await async_client.post(
            f"{BASE}/committees/{cid}/members",
            json={
                "user_id": str(u3),
                "role": "member",
                "from_date": (today - timedelta(days=10)).isoformat(),
                "to_date": yesterday,
            },
        ),
        201,
    )
    # Now u3 can be added again as current member since past_mem ended yesterday
    cur_mem = await ok(
        await async_client.post(
            f"{BASE}/committees/{cid}/members",
            json={"user_id": str(u3), "role": "member"},
        ),
        201,
    )
    # PATCH chair to end yesterday, then promote cur_mem to chair
    await ok(
        await async_client.patch(
            f"{BASE}/committee-members/{m1['id']}",
            json={"to_date": yesterday},
        )
    )
    promoted = await ok(
        await async_client.patch(
            f"{BASE}/committee-members/{cur_mem['id']}",
            json={"role": "chair"},
        )
    )
    assert promoted["role"] == "chair"

    default_detail = await ok(await async_client.get(f"{BASE}/committees/{cid}"))
    assert {m["id"] for m in default_detail["members"]} == {
        promoted["id"],
        next(m["id"] for m in default_detail["members"] if m["role"] == "secretary"),
    }
    assert past_mem["id"] not in {m["id"] for m in default_detail["members"]}

    with_past = await ok(await async_client.get(f"{BASE}/committees/{cid}", params={"include_past": "true"}))
    assert {m1["id"], past_mem["id"], promoted["id"]} <= {m["id"] for m in with_past["members"]}


async def test_committee_version_conflict_and_dissolve_ends_memberships(async_client):
    today = _today_ist()
    u1, u2 = uuid.uuid4(), uuid.uuid4()
    committee = await ok(
        await async_client.post(
            f"{BASE}/committees",
            json={"code": "BOARD", "name": "Board", "kind": "board", "chair_user_id": str(u1)},
        ),
        201,
    )
    cid = committee["id"]

    # Stale version -> 409
    stale = await async_client.patch(
        f"{BASE}/committees/{cid}",
        json={"version": 99, "name": "New Name"},
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "VERSION_CONFLICT"

    # Future unstarted membership is removed when dissolved; active membership ends today
    await ok(
        await async_client.post(
            f"{BASE}/committees/{cid}/members",
            json={"user_id": str(u2), "role": "member", "from_date": (today + timedelta(days=5)).isoformat()},
        ),
        201,
    )

    dissolved = await ok(
        await async_client.patch(
            f"{BASE}/committees/{cid}",
            json={"version": 1, "status": "dissolved"},
        )
    )
    assert dissolved["status"] == "dissolved"
    assert dissolved["version"] == 2
    assert len(dissolved["members"]) == 1
    assert dissolved["members"][0]["to_date"] == today.isoformat()

    # Cannot add members to a dissolved committee
    res = await async_client.post(
        f"{BASE}/committees/{cid}/members",
        json={"user_id": str(uuid.uuid4()), "role": "member"},
    )
    assert res.status_code == 409
    assert res.json()["detail"]["code"] == "COMMITTEE_DISSOLVED"

    # Filter by status
    active_only = await ok(await async_client.get(f"{BASE}/committees", params={"status": "active"}))
    assert active_only["data"] == []
    dissolved_only = await ok(await async_client.get(f"{BASE}/committees", params={"status": "dissolved"}))
    assert [c["id"] for c in dissolved_only["data"]] == [cid]


async def test_meeting_linked_to_committee_validates_same_company_and_filters(async_client, client_as):
    chair, sec, organizer = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    committee = await ok(
        await async_client.post(
            f"{BASE}/committees",
            json={
                "code": "STEER",
                "name": "Steering Committee",
                "chair_user_id": str(chair),
                "secretary_user_id": str(sec),
            },
        ),
        201,
    )
    other_org_committee = await ok(
        await async_client.post(
            f"{BASE}/committees",
            json={"code": "STEER", "name": "Other Co Committee"},
            headers={"X-Organization-Id": str(uuid.uuid4())},
        ),
        201,
    )

    org_client = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    starts = "2030-05-01T10:00:00+00:00"
    ends = "2030-05-01T11:00:00+00:00"

    # Committee of another company -> 422
    bad = await org_client.post(
        f"{BASE}/meetings",
        json={
            "title": "Cross-org",
            "kind": "board",
            "starts_at": starts,
            "ends_at": ends,
            "chair_user_id": str(chair),
            "related_type": "management.committee",
            "related_id": other_org_committee["id"],
        },
    )
    assert bad.status_code == 422
    assert bad.json()["detail"]["code"] == "COMMITTEE_NOT_FOUND"

    # Same-company committee -> 201 and filterable via GET /meetings?related_type&related_id
    created = await ok(
        await org_client.post(
            f"{BASE}/meetings",
            json={
                "title": "Q2 Steering Review",
                "kind": "board",
                "starts_at": starts,
                "ends_at": ends,
                "chair_user_id": str(chair),
                "minute_taker_user_id": str(sec),
                "related_type": "management.committee",
                "related_id": committee["id"],
            },
        ),
        201,
    )
    assert created["related_type"] == "management.committee"
    assert created["related_id"] == committee["id"]

    listed = await ok(
        await org_client.get(
            f"{BASE}/meetings",
            params={"related_type": "management.committee", "related_id": committee["id"]},
        )
    )
    assert [m["id"] for m in listed["data"]] == [created["id"]]

    # PATCH to another org's committee is also refused
    bad_patch = await org_client.patch(
        f"{BASE}/meetings/{created['id']}",
        json={"related_type": "management.committee", "related_id": other_org_committee["id"]},
    )
    assert bad_patch.status_code == 422
