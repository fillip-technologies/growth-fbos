"""Training (TS1 & TS2): courses, sessions, enrolments, attendance, completion/certificates and needs."""

from datetime import date, datetime, timedelta, timezone
import uuid

from fastapi.routing import APIRoute, iter_route_contexts
import pytest

from dependencies import get_actor, get_documents_client
from main import app
import permissions
from services.documents_client import FileLink
from services.identity_client import ALL_PEOPLE_PERMISSIONS, Actor
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

HR_USER = uuid.UUID("0191f3a2-0015-7015-8093-000000218f0d")
MANAGER_USER = uuid.UUID("0191f3a2-00c1-70c1-80c1-0000000000c1")
EMPLOYEE_USER = uuid.UUID("0191f3a2-00c2-70c2-80c2-0000000000c2")
PEER_USER = uuid.UUID("0191f3a2-00c3-70c3-80c3-0000000000c3")
REVIEWER_USER = uuid.UUID("0191f3a2-00c4-70c4-80c4-0000000000c4")

UNIT_A = uuid.UUID("0191f3a2-00d1-70d1-80d1-0000000000d1")
UNIT_B = uuid.UUID("0191f3a2-00d2-70d2-80d2-0000000000d2")
OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2bbb")


def act_as(user_id: uuid.UUID, *codes: str, own: tuple[str, ...] = (), org_id: uuid.UUID = TEST_ORG_ID) -> None:
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=user_id,
        organization_id=org_id,
        user_type="employee",
        name="User",
        permissions=frozenset(codes),
        own_records_only=frozenset(own),
    )


def as_member(user_id: uuid.UUID, org_id: uuid.UUID = TEST_ORG_ID) -> None:
    act_as(user_id, permissions.TRAINING_READ, permissions.APPRAISAL_READ, own=(permissions.TRAINING_READ, permissions.APPRAISAL_READ), org_id=org_id)


def as_hr(user_id: uuid.UUID = HR_USER, org_id: uuid.UUID = TEST_ORG_ID) -> None:
    act_as(
        user_id,
        permissions.TRAINING_READ,
        permissions.TRAINING_MANAGE,
        permissions.EMPLOYEE_READ,
        permissions.EMPLOYEE_MANAGE,
        org_id=org_id,
    )


def as_admin(org_id: uuid.UUID = TEST_ORG_ID) -> None:
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=HR_USER,
        organization_id=org_id,
        user_type="client_admin",
        name="Admin",
        is_superuser=True,
        permissions=ALL_PEOPLE_PERMISSIONS,
    )


async def make_worker(
    client,
    email: str,
    *,
    user_id: uuid.UUID | None = None,
    manager_id: str | None = None,
    unit_id: uuid.UUID | None = UNIT_A,
    org_id: uuid.UUID = TEST_ORG_ID,
) -> str:
    res = await client.post(
        "/v1/workers",
        headers={"X-Organization-Id": str(org_id)},
        json={
            "first_name": email.split("@")[0].title(),
            "last_name": "Tester",
            "work_email": email,
            "designation": "Engineer",
            "date_of_joining": "2025-01-01",
            "user_id": str(user_id) if user_id else None,
            "manager_id": manager_id,
            "unit_id": str(unit_id) if unit_id else None,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


async def make_course(client, **overrides) -> dict:
    payload = {
        "code": f"CRS-{uuid.uuid4().hex[:6]}",
        "title": "Security Awareness",
        "category": "security",
        "delivery": "online",
        "duration_hours": 2.5,
        "validity_months": 12,
        "skill_codes": [],
        **overrides,
    }
    res = await client.post("/v1/training-courses", json=payload)
    assert res.status_code == 201, res.text
    return res.json()


async def make_session(client, course_id: str, **overrides) -> dict:
    starts = datetime.now(timezone.utc) + timedelta(days=5)
    ends = starts + timedelta(hours=3)
    payload = {
        "course_id": course_id,
        "title": "Cohort 1",
        "starts_at": starts.isoformat(),
        "ends_at": ends.isoformat(),
        "location": "Online",
        "status": "open",
        **overrides,
    }
    res = await client.post("/v1/training-sessions", json=payload)
    assert res.status_code == 201, res.text
    return res.json()


# --- Guards -------------------------------------------------------------------


async def test_every_training_route_is_guarded():
    training_routes = [
        ctx
        for ctx in iter_route_contexts(app.routes)
        if isinstance(ctx.original_route, APIRoute) and "/training-" in ctx.path
    ]
    assert len(training_routes) >= 20
    for route in training_routes:
        names = [getattr(dep.dependency, "__name__", "") for dep in route.original_route.dependencies]
        assert any(name.startswith("require_people_training_") for name in names), f"Unguarded route: {route.path}"


SOME_ID = uuid.uuid4()


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("get", "/v1/training-courses", None),
        ("post", "/v1/training-courses", {}),
        ("get", f"/v1/training-courses/{SOME_ID}", None),
        ("patch", f"/v1/training-courses/{SOME_ID}", {}),
        ("get", "/v1/training-sessions", None),
        ("post", "/v1/training-sessions", {}),
        ("get", f"/v1/training-sessions/{SOME_ID}", None),
        ("patch", f"/v1/training-sessions/{SOME_ID}", {}),
        ("post", f"/v1/training-sessions/{SOME_ID}/cancellation", {"reason": "x"}),
        ("post", f"/v1/training-sessions/{SOME_ID}/enrollments", {}),
        ("post", f"/v1/training-enrollments/{SOME_ID}/acceptance", None),
        ("post", f"/v1/training-enrollments/{SOME_ID}/cancellation", None),
        ("patch", f"/v1/training-sessions/{SOME_ID}/attendance", []),
        ("post", f"/v1/training-enrollments/{SOME_ID}/completion", {"result": "completed"}),
        ("post", f"/v1/training-enrollments/{SOME_ID}/feedback", {"rating": 5}),
        ("get", f"/v1/training-enrollments/{SOME_ID}/certificate-file", None),
        ("get", "/v1/training-enrollments", None),
        ("post", "/v1/training-needs", {"topic": "SQL"}),
        ("get", "/v1/training-needs", None),
        ("patch", f"/v1/training-needs/{SOME_ID}", {"note": "x"}),
    ],
)
async def test_routes_reject_caller_without_training_permission(async_client, method, path, body):
    act_as(EMPLOYEE_USER)
    kwargs = {"json": body} if body is not None else {}
    res = await getattr(async_client, method)(path, **kwargs)
    assert res.status_code == 403, f"{method} {path}: {res.status_code} {res.text}"


