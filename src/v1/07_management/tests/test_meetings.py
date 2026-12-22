"""Meetings, attendees, agenda, visibility, and lifecycle."""
from datetime import date, datetime, timedelta, timezone
import uuid

import pytest

import permissions
from models.meeting import Meeting, MeetingAgendaItem
from tests.conftest import BASE, TEST_ORG_ID, TEST_USER_ID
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


async def test_minutes_lifecycle_versions_pdf_and_documents_retry(client_as, identity, documents):
    from exceptions import UpstreamServiceUnavailableError
    from services import minutes_pdf

    organizer, chair, taker, member, manager, outsider = (uuid.uuid4() for _ in range(6))
    for uid, name in (
        (organizer, "Organizer"),
        (chair, "Chair"),
        (taker, "Taker"),
        (member, "Member"),
        (manager, "Manager"),
    ):
        identity.names[uid] = name

    org_client = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    chair_client = client_as(chair, permissions.MEETING_READ)
    taker_client = client_as(taker, permissions.MEETING_READ)
    member_client = client_as(member, permissions.MEETING_READ)
    manager_client = client_as(manager, permissions.MEETING_MANAGE)
    outsider_client = client_as(outsider, permissions.MEETING_READ)

    past_start = datetime.now(timezone.utc) - timedelta(hours=2)
    meeting = await ok(
        await org_client.post(
            f"{BASE}/meetings",
            json=_meeting_payload(
                chair,
                taker,
                title="Q4 Review <script>alert(1)</script>",
                starts_at=past_start,
                attendees=[
                    {"user_id": str(member)},
                    {"external_name": "Ext Guest", "external_email": "guest@example.com", "external_company": "Acme"},
                ],
                agenda=[{"title": "Opening"}, {"title": "Next Steps"}],
            ),
        ),
        201,
    )
    mid = meeting["id"]
    a1, a2 = (item["id"] for item in meeting["agenda"])
    chair_att = next(att for att in meeting["attendees"] if att["user_id"] == str(chair))
    guest_att = next(att for att in meeting["attendees"] if att["external_email"] == "guest@example.com")

    # Submit without attendance or proceedings -> 422 MINUTES_INCOMPLETE
    incomplete = await taker_client.post(f"{BASE}/meetings/{mid}/minutes/submit")
    assert incomplete.status_code == 422
    assert incomplete.json()["detail"]["code"] == "MINUTES_INCOMPLETE"
    assert incomplete.json()["detail"]["meta"]["missing_attendance"] is True
    assert len(incomplete.json()["detail"]["meta"]["missing_agenda_item_ids"]) == 2

    # Record attendance, proceedings on first item only -> still missing second item unless allow_empty=True
    await ok(
        await taker_client.put(
            f"{BASE}/meetings/{mid}/attendance",
            json=[
                {"attendee_id": chair_att["id"], "attendance": "present"},
                {"attendee_id": guest_att["id"], "attendance": "apologies"},
            ],
        )
    )
    await ok(
        await taker_client.patch(
            f"{BASE}/meetings/{mid}/agenda/{a1}/proceedings",
            json={"proceedings": "Line 1\nLine 2"},
        )
    )
    still_missing = await taker_client.post(f"{BASE}/meetings/{mid}/minutes/submit")
    assert still_missing.status_code == 422
    assert still_missing.json()["detail"]["meta"]["missing_attendance"] is False
    assert still_missing.json()["detail"]["meta"]["missing_agenda_item_ids"] == [a2]

    # Preview PDF works for participant, returns real PDF bytes, and refuses non-participant with 404
    assert (await outsider_client.get(f"{BASE}/meetings/{mid}/minutes/preview.pdf")).status_code == 404
    preview = await member_client.get(f"{BASE}/meetings/{mid}/minutes/preview.pdf")
    assert preview.status_code == 200
    assert preview.headers["content-type"] == "application/pdf"
    assert preview.content.startswith(b"%PDF")

    # Submit with allow_empty=True moves held -> minutes_review and locks edits
    submitted = await ok(await taker_client.post(f"{BASE}/meetings/{mid}/minutes/submit", json={"allow_empty": True}))
    assert submitted["status"] == "minutes_review"
    assert (
        await org_client.patch(f"{BASE}/meetings/{mid}", json={"title": "Edited during review"})
    ).status_code == 409

    # Manage holder and member cannot approve (403 NOT_CHAIR); outsider gets 404
    assert (await outsider_client.post(f"{BASE}/meetings/{mid}/minutes/approve")).status_code == 404
    mgr_approve = await manager_client.post(f"{BASE}/meetings/{mid}/minutes/approve")
    assert mgr_approve.status_code == 403 and mgr_approve.json()["detail"]["code"] == "NOT_CHAIR"
    mem_approve = await member_client.post(f"{BASE}/meetings/{mid}/minutes/approve")
    assert mem_approve.status_code == 403 and mem_approve.json()["detail"]["code"] == "NOT_CHAIR"

    # Chair sends back with note -> held
    sent_back = await ok(
        await chair_client.post(
            f"{BASE}/meetings/{mid}/minutes/send-back",
            json={"note": "Please add closing notes on item 2"},
        )
    )
    assert sent_back["status"] == "held"
    assert sent_back["review_note"] == "Please add closing notes on item 2"

    # Complete item 2, record decision & action item, resubmit, and approve v1
    await ok(
        await taker_client.patch(
            f"{BASE}/meetings/{mid}/agenda/{a2}/proceedings",
            json={"proceedings": "Final v1 proceedings"},
        )
    )
    await ok(
        await taker_client.post(f"{BASE}/meetings/{mid}/decisions", json={"agenda_item_id": a2, "text": "Go live"}),
        201,
    )
    await ok(
        await taker_client.post(
            f"{BASE}/meetings/{mid}/action-items",
            json={"agenda_item_id": a2, "description": "Initial v1 task", "owner_user_id": str(member)},
        ),
        201,
    )
    resubmitted = await ok(await taker_client.post(f"{BASE}/meetings/{mid}/minutes/submit"))
    assert resubmitted["status"] == "minutes_review" and resubmitted["review_note"] is None

    approved_v1 = await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/approve"))
    assert approved_v1["status"] == "approved"
    assert approved_v1["current_minutes_version"] == 1
    assert approved_v1["pdf_stored"] is True
    assert approved_v1["minutes_versions"][0]["version"] == 1
    v1_doc_id = approved_v1["minutes_versions"][0]["document_id"]
    assert v1_doc_id is not None
    assert len(documents.stored) == 1
    assert documents.stored[0]["subject_type"] == "management.meeting"
    assert documents.stored[0]["subject_id"] == uuid.UUID(mid)
    assert documents.stored[0]["document_id"] is None
    assert documents.stored[0]["content"].startswith(b"%PDF")

    v1_pdf_res = await member_client.get(f"{BASE}/meetings/{mid}/minutes/1/pdf")
    assert v1_pdf_res.status_code == 200 and v1_pdf_res.content.startswith(b"%PDF")

    # Non-chair cannot reopen (403 NOT_CHAIR); chair reopens with reason
    reopen_mgr = await manager_client.post(f"{BASE}/meetings/{mid}/minutes/reopen", json={"reason": "Fix typo"})
    assert reopen_mgr.status_code == 403 and reopen_mgr.json()["detail"]["code"] == "NOT_CHAIR"
    reopened = await ok(
        await chair_client.post(f"{BASE}/meetings/{mid}/minutes/reopen", json={"reason": "Typo in v1"})
    )
    assert reopened["status"] == "held"
    assert reopened["minutes_versions"][0]["reopen_reason"] == "Typo in v1"

    # Mutate meeting title & item 2 proceedings; v1 snapshot & rendered HTML stay unchanged!
    await ok(await org_client.patch(f"{BASE}/meetings/{mid}", json={"title": "Updated Title For V2"}))
    await ok(
        await taker_client.patch(
            f"{BASE}/meetings/{mid}/agenda/{a2}/proceedings",
            json={"proceedings": "Amended v2 proceedings"},
        )
    )
    await ok(await taker_client.post(f"{BASE}/meetings/{mid}/minutes/submit"))

    # Simulate Documents down on v2 approve -> still succeeds with pdf_stored=False & document_id=None
    documents.fail_with = UpstreamServiceUnavailableError("documents")
    approved_v2 = await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/approve"))
    assert approved_v2["status"] == "approved"
    assert approved_v2["current_minutes_version"] == 2
    assert approved_v2["pdf_stored"] is False
    v2_row = next(v for v in approved_v2["minutes_versions"] if v["version"] == 2)
    v1_row = next(v for v in approved_v2["minutes_versions"] if v["version"] == 1)
    assert v2_row["document_id"] is None
    assert v1_row["document_id"] == v1_doc_id

    # Retry store-pdf once Documents recovers -> stores v2 reusing v1's document_id
    documents.fail_with = None
    retried = await ok(await manager_client.post(f"{BASE}/meetings/{mid}/minutes/2/store-pdf"))
    assert retried["pdf_stored"] is True
    assert retried["minutes_versions"][0]["document_id"] == v1_doc_id
    assert len(documents.stored) == 2
    assert str(documents.stored[1]["document_id"]) == v1_doc_id

    # Verify v1 snapshot vs v2 snapshot HTML directly (escaped title + immutable v1 text)
    v1_html = minutes_pdf.minutes_html(
        {
            "version": 1,
            "approved_by": {"name": "Chair"},
            "approved_at": approved_v1["minutes_versions"][0]["approved_at"],
            "meeting": {"code": meeting["code"], "title": "Q4 Review <script>alert(1)</script>", "kind": "internal"},
            "attendees": [],
            "agenda": [],
            "decisions": [],
            "action_items": [],
        },
        draft=False,
    )
    assert "<script>" not in v1_html and "&lt;script&gt;alert(1)&lt;/script&gt;" in v1_html

    # Confirm via DB inspection via pdf route + byte difference that v1 stayed untouched
    v2_pdf_res = await member_client.get(f"{BASE}/meetings/{mid}/minutes/2/pdf")
    assert v2_pdf_res.status_code == 200 and v2_pdf_res.content.startswith(b"%PDF")
    assert len(documents.stored[0]["content"]) != len(documents.stored[1]["content"]) or v1_pdf_res.content != v2_pdf_res.content


