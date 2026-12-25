"""Internal leave report rows (`GET /internal/report-rows/leave`) for RB-4c."""
from datetime import date
import uuid

import httpx
import pytest

from database.session import get_db
from dependencies import get_identity_client
from main import app
from models import LeavePlan, LeaveRequest, Worker
from services.identity_client import GRANTS_PATH, ORG_UNITS_PATH, PEOPLE_NAMES_PATH, IdentityClient
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/people/v1"
LEAVE_ROWS = f"{BASE}/internal/report-rows/leave"

EXPECTED_COLUMNS = {
    "employee_code",
    "employee_name",
    "department_name",
    "leave_type_name",
    "start_date",
    "end_date",
    "days_count",
    "day_part",
    "minutes",
    "status",
    "approved_by_name",
    "requested_on",
}


async def _seed_leaves(db_session):
    dept_eng = uuid.UUID("00000000-0000-0000-0000-00000000d001")
    team_core = uuid.UUID("00000000-0000-0000-0000-00000000d002")
    dept_sales = uuid.UUID("00000000-0000-0000-0000-00000000d003")

    eng_user_id = uuid.UUID("00000000-0000-0000-0000-00000000e001")
    lead_user_id = uuid.UUID("00000000-0000-0000-0000-00000000e002")
    sales_user_id = uuid.UUID("00000000-0000-0000-0000-00000000e003")
    approver_external_id = uuid.UUID("00000000-0000-0000-0000-00000000e099")
    other_org = uuid.uuid4()

    w_eng = Worker(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        worker_code="EMP-001",
        user_id=eng_user_id,
        first_name="Asha",
        last_name="Rao",
        work_email="asha@example.com",
        unit_id=team_core,
        designation="Engineer",
        date_of_joining=date(2024, 1, 1),
    )
    w_lead = Worker(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        worker_code="EMP-002",
        user_id=lead_user_id,
        first_name="Kiran",
        last_name="Desai",
        work_email="kiran@example.com",
        unit_id=dept_eng,
        designation="Engineering Manager",
        date_of_joining=date(2023, 1, 1),
    )
    w_sales = Worker(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        worker_code="EMP-003",
        user_id=sales_user_id,
        first_name="Rohan",
        last_name="Verma",
        work_email="rohan@example.com",
        unit_id=dept_sales,
        designation="Sales Exec",
        date_of_joining=date(2024, 3, 1),
    )
    w_other = Worker(
        id=uuid.uuid4(),
        organization_id=other_org,
        worker_code="OTH-001",
        user_id=uuid.uuid4(),
        first_name="Other",
        last_name="Org",
        work_email="other@example.com",
        unit_id=dept_eng,
        designation="Hidden",
        date_of_joining=date(2024, 1, 1),
    )
    db_session.add_all([w_eng, w_lead, w_sales, w_other])

    plan_annual = LeavePlan(id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="ANNUAL", name="Annual Leave")
    plan_sick = LeavePlan(id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="SICK", name="Sick Leave")
    plan_other = LeavePlan(id=uuid.uuid4(), organization_id=other_org, code="ANNUAL", name="Other Annual")
    db_session.add_all([plan_annual, plan_sick, plan_other])
    await db_session.flush()

    lr_eng = LeaveRequest(
        id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        organization_id=TEST_ORG_ID,
        worker_id=w_eng.id,
        leave_plan_id=plan_annual.id,
        start_date=date(2026, 10, 5),
        end_date=date(2026, 10, 6),
        days_count=2,
        reason="Private family medical matter",
        status="approved",
        approved_by=lead_user_id,
    )
    lr_lead = LeaveRequest(
        id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        organization_id=TEST_ORG_ID,
        worker_id=w_lead.id,
        leave_plan_id=plan_sick.id,
        start_date=date(2026, 10, 12),
        end_date=date(2026, 10, 12),
        days_count=1,
        reason="Very personal reason",
        status="approved",
        approved_by=approver_external_id,
    )
    lr_sales = LeaveRequest(
        id=uuid.UUID("00000000-0000-0000-0000-000000000003"),
        organization_id=TEST_ORG_ID,
        worker_id=w_sales.id,
        leave_plan_id=plan_annual.id,
        start_date=date(2026, 10, 20),
        end_date=date(2026, 10, 22),
        days_count=3,
        reason="Private travel",
        status="pending",
    )
    lr_other = LeaveRequest(
        id=uuid.UUID("00000000-0000-0000-0000-000000000004"),
        organization_id=other_org,
        worker_id=w_other.id,
        leave_plan_id=plan_other.id,
        start_date=date(2026, 10, 5),
        end_date=date(2026, 10, 5),
        days_count=1,
        reason="Other org",
        status="approved",
    )
    db_session.add_all([lr_eng, lr_lead, lr_sales, lr_other])
    await db_session.commit()
    return {
        "dept_eng": dept_eng,
        "team_core": team_core,
        "dept_sales": dept_sales,
        "eng_user_id": eng_user_id,
        "lead_user_id": lead_user_id,
        "sales_user_id": sales_user_id,
        "approver_external_id": approver_external_id,
    }