# --- TS1: Courses & Sessions --------------------------------------------------


async def test_courses_validate_skills_and_optimistic_locking(async_client, management):
    management.skills = {"SEC-1", "PY-1"}
    as_hr()

    created = await make_course(
        async_client,
        code="SEC-101",
        skill_codes=["SEC-1", "SEC-1", " PY-1 "],
    )
    assert created["skill_codes"] == ["SEC-1", "PY-1"]
    assert created["category"] == "security"
    assert created["version"] == 1

    # Duplicate code -> 409
    dup = await async_client.post(
        "/v1/training-courses",
        json={
            "code": "SEC-101",
            "title": "Duplicate",
            "category": "security",
            "delivery": "online",
            "duration_hours": 1,
        },
    )
    assert dup.status_code == 409 and dup.json()["code"] == "COURSE_CODE_EXISTS"

    # Unknown skill -> 422 UNKNOWN_SKILL
    bad_skill = await async_client.post(
        "/v1/training-courses",
        json={
            "code": "SEC-102",
            "title": "Bad skill",
            "category": "technical",
            "delivery": "online",
            "duration_hours": 1,
            "skill_codes": ["NOPE"],
        },
    )
    assert bad_skill.status_code == 422 and bad_skill.json()["code"] == "UNKNOWN_SKILL"

    # Management down -> 503, nothing saved
    management.down = True
    down_res = await async_client.post(
        "/v1/training-courses",
        json={
            "code": "SEC-103",
            "title": "Down",
            "category": "technical",
            "delivery": "online",
            "duration_hours": 1,
            "skill_codes": ["SEC-1"],
        },
    )
    assert down_res.status_code == 503
    management.down = False
    listed = (await async_client.get("/v1/training-courses")).json()["data"]
    assert [c["code"] for c in listed] == ["SEC-101"]

    # Edit and retire with version check
    updated = await async_client.patch(
        f"/v1/training-courses/{created['id']}",
        json={"version": 1, "title": "Security Awareness v2", "status": "retired"},
    )
    assert updated.status_code == 200
    assert updated.json()["version"] == 2 and updated.json()["status"] == "retired"

    stale = await async_client.patch(
        f"/v1/training-courses/{created['id']}",
        json={"version": 1, "title": "Stale"},
    )
    assert stale.status_code == 409 and stale.json()["code"] == "VERSION_CONFLICT"

    # Member does not see retired courses
    as_member(EMPLOYEE_USER)
    assert (await async_client.get("/v1/training-courses")).json()["data"] == []
    assert (await async_client.get("/v1/training-courses", params={"status": "retired"})).json()["data"] == []
    assert (await async_client.get(f"/v1/training-courses/{created['id']}")).status_code == 404