async def test_meeting_snapshot_stays_immutable_and_subject_access(async_client, client_as, db_session, identity, monkeypatch):
    from sqlalchemy import select
    from config import settings
    from models.meeting import MeetingMinutes

    organizer, chair, member, outsider = (uuid.uuid4() for _ in range(4))
    for uid, name in ((organizer, "Org"), (chair, "Chair"), (member, "Mem")):
        identity.names[uid] = name

    org_client = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    chair_client = client_as(chair, permissions.MEETING_READ)
    member_client = client_as(member, permissions.MEETING_READ)
    outsider_client = client_as(outsider, permissions.MEETING_READ)

    past_start = datetime.now(timezone.utc) - timedelta(hours=1)
    meeting = await ok(
        await org_client.post(
            f"{BASE}/meetings",
            json=_meeting_payload(
                chair,
                title="Immutable Title",
                starts_at=past_start,
                attendees=[{"user_id": str(member)}],
                agenda=[{"title": "Topic"}],
            ),
        ),
        201,
    )
    mid = meeting["id"]
    a1 = meeting["agenda"][0]["id"]
    chair_att = next(att for att in meeting["attendees"] if att["user_id"] == str(chair))

    # Subject-access while scheduled: participant can read, cannot attach (403); organizer can read & attach
    assert (await outsider_client.get(f"{BASE}/internal/subject-access/management.meeting/{mid}")).status_code == 404
    assert (await member_client.get(f"{BASE}/internal/subject-access/management.unknown/{mid}")).status_code == 404
    sa_read = await ok(await member_client.get(f"{BASE}/internal/subject-access/management.meeting/{mid}?action=read"))
    assert sa_read["type"] == "management.meeting" and meeting["code"] in sa_read["label"]
    assert (
        await member_client.get(f"{BASE}/internal/subject-access/management.meeting/{mid}?action=attach")
    ).status_code == 403
    await ok(await org_client.get(f"{BASE}/internal/subject-access/management.meeting/{mid}?action=attach"))

    # Token enforcement when configured
    monkeypatch.setattr(settings, "internal_service_token", "topsecret")
    assert (await member_client.get(f"{BASE}/internal/subject-access/management.meeting/{mid}")).status_code == 403
    await ok(
        await member_client.get(
            f"{BASE}/internal/subject-access/management.meeting/{mid}",
            headers={"X-FBOS-Internal-Token": "topsecret"},
        )
    )
    monkeypatch.setattr(settings, "internal_service_token", "")

    # Approve v1, reopen, edit meeting -> DB v1 snapshot still has "Immutable Title" & "V1 Notes"
    await ok(
        await chair_client.put(
            f"{BASE}/meetings/{mid}/attendance",
            json=[{"attendee_id": chair_att["id"], "attendance": "present"}],
        )
    )
    await ok(await chair_client.patch(f"{BASE}/meetings/{mid}/agenda/{a1}/proceedings", json={"proceedings": "V1 Notes"}))
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/submit"))
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/approve"))

    # Approved meeting refuses attach with 409 SUBJECT_LOCKED
    locked = await org_client.get(f"{BASE}/internal/subject-access/management.meeting/{mid}?action=attach")
    assert locked.status_code == 409 and locked.json()["detail"]["code"] == "SUBJECT_LOCKED"

    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/reopen", json={"reason": "Update notes"}))
    await ok(await org_client.patch(f"{BASE}/meetings/{mid}", json={"title": "Edited Title"}))
    await ok(await chair_client.patch(f"{BASE}/meetings/{mid}/agenda/{a1}/proceedings", json={"proceedings": "V2 Notes"}))

    v1 = (
        await db_session.execute(
            select(MeetingMinutes).where(MeetingMinutes.meeting_id == uuid.UUID(mid), MeetingMinutes.version == 1)
        )
    ).scalar_one()
    assert v1.snapshot["meeting"]["title"] == "Immutable Title"
    assert v1.snapshot["agenda"][0]["proceedings"] == "V1 Notes"

    # Cancelled meeting also blocks attach with 409 SUBJECT_LOCKED
    cancelled = await ok(
        await org_client.post(f"{BASE}/meetings", json=_meeting_payload(chair, title="To cancel")), 201
    )
    await ok(await org_client.post(f"{BASE}/meetings/{cancelled['id']}/cancel", json={"reason": "No longer needed"}))
    c_locked = await org_client.get(
        f"{BASE}/internal/subject-access/management.meeting/{cancelled['id']}?action=attach"
    )
    assert c_locked.status_code == 409 and c_locked.json()["detail"]["code"] == "SUBJECT_LOCKED"


