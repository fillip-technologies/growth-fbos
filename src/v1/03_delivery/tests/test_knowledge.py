"""Tests for KB1 & KB2: knowledge base articles, categories, revisions, feedback, and ticket integration."""

from datetime import date, datetime, timedelta, timezone
import uuid

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.session import get_db_session
from dependencies import get_actor
from main import app
from models.knowledge import KbArticle, KbTicketLink
from models.support import SupportTicket
from models.work_unit import WorkUnit
from models.work_unit_template import WorkUnitType
import permissions
from services.identity_client import Actor
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/delivery/v1"

KB_READ = (permissions.KNOWLEDGE_READ,)
KB_WRITE = (permissions.KNOWLEDGE_READ, permissions.KNOWLEDGE_WRITE)
KB_MANAGE = (permissions.KNOWLEDGE_READ, permissions.KNOWLEDGE_WRITE, permissions.KNOWLEDGE_MANAGE)
AGENT_KB = (
    permissions.SUPPORT_READ,
    permissions.SUPPORT_WRITE,
    permissions.KNOWLEDGE_READ,
    permissions.KNOWLEDGE_WRITE,
    permissions.KNOWLEDGE_MANAGE,
)


class _ActorClient:
    """Thin wrapper binding a distinct Actor per handle without mutating peer handles."""

    def __init__(self, client: httpx.AsyncClient, set_actor, actor: Actor) -> None:
        self._client = client
        self._set_actor = set_actor
        self._actor = actor

    async def request(self, method: str, url: str, **kwargs) -> httpx.Response:
        self._set_actor(self._actor)
        return await self._client.request(method, url, **kwargs)

    async def get(self, url: str, **kwargs) -> httpx.Response:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs) -> httpx.Response:
        return await self.request("POST", url, **kwargs)

    async def put(self, url: str, **kwargs) -> httpx.Response:
        return await self.request("PUT", url, **kwargs)

    async def patch(self, url: str, **kwargs) -> httpx.Response:
        return await self.request("PATCH", url, **kwargs)

    async def delete(self, url: str, **kwargs) -> httpx.Response:
        return await self.request("DELETE", url, **kwargs)


@pytest_asyncio.fixture
async def actor_factory(db_session: AsyncSession):
    acting: dict[str, Actor] = {}

    async def override_get_db():
        yield db_session

    async def override_get_actor() -> Actor:
        return acting["actor"]

    app.dependency_overrides[get_db_session] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    def set_actor(actor: Actor) -> None:
        acting["actor"] = actor

    def make(
        user_id: uuid.UUID,
        *permission_codes: str,
        organization_id: uuid.UUID = TEST_ORG_ID,
    ) -> _ActorClient:
        actor = Actor(
            user_id=user_id,
            organization_id=organization_id,
            user_type="employee",
            name="KB Tester",
            permissions=frozenset(permission_codes),
        )
        return _ActorClient(client, set_actor, actor)

    yield make
    await client.aclose()
    app.dependency_overrides.clear()


async def _create_category(client: _ActorClient, name: str = "Troubleshooting", *, sort_order: int = 1) -> dict:
    res = await client.post(
        f"{BASE}/kb-categories",
        json={"name": name, "description": f"{name} guides", "sort_order": sort_order},
    )
    assert res.status_code == 201, res.text
    return res.json()


async def _create_article(client: _ActorClient, **overrides) -> dict:
    payload = {
        "title": "Reset customer API token",
        "summary": "Steps to rotate an expired integration key",
        "body": "## Steps\n1. Open settings.\n2. Click Rotate.",
        "audience": "internal",
        "tags": ["api", "auth"],
        "ticket_categories": ["integration"],
    }
    payload.update(overrides)
    res = await client.post(f"{BASE}/kb-articles", json=payload)
    assert res.status_code == 201, res.text
    return res.json()


