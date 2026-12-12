"""Meetings, attendees, agenda, visibility, and lifecycle."""
from datetime import datetime, timedelta, timezone
import uuid

import pytest

import permissions
from models.meeting import Meeting, MeetingAgendaItem
from tests.conftest import BASE, TEST_USER_ID
from tests.helpers import ok

pytestmark = pytest.mark.asyncio


def _meeting_payload(
    chair: uuid.UUID,
    minute_taker: uuid.UUID | None = None,
    *,
    title: str = "Weekly Delivery Sync",
    kind: str = "internal",
    starts_at: datetime | None = None,
    duration_hours: int = 1,
    attendees: list[dict] | None = None,
    agenda: list[dict] | None = None,
    **extra,
) -> dict:
    start = starts_at or (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0)
    end = start + timedelta(hours=duration_hours)
    body: dict = {
        "title": title,
        "kind": kind,
        "starts_at": start.isoformat(),
        "ends_at": end.isoformat(),
        "chair_user_id": str(chair),
        "attendees": attendees if attendees is not None else [],
        "agenda": agenda if agenda is not None else [],
        **extra,
    }
    if minute_taker is not None:
        body["minute_taker_user_id"] = str(minute_taker)
    return body


async def test_create_list_get_update_and_cancel_meeting(async_client, client_as, identity):
    organizer, chair, taker, guest_user = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    identity.names.update({
        organizer: "Olivia Organizer",
        chair: "Charlie Chair",
        taker: "Mina Minute",
        guest_user: "Alex Member",
    })

    writer = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    created = await ok(
        await writer.post(
            f"{BASE}/meetings",
            json=_meeting_payload(
                chair,
                taker,
                location="Board Room A",
                purpose="Review Q1 milestones",
                attendees=[
                    {"user_id": str(guest_user)},
                    {"external_name": "Client Guest", "external_email": "Guest@Client.com", "external_company": "Acme"},
                ],
                agenda=[
                    {"title": "Status update", "presenter_user_id": str(chair), "duration_minutes": 15, "standing": True},
                    {"title": "Risks", "duration_minutes": 20},
                ],
            ),
        ),
        201,
    )
    year = datetime.now(timezone.utc).year
    assert created["code"] == f"MTG-{year}-0001"
    assert created["status"] == "scheduled"
    assert created["chair"] == {"id": str(chair), "name": "Charlie Chair", "avatar_url": None}
    assert created["minute_taker"] == {"id": str(taker), "name": "Mina Minute", "avatar_url": None}
    assert created["organizer"] == {"id": str(organizer), "name": "Olivia Organizer", "avatar_url": None}
    roles = {a.get("user_id") or a.get("external_email"): a["role"] for a in created["attendees"]}
    assert roles[str(chair)] == "chair"
    assert roles[str(taker)] == "minute_taker"
    assert roles[str(guest_user)] == "member"
    assert roles["guest@client.com"] == "guest"
    assert [item["position"] for item in created["agenda"]] == [1, 2]

    # Sequential code increments per organization
    second = await ok(await writer.post(f"{BASE}/meetings", json=_meeting_payload(organizer, title="Second")), 201)
    assert second["code"] == f"MTG-{year}-0002"

    # Organizer sees both in list
    listed = await ok(await writer.get(f"{BASE}/meetings"))
    assert {row["id"] for row in listed["data"]} == {created["id"], second["id"]}

    # Chair can edit details while organizer is not the only editor
    chair_client = client_as(chair, permissions.MEETING_READ, permissions.MEETING_WRITE)
    updated = await ok(
        await chair_client.patch(
            f"{BASE}/meetings/{created['id']}",
            json={"location": "Room B", "title": "Updated Sync"},
        )
    )
    assert updated["location"] == "Room B" and updated["title"] == "Updated Sync"

    # Chair cannot cancel (only organizer or manage)
    res = await chair_client.post(f"{BASE}/meetings/{created['id']}/cancel", json={"reason": "Moved"})
    assert res.status_code == 403

    # Organizer cancels
    cancelled = await ok(await writer.post(f"{BASE}/meetings/{created['id']}/cancel", json={"reason": "Rescheduled"}))
    assert cancelled["status"] == "cancelled" and cancelled["cancel_reason"] == "Rescheduled"

    # Cancelled meetings are read-only
    res = await writer.patch(f"{BASE}/meetings/{created['id']}", json={"title": "Too late"})
    assert res.status_code == 409 and res.json()["detail"]["code"] == "MEETING_CANCELLED"
    res = await writer.post(f"{BASE}/meetings/{created['id']}/cancel", json={"reason": "Again"})
    assert res.status_code == 409 and res.json()["detail"]["code"] == "MEETING_CANCELLED"