async def test_notifications_and_delivery_task_sync_lifecycle(client_as, identity, communication, delivery):
    organizer, chair, taker, member, new_owner = (uuid.uuid4() for _ in range(5))
    for uid, name in (
        (organizer, "Organizer"),
        (chair, "Chair"),
        (taker, "Taker"),
        (member, "Member"),
        (new_owner, "New Owner"),
    ):
        identity.names[uid] = name

    org_client = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    chair_client = client_as(chair, permissions.MEETING_READ)
    taker_client = client_as(taker, permissions.MEETING_READ)

    past_start = datetime.now(timezone.utc) - timedelta(hours=3)
    created = await ok(
        await org_client.post(
            f"{BASE}/meetings",
            json=_meeting_payload(
                chair,
                taker,
                title="Sprint Sync",
                starts_at=past_start,
                ends_at=(past_start + timedelta(hours=1)).isoformat(),
                attendees=[
                    {"user_id": str(organizer)},
                    {"user_id": str(member)},
                    {"user_id": str(new_owner)},
                    {"external_name": "Client", "external_email": "client@acme.test"},
                ],
                agenda=[{"title": "Review"}],
            ),
        ),
        201,
    )
    mid = created["id"]
    a1 = created["agenda"][0]["id"]
    chair_att = next(att for att in created["attendees"] if att["user_id"] == str(chair))
    guest_att = next(att for att in created["attendees"] if att["external_email"] == "client@acme.test")

    # scheduled notification excludes creator
    assert [n["event_type"] for n in communication.notifications] == ["management.meeting.scheduled.v1"]
    sched = communication.notifications[0]
    assert uuid.UUID(str(organizer)) not in sched["recipient_user_ids"]
    assert set(sched["recipient_user_ids"]) == {chair, taker, member, new_owner}
    # named by role, not as "always": the organization's setting decides who is really told
    assert sched["always"] == [] and set(sched["roles"]["affected_user"]) == {chair, taker, member, new_owner}
    assert sched["actor_user_id"] == organizer
    assert sched["data"]["meeting_title"] and sched["data"]["meeting_link"].startswith("/meetings/")
    assert sched["action_url"] == f"/meetings/{mid}"
    assert sched["source_event_id"] is not None

    # Updating title only does NOT notify; updating location DOES notify (excluding editor)
    await ok(await org_client.patch(f"{BASE}/meetings/{mid}", json={"title": "Sprint Sync Renamed"}))
    assert len(communication.notifications) == 1
    await ok(await org_client.patch(f"{BASE}/meetings/{mid}", json={"location": "Boardroom B"}))
    assert communication.notifications[-1]["event_type"] == "management.meeting.updated.v1"
    assert organizer not in communication.notifications[-1]["recipient_user_ids"]

    # Record attendance, proceedings, decision, 3 action items (2 internal, 1 guest)
    await ok(
        await taker_client.put(
            f"{BASE}/meetings/{mid}/attendance",
            json=[{"attendee_id": chair_att["id"], "attendance": "present"}],
        )
    )
    await ok(
        await taker_client.patch(f"{BASE}/meetings/{mid}/agenda/{a1}/proceedings", json={"proceedings": "All discussed"})
    )
    decision = await ok(
        await taker_client.post(f"{BASE}/meetings/{mid}/decisions", json={"agenda_item_id": a1, "text": "Ship v2"}),
        201,
    )
    ai_ok = await ok(
        await taker_client.post(
            f"{BASE}/meetings/{mid}/action-items",
            json={
                "agenda_item_id": a1,
                "decision_id": decision["id"],
                "description": "Deploy backend",
                "owner_user_id": str(member),
                "due_on": "2030-05-15",
                "priority": "p1",
            },
        ),
        201,
    )
    ai_fail = await ok(
        await taker_client.post(
            f"{BASE}/meetings/{mid}/action-items",
            json={
                "agenda_item_id": a1,
                "description": "Write release notes",
                "owner_user_id": str(taker),
            },
        ),
        201,
    )
    ai_guest = await ok(
        await taker_client.post(
            f"{BASE}/meetings/{mid}/action-items",
            json={
                "agenda_item_id": a1,
                "description": "Sign acceptance",
                "owner_attendee_id": guest_att["id"],
            },
        ),
        201,
    )
    assert ai_guest["task_sync"] == "not_applicable"

    # Submit -> send back -> submit
    await ok(await taker_client.post(f"{BASE}/meetings/{mid}/minutes/submit"))
    assert communication.notifications[-1]["event_type"] == "management.meeting.minutes_submitted.v1"
    assert communication.notifications[-1]["recipient_user_ids"] == [chair]
    assert communication.notifications[-1]["roles"] == {"owner": [chair]}
    assert communication.notifications[-1]["action_url"] == f"/meetings/{mid}?tab=minutes"

    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/send-back", json={"note": "Check spelling"}))
    assert communication.notifications[-1]["event_type"] == "management.meeting.minutes_sent_back.v1"
    assert communication.notifications[-1]["recipient_user_ids"] == [taker]
    assert communication.notifications[-1]["roles"] == {"assignee": [taker]} and "note" in communication.notifications[-1]["data"]

    await ok(await taker_client.post(f"{BASE}/meetings/{mid}/minutes/submit"))

    # Make Delivery fail ONLY on ai_fail, succeed on ai_ok
    delivery.fail_keys.add(f"management.meeting_action:{ai_fail['id']}")
    approved = await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/approve"))
    assert approved["status"] == "approved"
    by_id = {item["id"]: item for item in approved["action_items"]}
    assert by_id[ai_ok["id"]]["task_sync"] == "created"
    assert by_id[ai_ok["id"]]["delivery_task_id"] is not None
    assert by_id[ai_fail["id"]]["task_sync"] == "failed"
    assert by_id[ai_fail["id"]]["delivery_task_id"] is None
    assert by_id[ai_guest["id"]]["task_sync"] == "not_applicable"

    # Inspect upsert payload sent for ai_ok
    upsert_ok = next(u for u in delivery.upserts if u["link_key"] == f"management.meeting_action:{ai_ok['id']}")
    assert "Ship v2" in upsert_ok["description"]
    assert "Sprint Sync Renamed" in upsert_ok["description"]
    assert upsert_ok["priority"] == "p1"
    assert upsert_ok["assignee_user_id"] == member
    assert upsert_ok["due_at"].isoformat() == "2030-05-15T23:59:59+00:00"
    assert upsert_ok["created_by"] == chair

    # Approval notification goes to ALL internal attendees with version-based source_event_id
    app_notif = communication.notifications[-1]
    assert app_notif["event_type"] == "management.meeting.minutes_approved.v1"
    assert set(app_notif["recipient_user_ids"]) == {organizer, chair, taker, member, new_owner}
    expected_ev_id = uuid.uuid5(uuid.NAMESPACE_URL, f"management.meeting.minutes_approved.v1:{mid}:1")
    assert app_notif["source_event_id"] == expected_ev_id

    # Retry sync-tasks after clearing failure -> fixes ai_fail without re-calling ai_ok
    delivery.fail_keys.clear()
    upserts_before_retry = len(delivery.upserts)
    synced = await ok(await taker_client.post(f"{BASE}/meetings/{mid}/action-items/sync-tasks"))
    by_id = {item["id"]: item for item in synced["action_items"]}
    assert by_id[ai_fail["id"]]["task_sync"] == "created"
    assert by_id[ai_fail["id"]]["delivery_task_id"] is not None
    assert len(delivery.upserts) == upserts_before_retry + 1

    # Reopen, edit owner/due_on on ai_ok (closes old key + resets generation), delete ai_fail, add ai_new, submit + approve v2
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/reopen", json={"reason": "Adjust actions"}))

    edited_ok = await ok(
        await taker_client.patch(
            f"{BASE}/meetings/{mid}/action-items/{ai_ok['id']}",
            json={"owner_user_id": str(new_owner), "due_on": "2030-06-01"},
        )
    )
    assert edited_ok["delivery_task_id"] is None and edited_ok["task_sync"] == "none"
    assert [c["link_key"] for c in delivery.closed] == [f"management.meeting_action:{ai_ok['id']}"]

    assert (
        await taker_client.delete(f"{BASE}/meetings/{mid}/action-items/{ai_fail['id']}")
    ).status_code == 204
    assert [c["link_key"] for c in delivery.closed] == [
        f"management.meeting_action:{ai_ok['id']}",
        f"management.meeting_action:{ai_fail['id']}",
    ]

    ai_new = await ok(
        await taker_client.post(
            f"{BASE}/meetings/{mid}/action-items",
            json={"agenda_item_id": a1, "description": "New follow-up", "owner_user_id": str(member)},
        ),
        201,
    )

    upserts_before_v2 = len(delivery.upserts)
    await ok(await taker_client.post(f"{BASE}/meetings/{mid}/minutes/submit"))
    approved_v2 = await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/approve"))
    assert approved_v2["current_minutes_version"] == 2
    # ai_ok gets a fresh generation key (:1) with updated owner/due; ai_new gets gen 0
    new_upserts = delivery.upserts[upserts_before_v2:]
    assert [u["link_key"] for u in new_upserts] == [
        f"management.meeting_action:{ai_ok['id']}:1",
        f"management.meeting_action:{ai_new['id']}",
    ]
    assert new_upserts[0]["assignee_user_id"] == new_owner
    assert new_upserts[0]["due_at"].isoformat() == "2030-06-01T23:59:59+00:00"

    # Cancelled notification check on a scheduled meeting
    to_cancel = await ok(
        await org_client.post(
            f"{BASE}/meetings",
            json=_meeting_payload(chair, attendees=[{"user_id": str(member)}]),
        ),
        201,
    )
    communication.notifications.clear()
    await ok(await org_client.post(f"{BASE}/meetings/{to_cancel['id']}/cancel", json={"reason": "Conflict"}))
    assert len(communication.notifications) == 1
    assert communication.notifications[0]["event_type"] == "management.meeting.cancelled.v1"
    assert set(communication.notifications[0]["recipient_user_ids"]) == {chair, member}