async def test_course_and_session_tenancy_returns_404(async_client):
    as_hr(org_id=TEST_ORG_ID)
    course = await make_course(async_client, code="TEN-1")
    sess = await make_session(async_client, course["id"])

    as_hr(org_id=OTHER_ORG_ID)
    assert (await async_client.get(f"/v1/training-courses/{course['id']}")).status_code == 404
    assert (await async_client.get(f"/v1/training-sessions/{sess['id']}")).status_code == 404
    assert (await async_client.get("/v1/training-courses")).json()["data"] == []
    assert (await async_client.get("/v1/training-sessions")).json()["data"] == []


async def test_sessions_validate_dates_retired_course_and_visibility(async_client):
    as_admin()
    await make_worker(async_client, "emp@co.com", user_id=EMPLOYEE_USER, unit_id=UNIT_A)
    as_hr()
    active = await make_course(async_client, code="ACT-1")
    retired = await make_course(async_client, code="RET-1")
    await async_client.patch(f"/v1/training-courses/{retired['id']}", json={"version": 1, "status": "retired"})

    # Retired course refused
    bad_course = await async_client.post(
        "/v1/training-sessions",
        json={
            "course_id": retired["id"],
            "starts_at": "2027-01-10T09:00:00Z",
            "ends_at": "2027-01-10T11:00:00Z",
            "status": "open",
        },
    )
    assert bad_course.status_code == 409 and bad_course.json()["code"] == "COURSE_RETIRED"

    # Bad dates refused
    bad_dates = await async_client.post(
        "/v1/training-sessions",
        json={
            "course_id": active["id"],
            "starts_at": "2027-01-10T11:00:00Z",
            "ends_at": "2027-01-10T09:00:00Z",
        },
    )
    assert bad_dates.status_code == 422

    open_all = await make_session(async_client, active["id"], title="Open All", status="open", unit_ids=[])
    open_a = await make_session(async_client, active["id"], title="Open Unit A", status="open", unit_ids=[str(UNIT_A)])
    open_b = await make_session(async_client, active["id"], title="Open Unit B", status="open", unit_ids=[str(UNIT_B)])
    planned = await make_session(async_client, active["id"], title="Planned", status="planned", unit_ids=[])

    # HR sees all 4
    assert len((await async_client.get("/v1/training-sessions")).json()["data"]) == 4

    # Member in UNIT_A sees only open_all and open_a
    as_member(EMPLOYEE_USER)
    visible = (await async_client.get("/v1/training-sessions")).json()["data"]
    assert {s["id"] for s in visible} == {open_all["id"], open_a["id"]}
    assert (await async_client.get(f"/v1/training-sessions/{open_b['id']}")).status_code == 404
    assert (await async_client.get(f"/v1/training-sessions/{planned['id']}")).status_code == 404

    # Member cannot mutate sessions
    assert (await async_client.post(f"/v1/training-sessions/{open_all['id']}/cancellation", json={"reason": "No"})).status_code == 403


# --- TS2: Enrolments, Attendance, Completion, Certificates & Needs ------------


