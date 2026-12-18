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


def _is_training_route(path: str) -> bool:
    return "/training-" in path or "/training/" in path or path.endswith("/training")


async def test_every_training_route_is_guarded():
    training_routes = [
        ctx
        for ctx in iter_route_contexts(app.routes)
        if isinstance(ctx.original_route, APIRoute) and _is_training_route(ctx.path)
    ]
    assert len(training_routes) >= 24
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
        ("get", f"/v1/workers/{SOME_ID}/training", None),
        ("get", "/v1/training/summary?from=2026-01-01&to=2026-12-31", None),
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


async def test_course_code_is_assigned_when_left_out(async_client):
    as_hr()
    # Someone already typed the code the series would hand out first: it is skipped.
    await make_course(async_client, code="TRN-0001")

    first = await make_course(async_client, code=None)
    blank = await make_course(async_client, code="   ")
    payload = {"title": "No code key", "category": "other", "delivery": "online", "duration_hours": 1}
    missing = await async_client.post("/v1/training-courses", json=payload)

    assert missing.status_code == 201, missing.text
    assert [first["code"], blank["code"], missing.json()["code"]] == ["TRN-0002", "TRN-0003", "TRN-0004"]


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


# --- TS3: Worker training record & summary ------------------------------------


async def test_worker_training_record_visibility_hours_and_60_day_edges(async_client):
    as_admin()
    mgr_id = await make_worker(async_client, "mgr.rec@co.com", user_id=MANAGER_USER, unit_id=UNIT_A)
    emp_id = await make_worker(async_client, "emp.rec@co.com", user_id=EMPLOYEE_USER, manager_id=mgr_id, unit_id=UNIT_A)
    await make_worker(async_client, "peer.rec@co.com", user_id=PEER_USER, unit_id=UNIT_A)

    as_hr()
    today = datetime.now(timezone.utc).date()
    c_old = await make_course(async_client, code="OLD-1", duration_hours=4.0, validity_months=None)
    c_exp = await make_course(async_client, code="EXP-1", duration_hours=2.5, validity_months=12)
    c_edge60 = await make_course(async_client, code="EDGE60-1", duration_hours=1.5, validity_months=12)
    c_edge61 = await make_course(async_client, code="EDGE61-1", duration_hours=3.0, validity_months=12)

    s_old = await make_session(
        async_client,
        c_old["id"],
        starts_at=datetime(today.year - 1, 5, 1, 9, 0, tzinfo=timezone.utc).isoformat(),
        ends_at=datetime(today.year - 1, 5, 1, 13, 0, tzinfo=timezone.utc).isoformat(),
    )
    started = datetime.now(timezone.utc) - timedelta(hours=1)
    window = {"starts_at": started.isoformat(), "ends_at": (started + timedelta(hours=3)).isoformat()}
    s_exp = await make_session(async_client, c_exp["id"], **window)
    s_60 = await make_session(async_client, c_edge60["id"], **window)
    s_61 = await make_session(async_client, c_edge61["id"], **window)

    async def complete_for(sess_id: str, *, completed_at: datetime, expires_on: date | None):
        enr = (await async_client.post(f"/v1/training-sessions/{sess_id}/enrollments", json={"worker_id": emp_id})).json()
        att = await async_client.patch(
            f"/v1/training-sessions/{sess_id}/attendance",
            json=[{"enrollment_id": enr["id"], "status": "attended"}],
        )
        assert att.status_code == 200, att.text
        body = {"result": "completed", "completed_at": completed_at.isoformat()}
        if expires_on is not None:
            body["certificate_issued_on"] = (expires_on - timedelta(days=10)).isoformat()
            body["certificate_expires_on"] = expires_on.isoformat()
        res = await async_client.post(f"/v1/training-enrollments/{enr['id']}/completion", json=body)
        assert res.status_code == 200, res.text

    now = datetime.now(timezone.utc)
    await complete_for(s_old["id"], completed_at=datetime(today.year - 1, 5, 1, 13, 0, tzinfo=timezone.utc), expires_on=None)
    await complete_for(s_exp["id"], completed_at=now, expires_on=today - timedelta(days=1))
    await complete_for(s_60["id"], completed_at=now, expires_on=today + timedelta(days=60))
    await complete_for(s_61["id"], completed_at=now, expires_on=today + timedelta(days=61))

    # Open need appears; dropped need does not
    await async_client.post("/v1/training-needs", json={"worker_id": emp_id, "topic": "Open Topic", "priority": "high"})
    drop_need = (await async_client.post("/v1/training-needs", json={"worker_id": emp_id, "topic": "Dropped"})).json()
    await async_client.patch(f"/v1/training-needs/{drop_need['id']}", json={"status": "dropped", "closed_note": "No longer needed"})

    # Visibility: own, manager, HR allowed; peer gets 404; another company's worker gets 404
    as_member(PEER_USER)
    assert (await async_client.get(f"/v1/workers/{emp_id}/training")).status_code == 404
    as_hr(org_id=OTHER_ORG_ID)
    assert (await async_client.get(f"/v1/workers/{emp_id}/training")).status_code == 404

    for switch in (lambda: as_member(EMPLOYEE_USER), lambda: as_member(MANAGER_USER), as_hr):
        switch()
        rec_res = await async_client.get(f"/v1/workers/{emp_id}/training")
        assert rec_res.status_code == 200, rec_res.text
        rec = rec_res.json()
        assert rec["hours_completed_this_year"] == 7.0  # 2.5 + 1.5 + 3.0
        assert rec["hours_completed_all_time"] == 11.0  # + 4.0 from last year
        assert [n["topic"] for n in rec["open_needs"]] == ["Open Topic"]

        by_code = {e["course_code"]: e for e in rec["enrollments"]}
        assert by_code["EXP-1"]["certificate_expired"] is True
        assert by_code["EXP-1"]["certificate_expires_soon"] is False
        assert by_code["EDGE60-1"]["certificate_expired"] is False
        assert by_code["EDGE60-1"]["certificate_expires_soon"] is True
        assert by_code["EDGE61-1"]["certificate_expired"] is False
        assert by_code["EDGE61-1"]["certificate_expires_soon"] is False