async def test_send_minutes_email_and_upstream_client_behaviors(client_as, identity, communication):
    import base64

    import httpx

    from exceptions import EmailNotConfiguredError
    from services.communication_client import CommunicationClient
    from services.delivery_client import DeliveryClient

    organizer, chair, member = (uuid.uuid4() for _ in range(3))
    for uid, name in ((organizer, "Org"), (chair, "Chair"), (member, "Member")):
        identity.names[uid] = name

    org_client = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    chair_client = client_as(chair, permissions.MEETING_READ)
    member_client = client_as(member, permissions.MEETING_READ)

    past_start = datetime.now(timezone.utc) - timedelta(hours=2)
    meeting = await ok(
        await org_client.post(
            f"{BASE}/meetings",
            json=_meeting_payload(
                chair,
                title="Board Catchup",
                starts_at=past_start,
                attendees=[
                    {"user_id": str(member)},
                    {"external_name": "Guest One", "external_email": "Guest1@Acme.test"},
                ],
                agenda=[{"title": "Intro"}],
            ),
        ),
        201,
    )
    mid = meeting["id"]
    a1 = meeting["agenda"][0]["id"]
    chair_att = next(att for att in meeting["attendees"] if att["user_id"] == str(chair))
    await ok(
        await chair_client.put(
            f"{BASE}/meetings/{mid}/attendance",
            json=[{"attendee_id": chair_att["id"], "attendance": "present"}],
        )
    )
    await ok(await chair_client.patch(f"{BASE}/meetings/{mid}/agenda/{a1}/proceedings", json={"proceedings": "Notes"}))
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/submit"))
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/approve"))

    # Plain member cannot email (403)
    assert (await member_client.post(f"{BASE}/meetings/{mid}/minutes/1/send", json={})).status_code == 403

    # Email not configured in Communication -> 409 EMAIL_NOT_CONFIGURED
    communication.email_enabled = False
    not_cfg = await chair_client.post(f"{BASE}/meetings/{mid}/minutes/1/send", json={})
    assert not_cfg.status_code == 409 and not_cfg.json()["detail"]["code"] == "EMAIL_NOT_CONFIGURED"

    # Configure email -> chair sends to external guest + deduplicated extra email with PDF attached
    communication.email_enabled = True
    sent = await ok(
        await org_client.post(
            f"{BASE}/meetings/{mid}/minutes/1/send",
            json={"extra_emails": ["observer@partner.test", "guest1@acme.test"]},
        )
    )
    assert sent["minutes_versions"][0]["sent_at"] is not None
    assert sent["minutes_versions"][0]["sent_to"] == ["guest1@acme.test", "observer@partner.test"]
    assert len(communication.emails) == 1
    mail = communication.emails[0]
    assert mail["to"] == ["guest1@acme.test", "observer@partner.test"]
    assert mail["subject"].startswith("Minutes: Board Catchup (")
    assert len(mail["attachments"]) == 1
    assert mail["attachments"][0]["mime_type"] == "application/pdf"
    assert base64.b64decode(mail["attachments"][0]["content_base64"]).startswith(b"%PDF")

    # Direct client tests against MockTransport (paths, headers, and error mapping)
    seen_paths: list[str] = []

    def comm_handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        assert request.headers["X-FBOS-Internal-Token"] == "tok"
        if request.url.path == "/internal/notifications":
            return httpx.Response(500, json={"error": "boom"})
        if request.url.path == "/internal/emails":
            return httpx.Response(422, json={"detail": {"code": "MAIL_ACCOUNT_REQUIRED", "message": "No account"}})
        return httpx.Response(200, json={"enabled": False})

    async with httpx.AsyncClient(transport=httpx.MockTransport(comm_handler), base_url="http://comm") as http:
        comm = CommunicationClient(http, "tok")
        # Must not raise even on 500
        await comm.send_notification(
            organization_id=uuid.uuid4(),
            recipient_user_ids=[uuid.uuid4()],
            event_type="management.meeting.scheduled.v1",
            title="Test",
        )
        with pytest.raises(EmailNotConfiguredError):
            await comm.send_email(
                organization_id=uuid.uuid4(),
                user_id=uuid.uuid4(),
                to=["a@b.com"],
                subject="Subj",
                text="Body",
                attachments=[],
            )
    assert seen_paths == ["/internal/notifications", "/internal/emails"]

    deliv_paths: list[str] = []

    def deliv_handler(request: httpx.Request) -> httpx.Response:
        deliv_paths.append(request.url.path)
        assert request.headers["X-FBOS-Internal-Token"] == "tok"
        if request.url.path.endswith("/close"):
            return httpx.Response(200, json={"closed": True, "already_closed": False, "link_key": "k"})
        return httpx.Response(200, json={"created": True, "skipped": False, "link_key": "k", "task_id": str(uuid.uuid4())})

    async with httpx.AsyncClient(transport=httpx.MockTransport(deliv_handler), base_url="http://delivery") as http:
        deliv = DeliveryClient(http, "tok")
        tid = await deliv.upsert_linked_task(
            organization_id=uuid.uuid4(),
            link_key="k",
            title="Task",
            subject_type="management.meeting",
            subject_id=uuid.uuid4(),
            assignee_user_id=uuid.uuid4(),
            due_at=None,
            description="Desc",
            priority="p3",
            created_by=uuid.uuid4(),
        )
        assert tid is not None
        assert await deliv.close_linked_task(organization_id=uuid.uuid4(), link_key="k") is True
    assert deliv_paths == [
        "/api/delivery/v1/internal/linked-tasks",
        "/api/delivery/v1/internal/linked-tasks/close",
    ]


async def test_series_weekly_monthly_rules_standing_agenda_and_inactive_limits(client_as, identity):
    creator, chair, taker, member, writer_other = (uuid.uuid4() for _ in range(5))
    for uid, name in (
        (creator, "Creator"),
        (chair, "Chair"),
        (taker, "Taker"),
        (member, "Member"),
        (writer_other, "Other"),
    ):
        identity.names[uid] = name

    creator_client = client_as(creator, permissions.MEETING_READ, permissions.MEETING_WRITE)
    member_client = client_as(member, permissions.MEETING_READ)
    other_client = client_as(writer_other, permissions.MEETING_READ, permissions.MEETING_WRITE)

    # Monthly rule starting 2026-01-31 -> clamps Feb to 28th, snaps back to 31st in Mar, 30th in Apr
    monthly = await ok(
        await creator_client.post(
            f"{BASE}/meeting-series",
            json={
                "title": "Monthly Finance Sync",
                "kind": "internal",
                "frequency": "monthly",
                "interval": 1,
                "day_of_month": 31,
                "starts_at": "2026-01-31T09:00:00+00:00",
                "ends_at": "2026-01-31T10:30:00+00:00",
                "location": "Finance Room",
                "default_chair_user_id": str(chair),
                "default_minute_taker_user_id": str(taker),
                "related_type": "management.goal",
                "related_id": str(uuid.uuid4()),
                "default_attendees": [{"user_id": str(member)}],
                "agenda": [
                    {"title": "Cashflow Standing Check", "standing": True, "duration_minutes": 15},
                    {"title": "One-off Q1 Budget", "standing": False},
                ],
            },
        ),
        201,
    )
    sid = monthly["id"]
    first = monthly["first_meeting"]
    assert first["series_id"] == sid
    assert len(first["agenda"]) == 2
    assert {a["user_id"] for a in first["attendees"] if a["user_id"]} == {str(chair), str(taker), str(member)}

    # Add proceedings on standing item in first meeting to verify proceedings are NOT copied forward
    taker_client = client_as(taker, permissions.MEETING_READ)
    standing_id = first["agenda"][0]["id"]
    await ok(
        await taker_client.patch(
            f"{BASE}/meetings/{first['id']}/agenda/{standing_id}/proceedings",
            json={"proceedings": "January discussion"},
        )
    )

    # Second meeting -> Feb 28 (non-leap 2026), only standing agenda copied, proceedings cleared, related preserved
    m2 = await ok(await creator_client.post(f"{BASE}/meeting-series/{sid}/next"), 201)
    assert m2["starts_at"].startswith("2026-02-28T09:00:00")
    assert m2["ends_at"].startswith("2026-02-28T10:30:00")
    assert [i["title"] for i in m2["agenda"]] == ["Cashflow Standing Check"]
    assert m2["agenda"][0]["standing"] is True and m2["agenda"][0]["proceedings"] is None
    assert m2["related_type"] == first["related_type"] and m2["related_id"] == first["related_id"]

    # Third & fourth -> snaps back to Mar 31, then Apr 30
    m3 = await ok(await creator_client.post(f"{BASE}/meeting-series/{sid}/next"), 201)
    assert m3["starts_at"].startswith("2026-03-31T09:00:00")
    m4 = await ok(await creator_client.post(f"{BASE}/meeting-series/{sid}/next"), 201)
    assert m4["starts_at"].startswith("2026-04-30T09:00:00")

    # Leap-year monthly Jan 31 2028 -> Feb 29 2028
    leap_series = await ok(
        await creator_client.post(
            f"{BASE}/meeting-series",
            json={
                "title": "Leap Sync",
                "kind": "review",
                "frequency": "monthly",
                "interval": 1,
                "day_of_month": 31,
                "starts_at": "2028-01-31T14:00:00+00:00",
                "ends_at": "2028-01-31T15:00:00+00:00",
                "default_chair_user_id": str(chair),
            },
        ),
        201,
    )
    leap_m2 = await ok(await creator_client.post(f"{BASE}/meeting-series/{leap_series['id']}/next"), 201)
    assert leap_m2["starts_at"].startswith("2028-02-29T14:00:00")

    # Weekly biweekly series with ends_on boundary & visibility checks
    weekly = await ok(
        await creator_client.post(
            f"{BASE}/meeting-series",
            json={
                "title": "Biweekly Ops",
                "kind": "internal",
                "frequency": "weekly",
                "interval": 2,
                "weekday": 2,  # Wednesday
                "ends_on": "2026-03-20",
                "starts_at": "2026-03-04T11:00:00+00:00",
                "ends_at": "2026-03-04T12:00:00+00:00",
                "default_chair_user_id": str(chair),
            },
        ),
        201,
    )
    wid = weekly["id"]
    w2 = await ok(await creator_client.post(f"{BASE}/meeting-series/{wid}/next"), 201)
    assert w2["starts_at"].startswith("2026-03-18T11:00:00")
    # Next occurrence (2026-04-01) exceeds ends_on -> 422
    past_end = await creator_client.post(f"{BASE}/meeting-series/{wid}/next")
    assert past_end.status_code == 422

    # Visibility & creator-only PATCH on series
    mem_list = await ok(await member_client.get(f"{BASE}/meeting-series"))
    assert [s["id"] for s in mem_list["data"]] == [sid]
    other_list = await ok(await other_client.get(f"{BASE}/meeting-series"))
    assert other_list["data"] == []

    # Non-creator writer who cannot see gets 404; deactivate by creator succeeds & blocks /next
    assert (await other_client.patch(f"{BASE}/meeting-series/{sid}", json={"is_active": False})).status_code == 404
    stopped = await ok(await creator_client.patch(f"{BASE}/meeting-series/{sid}", json={"is_active": False}))
    assert stopped["is_active"] is False and stopped["next_starts_at"] is None
    assert (await creator_client.post(f"{BASE}/meeting-series/{sid}/next")).status_code == 409