async def test_enrollments_nomination_acceptance_capacity_and_cancellation(async_client):
    as_admin()
    mgr_id = await make_worker(async_client, "mgr@co.com", user_id=MANAGER_USER, unit_id=UNIT_A)
    emp_id = await make_worker(async_client, "emp@co.com", user_id=EMPLOYEE_USER, manager_id=mgr_id, unit_id=UNIT_A)
    peer_id = await make_worker(async_client, "peer@co.com", user_id=PEER_USER, unit_id=UNIT_B)

    as_hr()
    course = await make_course(async_client, code="CAP-1")
    sess = await make_session(async_client, course["id"], capacity=1, unit_ids=[str(UNIT_A)])

    # Non-manager cannot nominate someone else
    as_member(PEER_USER)
    denied = await async_client.post(f"/v1/training-sessions/{sess['id']}/enrollments", json={"worker_id": emp_id})
    assert denied.status_code == 403

    # Unit not allowed -> 422
    wrong_unit = await async_client.post(f"/v1/training-sessions/{sess['id']}/enrollments")
    assert wrong_unit.status_code == 422 and wrong_unit.json()["code"] == "UNIT_NOT_ALLOWED"

    # Manager nominates direct report -> status=nominated
    as_member(MANAGER_USER)
    nom = await async_client.post(f"/v1/training-sessions/{sess['id']}/enrollments", json={"worker_id": emp_id})
    assert nom.status_code == 201, nom.text
    enr_id = nom.json()["id"]
    assert nom.json()["status"] == "nominated" and nom.json()["source"] == "manager"

    # Duplicate enrolment -> 409 ALREADY_ENROLLED
    dup = await async_client.post(f"/v1/training-sessions/{sess['id']}/enrollments", json={"worker_id": emp_id})
    assert dup.status_code == 409 and dup.json()["code"] == "ALREADY_ENROLLED"

    # Full session -> 409 SESSION_FULL
    full = await async_client.post(f"/v1/training-sessions/{sess['id']}/enrollments")
    assert full.status_code == 409 and full.json()["code"] == "SESSION_FULL"

    # Manager cannot accept on employee's behalf; employee accepts -> enrolled
    assert (await async_client.post(f"/v1/training-enrollments/{enr_id}/acceptance")).status_code == 403
    as_member(EMPLOYEE_USER)
    acc = await async_client.post(f"/v1/training-enrollments/{enr_id}/acceptance")
    assert acc.status_code == 200 and acc.json()["status"] == "enrolled"

    # Visibility: peer sees nothing; manager sees direct report; employee sees own
    as_member(PEER_USER)
    assert (await async_client.get("/v1/training-enrollments")).json()["data"] == []
    as_member(MANAGER_USER)
    assert [e["id"] for e in (await async_client.get("/v1/training-enrollments")).json()["data"]] == [enr_id]
    as_member(EMPLOYEE_USER)
    assert [e["id"] for e in (await async_client.get("/v1/training-enrollments")).json()["data"]] == [enr_id]

    # Cancel before start works; after start only manage
    cancelled = await async_client.post(f"/v1/training-enrollments/{enr_id}/cancellation")
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"

    # Re-enrol self in a started session (already started -> member cannot cancel, HR can)
    as_hr()
    past_sess = await make_session(
        async_client,
        course["id"],
        starts_at=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        ends_at=(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
    )
    as_member(EMPLOYEE_USER)
    self_enr = await async_client.post(f"/v1/training-sessions/{past_sess['id']}/enrollments")
    assert self_enr.status_code == 201 and self_enr.json()["status"] == "enrolled"
    too_late = await async_client.post(f"/v1/training-enrollments/{self_enr.json()['id']}/cancellation")
    assert too_late.status_code == 409 and too_late.json()["code"] == "SESSION_ALREADY_STARTED"

    as_hr()
    hr_cancel = await async_client.post(f"/v1/training-enrollments/{self_enr.json()['id']}/cancellation")
    assert hr_cancel.status_code == 200 and hr_cancel.json()["status"] == "cancelled"

    # Cross-org worker -> 404
    assert (await async_client.post(f"/v1/training-sessions/{sess['id']}/enrollments", json={"worker_id": str(uuid.uuid4())})).status_code == 404
    assert peer_id


async def test_attendance_is_atomic_and_completion_issues_certificate_and_closes_needs(async_client):
    as_admin()
    emp_id = await make_worker(async_client, "emp@co.com", user_id=EMPLOYEE_USER)
    peer_id = await make_worker(async_client, "peer@co.com", user_id=PEER_USER)

    as_hr()
    course = await make_course(async_client, code="CERT-1", validity_months=1)
    no_exp_course = await make_course(async_client, code="NOEXP-1", validity_months=None)
    started = datetime.now(timezone.utc) - timedelta(hours=1)
    window = {"starts_at": started.isoformat(), "ends_at": (started + timedelta(hours=3)).isoformat()}
    sess = await make_session(async_client, course["id"], **window)
    sess2 = await make_session(async_client, no_exp_course["id"], **window)

    # Raise two needs for course (one linked to enrolment, one separate open)
    need1 = (await async_client.post("/v1/training-needs", json={"worker_id": emp_id, "course_id": course["id"], "priority": "high"})).json()
    need2 = (await async_client.post("/v1/training-needs", json={"worker_id": emp_id, "course_id": course["id"], "priority": "low"})).json()

    as_member(EMPLOYEE_USER)
    enr1 = (await async_client.post(f"/v1/training-sessions/{sess['id']}/enrollments", json={"need_id": need1["id"]})).json()
    as_member(PEER_USER)
    enr2 = (await async_client.post(f"/v1/training-sessions/{sess['id']}/enrollments")).json()
    enr3 = (await async_client.post(f"/v1/training-sessions/{sess2['id']}/enrollments")).json()

    # need1 became planned when enrolled
    as_hr()
    needs = {n["id"]: n for n in (await async_client.get("/v1/training-needs", params={"worker_id": emp_id})).json()["data"]}
    assert needs[need1["id"]]["status"] == "planned"
    assert needs[need2["id"]]["status"] == "open"

    # Attendance all-or-nothing: second item does not exist -> neither saved
    bad_batch = await async_client.patch(
        f"/v1/training-sessions/{sess['id']}/attendance",
        json=[
            {"enrollment_id": enr1["id"], "status": "attended"},
            {"enrollment_id": str(uuid.uuid4()), "status": "no_show"},
        ],
    )
    assert bad_batch.status_code == 404
    unchanged = (await async_client.get("/v1/training-enrollments", params={"session_id": sess["id"]})).json()["data"]
    assert all(row["status"] == "enrolled" for row in unchanged)

    # Completion refused before attendance
    early = await async_client.post(f"/v1/training-enrollments/{enr1['id']}/completion", json={"result": "completed"})
    assert early.status_code == 409

    # Valid attendance batch
    good_batch = await async_client.patch(
        f"/v1/training-sessions/{sess['id']}/attendance",
        json=[
            {"enrollment_id": enr1["id"], "status": "attended"},
            {"enrollment_id": enr2["id"], "status": "no_show"},
        ],
    )
    assert good_batch.status_code == 200
    assert [r["status"] for r in good_batch.json()["data"]] == ["attended", "no_show"]

    # no_show cannot be completed
    assert (await async_client.post(f"/v1/training-enrollments/{enr2['id']}/completion", json={"result": "completed"})).status_code == 409

    # Complete enr1 on Jan 31 with validity_months=1 -> expires Feb 28 (month-end clamping) + cert file
    doc_id = uuid.uuid4()
    done = await async_client.post(
        f"/v1/training-enrollments/{enr1['id']}/completion",
        json={
            "result": "completed",
            "score": 92.5,
            "certificate_number": "CERT-2026-001",
            "certificate_issued_on": "2026-01-31",
            "certificate_document_id": str(doc_id),
        },
    )
    assert done.status_code == 200, done.text
    body = done.json()
    assert body["status"] == "completed" and body["score"] == 92.5
    assert body["certificate_issued_on"] == "2026-01-31"
    assert body["certificate_expires_on"] == "2026-02-28"
    assert body["certificate_document_id"] == str(doc_id)

    # Both open/planned needs for the same course closed
    needs_after = {n["id"]: n for n in (await async_client.get("/v1/training-needs", params={"worker_id": emp_id})).json()["data"]}
    assert needs_after[need1["id"]]["status"] == "done"
    assert needs_after[need1["id"]]["closed_by_enrollment_id"] == enr1["id"]
    assert needs_after[need2["id"]]["status"] == "done"
    assert needs_after[need2["id"]]["closed_by_enrollment_id"] == enr1["id"]

    # Course with no validity_months -> certificate_expires_on is None
    await async_client.patch(
        f"/v1/training-sessions/{sess2['id']}/attendance",
        json=[{"enrollment_id": enr3["id"], "status": "attended"}],
    )
    done_no_exp = await async_client.post(
        f"/v1/training-enrollments/{enr3['id']}/completion",
        json={"result": "completed", "certificate_issued_on": "2026-05-01"},
    )
    assert done_no_exp.status_code == 200
    assert done_no_exp.json()["certificate_expires_on"] is None

    # Certificate file download link via DocumentsClient
    class FakeDocs:
        async def employee_file_link(self, organization_id, worker_id, document_id, for_user_id):
            assert worker_id == uuid.UUID(emp_id) and document_id == doc_id
            return FileLink(url="https://docs.example/cert.pdf", expires_at="2026-12-17T12:00:00Z", file_name="cert.pdf")

    app.dependency_overrides[get_documents_client] = lambda: FakeDocs()
    as_member(EMPLOYEE_USER)
    link_res = await async_client.get(f"/v1/training-enrollments/{enr1['id']}/certificate-file")
    assert link_res.status_code == 200 and link_res.json()["file_name"] == "cert.pdf"

    # Peer cannot see employee's certificate file
    as_member(PEER_USER)
    assert (await async_client.get(f"/v1/training-enrollments/{enr1['id']}/certificate-file")).status_code == 404

    # Employee submits feedback once
    as_member(EMPLOYEE_USER)
    fb = await async_client.post(f"/v1/training-enrollments/{enr1['id']}/feedback", json={"rating": 5, "comment": "Very clear"})
    assert fb.status_code == 200 and fb.json()["feedback_rating"] == 5
    fb2 = await async_client.post(f"/v1/training-enrollments/{enr1['id']}/feedback", json={"rating": 4})
    assert fb2.status_code == 409 and fb2.json()["code"] == "FEEDBACK_ALREADY_GIVEN"
    assert peer_id


async def test_training_manage_may_attach_certificate_file_to_employee_subject(async_client):
    as_admin()
    worker_id = await make_worker(async_client, "cert.attach@co.com")
    act_as(HR_USER, permissions.TRAINING_MANAGE)
    res = await async_client.get(f"/v1/internal/subject-access/people.employee/{worker_id}", params={"action": "attach"})
    assert res.status_code == 200


async def test_session_cancellation_cancels_open_enrollments_and_reopens_planned_needs(async_client):
    as_admin()
    emp_id = await make_worker(async_client, "reopen@co.com", user_id=EMPLOYEE_USER)
    as_hr()
    course = await make_course(async_client, code="CAN-1")
    sess = await make_session(async_client, course["id"])
    need = (await async_client.post("/v1/training-needs", json={"worker_id": emp_id, "course_id": course["id"]})).json()

    as_member(EMPLOYEE_USER)
    enr = (await async_client.post(f"/v1/training-sessions/{sess['id']}/enrollments", json={"need_id": need["id"]})).json()
    assert enr["status"] == "enrolled"

    as_hr()
    cancelled = await async_client.post(
        f"/v1/training-sessions/{sess['id']}/cancellation",
        json={"reason": "Trainer unavailable"},
    )
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["cancellation_reason"] == "Trainer unavailable"

    enr_after = (await async_client.get("/v1/training-enrollments", params={"session_id": sess["id"]})).json()["data"][0]
    assert enr_after["status"] == "cancelled"
    need_after = (await async_client.get("/v1/training-needs", params={"worker_id": emp_id})).json()["data"][0]
    assert need_after["status"] == "open"


async def test_training_needs_permissions_and_appraisal_stages(async_client, identity):
    as_admin()
    identity.heads[UNIT_A] = REVIEWER_USER
    mgr_id = await make_worker(async_client, "mgr@co.com", user_id=MANAGER_USER, unit_id=UNIT_A)
    emp_id = await make_worker(async_client, "emp@co.com", user_id=EMPLOYEE_USER, manager_id=mgr_id, unit_id=UNIT_A)
    peer_id = await make_worker(async_client, "peer@co.com", user_id=PEER_USER, unit_id=UNIT_A)

    # Create and open an appraisal cycle (employee starts at `self`)
    cycle = (await async_client.post("/v1/appraisal-cycles", json={
        "name": "FY26", "period_start": "2026-04-01", "period_end": "2027-03-31", "unit_ids": [str(UNIT_A)],
    })).json()
    await async_client.post(f"/v1/appraisal-cycles/{cycle['id']}/open")
    appraisals = (await async_client.get("/v1/appraisals", params={"worker_id": emp_id})).json()["data"]
    appraisal_id = appraisals[0]["id"]

    # Appraisal is at `self` -> adding need fails with 409
    as_member(MANAGER_USER)
    wrong_stage = await async_client.post(
        "/v1/training-needs",
        json={"worker_id": emp_id, "topic": "Negotiation", "appraisal_id": appraisal_id},
    )
    assert wrong_stage.status_code == 409

    # Move appraisal to `manager`
    as_member(EMPLOYEE_USER)
    assert (await async_client.post(f"/v1/appraisals/{appraisal_id}/submit", json={})).status_code == 200

    # Wrong worker -> 422; employee/peer -> 403; manager succeeds
    assert (await async_client.post(
        "/v1/training-needs",
        json={"worker_id": emp_id, "topic": "Negotiation", "appraisal_id": appraisal_id},
    )).status_code == 403
    as_member(MANAGER_USER)
    mismatch = await async_client.post(
        "/v1/training-needs",
        json={"worker_id": peer_id, "topic": "Negotiation", "appraisal_id": appraisal_id},
    )
    assert mismatch.status_code == 422

    mgr_need = await async_client.post(
        "/v1/training-needs",
        json={"worker_id": emp_id, "topic": "Negotiation", "priority": "high", "appraisal_id": appraisal_id},
    )
    assert mgr_need.status_code == 201 and mgr_need.json()["source"] == "appraisal"

    # Anyone who can read the appraisal (employee, manager, reviewer) sees its needs; peer gets 404
    as_member(EMPLOYEE_USER)
    assert len((await async_client.get("/v1/training-needs", params={"appraisal_id": appraisal_id})).json()["data"]) == 1
    as_member(REVIEWER_USER)
    assert len((await async_client.get("/v1/training-needs", params={"appraisal_id": appraisal_id})).json()["data"]) == 1
    as_member(PEER_USER)
    assert (await async_client.get("/v1/training-needs", params={"appraisal_id": appraisal_id})).status_code == 404

    # Move appraisal to `review` -> 409; then to `hr` -> HR adds need
    as_member(MANAGER_USER)
    assert (await async_client.post(f"/v1/appraisals/{appraisal_id}/submit", json={})).status_code == 200
    assert (await async_client.post(
        "/v1/training-needs",
        json={"worker_id": emp_id, "topic": "Coaching", "appraisal_id": appraisal_id},
    )).status_code == 409

    as_member(REVIEWER_USER)
    assert (await async_client.post(f"/v1/appraisals/{appraisal_id}/submit", json={})).status_code == 200

    # At `hr`, manager cannot add, HR can
    as_member(MANAGER_USER)
    assert (await async_client.post(
        "/v1/training-needs",
        json={"worker_id": emp_id, "topic": "Coaching", "appraisal_id": appraisal_id},
    )).status_code == 403

    as_hr()
    hr_need = await async_client.post(
        "/v1/training-needs",
        json={"worker_id": emp_id, "topic": "Executive Presence", "appraisal_id": appraisal_id},
    )
    assert hr_need.status_code == 201 and hr_need.json()["source"] == "appraisal"

    # Self-raised need & drop validation
    as_member(EMPLOYEE_USER)
    self_need = await async_client.post("/v1/training-needs", json={"topic": "Public Speaking"})
    assert self_need.status_code == 201 and self_need.json()["source"] == "self"

    # Non-manager cannot raise a need for someone else
    assert (await async_client.post("/v1/training-needs", json={"worker_id": peer_id, "topic": "Python"})).status_code == 403

    # Dropping requires closed_note
    no_note = await async_client.patch(f"/v1/training-needs/{self_need.json()['id']}", json={"status": "dropped"})
    assert no_note.status_code == 422
    dropped = await async_client.patch(
        f"/v1/training-needs/{self_need.json()['id']}",
        json={"status": "dropped", "closed_note": "Already covered elsewhere"},
    )
    assert dropped.status_code == 200 and dropped.json()["status"] == "dropped"
    assert (await async_client.patch(f"/v1/training-needs/{self_need.json()['id']}", json={"priority": "low"})).status_code == 409


# --- Review fixes (2026-12-17) ---------------------------------------------------


async def _attended(client, emp_user, emp_id, *, course_id=None, need_id=None, starts_in_hours=-1):
    """HR opens a session (started an hour ago by default); the employee enrols; returns (session, enrolment)."""
    as_hr()
    course_id = course_id or (await make_course(client))["id"]
    start = datetime.now(timezone.utc) + timedelta(hours=starts_in_hours)
    sess = await make_session(client, course_id, starts_at=start.isoformat(), ends_at=(start + timedelta(hours=2)).isoformat())
    as_member(emp_user)
    body = {"need_id": need_id} if need_id else {}
    enr = (await client.post(f"/v1/training-sessions/{sess['id']}/enrollments", json=body)).json()
    return sess, enr


async def test_attendance_waits_for_the_session_to_start(async_client):
    as_admin()
    await make_worker(async_client, "early@co.com", user_id=EMPLOYEE_USER)
    sess, enr = await _attended(async_client, EMPLOYEE_USER, None, starts_in_hours=24)
    as_hr()
    res = await async_client.patch(
        f"/v1/training-sessions/{sess['id']}/attendance", json=[{"enrollment_id": enr["id"], "status": "attended"}]
    )
    assert res.status_code == 409 and res.json()["code"] == "SESSION_NOT_STARTED"


async def test_topic_need_closes_on_completion_and_reopens_on_no_show_or_failure(async_client):
    as_admin()
    emp_id = await make_worker(async_client, "topic@co.com", user_id=EMPLOYEE_USER)
    as_hr()
    need = (await async_client.post("/v1/training-needs", json={"worker_id": emp_id, "topic": "Negotiation"})).json()

    async def need_status():
        as_hr()
        rows = (await async_client.get("/v1/training-needs", params={"worker_id": emp_id})).json()["data"]
        return {r["id"]: r for r in rows}[need["id"]]["status"]

    # No-show: the need is open again.
    sess, enr = await _attended(async_client, EMPLOYEE_USER, emp_id, need_id=need["id"])
    assert await need_status() == "planned"
    as_hr()
    await async_client.patch(f"/v1/training-sessions/{sess['id']}/attendance", json=[{"enrollment_id": enr["id"], "status": "no_show"}])
    assert await need_status() == "open"

    # Failed: open again.
    sess, enr = await _attended(async_client, EMPLOYEE_USER, emp_id, need_id=need["id"])
    as_hr()
    await async_client.patch(f"/v1/training-sessions/{sess['id']}/attendance", json=[{"enrollment_id": enr["id"], "status": "attended"}])
    assert (await async_client.post(f"/v1/training-enrollments/{enr['id']}/completion", json={"result": "failed"})).status_code == 200
    assert await need_status() == "open"

    # Completed: the topic-only need it was planned for is done.
    sess, enr = await _attended(async_client, EMPLOYEE_USER, emp_id, need_id=need["id"])
    as_hr()
    await async_client.patch(f"/v1/training-sessions/{sess['id']}/attendance", json=[{"enrollment_id": enr["id"], "status": "attended"}])
    assert (await async_client.post(f"/v1/training-enrollments/{enr['id']}/completion", json={"result": "completed"})).status_code == 200
    assert await need_status() == "done"


async def test_completion_and_attendance_stay_inside_the_hr_scope_and_never_self(async_client):
    as_admin()
    await make_worker(async_client, "scoped@co.com", user_id=EMPLOYEE_USER, unit_id=UNIT_B)
    await make_worker(async_client, "hr.self@co.com", user_id=HR_USER, unit_id=UNIT_A)
    sess, enr = await _attended(async_client, EMPLOYEE_USER, None)

    # Training staff of unit A only cannot mark or complete someone in unit B.
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=PEER_USER, organization_id=TEST_ORG_ID, user_type="employee", name="Unit HR",
        permissions=frozenset({permissions.TRAINING_READ, permissions.TRAINING_MANAGE}),
        unit_scopes={permissions.TRAINING_MANAGE: frozenset({UNIT_A}), permissions.TRAINING_READ: frozenset({UNIT_A})},
    )
    res = await async_client.patch(f"/v1/training-sessions/{sess['id']}/attendance", json=[{"enrollment_id": enr["id"], "status": "attended"}])
    assert res.status_code == 404
    as_hr()
    await async_client.patch(f"/v1/training-sessions/{sess['id']}/attendance", json=[{"enrollment_id": enr["id"], "status": "attended"}])

    # HR cannot record their own result.
    own_sess, own_enr = await _attended(async_client, HR_USER, None)
    as_hr()
    res = await async_client.patch(f"/v1/training-sessions/{own_sess['id']}/attendance", json=[{"enrollment_id": own_enr["id"], "status": "attended"}])
    assert res.status_code == 403