async def test_training_summary_metrics_sub_units_date_limit_and_expiring_certs(async_client, identity):
    dept_id = identity.add_unit("ENG", "Engineering")
    team_id = identity.add_unit("CORE", "Core", parent_id=dept_id)
    other_id = identity.add_unit("SLS", "Sales")

    as_admin()
    w_dept = await make_worker(async_client, "dept.emp@co.com", unit_id=dept_id)
    w_team = await make_worker(async_client, "team.emp@co.com", unit_id=team_id)
    w_other = await make_worker(async_client, "sales.emp@co.com", unit_id=other_id)

    as_hr()
    sec = await make_course(async_client, code="SUM-SEC", category="security", duration_hours=3.0)
    tech = await make_course(async_client, code="SUM-TECH", category="technical", duration_hours=5.0)

    today = datetime.now(timezone.utc).date()
    s_sec = await make_session(
        async_client,
        sec["id"],
        starts_at=datetime.combine(today - timedelta(days=5), datetime.min.time(), tzinfo=timezone.utc).isoformat(),
        ends_at=datetime.combine(today - timedelta(days=5), datetime.max.time(), tzinfo=timezone.utc).isoformat(),
    )
    s_tech = await make_session(
        async_client,
        tech["id"],
        starts_at=datetime.combine(today - timedelta(days=3), datetime.min.time(), tzinfo=timezone.utc).isoformat(),
        ends_at=datetime.combine(today - timedelta(days=3), datetime.max.time(), tzinfo=timezone.utc).isoformat(),
    )

    # w_dept completes BOTH sec and tech (still counts as 1 person trained in dept, 8.0 hours)
    # w_team completes sec (expires in 10 days) and fails tech
    # w_other is no_show in sec
    e1 = (await async_client.post(f"/v1/training-sessions/{s_sec['id']}/enrollments", json={"worker_id": w_dept})).json()
    e2 = (await async_client.post(f"/v1/training-sessions/{s_sec['id']}/enrollments", json={"worker_id": w_team})).json()
    e3 = (await async_client.post(f"/v1/training-sessions/{s_sec['id']}/enrollments", json={"worker_id": w_other})).json()
    await async_client.patch(
        f"/v1/training-sessions/{s_sec['id']}/attendance",
        json=[
            {"enrollment_id": e1["id"], "status": "attended"},
            {"enrollment_id": e2["id"], "status": "attended"},
            {"enrollment_id": e3["id"], "status": "no_show"},
        ],
    )
    await async_client.post(
        f"/v1/training-enrollments/{e1['id']}/completion",
        json={
            "result": "completed",
            "certificate_issued_on": (today - timedelta(days=30)).isoformat(),
            "certificate_expires_on": (today + timedelta(days=90)).isoformat(),  # > 60 days: excluded from expiring list
        },
    )
    await async_client.post(
        f"/v1/training-enrollments/{e2['id']}/completion",
        json={
            "result": "completed",
            "certificate_issued_on": (today - timedelta(days=30)).isoformat(),
            "certificate_expires_on": (today + timedelta(days=10)).isoformat(),
        },
    )

    e4 = (await async_client.post(f"/v1/training-sessions/{s_tech['id']}/enrollments", json={"worker_id": w_dept})).json()
    e5 = (await async_client.post(f"/v1/training-sessions/{s_tech['id']}/enrollments", json={"worker_id": w_team})).json()
    await async_client.patch(
        f"/v1/training-sessions/{s_tech['id']}/attendance",
        json=[
            {"enrollment_id": e4["id"], "status": "attended"},
            {"enrollment_id": e5["id"], "status": "attended"},
        ],
    )
    await async_client.post(
        f"/v1/training-enrollments/{e4['id']}/completion",
        json={
            "result": "completed",
            "certificate_issued_on": (today - timedelta(days=30)).isoformat(),
            "certificate_expires_on": (today - timedelta(days=2)).isoformat(),  # already expired: first in list
        },
    )
    await async_client.post(f"/v1/training-enrollments/{e5['id']}/completion", json={"result": "failed"})

    # Open needs in dept & team
    await async_client.post("/v1/training-needs", json={"worker_id": w_dept, "topic": "Need A", "priority": "high"})
    await async_client.post("/v1/training-needs", json={"worker_id": w_team, "topic": "Need B", "priority": "medium"})

    # Date range guard (> 366 days -> 422; == 366 days -> 200)
    too_long = await async_client.get(
        "/v1/training/summary",
        params={"from": "2026-01-01", "to": (date(2026, 1, 1) + timedelta(days=367)).isoformat()},
    )
    assert too_long.status_code == 422
    exact_max = await async_client.get(
        "/v1/training/summary",
        params={"from": "2026-01-01", "to": (date(2026, 1, 1) + timedelta(days=366)).isoformat()},
    )
    assert exact_max.status_code == 200

    # Member cannot access summary
    as_member(EMPLOYEE_USER)
    assert (await async_client.get("/v1/training/summary", params={"from": "2026-01-01", "to": "2026-12-31"})).status_code == 403

    as_hr()
    win_from = (today - timedelta(days=10)).isoformat()
    win_to = today.isoformat()

    # Org-wide summary
    org_sum = (await async_client.get("/v1/training/summary", params={"from": win_from, "to": win_to})).json()
    assert org_sum["overall"]["people_trained"] == 2
    assert org_sum["overall"]["hours"] == 11.0  # 3 + 5 + 3
    assert org_sum["overall"]["completed"] == 3
    assert org_sum["overall"]["failed"] == 1
    assert org_sum["overall"]["no_show"] == 1
    assert org_sum["overall"]["completion_rate"] == 0.6
    assert org_sum["overall"]["open_needs_by_priority"] == {"high": 1, "medium": 1, "low": 0}
    assert {c["category"]: c["hours"] for c in org_sum["by_category"]} == {"security": 6.0, "technical": 5.0}
    # Expiring certs sorted soonest first (expired -2 days, then +10 days; +90 days excluded)
    assert [c["enrollment_id"] for c in org_sum["certificates"]] == [e4["id"], e2["id"]]
    assert org_sum["certificates"][0]["expired"] is True
    assert org_sum["certificates"][1]["expires_soon"] is True

    # Unit filter without sub-units: only dept_id
    dept_only = (
        await async_client.get(
            "/v1/training/summary",
            params={"from": win_from, "to": win_to, "unit_id": str(dept_id), "include_sub_units": "false"},
        )
    ).json()
    assert dept_only["overall"]["people_trained"] == 1
    assert dept_only["overall"]["hours"] == 8.0
    assert dept_only["overall"]["open_needs_by_priority"] == {"high": 1, "medium": 0, "low": 0}
    assert [c["enrollment_id"] for c in dept_only["certificates"]] == [e4["id"]]

    # Unit filter with sub-units: dept_id + team_id, excludes other_id
    with_subs = (
        await async_client.get(
            "/v1/training/summary",
            params={"from": win_from, "to": win_to, "unit_id": str(dept_id), "include_sub_units": "true"},
        )
    ).json()
    assert with_subs["overall"]["people_trained"] == 2
    assert with_subs["overall"]["hours"] == 11.0
    assert with_subs["overall"]["no_show"] == 0  # other_id excluded
    assert with_subs["overall"]["completion_rate"] == 0.75  # 3 / (3 + 1 + 0)
    assert with_subs["overall"]["open_needs_by_priority"] == {"high": 1, "medium": 1, "low": 0}
    assert [c["enrollment_id"] for c in with_subs["certificates"]] == [e4["id"], e2["id"]]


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