async def test_matters_arising_and_related_record_filtering(client_as, identity):
    organizer, chair, taker = (uuid.uuid4() for _ in range(3))
    for uid, name in ((organizer, "Org"), (chair, "Chair"), (taker, "Taker")):
        identity.names[uid] = name

    org_client = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    taker_client = client_as(taker, permissions.MEETING_READ)

    project_id = uuid.uuid4()
    client_rec_id = uuid.uuid4()

    # Series A: M1 (2 weeks ago), M2 (1 week ago), M3 (1 hour ago)
    t1 = datetime.now(timezone.utc) - timedelta(days=14)
    series_a = await ok(
        await org_client.post(
            f"{BASE}/meeting-series",
            json={
                "title": "Project Steering",
                "kind": "review",
                "frequency": "weekly",
                "interval": 1,
                "starts_at": t1.isoformat(),
                "ends_at": (t1 + timedelta(hours=1)).isoformat(),
                "default_chair_user_id": str(chair),
                "default_minute_taker_user_id": str(taker),
                "related_type": "delivery.work_unit",
                "related_id": str(project_id),
            },
        ),
        201,
    )
    sa_id = series_a["id"]
    m1 = series_a["first_meeting"]
    m2 = await ok(
        await org_client.post(
            f"{BASE}/meeting-series/{sa_id}/next",
            json={
                "starts_at": (t1 + timedelta(days=7)).isoformat(),
                "ends_at": (t1 + timedelta(days=7, hours=1)).isoformat(),
            },
        ),
        201,
    )
    m3 = await ok(
        await org_client.post(
            f"{BASE}/meeting-series/{sa_id}/next",
            json={
                "starts_at": (t1 + timedelta(days=13)).isoformat(),
                "ends_at": (t1 + timedelta(days=13, hours=1)).isoformat(),
            },
        ),
        201,
    )

    # Unrelated series & standalone meeting with open action items (must NOT appear in Series A matters arising)
    other_series = await ok(
        await org_client.post(
            f"{BASE}/meeting-series",
            json={
                "title": "Client SteerCo",
                "kind": "client",
                "frequency": "weekly",
                "interval": 1,
                "starts_at": t1.isoformat(),
                "ends_at": (t1 + timedelta(hours=1)).isoformat(),
                "default_chair_user_id": str(chair),
                "default_minute_taker_user_id": str(taker),
                "related_type": "revenue.client",
                "related_id": str(client_rec_id),
            },
        ),
        201,
    )
    await ok(
        await taker_client.post(
            f"{BASE}/meetings/{other_series['first_meeting']['id']}/action-items",
            json={"description": "Other series open item", "owner_user_id": str(chair)},
        ),
        201,
    )

    # Add open, in_progress, done, and dropped items on M1; open item on M2 & M3
    m1_open = await ok(
        await taker_client.post(
            f"{BASE}/meetings/{m1['id']}/action-items",
            json={"description": "M1 still open", "owner_user_id": str(chair)},
        ),
        201,
    )
    m1_prog = await ok(
        await taker_client.post(
            f"{BASE}/meetings/{m1['id']}/action-items",
            json={"description": "M1 in progress", "owner_user_id": str(taker)},
        ),
        201,
    )
    await ok(
        await taker_client.patch(
            f"{BASE}/meetings/{m1['id']}/action-items/{m1_prog['id']}",
            json={"status": "in_progress"},
        )
    )
    m1_done = await ok(
        await taker_client.post(
            f"{BASE}/meetings/{m1['id']}/action-items",
            json={"description": "M1 done", "owner_user_id": str(chair)},
        ),
        201,
    )
    await ok(
        await taker_client.patch(
            f"{BASE}/meetings/{m1['id']}/action-items/{m1_done['id']}",
            json={"status": "done", "closure_note": "Finished"},
        )
    )
    m1_drop = await ok(
        await taker_client.post(
            f"{BASE}/meetings/{m1['id']}/action-items",
            json={"description": "M1 dropped", "owner_user_id": str(chair)},
        ),
        201,
    )
    await ok(
        await taker_client.patch(
            f"{BASE}/meetings/{m1['id']}/action-items/{m1_drop['id']}",
            json={"status": "dropped"},
        )
    )
    m2_open = await ok(
        await taker_client.post(
            f"{BASE}/meetings/{m2['id']}/action-items",
            json={"description": "M2 open", "owner_user_id": str(chair)},
        ),
        201,
    )
    await ok(
        await taker_client.post(
            f"{BASE}/meetings/{m3['id']}/action-items",
            json={"description": "M3 own open", "owner_user_id": str(chair)},
        ),
        201,
    )

    # Matters arising for M2 = only M1's open + in_progress (excludes M1 done/dropped, M2, M3, other series)
    ma_m2 = await ok(await taker_client.get(f"{BASE}/meetings/{m2['id']}/matters-arising"))
    assert [i["id"] for i in ma_m2["data"]] == [m1_open["id"], m1_prog["id"]]

    # Matters arising for M3 = M1's open + in_progress THEN M2's open (oldest first)
    ma_m3 = await ok(await taker_client.get(f"{BASE}/meetings/{m3['id']}/matters-arising"))
    assert [i["id"] for i in ma_m3["data"]] == [m1_open["id"], m1_prog["id"], m2_open["id"]]
    assert ma_m3["data"][0]["meeting_code"] == m1["code"]

    # Record link filtering on GET /meetings
    by_proj = await ok(
        await org_client.get(
            f"{BASE}/meetings",
            params={"related_type": "delivery.work_unit", "related_id": str(project_id)},
        )
    )
    assert {m["id"] for m in by_proj["data"]} == {m1["id"], m2["id"], m3["id"]}
    by_client = await ok(
        await org_client.get(
            f"{BASE}/meetings",
            params={"related_type": "revenue.client", "related_id": str(client_rec_id)},
        )
    )
    assert {m["id"] for m in by_client["data"]} == {other_series["first_meeting"]["id"]}
    bad_rel = await org_client.post(
        f"{BASE}/meetings",
        json=_meeting_payload(chair, related_type="invalid.type", related_id=str(uuid.uuid4())),
    )
    assert bad_rel.status_code == 422