async def test_visibility_and_tenancy_rules(async_client, client_as):
    organizer, chair, member, outsider = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    writer = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    meeting = await ok(
        await writer.post(
            f"{BASE}/meetings",
            json=_meeting_payload(chair, attendees=[{"user_id": str(member)}]),
        ),
        201,
    )

    # Non-participant with meeting.read (or write) gets 404 on every endpoint and sees nothing in list
    outsider_client = client_as(outsider, permissions.MEETING_READ, permissions.MEETING_WRITE)
    assert (await ok(await outsider_client.get(f"{BASE}/meetings")))["data"] == []
    assert (await outsider_client.get(f"{BASE}/meetings/{meeting['id']}")).status_code == 404
    assert (await outsider_client.patch(f"{BASE}/meetings/{meeting['id']}", json={"title": "X"})).status_code == 404
    assert (await outsider_client.post(f"{BASE}/meetings/{meeting['id']}/cancel", json={})).status_code == 404
    assert (await outsider_client.put(f"{BASE}/meetings/{meeting['id']}/attendees", json={"attendees": []})).status_code == 404
    assert (await outsider_client.put(f"{BASE}/meetings/{meeting['id']}/agenda", json={"items": []})).status_code == 404

    # Plain attendee can read, cannot edit
    member_client = client_as(member, permissions.MEETING_READ, permissions.MEETING_WRITE)
    assert (await member_client.get(f"{BASE}/meetings/{meeting['id']}")).status_code == 200
    assert (await member_client.patch(f"{BASE}/meetings/{meeting['id']}", json={"title": "No"})).status_code == 403
    assert (await member_client.put(f"{BASE}/meetings/{meeting['id']}/agenda", json={"items": []})).status_code == 403

    # meeting.manage sees and edits every meeting in the org (even without meeting.read)
    manager_client = client_as(outsider, permissions.MEETING_MANAGE)
    listed = await ok(await manager_client.get(f"{BASE}/meetings"))
    assert [row["id"] for row in listed["data"]] == [meeting["id"]]
    edited = await ok(await manager_client.patch(f"{BASE}/meetings/{meeting['id']}", json={"title": "Manager Edit"}))
    assert edited["title"] == "Manager Edit"

    # Another organization answers 404 (never 403), even for a superuser admin
    other_org = {"X-Organization-Id": str(uuid.uuid4())}
    assert (await async_client.get(f"{BASE}/meetings/{meeting['id']}", headers=other_org)).status_code == 404
    assert (await ok(await async_client.get(f"{BASE}/meetings", headers=other_org)))["data"] == []


async def test_external_guest_validation(client_as):
    organizer = uuid.uuid4()
    writer = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)

    # Invalid email format
    bad_email = await writer.post(
        f"{BASE}/meetings",
        json=_meeting_payload(organizer, attendees=[{"external_name": "Bad", "external_email": "not-an-email"}]),
    )
    assert bad_email.status_code == 422

    # Both user_id and external_email
    both = await writer.post(
        f"{BASE}/meetings",
        json=_meeting_payload(
            organizer,
            attendees=[{"user_id": str(uuid.uuid4()), "external_email": "guest@example.com"}],
        ),
    )
    assert both.status_code == 422

    # Neither user_id nor external_email
    neither = await writer.post(
        f"{BASE}/meetings",
        json=_meeting_payload(organizer, attendees=[{"external_name": "No Email"}]),
    )
    assert neither.status_code == 422

    # Duplicate guest email (case-insensitive)
    dup = await writer.post(
        f"{BASE}/meetings",
        json=_meeting_payload(
            organizer,
            attendees=[
                {"external_name": "One", "external_email": "guest@example.com"},
                {"external_name": "Two", "external_email": "GUEST@example.com"},
            ],
        ),
    )
    assert dup.status_code == 422


