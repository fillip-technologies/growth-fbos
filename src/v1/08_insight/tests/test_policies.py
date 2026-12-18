"""M5 + SP1 Policy & SOP lifecycle: paging, visibility, steps, links, audience & acknowledgement status."""

import uuid

import pytest

import permissions
from tests.conftest import BASE, OTHER_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio


async def test_policy_and_sop_versions_publish_and_acknowledgement_flow(client_as):
    admin = client_as(permissions.POLICY_READ, permissions.POLICY_ACKNOWLEDGE, permissions.POLICY_MANAGE)

    # Create SOP v1 in draft -> cannot acknowledge until published; acknowledgement_required defaults True for sop.
    created = await admin.post(
        f"{BASE}/policies",
        json={
            "code": "SOP-SEC-01",
            "title": "Incident Response SOP",
            "kind": "sop",
            "category": "security",
            "summary": "Steps for handling production incidents",
            "content": "1. Triage\n2. Contain\n3. Postmortem",
            "steps": [
                {"no": 1, "title": "Triage alert", "detail": "Check severity", "role": "On-call engineer"},
                {"no": 2, "title": "Contain blast radius", "role": "Incident lead"},
            ],
            "review_by": "2027-06-01",
        },
    )
    assert created.status_code == 201, created.text
    sop = created.json()
    assert (sop["code"], sop["kind"], sop["status"], sop["version_no"]) == ("SOP-SEC-01", "sop", "draft", 1)
    assert sop["acknowledgement_required"] is True
    assert len(sop["steps"]) == 2
    assert sop["steps"][0]["role"] == "On-call engineer"
    assert (await admin.post(f"{BASE}/policies/{sop['id']}/acknowledge")).status_code == 409

    # Publish v1 -> can acknowledge idempotently.
    pub = await admin.post(f"{BASE}/policies/{sop['id']}/publish")
    assert pub.status_code == 200 and pub.json()["status"] == "active"

    # Publishing prevents mutating v1 versioned fields without creating a new version (409 CREATE_A_NEW_VERSION).
    for patch_body in (
        {"content": "Tampered"},
        {"summary": "Tampered summary"},
        {"category": "ops"},
        {"steps": [{"no": 1, "title": "Tampered"}]},
        {"review_by": "2028-01-01"},
        {"effective_from": "2026-12-01"},
    ):
        res = await admin.patch(f"{BASE}/policies/{sop['id']}", json=patch_body)
        assert res.status_code == 409, patch_body
        assert res.json()["detail"]["code"] == "CREATE_A_NEW_VERSION"

    # Non-versioned metadata remains editable on an active policy.
    meta_patch = await admin.patch(
        f"{BASE}/policies/{sop['id']}",
        json={"title": "Incident Response SOP (Updated)", "acknowledgement_required": True},
    )
    assert meta_patch.status_code == 200
    assert meta_patch.json()["title"] == "Incident Response SOP (Updated)"

    ack1 = await admin.post(f"{BASE}/policies/{sop['id']}/acknowledge")
    assert ack1.status_code == 200 and ack1.json()["policy_version"] == 1
    ack_dup = await admin.post(f"{BASE}/policies/{sop['id']}/acknowledge")
    assert ack_dup.status_code == 200 and ack_dup.json()["id"] == ack1.json()["id"]

    # Create draft v2 -> live v1 stays active while v2 draft is editable.
    v2_draft = await admin.post(
        f"{BASE}/policies/{sop['id']}/versions",
        json={"summary": "v2 draft summary", "steps": [{"no": 1, "title": "Step A"}], "publish": False},
    )
    assert v2_draft.status_code == 201
    assert v2_draft.json()["version_no"] == 1
    assert v2_draft.json()["summary"] == "Steps for handling production incidents"

    edited_v2 = await admin.patch(f"{BASE}/policies/{sop['id']}", json={"summary": "v2 edited summary"})
    assert edited_v2.status_code == 200
    assert edited_v2.json()["versions"][0]["summary"] == "v2 edited summary"

    # Publish v2 -> v1 superseded, user needs fresh ack for v2.
    pub_v2 = await admin.post(f"{BASE}/policies/{sop['id']}/publish")
    assert pub_v2.status_code == 200
    v2_body = pub_v2.json()
    assert v2_body["version_no"] == 2 and v2_body["acknowledged_by_me"] is False
    assert v2_body["summary"] == "v2 edited summary"
    assert [v["status"] for v in v2_body["versions"]] == ["published", "superseded"]

    # Ack v2 and verify version filter on /acknowledgements.
    await admin.post(f"{BASE}/policies/{sop['id']}/acknowledge")
    acks_v2 = (await admin.get(f"{BASE}/policies/{sop['id']}/acknowledgements", params={"version_no": 2})).json()
    assert len(acks_v2) == 1 and acks_v2[0]["policy_version"] == 2

    # List filter by kind=sop and review_due_before.
    listed = (await admin.get(f"{BASE}/policies", params={"kind": "sop", "review_due_before": "2027-12-31"})).json()
    assert [p["code"] for p in listed["data"]] == ["SOP-SEC-01"]
    assert listed["data"][0]["acknowledged_by_me"] is True

    # Retire -> cannot add versions, edit, or acknowledge.
    ret = await admin.post(f"{BASE}/policies/{sop['id']}/retire")
    assert ret.status_code == 200 and ret.json()["status"] == "retired"
    assert (await admin.post(f"{BASE}/policies/{sop['id']}/acknowledge")).status_code == 409
    assert (await admin.put(f"{BASE}/policies/{sop['id']}/links", json=[])).status_code == 409