# --- TS3 review fixes (2026-12-17) ----------------------------------------------


async def _completed_with_expiry(client, worker_id, course_id, expires_on, *, days_ago):
    """HR runs a session `days_ago` days back; the worker completes it with a certificate expiring on `expires_on`."""
    as_hr()
    start = datetime.now(timezone.utc) - timedelta(days=days_ago)
    sess = await make_session(client, course_id, starts_at=start.isoformat(), ends_at=(start + timedelta(hours=2)).isoformat())
    enr = (await client.post(f"/v1/training-sessions/{sess['id']}/enrollments", json={"worker_id": worker_id})).json()
    await client.patch(f"/v1/training-sessions/{sess['id']}/attendance", json=[{"enrollment_id": enr["id"], "status": "attended"}])
    res = await client.post(
        f"/v1/training-enrollments/{enr['id']}/completion",
        json={"result": "completed", "completed_at": start.isoformat(), "certificate_expires_on": expires_on.isoformat()},
    )
    assert res.status_code == 200, res.text
    return enr


async def test_expiring_certificates_leave_out_renewed_ones_and_people_who_left(async_client, db_session):
    from models.worker import Worker

    as_admin()
    renewed_id = await make_worker(async_client, "renewed@co.com")
    left_id = await make_worker(async_client, "left@co.com")
    as_hr()
    course = await make_course(async_client, code="RENEW-1")
    today = datetime.now(timezone.utc).date()

    old = await _completed_with_expiry(async_client, renewed_id, course["id"], today - timedelta(days=5), days_ago=400)
    new = await _completed_with_expiry(async_client, renewed_id, course["id"], today + timedelta(days=20), days_ago=2)
    gone = await _completed_with_expiry(async_client, left_id, course["id"], today + timedelta(days=10), days_ago=3)
    worker = await db_session.get(Worker, uuid.UUID(left_id))
    worker.status = "exited"
    await db_session.commit()

    as_hr()
    body = (await async_client.get("/v1/training/summary", params={"from": today.isoformat(), "to": today.isoformat()})).json()
    ids = [c["enrollment_id"] for c in body["certificates"]]
    assert new["id"] in ids
    assert old["id"] not in ids and gone["id"] not in ids