async def _publish(client: _ActorClient, article_id: str) -> dict:
    res = await client.post(f"{BASE}/kb-articles/{article_id}/publication")
    assert res.status_code == 200, res.text
    return res.json()


async def _create_ticket(
    client: _ActorClient,
    *,
    subject: str = "Integration webhook timeout",
    description: str = "Webhook timed out after 30s.",
    category: str = "integration",
) -> dict:
    res = await client.post(
        f"{BASE}/support-tickets",
        json={
            "client_id": str(uuid.uuid4()),
            "subject": subject,
            "description": description,
            "category": category,
            "priority": "medium",
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


async def test_categories_crud_duplicates_and_archival_preserves_articles(actor_factory):
    mgr = actor_factory(uuid.uuid4(), *KB_MANAGE)
    reader = actor_factory(uuid.uuid4(), *KB_READ)

    cat = await _create_category(mgr, "Billing")
    assert cat["name"] == "Billing"
    assert cat["archived"] is False

    # Case-insensitive duplicate check returns 409 KB_CATEGORY_EXISTS
    dup = await mgr.post(f"{BASE}/kb-categories", json={"name": "billing"})
    assert dup.status_code == 409
    assert dup.json()["detail"]["code"] == "KB_CATEGORY_EXISTS"

    art = await _create_article(mgr, category_id=cat["id"])
    await _publish(mgr, art["id"])

    # Archive category; hidden by default, shown with include_archived=true, article retains link
    archived = await mgr.patch(f"{BASE}/kb-categories/{cat['id']}", json={"archived": True, "name": "Old Billing"})
    assert archived.status_code == 200, archived.text
    assert archived.json()["archived"] is True

    active_list = await reader.get(f"{BASE}/kb-categories")
    assert active_list.status_code == 200
    assert active_list.json() == []

    all_list = await reader.get(f"{BASE}/kb-categories", params={"include_archived": "true"})
    assert len(all_list.json()) == 1
    assert all_list.json()[0]["name"] == "Old Billing"

    fetched = await reader.get(f"{BASE}/kb-articles/{art['id']}")
    assert fetched.status_code == 200
    assert fetched.json()["category_id"] == cat["id"]
    assert fetched.json()["category_name"] == "Old Billing"


async def test_article_visibility_and_list_excludes_body_and_supports_filters(actor_factory):
    author_id, other_writer_id, reader_id, mgr_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    author = actor_factory(author_id, *KB_WRITE)
    other_writer = actor_factory(other_writer_id, *KB_WRITE)
    reader = actor_factory(reader_id, *KB_READ)
    mgr = actor_factory(mgr_id, *KB_MANAGE)

    cat = await _create_category(mgr, "Onboarding")

    author_draft = await _create_article(
        author,
        title="Author private draft",
        body="SECRET_BODY_TOKEN",
        category_id=cat["id"],
        audience="internal",
        tags=["draft-tag"],
    )
    published_cust = await _create_article(
        author,
        title="Customer SSO setup",
        body="Enable SAML in workspace settings.",
        category_id=cat["id"],
        audience="customer",
        tags=["sso", "security"],
        ticket_categories=["auth"],
        review_by=(date.today() + timedelta(days=3)).isoformat(),
    )
    await _publish(mgr, published_cust["id"])

    to_archive = await _create_article(mgr, title="Legacy TLS 1.0 guide")
    await _publish(mgr, to_archive["id"])
    assert (await mgr.post(f"{BASE}/kb-articles/{to_archive['id']}/archival")).status_code == 200

    # Reader sees only published articles, never body in list
    reader_list = await reader.get(f"{BASE}/kb-articles")
    assert reader_list.status_code == 200
    rows = reader_list.json()["data"]
    assert [r["id"] for r in rows] == [published_cust["id"]]
    assert "body" not in rows[0]

    # Reader cannot open another user's draft or archived article
    assert (await reader.get(f"{BASE}/kb-articles/{author_draft['id']}")).status_code == 404
    assert (await reader.get(f"{BASE}/kb-articles/{to_archive['id']}")).status_code == 404

    # Other writer cannot see author's draft; author sees own draft + published
    assert [r["id"] for r in (await other_writer.get(f"{BASE}/kb-articles")).json()["data"]] == [published_cust["id"]]
    assert {r["id"] for r in (await author.get(f"{BASE}/kb-articles")).json()["data"]} == {
        author_draft["id"],
        published_cust["id"],
    }

    # Manager sees draft, published, archived
    mgr_ids = {r["id"] for r in (await mgr.get(f"{BASE}/kb-articles")).json()["data"]}
    assert mgr_ids == {author_draft["id"], published_cust["id"], to_archive["id"]}

    # Filters: q, category_id, audience, status, tag, ticket_category, review_due_before, mine
    assert [r["id"] for r in (await mgr.get(f"{BASE}/kb-articles", params={"q": "SAML"})).json()["data"]] == [
        published_cust["id"]
    ]
    assert {r["id"] for r in (await mgr.get(f"{BASE}/kb-articles", params={"category_id": cat["id"]})).json()["data"]} == {
        author_draft["id"],
        published_cust["id"],
    }
    assert [r["id"] for r in (await mgr.get(f"{BASE}/kb-articles", params={"audience": "customer"})).json()["data"]] == [
        published_cust["id"]
    ]
    assert [r["id"] for r in (await mgr.get(f"{BASE}/kb-articles", params={"status": "archived"})).json()["data"]] == [
        to_archive["id"]
    ]
    assert [r["id"] for r in (await mgr.get(f"{BASE}/kb-articles", params={"tag": "SSO"})).json()["data"]] == [
        published_cust["id"]
    ]
    assert [
        r["id"] for r in (await mgr.get(f"{BASE}/kb-articles", params={"ticket_category": "auth"})).json()["data"]
    ] == [published_cust["id"]]
    assert [
        r["id"]
        for r in (
            await mgr.get(
                f"{BASE}/kb-articles",
                params={"review_due_before": (date.today() + timedelta(days=5)).isoformat()},
            )
        ).json()["data"]
    ] == [published_cust["id"]]
    assert {r["id"] for r in (await author.get(f"{BASE}/kb-articles", params={"mine": "true"})).json()["data"]} == {
        author_draft["id"],
        published_cust["id"],
    }


async def test_article_pagination_cursor_and_page(actor_factory):
    mgr = actor_factory(uuid.uuid4(), *KB_MANAGE)
    for i in range(5):
        art = await _create_article(mgr, title=f"Guide {i}")
        await _publish(mgr, art["id"])

    p1 = (await mgr.get(f"{BASE}/kb-articles", params={"limit": 2})).json()
    assert len(p1["data"]) == 2
    assert p1["page"]["has_more"] is True
    assert p1["page"]["next_cursor"]

    p2 = (await mgr.get(f"{BASE}/kb-articles", params={"limit": 2, "cursor": p1["page"]["next_cursor"]})).json()
    assert len(p2["data"]) == 2
    assert {r["id"] for r in p1["data"]}.isdisjoint({r["id"] for r in p2["data"]})

    page2 = (await mgr.get(f"{BASE}/kb-articles", params={"limit": 2, "page": 2})).json()
    assert len(page2["data"]) == 2
    assert page2["page"]["total"] == 5
    assert page2["page"]["page"] == 2


async def test_patch_optimistic_lock_and_published_revisions(actor_factory):
    owner_id, other_writer_id, mgr_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    owner = actor_factory(owner_id, *KB_WRITE)
    other_writer = actor_factory(other_writer_id, *KB_WRITE)
    mgr = actor_factory(mgr_id, *KB_MANAGE)

    art = await _create_article(owner, title="Draft v1", summary="Initial summary", body="Initial body")
    assert art["version"] == 1
    assert art["number"] == "KB-0001"

    # Editing draft updates version without creating revision
    patched_draft = await owner.patch(f"{BASE}/kb-articles/{art['id']}", json={"version": 1, "body": "Draft body v2"})
    assert patched_draft.status_code == 200, patched_draft.text
    assert patched_draft.json()["version"] == 2
    assert (await owner.get(f"{BASE}/kb-articles/{art['id']}/revisions")).json() == []

    # Stale version -> 409 VERSION_CONFLICT
    stale = await owner.patch(f"{BASE}/kb-articles/{art['id']}", json={"version": 1, "body": "Stale"})
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "VERSION_CONFLICT"

    # Publish then check non-owner writer cannot edit published (403)
    pub = await _publish(mgr, art["id"])
    assert pub["status"] == "published"
    assert pub["published_by"] == str(mgr_id)
    forbidden = await other_writer.patch(
        f"{BASE}/kb-articles/{art['id']}",
        json={"version": pub["version"], "title": "Hijacked"},
    )
    assert forbidden.status_code == 403

    # Owner and manager edits on published article create revisions immediately, newest first
    ed1 = await owner.patch(
        f"{BASE}/kb-articles/{art['id']}",
        json={"version": pub["version"], "title": "Published v2", "body": "Updated body 2"},
    )
    assert ed1.status_code == 200, ed1.text
    assert ed1.json()["status"] == "published"

    ed2 = await mgr.patch(
        f"{BASE}/kb-articles/{art['id']}",
        json={"version": ed1.json()["version"], "body": "Updated body 3"},
    )
    assert ed2.status_code == 200, ed2.text

    revs_res = await owner.get(f"{BASE}/kb-articles/{art['id']}/revisions")
    assert revs_res.status_code == 200, revs_res.text
    revs = revs_res.json()
    assert [r["revision_no"] for r in revs] == [2, 1]
    assert revs[0]["title"] == "Published v2"
    assert revs[0]["body"] == "Updated body 2"
    assert revs[0]["edited_by"] == str(mgr_id)
    assert revs[1]["title"] == "Draft v1"
    assert revs[1]["body"] == "Draft body v2"
    assert revs[1]["edited_by"] == str(owner_id)


async def test_feedback_counts_upsert_and_refused_on_non_published(actor_factory):
    mgr = actor_factory(uuid.uuid4(), *KB_MANAGE)
    reader_a = actor_factory(uuid.uuid4(), *KB_READ)
    reader_b = actor_factory(uuid.uuid4(), *KB_READ)

    draft = await _create_article(mgr, title="Unpublished guide")
    assert (await mgr.post(f"{BASE}/kb-articles/{draft['id']}/feedback", json={"helpful": True})).status_code == 409

    pub = await _publish(mgr, draft["id"])

    # Reader A votes helpful=True, then flips to False with comment
    r1 = await reader_a.post(f"{BASE}/kb-articles/{pub['id']}/feedback", json={"helpful": True})
    assert r1.status_code == 200, r1.text
    assert (r1.json()["helpful_yes"], r1.json()["helpful_no"]) == (1, 0)
    assert r1.json()["my_feedback"]["helpful"] is True

    r2 = await reader_b.post(f"{BASE}/kb-articles/{pub['id']}/feedback", json={"helpful": True})
    assert (r2.json()["helpful_yes"], r2.json()["helpful_no"]) == (2, 0)

    r3 = await reader_a.post(
        f"{BASE}/kb-articles/{pub['id']}/feedback",
        json={"helpful": False, "comment": "Missing screenshots"},
    )
    assert r3.status_code == 200, r3.text
    assert (r3.json()["helpful_yes"], r3.json()["helpful_no"]) == (1, 1)
    assert r3.json()["my_feedback"] == {
        "helpful": False,
        "comment": "Missing screenshots",
        "created_at": r3.json()["my_feedback"]["created_at"],
    }


async def test_per_company_numbering_and_multi_tenant_isolation(actor_factory):
    org_a_mgr = actor_factory(uuid.uuid4(), *KB_MANAGE)
    art_a1 = await _create_article(org_a_mgr, title="Org A first")
    assert art_a1["number"] == "KB-0001"

    other_org_id = uuid.uuid4()
    other_org_mgr = actor_factory(uuid.uuid4(), *KB_MANAGE, organization_id=other_org_id)
    cat_other = await _create_category(other_org_mgr, "Other Org Cat")
    art_b1 = await _create_article(other_org_mgr, title="Org B first", category_id=cat_other["id"])
    assert art_b1["number"] == "KB-0001"
    await _publish(other_org_mgr, art_b1["id"])

    # Org A cannot read, update, or feedback Org B's article or category
    assert (await org_a_mgr.get(f"{BASE}/kb-articles/{art_b1['id']}")).status_code == 404
    assert (
        await org_a_mgr.patch(f"{BASE}/kb-articles/{art_b1['id']}", json={"version": 1, "title": "Nope"})
    ).status_code == 404
    assert (await org_a_mgr.post(f"{BASE}/kb-categories", json={"name": "Other Org Cat"})).status_code == 201
    assert (await org_a_mgr.patch(f"{BASE}/kb-categories/{cat_other['id']}", json={"name": "Stolen"})).status_code == 404

    # Check Org A list never includes Org B
    assert [r["id"] for r in (await org_a_mgr.get(f"{BASE}/kb-articles")).json()["data"]] == [art_a1["id"]]


async def test_ticket_kb_suggestions_ranking_and_exclusions(actor_factory):
    agent = actor_factory(uuid.uuid4(), *AGENT_KB)
    other_org = actor_factory(uuid.uuid4(), *AGENT_KB, organization_id=uuid.uuid4())

    ticket = await _create_ticket(
        agent,
        subject="Webhook signature failure on invoice sync",
        description="Signatures fail on sync.",
        category="webhooks",
    )

    # 1. Category match + word matches (top)
    cat_match = await _create_article(
        agent,
        title="Verify webhook signature headers",
        ticket_categories=["webhooks"],
        tags=["webhook"],
    )
    await _publish(agent, cat_match["id"])

    # 2. Subject match with higher helpful votes beats lower-helpful match
    high_helpful = await _create_article(
        agent,
        title="Troubleshooting signature validation",
        ticket_categories=["other"],
    )
    await _publish(agent, high_helpful["id"])
    assert (await agent.post(f"{BASE}/kb-articles/{high_helpful['id']}/feedback", json={"helpful": True})).status_code == 200

    low_helpful = await _create_article(
        agent,
        title="Invoice export troubleshooting",
        ticket_categories=["other"],
    )
    await _publish(agent, low_helpful["id"])

    # Excluded: draft, archived, and other org articles
    draft = await _create_article(agent, title="Draft webhook signature", ticket_categories=["webhooks"])
    archived = await _create_article(agent, title="Archived webhook signature", ticket_categories=["webhooks"])
    await _publish(agent, archived["id"])
    await agent.post(f"{BASE}/kb-articles/{archived['id']}/archival")
    other_pub = await _create_article(other_org, title="Webhook signature failure", ticket_categories=["webhooks"])
    await _publish(other_org, other_pub["id"])

    res = await agent.get(f"{BASE}/support-tickets/{ticket['id']}/kb-suggestions")
    assert res.status_code == 200, res.text
    suggestions = res.json()
    ids = [s["id"] for s in suggestions]
    assert ids == [cat_match["id"], high_helpful["id"], low_helpful["id"]]
    assert suggestions[0]["reason"] == "category"
    assert draft["id"] not in ids
    assert archived["id"] not in ids
    assert other_pub["id"] not in ids


async def test_ticket_kb_links_idempotency_unlink_and_from_ticket_draft(actor_factory):
    agent = actor_factory(uuid.uuid4(), *AGENT_KB)
    ticket = await _create_ticket(
        agent,
        subject="SMTP relay auth error 535",
        description="Customer sees 535 authentication unsuccessful.",
        category="email",
    )

    # Add an internal note AND resolve (resolve_ticket creates non-internal comment)
    res_internal = await agent.post(
        f"{BASE}/support-tickets/{ticket['id']}/comments",
        json={"body": "Internal password clue - DO NOT EXPOSE", "is_internal": True},
    )
    assert res_internal.status_code == 201, res_internal.text

    res_resolve = await agent.post(
        f"{BASE}/support-tickets/{ticket['id']}/resolve",
        json={"resolution_note": "Switch to app-specific password."},
    )
    assert res_resolve.status_code == 200, res_resolve.text

    # Create KB article from resolved ticket: prefills subject, description + latest non-internal comment, category
    from_res = await agent.post(
        f"{BASE}/kb-articles",
        json={"from_ticket_id": ticket["id"], "audience": "customer"},
    )
    assert from_res.status_code == 201, from_res.text
    draft_art = from_res.json()
    assert draft_art["title"] == "SMTP relay auth error 535"
    assert "Customer sees 535 authentication unsuccessful." in draft_art["body"]
    assert "Resolved: Switch to app-specific password." in draft_art["body"]
    assert "Internal password clue" not in draft_art["body"]
    assert draft_art["ticket_categories"] == ["email"]
    assert draft_art["linked_ticket_count"] == 1

    # Draft cannot be linked explicitly via PUT, only published articles can
    link_draft = await agent.put(f"{BASE}/support-tickets/{ticket['id']}/kb-links/{draft_art['id']}")
    assert link_draft.status_code == 409

    # Publish separate guide, link idempotently, inspect on GET /support-tickets/{id}, then unlink
    guide = await _create_article(agent, title="Email relay setup")
    await _publish(agent, guide["id"])

    link1 = await agent.put(f"{BASE}/support-tickets/{ticket['id']}/kb-links/{guide['id']}")
    assert link1.status_code == 200, link1.text
    link2 = await agent.put(f"{BASE}/support-tickets/{ticket['id']}/kb-links/{guide['id']}")
    assert link2.status_code == 200, link2.text

    fetched_ticket = await agent.get(f"{BASE}/support-tickets/{ticket['id']}")
    assert fetched_ticket.status_code == 200
    assert [(a["id"], a["kind"]) for a in fetched_ticket.json()["kb_articles"]] == [
        (draft_art["id"], "created_from"),
        (guide["id"], "used"),
    ]

    unlink = await agent.delete(f"{BASE}/support-tickets/{ticket['id']}/kb-links/{guide['id']}")
    assert unlink.status_code == 204
    after_unlink = await agent.get(f"{BASE}/support-tickets/{ticket['id']}")
    assert [(a["id"], a["kind"]) for a in after_unlink.json()["kb_articles"]] == [
        (draft_art["id"], "created_from"),
    ]


async def test_work_unit_deletion_cleans_up_kb_ticket_links_without_fk_error(
    async_client, db_session: AsyncSession, fake_subject_cleanup
):
    now = datetime.now(timezone.utc)
    unit_type = WorkUnitType(
        organization_id=TEST_ORG_ID,
        code=f"proj-{uuid.uuid4().hex[:6]}",
        name="Project",
        category="project",
        requires_client=False,
    )
    db_session.add(unit_type)
    await db_session.flush()

    wu = WorkUnit(
        organization_id=TEST_ORG_ID,
        code=f"PRJ-{uuid.uuid4().hex[:6]}",
        name="Delete With KB Link",
        work_unit_type_id=unit_type.id,
        status="active",
        version=1,
    )
    db_session.add(wu)
    await db_session.flush()

    ticket = SupportTicket(
        organization_id=TEST_ORG_ID,
        ticket_no=f"TKT-{uuid.uuid4().hex[:6]}",
        client_id=uuid.uuid4(),
        work_unit_id=wu.id,
        subject="Project support issue",
        description="Needs fix",
        status="open",
        priority="medium",
        sla_response_due_at=now + timedelta(hours=4),
        sla_resolution_due_at=now + timedelta(hours=24),
        created_by=uuid.uuid4(),
    )
    article = KbArticle(
        organization_id=TEST_ORG_ID,
        number="KB-9001",
        title="Cleanup Guide",
        body="Body",
        audience="internal",
        status="published",
        owner_user_id=uuid.uuid4(),
        created_by=uuid.uuid4(),
        version=1,
    )
    db_session.add_all([ticket, article])
    await db_session.flush()

    link = KbTicketLink(
        ticket_id=ticket.id,
        article_id=article.id,
        kind="used",
        linked_by=uuid.uuid4(),
    )
    db_session.add(link)
    await db_session.commit()

    del_res = await async_client.delete(f"{BASE}/work-units/{wu.id}")
    assert del_res.status_code == 204, del_res.text

    assert (await db_session.get(SupportTicket, ticket.id)) is None
    remaining_links = (
        await db_session.execute(select(KbTicketLink).where(KbTicketLink.ticket_id == ticket.id))
    ).scalars().all()
    assert remaining_links == []
    # Article itself remains intact
    assert (await db_session.get(KbArticle, article.id)) is not None


# --- Review fixes (KB review, 2026-12-17) -----------------------------------------------------


async def test_null_on_a_field_that_always_has_a_value_is_refused_not_a_crash(actor_factory):
    mgr = actor_factory(uuid.uuid4(), *KB_MANAGE)
    art = await _create_article(mgr)
    for field in ("title", "audience", "owner_user_id"):
        res = await mgr.patch(f"{BASE}/kb-articles/{art['id']}", json={"version": 1, field: None})
        assert res.status_code == 422, (field, res.text)

    cleared = await mgr.patch(f"{BASE}/kb-articles/{art['id']}", json={"version": 1, "tags": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["tags"] == []

    cat = await _create_category(mgr, "Nulls")
    for field in ("name", "sort_order", "archived"):
        res = await mgr.patch(f"{BASE}/kb-categories/{cat['id']}", json={field: None})
        assert res.status_code == 422, (field, res.text)


async def test_search_matches_body_tags_and_is_case_insensitive(actor_factory):
    mgr = actor_factory(uuid.uuid4(), *KB_MANAGE)
    a = await _create_article(mgr, title="Printer jams", body="Open the TRAY and pull gently.", tags=["Hardware"])
    await _create_article(mgr, title="VPN setup", body="Install the client.", tags=["network"], ticket_categories=["vpn"])
    await _publish(mgr, a["id"])

    by_body = (await mgr.get(f"{BASE}/kb-articles", params={"q": "tray"})).json()["data"]
    assert [r["title"] for r in by_body] == ["Printer jams"]
    by_tag_text = (await mgr.get(f"{BASE}/kb-articles", params={"q": "hardware"})).json()["data"]
    assert [r["title"] for r in by_tag_text] == ["Printer jams"]
    by_tag = (await mgr.get(f"{BASE}/kb-articles", params={"tag": "HARDWARE"})).json()["data"]
    assert [r["title"] for r in by_tag] == ["Printer jams"]
    # "net" is inside "network" but is not the tag: the exact tag check still applies.
    assert (await mgr.get(f"{BASE}/kb-articles", params={"tag": "net"})).json()["data"] == []
    by_cat = (await mgr.get(f"{BASE}/kb-articles", params={"ticket_category": "vpn"})).json()["data"]
    assert [r["title"] for r in by_cat] == ["VPN setup"]