async def test_paging_with_mixed_kinds_returns_full_pages(client_as):
    admin = client_as(permissions.POLICY_READ, permissions.POLICY_MANAGE)

    # Interleave 4 policies and 4 SOPs so post-paging filtering would yield partial pages.
    for idx in range(4):
        p_res = await admin.post(
            f"{BASE}/policies",
            json={"code": f"DOC-{idx * 2:02d}", "title": f"Policy {idx}", "kind": "policy", "publish": True},
        )
        assert p_res.status_code == 201
        assert p_res.json()["acknowledgement_required"] is False

        s_res = await admin.post(
            f"{BASE}/policies",
            json={"code": f"DOC-{idx * 2 + 1:02d}", "title": f"SOP {idx}", "kind": "sop", "publish": True},
        )
        assert s_res.status_code == 201
        assert s_res.json()["acknowledgement_required"] is True

    page1 = (await admin.get(f"{BASE}/policies", params={"kind": "sop", "limit": 2})).json()
    assert [p["code"] for p in page1["data"]] == ["DOC-01", "DOC-03"]
    assert page1["page"]["has_more"] is True

    page2 = (
        await admin.get(f"{BASE}/policies", params={"kind": "sop", "limit": 2, "cursor": page1["page"]["next_cursor"]})
    ).json()
    assert [p["code"] for p in page2["data"]] == ["DOC-05", "DOC-07"]
    assert page2["page"]["has_more"] is False


