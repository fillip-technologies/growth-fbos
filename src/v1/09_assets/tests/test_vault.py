"""Tests for the Secrets Vault API: access control, scope checks, versioning, sharing, reveals, and rate limits."""

from datetime import datetime, timedelta, timezone
import json
from typing import AsyncGenerator, Callable, Optional
import uuid

from cryptography.fernet import Fernet
import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from database.session import get_db
from dependencies import get_actor, get_delivery_client, get_revenue_client
from exceptions import VaultLookupUnavailableError
from main import app
from models.asset import Credential, CredentialAccessEvent, CredentialGrant
import permissions
from services import vault_crypto
from services.audit_client import audit_client
from services.delivery_client import WorkUnitRef
from services.identity_client import Actor
from services.notification_client import notification_client
from services.revenue_client import ClientRef
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/assets/v1/vault"
ORG_B = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2bbb")

UNIT_ENG = uuid.uuid4()
UNIT_OPS = uuid.uuid4()

ALICE = uuid.uuid4()
BOB = uuid.uuid4()
CAROL = uuid.uuid4()
DAVE = uuid.uuid4()
ADMIN_USER = uuid.uuid4()


class FakeDelivery:
    def __init__(self) -> None:
        self.projects: dict[tuple[uuid.UUID, uuid.UUID], WorkUnitRef] = {}
        self.memberships: dict[tuple[uuid.UUID, uuid.UUID], set[uuid.UUID]] = {}
        self.unavailable = False
        self.membership_calls = 0

    def add_project(
        self, org_id: uuid.UUID, work_unit_id: uuid.UUID, name: str, client_id: Optional[uuid.UUID] = None
    ) -> None:
        self.projects[(org_id, work_unit_id)] = WorkUnitRef(id=work_unit_id, name=name, client_id=client_id)

    def add_member(self, org_id: uuid.UUID, user_id: uuid.UUID, work_unit_id: uuid.UUID) -> None:
        self.memberships.setdefault((org_id, user_id), set()).add(work_unit_id)

    async def work_unit_refs(
        self, organization_id: uuid.UUID, work_unit_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, WorkUnitRef]:
        if self.unavailable:
            raise VaultLookupUnavailableError()
        return {
            wu_id: self.projects[(organization_id, wu_id)]
            for wu_id in work_unit_ids
            if (organization_id, wu_id) in self.projects
        }

    async def work_unit_ref(
        self, organization_id: uuid.UUID, work_unit_id: uuid.UUID
    ) -> Optional[WorkUnitRef]:
        return (await self.work_unit_refs(organization_id, [work_unit_id])).get(work_unit_id)

    async def work_unit_memberships(
        self, organization_id: uuid.UUID, user_id: uuid.UUID
    ) -> frozenset[uuid.UUID]:
        self.membership_calls += 1
        if self.unavailable:
            raise VaultLookupUnavailableError()
        return frozenset(self.memberships.get((organization_id, user_id), set()))


class FakeRevenue:
    def __init__(self) -> None:
        self.clients: dict[tuple[uuid.UUID, uuid.UUID], ClientRef] = {}
        self.unavailable = False

    def add_client(
        self, org_id: uuid.UUID, client_id: uuid.UUID, name: str, *, code: str = "C-1", status: str = "active"
    ) -> None:
        self.clients[(org_id, client_id)] = ClientRef(id=client_id, code=code, name=name, status=status)

    async def client_refs(
        self, organization_id: uuid.UUID, client_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, ClientRef]:
        if self.unavailable:
            raise VaultLookupUnavailableError()
        return {
            cid: self.clients[(organization_id, cid)]
            for cid in client_ids
            if (organization_id, cid) in self.clients
        }

    async def client_ref(
        self, organization_id: uuid.UUID, client_id: uuid.UUID
    ) -> Optional[ClientRef]:
        return (await self.client_refs(organization_id, [client_id])).get(client_id)


def _actor(
    user_id: uuid.UUID,
    *perms: str,
    org_id: uuid.UUID = TEST_ORG_ID,
    user_type: str = "employee",
    name: str = "Employee",
    is_superuser: bool = False,
    member_unit_ids: frozenset[uuid.UUID] = frozenset(),
) -> Actor:
    return Actor(
        user_id=user_id,
        organization_id=org_id,
        user_type=user_type,
        name=name,
        is_superuser=is_superuser,
        permissions=frozenset(perms),
        member_unit_ids=member_unit_ids,
    )


def _told(notification: dict) -> set[str]:
    """Everyone a notification names, always-sent or by role."""
    return {*notification["recipient_user_ids"], *(u for ids in notification["recipients_by_role"].values() for u in ids)}


@pytest_asyncio.fixture
async def vault_env(db_session: AsyncSession, monkeypatch):
    master_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setattr(settings, "vault_master_keys", master_key)

    delivery = FakeDelivery()
    revenue = FakeRevenue()
    acting: dict[str, Actor] = {
        "actor": _actor(
            ALICE,
            permissions.VAULT_READ,
            permissions.VAULT_WRITE,
            name="Alice",
        )
    }

    async def override_get_db():
        yield db_session

    async def override_get_actor() -> Actor:
        return acting["actor"]

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor
    app.dependency_overrides[get_delivery_client] = lambda: delivery
    app.dependency_overrides[get_revenue_client] = lambda: revenue

    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    def as_actor(actor: Actor) -> httpx.AsyncClient:
        acting["actor"] = actor
        return client

    yield {
        "client": client,
        "as_actor": as_actor,
        "delivery": delivery,
        "revenue": revenue,
        "db": db_session,
        "master_key": master_key,
    }

    await client.aclose()
    app.dependency_overrides.clear()


async def _create_secret(
    client: httpx.AsyncClient,
    *,
    name: str = "Prod AWS",
    kind: str = "login",
    scope: str = "company",
    secret: str = "p@ss-1234",
    **extra,
) -> dict:
    body = {"name": name, "kind": kind, "scope": scope, "secret": secret, **extra}
    res = await client.post(f"{BASE}/secrets", json=body)
    assert res.status_code == 201, res.text
    return res.json()