async def test_summary_with_sub_units_says_when_units_cannot_be_read(async_client, identity):
    dept_id = identity.add_unit("OPS", "Operations")
    as_hr()
    today = datetime.now(timezone.utc).date().isoformat()
    params = {"from": today, "to": today, "unit_id": str(dept_id), "include_sub_units": "true"}
    assert (await async_client.get("/v1/training/summary", params=params)).status_code == 200
    identity.down = True
    res = await async_client.get("/v1/training/summary", params=params)
    assert res.status_code == 503 and res.json()["code"] == "UNITS_UNAVAILABLE"


# --- TS4 review: a manager's direct reports (2026-12-17) ------------------------


async def test_my_direct_reports_lists_only_active_reports(async_client, db_session):
    from models.worker import Worker

    as_admin()
    mgr_id = await make_worker(async_client, "boss@co.com", user_id=MANAGER_USER)
    rep_id = await make_worker(async_client, "rep@co.com", user_id=EMPLOYEE_USER, manager_id=mgr_id)
    gone_id = await make_worker(async_client, "gone.rep@co.com", manager_id=mgr_id)
    await make_worker(async_client, "other@co.com", user_id=PEER_USER)
    gone = await db_session.get(Worker, uuid.UUID(gone_id))
    gone.status = "exited"
    await db_session.commit()

    as_member(MANAGER_USER)
    res = await async_client.get("/v1/workers/me/direct-reports")
    assert res.status_code == 200, res.text
    assert [row["id"] for row in res.json()] == [rep_id]

    as_member(PEER_USER)
    assert (await async_client.get("/v1/workers/me/direct-reports")).json() == []
    act_as(PEER_USER)
    assert (await async_client.get("/v1/workers/me/direct-reports")).status_code == 403