async def test_pause2_company_timezone_in_pdf_notifications_email_and_series(
    client_as, identity, communication, caplog
):
    from services import minutes_pdf

    organizer, chair, taker, member = (uuid.uuid4() for _ in range(4))
    for uid, name in ((organizer, "Org"), (chair, "Chair"), (taker, "Taker"), (member, "Mem")):
        identity.names[uid] = name
    identity.timezones[TEST_ORG_ID] = "Asia/Kolkata"

    org_client = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    chair_client = client_as(chair, permissions.MEETING_READ)
    taker_client = client_as(taker, permissions.MEETING_READ)

    # 2026-03-31T21:30:00Z == 2026-04-01 03:00 IST (1st of April, a 30-day month)
    start_utc = datetime(2026, 3, 31, 21, 30, tzinfo=timezone.utc)
    end_utc = datetime(2026, 3, 31, 22, 30, tzinfo=timezone.utc)
    series = await ok(
        await org_client.post(
            f"{BASE}/meeting-series",
            json={
                "title": "IST Early Morning Monthly",
                "kind": "internal",
                "frequency": "monthly",
                "interval": 1,
                "starts_at": start_utc.isoformat(),
                "ends_at": end_utc.isoformat(),
                "default_chair_user_id": str(chair),
                "default_minute_taker_user_id": str(taker),
                "default_attendees": [{"user_id": str(member)}],
                "agenda": [{"title": "Status", "standing": True}],
            },
        ),
        201,
    )
    assert series["day_of_month"] == 1
    first = series["first_meeting"]
    mid = first["id"]
    a1 = first["agenda"][0]["id"]

    # Notification shows local IST date/time (01 Apr 2026 03:00 IST), not UTC previous day!
    assert "01 Apr 2026 03:00 IST" in communication.notifications[0]["body"]

    # Series next dates stay on the 1st in IST for 3 consecutive months (Apr -> May -> Jun -> Jul)
    m2 = await ok(await org_client.post(f"{BASE}/meeting-series/{series['id']}/next"), 201)
    m3 = await ok(await org_client.post(f"{BASE}/meeting-series/{series['id']}/next"), 201)
    m4 = await ok(await org_client.post(f"{BASE}/meeting-series/{series['id']}/next"), 201)
    assert m2["starts_at"].startswith("2026-04-30T21:30:00")  # May 1 03:00 IST
    assert m3["starts_at"].startswith("2026-05-31T21:30:00")  # Jun 1 03:00 IST (30-day month)
    assert m4["starts_at"].startswith("2026-06-30T21:30:00")  # Jul 1 03:00 IST (after 30-day month)

    # Approve first meeting and verify snapshot timezone, rendered HTML, and email subject date
    chair_att = next(att for att in first["attendees"] if att["user_id"] == str(chair))
    await ok(
        await taker_client.put(
            f"{BASE}/meetings/{mid}/attendance",
            json=[{"attendee_id": chair_att["id"], "attendance": "present"}],
        )
    )
    await ok(await taker_client.patch(f"{BASE}/meetings/{mid}/agenda/{a1}/proceedings", json={"proceedings": "Notes"}))
    await ok(await taker_client.post(f"{BASE}/meetings/{mid}/minutes/submit"))
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/approve"))

    await ok(
        await chair_client.post(
            f"{BASE}/meetings/{mid}/minutes/1/send",
            json={"extra_emails": ["ext@acme.test"]},
        )
    )
    assert communication.emails[-1]["subject"] == "Minutes: IST Early Morning Monthly (01 Apr 2026)"

    # Verify fallback to Asia/Kolkata with warning when Identity cannot answer timezone
    from services.local_time import clear_cache, organization_zone

    clear_cache()
    identity.down = True
    with caplog.at_level("WARNING", logger="management.local_time"):
        zone = await organization_zone(identity, TEST_ORG_ID)
    assert zone.key == "Asia/Kolkata"
    assert any("falling back" in rec.message.lower() or "using asia/kolkata" in rec.message.lower() for rec in caplog.records)
    identity.down = False

    # Verify minutes HTML uses snapshot's stored timezone cleanly even across zones
    html = minutes_pdf.minutes_html(
        {
            "version": 1,
            "timezone": "Asia/Kolkata",
            "approved_by": {"id": str(chair), "name": "Chair"},
            "approved_at": "2026-03-31T22:00:00+00:00",
            "meeting": {
                "code": "MTG-2026-0001",
                "title": "Early Sync",
                "kind": "internal",
                "starts_at": start_utc.isoformat(),
                "ends_at": end_utc.isoformat(),
                "chair": {"id": str(chair), "name": "Chair"},
                "minute_taker": {"id": str(taker), "name": "Taker"},
            },
            "attendees": [],
            "agenda": [],
            "decisions": [],
            "action_items": [],
        },
        draft=False,
    )
    assert "01 Apr 2026" in html
    assert "03:00–04:00 IST" in html
    assert "on 01 Apr 2026" in html


async def test_pause2_people_directory_unavailable_and_former_member(client_as, db_session, identity):
    from sqlalchemy import select
    from models.meeting import MeetingMinutes
    from services import minutes_pdf

    organizer, chair, former_uid = (uuid.uuid4() for _ in range(3))
    identity.names[organizer] = "Org"
    identity.names[chair] = "Chair"
    identity.names[former_uid] = "Leaving Person"

    org_client = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    chair_client = client_as(chair, permissions.MEETING_READ)

    past_start = datetime.now(timezone.utc) - timedelta(hours=2)
    meeting = await ok(
        await org_client.post(
            f"{BASE}/meetings",
            json=_meeting_payload(
                chair,
                title="Departure Check",
                starts_at=past_start,
                attendees=[{"user_id": str(former_uid)}],
                agenda=[{"title": "Handover", "presenter_user_id": str(former_uid)}],
            ),
        ),
        201,
    )
    mid = meeting["id"]
    a1 = meeting["agenda"][0]["id"]
    chair_att = next(att for att in meeting["attendees"] if att["user_id"] == str(chair))
    await ok(
        await chair_client.put(
            f"{BASE}/meetings/{mid}/attendance",
            json=[{"attendee_id": chair_att["id"], "attendance": "present"}],
        )
    )
    await ok(await chair_client.patch(f"{BASE}/meetings/{mid}/agenda/{a1}/proceedings", json={"proceedings": "Done"}))
    await ok(
        await chair_client.post(
            f"{BASE}/meetings/{mid}/action-items",
            json={"agenda_item_id": a1, "description": "Wrap up", "owner_user_id": str(former_uid)},
        ),
        201,
    )
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/submit"))

    # When Identity people endpoint is down -> 503 PEOPLE_DIRECTORY_UNAVAILABLE, zero DB mutations
    identity.people_down = True
    failed = await chair_client.post(f"{BASE}/meetings/{mid}/minutes/approve")
    assert failed.status_code == 503 and failed.json()["detail"]["code"] == "PEOPLE_DIRECTORY_UNAVAILABLE"
    after_fail = await ok(await chair_client.get(f"{BASE}/meetings/{mid}"))
    assert after_fail["status"] == "minutes_review" and after_fail["current_minutes_version"] == 0
    assert (
        await db_session.execute(select(MeetingMinutes).where(MeetingMinutes.meeting_id == uuid.UUID(mid)))
    ).scalars().all() == []

    # Identity recovers, but former_uid left the organization (missing from /internal/people)
    identity.people_down = False
    del identity.names[former_uid]

    approved = await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/approve"))
    assert approved["status"] == "approved"
    v1 = (
        await db_session.execute(select(MeetingMinutes).where(MeetingMinutes.meeting_id == uuid.UUID(mid)))
    ).scalar_one()
    former_att_snap = next(a for a in v1.snapshot["attendees"] if a["user_id"] == str(former_uid))
    assert former_att_snap["name"] == "Former member"
    assert v1.snapshot["agenda"][0]["presenter"]["name"] == "Former member"
    assert v1.snapshot["action_items"][0]["owner_name"] == "Former member"
    rendered = minutes_pdf.minutes_html(v1.snapshot, draft=False)
    assert str(former_uid) not in rendered
    assert "Former member" in rendered