async def test_certificate_file_may_not_be_an_employee_document_and_is_read_only_by_file_readers(async_client, db_session):
    from models.worker import WorkerDocument

    as_admin()
    mgr_id = await make_worker(async_client, "mgr.cert@co.com", user_id=MANAGER_USER)
    emp_id = await make_worker(async_client, "emp.cert@co.com", user_id=EMPLOYEE_USER, manager_id=mgr_id)
    id_scan = uuid.uuid4()
    db_session.add(WorkerDocument(organization_id=TEST_ORG_ID, worker_id=uuid.UUID(emp_id), document_type="pan", document_id=id_scan))
    await db_session.commit()

    sess, enr = await _attended(async_client, EMPLOYEE_USER, emp_id)
    as_hr()
    await async_client.patch(f"/v1/training-sessions/{sess['id']}/attendance", json=[{"enrollment_id": enr["id"], "status": "attended"}])
    res = await async_client.post(
        f"/v1/training-enrollments/{enr['id']}/completion", json={"result": "completed", "certificate_document_id": str(id_scan)}
    )
    assert res.status_code == 422
    cert = uuid.uuid4()
    res = await async_client.post(
        f"/v1/training-enrollments/{enr['id']}/completion", json={"result": "completed", "certificate_document_id": str(cert)}
    )
    assert res.status_code == 200, res.text

    class FakeDocs:
        async def employee_file_link(self, organization_id, worker_id, document_id, for_user_id):
            return FileLink(url="https://docs.example/c.pdf", expires_at="2026-12-17T12:00:00Z", file_name="c.pdf")

    app.dependency_overrides[get_documents_client] = lambda: FakeDocs()
    # The manager sees the enrolment but not the file without reading the employee file.
    as_member(MANAGER_USER)
    assert (await async_client.get(f"/v1/training-enrollments/{enr['id']}/certificate-file")).status_code == 403
    as_member(EMPLOYEE_USER)
    assert (await async_client.get(f"/v1/training-enrollments/{enr['id']}/certificate-file")).status_code == 200


async def test_course_link_must_be_a_web_address(async_client):
    as_hr()
    res = await async_client.post(
        "/v1/training-courses",
        json={"code": "LNK", "title": "Link", "category": "other", "delivery": "online", "duration_hours": 1, "link_url": "javascript:alert(1)"},
    )
    assert res.status_code == 422
    ok = await make_course(async_client, code="LNK2", link_url="https://learn.example/course")
    assert ok["link_url"] == "https://learn.example/course"