async def test_visibility_rules_for_member_owner_and_manager(client_as):
    owner_id = uuid.uuid4()
    other_member_id = uuid.uuid4()

    admin = client_as(permissions.POLICY_READ, permissions.POLICY_MANAGE)
    draft_res = await admin.post(
        f"{BASE}/policies",
        json={"code": "SOP-DRAFT", "title": "Draft SOP", "kind": "sop", "owner_user_id": str(owner_id)},
    )
    assert draft_res.status_code == 201
    draft_id = draft_res.json()["id"]

    active_res = await admin.post(
        f"{BASE}/policies",
        json={"code": "SOP-ACTIVE", "title": "Active SOP", "kind": "sop", "owner_user_id": str(owner_id), "publish": True},
    )
    assert active_res.status_code == 201
    active_id = active_res.json()["id"]
    await admin.post(
        f"{BASE}/policies/{active_id}/versions",
        json={"summary": "Unpublished v2", "publish": False},
    )

    retired_res = await admin.post(
        f"{BASE}/policies",
        json={"code": "POL-OLD", "title": "Retired Policy", "kind": "policy", "publish": True},
    )
    retired_id = retired_res.json()["id"]
    await admin.post(f"{BASE}/policies/{retired_id}/retire")

    # Regular member: no drafts, no retired in default list, no version history, 404 on draft, 403 on acks.
    member = client_as(permissions.POLICY_READ, user_id=other_member_id)
    member_list = (await member.get(f"{BASE}/policies")).json()
    assert [p["code"] for p in member_list["data"]] == ["SOP-ACTIVE"]

    retired_list = (await member.get(f"{BASE}/policies", params={"status": "retired"})).json()
    assert [p["code"] for p in retired_list["data"]] == ["POL-OLD"]

    assert (await member.get(f"{BASE}/policies/{draft_id}")).status_code == 404
    active_detail = (await member.get(f"{BASE}/policies/{active_id}")).json()
    assert active_detail["version_no"] == 1
    assert active_detail["versions"] == []

    assert (await member.get(f"{BASE}/policies/{active_id}/acknowledgements")).status_code == 403
    assert (await member.get(f"{BASE}/policies/{active_id}/acknowledgement-status")).status_code == 403

    # Owner (without POLICY_MANAGE): sees own draft, full versions, and ack lists.
    owner = client_as(permissions.POLICY_READ, user_id=owner_id)
    owner_list = (await owner.get(f"{BASE}/policies")).json()
    assert {p["code"] for p in owner_list["data"]} == {"SOP-ACTIVE", "SOP-DRAFT"}
    assert (await owner.get(f"{BASE}/policies/{draft_id}")).status_code == 200
    owner_detail = (await owner.get(f"{BASE}/policies/{active_id}")).json()
    assert [v["version_no"] for v in owner_detail["versions"]] == [2, 1]
    assert (await owner.get(f"{BASE}/policies/{active_id}/acknowledgements")).status_code == 200
    assert (await owner.get(f"{BASE}/policies/{active_id}/acknowledgement-status")).status_code == 200

    # Other organization cannot read it (404).
    other_org_admin = client_as(permissions.POLICY_READ, permissions.POLICY_MANAGE, org_id=OTHER_ORG_ID)
    assert (await other_org_admin.get(f"{BASE}/policies/{active_id}")).status_code == 404