async def test_pause2_action_item_task_generation_reassign_and_retry(client_as, db_session, identity, delivery):
    from exceptions import UpstreamServiceUnavailableError
    from sqlalchemy import select
    from models.meeting import MeetingActionItem

    organizer, chair, owner1, owner2 = (uuid.uuid4() for _ in range(4))
    for uid, name in ((organizer, "Org"), (chair, "Chair"), (owner1, "Owner1"), (owner2, "Owner2")):
        identity.names[uid] = name

    org_client = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    chair_client = client_as(chair, permissions.MEETING_READ)
    past_start = datetime.now(timezone.utc) - timedelta(hours=2)

    meeting = await ok(
        await org_client.post(
            f"{BASE}/meetings",
            json=_meeting_payload(chair, starts_at=past_start, agenda=[{"title": "Tasks"}]),
        ),
        201,
    )
    mid = meeting["id"]
    a1 = meeting["agenda"][0]["id"]
    chair_att = next(att for att in meeting["attendees"] if att["user_id"] == str(chair))
    await ok(
        await chair_client.put(
            f"{BASE}/meetings/{mid}/attendance",
            json=[{"attendee_id": chair_att["id"], "attendance": "present"}],
        )
    )
    await ok(await chair_client.patch(f"{BASE}/meetings/{mid}/agenda/{a1}/proceedings", json={"proceedings": "Notes"}))
    ai = await ok(
        await chair_client.post(
            f"{BASE}/meetings/{mid}/action-items",
            json={"agenda_item_id": a1, "description": "Migrate DB", "owner_user_id": str(owner1)},
        ),
        201,
    )
    ai_id = ai["id"]
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/submit"))

    # Approval v1 -> generation 0 key
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/approve"))
    assert delivery.upserts[-1]["link_key"] == f"management.meeting_action:{ai_id}"

    # Reopen + reassign owner -> closes gen 0, increments generation to 1, clears delivery_task_id
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/reopen", json={"reason": "Wrong owner"}))
    delivery.closed.clear()
    reassigned = await ok(
        await chair_client.patch(
            f"{BASE}/meetings/{mid}/action-items/{ai_id}",
            json={"owner_user_id": str(owner2)},
        )
    )
    assert reassigned["delivery_task_id"] is None and reassigned["task_sync"] == "none"
    assert len(delivery.closed) == 1
    assert delivery.closed[0]["link_key"] == f"management.meeting_action:{ai_id}"
    assert meeting["code"] in delivery.closed[0]["note"]

    # Approval v2 -> creates gen 1 key with owner2
    upserts_before_v2 = len(delivery.upserts)
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/submit"))
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/approve"))
    assert len(delivery.upserts) == upserts_before_v2 + 1
    assert delivery.upserts[-1]["link_key"] == f"management.meeting_action:{ai_id}:1"
    assert delivery.upserts[-1]["assignee_user_id"] == owner2

    # Second reopen + due_on change while Delivery is healthy -> closes :1, uses generation 2 on v3 approve
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/reopen", json={"reason": "Extend date"}))
    delivery.closed.clear()
    await ok(
        await chair_client.patch(
            f"{BASE}/meetings/{mid}/action-items/{ai_id}",
            json={"due_on": "2030-07-01"},
        )
    )
    assert delivery.closed[-1]["link_key"] == f"management.meeting_action:{ai_id}:1"
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/submit"))
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/approve"))
    assert delivery.upserts[-1]["link_key"] == f"management.meeting_action:{ai_id}:2"
    assert delivery.upserts[-1]["due_at"].isoformat() == "2030-07-01T23:59:59+00:00"

    # Third reopen + reassign while Delivery is DOWN -> close fails cleanly, change kept, task_sync=failed
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/reopen", json={"reason": "Retry failure path"}))
    delivery.closed.clear()
    delivery.fail_with = UpstreamServiceUnavailableError("delivery")
    failed_edit = await ok(
        await chair_client.patch(
            f"{BASE}/meetings/{mid}/action-items/{ai_id}",
            json={"owner_user_id": str(owner1)},
        )
    )
    assert failed_edit["owner_user_id"] == str(owner1)
    assert failed_edit["delivery_task_id"] is None
    assert failed_edit["task_sync"] == "failed"

    db_item = (
        await db_session.execute(select(MeetingActionItem).where(MeetingActionItem.id == uuid.UUID(ai_id)))
    ).scalar_one()
    assert db_item.task_generation == 3
    assert db_item.stale_task_link_key == f"management.meeting_action:{ai_id}:2"

    # Re-approve still down, then Delivery recovers -> sync-tasks closes stale :2 AND creates :3
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/submit"))
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/approve"))

    delivery.fail_with = None
    retried = await ok(await chair_client.post(f"{BASE}/meetings/{mid}/action-items/sync-tasks"))
    assert retried["action_items"][0]["task_sync"] == "created"
    assert retried["action_items"][0]["delivery_task_id"] is not None
    assert [c["link_key"] for c in delivery.closed] == [f"management.meeting_action:{ai_id}:2"]
    assert delivery.upserts[-1]["link_key"] == f"management.meeting_action:{ai_id}:3"
    await db_session.refresh(db_item)
    assert db_item.stale_task_link_key is None


async def test_pause2_rerendered_pdfs_match_approval_date_across_store_download_and_send(
    client_as, db_session, identity, documents, communication, monkeypatch
):
    from sqlalchemy import select
    from models.meeting import MeetingMinutes
    from services import minutes_pdf

    organizer, chair = (uuid.uuid4() for _ in range(2))
    identity.names[organizer] = "Org"
    identity.names[chair] = "Chair"
    identity.timezones[TEST_ORG_ID] = "Asia/Kolkata"

    org_client = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    chair_client = client_as(chair, permissions.MEETING_READ)
    past_start = datetime(2025, 11, 5, 10, 0, tzinfo=timezone.utc)

    meeting = await ok(
        await org_client.post(
            f"{BASE}/meetings",
            json=_meeting_payload(
                chair,
                title="Determinism Check",
                starts_at=past_start,
                ends_at=(past_start + timedelta(hours=1)).isoformat(),
                agenda=[{"title": "Check"}],
            ),
        ),
        201,
    )
    mid = meeting["id"]
    a1 = meeting["agenda"][0]["id"]
    chair_att = next(att for att in meeting["attendees"] if att["user_id"] == str(chair))
    await ok(
        await chair_client.put(
            f"{BASE}/meetings/{mid}/attendance",
            json=[{"attendee_id": chair_att["id"], "attendance": "present"}],
        )
    )
    await ok(await chair_client.patch(f"{BASE}/meetings/{mid}/agenda/{a1}/proceedings", json={"proceedings": "OK"}))
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/submit"))
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/approve"))

    # Backdate approved_at in DB to 2025-11-10 UTC (= 10 Nov 2025 IST) and capture generated_on passed to minutes_html
    row = (
        await db_session.execute(select(MeetingMinutes).where(MeetingMinutes.meeting_id == uuid.UUID(mid)))
    ).scalar_one()
    row.approved_at = datetime(2025, 11, 10, 12, 0, tzinfo=timezone.utc)
    await db_session.commit()

    seen_dates: list[Optional[date]] = []
    orig_html = minutes_pdf.minutes_html

    def capture_html(snapshot, *, draft: bool, generated_on=None):
        seen_dates.append(generated_on)
        return orig_html(snapshot, draft=draft, generated_on=generated_on)

    monkeypatch.setattr(minutes_pdf, "minutes_html", capture_html)

    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/1/store-pdf"))
    pdf_dl = await chair_client.get(f"{BASE}/meetings/{mid}/minutes/1/pdf")
    assert pdf_dl.status_code == 200
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/1/send", json={"extra_emails": ["x@y.test"]}))

    assert seen_dates == [date(2025, 11, 10), date(2025, 11, 10), date(2025, 11, 10)]


async def test_meeting_people_returns_sorted_ids_and_names_or_503(client_as, identity):
    zoe, amy = uuid.uuid4(), uuid.uuid4()
    identity.names = {zoe: "Zoe Patel", amy: "Amy Rao"}

    writer = client_as(uuid.uuid4(), permissions.MEETING_WRITE)
    res = await ok(await writer.get(f"{BASE}/meeting-people"))
    assert res["data"] == [
        {"id": str(amy), "name": "Amy Rao"},
        {"id": str(zoe), "name": "Zoe Patel"},
    ]
    assert all(set(row.keys()) == {"id", "name"} for row in res["data"])

    identity.people_down = True
    down = await writer.get(f"{BASE}/meeting-people")
    assert down.status_code == 503
    assert down.json()["detail"]["code"] == "PEOPLE_DIRECTORY_UNAVAILABLE"


async def test_related_type_revenue_client_syncs_and_validates_client_id(client_as, identity):
    chair = uuid.uuid4()
    organizer = uuid.uuid4()
    identity.names[chair] = "Chair"
    identity.names[organizer] = "Organizer"
    org_client = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)

    cid1, cid2 = uuid.uuid4(), uuid.uuid4()
    # Auto-sets client_id when related_type is revenue.client and client_id is omitted
    created = await ok(
        await org_client.post(
            f"{BASE}/meetings",
            json=_meeting_payload(chair, related_type="revenue.client", related_id=str(cid1)),
        ),
        201,
    )
    assert created["client_id"] == str(cid1)

    # Rejects mismatched client_id on create and patch
    bad_create = await org_client.post(
        f"{BASE}/meetings",
        json=_meeting_payload(
            chair, related_type="revenue.client", related_id=str(cid1), client_id=str(cid2)
        ),
    )
    assert bad_create.status_code == 422

    bad_patch = await org_client.patch(
        f"{BASE}/meetings/{created['id']}",
        json={"related_type": "revenue.client", "related_id": str(cid2)},
    )
    assert bad_patch.status_code == 422

    # Accepts revenue.lead, revenue.opportunity, revenue.contract with client_id
    for rtype in ("revenue.lead", "revenue.opportunity", "revenue.contract"):
        rid = uuid.uuid4()
        m = await ok(
            await org_client.post(
                f"{BASE}/meetings",
                json=_meeting_payload(
                    chair, related_type=rtype, related_id=str(rid), client_id=str(cid1)
                ),
            ),
            201,
        )
        assert (m["related_type"], m["related_id"], m["client_id"]) == (rtype, str(rid), str(cid1))