async def test_leave_rows_visibility_excludes_reason_filters_and_pagination(db_session):
    seeded = await _seed_leaves(db_session)
    hr_user = TEST_USER_ID
    no_access = uuid.UUID("00000000-0000-0000-0000-000000000999")
    eng_user = seeded["eng_user_id"]
    lead_user = seeded["lead_user_id"]
    dept_eng = seeded["dept_eng"]
    team_core = seeded["team_core"]
    dept_sales = seeded["dept_sales"]
    approver_external_id = seeded["approver_external_id"]

    async def override_db():
        yield db_session

    def identity(request: httpx.Request) -> httpx.Response:
        if request.url.path == GRANTS_PATH:
            uid = request.url.params["user_id"]
            if uid == str(hr_user):
                return httpx.Response(
                    200,
                    json={
                        "user_id": uid,
                        "organization_id": str(TEST_ORG_ID),
                        "is_superuser": False,
                        "grants": [
                            {"permission": "people.leave.apply", "scope_path": None, "self_only": False},
                            {"permission": "people.leave.approve", "scope_path": None, "self_only": False},
                        ],
                        "own_records_only": [],
                        "unit_scopes": {},
                        "member_unit_ids": [],
                    },
                )
            if uid == str(lead_user):
                return httpx.Response(
                    200,
                    json={
                        "user_id": uid,
                        "organization_id": str(TEST_ORG_ID),
                        "is_superuser": False,
                        "grants": [
                            {"permission": "people.leave.apply", "scope_path": None, "self_only": True},
                            {"permission": "people.leave.approve", "scope_path": f"/{dept_eng}/", "self_only": False},
                        ],
                        "own_records_only": ["people.leave.apply"],
                        "unit_scopes": {"people.leave.approve": [str(dept_eng), str(team_core)]},
                        "member_unit_ids": [str(dept_eng)],
                    },
                )
            if uid == str(eng_user):
                return httpx.Response(
                    200,
                    json={
                        "user_id": uid,
                        "organization_id": str(TEST_ORG_ID),
                        "is_superuser": False,
                        "grants": [{"permission": "people.leave.apply", "scope_path": None, "self_only": True}],
                        "own_records_only": ["people.leave.apply"],
                        "unit_scopes": {},
                        "member_unit_ids": [],
                    },
                )
            return httpx.Response(
                200,
                json={"user_id": uid, "organization_id": str(TEST_ORG_ID), "is_superuser": False, "grants": []},
            )
        if request.url.path == ORG_UNITS_PATH:
            units = {
                str(dept_eng): {"id": str(dept_eng), "code": "ENG", "name": "Engineering", "status": "active"},
                str(team_core): {"id": str(team_core), "code": "CORE", "name": "Core Platform", "status": "active"},
                str(dept_sales): {"id": str(dept_sales), "code": "SALES", "name": "Sales", "status": "active"},
            }
            return httpx.Response(
                200,
                json={"data": [units[uid] for uid in request.url.params.get_list("unit_id") if uid in units]},
            )
        if request.url.path == PEOPLE_NAMES_PATH:
            people_map = {str(approver_external_id): "HR Director"}
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": uid, "name": people_map[uid]}
                        for uid in request.url.params.get_list("user_id")
                        if uid in people_map
                    ]
                },
            )
        raise AssertionError(f"Unexpected identity path {request.url.path}")

    id_http = httpx.AsyncClient(transport=httpx.MockTransport(identity), base_url="http://identity")
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_identity_client] = lambda: IdentityClient(id_http, "internal-secret")
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            # No people.leave.apply -> 403
            denied = await client.get(LEAVE_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(no_access)})
            assert denied.status_code == 403

            # Regular employee sees ONLY own leave (EMP-001)
            own = await client.get(LEAVE_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(eng_user)})
            assert own.status_code == 200, own.text
            assert [r["employee_code"] for r in own.json()["rows"]] == ["EMP-001"]

            # Engineering lead sees own (EMP-002) + Engineering sub-team (EMP-001), NEVER Sales (EMP-003) or Other Org
            lead_res = await client.get(LEAVE_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(lead_user)})
            assert lead_res.status_code == 200
            assert [r["employee_code"] for r in lead_res.json()["rows"]] == ["EMP-001", "EMP-002"]

            # Exact parity with GET /leaves/requests list screen for regular employee and team manager
            from services.identity_client import ACTOR_PATH

            def _actor_handler(uid: uuid.UUID, codes: list[str], own_only: list[str], unit_scopes: dict):
                def _handler(request: httpx.Request) -> httpx.Response:
                    if request.url.path == ACTOR_PATH:
                        return httpx.Response(
                            200,
                            json={
                                "user_id": str(uid),
                                "organization_id": str(TEST_ORG_ID),
                                "user_type": "employee",
                                "name": "User",
                                "is_superuser": False,
                                "permissions": codes,
                                "own_records_only": own_only,
                                "unit_scopes": unit_scopes,
                                "member_unit_ids": [],
                            },
                        )
                    return identity(request)

                return _handler

            for uid, codes, own_only, u_scopes, expected_names in (
                (eng_user, ["people.leave.apply"], ["people.leave.apply"], {}, {"Asha Rao"}),
                (
                    lead_user,
                    ["people.leave.apply", "people.leave.approve"],
                    ["people.leave.apply"],
                    {"people.leave.approve": [str(dept_eng), str(team_core)]},
                    {"Asha Rao", "Kiran Desai"},
                ),
            ):
                list_http = httpx.AsyncClient(
                    transport=httpx.MockTransport(_actor_handler(uid, codes, own_only, u_scopes)),
                    base_url="http://identity",
                )
                id_client = IdentityClient(list_http, "internal-secret")
                app.dependency_overrides[get_identity_client] = (lambda c: (lambda: c))(id_client)
                list_res = await client.get(f"{BASE}/leaves/requests", headers={"Authorization": "Bearer t"})
                assert list_res.status_code == 200
                rep_res = await client.get(LEAVE_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(uid)})
                assert {r["worker_name"] for r in list_res.json()} == {r["employee_name"] for r in rep_res.json()["rows"]} == expected_names
                await list_http.aclose()
            app.dependency_overrides[get_identity_client] = lambda: IdentityClient(id_http, "internal-secret")

            row1, row2 = lead_res.json()["rows"]
            assert set(row1.keys()) == EXPECTED_COLUMNS
            assert "reason" not in row1
            assert "Private family medical matter" not in str(lead_res.json())
            assert row1["employee_name"] == "Asha Rao"
            assert row1["department_name"] == "Core Platform"
            assert row1["leave_type_name"] == "Annual Leave"
            assert row1["days_count"] == 2.0
            assert row1["approved_by_name"] == "Kiran Desai"
            assert row2["approved_by_name"] == "HR Director"

            # HR org-wide reader sees all 3 TEST_ORG leaves, paginated by limit=2
            p1 = await client.get(LEAVE_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(hr_user), "limit": 2})
            assert [r["employee_code"] for r in p1.json()["rows"]] == ["EMP-001", "EMP-002"]
            assert p1.json()["next_after"] is not None
            p2 = await client.get(
                LEAVE_ROWS,
                params={"organization_id": str(TEST_ORG_ID), "user_id": str(hr_user), "after": p1.json()["next_after"], "limit": 2},
            )
            assert [r["employee_code"] for r in p2.json()["rows"]] == ["EMP-003"]
            assert p2.json()["next_after"] is None

            # Filters: department, leave_type, status, date overlap
            by_dept = await client.get(
                LEAVE_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(hr_user), "department": "sales"}
            )
            assert [r["employee_code"] for r in by_dept.json()["rows"]] == ["EMP-003"]

            by_lt = await client.get(
                LEAVE_ROWS, params={"organization_id": str(TEST_ORG_ID), "user_id": str(hr_user), "leave_type": "sick"}
            )
            assert [r["employee_code"] for r in by_lt.json()["rows"]] == ["EMP-002"]

            by_dates = await client.get(
                LEAVE_ROWS,
                params={
                    "organization_id": str(TEST_ORG_ID),
                    "user_id": str(hr_user),
                    "from_date": "2026-10-06",
                    "to_date": "2026-10-12",
                },
            )
            assert [r["employee_code"] for r in by_dates.json()["rows"]] == ["EMP-001", "EMP-002"]

            # Unknown source 404, limit > 1000 -> 422, reversed dates -> 422
            assert (
                await client.get(
                    f"{BASE}/internal/report-rows/tasks",
                    params={"organization_id": str(TEST_ORG_ID), "user_id": str(hr_user)},
                )
            ).status_code == 404
            assert (
                await client.get(
                    LEAVE_ROWS,
                    params={"organization_id": str(TEST_ORG_ID), "user_id": str(hr_user), "limit": 1001},
                )
            ).status_code == 422
            assert (
                await client.get(
                    LEAVE_ROWS,
                    params={
                        "organization_id": str(TEST_ORG_ID),
                        "user_id": str(hr_user),
                        "from_date": "2026-10-15",
                        "to_date": "2026-10-01",
                    },
                )
            ).status_code == 422
    finally:
        await id_http.aclose()
        app.dependency_overrides.clear()