async def test_audience_check_for_me_and_acknowledgement_status(client_as, fake_people):
    unit_sales = uuid.uuid4()
    unit_ops = uuid.uuid4()
    alice = fake_people.add("Alice", unit_sales)
    bob = fake_people.add("Bob", unit_ops)

    admin = client_as(permissions.POLICY_READ, permissions.POLICY_MANAGE)

    # Company-wide SOP (empty audience).
    all_sop = (
        await admin.post(
            f"{BASE}/policies",
            json={"code": "SOP-ALL", "title": "All Staff SOP", "kind": "sop", "publish": True},
        )
    ).json()

    # Sales-only SOP.
    sales_sop = (
        await admin.post(
            f"{BASE}/policies",
            json={
                "code": "SOP-SALES",
                "title": "Sales SOP",
                "kind": "sop",
                "audience_unit_ids": [str(unit_sales)],
                "publish": True,
            },
        )
    ).json()

    # Optional policy (acknowledgement_required=False) -> excluded from for_me.
    await admin.post(
        f"{BASE}/policies",
        json={"code": "POL-OPT", "title": "Optional Policy", "kind": "policy", "publish": True},
    )

    # Bob is in ops, not sales -> for_me shows only SOP-ALL; acknowledging SOP-SALES gives 403 NOT_IN_AUDIENCE.
    bob_client = client_as(permissions.POLICY_READ, permissions.POLICY_ACKNOWLEDGE, user_id=bob.id)
    bob_for_me = (await bob_client.get(f"{BASE}/policies", params={"for_me": "true"})).json()
    assert [p["code"] for p in bob_for_me["data"]] == ["SOP-ALL"]

    out_res = await bob_client.post(f"{BASE}/policies/{sales_sop['id']}/acknowledge")
    assert out_res.status_code == 403
    assert out_res.json()["detail"]["code"] == "NOT_IN_AUDIENCE"

    # Identity down on restricted acknowledge -> 503 PEOPLE_UNAVAILABLE (never record unchecked).
    fake_people.unavailable = True
    down_ack = await bob_client.post(f"{BASE}/policies/{sales_sop['id']}/acknowledge")
    assert down_ack.status_code == 503
    assert down_ack.json()["detail"]["code"] == "PEOPLE_UNAVAILABLE"

    # Identity down on for_me with restricted policy -> 503 PEOPLE_UNAVAILABLE.
    down_for_me = await bob_client.get(f"{BASE}/policies", params={"for_me": "true"})
    assert down_for_me.status_code == 503
    assert down_for_me.json()["detail"]["code"] == "PEOPLE_UNAVAILABLE"

    # Identity down on acknowledgement-status -> 503 PEOPLE_UNAVAILABLE (never partial list).
    admin = client_as(permissions.POLICY_READ, permissions.POLICY_MANAGE)
    down_status = await admin.get(f"{BASE}/policies/{sales_sop['id']}/acknowledgement-status")
    assert down_status.status_code == 503
    assert down_status.json()["detail"]["code"] == "PEOPLE_UNAVAILABLE"
    fake_people.unavailable = False

    # Empty audience policy can be acknowledged without unit membership check.
    bob_client = client_as(permissions.POLICY_READ, permissions.POLICY_ACKNOWLEDGE, user_id=bob.id)
    assert (await bob_client.post(f"{BASE}/policies/{all_sop['id']}/acknowledge")).status_code == 200
    bob_for_me_after = (await bob_client.get(f"{BASE}/policies", params={"for_me": "true"})).json()
    assert bob_for_me_after["data"] == []

    # Alice is in sales -> sees both SOP-ALL and SOP-SALES in for_me, acknowledges SOP-SALES v1.
    alice_client = client_as(permissions.POLICY_READ, permissions.POLICY_ACKNOWLEDGE, user_id=alice.id)
    alice_for_me = (await alice_client.get(f"{BASE}/policies", params={"for_me": "true"})).json()
    assert [p["code"] for p in alice_for_me["data"]] == ["SOP-ALL", "SOP-SALES"]
    assert (await alice_client.post(f"{BASE}/policies/{sales_sop['id']}/acknowledge")).status_code == 200

    # Status for SOP-SALES v1: Alice acknowledged, audience_size 1, pending empty.
    admin = client_as(permissions.POLICY_READ, permissions.POLICY_MANAGE)
    status_v1 = (await admin.get(f"{BASE}/policies/{sales_sop['id']}/acknowledgement-status")).json()
    assert status_v1["version_no"] == 1
    assert status_v1["audience_size"] == 1
    assert [a["name"] for a in status_v1["acknowledged"]] == ["Alice"]
    assert status_v1["pending"] == []

    # Publish v2 -> Alice's v1 acknowledgement counts as pending on v2!
    await admin.post(
        f"{BASE}/policies/{sales_sop['id']}/versions",
        json={"summary": "v2", "publish": True},
    )
    status_v2 = (await admin.get(f"{BASE}/policies/{sales_sop['id']}/acknowledgement-status")).json()
    assert status_v2["version_no"] == 2
    assert status_v2["acknowledged"] == []
    assert [p["name"] for p in status_v2["pending"]] == ["Alice"]

    # Company-wide status for SOP-ALL includes both Alice and Bob.
    all_status = (await admin.get(f"{BASE}/policies/{all_sop['id']}/acknowledgement-status")).json()
    assert all_status["audience_size"] == 2
    assert [a["name"] for a in all_status["acknowledged"]] == ["Bob"]
    assert [p["name"] for p in all_status["pending"]] == ["Alice"]