async def test_scope_validation_and_client_status_handling(vault_env):
    client = vault_env["as_actor"](_actor(ALICE, permissions.VAULT_READ, permissions.VAULT_WRITE))
    delivery: FakeDelivery = vault_env["delivery"]
    revenue: FakeRevenue = vault_env["revenue"]
    db: AsyncSession = vault_env["db"]

    active_cust = uuid.uuid4()
    inactive_cust = uuid.uuid4()
    proj_cust = uuid.uuid4()
    proj_id = uuid.uuid4()
    other_org_cust = uuid.uuid4()
    other_org_proj = uuid.uuid4()

    revenue.add_client(TEST_ORG_ID, active_cust, "Acme Corp", status="active")
    revenue.add_client(TEST_ORG_ID, inactive_cust, "Dormant Ltd", status="inactive")
    revenue.add_client(TEST_ORG_ID, proj_cust, "Project Client", status="active")
    revenue.add_client(ORG_B, other_org_cust, "Foreign Corp", status="active")
    delivery.add_project(TEST_ORG_ID, proj_id, "Portal v2", client_id=proj_cust)
    delivery.add_project(ORG_B, other_org_proj, "Foreign Proj", client_id=other_org_cust)

    # Company scope rejects client_id, work_unit_id, and share_with_project_team
    for bad in (
        {"scope": "company", "client_id": str(active_cust)},
        {"scope": "company", "work_unit_id": str(proj_id)},
        {"scope": "company", "share_with_project_team": True},
    ):
        res = await client.post(f"{BASE}/secrets", json={"name": "Bad", "kind": "login", "secret": "x", **bad})
        assert res.status_code == 422
        assert res.json()["detail"]["code"] == "VAULT_INVALID_SCOPE"

    # Client scope requires client_id, forbids work_unit_id, accepts inactive client (R3)
    res_no_cid = await client.post(f"{BASE}/secrets", json={"name": "Bad", "kind": "login", "scope": "client", "secret": "x"})
    assert res_no_cid.status_code == 422 and res_no_cid.json()["detail"]["code"] == "VAULT_INVALID_SCOPE"

    res_foreign_cid = await client.post(
        f"{BASE}/secrets",
        json={"name": "Foreign", "kind": "login", "scope": "client", "client_id": str(other_org_cust), "secret": "x"},
    )
    assert res_foreign_cid.status_code == 422 and res_foreign_cid.json()["detail"]["code"] == "VAULT_CLIENT_NOT_FOUND"

    inactive_created = await _create_secret(
        client, name="Dormant cPanel", scope="client", client_id=str(inactive_cust)
    )
    assert inactive_created["client_name"] == "Dormant Ltd"
    assert inactive_created["client_status"] == "inactive"
    create_event = (
        await db.execute(
            select(CredentialAccessEvent).where(
                CredentialAccessEvent.credential_id == uuid.UUID(inactive_created["id"]),
                CredentialAccessEvent.action == "create",
            )
        )
    ).scalar_one()
    assert "client_status=inactive" in (create_event.detail or "")

    # Revenue unreachable -> 503 VAULT_LOOKUP_UNAVAILABLE
    revenue.unavailable = True
    res_rev_down = await client.post(
        f"{BASE}/secrets",
        json={"name": "Down", "kind": "login", "scope": "client", "client_id": str(active_cust), "secret": "x"},
    )
    assert res_rev_down.status_code == 503 and res_rev_down.json()["detail"]["code"] == "VAULT_LOOKUP_UNAVAILABLE"
    revenue.unavailable = False

    # Project scope ignores request client_id and sets client_id from Delivery project
    res_proj_missing = await client.post(
        f"{BASE}/secrets",
        json={"name": "BadProj", "kind": "ssh_key", "scope": "project", "work_unit_id": str(other_org_proj), "secret": "k"},
    )
    assert res_proj_missing.status_code == 422 and res_proj_missing.json()["detail"]["code"] == "VAULT_PROJECT_NOT_FOUND"

    delivery.unavailable = True
    res_del_down = await client.post(
        f"{BASE}/secrets",
        json={"name": "DownProj", "kind": "ssh_key", "scope": "project", "work_unit_id": str(proj_id), "secret": "k"},
    )
    assert res_del_down.status_code == 503 and res_del_down.json()["detail"]["code"] == "VAULT_LOOKUP_UNAVAILABLE"
    delivery.unavailable = False

    proj_created = await _create_secret(
        client,
        name="Staging SSH",
        kind="ssh_key",
        scope="project",
        client_id=str(active_cust),  # must be ignored in favor of proj_cust
        work_unit_id=str(proj_id),
        share_with_project_team=True,
    )
    assert proj_created["client_id"] == str(proj_cust)
    assert proj_created["client_name"] == "Project Client"
    assert proj_created["project_name"] == "Portal v2"


async def test_no_grant_user_gets_empty_list_and_404_everywhere(vault_env):
    alice_client = vault_env["as_actor"](_actor(ALICE, permissions.VAULT_READ, permissions.VAULT_WRITE))
    created = await _create_secret(alice_client, name="Root Key")
    sid = created["id"]
    grants = (await alice_client.get(f"{BASE}/secrets/{sid}/grants")).json()
    grant_id = grants[0]["id"]

    bob_client = vault_env["as_actor"](_actor(BOB, permissions.VAULT_READ, permissions.VAULT_WRITE))
    listed = (await bob_client.get(f"{BASE}/secrets", params={"page": 1})).json()
    assert listed["data"] == []
    assert listed["page"]["total"] == 0

    for method, url, payload in (
        ("get", f"{BASE}/secrets/{sid}", None),
        ("patch", f"{BASE}/secrets/{sid}", {"name": "Hacked"}),
        ("delete", f"{BASE}/secrets/{sid}", None),
        ("post", f"{BASE}/secrets/{sid}/reveals", {}),
        ("get", f"{BASE}/secrets/{sid}/versions", None),
        ("get", f"{BASE}/secrets/{sid}/grants", None),
        ("post", f"{BASE}/secrets/{sid}/grants", {"principal_type": "user", "principal_id": str(BOB), "level": "manage"}),
        ("delete", f"{BASE}/secrets/{sid}/grants/{grant_id}", None),
        ("get", f"{BASE}/secrets/{sid}/access-events", None),
    ):
        res = await bob_client.request(method.upper(), url, json=payload)
        assert res.status_code == 404, (method, url, res.text)
        assert res.json()["detail"]["code"] == "VAULT_SECRET_NOT_FOUND"


