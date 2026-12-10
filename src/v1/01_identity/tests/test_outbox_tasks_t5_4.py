"""Tests for T5-4: Identity outbox table, invitation task events, and outbox retry."""

from datetime import datetime, timedelta, timezone
import json
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.auth import UserCredential
from models.outbox import Outbox
from services.outbox_tasks import CLOSE_EVENT, UPSERT_EVENT, relay_pending
from tests.conftest import TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/identity/v1"


async def test_invite_sent_accepted_and_revoked_enqueue_outbox_and_retry(async_client, db_session, test_engine):
    # 1. Invite employee -> queues identity.user.invited task for inviter
    inv1 = await async_client.post(
        f"{BASE}/users",
        json={
            "name": "Ravi Dev",
            "email": "ravi.invite@example.com",
            "user_type": "employee",
        },
    )
    assert inv1.status_code == 201, inv1.text
    u1 = inv1.json()
    u1_id = u1["id"]

    cred1 = (
        await db_session.execute(select(UserCredential).where(UserCredential.user_id == uuid.UUID(u1_id)))
    ).scalar_one()
    assert cred1.invitation_token

    # 2. Accept invitation -> closes task with outcome='accepted'
    acc = await async_client.post(
        f"{BASE}/auth/invitations/accept",
        json={"token": cred1.invitation_token, "password": "StrongPassword!1234"},
    )
    assert acc.status_code == 204, acc.text

    # 3. Invite another employee and revoke/deactivate before acceptance -> closes with outcome='revoked'
    inv2 = await async_client.post(
        f"{BASE}/users",
        json={
            "name": "Priya Revoked",
            "email": "priya.revoked@example.com",
            "user_type": "employee",
        },
    )
    assert inv2.status_code == 201, inv2.text
    u2 = inv2.json()
    u2_id = u2["id"]

    deact = await async_client.post(
        f"{BASE}/users/{u2_id}/deactivate",
        json={"reason": "Withdrawn offer"},
        headers={"If-Match": f'"{u2["version"]}"'},
    )
    assert deact.status_code == 200, deact.text

    rows = (await db_session.execute(select(Outbox).order_by(Outbox.created_at, Outbox.id))).scalars().all()
    upserts = [r.payload for r in rows if r.event_type == UPSERT_EVENT]
    closes = [r.payload for r in rows if r.event_type == CLOSE_EVENT]

    inv1_task = next(p for p in upserts if p["link_key"] == f"identity.invite:{u1_id}:join")
    assert inv1_task["event_key"] == "identity.user.invited"
    assert inv1_task["assignee_user_id"] == str(TEST_USER_ID)
    assert inv1_task["due_in_days"] == 3
    assert "Ravi Dev" in inv1_task["title"]

    assert any(p["link_key"] == f"identity.invite:{u2_id}:join" for p in upserts)
    assert any(p["link_key"] == f"identity.invite:{u1_id}:join" and p["outcome"] == "accepted" for p in closes)
    assert any(p["link_key"] == f"identity.invite:{u2_id}:join" and p["outcome"] == "revoked" for p in closes)

    # 4. Delivery offline -> deferred with backoff, succeeds once Delivery returns
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    up = False
    delivered = []

    def handler(request: httpx.Request) -> httpx.Response:
        if not up:
            return httpx.Response(503, text="delivery unreachable")
        delivered.append((request.url.path, json.loads(request.content.decode())))
        return httpx.Response(200, json={"created": True, "link_key": "x"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://delivery") as http:
        t0 = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
        res1 = await relay_pending(factory, http, "tok", now=t0)
        assert res1 == {"sent": 0, "deferred": 4}
        assert await relay_pending(factory, http, "tok", now=t0 + timedelta(seconds=10)) == {"sent": 0, "deferred": 0}
        up = True
        res2 = await relay_pending(factory, http, "tok", now=t0 + timedelta(minutes=2))
        assert res2 == {"sent": 4, "deferred": 0}
    assert len(delivered) == 4