async def test_links_replace_and_filter_by_target(client_as):
    admin = client_as(permissions.POLICY_READ, permissions.POLICY_MANAGE)
    tt1 = uuid.uuid4()
    tt2 = uuid.uuid4()
    wf1 = uuid.uuid4()

    draft_sop = (
        await admin.post(
            f"{BASE}/policies",
            json={"code": "SOP-LINK-DRAFT", "title": "Draft Linked SOP", "kind": "sop"},
        )
    ).json()
    active_sop = (
        await admin.post(
            f"{BASE}/policies",
            json={"code": "SOP-LINK-ACTIVE", "title": "Active Linked SOP", "kind": "sop", "publish": True},
        )
    ).json()

    # Link both SOPs to tt1, and active_sop also to wf1.
    link_res = await admin.put(
        f"{BASE}/policies/{active_sop['id']}/links",
        json=[
            {"target_type": "task_type", "target_id": str(tt1), "label": "Server Patch"},
            {"target_type": "workflow_definition", "target_id": str(wf1), "label": "Release Flow"},
        ],
    )
    assert link_res.status_code == 200
    assert len(link_res.json()["links"]) == 2

    await admin.put(
        f"{BASE}/policies/{draft_sop['id']}/links",
        json=[{"target_type": "task_type", "target_id": str(tt1), "label": "Server Patch"}],
    )

    # Filter by task_type_id returns only active linked SOPs.
    member = client_as(permissions.POLICY_READ, user_id=uuid.uuid4())
    by_tt1 = (await member.get(f"{BASE}/policies", params={"task_type_id": str(tt1)})).json()
    assert [p["code"] for p in by_tt1["data"]] == ["SOP-LINK-ACTIVE"]

    by_wf1 = (await member.get(f"{BASE}/policies", params={"workflow_definition_id": str(wf1)})).json()
    assert [p["code"] for p in by_wf1["data"]] == ["SOP-LINK-ACTIVE"]

    # Replace links on active_sop to tt2 only -> tt1 returns empty, tt2 returns active_sop.
    admin = client_as(permissions.POLICY_READ, permissions.POLICY_MANAGE)
    replaced = await admin.put(
        f"{BASE}/policies/{active_sop['id']}/links",
        json=[{"target_type": "task_type", "target_id": str(tt2), "label": "Audit Task"}],
    )
    assert replaced.status_code == 200
    assert [l["target_id"] for l in replaced.json()["links"]] == [str(tt2)]

    assert (await admin.get(f"{BASE}/policies", params={"task_type_id": str(tt1)})).json()["data"] == []
    assert [
        p["code"]
        for p in (await admin.get(f"{BASE}/policies", params={"task_type_id": str(tt2)})).json()["data"]
    ] == ["SOP-LINK-ACTIVE"]

    # Duplicate link rejected (422); >20 links rejected (422); >50 steps rejected (422).
    dup_link = await admin.put(
        f"{BASE}/policies/{active_sop['id']}/links",
        json=[
            {"target_type": "task_type", "target_id": str(tt2), "label": "A"},
            {"target_type": "task_type", "target_id": str(tt2), "label": "B"},
        ],
    )
    assert dup_link.status_code == 422

    too_many_links = [
        {"target_type": "task_type", "target_id": str(uuid.uuid4()), "label": f"T{i}"} for i in range(21)
    ]
    assert (await admin.put(f"{BASE}/policies/{active_sop['id']}/links", json=too_many_links)).status_code == 422

    too_many_steps = [{"no": 1, "title": f"Step {i}"} for i in range(51)]
    assert (
        await admin.post(
            f"{BASE}/policies",
            json={"code": "SOP-BIG", "title": "Too many steps", "kind": "sop", "steps": too_many_steps},
        )
    ).status_code == 422


# --- Review fixes (SP1 review, 2026-12-17) ---------------------------------------------------