async def test_grant_levels_versioning_and_unknown_legacy_level(vault_env):
    alice_client = vault_env["as_actor"](_actor(ALICE, permissions.VAULT_READ, permissions.VAULT_WRITE))
    db: AsyncSession = vault_env["db"]
    created = await _create_secret(
        alice_client,
        name="DB Creds",
        kind="database",
        secret="v1-pass",
        notes="first notes",
        extra_fields=[{"label": "Host", "value": "db.internal"}],
    )
    sid = created["id"]

    # Grant view to Bob, edit to Carol, and insert legacy unknown level "read" for Dave (R2)
    assert (
        await alice_client.post(
            f"{BASE}/secrets/{sid}/grants",
            json={"principal_type": "user", "principal_id": str(BOB), "level": "view"},
        )
    ).status_code == 201
    assert (
        await alice_client.post(
            f"{BASE}/secrets/{sid}/grants",
            json={"principal_type": "user", "principal_id": str(CAROL), "level": "edit"},
        )
    ).status_code == 201
    db.add(
        CredentialGrant(
            credential_id=uuid.UUID(sid),
            principal_type="user",
            principal_id=DAVE,
            level="read",
        )
    )
    await db.commit()

    # R2: Dave with legacy "read" grant gets no access
    dave_client = vault_env["as_actor"](_actor(DAVE, permissions.VAULT_READ))
    assert (await dave_client.get(f"{BASE}/secrets")).json()["data"] == []
    assert (await dave_client.get(f"{BASE}/secrets/{sid}")).status_code == 404
    assert (await dave_client.post(f"{BASE}/secrets/{sid}/reveals", json={})).status_code == 404

    # Bob (view) can reveal current version, cannot PATCH, DELETE, share, or read logs
    bob_client = vault_env["as_actor"](_actor(BOB, permissions.VAULT_READ, permissions.VAULT_WRITE))
    assert (await bob_client.get(f"{BASE}/secrets/{sid}")).json()["my_level"] == "view"
    rev_v1 = await bob_client.post(f"{BASE}/secrets/{sid}/reveals", json={})
    assert rev_v1.status_code == 201
    assert rev_v1.headers.get("cache-control") == "no-store"
    assert rev_v1.json()["secret"] == "v1-pass"
    assert rev_v1.json()["version"] == 1
    assert (await bob_client.patch(f"{BASE}/secrets/{sid}", json={"name": "Nope"})).status_code == 403
    assert (await bob_client.delete(f"{BASE}/secrets/{sid}")).status_code == 403
    assert (await bob_client.get(f"{BASE}/secrets/{sid}/versions")).status_code == 403
    assert (await bob_client.get(f"{BASE}/secrets/{sid}/grants")).status_code == 403
    assert (await bob_client.get(f"{BASE}/secrets/{sid}/access-events")).status_code == 403

    # Carol (edit) can PATCH metadata only (no version bump), cannot change scope or DELETE,
    # and can rotate secret (creating version 2)
    carol_client = vault_env["as_actor"](_actor(CAROL, permissions.VAULT_READ, permissions.VAULT_WRITE))
    assert (await carol_client.patch(f"{BASE}/secrets/{sid}", json={"scope": "client"})).status_code == 422
    meta_only = await carol_client.patch(f"{BASE}/secrets/{sid}", json={"description": "Primary DB"})
    assert meta_only.status_code == 200 and meta_only.json()["current_version"] == 1
    assert meta_only.json()["description"] == "Primary DB"
    patched = await carol_client.patch(f"{BASE}/secrets/{sid}", json={"secret": "v2-pass", "username": "pgadmin"})
    assert patched.status_code == 200
    assert patched.json()["current_version"] == 2
    assert patched.json()["username"] == "pgadmin"
    assert "secret" not in patched.json()
    assert (await carol_client.delete(f"{BASE}/secrets/{sid}")).status_code == 403
    # Edit cannot reveal older version 1
    assert (await carol_client.post(f"{BASE}/secrets/{sid}/reveals", json={"version": 1})).status_code == 403

    # Bob (view) sees v2 now and cannot reveal v1
    assert (await bob_client.post(f"{BASE}/secrets/{sid}/reveals", json={"version": 1})).status_code == 403
    rev_v2 = await bob_client.post(f"{BASE}/secrets/{sid}/reveals", json={})
    assert rev_v2.status_code == 201 and rev_v2.json()["secret"] == "v2-pass"
    assert rev_v2.json()["notes"] == "first notes"  # preserved from v1

    # Alice (manage) can reveal v1 and v2, read versions & events, and archive
    alice_client = vault_env["as_actor"](_actor(ALICE, permissions.VAULT_READ, permissions.VAULT_WRITE))
    old_rev = await alice_client.post(f"{BASE}/secrets/{sid}/reveals", json={"version": 1})
    assert old_rev.status_code == 201 and old_rev.json()["secret"] == "v1-pass" and old_rev.json()["version"] == 1
    versions = (await alice_client.get(f"{BASE}/secrets/{sid}/versions")).json()
    assert [v["version"] for v in versions] == [2, 1]
    assert all("ciphertext" not in v and "secret" not in v for v in versions)
    events = (await alice_client.get(f"{BASE}/secrets/{sid}/access-events")).json()["data"]
    assert {"create", "update", "update_value", "reveal", "grant_add"} <= {e["action"] for e in events}

    assert (await alice_client.delete(f"{BASE}/secrets/{sid}")).status_code == 204
    assert (await bob_client.get(f"{BASE}/secrets/{sid}")).status_code == 404


