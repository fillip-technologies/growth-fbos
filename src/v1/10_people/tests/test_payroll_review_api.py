"""API tests for payroll review, day decisions, adjustments, policy, late permissions, and employee payslips."""

import asyncio
import json
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dependencies import get_actor
from main import app
from models.absence import LeaveRequest
from models.attendance import DailyAttendance, OvertimeRecord
from models.payroll import LatePermission, PayrollPolicy, PayrollRun, Payslip, ReimbursementClaim
from models.progression import BonusDisbursement
from permissions import COMPENSATION_MANAGE, COMPENSATION_READ
from services.audit_client import audit_client
from services.identity_client import Actor, ALL_PEOPLE_PERMISSIONS
from services.payroll_service import upsert_payroll_policy
from schemas.payroll import PayrollPolicyUpdate
from tests.conftest import AS_APPROVER, TEST_ORG_ID, TEST_USER_ID

BASE = "/api/people/v1"
OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-000000999999")
UNIT_A = uuid.UUID("0191f3a2-0022-7022-8077-00000000000a")
UNIT_B = uuid.UUID("0191f3a2-0022-7022-8077-00000000000b")


def _act_as(
    user_id: uuid.UUID = TEST_USER_ID,
    *,
    org_id: uuid.UUID = TEST_ORG_ID,
    permissions: frozenset[str] = ALL_PEOPLE_PERMISSIONS,
    is_superuser: bool = False,
    unit_scopes: dict[str, frozenset[uuid.UUID]] | None = None,
) -> None:
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=user_id,
        organization_id=org_id,
        user_type="employee",
        name="Test Actor",
        is_superuser=is_superuser,
        permissions=permissions,
        unit_scopes=unit_scopes or {},
    )


@pytest.fixture
def recorded_audit():
    events: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        events.extend(json.loads(request.content)["events"])
        return httpx.Response(200, json={})

    audit_client.start(
        httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://insight"),
        "",
        "people",
    )
    yield events
    audit_client.stop()


async def _make_worker(
    client: httpx.AsyncClient,
    email: str,
    *,
    first_name: str = "Test",
    last_name: str = "Worker",
    unit_id: uuid.UUID | None = UNIT_A,
    user_id: uuid.UUID | None = None,
    org_id: uuid.UUID | None = None,
) -> dict:
    body = {
        "first_name": first_name,
        "last_name": last_name,
        "work_email": email,
        "designation": "Engineer",
        "date_of_joining": "2025-01-01",
    }
    if unit_id is not None:
        body["unit_id"] = str(unit_id)
    if user_id is not None:
        body["user_id"] = str(user_id)
    headers = {"X-Organization-Id": str(org_id)} if org_id is not None else {}
    res = await client.post(f"{BASE}/workers", json=body, headers=headers)
    assert res.status_code == 201, res.text
    return res.json()


async def _make_salary(
    client: httpx.AsyncClient,
    worker_id: str,
    *,
    basic: float = 31000.0,
    hra: float = 0.0,
    special: float = 0.0,
    org_id: uuid.UUID | None = None,
) -> dict:
    gross = basic + hra + special
    headers = {"X-Organization-Id": str(org_id)} if org_id is not None else {}
    res = await client.post(
        f"{BASE}/salary-structures",
        json={
            "worker_id": worker_id,
            "currency": "INR",
            "basic_salary": basic,
            "hra": hra,
            "special_allowance": special,
            "pf_deduction": 0.0,
            "pt_deduction": 0.0,
            "tds_tax": 0.0,
            "gross_monthly": gross,
            "annual_ctc": gross * 12,
            "effective_from": "2025-01-01",
            "is_current": True,
        },
        headers=headers,
    )
    assert res.status_code == 201, res.text
    return res.json()


async def _create_run(
    client: httpx.AsyncClient,
    year: int = 2026,
    month: int = 10,
    *,
    org_id: uuid.UUID | None = None,
) -> dict:
    headers = {"X-Organization-Id": str(org_id)} if org_id is not None else {}
    res = await client.post(f"{BASE}/payroll/runs", json={"year": year, "month": month}, headers=headers)
    assert res.status_code == 201, res.text
    return res.json()