async def test_status_says_when_identity_did_not_return_everyone(client_as, fake_people):
    fake_people.add("Alice", uuid.uuid4())
    admin = client_as(permissions.POLICY_READ, permissions.POLICY_MANAGE)
    sop = (
        await admin.post(f"{BASE}/policies", json={"code": "SOP-BIGORG", "title": "Everyone", "kind": "sop", "publish": True})
    ).json()

    assert (await admin.get(f"{BASE}/policies/{sop['id']}/acknowledgement-status")).json()["complete"] is True
    fake_people.has_more = True
    assert (await admin.get(f"{BASE}/policies/{sop['id']}/acknowledgement-status")).json()["complete"] is False


async def test_a_draft_version_does_not_change_the_live_kind(client_as):
    admin = client_as(permissions.POLICY_READ, permissions.POLICY_MANAGE)
    live = (
        await admin.post(f"{BASE}/policies", json={"code": "POL-KIND", "title": "Live", "kind": "policy", "publish": True})
    ).json()

    await admin.post(f"{BASE}/policies/{live['id']}/versions", json={"kind": "sop", "publish": False})
    assert (await admin.get(f"{BASE}/policies", params={"kind": "policy"})).json()["data"][0]["code"] == "POL-KIND"
    assert (await admin.get(f"{BASE}/policies", params={"kind": "sop"})).json()["data"] == []

    await admin.patch(f"{BASE}/policies/{live['id']}", json={"kind": "sop"})  # edits the draft only
    assert (await admin.get(f"{BASE}/policies/{live['id']}")).json()["kind"] == "policy"

    await admin.post(f"{BASE}/policies/{live['id']}/publish")
    assert (await admin.get(f"{BASE}/policies/{live['id']}")).json()["kind"] == "sop"


async def test_identity_client_reads_people_as_identity_answers():
    import httpx

    from exceptions import PeopleUnavailableError
    from services.identity_client import IdentityClient

    org = uuid.uuid4()
    person = uuid.uuid4()
    gone_unit = uuid.uuid4()
    broken_unit = uuid.uuid4()
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.headers["X-FBOS-Internal-Token"] == "secret"
        if request.url.path.endswith("/people/names"):
            ids = request.url.params.get_list("user_id")
            return httpx.Response(200, json={"data": [{"id": i, "name": "N"} for i in ids], "has_more": False})
        unit = request.url.params.get("unit_id")
        if unit == str(gone_unit):
            return httpx.Response(404, json={"code": "NOT_FOUND", "message": "Org unit not found"})
        if unit == str(broken_unit):
            return httpx.Response(500, json={})
        return httpx.Response(
            200, json={"data": [{"id": str(person), "name": "Alice", "home_unit_id": None}], "has_more": True}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://identity") as http:
        client = IdentityClient(http, "secret")
        found, has_more = await client.people_page(org)
        assert [p.name for p in found] == ["Alice"] and has_more is True

        # A unit that no longer exists has nobody in it; any other failure is "unavailable".
        assert await client.people_page(org, unit_id=gone_unit) == ([], False)
        with pytest.raises(PeopleUnavailableError):
            await client.people(org, unit_id=broken_unit)
        calls.clear()

        many = [uuid.uuid4() for _ in range(450)]
        names = await client.people_names(org, many + many[:10])
        assert len(names) == 450
        assert len(calls) == 3  # 200 + 200 + 50: identity names at most 200 per call


async def test_a_new_version_can_clear_text_and_keeps_what_is_left_out(client_as):
    admin = client_as(permissions.POLICY_READ, permissions.POLICY_MANAGE)
    sop = (
        await admin.post(
            f"{BASE}/policies",
            json={"code": "SOP-CLEAR", "title": "Clear", "kind": "sop", "summary": "Old", "content": "Body", "publish": True},
        )
    ).json()

    v2 = (await admin.post(f"{BASE}/policies/{sop['id']}/versions", json={"summary": None, "publish": True})).json()
    assert v2["summary"] is None
    assert v2["content"] == "Body"