async def test_agenda_reorder_and_attendees_update_preserve_state(client_as, db_session):
    organizer, chair, taker, member = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    writer = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)

    meeting = await ok(
        await writer.post(
            f"{BASE}/meetings",
            json=_meeting_payload(
                chair,
                taker,
                agenda=[
                    {"title": "First"},
                    {"title": "Second", "standing": True},
                    {"title": "Third"},
                ],
            ),
        ),
        201,
    )
    first_id, second_id, third_id = (item["id"] for item in meeting["agenda"])

    # Simulate existing proceedings on the second item to confirm reorder keeps it
    row = await db_session.get(MeetingAgendaItem, uuid.UUID(second_id))
    assert row is not None
    row.proceedings = "Discussed standing topic."
    await db_session.commit()

    # Reorder (Second -> 1, First -> 2), drop Third, add Fourth
    reordered = await ok(
        await writer.put(
            f"{BASE}/meetings/{meeting['id']}/agenda",
            json={
                "items": [
                    {"id": second_id, "title": "Second (renamed)", "standing": True},
                    {"id": first_id, "title": "First"},
                    {"title": "Fourth", "duration_minutes": 10},
                ]
            },
        )
    )
    assert [(i["title"], i["position"], i["proceedings"]) for i in reordered["agenda"]] == [
        ("Second (renamed)", 1, "Discussed standing topic."),
        ("First", 2, None),
        ("Fourth", 3, None),
    ]
    assert reordered["agenda"][0]["id"] == second_id
    assert third_id not in {i["id"] for i in reordered["agenda"]}

    # Updating attendees keeps chair and minute-taker synced and adds member + guest
    updated_att = await ok(
        await writer.put(
            f"{BASE}/meetings/{meeting['id']}/attendees",
            json={
                "attendees": [
                    {"user_id": str(member)},
                    {"external_name": "Vendor", "external_email": "vendor@example.com"},
                ]
            },
        )
    )
    by_key = {a.get("user_id") or a.get("external_email"): a["role"] for a in updated_att["attendees"]}
    assert by_key == {
        str(chair): "chair",
        str(taker): "minute_taker",
        str(member): "member",
        "vendor@example.com": "guest",
    }

    # Changing chair via PATCH updates attendee roles cleanly
    new_chair = uuid.uuid4()
    rechaired = await ok(
        await writer.patch(f"{BASE}/meetings/{meeting['id']}", json={"chair_user_id": str(new_chair)})
    )
    roles_after = {a.get("user_id") or a.get("external_email"): a["role"] for a in rechaired["attendees"]}
    assert roles_after[str(chair)] == "member"
    assert roles_after[str(new_chair)] == "chair"


async def test_minute_taker_opening_past_meeting_promotes_to_held(client_as):
    organizer, chair, taker, member = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    past_start = datetime.now(timezone.utc) - timedelta(hours=2)
    writer = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    past_meeting = await ok(
        await writer.post(
            f"{BASE}/meetings",
            json=_meeting_payload(
                chair,
                taker,
                starts_at=past_start,
                duration_hours=1,
                attendees=[{"user_id": str(member)}],
            ),
        ),
        201,
    )
    assert past_meeting["status"] == "scheduled"

    # Plain attendee opening does not promote
    member_view = await ok(await client_as(member, permissions.MEETING_READ).get(f"{BASE}/meetings/{past_meeting['id']}"))
    assert member_view["status"] == "scheduled"

    # Minute-taker opening promotes scheduled -> held; held meetings cannot be cancelled
    taker_view = await ok(await client_as(taker, permissions.MEETING_READ).get(f"{BASE}/meetings/{past_meeting['id']}"))
    assert taker_view["status"] == "held"
    res = await writer.post(f"{BASE}/meetings/{past_meeting['id']}/cancel", json={"reason": "Too late"})
    assert res.status_code == 409 and res.json()["detail"]["code"] == "INVALID_STATE_TRANSITION"