def _capture_sql(engine):
    statements: list[str] = []

    def listener(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", listener)
    return statements, lambda: event.remove(engine.sync_engine, "before_cursor_execute", listener)


@pytest.mark.asyncio
async def test_leave_plan_is_paid_create_update_and_response(async_client):
    created = await async_client.post(
        f"{BASE}/leave-plans",
        json={"code": "EL", "name": "Earned Leave", "is_paid": True},
    )
    assert created.status_code == 201, created.text
    plan = created.json()
    assert plan["is_paid"] is True

    default_plan = await async_client.post(
        f"{BASE}/leave-plans",
        json={"code": "CL", "name": "Casual Leave"},
    )
    assert default_plan.status_code == 201
    assert default_plan.json()["is_paid"] is False

    updated = await async_client.patch(
        f"{BASE}/leave-plans/{default_plan.json()['id']}",
        json={"is_paid": True},
    )
    assert updated.status_code == 200
    assert updated.json()["is_paid"] is True

    bad = await async_client.patch(
        f"{BASE}/leave-plans/{default_plan.json()['id']}",
        json={"is_paid": None},
    )
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_policy_defaults_validation_upsert_and_audit(async_client, recorded_audit):
    initial = await async_client.get(f"{BASE}/payroll/policy")
    assert initial.status_code == 200
    defaults = initial.json()
    assert defaults["late_method"] == "none"
    assert defaults["free_lates_per_month"] == 0
    assert defaults["lates_per_deduction"] == 3
    assert Decimal(defaults["deduction_day_fraction"]) == Decimal("0.50")
    assert Decimal(defaults["fixed_amount_per_late"]) == Decimal("0.00")
    assert defaults["half_day_cut"] is False
    assert defaults["updated_by"] is None

    invalid_cases = [
        {"late_method": "bogus"},
        {"late_method": "per_count", "free_lates_per_month": -1},
        {"late_method": "per_count", "free_lates_per_month": 32},
        {"late_method": "per_count", "lates_per_deduction": 0},
        {"late_method": "per_count", "lates_per_deduction": 32},
        {"late_method": "per_count", "deduction_day_fraction": 0},
        {"late_method": "per_count", "deduction_day_fraction": 5.01},
        {"late_method": "per_count", "fixed_amount_per_late": -1},
        {"late_method": "fixed", "fixed_amount_per_late": 0},
    ]
    for payload in invalid_cases:
        res = await async_client.put(f"{BASE}/payroll/policy", json=payload)
        assert res.status_code == 422, (payload, res.text)

    saved = await async_client.put(
        f"{BASE}/payroll/policy",
        json={
            "late_method": "fixed",
            "free_lates_per_month": 2,
            "lates_per_deduction": 3,
            "deduction_day_fraction": "0.50",
            "fixed_amount_per_late": "250.00",
            "half_day_cut": True,
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["late_method"] == "fixed"
    assert Decimal(saved.json()["fixed_amount_per_late"]) == Decimal("250.00")
    assert saved.json()["half_day_cut"] is True

    updated = await async_client.put(
        f"{BASE}/payroll/policy",
        json={
            "late_method": "minutes",
            "free_lates_per_month": 1,
            "lates_per_deduction": 2,
            "deduction_day_fraction": "1.00",
            "fixed_amount_per_late": "0.00",
            "half_day_cut": False,
        },
    )
    assert updated.status_code == 200
    assert updated.json()["id"] == saved.json()["id"]
    await audit_client.drain()

    policy_events = [e for e in recorded_audit if e["event_type"] == "payroll_policy.updated"]
    assert len(policy_events) == 2
    assert policy_events[0]["action"] == "create"
    changes = {c["field"]: (c["old"], c["new"]) for c in policy_events[1]["changes"]}
    assert changes["late_method"] == ("fixed", "minutes")
    assert changes["half_day_cut"] == (True, False)


@pytest.mark.asyncio
async def test_policy_concurrent_upsert_is_safe(db_session, monkeypatch):
    """When two callers race on initial policy creation, the loser catches IntegrityError and updates the row."""
    from services import payroll_service

    # Simulate the race deterministically: first lookup misses even after the row exists.
    existing = PayrollPolicy(
        organization_id=TEST_ORG_ID,
        late_method="fixed",
        fixed_amount_per_late=Decimal("100.00"),
        updated_by=TEST_USER_ID,
    )
    db_session.add(existing)
    await db_session.commit()
    existing_id = existing.id

    real_lookup = payroll_service._get_or_lock_policy_row
    calls = 0

    async def racy_lookup(session, org_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            return None  # Pretend the concurrent insert hasn't committed yet.
        return await real_lookup(session, org_id)

    monkeypatch.setattr(payroll_service, "_get_or_lock_policy_row", racy_lookup)

    row, before = await upsert_payroll_policy(
        db_session,
        TEST_ORG_ID,
        TEST_USER_ID,
        PayrollPolicyUpdate(late_method="fixed", fixed_amount_per_late=Decimal("250.00")),
    )
    await db_session.commit()
    assert row.id == existing_id
    assert Decimal(row.fixed_amount_per_late) == Decimal("250.00")
    assert before is not None and Decimal(before["fixed_amount_per_late"]) == Decimal("100.00")


@pytest.mark.asyncio
async def test_late_permissions_validation_filters_and_audit(async_client, recorded_audit):
    worker = await _make_worker(async_client, "lp@x.com", first_name="Priya", last_name="Sen")
    other_worker = await _make_worker(async_client, "otherlp@x.com", org_id=OTHER_ORG_ID)

    bad_payloads = [
        {"scope": "company", "unit_id": str(UNIT_A), "start_date": "2026-10-01", "end_date": "2026-10-01", "reason": "x"},
        {"scope": "company", "worker_id": worker["id"], "start_date": "2026-10-01", "end_date": "2026-10-01", "reason": "x"},
        {"scope": "unit", "start_date": "2026-10-01", "end_date": "2026-10-01", "reason": "x"},
        {"scope": "unit", "unit_id": str(UNIT_A), "worker_id": worker["id"], "start_date": "2026-10-01", "end_date": "2026-10-01", "reason": "x"},
        {"scope": "worker", "start_date": "2026-10-01", "end_date": "2026-10-01", "reason": "x"},
        {"scope": "worker", "worker_id": worker["id"], "unit_id": str(UNIT_A), "start_date": "2026-10-01", "end_date": "2026-10-01", "reason": "x"},
        {"scope": "company", "start_date": "2026-10-10", "end_date": "2026-10-01", "reason": "bad range"},
        {"scope": "company", "start_date": "2024-01-01", "end_date": "2025-01-01", "reason": "367 days"},
        {"scope": "company", "start_date": "2026-10-01", "end_date": "2026-10-01", "reason": "   "},
    ]
    for payload in bad_payloads:
        res = await async_client.post(f"{BASE}/payroll/late-permissions", json=payload)
        assert res.status_code == 422, (payload, res.text)

    # Another org's worker -> 404
    cross = await async_client.post(
        f"{BASE}/payroll/late-permissions",
        json={"scope": "worker", "worker_id": other_worker["id"], "start_date": "2026-10-01", "end_date": "2026-10-01", "reason": "nope"},
    )
    assert cross.status_code == 404

    # 366 days inclusive (leap year) is allowed
    leap = await async_client.post(
        f"{BASE}/payroll/late-permissions",
        json={"scope": "company", "start_date": "2024-01-01", "end_date": "2024-12-31", "reason": "Full leap year"},
    )
    assert leap.status_code == 201, leap.text
    assert leap.headers["Location"].endswith(leap.json()["id"])

    wp = await async_client.post(
        f"{BASE}/payroll/late-permissions",
        json={"scope": "worker", "worker_id": worker["id"], "start_date": "2026-10-05", "end_date": "2026-10-10", "reason": "Train delay"},
    )
    assert wp.status_code == 201, wp.text
    assert wp.json()["worker_name"] == "Priya Sen"

    up = await async_client.post(
        f"{BASE}/payroll/late-permissions",
        json={"scope": "unit", "unit_id": str(UNIT_A), "start_date": "2026-11-01", "end_date": "2026-11-05", "reason": "Power cut"},
    )
    assert up.status_code == 201, up.text

    # Overlap filter: Oct 8 - Oct 20 matches only Priya's Oct 5 - Oct 10 permission
    filtered = await async_client.get(f"{BASE}/payroll/late-permissions", params={"from": "2026-10-08", "to": "2026-10-20"})
    assert filtered.status_code == 200
    assert [row["id"] for row in filtered.json()] == [wp.json()["id"]]
    assert filtered.json()[0]["worker_name"] == "Priya Sen"

    assert (await async_client.get(f"{BASE}/payroll/late-permissions", params={"from": "2026-10-10", "to": "2026-10-01"})).status_code == 422

    # Another org cannot delete
    assert (await async_client.delete(f"{BASE}/payroll/late-permissions/{wp.json()['id']}", headers={"X-Organization-Id": str(OTHER_ORG_ID)})).status_code == 404
    deleted = await async_client.delete(f"{BASE}/payroll/late-permissions/{wp.json()['id']}")
    assert deleted.status_code == 204
    assert (await async_client.delete(f"{BASE}/payroll/late-permissions/{wp.json()['id']}")).status_code == 404

    await audit_client.drain()
    event_types = [e["event_type"] for e in recorded_audit if e["subject_type"] == "people.late_permission"]
    assert event_types == ["late_permission.created", "late_permission.created", "late_permission.created", "late_permission.deleted"]


@pytest.mark.asyncio
async def test_review_issues_unpaid_leave_types_and_needs_recalculation(async_client, db_session):
    w_ok = await _make_worker(async_client, "ok@x.com", first_name="Asha", last_name="Rao")
    w_nosal = await _make_worker(async_client, "nosal@x.com", first_name="No", last_name="Salary")
    await _make_salary(async_client, w_ok["id"], basic=31000.0)

    plan = (await async_client.post(f"{BASE}/leave-plans", json={"code": "CL", "name": "Casual Leave", "is_paid": False})).json()
    await async_client.post(
        f"{BASE}/leaves/adjust-balance",
        json={"worker_id": w_ok["id"], "leave_plan_id": plan["id"], "units_days": "10", "effective_date": "2025-01-01"},
    )
    leave_req = (
        await async_client.post(
            f"{BASE}/leaves/requests",
            json={
                "worker_id": w_ok["id"],
                "leave_plan_id": plan["id"],
                "start_date": "2026-10-05",
                "end_date": "2026-10-05",
                "days_count": "1",
                "reason": "Personal",
            },
        )
    ).json()
    assert (await async_client.patch(f"{BASE}/leaves/requests/{leave_req['id']}/approve", headers=AS_APPROVER)).status_code == 200

    # Pending bonus, claim, overtime
    bonus = await async_client.post(
        f"{BASE}/workers/{w_ok['id']}/bonuses",
        json={"amount": "1000", "payout_month": "2026-10", "reason": "Pending spot"},
    )
    assert bonus.status_code == 201
    claim = await async_client.post(
        f"{BASE}/reimbursements",
        json={"worker_id": w_ok["id"], "category": "travel", "amount": "200", "spent_date": "2026-10-06", "description": "Cab"},
    )
    assert claim.status_code == 201
    db_session.add(
        OvertimeRecord(
            organization_id=TEST_ORG_ID,
            worker_id=uuid.UUID(w_ok["id"]),
            work_date=date(2026, 10, 7),
            raw_extra_minutes=120,
            rounded_overtime_hours=Decimal("2.00"),
            compensation_type="cash_overtime",
            rate_multiplier=Decimal("1.50"),
            status="pending",
        )
    )
    await db_session.commit()

    run = await _create_run(async_client, 2026, 10)
    review = await async_client.get(f"{BASE}/payroll/runs/{run['id']}/review")
    assert review.status_code == 200, review.text
    body = review.json()
    assert body["needs_recalculation"] is False
    assert body["unpaid_leave_types"] == [{"id": plan["id"], "name": "Casual Leave"}]

    by_id = {w["worker_id"]: w for w in body["workers"]}
    assert set(by_id[w_ok["id"]]["issues"]) == {
        "missing_attendance",
        "pending_bonus",
        "pending_claim",
        "pending_overtime",
        "unpaid_leave",
    }
    assert by_id[w_nosal["id"]]["issues"] == ["no_salary"]
    assert by_id[w_nosal["id"]]["payslip"] is None

    # List of runs must not start returning day_lines
    runs_list = (await async_client.get(f"{BASE}/payroll/runs")).json()
    assert runs_list[0]["payslips"]
    assert "day_lines" not in runs_list[0]["payslips"][0]

    # Policy change -> needs_recalculation true
    assert (await async_client.put(f"{BASE}/payroll/policy", json={"late_method": "fixed", "fixed_amount_per_late": "100"})).status_code == 200
    assert (await async_client.get(f"{BASE}/payroll/runs/{run['id']}/review")).json()["needs_recalculation"] is True
    assert (await async_client.post(f"{BASE}/payroll/runs/{run['id']}/recalculate")).status_code == 200
    assert (await async_client.get(f"{BASE}/payroll/runs/{run['id']}/review")).json()["needs_recalculation"] is False

    # Late permission added & deleted -> needs_recalculation true even after deletion
    perm = (
        await async_client.post(
            f"{BASE}/payroll/late-permissions",
            json={"scope": "company", "start_date": "2026-10-01", "end_date": "2026-10-02", "reason": "Rain"},
        )
    ).json()
    assert (await async_client.get(f"{BASE}/payroll/runs/{run['id']}/review")).json()["needs_recalculation"] is True
    assert (await async_client.post(f"{BASE}/payroll/runs/{run['id']}/recalculate")).status_code == 200
    assert (await async_client.delete(f"{BASE}/payroll/late-permissions/{perm['id']}")).status_code == 204
    assert (await async_client.get(f"{BASE}/payroll/runs/{run['id']}/review")).json()["needs_recalculation"] is True
    assert (await async_client.post(f"{BASE}/payroll/runs/{run['id']}/recalculate")).status_code == 200
    assert (await async_client.get(f"{BASE}/payroll/runs/{run['id']}/review")).json()["needs_recalculation"] is False

    # Leave type update -> needs_recalculation true
    assert (await async_client.patch(f"{BASE}/leave-plans/{plan['id']}", json={"is_paid": True})).status_code == 200
    assert (await async_client.get(f"{BASE}/payroll/runs/{run['id']}/review")).json()["needs_recalculation"] is True
    assert (await async_client.post(f"{BASE}/payroll/runs/{run['id']}/recalculate")).status_code == 200
    assert (await async_client.get(f"{BASE}/payroll/runs/{run['id']}/review")).json()["unpaid_leave_types"] == []

    # Legacy run with calculated_at = None -> needs_recalculation true and approve refused
    run_row = await db_session.get(PayrollRun, uuid.UUID(run["id"]))
    run_row.calculated_at = None
    await db_session.commit()
    assert (await async_client.get(f"{BASE}/payroll/runs/{run['id']}/review")).json()["needs_recalculation"] is True
    refused = await async_client.post(f"{BASE}/payroll/runs/{run['id']}/approve")
    assert refused.status_code == 409 and refused.json()["code"] == "RECALCULATION_REQUIRED"

    assert (await async_client.post(f"{BASE}/payroll/runs/{run['id']}/recalculate")).status_code == 200
    assert (await async_client.post(f"{BASE}/payroll/runs/{run['id']}/approve")).status_code == 200
    # After approval, a policy change does not mark an approved run as needing recalculation
    assert (await async_client.put(f"{BASE}/payroll/policy", json={"late_method": "none"})).status_code == 200
    assert (await async_client.get(f"{BASE}/payroll/runs/{run['id']}/review")).json()["needs_recalculation"] is False


@pytest.mark.asyncio
async def test_review_uses_fixed_number_of_queries(async_client, test_engine):
    async def run_review_for_count(count: int, year: int, month: int, org_id: uuid.UUID) -> int:
        for idx in range(count):
            w = await _make_worker(async_client, f"q{count}_{idx}@x.com", org_id=org_id)
            await _make_salary(async_client, w["id"], basic=30000.0, org_id=org_id)
        run = await _create_run(async_client, year, month, org_id=org_id)
        headers = {"X-Organization-Id": str(org_id)}
        queries, detach = _capture_sql(test_engine)
        try:
            res = await async_client.get(f"{BASE}/payroll/runs/{run['id']}/review", headers=headers)
            assert res.status_code == 200
            assert len(res.json()["workers"]) == count
        finally:
            detach()
        return len(queries)

    q2 = await run_review_for_count(2, 2026, 9, TEST_ORG_ID)
    q12 = await run_review_for_count(12, 2026, 9, OTHER_ORG_ID)
    assert q2 == q12


@pytest.mark.asyncio
async def test_day_decisions_adjustments_lock_first_employee_view_and_audit(
    async_client, db_session, test_engine, recorded_audit
):
    emp_user = uuid.uuid4()
    worker = await _make_worker(async_client, "dev@x.com", first_name="Dev", last_name="One", user_id=emp_user)
    await _make_salary(async_client, worker["id"], basic=31000.0)

    assert (
        await async_client.put(
            f"{BASE}/payroll/policy",
            json={"late_method": "fixed", "fixed_amount_per_late": "200.00"},
        )
    ).status_code == 200

    db_session.add(
        DailyAttendance(
            organization_id=TEST_ORG_ID,
            worker_id=uuid.UUID(worker["id"]),
            work_date=date(2026, 10, 5),
            clock_in_time=datetime(2026, 10, 5, 4, 0, tzinfo=timezone.utc),
            status="present",
            is_late=True,
            late_minutes=30,
        )
    )
    await db_session.commit()

    plan = (await async_client.post(f"{BASE}/leave-plans", json={"code": "SL", "name": "Sick Leave", "is_paid": False})).json()
    await async_client.post(
        f"{BASE}/leaves/adjust-balance",
        json={"worker_id": worker["id"], "leave_plan_id": plan["id"], "units_days": "5", "effective_date": "2025-01-01"},
    )
    leave_req = (
        await async_client.post(
            f"{BASE}/leaves/requests",
            json={
                "worker_id": worker["id"],
                "leave_plan_id": plan["id"],
                "start_date": "2026-10-06",
                "end_date": "2026-10-06",
                "days_count": "1",
                "reason": "Fever",
            },
        )
    ).json()
    assert (await async_client.patch(f"{BASE}/leaves/requests/{leave_req['id']}/approve", headers=AS_APPROVER)).status_code == 200

    run = await _create_run(async_client, 2026, 10)
    run_id = run["id"]
    wid = worker["id"]

    # Validation: empty body, reason-only, blank reason when setting -> 422
    for body in ({}, {"reason": "note"}, {"late_decision": "allowed"}, {"late_decision": "allowed", "reason": "  "}):
        res = await async_client.put(f"{BASE}/payroll/runs/{run_id}/workers/{wid}/days/2026-10-05", json=body)
        assert res.status_code == 422, (body, res.text)

    # Lock-first check on PUT day decision
    queries, detach = _capture_sql(test_engine)
    try:
        allow = await async_client.put(
            f"{BASE}/payroll/runs/{run_id}/workers/{wid}/days/2026-10-05",
            json={"late_decision": "allowed", "reason": "Metro breakdown"},
        )
    finally:
        detach()
    assert allow.status_code == 200, allow.text
    assert "FROM payroll_runs" in queries[0]
    day5 = next(d for d in allow.json()["day_lines"] if d["date"] == "2026-10-05")
    assert day5["late"] == "allowed"
    assert day5["late_reason"] == "Metro breakdown"
    assert day5["decision"]["decided_by"] == str(TEST_USER_ID)
    assert Decimal(allow.json()["payslip"]["late_deduction"]) == Decimal("0.00")

    # Setting leave_paid leaves late_decision untouched (omitted != null)
    paid = await async_client.put(
        f"{BASE}/payroll/runs/{run_id}/workers/{wid}/days/2026-10-05",
        json={"leave_paid": True, "reason": "Special approval"},
    )
    assert paid.status_code == 200
    day5 = next(d for d in paid.json()["day_lines"] if d["date"] == "2026-10-05")
    assert day5["decision"]["late_decision"] == "allowed"
    assert day5["decision"]["leave_paid"] is True

    # Clearing only late_decision with null needs no reason
    cleared = await async_client.put(
        f"{BASE}/payroll/runs/{run_id}/workers/{wid}/days/2026-10-05",
        json={"late_decision": None},
    )
    assert cleared.status_code == 200
    day5 = next(d for d in cleared.json()["day_lines"] if d["date"] == "2026-10-05")
    assert day5["late"] == "counted"
    assert day5["decision"]["late_decision"] is None
    assert day5["decision"]["leave_paid"] is True
    assert Decimal(cleared.json()["payslip"]["late_deduction"]) == Decimal("200.00")

    # Adjustment validation
    for bad in (
        {"kind": "earning", "label": "Bonus", "amount": "100", "reason": "   "},
        {"kind": "earning", "label": "   ", "amount": "100", "reason": "Ok"},
        {"kind": "earning", "label": "Bonus", "amount": "0", "reason": "Ok"},
    ):
        assert (await async_client.post(f"{BASE}/payroll/runs/{run_id}/workers/{wid}/adjustments", json=bad)).status_code == 422

    # Lock-first check on POST adjustment
    queries, detach = _capture_sql(test_engine)
    try:
        added = await async_client.post(
            f"{BASE}/payroll/runs/{run_id}/workers/{wid}/adjustments",
            json={"kind": "earning", "label": "On-call stipend", "amount": "500.00", "reason": "HR internal note X"},
        )
    finally:
        detach()
    assert added.status_code == 201, added.text
    assert "FROM payroll_runs" in queries[0]
    assert added.headers["Location"] == f"{BASE}/payroll/runs/{run_id}/workers/{wid}"
    adj_id = added.json()["adjustments"][0]["id"]
    assert Decimal(added.json()["payslip"]["adjustment_earnings"]) == Decimal("500.00")

    # Add a second adjustment to keep for employee payslip test, then remove the first
    kept = await async_client.post(
        f"{BASE}/payroll/runs/{run_id}/workers/{wid}/adjustments",
        json={"kind": "deduction", "label": "Badge replacement", "amount": "150.00", "reason": "Lost card HR note"},
    )
    assert kept.status_code == 201

    queries, detach = _capture_sql(test_engine)
    try:
        removed = await async_client.delete(f"{BASE}/payroll/runs/{run_id}/workers/{wid}/adjustments/{adj_id}")
    finally:
        detach()
    assert removed.status_code == 200
    assert "FROM payroll_runs" in queries[0]
    assert Decimal(removed.json()["payslip"]["adjustment_earnings"]) == Decimal("0.00")
    assert Decimal(removed.json()["payslip"]["adjustment_deductions"]) == Decimal("150.00")

    # Lock-first check on approve, reopen, recalculate, disburse
    for path, expected_status in (
        ("recalculate", "calculated"),
        ("approve", "approved"),
        ("reopen", "calculated"),
        ("approve", "approved"),
        ("disburse", "disbursed"),
    ):
        queries, detach = _capture_sql(test_engine)
        try:
            res = await async_client.post(f"{BASE}/payroll/runs/{run_id}/{path}")
        finally:
            detach()
        assert res.status_code == 200, (path, res.text)
        assert res.json()["status"] == expected_status
        assert "FROM payroll_runs" in queries[0]

    # Employee view hides HR notes, reasons, decided_by, attendance_id, late_reason
    _act_as(emp_user, permissions=frozenset())
    mine = await async_client.get(f"{BASE}/workers/me/payslips")
    assert mine.status_code == 200, mine.text
    slip = mine.json()[0]
    serialized = json.dumps(slip)
    assert "Lost card HR note" not in serialized
    assert "Metro breakdown" not in serialized
    assert "Special approval" not in serialized
    assert "decided_by" not in serialized
    assert "late_reason" not in serialized
    assert "attendance_id" not in serialized
    assert slip["adjustments"] == [{"kind": "deduction", "label": "Badge replacement", "amount": "150.00"}]
    assert Decimal(slip["late_deduction"]) == Decimal("200.00")
    day5_emp = next(d for d in slip["day_lines"] if d["date"] == "2026-10-05")
    assert day5_emp["late"] == "counted"
    assert day5_emp["late_minutes"] == 30
    day6_emp = next(d for d in slip["day_lines"] if d["date"] == "2026-10-06")
    assert day6_emp["leave"] == [{"plan": "Sick Leave", "part": "full_day", "paid": False}]

    await audit_client.drain()
    payroll_events = [e["event_type"] for e in recorded_audit if e["category"] == "payroll"]
    assert "payroll_day_decision.updated" in payroll_events
    assert "payroll_adjustment.created" in payroll_events
    assert "payroll_adjustment.deleted" in payroll_events
    assert "payroll_run.recalculated" in payroll_events
    assert "payroll_run.approved" in payroll_events
    assert "payroll_run.reopened" in payroll_events
    assert "payroll_run.disbursed" in payroll_events


@pytest.mark.asyncio
async def test_permissions_unit_scope_self_refusal_org_isolation_and_wrong_state(async_client):
    hr_user = uuid.uuid4()
    hr_worker = await _make_worker(async_client, "hr@x.com", user_id=hr_user)
    colleague = await _make_worker(async_client, "col@x.com")
    other_worker = await _make_worker(async_client, "other@x.com", org_id=OTHER_ORG_ID)
    await _make_salary(async_client, hr_worker["id"], basic=30000.0)
    await _make_salary(async_client, colleague["id"], basic=30000.0)
    await _make_salary(async_client, other_worker["id"], basic=30000.0, org_id=OTHER_ORG_ID)

    run = await _create_run(async_client, 2026, 10)
    other_run = await _create_run(async_client, 2026, 10, org_id=OTHER_ORG_ID)
    run_id = run["id"]
    adj = (
        await async_client.post(
            f"{BASE}/payroll/runs/{run_id}/workers/{colleague['id']}/adjustments",
            json={"kind": "earning", "label": "Tip", "amount": "50", "reason": "Good work"},
        )
    ).json()["adjustments"][0]
    other_adj = (
        await async_client.post(
            f"{BASE}/payroll/runs/{other_run['id']}/workers/{other_worker['id']}/adjustments",
            json={"kind": "earning", "label": "Tip", "amount": "50", "reason": "Good work"},
            headers={"X-Organization-Id": str(OTHER_ORG_ID)},
        )
    ).json()["adjustments"][0]

    routes = [
        ("GET", f"{BASE}/payroll/runs/{run_id}/review", None),
        ("GET", f"{BASE}/payroll/runs/{run_id}/workers/{colleague['id']}", None),
        ("PUT", f"{BASE}/payroll/runs/{run_id}/workers/{colleague['id']}/days/2026-10-05", {"late_decision": "allowed", "reason": "Ok"}),
        ("POST", f"{BASE}/payroll/runs/{run_id}/workers/{colleague['id']}/adjustments", {"kind": "earning", "label": "X", "amount": "10", "reason": "Ok"}),
        ("DELETE", f"{BASE}/payroll/runs/{run_id}/workers/{colleague['id']}/adjustments/{adj['id']}", None),
        ("POST", f"{BASE}/payroll/runs/{run_id}/recalculate", None),
        ("POST", f"{BASE}/payroll/runs/{run_id}/approve", None),
        ("POST", f"{BASE}/payroll/runs/{run_id}/reopen", None),
        ("POST", f"{BASE}/payroll/runs/{run_id}/disburse", None),
        ("GET", f"{BASE}/payroll/policy", None),
        ("PUT", f"{BASE}/payroll/policy", {"late_method": "none"}),
        ("GET", f"{BASE}/payroll/late-permissions", None),
        ("POST", f"{BASE}/payroll/late-permissions", {"scope": "company", "start_date": "2026-10-01", "end_date": "2026-10-01", "reason": "Ok"}),
        ("DELETE", f"{BASE}/payroll/late-permissions/{uuid.uuid4()}", None),
    ]

    # 403 without permission code
    _act_as(uuid.uuid4(), permissions=frozenset())
    for method, url, payload in routes:
        res = await async_client.request(method, url, json=payload)
        assert res.status_code == 403, (method, url, res.status_code, res.text)

    # 403 when holding read/manage only for part of the company (unit scope)
    _act_as(
        uuid.uuid4(),
        permissions=frozenset({COMPENSATION_READ, COMPENSATION_MANAGE}),
        unit_scopes={COMPENSATION_READ: frozenset({UNIT_A}), COMPENSATION_MANAGE: frozenset({UNIT_A})},
    )
    for method, url, payload in routes:
        res = await async_client.request(method, url, json=payload)
        assert res.status_code == 403, (method, url, res.status_code, res.text)

    # Self-decision refused for HR acting on their own worker record; approve/reopen/disburse allowed
    _act_as(hr_user, permissions=frozenset({COMPENSATION_READ, COMPENSATION_MANAGE}))
    assert (
        await async_client.put(
            f"{BASE}/payroll/runs/{run_id}/workers/{hr_worker['id']}/days/2026-10-05",
            json={"late_decision": "allowed", "reason": "Me"},
        )
    ).status_code == 403
    assert (
        await async_client.post(
            f"{BASE}/payroll/runs/{run_id}/workers/{hr_worker['id']}/adjustments",
            json={"kind": "earning", "label": "Self", "amount": "100", "reason": "Me"},
        )
    ).status_code == 403
    assert (
        await async_client.delete(
            f"{BASE}/payroll/runs/{run_id}/workers/{hr_worker['id']}/adjustments/{adj['id']}"
        )
    ).status_code == 403

    # Wrong org 404s
    assert (await async_client.get(f"{BASE}/payroll/runs/{other_run['id']}/review")).status_code == 404
    assert (await async_client.get(f"{BASE}/payroll/runs/{other_run['id']}/workers/{other_worker['id']}")).status_code == 404
    assert (await async_client.get(f"{BASE}/payroll/runs/{run_id}/workers/{other_worker['id']}")).status_code == 404
    assert (await async_client.post(f"{BASE}/payroll/runs/{other_run['id']}/approve")).status_code == 404
    assert (
        await async_client.delete(
            f"{BASE}/payroll/runs/{run_id}/workers/{colleague['id']}/adjustments/{other_adj['id']}"
        )
    ).status_code == 404

    # Wrong run state 409s
    assert (await async_client.post(f"{BASE}/payroll/runs/{run_id}/reopen")).status_code == 409
    assert (await async_client.post(f"{BASE}/payroll/runs/{run_id}/disburse")).status_code == 409
    # Approving/reopening/disbursing stays allowed for the person who prepared the run
    assert (await async_client.post(f"{BASE}/payroll/runs/{run_id}/approve")).status_code == 200
    assert (await async_client.post(f"{BASE}/payroll/runs/{run_id}/recalculate")).status_code == 409
    assert (await async_client.post(f"{BASE}/payroll/runs/{run_id}/approve")).status_code == 409
    assert (
        await async_client.put(
            f"{BASE}/payroll/runs/{run_id}/workers/{colleague['id']}/days/2026-10-05",
            json={"late_decision": "allowed", "reason": "Late"},
        )
    ).status_code == 409
    assert (
        await async_client.post(
            f"{BASE}/payroll/runs/{run_id}/workers/{colleague['id']}/adjustments",
            json={"kind": "earning", "label": "X", "amount": "10", "reason": "Late"},
        )
    ).status_code == 409
    assert (
        await async_client.delete(
            f"{BASE}/payroll/runs/{run_id}/workers/{colleague['id']}/adjustments/{adj['id']}"
        )
    ).status_code == 409
    assert (await async_client.post(f"{BASE}/payroll/runs/{run_id}/reopen")).status_code == 200
    assert (await async_client.post(f"{BASE}/payroll/runs/{run_id}/approve")).status_code == 200
    assert (await async_client.post(f"{BASE}/payroll/runs/{run_id}/disburse")).status_code == 200
    assert (await async_client.post(f"{BASE}/payroll/runs/{run_id}/reopen")).status_code == 409


@pytest.mark.asyncio
async def test_needs_recalculation_follows_what_the_run_should_include(async_client, db_session):
    w = await _make_worker(async_client, "changes@x.com")
    await _make_salary(async_client, w["id"])
    plan = (await async_client.post(f"{BASE}/leave-plans", json={"code": "SICK", "name": "Sick"})).json()
    wid = uuid.UUID(w["id"])
    run = await _create_run(async_client, 2026, 10)
    url = f"{BASE}/payroll/runs/{run['id']}"

    async def needed() -> bool:
        return (await async_client.get(f"{url}/review")).json()["needs_recalculation"]

    async def recalculated() -> None:
        assert (await async_client.post(f"{url}/recalculate")).status_code == 200
        assert await needed() is False

    assert await needed() is False
    # Renaming a leave type changes nobody's pay.
    assert (await async_client.patch(f"{BASE}/leave-plans/{plan['id']}", json={"name": "Sick leave"})).status_code == 200
    assert await needed() is False

    for changed in (
        BonusDisbursement(
            organization_id=TEST_ORG_ID, worker_id=wid, bonus_type="spot_award", amount=Decimal("100"),
            currency="INR", payout_month="2026-10", reason="Good work", status="approved",
        ),
        ReimbursementClaim(
            organization_id=TEST_ORG_ID, worker_id=wid, claim_code="EXP-LATE", category="travel",
            amount=Decimal("50"), currency="INR", spent_date=date(2026, 10, 3), description="Taxi", status="approved",
        ),
        DailyAttendance(organization_id=TEST_ORG_ID, worker_id=wid, work_date=date(2026, 10, 6), status="absent"),
        OvertimeRecord(
            organization_id=TEST_ORG_ID, worker_id=wid, work_date=date(2026, 10, 7), status="approved",
            rounded_overtime_hours=Decimal("1"), compensation_type="cash_overtime",
        ),
        LeaveRequest(
            organization_id=TEST_ORG_ID, worker_id=wid, leave_plan_id=uuid.UUID(plan["id"]), reason="Fever",
            start_date=date(2026, 10, 8), end_date=date(2026, 10, 8), days_count=Decimal("1"), status="approved",
        ),
    ):
        db_session.add(changed)
        await db_session.commit()
        assert await needed() is True, type(changed).__name__
        await recalculated()

    # HR pays this one leave day: the employee is no longer listed as having unpaid leave.
    async def issues() -> list:
        return (await async_client.get(f"{url}/review")).json()["workers"][0]["issues"]

    assert "unpaid_leave" in await issues()
    paid = await async_client.put(
        f"{url}/workers/{w['id']}/days/2026-10-08", json={"leave_paid": True, "reason": "Doctor's note"}
    )
    assert paid.status_code == 200, paid.text
    assert "unpaid_leave" not in await issues()


@pytest.mark.asyncio
async def test_nobody_gives_themselves_a_late_permission(async_client):
    me = await _make_worker(async_client, "me-late@x.com", user_id=TEST_USER_ID)
    refused = await async_client.post(
        f"{BASE}/payroll/late-permissions",
        json={"scope": "worker", "worker_id": me["id"], "start_date": "2026-10-01", "end_date": "2026-10-02", "reason": "Me"},
    )
    assert refused.status_code == 403, refused.text