async def _prepare_for_approval(client_as, identity, *, chair, taker=None, organizer=None, **meeting_fields):
    organizer = organizer or chair
    taker = taker or chair
    for uid, label in ((chair, "Chair"), (taker, "Taker"), (organizer, "Organizer")):
        identity.names[uid] = label
    org_client = client_as(organizer, permissions.MEETING_READ, permissions.MEETING_WRITE)
    chair_client = client_as(chair, permissions.MEETING_READ)
    taker_client = client_as(taker, permissions.MEETING_READ)
    past = datetime(2025, 10, 10, 9, 0, tzinfo=timezone.utc)
    created = await ok(
        await org_client.post(
            f"{BASE}/meetings",
            json=_meeting_payload(
                chair,
                minute_taker_user_id=str(taker),
                starts_at=past,
                ends_at=(past + timedelta(hours=1)).isoformat(),
                agenda=[{"title": "Review"}],
                **meeting_fields,
            ),
        ),
        201,
    )
    mid = created["id"]
    a1 = created["agenda"][0]["id"]
    chair_att = next(att for att in created["attendees"] if att["user_id"] == str(chair))
    await ok(
        await taker_client.put(
            f"{BASE}/meetings/{mid}/attendance",
            json=[{"attendee_id": chair_att["id"], "attendance": "present"}],
        )
    )
    await ok(await taker_client.patch(f"{BASE}/meetings/{mid}/agenda/{a1}/proceedings", json={"proceedings": "OK"}))
    return mid, chair_client, taker_client


async def test_approve_minutes_syncs_sales_and_client_history_and_handles_v2(
    client_as, identity, documents, communication, delivery, revenue_activities
):
    from exceptions import UpstreamServiceUnavailableError

    chair, taker, member = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    identity.names[member] = "Member"
    opp_id, cust_id, proj_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    # 1. Meeting linked to opportunity of customer X -> one call (opportunity only), capped at 5 decisions
    mid, chair_client, taker_client = await _prepare_for_approval(
        client_as,
        identity,
        chair=chair,
        taker=taker,
        title="Opp QBR",
        related_type="revenue.opportunity",
        related_id=str(opp_id),
        client_id=str(cust_id),
    )
    for i in range(6):
        await ok(
            await taker_client.post(f"{BASE}/meetings/{mid}/decisions", json={"text": f"Decision {i + 1}"}),
            201,
        )
    await ok(await taker_client.post(f"{BASE}/meetings/{mid}/minutes/submit"))
    approved = await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/approve"))
    assert approved["history_sync"] == "done"
    assert [(c["subject_type"], c["subject_id"]) for c in revenue_activities.calls] == [
        ("revenue.opportunity", opp_id),
    ]
    summary = revenue_activities.calls[0]["summary"]
    assert summary.startswith("Minutes v1 approved: Opp QBR\n- Decision 1")
    assert "Decision 5" in summary and "Decision 6" not in summary
    assert revenue_activities.calls[0]["owner_user_id"] == chair
    assert revenue_activities.calls[0]["meeting_id"] == uuid.UUID(mid)

    # Reopen and approve v2 -> calls again with v2 summary (still one call)
    revenue_activities.calls.clear()
    await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/reopen", json={"reason": "Add follow-up"}))
    await ok(await taker_client.post(f"{BASE}/meetings/{mid}/minutes/submit"))
    approved_v2 = await ok(await chair_client.post(f"{BASE}/meetings/{mid}/minutes/approve"))
    assert approved_v2["history_sync"] == "done"
    assert [(c["subject_type"], c["subject_id"]) for c in revenue_activities.calls] == [
        ("revenue.opportunity", opp_id),
    ]
    assert revenue_activities.calls[0]["summary"].startswith("Minutes v2 approved: Opp QBR")

    # 2. Meeting on a project with client_id -> one call (customer only)
    revenue_activities.calls.clear()
    proj_mid, proj_chair, proj_taker = await _prepare_for_approval(
        client_as,
        identity,
        chair=chair,
        taker=taker,
        title="Project Sync",
        related_type="delivery.work_unit",
        related_id=str(proj_id),
        client_id=str(cust_id),
    )
    await ok(await proj_taker.post(f"{BASE}/meetings/{proj_mid}/minutes/submit"))
    proj_approved = await ok(await proj_chair.post(f"{BASE}/meetings/{proj_mid}/minutes/approve"))
    assert proj_approved["history_sync"] == "done"
    assert [(c["subject_type"], c["subject_id"]) for c in revenue_activities.calls] == [("revenue.client", cust_id)]

    # 3. Meeting with no sales link and no client_id -> zero calls, history_sync remains "none"
    revenue_activities.calls.clear()
    int_mid, int_chair, int_taker = await _prepare_for_approval(
        client_as, identity, chair=chair, taker=taker, title="Internal Sync"
    )
    await ok(await int_taker.post(f"{BASE}/meetings/{int_mid}/minutes/submit"))
    int_approved = await ok(await int_chair.post(f"{BASE}/meetings/{int_mid}/minutes/approve"))
    assert int_approved["history_sync"] == "none"
    assert revenue_activities.calls == []

    # 4. Revenue failure -> approval succeeds with history_sync: "failed"; retry endpoint fixes it
    revenue_activities.calls.clear()
    revenue_activities.fail_with = UpstreamServiceUnavailableError("revenue")
    fail_mid, fail_chair, fail_taker = await _prepare_for_approval(
        client_as,
        identity,
        chair=chair,
        taker=taker,
        title="Retry Sync Meeting",
        related_type="revenue.contract",
        related_id=str(uuid.uuid4()),
        client_id=str(cust_id),
        attendees=[{"user_id": str(member)}],
    )
    # Non-approved meeting rejects history retry (409)
    pre_sync = await fail_chair.post(f"{BASE}/meetings/{fail_mid}/history/sync")
    assert pre_sync.status_code == 409

    await ok(await fail_taker.post(f"{BASE}/meetings/{fail_mid}/minutes/submit"))
    failed_app = await ok(await fail_chair.post(f"{BASE}/meetings/{fail_mid}/minutes/approve"))
    assert failed_app["status"] == "approved"
    assert failed_app["history_sync"] == "failed"

    # Regular member attendee gets 403; outsider gets 404; minute-taker succeeds
    member_client = client_as(member, permissions.MEETING_READ)
    assert (await member_client.post(f"{BASE}/meetings/{fail_mid}/history/sync")).status_code == 403
    stranger = uuid.uuid4()
    identity.names[stranger] = "Stranger"
    stranger_client = client_as(stranger, permissions.MEETING_READ)
    assert (await stranger_client.post(f"{BASE}/meetings/{fail_mid}/history/sync")).status_code == 404

    revenue_activities.fail_with = None
    retried = await ok(await fail_taker.post(f"{BASE}/meetings/{fail_mid}/history/sync"))
    assert retried["history_sync"] == "done"
    assert len(revenue_activities.calls) == 1
    assert revenue_activities.calls[0]["subject_type"] == "revenue.contract"


async def test_revenue_activity_client_http_contract():
    import json
    import httpx
    from services.revenue_client import RevenueActivityClient
    from exceptions import UpstreamServiceUnavailableError

    seen: list[tuple[str, str, dict, str]] = []
    client_id = uuid.uuid4()
    meeting_id = uuid.uuid4()
    owner_id = uuid.uuid4()
    when = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                request.method,
                request.url.path,
                json.loads(request.content.decode()),
                request.headers.get("X-FBOS-Internal-Token", ""),
            )
        )
        return httpx.Response(201, json={"id": str(uuid.uuid4())})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://revenue:8000"
    ) as http:
        client = RevenueActivityClient(http, "sec-tok")
        res = await client.log_meeting_activity(
            organization_id=TEST_ORG_ID,
            subject_type="revenue.client",
            subject_id=client_id,
            meeting_id=meeting_id,
            occurred_at=when,
            summary="Minutes v1 approved: Review",
            owner_user_id=owner_id,
            outcome="Minutes v1 approved",
        )
    assert res is not None
    method, path, body, tok = seen[0]
    assert (method, path, tok) == ("POST", "/api/revenue/v1/internal/activities", "sec-tok")
    assert body["activity_type"] == "meeting"
    assert body["meeting_id"] == str(meeting_id)
    assert body["source"] == {
        "type": "management.meeting",
        "id": str(meeting_id),
    }

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(503)), base_url="http://revenue:8000"
    ) as bad_http:
        bad_client = RevenueActivityClient(bad_http, "sec-tok")
        with pytest.raises(UpstreamServiceUnavailableError):
            await bad_client.log_meeting_activity(
                organization_id=TEST_ORG_ID,
                subject_type="revenue.client",
                subject_id=client_id,
                meeting_id=meeting_id,
                occurred_at=when,
                summary="Down",
                owner_user_id=owner_id,
            )









