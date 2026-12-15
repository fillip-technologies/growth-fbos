"""Tests for DEL-6: client-admin lead deletion and impact preview."""

from datetime import datetime, timezone
import uuid

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from database.session import get_db_session
from dependencies import get_actor
from main import app
from models.activity import Activity
from models.client import Client
from models.lead import Lead, LeadEvent
from models.lead_import import LeadImport, LeadImportRow
from models.opportunity import Opportunity
import permissions
from schemas.deletion import ImpactRow
from services.audit_client import audit_client
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/revenue/v1"


async def _seed_lead_graph(db: AsyncSession, org_id: uuid.UUID = TEST_ORG_ID) -> dict[str, uuid.UUID]:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    client = Client(
        organization_id=org_id,
        code=f"CUST-{uuid.uuid4().hex[:6]}",
        name="Converted Co",
        client_type="company",
        owner_user_id=TEST_USER_ID,
    )
    db.add(client)
    await db.flush()

    lead = Lead(
        organization_id=org_id,
        client_id=client.id,
        name="Priya Nair",
        contact_email="priya@example.com",
        owner_user_id=TEST_USER_ID,
        status="qualified",
    )
    other_lead = Lead(
        organization_id=org_id,
        name="Keep Me Lead",
        owner_user_id=TEST_USER_ID,
        status="new",
    )
    db.add_all([lead, other_lead])
    await db.flush()

    ev1 = LeadEvent(
        organization_id=org_id,
        lead_id=lead.id,
        event="created",
        actor_user_id=TEST_USER_ID,
        occurred_at=now,
    )
    ev2 = LeadEvent(
        organization_id=org_id,
        lead_id=other_lead.id,
        event="created",
        actor_user_id=TEST_USER_ID,
        occurred_at=now,
    )
    act1 = Activity(
        organization_id=org_id,
        subject_type="commercial.lead",
        subject_id=lead.id,
        activity_type="call",
        owner_user_id=TEST_USER_ID,
    )
    act2 = Activity(
        organization_id=org_id,
        subject_type="commercial.lead",
        subject_id=other_lead.id,
        activity_type="call",
        owner_user_id=TEST_USER_ID,
    )
    opp = Opportunity(
        organization_id=org_id,
        client_id=client.id,
        lead_id=lead.id,
        name="Website Redesign",
        owner_user_id=TEST_USER_ID,
    )
    imp = LeadImport(
        organization_id=org_id,
        file_name="leads.csv",
        total_rows=1,
        started_by=TEST_USER_ID,
    )
    db.add(imp)
    await db.flush()
    imp_row = LeadImportRow(
        import_id=imp.id,
        row_no=2,
        data={"name": "Priya Nair"},
        action="create",
        outcome="created",
        lead_id=lead.id,
    )
    db.add_all([ev1, ev2, act1, act2, opp, imp_row])
    await db.commit()
    return {
        "client_id": client.id,
        "lead_id": lead.id,
        "other_lead_id": other_lead.id,
        "opp_id": opp.id,
        "imp_row_id": imp_row.id,
    }


