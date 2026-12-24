"""Job descriptions: versions, who sees drafts, the company switch, linking posts, acceptance, openings, import."""
import uuid

import pytest
from sqlalchemy import select, update

from models.platform import Outbox
from models.worker import Worker
from services.outbox_tasks import CLOSE_EVENT, UPSERT_EVENT
from tests.conftest import TEST_USER_ID
from tests.test_designation_from_identity import user_with, worker_of
from tests.test_role_change_posts import approve, posts_of
from tests.test_role_changes import act_as, as_requester, make_position, make_worker, request

OTHER_USER = uuid.UUID("0191f3a2-0099-7099-8099-0000000000aa")
DUTY = {"area": "Sales", "text": "Call new leads within a day", "frequency": "daily", "weight_pct": 60, "measure": "Leads called"}
REPORT = {"area": "Reporting", "text": "Send the weekly report", "frequency": "weekly", "weight_pct": 40}


async def make_profile(client, title="Sales Executive", code=None) -> str:
    res = await client.post(
        "/v1/job-profiles",
        json={"title": title, "job_code": code or title.upper().replace(" ", "_"), "job_family": "Sales", "job_level": "L2"},
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


async def draft(client, profile_id, **body) -> dict:
    res = await client.post(f"/v1/job-profiles/{profile_id}/job-descriptions", json=body)
    assert res.status_code == 201, res.text
    return res.json()


async def edit(client, jd_id, **body) -> dict:
    res = await client.patch(f"/v1/job-descriptions/{jd_id}", json=body)
    assert res.status_code == 200, res.text
    return res.json()


async def publish(client, jd_id, **body) -> dict:
    res = await client.post(f"/v1/job-descriptions/{jd_id}/publish", json=body)
    assert res.status_code == 200, res.text
    return res.json()


async def published_jd(client, profile_id, duties=(DUTY,), **publish_body) -> dict:
    jd = await draft(client, profile_id)
    await edit(client, jd["id"], purpose="Wins new customers.", responsibilities=list(duties))
    return await publish(client, jd["id"], **publish_body)


async def switch_on(client, **fields) -> None:
    res = await client.patch("/v1/job-description-settings", json={"job_descriptions_enabled": True, **fields})
    assert res.status_code == 200, res.text


async def link(client, worker_id, profile_id) -> dict:
    post_ref = (await posts_of(client, worker_id))[0]["post_ref"]
    res = await client.put(f"/v1/workers/{worker_id}/posts/{post_ref}/job-profile", json={"job_profile_id": profile_id})
    assert res.status_code == 200, res.text
    return res.json()


async def outbox(db_session, event_type) -> list[dict]:
    rows = (await db_session.execute(select(Outbox).where(Outbox.event_type == event_type))).scalars().all()
    return [row.payload for row in rows if row.payload["link_key"].startswith("people.job_description:")]


@pytest.mark.asyncio
async def test_versions_draft_publish_retire_and_compare(async_client):
    profile_id = await make_profile(async_client)
    first = await draft(async_client, profile_id, template_code="sales_executive")
    assert first["version"] == 1 and first["status"] == "draft"
    assert len(first["responsibilities"]) == 5 and first["weight_total"] == 100
    assert all(r["id"] for r in first["responsibilities"])

    again = await async_client.post(f"/v1/job-profiles/{profile_id}/job-descriptions", json={})
    assert again.status_code == 409 and again.json()["code"] == "JOB_DESCRIPTION_DRAFT_EXISTS"

    v1 = await publish(async_client, first["id"], change_note="First")
    assert v1["status"] == "published" and v1["needs_reacceptance"] is True  # a first version always asks
    refused = await async_client.patch(f"/v1/job-descriptions/{v1['id']}", json={"purpose": "x"})
    assert refused.status_code == 409 and refused.json()["code"] == "JOB_DESCRIPTION_PUBLISHED"

    second = await draft(async_client, profile_id)  # copies the published version, ids included
    assert second["version"] == 2 and second["responsibilities"] == v1["responsibilities"]
    duties = second["responsibilities"]
    changed = {**duties[0], "target": "95%"}
    await edit(async_client, second["id"], responsibilities=[changed, *duties[2:], REPORT])
    v2 = await publish(async_client, second["id"])
    assert v2["needs_reacceptance"] is False

    versions = (await async_client.get(f"/v1/job-profiles/{profile_id}/job-descriptions")).json()
    assert [(v["version"], v["status"]) for v in versions] == [(2, "published"), (1, "retired")]
    current = (await async_client.get(f"/v1/job-profiles/{profile_id}/job-description")).json()
    assert current["id"] == v2["id"]

    diff = (await async_client.get(f"/v1/job-descriptions/{v1['id']}/compare/{v2['id']}")).json()
    assert [r["text"] for r in diff["responsibilities"]["added"]] == [REPORT["text"]]
    assert [r["id"] for r in diff["responsibilities"]["removed"]] == [duties[1]["id"]]
    assert [c["after"]["target"] for c in diff["responsibilities"]["changed"]] == ["95%"]
    assert diff["purpose_changed"] is False

    listed = {p["id"]: p for p in (await async_client.get("/v1/job-profiles")).json()}
    assert listed[profile_id]["published_version"] == 2 and listed[profile_id]["draft_version"] is None


@pytest.mark.asyncio
async def test_publishing_needs_a_purpose_and_a_duty_and_a_draft_can_be_thrown_away(async_client):
    profile_id = await make_profile(async_client)
    jd = await draft(async_client, profile_id)
    res = await async_client.post(f"/v1/job-descriptions/{jd['id']}/publish", json={})
    assert res.status_code == 422 and res.json()["errors"][0]["field"] == "purpose"
    await edit(async_client, jd["id"], purpose="Why")
    res = await async_client.post(f"/v1/job-descriptions/{jd['id']}/publish", json={})
    assert res.status_code == 422 and res.json()["errors"][0]["field"] == "responsibilities"

    same_id = str(uuid.uuid4())
    res = await async_client.patch(
        f"/v1/job-descriptions/{jd['id']}", json={"responsibilities": [{**DUTY, "id": same_id}, {**REPORT, "id": same_id}]}
    )
    assert res.status_code == 422

    assert (await async_client.delete(f"/v1/job-descriptions/{jd['id']}")).status_code == 204
    assert (await async_client.get(f"/v1/job-descriptions/{jd['id']}")).status_code == 404


@pytest.mark.asyncio
async def test_drafts_are_seen_only_by_those_who_write_them_and_only_managers_publish(async_client):
    profile_id = await make_profile(async_client)
    v1 = await published_jd(async_client, profile_id)
    v2 = await draft(async_client, profile_id)

    act_as(OTHER_USER, "people.employee.read")
    versions = (await async_client.get(f"/v1/job-profiles/{profile_id}/job-descriptions")).json()
    assert [v["id"] for v in versions] == [v1["id"]]
    assert (await async_client.get(f"/v1/job-descriptions/{v2['id']}")).status_code == 404
    assert (await async_client.get(f"/v1/job-descriptions/{v1['id']}")).status_code == 200
    listed = {p["id"]: p for p in (await async_client.get("/v1/job-profiles")).json()}
    assert listed[profile_id]["draft_version"] is None and listed[profile_id]["published_version"] == 1
    assert (await async_client.patch(f"/v1/job-descriptions/{v2['id']}", json={"purpose": "x"})).status_code == 403
    assert (await async_client.get("/v1/job-description-templates")).status_code == 403

    act_as(OTHER_USER, "people.job_description.write")
    # A writer lists the designations (with their drafts) even without reading employees.
    listed = {p["id"]: p for p in (await async_client.get("/v1/job-profiles")).json()}
    assert listed[profile_id]["draft_version"] == 2
    assert (await async_client.patch(f"/v1/job-descriptions/{v2['id']}", json={"purpose": "Better"})).status_code == 200
    res = await async_client.post(f"/v1/job-descriptions/{v2['id']}/publish", json={})
    assert res.status_code == 403
    assert (await async_client.patch("/v1/job-description-settings", json={"job_descriptions_enabled": True})).status_code == 403
    as_requester()


@pytest.mark.asyncio
async def test_another_organizations_job_description_is_not_found(async_client):
    profile_id = await make_profile(async_client)
    v1 = await published_jd(async_client, profile_id)
    other = {"X-Organization-Id": str(uuid.uuid4())}
    assert (await async_client.get(f"/v1/job-descriptions/{v1['id']}", headers=other)).status_code == 404
    assert (await async_client.get(f"/v1/job-profiles/{profile_id}/job-descriptions", headers=other)).status_code == 404
    assert (await async_client.patch(f"/v1/job-profiles/{profile_id}", json={"title": "x"}, headers=other)).status_code == 404


@pytest.mark.asyncio
async def test_a_linked_post_takes_the_designation_and_identity_no_longer_changes_it(async_client, db_session, identity):
    user = user_with(identity, ("member", "Member"))
    worker_id = await make_worker(async_client, user_id=user)
    assert (await worker_of(async_client, worker_id))["designation"] == "Member"
    profile_id = await make_profile(async_client)

    post = await link(async_client, worker_id, profile_id)
    assert post["title"] == "Sales Executive" and post["job_profile_id"] == profile_id
    assert post["job_description_id"] is None  # no published version yet

    await db_session.execute(update(Worker).where(Worker.id == uuid.UUID(worker_id)).values(designation_checked_at=None))
    await db_session.commit()
    detail = await worker_of(async_client, worker_id)  # opening it checks Identity again
    assert detail["designation"] == "Sales Executive"
    worker = (await db_session.execute(select(Worker).where(Worker.id == uuid.UUID(worker_id)))).scalar_one()
    assert worker.designation_checked_at is not None  # checked, so the sweep moves on to others

    renamed = await async_client.patch(f"/v1/job-profiles/{profile_id}", json={"title": "Sales Officer"})
    assert renamed.status_code == 200
    assert (await worker_of(async_client, worker_id))["designation"] == "Sales Officer"

    await async_client.patch(f"/v1/job-profiles/{profile_id}", json={"status": "retired"})
    other = await make_worker(async_client, "second@company.com")
    post_ref = (await posts_of(async_client, other))[0]["post_ref"]
    res = await async_client.put(f"/v1/workers/{other}/posts/{post_ref}/job-profile", json={"job_profile_id": profile_id})
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_while_switched_off_nothing_reaches_employees(async_client, db_session):
    profile_id = await make_profile(async_client)
    me = await make_worker(async_client, user_id=str(TEST_USER_ID))
    await link(async_client, me, profile_id)
    v1 = await published_jd(async_client, profile_id)

    assert (await async_client.get("/v1/job-description-settings")).json() == {
        "job_descriptions_enabled": False,
        "job_description_acceptance": True,
        "warning_active_months": 12,
        "verification_required": False,
    }
    mine = (await async_client.get("/v1/workers/me/job-descriptions")).json()
    assert mine == {"enabled": False, "acceptance": False, "posts": []}
    res = await async_client.post("/v1/workers/me/job-description-acknowledgements", json={"job_description_id": v1["id"]})
    assert res.status_code == 409 and res.json()["code"] == "JOB_DESCRIPTIONS_OFF"
    assert await outbox(db_session, UPSERT_EVENT) == []


@pytest.mark.asyncio
async def test_switching_on_asks_holders_to_accept_and_accepting_closes_the_task(async_client, db_session):
    profile_id = await make_profile(async_client)
    me = await make_worker(async_client, user_id=str(TEST_USER_ID))
    no_login = await make_worker(async_client, "nologin@company.com")
    await link(async_client, me, profile_id)
    await link(async_client, no_login, profile_id)
    v1 = await published_jd(async_client, profile_id)

    await switch_on(async_client)
    [asked] = await outbox(db_session, UPSERT_EVENT)  # the one without a login has no My work
    assert asked["event_key"] == "people.job_description.accept"
    assert asked["assignee_user_id"] == str(TEST_USER_ID)
    assert asked["link_key"] == f"people.job_description:{me}:{v1['id']}"

    mine = (await async_client.get("/v1/workers/me/job-descriptions")).json()
    assert mine["enabled"] is True
    [entry] = mine["posts"]
    assert entry["job_description"]["id"] == v1["id"] and entry["needs_acceptance"] is True

    holders = (await async_client.get(f"/v1/job-profiles/{profile_id}/holders")).json()
    assert {h["has_login"]: h["needs_acceptance"] for h in holders["data"]} == {True: True, False: True}

    res = await async_client.post("/v1/workers/me/job-description-acknowledgements", json={"job_description_id": v1["id"]})
    assert res.status_code == 201, res.text
    assert res.json()["version"] == 1
    [closed] = await outbox(db_session, CLOSE_EVENT)
    assert closed["link_key"] == asked["link_key"] and closed["outcome"] == "accepted"
    entry = (await async_client.get("/v1/workers/me/job-descriptions")).json()["posts"][0]
    assert entry["needs_acceptance"] is False and entry["accepted_version"] == 1

    # A small edit does not ask again; a version that asks does, and the older task is closed.
    v2 = await published_jd(async_client, profile_id, duties=(DUTY, REPORT))
    assert len(await outbox(db_session, UPSERT_EVENT)) == 1
    assert (await async_client.get("/v1/workers/me/job-descriptions")).json()["posts"][0]["needs_acceptance"] is False
    v3 = await published_jd(async_client, profile_id, duties=(REPORT,), needs_reacceptance=True)
    upserts = await outbox(db_session, UPSERT_EVENT)
    assert [u["link_key"] for u in upserts][-1] == f"people.job_description:{me}:{v3['id']}"
    assert any(c["link_key"].endswith(v2["id"]) and c["outcome"] == "superseded" for c in await outbox(db_session, CLOSE_EVENT))
    assert (await async_client.get("/v1/workers/me/job-descriptions")).json()["posts"][0]["needs_acceptance"] is True

    # Only the published version of a designation one holds can be accepted.
    res = await async_client.post("/v1/workers/me/job-description-acknowledgements", json={"job_description_id": v1["id"]})
    assert res.status_code == 409


@pytest.mark.asyncio
async def test_a_role_change_to_a_designation_links_the_post_and_asks_to_accept(async_client, db_session):
    await switch_on(async_client)
    profile_id = await make_profile(async_client, "Branch Manager")
    v1 = await published_jd(async_client, profile_id)
    worker_id = await make_worker(async_client, "promoted@company.com", user_id=str(uuid.uuid4()))

    res = await request(async_client, worker_id, new_job_profile_id=profile_id)
    assert res.status_code == 201, res.text
    await approve(async_client, res.json()["id"])

    [primary] = await posts_of(async_client, worker_id)
    assert primary["title"] == "Branch Manager" and primary["job_profile_id"] == profile_id
    assert primary["job_description_id"] == v1["id"]
    assert (await worker_of(async_client, worker_id))["designation"] == "Branch Manager"
    assert [u["link_key"] for u in await outbox(db_session, UPSERT_EVENT)] == [f"people.job_description:{worker_id}:{v1['id']}"]

    bad = await request(async_client, worker_id, new_job_profile_id=str(uuid.uuid4()))
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_an_opening_for_a_seat_starts_from_its_job_description_only_when_switched_on(async_client):
    profile_id = await make_profile(async_client)
    v1 = await published_jd(async_client, profile_id)
    seat = await make_position(async_client, "Sales Executive", job_profile_id=profile_id)

    off = (await async_client.post("/v1/requisitions", json={"title": "Sales Executive", "position_id": seat})).json()
    assert off["job_description"] is None and off["job_description_id"] is None

    await switch_on(async_client)
    on = (await async_client.post("/v1/requisitions", json={"title": "Sales Executive", "position_id": seat})).json()
    assert on["job_description_id"] == v1["id"]
    assert on["job_description"].startswith("Wins new customers.") and DUTY["text"] in on["job_description"]
    typed = (
        await async_client.post("/v1/requisitions", json={"title": "Sales Executive", "position_id": seat, "job_description": "Own words"})
    ).json()
    assert typed["job_description"] == "Own words"


@pytest.mark.asyncio
async def test_posts_whose_title_is_a_designation_can_be_linked_in_one_go(async_client):
    profile_id = await make_profile(async_client, "Engineer", code="ENG")
    first = await make_worker(async_client, "e1@company.com")
    await make_worker(async_client, "e2@company.com", designation="Accountant")

    preview = (await async_client.get("/v1/job-profiles/title-matches")).json()
    assert [(m["worker_id"], m["job_profile_id"]) for m in preview["data"]] == [(first, profile_id)]
    assert preview["linked"] == 0
    done = (await async_client.post("/v1/job-profiles/title-matches")).json()
    assert done["linked"] == 1
    assert (await posts_of(async_client, first))[0]["job_profile_id"] == profile_id
    assert (await async_client.get("/v1/job-profiles/title-matches")).json()["data"] == []


@pytest.mark.asyncio
async def test_import_checks_every_row_before_writing_anything(async_client):
    await make_profile(async_client, "Accountant", code="ACC")
    rows = [
        {"designation_code": "acc", "responsibility": "Reconcile the bank", "frequency": "Weekly", "weight_pct": "50%"},
        {"designation_code": "NEW_SE", "designation": "Sales Executive", "level": "L2", "responsibility": "Call leads"},
        {"designation_code": "NEW_X", "responsibility": "Something"},  # new, without a name
        {"designation_code": "ACC", "responsibility": "File GST", "frequency": "sometimes"},
    ]
    checked = (await async_client.post("/v1/job-description-imports", json={"rows": rows, "apply": True})).json()
    assert checked["applied"] is False and checked["error_rows"] == 2
    assert [r["row"] for r in checked["rows"] if r["errors"]] == [3, 4]
    assert len((await async_client.get("/v1/job-profiles")).json()) == 1  # nothing written

    rows = [rows[0], rows[1], {**rows[3], "frequency": "monthly"}]
    done = (await async_client.post("/v1/job-description-imports", json={"rows": rows, "apply": True})).json()
    assert done["applied"] is True and done["designations_created"] == 1 and done["drafts_written"] == 2
    profiles = {p["job_code"]: p for p in (await async_client.get("/v1/job-profiles")).json()}
    acc = (await async_client.get(f"/v1/job-profiles/{profiles['ACC']['id']}/job-descriptions")).json()[0]
    assert [r["text"] for r in acc["responsibilities"]] == ["Reconcile the bank", "File GST"]
    assert acc["responsibilities"][0]["weight_pct"] == 50 and acc["status"] == "draft"
    assert profiles["NEW_SE"]["job_level"] == "L2" and profiles["NEW_SE"]["job_family"] == "General"


@pytest.mark.asyncio
async def test_a_linked_post_refuses_a_typed_title_once_job_descriptions_are_switched_on(async_client, identity):
    profile_id = await make_profile(async_client, "Sales Executive", code="SE_1")
    next_profile_id = await make_profile(async_client, "Senior Sales Executive", code="SE_2")
    worker_id = await make_worker(async_client, "linked.nologin@company.com")
    await link(async_client, worker_id, profile_id)

    # While switched off, typing a title on a linked post is still allowed.
    off = await request(async_client, worker_id, new_designation="Sales Specialist")
    assert off.status_code == 201, off.text
    await async_client.post(f"/v1/role-changes/{off.json()['id']}/cancel")

    await switch_on(async_client)
    refused = await request(async_client, worker_id, new_designation="Sales Specialist")
    assert refused.status_code == 422
    assert refused.json()["errors"][0]["field"] == "new_designation"
    assert "Choose another designation" in refused.json()["errors"][0]["issue"]

    # A person with a login whose primary post is linked gets the same refusal.
    user = user_with(identity, ("member", "Member"))
    login_worker_id = await make_worker(async_client, "linked.login@company.com", user_id=user)
    await link(async_client, login_worker_id, profile_id)
    login_refused = await request(async_client, login_worker_id, new_designation="Sales Specialist")
    assert login_refused.status_code == 422
    assert login_refused.json()["errors"][0]["field"] == "new_designation"
    assert "Choose another designation" in login_refused.json()["errors"][0]["issue"]

    # Choosing another designation works, and adding an extra post still accepts a typed title.
    switched = await request(async_client, worker_id, new_job_profile_id=next_profile_id)
    assert switched.status_code == 201, switched.text
    await approve(async_client, switched.json()["id"])
    assert (await posts_of(async_client, worker_id))[0]["job_profile_id"] == next_profile_id

    added = await request(
        async_client,
        worker_id,
        change_type="add_post",
        post_type="concurrent",
        new_designation="Trainer",
        new_time_share=40,
    )
    assert added.status_code == 201, added.text


@pytest.mark.asyncio
async def test_company_templates_are_kept_listed_and_start_drafts(async_client):
    # From scratch, from a built-in starter, and from a published job description.
    own = await async_client.post("/v1/job-description-templates", json={
        "title": "Field Engineer", "job_family": "Service", "purpose": "Keeps customer equipment running.",
        "responsibilities": [{**DUTY, "id": str(uuid.uuid4())}], "requirements": [{"kind": "skill", "text": "Wiring"}],
        "working_conditions": "Travels to customer sites",
    })
    assert own.status_code == 201, own.text
    own = own.json()
    assert own["source"] == "company" and own["code"] is None
    assert "id" not in own["responsibilities"][0] or own["responsibilities"][0]["id"] is None

    copied = (await async_client.post("/v1/job-description-templates", json={"from_code": "sales_executive", "title": "Sales Exec (ours)"})).json()
    assert copied["title"] == "Sales Exec (ours)" and copied["job_family"] == "Sales" and len(copied["responsibilities"]) == 5

    profile_id = await make_profile(async_client, "Store Keeper", code="SK_T")
    jd = await published_jd(async_client, profile_id, duties=(DUTY, REPORT))
    saved = (await async_client.post("/v1/job-description-templates", json={"from_job_description_id": jd["id"]})).json()
    assert saved["title"] == "Store Keeper" and [r["text"] for r in saved["responsibilities"]] == [DUTY["text"], REPORT["text"]]

    listed = (await async_client.get("/v1/job-description-templates")).json()
    assert [t["title"] for t in listed if t["source"] == "company"] == ["Field Engineer", "Sales Exec (ours)", "Store Keeper"]
    assert sum(t["source"] == "builtin" for t in listed) == 15

    edited = await async_client.patch(f"/v1/job-description-templates/{own['id']}", json={"purpose": "Fixes things.", "requirements": []})
    assert edited.status_code == 200 and edited.json()["purpose"] == "Fixes things." and edited.json()["requirements"] == []
    assert (await async_client.patch(f"/v1/job-description-templates/{own['id']}", json={"title": "  "})).status_code == 422

    # A draft from the company template copies it, with new duty ids.
    target = await make_profile(async_client, "Field Engineer", code="FE_T")
    started = await draft(async_client, target, template_id=own["id"])
    assert started["purpose"] == "Fixes things." and started["working_conditions"] == "Travels to customer sites"
    assert started["responsibilities"][0]["text"] == DUTY["text"] and started["responsibilities"][0]["id"]
    two = await async_client.post(f"/v1/job-profiles/{target}/job-descriptions", json={"template_id": own["id"], "template_code": "BDM"})
    assert two.status_code == 409  # the designation has a draft already

    # Deleting keeps the draft; the template is gone.
    assert (await async_client.delete(f"/v1/job-description-templates/{own['id']}")).status_code == 204
    assert (await async_client.get(f"/v1/job-description-templates/{own['id']}")).status_code == 404
    assert (await async_client.get(f"/v1/job-descriptions/{started['id']}")).json()["purpose"] == "Fixes things."
    other = await make_profile(async_client, "Helper", code="HLP_T")
    gone = await async_client.post(f"/v1/job-profiles/{other}/job-descriptions", json={"template_id": own["id"]})
    assert gone.status_code == 404 and gone.json()["code"] == "JOB_DESCRIPTION_TEMPLATE_NOT_FOUND"


@pytest.mark.asyncio
async def test_only_writers_keep_templates_and_another_company_cannot_see_them(async_client):
    made = (await async_client.post("/v1/job-description-templates", json={"title": "Driver"})).json()

    # Another organization's template answers 404, and is not in its list.
    other = {"X-Organization-Id": str(uuid.uuid4())}
    assert (await async_client.get(f"/v1/job-description-templates/{made['id']}", headers=other)).status_code == 404
    listed = (await async_client.get("/v1/job-description-templates", headers=other)).json()
    assert all(t["source"] == "builtin" for t in listed)

    act_as(OTHER_USER, "people.employee.read")
    assert (await async_client.get("/v1/job-description-templates")).status_code == 403
    assert (await async_client.post("/v1/job-description-templates", json={"title": "X"})).status_code == 403
    assert (await async_client.delete(f"/v1/job-description-templates/{made['id']}")).status_code == 403
    act_as(OTHER_USER, "people.job_description.write")
    assert (await async_client.patch(f"/v1/job-description-templates/{made['id']}", json={"job_level": "L1"})).status_code == 200
    as_requester()


@pytest.mark.asyncio
async def test_skill_requirements_checked_against_management_and_exposed_for_workers(async_client, management):
    management.skills = {"PY", "SEC"}
    profile_id = await make_profile(async_client, "Security Engineer", code="SEC_ENG")
    d = await draft(async_client, profile_id)

    # Validation errors on bad combinations before calling Management.
    bad_no_code = await async_client.patch(
        f"/v1/job-descriptions/{d['id']}",
        json={"requirements": [{"kind": "skill", "text": "Python", "min_level": 3}]},
    )
    assert bad_no_code.status_code == 422

    bad_range = await async_client.patch(
        f"/v1/job-descriptions/{d['id']}",
        json={"requirements": [{"kind": "skill", "text": "Python", "skill_code": "PY", "min_level": 6}]},
    )
    assert bad_range.status_code == 422

    bad_kind = await async_client.patch(
        f"/v1/job-descriptions/{d['id']}",
        json={"requirements": [{"kind": "education", "text": "Python", "skill_code": "PY", "min_level": 3}]},
    )
    assert bad_kind.status_code == 422

    # Unknown skill code rejected 422 UNKNOWN_SKILL; Management down rejected 503.
    unknown = await async_client.patch(
        f"/v1/job-descriptions/{d['id']}",
        json={"requirements": [{"kind": "skill", "text": "Rust", "skill_code": "RUST", "min_level": 3}]},
    )
    assert unknown.status_code == 422 and unknown.json()["code"] == "UNKNOWN_SKILL"

    management.down = True
    down_res = await async_client.patch(
        f"/v1/job-descriptions/{d['id']}",
        json={"requirements": [{"kind": "skill", "text": "Python", "skill_code": "PY", "min_level": 3}]},
    )
    assert down_res.status_code == 503 and down_res.json()["code"] == "MANAGEMENT_UNAVAILABLE"
    management.down = False

    # Valid save & publish + old requirements without skill_code keep working.
    updated = await edit(
        async_client,
        d["id"],
        purpose="Builds secure backends.",
        responsibilities=[DUTY],
        requirements=[
            {"kind": "skill", "text": "Python backend", "skill_code": "PY", "min_level": 3},
            {"kind": "education", "text": "B.Tech"},
        ],
    )
    assert updated["requirements"][0]["skill_code"] == "PY" and updated["requirements"][0]["min_level"] == 3
    await publish(async_client, d["id"])

    # Company template also checks skill_code against Management.
    bad_tmpl = await async_client.post(
        "/v1/job-description-templates",
        json={"title": "SecOps", "requirements": [{"kind": "skill", "text": "Unknown", "skill_code": "NOPE", "min_level": 2}]},
    )
    assert bad_tmpl.status_code == 422 and bad_tmpl.json()["code"] == "UNKNOWN_SKILL"
    good_tmpl = await async_client.post(
        "/v1/job-description-templates",
        json={"title": "SecOps", "requirements": [{"kind": "skill", "text": "AppSec", "skill_code": "SEC", "min_level": 4}]},
    )
    assert good_tmpl.status_code == 201 and good_tmpl.json()["requirements"][0]["skill_code"] == "SEC"

    # Active holder's published JD skill requirements are listed for unit/gap screens.
    worker_id = await make_worker(async_client, email="seceng@example.com")
    await link(async_client, worker_id, profile_id)
    reqs = await async_client.get(f"/v1/job-description-skill-requirements?worker_id={worker_id}")
    assert reqs.status_code == 200
    rows = reqs.json()["data"]
    assert len(rows) == 1 and rows[0]["worker_id"] == worker_id and rows[0]["skill_code"] == "PY" and rows[0]["min_level"] == 3



@pytest.mark.asyncio
async def test_skill_requirements_need_a_filter_and_reach_no_one_for_recruiters(async_client, management):
    management.skills = {"PY"}
    profile_id = await make_profile(async_client, "Backend Engineer", code="BE_ENG")
    d = await draft(async_client, profile_id)
    await edit(
        async_client, d["id"], purpose="Builds backends.", responsibilities=[DUTY],
        requirements=[{"kind": "skill", "text": "Python", "skill_code": "PY", "min_level": 2}],
    )
    await publish(async_client, d["id"])
    worker_id = await make_worker(async_client, email="be@example.com")
    await link(async_client, worker_id, profile_id)

    assert (await async_client.get("/v1/job-description-skill-requirements")).status_code == 422

    act_as(OTHER_USER, "people.recruitment.read")
    res = await async_client.get(f"/v1/job-description-skill-requirements?worker_id={worker_id}")
    assert res.status_code == 200 and res.json()["data"] == []
    act_as(OTHER_USER, "people.employee.read")
    res = await async_client.get(f"/v1/job-description-skill-requirements?worker_id={worker_id}")
    assert [r["skill_code"] for r in res.json()["data"]] == ["PY"]
    as_requester()