async def test_filters_and_cursor_pagination(client_as):
    organizer = uuid.uuid4()
    writer = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    client_id = uuid.uuid4()
    project_id = uuid.uuid4()
    t1 = datetime(2030, 1, 10, 9, 0, tzinfo=timezone.utc)
    t2 = datetime(2030, 1, 12, 9, 0, tzinfo=timezone.utc)
    t3 = datetime(2030, 1, 15, 9, 0, tzinfo=timezone.utc)

    m1 = await ok(
        await writer.post(
            f"{BASE}/meetings",
            json=_meeting_payload(
                organizer, title="Kickoff Alpha", kind="client", starts_at=t1,
                client_id=str(client_id), related_type="delivery.work_unit", related_id=str(project_id),
                repeat={"frequency": "weekly", "interval": 2},
            ),
        ),
        201,
    )
    assert m1["series_id"] is not None
    m2 = await ok(
        await writer.post(f"{BASE}/meetings", json=_meeting_payload(organizer, title="Board Q1", kind="board", starts_at=t2)),
        201,
    )
    m3 = await ok(
        await writer.post(f"{BASE}/meetings", json=_meeting_payload(organizer, title="Sprint Review", kind="review", starts_at=t3)),
        201,
    )

    # Filters
    by_kind = await ok(await writer.get(f"{BASE}/meetings", params={"kind": "client"}))
    assert [row["id"] for row in by_kind["data"]] == [m1["id"]]
    by_rel = await ok(
        await writer.get(
            f"{BASE}/meetings", params={"related_type": "delivery.work_unit", "related_id": str(project_id)}
        )
    )
    assert [row["id"] for row in by_rel["data"]] == [m1["id"]]
    by_q = await ok(await writer.get(f"{BASE}/meetings", params={"q": "alpha"}))
    assert [row["id"] for row in by_q["data"]] == [m1["id"]]
    by_range = await ok(await writer.get(f"{BASE}/meetings", params={"from": "2030-01-11", "to": "2030-01-13"}))
    assert [row["id"] for row in by_range["data"]] == [m2["id"]]

    # Cursor pagination walks newest start first without duplicates
    page1 = await ok(await writer.get(f"{BASE}/meetings", params={"limit": 2}))
    assert [row["id"] for row in page1["data"]] == [m3["id"], m2["id"]]
    assert page1["page"]["has_more"] is True and page1["page"]["next_cursor"]
    page2 = await ok(await writer.get(f"{BASE}/meetings", params={"limit": 2, "cursor": page1["page"]["next_cursor"]}))
    assert [row["id"] for row in page2["data"]] == [m1["id"]]
    assert page2["page"]["has_more"] is False and page2["page"]["next_cursor"] is None