async def test_lead_deletion_impact_and_cascade(
    async_client, db_session: AsyncSession, fake_subject_cleanup, monkeypatch
):
    seeded = await _seed_lead_graph(db_session)
    lead_id = seeded["lead_id"]

    fake_subject_cleanup.add_impact(
        "delivery",
        "lead",
        lead_id,
        deletes=[ImpactRow(kind="tasks", label="Tasks", count=2)],
    )
    fake_subject_cleanup.unavailable_services.add("documents")

    imp_res = await async_client.get(f"{BASE}/leads/{lead_id}/deletion-impact")
    assert imp_res.status_code == 200
    imp = imp_res.json()
    assert imp["subject_type"] == "lead"
    assert imp["name"] == "Priya Nair"
    assert imp["can_delete"] is True
    assert {r["kind"]: r["count"] for r in imp["deletes"]} == {
        "lead_events": 1,
        "activities": 1,
        "tasks": 2,
        "unknown": 0,
    }
    assert {r["kind"]: r["count"] for r in imp["unlinks"]} == {"opportunities": 1}

    audit_events: list[dict] = []
    monkeypatch.setattr(audit_client, "record", lambda *a, **kw: audit_events.append({"args": a, "kw": kw}))

    del_res = await async_client.delete(f"{BASE}/leads/{lead_id}")
    assert del_res.status_code == 204

    assert (await db_session.get(Lead, lead_id)) is None
    assert (await db_session.get(Lead, seeded["other_lead_id"])) is not None
    assert (await db_session.get(Client, seeded["client_id"])) is not None

    opp = await db_session.get(Opportunity, seeded["opp_id"])
    assert opp is not None
    assert opp.lead_id is None

    imp_row = await db_session.get(LeadImportRow, seeded["imp_row_id"])
    assert imp_row is not None
    assert imp_row.lead_id is None

    assert (
        await db_session.execute(
            select(func.count()).select_from(LeadEvent).where(LeadEvent.lead_id == lead_id)
        )
    ).scalar_one() == 0
    assert (
        await db_session.execute(
            select(func.count()).select_from(LeadEvent).where(LeadEvent.lead_id == seeded["other_lead_id"])
        )
    ).scalar_one() == 1
    assert (
        await db_session.execute(
            select(func.count()).select_from(Activity).where(Activity.subject_id == lead_id)
        )
    ).scalar_one() == 0
    assert (
        await db_session.execute(
            select(func.count()).select_from(Activity).where(Activity.subject_id == seeded["other_lead_id"])
        )
    ).scalar_one() == 1

    assert (TEST_ORG_ID, "lead", lead_id, None) in fake_subject_cleanup.delete_calls
    assert len(audit_events) == 1
    assert audit_events[0]["kw"]["event_type"] == "lead.deleted"
    assert audit_events[0]["kw"]["action"] == "delete"
    assert audit_events[0]["kw"]["subject_id"] == lead_id

    # Second delete -> 404
    assert (await async_client.delete(f"{BASE}/leads/{lead_id}")).status_code == 404


async def test_lead_delete_fails_closed_when_peer_cleanup_fails(
    async_client, db_session: AsyncSession, fake_subject_cleanup
):
    seeded = await _seed_lead_graph(db_session)
    lead_id = seeded["lead_id"]

    fake_subject_cleanup.fail_on_delete = True
    res = await async_client.delete(f"{BASE}/leads/{lead_id}")
    assert res.status_code == 503
    assert res.json()["detail"]["code"] == "DELETE_INCOMPLETE"
    assert (await db_session.get(Lead, lead_id)) is not None
    assert (await db_session.get(Opportunity, seeded["opp_id"])).lead_id == lead_id


async def test_lead_delete_other_org_returns_404(async_client, db_session: AsyncSession):
    other_org = uuid.uuid4()
    seeded = await _seed_lead_graph(db_session, org_id=other_org)
    assert (await async_client.get(f"{BASE}/leads/{seeded['lead_id']}/deletion-impact")).status_code == 404
    assert (await async_client.delete(f"{BASE}/leads/{seeded['lead_id']}")).status_code == 404
    assert (await db_session.get(Lead, seeded["lead_id"])) is not None


async def test_lead_delete_non_admin_refused_403(db_session: AsyncSession):
    seeded = await _seed_lead_graph(db_session)
    all_perms = frozenset(
        v for k, v in vars(permissions).items() if k.isupper() and isinstance(v, str)
    )

    async def override_get_db():
        yield db_session

    async def override_get_actor() -> Actor:
        return Actor(
            user_id=TEST_USER_ID,
            organization_id=TEST_ORG_ID,
            user_type="employee",
            name="All Perms User",
            is_superuser=False,
            permissions=all_perms,
        )

    app.dependency_overrides[get_db_session] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r1 = await client.get(f"{BASE}/leads/{seeded['lead_id']}/deletion-impact")
            assert r1.status_code == 403
            assert r1.json()["detail"]["code"] == "CLIENT_ADMIN_REQUIRED"

            r2 = await client.delete(f"{BASE}/leads/{seeded['lead_id']}")
            assert r2.status_code == 403
            assert r2.json()["detail"]["code"] == "CLIENT_ADMIN_REQUIRED"
    finally:
        app.dependency_overrides.clear()