async def test_org_unit_project_team_and_expired_grants(vault_env):
    alice_client = vault_env["as_actor"](_actor(ALICE, permissions.VAULT_READ, permissions.VAULT_WRITE))
    delivery: FakeDelivery = vault_env["delivery"]
    db: AsyncSession = vault_env["db"]
    proj_id = uuid.uuid4()
    delivery.add_project(TEST_ORG_ID, proj_id, "Apollo")

    org_secret = await _create_secret(alice_client, name="Ops Secret")
    proj_secret = await _create_secret(
        alice_client, name="Apollo SSH", scope="project", work_unit_id=str(proj_id), share_with_project_team=True
    )
    exp_secret = await _create_secret(alice_client, name="Expired Share")

    assert (
        await alice_client.post(
            f"{BASE}/secrets/{org_secret['id']}/grants",
            json={"principal_type": "org_unit", "principal_id": str(UNIT_OPS), "level": "view"},
        )
    ).status_code == 201

    past_dt = datetime.now(timezone.utc) - timedelta(hours=1)
    # R7: past valid_to is rejected at grant creation time
    past_res = await alice_client.post(
        f"{BASE}/secrets/{exp_secret['id']}/grants",
        json={"principal_type": "user", "principal_id": str(BOB), "level": "view", "valid_to": past_dt.isoformat()},
    )
    assert past_res.status_code == 422 and past_res.json()["detail"]["code"] == "VALIDATION_ERROR"

    # Future valid_to is accepted
    future_res = await alice_client.post(
        f"{BASE}/secrets/{org_secret['id']}/grants",
        json={
            "principal_type": "user",
            "principal_id": str(CAROL),
            "level": "view",
            "valid_to": (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
        },
    )
    assert future_res.status_code == 201

    # Seed an already-expired grant directly to verify runtime expiry filtering
    db.add(
        CredentialGrant(
            credential_id=uuid.UUID(exp_secret["id"]),
            principal_type="user",
            principal_id=BOB,
            level="view",
            granted_by=ALICE,
            valid_to=past_dt,
        )
    )
    await db.commit()

    # Bob in UNIT_ENG (not UNIT_OPS), not on Apollo, expired grant on exp_secret -> sees nothing
    bob_eng = vault_env["as_actor"](
        _actor(BOB, permissions.VAULT_READ, member_unit_ids=frozenset({UNIT_ENG}))
    )
    assert (await bob_eng.get(f"{BASE}/secrets")).json()["data"] == []
    assert (await bob_eng.get(f"{BASE}/secrets/{org_secret['id']}")).status_code == 404
    assert (await bob_eng.get(f"{BASE}/secrets/{exp_secret['id']}")).status_code == 404

    # Bob in UNIT_OPS and on Apollo -> sees both
    delivery.add_member(TEST_ORG_ID, BOB, proj_id)
    delivery.membership_calls = 0
    bob_ops = vault_env["as_actor"](
        _actor(BOB, permissions.VAULT_READ, member_unit_ids=frozenset({UNIT_OPS}))
    )
    listed = (await bob_ops.get(f"{BASE}/secrets")).json()
    assert {r["id"] for r in listed["data"]} == {org_secret["id"], proj_secret["id"]}
    assert delivery.membership_calls == 1

    # When Delivery is down, project_team grants are ignored cleanly (no 500), org_unit grant still works
    delivery.unavailable = True
    listed_down = (await bob_ops.get(f"{BASE}/secrets")).json()
    assert [r["id"] for r in listed_down["data"]] == [org_secret["id"]]
    assert (await bob_ops.get(f"{BASE}/secrets/{proj_secret['id']}")).status_code == 404
    assert (await bob_ops.post(f"{BASE}/secrets/{org_secret['id']}/reveals", json={})).status_code == 201


async def test_client_admin_vs_break_glass_manager_vs_non_admin_superuser(vault_env, monkeypatch):
    alice_client = vault_env["as_actor"](_actor(ALICE, permissions.VAULT_READ, permissions.VAULT_WRITE))
    secret_val = "".join(["top-secret", "-prod-key"])
    created = await _create_secret(alice_client, name="Stripe Live", secret=secret_val)
    sid = created["id"]
    await alice_client.patch(f"{BASE}/secrets/{sid}", json={"secret": "stripe-v2-val"})

    sent_notifications: list[dict] = []

    def capture_notify(request: httpx.Request) -> httpx.Response:
        sent_notifications.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(201, json={"id": str(uuid.uuid4())})

    notif_http = httpx.AsyncClient(transport=httpx.MockTransport(capture_notify), base_url="http://comm.test")
    notification_client.start(notif_http, "tok")
    try:
        # 1. Client admin (no grant): sees everything with my_level="manage", reveals v1 & v2 without reason,
        # logs ordinary reveal (no notification), and can edit/share/archive.
        admin_client = vault_env["as_actor"](
            _actor(
                ADMIN_USER,
                permissions.VAULT_READ,
                permissions.VAULT_WRITE,
                permissions.VAULT_MANAGE,
                user_type="client_admin",
                name="Org Admin",
                is_superuser=True,
            )
        )
        detail = (await admin_client.get(f"{BASE}/secrets/{sid}")).json()
        assert detail["my_level"] == "manage"
        rev_admin = await admin_client.post(f"{BASE}/secrets/{sid}/reveals", json={"version": 1})
        assert rev_admin.status_code == 201 and rev_admin.json()["secret"] == secret_val
        await notification_client.drain()
        assert sent_notifications == []

        # 2. Employee with is_superuser=True (NOT client_admin) and NO grant:
        # gets NO automatic grant level (my_level=None); cannot PATCH/DELETE; reveal without reason -> 422.
        fake_super = vault_env["as_actor"](
            _actor(
                CAROL,
                permissions.VAULT_READ,
                permissions.VAULT_WRITE,
                user_type="employee",
                name="Super Employee",
                is_superuser=True,
            )
        )
        assert (await fake_super.get(f"{BASE}/secrets/{sid}")).json()["my_level"] is None
        assert (await fake_super.patch(f"{BASE}/secrets/{sid}", json={"name": "X"})).status_code == 403
        assert (await fake_super.delete(f"{BASE}/secrets/{sid}")).status_code == 403
        assert (await fake_super.post(f"{BASE}/secrets/{sid}/reveals", json={})).status_code == 422

        # 3. Non-admin vault.manage holder (no grant):
        # sees metadata, plain reveal without reason -> 422 VAULT_REASON_REQUIRED,
        # older version reveal -> 403, break-glass with reason -> 201 + break_glass_reveal event + notification.
        mgr_client = vault_env["as_actor"](
            _actor(
                BOB,
                permissions.VAULT_READ,
                permissions.VAULT_MANAGE,
                user_type="employee",
                name="Security Lead",
            )
        )
        assert (await mgr_client.get(f"{BASE}/secrets/{sid}")).json()["my_level"] is None
        no_reason = await mgr_client.post(f"{BASE}/secrets/{sid}/reveals", json={"reason": "short"})
        assert no_reason.status_code == 422 and no_reason.json()["detail"]["code"] == "VAULT_REASON_REQUIRED"
        old_ver_attempt = await mgr_client.post(
            f"{BASE}/secrets/{sid}/reveals", json={"version": 1, "reason": "Investigating incident #42"}
        )
        assert old_ver_attempt.status_code == 403

        bg_res = await mgr_client.post(
            f"{BASE}/secrets/{sid}/reveals",
            json={"reason": "Emergency incident #42 key rotation"},
        )
        assert bg_res.status_code == 201 and bg_res.json()["secret"] == "stripe-v2-val"
        await notification_client.drain()
        assert len(sent_notifications) == 1
        notif = sent_notifications[0]
        assert _told(notif) == {str(ALICE)} and notif["recipients_by_role"] == {"owner": [str(ALICE)]}
        assert notif["title"] == "Break-glass reveal of Stripe Live"
        assert "Emergency incident #42 key rotation" in notif["body"]
        assert "stripe-v2-val" not in json.dumps(notif)

        events = (await mgr_client.get(f"{BASE}/secrets/{sid}/access-events")).json()["data"]
        actions = [e["action"] for e in events]
        assert "break_glass_reveal" in actions
        assert "reveal" in actions
        assert secret_val not in json.dumps(events) and "stripe-v2-val" not in json.dumps(events)
    finally:
        notification_client.stop()
        await notification_client.drain()
        await notif_http.aclose()


async def test_cross_org_isolation_even_for_client_admin(vault_env):
    alice_org_a = vault_env["as_actor"](_actor(ALICE, permissions.VAULT_READ, permissions.VAULT_WRITE))
    secret_a = await _create_secret(alice_org_a, name="Org A Secret")

    admin_org_b = vault_env["as_actor"](
        _actor(
            ADMIN_USER,
            permissions.VAULT_READ,
            permissions.VAULT_WRITE,
            permissions.VAULT_MANAGE,
            org_id=ORG_B,
            user_type="client_admin",
            is_superuser=True,
        )
    )
    assert (await admin_org_b.get(f"{BASE}/secrets")).json()["data"] == []
    assert (await admin_org_b.get(f"{BASE}/secrets/{secret_a['id']}")).status_code == 404
    assert (await admin_org_b.post(f"{BASE}/secrets/{secret_a['id']}/reveals", json={})).status_code == 404


async def test_pagination_filters_and_archived_visibility(vault_env):
    alice_client = vault_env["as_actor"](_actor(ALICE, permissions.VAULT_READ, permissions.VAULT_WRITE))
    visible_ids: set[str] = set()
    for i in range(3):
        s = await _create_secret(
            alice_client,
            name=f"Shared API {i}",
            kind="api_key",
            username=f"svc{i}@fillip.in",
            url=f"https://api{i}.fillip.in",
        )
        visible_ids.add(s["id"])
        assert (
            await alice_client.post(
                f"{BASE}/secrets/{s['id']}/grants",
                json={"principal_type": "user", "principal_id": str(BOB), "level": "view"},
            )
        ).status_code == 201

    hidden_1 = await _create_secret(alice_client, name="Private 1")
    hidden_2 = await _create_secret(alice_client, name="Private 2")
    archived = await _create_secret(alice_client, name="Retired Key")
    assert (
        await alice_client.post(
            f"{BASE}/secrets/{archived['id']}/grants",
            json={"principal_type": "user", "principal_id": str(BOB), "level": "view"},
        )
    ).status_code == 201
    assert (await alice_client.delete(f"{BASE}/secrets/{archived['id']}")).status_code == 204

    bob_client = vault_env["as_actor"](_actor(BOB, permissions.VAULT_READ))
    p1 = (await bob_client.get(f"{BASE}/secrets", params={"page": 1, "limit": 2, "include_archived": "true"})).json()
    assert p1["page"]["total"] == 3
    assert p1["page"]["has_more"] is True
    assert len(p1["data"]) == 2
    p2 = (await bob_client.get(f"{BASE}/secrets", params={"page": 2, "limit": 2})).json()
    assert p2["page"]["total"] == 3
    assert p2["page"]["has_more"] is False
    assert {r["id"] for r in [*p1["data"], *p2["data"]]} == visible_ids
    assert hidden_1["id"] not in {r["id"] for r in p1["data"]}
    assert hidden_2["id"] not in {r["id"] for r in p1["data"]}

    # Case-insensitive search on name, username, url
    q_hit = (await bob_client.get(f"{BASE}/secrets", params={"q": "SVC1@FILLIP.IN"})).json()
    assert [r["username"] for r in q_hit["data"]] == ["svc1@fillip.in"]

    # Manager sees archived when include_archived=true
    mgr_client = vault_env["as_actor"](_actor(CAROL, permissions.VAULT_READ, permissions.VAULT_MANAGE))
    mgr_all = (await mgr_client.get(f"{BASE}/secrets", params={"include_archived": "true"})).json()
    assert archived["id"] in {r["id"] for r in mgr_all["data"]}


async def test_rate_limit_enforced_before_decrypt_and_no_event_written(vault_env, monkeypatch):
    monkeypatch.setattr(settings, "vault_reveal_limit", 2)
    monkeypatch.setattr(settings, "vault_reveal_window_minutes", 10)
    alice_client = vault_env["as_actor"](_actor(ALICE, permissions.VAULT_READ, permissions.VAULT_WRITE))
    db: AsyncSession = vault_env["db"]
    created = await _create_secret(alice_client, name="Rate Limited")
    sid = created["id"]

    assert (await alice_client.post(f"{BASE}/secrets/{sid}/reveals", json={})).status_code == 201
    assert (await alice_client.post(f"{BASE}/secrets/{sid}/reveals", json={})).status_code == 201

    decrypt_calls = 0
    real_decrypt = vault_crypto.decrypt_payload

    async def spy_decrypt(*args, **kwargs):
        nonlocal decrypt_calls
        decrypt_calls += 1
        return await real_decrypt(*args, **kwargs)

    monkeypatch.setattr(vault_crypto, "decrypt_payload", spy_decrypt)

    blocked = await alice_client.post(f"{BASE}/secrets/{sid}/reveals", json={})
    assert blocked.status_code == 429
    assert blocked.json()["detail"]["code"] == "VAULT_REVEAL_LIMIT"
    assert decrypt_calls == 0

    reveal_events = (
        await db.execute(
            select(CredentialAccessEvent).where(
                CredentialAccessEvent.credential_id == uuid.UUID(sid),
                CredentialAccessEvent.action == "reveal",
            )
        )
    ).scalars().all()
    assert len(reveal_events) == 2


async def test_grant_rules_last_manager_and_no_secret_leak_in_audit(vault_env, monkeypatch):
    monkeypatch.setattr(settings, "audit_enabled", True)
    audit_events: list[dict] = []

    def capture_audit(request: httpx.Request) -> httpx.Response:
        audit_events.extend(json.loads(request.content.decode("utf-8"))["events"])
        return httpx.Response(200, json={"accepted": 1})

    audit_http = httpx.AsyncClient(transport=httpx.MockTransport(capture_audit), base_url="http://insight.test")
    audit_client.start(audit_http, "tok", "assets")

    try:
        alice_client = vault_env["as_actor"](_actor(ALICE, permissions.VAULT_READ, permissions.VAULT_WRITE))
        secret_val = "".join(["super-sensitive", "-api-token"])
        created = await _create_secret(
            alice_client,
            name="Payment Gateway",
            secret=secret_val,
            notes="note-secret-never-leak",
            extra_fields=[{"label": "Webhook", "value": "whsec-never-leak"}],
        )
        sid = created["id"]
        grants = (await alice_client.get(f"{BASE}/secrets/{sid}/grants")).json()
        alice_grant_id = grants[0]["id"]

        # Duplicate grant -> 409 VAULT_GRANT_EXISTS
        dup = await alice_client.post(
            f"{BASE}/secrets/{sid}/grants",
            json={"principal_type": "user", "principal_id": str(ALICE), "level": "view"},
        )
        assert dup.status_code == 409 and dup.json()["detail"]["code"] == "VAULT_GRANT_EXISTS"

        # project_team grant on company secret -> 422 VAULT_INVALID_SCOPE
        bad_pt = await alice_client.post(
            f"{BASE}/secrets/{sid}/grants",
            json={"principal_type": "project_team", "principal_id": str(uuid.uuid4()), "level": "view"},
        )
        assert bad_pt.status_code == 422 and bad_pt.json()["detail"]["code"] == "VAULT_INVALID_SCOPE"

        # Cannot remove the last manage grant -> 409 VAULT_LAST_MANAGER
        last_mgr = await alice_client.delete(f"{BASE}/secrets/{sid}/grants/{alice_grant_id}")
        assert last_mgr.status_code == 409 and last_mgr.json()["detail"]["code"] == "VAULT_LAST_MANAGER"

        # Add Bob as manager, then Alice's grant can be removed
        bob_grant = await alice_client.post(
            f"{BASE}/secrets/{sid}/grants",
            json={"principal_type": "user", "principal_id": str(BOB), "level": "manage"},
        )
        assert bob_grant.status_code == 201
        assert (await alice_client.delete(f"{BASE}/secrets/{sid}/grants/{alice_grant_id}")).status_code == 204

        # Verify list/detail/events/audit never expose secret values, notes, extra_fields, ciphertext, or master key
        bob_client = vault_env["as_actor"](_actor(BOB, permissions.VAULT_READ))
        listed_json = json.dumps((await bob_client.get(f"{BASE}/secrets")).json())
        detail_json = json.dumps((await bob_client.get(f"{BASE}/secrets/{sid}")).json())
        events_json = json.dumps((await bob_client.get(f"{BASE}/secrets/{sid}/access-events")).json())
        await audit_client.drain()
        audit_json = json.dumps(audit_events)

        for blob in (listed_json, detail_json, events_json, audit_json):
            for forbidden in (secret_val, "note-secret-never-leak", "whsec-never-leak", vault_env["master_key"], "secret_ref", "ciphertext"):
                assert forbidden not in blob
        assert len(audit_events) >= 3
    finally:
        audit_client.stop()
        await audit_client.drain()
        await audit_http.aclose()


async def test_missing_or_wrong_master_key_returns_503_on_api_routes(vault_env, monkeypatch):
    alice_client = vault_env["as_actor"](_actor(ALICE, permissions.VAULT_READ, permissions.VAULT_WRITE))
    created = await _create_secret(alice_client, name="Encrypted Key")
    sid = created["id"]

    # Missing master key -> 503 VAULT_UNAVAILABLE on create and reveal
    monkeypatch.setattr(settings, "vault_master_keys", "")
    res_create = await alice_client.post(
        f"{BASE}/secrets",
        json={"name": "New", "kind": "login", "scope": "company", "secret": "abc"},
    )
    assert res_create.status_code == 503 and res_create.json()["detail"]["code"] == "VAULT_UNAVAILABLE"

    res_reveal = await alice_client.post(f"{BASE}/secrets/{sid}/reveals", json={})
    assert res_reveal.status_code == 503 and res_reveal.json()["detail"]["code"] == "VAULT_UNAVAILABLE"

    # R1: Wrong master key -> 503 VAULT_UNAVAILABLE on reveal
    monkeypatch.setattr(settings, "vault_master_keys", Fernet.generate_key().decode("ascii"))
    res_wrong = await alice_client.post(f"{BASE}/secrets/{sid}/reveals", json={})
    assert res_wrong.status_code == 503 and res_wrong.json()["detail"]["code"] == "VAULT_UNAVAILABLE"


async def test_self_grant_blocked_for_vault_manage_without_manage_grant(vault_env):
    delivery: FakeDelivery = vault_env["delivery"]
    proj_id = uuid.uuid4()
    delivery.add_project(TEST_ORG_ID, proj_id, "Phoenix")
    delivery.add_member(TEST_ORG_ID, BOB, proj_id)

    alice_client = vault_env["as_actor"](
        _actor(ALICE, permissions.VAULT_READ, permissions.VAULT_WRITE, member_unit_ids=frozenset({UNIT_ENG}))
    )
    co_sec = await _create_secret(alice_client, name="Company Key")
    proj_sec = await _create_secret(
        alice_client, name="Project Key", scope="project", work_unit_id=str(proj_id)
    )

    # Bob holds vault.manage permission with no manage grant on the secret
    bob_mgr = vault_env["as_actor"](
        _actor(
            BOB,
            permissions.VAULT_READ,
            permissions.VAULT_MANAGE,
            name="Bob Manager",
            member_unit_ids=frozenset({UNIT_OPS}),
        )
    )

    # 1. Self user grant -> 403 VAULT_SELF_GRANT
    res_user = await bob_mgr.post(
        f"{BASE}/secrets/{co_sec['id']}/grants",
        json={"principal_type": "user", "principal_id": str(BOB), "level": "manage"},
    )
    assert res_user.status_code == 403 and res_user.json()["detail"]["code"] == "VAULT_SELF_GRANT"

    # 2. Self org_unit grant -> 403 VAULT_SELF_GRANT
    res_unit = await bob_mgr.post(
        f"{BASE}/secrets/{co_sec['id']}/grants",
        json={"principal_type": "org_unit", "principal_id": str(UNIT_OPS), "level": "view"},
    )
    assert res_unit.status_code == 403 and res_unit.json()["detail"]["code"] == "VAULT_SELF_GRANT"

    # 3. Self project_team grant when Bob is on the project -> 403 VAULT_SELF_GRANT
    res_proj = await bob_mgr.post(
        f"{BASE}/secrets/{proj_sec['id']}/grants",
        json={"principal_type": "project_team", "principal_id": str(proj_id), "level": "view"},
    )
    assert res_proj.status_code == 403 and res_proj.json()["detail"]["code"] == "VAULT_SELF_GRANT"

    # 4. Delivery unreachable on project_team grant -> fails closed with 503 VAULT_LOOKUP_UNAVAILABLE
    delivery.unavailable = True
    res_proj_down = await bob_mgr.post(
        f"{BASE}/secrets/{proj_sec['id']}/grants",
        json={"principal_type": "project_team", "principal_id": str(proj_id), "level": "view"},
    )
    assert res_proj_down.status_code == 503 and res_proj_down.json()["detail"]["code"] == "VAULT_LOOKUP_UNAVAILABLE"
    delivery.unavailable = False

    # Even if Bob has a view grant (via UNIT_OPS after Alice grants it) + vault.manage, still cannot self-grant
    alice_client = vault_env["as_actor"](
        _actor(ALICE, permissions.VAULT_READ, permissions.VAULT_WRITE, member_unit_ids=frozenset({UNIT_ENG}))
    )
    assert (
        await alice_client.post(
            f"{BASE}/secrets/{co_sec['id']}/grants",
            json={"principal_type": "org_unit", "principal_id": str(UNIT_OPS), "level": "view"},
        )
    ).status_code == 201
    bob_mgr = vault_env["as_actor"](
        _actor(
            BOB,
            permissions.VAULT_READ,
            permissions.VAULT_MANAGE,
            name="Bob Manager",
            member_unit_ids=frozenset({UNIT_OPS}),
        )
    )
    res_escalate = await bob_mgr.post(
        f"{BASE}/secrets/{co_sec['id']}/grants",
        json={"principal_type": "user", "principal_id": str(BOB), "level": "manage"},
    )
    assert res_escalate.status_code == 403 and res_escalate.json()["detail"]["code"] == "VAULT_SELF_GRANT"

    # Bob CAN grant another user or an unrelated unit
    assert (
        await bob_mgr.post(
            f"{BASE}/secrets/{co_sec['id']}/grants",
            json={"principal_type": "user", "principal_id": str(CAROL), "level": "view"},
        )
    ).status_code == 201

    # Alice (who holds a manage grant) MAY add her own org_unit
    alice_client = vault_env["as_actor"](
        _actor(ALICE, permissions.VAULT_READ, permissions.VAULT_WRITE, member_unit_ids=frozenset({UNIT_ENG}))
    )
    own_unit_res = await alice_client.post(
        f"{BASE}/secrets/{co_sec['id']}/grants",
        json={"principal_type": "org_unit", "principal_id": str(UNIT_ENG), "level": "edit"},
    )
    assert own_unit_res.status_code == 201

    # Client admin (level is always manage) is unaffected and can add their own unit
    admin_client = vault_env["as_actor"](
        _actor(
            ADMIN_USER,
            permissions.VAULT_READ,
            permissions.VAULT_WRITE,
            permissions.VAULT_MANAGE,
            user_type="client_admin",
            is_superuser=True,
            member_unit_ids=frozenset({UNIT_ENG}),
        )
    )
    admin_self_res = await admin_client.post(
        f"{BASE}/secrets/{proj_sec['id']}/grants",
        json={"principal_type": "org_unit", "principal_id": str(UNIT_ENG), "level": "view"},
    )
    assert admin_self_res.status_code == 201


async def test_sharing_changes_by_non_manage_holder_notify_managers(vault_env):
    alice_client = vault_env["as_actor"](_actor(ALICE, permissions.VAULT_READ, permissions.VAULT_WRITE, name="Alice"))
    secret_val = "".join(["sharing-secret", "-never-in-notif"])
    created = await _create_secret(alice_client, name="GitHub Deploy Key", secret=secret_val)
    sid = created["id"]

    sent_notifications: list[dict] = []

    def capture_notify(request: httpx.Request) -> httpx.Response:
        sent_notifications.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(201, json={"id": str(uuid.uuid4())})

    notif_http = httpx.AsyncClient(transport=httpx.MockTransport(capture_notify), base_url="http://comm.test")
    notification_client.start(notif_http, "tok")
    try:
        # Bob (vault.manage without a manage grant) adds and removes Carol's grant -> notifies Alice
        bob_mgr = vault_env["as_actor"](
            _actor(BOB, permissions.VAULT_READ, permissions.VAULT_MANAGE, name="Bob Security")
        )
        added = await bob_mgr.post(
            f"{BASE}/secrets/{sid}/grants",
            json={"principal_type": "user", "principal_id": str(CAROL), "level": "edit"},
        )
        assert added.status_code == 201
        grant_id = added.json()["id"]
        await notification_client.drain()

        assert len(sent_notifications) == 1
        n_add = sent_notifications[0]
        assert _told(n_add) == {str(ALICE)}
        assert n_add["title"] == "Sharing changed on GitHub Deploy Key"
        assert "Bob Security" in n_add["body"]
        assert "user" in n_add["body"]
        assert "edit" in n_add["body"]
        assert secret_val not in json.dumps(n_add)

        assert (await bob_mgr.delete(f"{BASE}/secrets/{sid}/grants/{grant_id}")).status_code == 204
        await notification_client.drain()
        assert len(sent_notifications) == 2
        n_rem = sent_notifications[1]
        assert _told(n_rem) == {str(ALICE), str(CAROL)}
        assert n_rem["title"] == "Sharing changed on GitHub Deploy Key"
        assert "Bob Security" in n_rem["body"]
        assert "user" in n_rem["body"]
        assert "edit" in n_rem["body"]
        assert secret_val not in json.dumps(n_rem)

        # Manage-grant holder (Alice) and client_admin adding grants or removing non-user grants
        # do NOT notify; removing a user grant notifies that removed user only (not other managers)
        alice_client = vault_env["as_actor"](
            _actor(ALICE, permissions.VAULT_READ, permissions.VAULT_WRITE, name="Alice")
        )
        dave_grant = await alice_client.post(
            f"{BASE}/secrets/{sid}/grants",
            json={"principal_type": "user", "principal_id": str(DAVE), "level": "view"},
        )
        assert dave_grant.status_code == 201
        unit_ops_grant = await alice_client.post(
            f"{BASE}/secrets/{sid}/grants",
            json={"principal_type": "org_unit", "principal_id": str(UNIT_OPS), "level": "view"},
        )
        assert unit_ops_grant.status_code == 201
        await notification_client.drain()
        assert len(sent_notifications) == 2

        admin_client = vault_env["as_actor"](
            _actor(
                ADMIN_USER,
                permissions.VAULT_READ,
                permissions.VAULT_WRITE,
                permissions.VAULT_MANAGE,
                user_type="client_admin",
                name="Admin",
                is_superuser=True,
            )
        )
        assert (await admin_client.delete(f"{BASE}/secrets/{sid}/grants/{unit_ops_grant.json()['id']}")).status_code == 204
        await notification_client.drain()
        assert len(sent_notifications) == 2

        assert (await admin_client.delete(f"{BASE}/secrets/{sid}/grants/{dave_grant.json()['id']}")).status_code == 204
        await notification_client.drain()
        assert len(sent_notifications) == 3
        n_dave = sent_notifications[2]
        assert _told(n_dave) == {str(DAVE)} and n_dave["recipients_by_role"] == {"affected_user": [str(DAVE)]}
        assert n_dave["title"] == "Sharing changed on GitHub Deploy Key"
        assert "Admin" in n_dave["body"]
        assert "view" in n_dave["body"]
        assert secret_val not in json.dumps(n_dave)

        # R8: When an org_unit holds the only other manage grant, a member of that unit (who has
        # manage level via org_unit) removing the creator's user grant still notifies the creator.
        unit_mgr_grant = await admin_client.post(
            f"{BASE}/secrets/{sid}/grants",
            json={"principal_type": "org_unit", "principal_id": str(UNIT_ENG), "level": "manage"},
        )
        assert unit_mgr_grant.status_code == 201
        carol_unit_mgr = vault_env["as_actor"](
            _actor(
                CAROL,
                permissions.VAULT_READ,
                name="Carol Unit Manager",
                member_unit_ids=frozenset({UNIT_ENG}),
            )
        )
        alice_grants = (await carol_unit_mgr.get(f"{BASE}/secrets/{sid}/grants")).json()
        alice_grant_id = next(
            g["id"] for g in alice_grants if g["principal_type"] == "user" and g["principal_id"] == str(ALICE)
        )
        assert (await carol_unit_mgr.delete(f"{BASE}/secrets/{sid}/grants/{alice_grant_id}")).status_code == 204
        await notification_client.drain()
        assert len(sent_notifications) == 4
        n_creator = sent_notifications[3]
        assert _told(n_creator) == {str(ALICE)}
        assert n_creator["title"] == "Sharing changed on GitHub Deploy Key"
        assert "Carol Unit Manager" in n_creator["body"]
        assert "manage" in n_creator["body"]
        assert secret_val not in json.dumps(n_creator)
    finally:
        notification_client.stop()
        await notification_client.drain()
        await notif_http.aclose()