async def test_attendance_and_proceedings_require_start_time_or_held_and_minute_taker(client_as):
    organizer, chair, taker, member = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    future_start = datetime.now(timezone.utc) + timedelta(days=3)
    writer = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    meeting = await ok(
        await writer.post(
            f"{BASE}/meetings",
            json=_meeting_payload(
                chair,
                taker,
                starts_at=future_start,
                attendees=[{"user_id": str(member)}],
                agenda=[{"title": "Budget"}],
            ),
        ),
        201,
    )
    chair_att_id = next(a["id"] for a in meeting["attendees"] if a["user_id"] == str(chair))
    agenda_id = meeting["agenda"][0]["id"]

    taker_client = client_as(taker, permissions.MEETING_READ)
    member_client = client_as(member, permissions.MEETING_READ)

    # Before start time while status is scheduled: refused (409) for minute-taker
    res = await taker_client.put(
        f"{BASE}/meetings/{meeting['id']}/attendance",
        json=[{"attendee_id": chair_att_id, "attendance": "present"}],
    )
    assert res.status_code == 409 and res.json()["detail"]["code"] == "INVALID_STATE_TRANSITION"

    res = await taker_client.patch(
        f"{BASE}/meetings/{meeting['id']}/agenda/{agenda_id}/proceedings",
        json={"proceedings": "Too early"},
    )
    assert res.status_code == 409

    # Plain attendee cannot take minutes (403 NOT_MINUTE_TAKER)
    res = await member_client.patch(
        f"{BASE}/meetings/{meeting['id']}/agenda/{agenda_id}/proceedings",
        json={"proceedings": "Unauthorized"},
    )
    assert res.status_code == 403 and res.json()["detail"]["code"] == "NOT_MINUTE_TAKER"

    # Meeting whose start time has passed allows attendance & proceedings and promotes scheduled -> held
    past_start = datetime.now(timezone.utc) - timedelta(hours=1)
    past_meeting = await ok(
        await writer.post(
            f"{BASE}/meetings",
            json=_meeting_payload(
                chair,
                taker,
                starts_at=past_start,
                attendees=[{"user_id": str(member)}],
                agenda=[{"title": "Sprint Review"}],
            ),
        ),
        201,
    )
    past_chair_att = next(a["id"] for a in past_meeting["attendees"] if a["user_id"] == str(chair))
    past_member_att = next(a["id"] for a in past_meeting["attendees"] if a["user_id"] == str(member))
    past_agenda = past_meeting["agenda"][0]["id"]

    recorded_att = await ok(
        await taker_client.put(
            f"{BASE}/meetings/{past_meeting['id']}/attendance",
            json=[
                {"attendee_id": past_chair_att, "attendance": "present"},
                {"attendee_id": past_member_att, "attendance": "apologies"},
            ],
        )
    )
    assert recorded_att["status"] == "held"
    att_map = {a["id"]: a["attendance"] for a in recorded_att["attendees"]}
    assert att_map[past_chair_att] == "present" and att_map[past_member_att] == "apologies"

    # Plain attendee still gets 403 NOT_MINUTE_TAKER on held meeting
    res = await member_client.patch(
        f"{BASE}/meetings/{past_meeting['id']}/agenda/{past_agenda}/proceedings",
        json={"proceedings": "Sneaky"},
    )
    assert res.status_code == 403 and res.json()["detail"]["code"] == "NOT_MINUTE_TAKER"

    # Minute-taker writes proceedings & other business
    with_notes = await ok(
        await taker_client.patch(
            f"{BASE}/meetings/{past_meeting['id']}/agenda/{past_agenda}/proceedings",
            json={"proceedings": "Velocity stayed steady."},
        )
    )
    assert with_notes["agenda"][0]["proceedings"] == "Velocity stayed steady."

    with_aob = await ok(
        await taker_client.patch(
            f"{BASE}/meetings/{past_meeting['id']}/other-business",
            json={"other_business": "Next holiday schedule"},
        )
    )
    assert with_aob["other_business"] == "Next holiday schedule"


async def test_decisions_action_items_and_approved_lock(client_as, db_session, identity):
    organizer, chair, taker, owner, other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    identity.names.update({owner: "Devon Owner"})
    past_start = datetime.now(timezone.utc) - timedelta(hours=3)
    writer = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    meeting = await ok(
        await writer.post(
            f"{BASE}/meetings",
            json=_meeting_payload(
                chair,
                taker,
                starts_at=past_start,
                attendees=[
                    {"user_id": str(owner)},
                    {"external_name": "Vendor Lead", "external_email": "vendor@example.com"},
                ],
                agenda=[{"title": "Contract Terms"}],
            ),
        ),
        201,
    )
    agenda_id = meeting["agenda"][0]["id"]
    guest_att_id = next(a["id"] for a in meeting["attendees"] if a["external_email"] == "vendor@example.com")

    taker_client = client_as(taker, permissions.MEETING_READ)
    decision = await ok(
        await taker_client.post(
            f"{BASE}/meetings/{meeting['id']}/decisions",
            json={"agenda_item_id": agenda_id, "text": "Approve renewal"},
        ),
        201,
    )
    assert decision["position"] == 1
    updated_decision = await ok(
        await taker_client.patch(
            f"{BASE}/meetings/{meeting['id']}/decisions/{decision['id']}",
            json={"text": "Approve 12-month renewal"},
        )
    )
    assert updated_decision["text"] == "Approve 12-month renewal"

    # Internal owner action item + external guest action item
    internal_action = await ok(
        await taker_client.post(
            f"{BASE}/meetings/{meeting['id']}/action-items",
            json={
                "agenda_item_id": agenda_id,
                "decision_id": decision["id"],
                "description": "Send signed MSA",
                "owner_user_id": str(owner),
                "due_on": "2030-03-01",
                "priority": "p1",
            },
        ),
        201,
    )
    assert internal_action["task_sync"] == "none"
    assert internal_action["owner"] == {"id": str(owner), "name": "Devon Owner", "avatar_url": None}

    guest_action = await ok(
        await taker_client.post(
            f"{BASE}/meetings/{meeting['id']}/action-items",
            json={
                "description": "Counter-sign addendum",
                "owner_attendee_id": guest_att_id,
                "priority": "p2",
            },
        ),
        201,
    )
    assert guest_action["task_sync"] == "not_applicable"
    assert guest_action["owner_name"] == "Vendor Lead"

    # Owner lists their action items
    owner_client = client_as(owner, permissions.MEETING_READ)
    mine = await ok(await owner_client.get(f"{BASE}/meeting-action-items", params={"mine": "true"}))
    assert [row["id"] for row in mine["data"]] == [internal_action["id"]]
    assert mine["data"][0]["meeting_code"] == meeting["code"]

    # Lock the meeting as approved (status flow endpoints arrive in step 5)
    db_meeting = await db_session.get(Meeting, uuid.UUID(meeting["id"]))
    assert db_meeting is not None
    db_meeting.status = "approved"
    await db_session.commit()

    # Nothing editable once minutes are approved (409 MINUTES_LOCKED)
    for req in (
        writer.patch(f"{BASE}/meetings/{meeting['id']}", json={"title": "Locked"}),
        writer.put(f"{BASE}/meetings/{meeting['id']}/attendees", json={"attendees": []}),
        writer.put(f"{BASE}/meetings/{meeting['id']}/agenda", json={"items": []}),
        taker_client.put(f"{BASE}/meetings/{meeting['id']}/attendance", json=[]),
        taker_client.patch(f"{BASE}/meetings/{meeting['id']}/agenda/{agenda_id}/proceedings", json={"proceedings": "x"}),
        taker_client.patch(f"{BASE}/meetings/{meeting['id']}/other-business", json={"other_business": "x"}),
        taker_client.post(f"{BASE}/meetings/{meeting['id']}/decisions", json={"text": "x"}),
        taker_client.patch(f"{BASE}/meetings/{meeting['id']}/decisions/{decision['id']}", json={"text": "x"}),
        taker_client.delete(f"{BASE}/meetings/{meeting['id']}/decisions/{decision['id']}"),
        taker_client.post(f"{BASE}/meetings/{meeting['id']}/action-items", json={"description": "x"}),
        taker_client.patch(f"{BASE}/meetings/{meeting['id']}/action-items/{internal_action['id']}", json={"description": "x"}),
        taker_client.delete(f"{BASE}/meetings/{meeting['id']}/action-items/{internal_action['id']}"),
    ):
        res = await req
        assert res.status_code == 409, res.text
        assert res.json()["detail"]["code"] == "MINUTES_LOCKED"

    # Action item owner CAN still update status/closure_note after approval
    closed = await ok(
        await owner_client.patch(
            f"{BASE}/meeting-action-items/{internal_action['id']}",
            json={"status": "done", "closure_note": "Signed and filed"},
        )
    )
    assert closed["status"] == "done" and closed["closure_note"] == "Signed and filed"

    # Non-owner gets 403 (or 404 if not a participant) on PATCH /meeting-action-items/{id}
    other_attendee_client = client_as(taker, permissions.MEETING_READ)
    res = await other_attendee_client.patch(
        f"{BASE}/meeting-action-items/{internal_action['id']}",
        json={"status": "dropped"},
    )
    assert res.status_code == 403
    outsider_client = client_as(other, permissions.MEETING_READ)
    assert (
        await outsider_client.patch(f"{BASE}/meeting-action-items/{internal_action['id']}", json={"status": "dropped"})
    ).status_code == 404

    # Owner cannot send non-status fields on PATCH /meeting-action-items/{id}
    assert (
        await owner_client.patch(
            f"{BASE}/meeting-action-items/{internal_action['id']}",
            json={"description": "Cannot edit description"},
        )
    ).status_code == 422

    # Filtered action items list by status
    done_items = await ok(await owner_client.get(f"{BASE}/meeting-action-items", params={"mine": "true", "status": "done"}))
    assert [row["id"] for row in done_items["data"]] == [internal_action["id"]]
    open_items = await ok(await owner_client.get(f"{BASE}/meeting-action-items", params={"mine": "true", "status": "open"}))
    assert open_items["data"] == []

    # Delete decision / action item works while held
    db_meeting.status = "held"
    await db_session.commit()
    await ok(await taker_client.delete(f"{BASE}/meetings/{meeting['id']}/action-items/{guest_action['id']}"), 204)
    await ok(await taker_client.delete(f"{BASE}/meetings/{meeting['id']}/decisions/{decision['id']}"), 204)
    refreshed = await ok(await taker_client.get(f"{BASE}/meetings/{meeting['id']}"))
    assert refreshed["decisions"] == []
    assert [a["id"] for a in refreshed["action_items"]] == [internal_action["id"]]
    assert refreshed["action_items"][0]["decision_id"] is None


async def test_pause1_review_fixes(client_as):
    organizer, chair, taker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    past_start = datetime.now(timezone.utc) - timedelta(hours=2)
    writer = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    taker_client = client_as(taker, permissions.MEETING_READ)

    meeting = await ok(
        await writer.post(
            f"{BASE}/meetings",
            json=_meeting_payload(
                chair,
                taker,
                starts_at=past_start,
                agenda=[{"title": "With Proceedings"}, {"title": "With Decision"}, {"title": "With Action"}],
            ),
        ),
        201,
    )
    a1, a2, a3 = (item["id"] for item in meeting["agenda"])

    # 1. PATCH /meetings/{id} with null on required fields returns 422 (never 500)
    for field in ("title", "kind", "starts_at", "ends_at", "chair_user_id"):
        res = await writer.patch(f"{BASE}/meetings/{meeting['id']}", json={field: None})
        assert res.status_code == 422, f"{field}: {res.text}"

    # 2. PUT /meetings/{id}/attendance refuses object wrappers and accepts only a list
    bad_att = await taker_client.put(
        f"{BASE}/meetings/{meeting['id']}/attendance",
        json={"items": [{"attendee_id": meeting["attendees"][0]["id"], "attendance": "present"}]},
    )
    assert bad_att.status_code == 422

    good_att = await ok(
        await taker_client.put(
            f"{BASE}/meetings/{meeting['id']}/attendance",
            json=[{"attendee_id": meeting["attendees"][0]["id"], "attendance": "present"}],
        )
    )
    assert good_att["attendees"][0]["attendance"] == "present"

    # 3. PUT /meetings/{id}/agenda refuses deleting items with proceedings, decisions, or action items
    await ok(
        await taker_client.patch(
            f"{BASE}/meetings/{meeting['id']}/agenda/{a1}/proceedings",
            json={"proceedings": "Notes recorded"},
        )
    )
    await ok(
        await taker_client.post(
            f"{BASE}/meetings/{meeting['id']}/decisions",
            json={"agenda_item_id": a2, "text": "Decided"},
        ),
        201,
    )
    await ok(
        await taker_client.post(
            f"{BASE}/meetings/{meeting['id']}/action-items",
            json={"agenda_item_id": a3, "description": "Follow up", "owner_user_id": str(chair)},
        ),
        201,
    )

    # Removing any of them fails with 409 AGENDA_ITEM_HAS_MINUTES naming the blocked ids
    blocked_res = await writer.put(
        f"{BASE}/meetings/{meeting['id']}/agenda",
        json={"items": [{"id": a1, "title": "With Proceedings"}]},
    )
    assert blocked_res.status_code == 409
    assert blocked_res.json()["detail"]["code"] == "AGENDA_ITEM_HAS_MINUTES"
    assert set(blocked_res.json()["detail"]["meta"]["agenda_item_ids"]) == {a2, a3}

    # Reordering and renaming them all stays allowed
    reordered = await ok(
        await writer.put(
            f"{BASE}/meetings/{meeting['id']}/agenda",
            json={
                "items": [
                    {"id": a3, "title": "Renamed Action"},
                    {"id": a1, "title": "Renamed Proceedings"},
                    {"id": a2, "title": "Renamed Decision"},
                ]
            },
        )
    )
    assert [i["id"] for i in reordered["agenda"]] == [a3, a1, a2]
    assert reordered["agenda"][1]["proceedings"] == "Notes recorded"


