"""Comprehensive tests for unlimited paid leave, half days, short leave, cancel, notices, lateness, payroll, and feeds."""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import uuid

import httpx
import pytest
from sqlalchemy import event, select

from dependencies import get_actor
from exceptions import ValidationFailedError
from main import app
from models.absence import LeaveAccrualLedger, LeavePlan, LeaveRequest
from models.attendance import DailyAttendance, WorkShift
from permissions import LEAVE_APPLY, LEAVE_APPROVE
from services import business_summary, leave_service, notification_client, people_notices, summary_service
from services.access_scope import WorkerScope
from services.attendance_import import _load_approved_leave_days
from services.identity_client import Actor
from services.local_time import local_wall_time, zone_named
from tests.conftest import AS_APPROVER, TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/people/v1"


async def _worker(client, email: str | None = None, **extra) -> dict:
    res = await client.post(
        "/v1/workers",
        json={
            "first_name": extra.pop("first_name", "Asha"),
            "last_name": extra.pop("last_name", "Rao"),
            "work_email": email or f"w.{uuid.uuid4().hex[:8]}@company.com",
            "designation": "Engineer",
            "date_of_joining": extra.pop("date_of_joining", "2024-01-01"),
            **extra,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


async def _plan(client, code: str, *, unlimited: bool = False, encashable: bool = False, name: str | None = None) -> dict:
    res = await client.post(
        f"{BASE}/leave-plans",
        json={
            "code": code,
            "name": name or code.title(),
            "annual_quota": 12.0,
            "carryforward_max": 0.0,
            "is_encashable": encashable,
            "is_unlimited": unlimited,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


async def _credit(client, worker_id: str, plan_id: str, days: float) -> None:
    res = await client.post(
        f"{BASE}/leaves/adjust-balance",
        json={
            "worker_id": worker_id,
            "leave_plan_id": plan_id,
            "transaction_type": "opening_balance",
            "units_days": days,
            "effective_date": "2024-01-01",
            "description": "Opening",
        },
    )
    assert res.status_code == 201, res.text


async def _shift(client, start: str = "09:30:00", end: str = "18:30:00", grace: int = 15, name: str = "Core") -> dict:
    res = await client.post(
        f"{BASE}/shifts",
        json={
            "name": name,
            "start_time": start,
            "end_time": end,
            "grace_period_minutes": grace,
            "is_default": True,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


@pytest.fixture
def notices(monkeypatch):
    sent: list[dict] = []

    def capture(organization_id, recipient_ids, **kw):
        sent.append({"organization_id": organization_id, "recipient_ids": list(recipient_ids), **kw})

    monkeypatch.setattr(notification_client.notification_client, "notify", capture)
    return sent


# ── Plans ────────────────────────────────────────────────────────────────────────


async def test_unlimited_plan_create_update_and_encashable_conflict(async_client: httpx.AsyncClient):
    # Cannot create unlimited + encashable
    bad = await async_client.post(
        f"{BASE}/leave-plans",
        json={
            "code": "BAD",
            "name": "Bad",
            "is_unlimited": True,
            "is_encashable": True,
        },
    )
    assert bad.status_code == 422, bad.text
    assert bad.json()["errors"][0]["field"] == "is_encashable"

    # Limited encashable plan
    enc = await _plan(async_client, "ENC", encashable=True)
    assert enc["is_unlimited"] is False

    # Updating encashable plan to unlimited fails on merged result
    flip_unlim = await async_client.patch(f"{BASE}/leave-plans/{enc['id']}", json={"is_unlimited": True})
    assert flip_unlim.status_code == 422, flip_unlim.text
    assert flip_unlim.json()["errors"][0]["field"] == "is_encashable"

    # Unlimited plan cannot be patched to null or encashable
    unlim = await _plan(async_client, "UNLIM", unlimited=True)
    assert unlim["is_unlimited"] is True
    assert (await async_client.patch(f"{BASE}/leave-plans/{unlim['id']}", json={"is_unlimited": None})).status_code == 422
    flip_enc = await async_client.patch(f"{BASE}/leave-plans/{unlim['id']}", json={"is_encashable": True})
    assert flip_enc.status_code == 422, flip_enc.text
    assert flip_enc.json()["errors"][0]["field"] == "is_encashable"

    # Turning off encashable and turning on unlimited together succeeds
    ok = await async_client.patch(
        f"{BASE}/leave-plans/{enc['id']}", json={"is_encashable": False, "is_unlimited": True}
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["is_unlimited"] is True and ok.json()["is_encashable"] is False


# ── Half-day windows, short leave validation & request schema ────────────────────


async def test_request_schema_validation_for_day_parts(async_client: httpx.AsyncClient):
    w = await _worker(async_client)
    unlim = await _plan(async_client, "UNLIM", unlimited=True)
    lim = await _plan(async_client, "LIM")
    await _credit(async_client, w["id"], lim["id"], 5)

    # full_day requires days_count and rejects times
    assert (
        await async_client.post(
            f"{BASE}/leaves/requests",
            json={
                "worker_id": w["id"],
                "leave_plan_id": unlim["id"],
                "start_date": "2027-02-01",
                "end_date": "2027-02-01",
                "reason": "Missing count",
            },
        )
    ).status_code == 422
    assert (
        await async_client.post(
            f"{BASE}/leaves/requests",
            json={
                "worker_id": w["id"],
                "leave_plan_id": unlim["id"],
                "start_date": "2027-02-01",
                "end_date": "2027-02-01",
                "days_count": 1,
                "start_time": "09:30:00",
                "end_time": "10:30:00",
                "reason": "Unexpected times",
            },
        )
    ).status_code == 422

    # half day rejects multi-day and times
    assert (
        await async_client.post(
            f"{BASE}/leaves/requests",
            json={
                "worker_id": w["id"],
                "leave_plan_id": unlim["id"],
                "start_date": "2027-02-01",
                "end_date": "2027-02-02",
                "day_part": "first_half",
                "reason": "Two days",
            },
        )
    ).status_code == 422
    assert (
        await async_client.post(
            f"{BASE}/leaves/requests",
            json={
                "worker_id": w["id"],
                "leave_plan_id": unlim["id"],
                "start_date": "2027-02-01",
                "end_date": "2027-02-01",
                "day_part": "first_half",
                "start_time": "09:30:00",
                "end_time": "13:00:00",
                "reason": "Times on half",
            },
        )
    ).status_code == 422

    # short leave requires both times and end > start, rejects tz-aware
    for bad_times in (
        {},
        {"start_time": "10:00:00"},
        {"start_time": "10:00:00", "end_time": "10:00:00"},
        {"start_time": "11:00:00", "end_time": "10:00:00"},
        {"start_time": "10:00:00+05:30", "end_time": "11:00:00+05:30"},
    ):
        res = await async_client.post(
            f"{BASE}/leaves/requests",
            json={
                "worker_id": w["id"],
                "leave_plan_id": unlim["id"],
                "start_date": "2027-02-01",
                "end_date": "2027-02-01",
                "day_part": "short_leave",
                "reason": "Bad times",
                **bad_times,
            },
        )
        assert res.status_code == 422, f"{bad_times} -> {res.text}"

    # Short leave on limited plan refused on leave_plan_id
    lim_short = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": lim["id"],
            "start_date": "2027-02-01",
            "end_date": "2027-02-01",
            "day_part": "short_leave",
            "start_time": "10:00:00",
            "end_time": "11:00:00",
            "reason": "Doctor",
        },
    )
    assert lim_short.status_code == 422, lim_short.text
    assert lim_short.json()["errors"][0]["field"] == "leave_plan_id"


async def test_half_day_windows_with_shift_without_shift_and_overnight(async_client: httpx.AsyncClient):
    w = await _worker(async_client)
    unlim = await _plan(async_client, "UNLIM", unlimited=True)

    # No shift: windows are null, days_count forced to 0.5 (client count ignored)
    r_no_shift = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-03-01",
            "end_date": "2027-03-01",
            "day_part": "first_half",
            "days_count": 99,
            "reason": "No shift",
        },
    )
    assert r_no_shift.status_code == 201, r_no_shift.text
    b = r_no_shift.json()
    assert Decimal(str(b["days_count"])) == Decimal("0.5")
    assert b["start_time"] is None and b["end_time"] is None and b["minutes"] is None

    # No shift: 239 min short leave allowed, 240 min refused
    ok_239 = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-03-02",
            "end_date": "2027-03-02",
            "day_part": "short_leave",
            "days_count": 0,
            "start_time": "10:00:00",
            "end_time": "13:59:00",
            "reason": "Errand",
        },
    )
    assert ok_239.status_code == 201, ok_239.text
    assert ok_239.json()["minutes"] == 239
    assert Decimal(str(ok_239.json()["days_count"])) == Decimal("0")

    bad_240 = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-03-03",
            "end_date": "2027-03-03",
            "day_part": "short_leave",
            "start_time": "10:00:00",
            "end_time": "14:00:00",
            "reason": "Too long",
        },
    )
    assert bad_240.status_code == 422, bad_240.text
    assert bad_240.json()["errors"][0]["field"] == "end_time"
    assert "half day" in bad_240.json()["errors"][0]["issue"].lower()

    # Standard shift 09:30-18:30 splits at 14:00 (270 min half)
    await _shift(async_client, "09:30:00", "18:30:00")
    h1 = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-03-04",
            "end_date": "2027-03-04",
            "day_part": "first_half",
            "reason": "Morning",
        },
    )
    h2 = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-03-04",
            "end_date": "2027-03-04",
            "day_part": "second_half",
            "reason": "Afternoon",
        },
    )
    assert h1.status_code == 201 and h2.status_code == 201
    assert (h1.json()["start_time"], h1.json()["end_time"]) == ("09:30:00", "14:00:00")
    assert (h2.json()["start_time"], h2.json()["end_time"]) == ("14:00:00", "18:30:00")

    # 269 min allowed, 270 min refused for 9h shift
    assert (
        await async_client.post(
            f"{BASE}/leaves/requests",
            json={
                "worker_id": w["id"],
                "leave_plan_id": unlim["id"],
                "start_date": "2027-03-05",
                "end_date": "2027-03-05",
                "day_part": "short_leave",
                "start_time": "09:30:00",
                "end_time": "13:59:00",
                "reason": "Just under half",
            },
        )
    ).status_code == 201
    assert (
        await async_client.post(
            f"{BASE}/leaves/requests",
            json={
                "worker_id": w["id"],
                "leave_plan_id": unlim["id"],
                "start_date": "2027-03-06",
                "end_date": "2027-03-06",
                "day_part": "short_leave",
                "start_time": "09:30:00",
                "end_time": "14:00:00",
                "reason": "Exactly half",
            },
        )
    ).status_code == 422

    # Overnight shift (22:00-06:00): half-day windows stay null
    await _shift(async_client, "22:00:00", "06:00:00", name="Night")
    night_h1 = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-03-07",
            "end_date": "2027-03-07",
            "day_part": "first_half",
            "reason": "Night half",
        },
    )
    assert night_h1.status_code == 201
    assert night_h1.json()["start_time"] is None and night_h1.json()["end_time"] is None


# ── Overlap rules ────────────────────────────────────────────────────────────────


async def test_overlap_rules_for_part_day_and_missing_windows(async_client: httpx.AsyncClient):
    w = await _worker(async_client)
    unlim = await _plan(async_client, "UNLIM", unlimited=True)

    # No shift: first_half + second_half allowed even with null windows
    h1_ns = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-04-01",
            "end_date": "2027-04-01",
            "day_part": "first_half",
            "reason": "H1",
        },
    )
    h2_ns = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-04-01",
            "end_date": "2027-04-01",
            "day_part": "second_half",
            "reason": "H2",
        },
    )
    assert h1_ns.status_code == 201 and h2_ns.status_code == 201

    # Missing window on first_half clashes with short_leave
    clash_missing = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-04-01",
            "end_date": "2027-04-01",
            "day_part": "short_leave",
            "start_time": "16:00:00",
            "end_time": "17:00:00",
            "reason": "Clash with null window",
        },
    )
    assert clash_missing.status_code == 409 and clash_missing.json()["code"] == "LEAVE_OVERLAP"

    # Same half clashes
    clash_same = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-04-01",
            "end_date": "2027-04-01",
            "day_part": "first_half",
            "reason": "Dup H1",
        },
    )
    assert clash_same.status_code == 409 and clash_same.json()["code"] == "LEAVE_OVERLAP"

    # With shift: half + adjacent short allowed, overlapping short refused
    await _shift(async_client, "09:30:00", "18:30:00")
    assert (
        await async_client.post(
            f"{BASE}/leaves/requests",
            json={
                "worker_id": w["id"],
                "leave_plan_id": unlim["id"],
                "start_date": "2027-04-02",
                "end_date": "2027-04-02",
                "day_part": "first_half",
                "reason": "H1",
            },
        )
    ).status_code == 201
    assert (
        await async_client.post(
            f"{BASE}/leaves/requests",
            json={
                "worker_id": w["id"],
                "leave_plan_id": unlim["id"],
                "start_date": "2027-04-02",
                "end_date": "2027-04-02",
                "day_part": "short_leave",
                "start_time": "14:00:00",
                "end_time": "15:00:00",
                "reason": "Adjacent",
            },
        )
    ).status_code == 201
    clash_win = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-04-02",
            "end_date": "2027-04-02",
            "day_part": "short_leave",
            "start_time": "13:30:00",
            "end_time": "14:30:00",
            "reason": "Overlaps H1",
        },
    )
    assert clash_win.status_code == 409 and clash_win.json()["code"] == "LEAVE_OVERLAP"
    clash_short = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-04-02",
            "end_date": "2027-04-02",
            "day_part": "short_leave",
            "start_time": "14:30:00",
            "end_time": "15:30:00",
            "reason": "Overlaps short",
        },
    )
    assert clash_short.status_code == 409 and clash_short.json()["code"] == "LEAVE_OVERLAP"

    # Full day clashes with part day
    clash_full = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-04-02",
            "end_date": "2027-04-02",
            "days_count": 1,
            "reason": "Full day",
        },
    )
    assert clash_full.status_code == 409 and clash_full.json()["code"] == "LEAVE_OVERLAP"


# ── Unlimited plan, ledger, balances & import ────────────────────────────────────


async def test_unlimited_no_ledger_plan_flip_at_approval_and_zero_guard(async_client: httpx.AsyncClient, db_session):
    w = await _worker(async_client)
    unlim = await _plan(async_client, "UNLIM", unlimited=True)
    lim = await _plan(async_client, "LIM")

    # adjust-balance refuses unlimited plan
    adj = await async_client.post(
        f"{BASE}/leaves/adjust-balance",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "units_days": 5,
            "effective_date": "2026-01-01",
        },
    )
    assert adj.status_code == 422 and adj.json()["errors"][0]["field"] == "leave_plan_id"

    # Limited plan with no balance is refused on submit
    no_bal = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": lim["id"],
            "start_date": "2027-05-01",
            "end_date": "2027-05-01",
            "days_count": 1,
            "reason": "No balance",
        },
    )
    assert no_bal.status_code == 422

    # Unlimited request submits and approves with zero ledger rows
    req = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-05-02",
            "end_date": "2027-05-03",
            "days_count": 2,
            "reason": "Rest",
        },
    )
    assert req.status_code == 201
    appr = await async_client.patch(f"{BASE}/leaves/requests/{req.json()['id']}/approve?approved=true", headers=AS_APPROVER)
    assert appr.status_code == 200 and appr.json()["status"] == "approved"
    assert (await db_session.execute(select(LeaveAccrualLedger))).scalars().all() == []

    # Plan switched unlimited -> limited before approval checks balance at approval
    req2 = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-05-10",
            "end_date": "2027-05-10",
            "days_count": 1,
            "reason": "Later limited",
        },
    )
    assert req2.status_code == 201
    await async_client.patch(f"{BASE}/leave-plans/{unlim['id']}", json={"is_unlimited": False})
    denied_appr = await async_client.patch(
        f"{BASE}/leaves/requests/{req2.json()['id']}/approve?approved=true", headers=AS_APPROVER
    )
    assert denied_appr.status_code == 422

    # Plan switched limited -> unlimited before approval skips debit
    await _credit(async_client, w["id"], lim["id"], 2)
    req3 = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": lim["id"],
            "start_date": "2027-05-11",
            "end_date": "2027-05-11",
            "days_count": 1,
            "reason": "Later unlimited",
        },
    )
    assert req3.status_code == 201
    await async_client.patch(f"{BASE}/leave-plans/{lim['id']}", json={"is_unlimited": True})
    ok_appr = await async_client.patch(
        f"{BASE}/leaves/requests/{req3.json()['id']}/approve?approved=true", headers=AS_APPROVER
    )
    assert ok_appr.status_code == 200
    debits = (
        await db_session.execute(
            select(LeaveAccrualLedger).where(LeaveAccrualLedger.transaction_type == "debit_leave")
        )
    ).scalars().all()
    assert debits == []

    # Direct zero-unit ledger entry refused
    with pytest.raises(ValidationFailedError):
        await leave_service.post_ledger_transaction(
            db_session, TEST_ORG_ID, uuid.UUID(w["id"]), uuid.UUID(unlim["id"]), "adjustment", Decimal("0"), date(2027, 1, 1)
        )


async def test_leave_balance_import_refuses_unlimited_on_check_and_run(async_client: httpx.AsyncClient, db_session):
    w = await _worker(async_client)
    wcode = w["worker_code"]
    unlim = await _plan(async_client, "UNLIM", unlimited=True)
    lim = await _plan(async_client, "LIM")

    # Caught during check
    job = (
        await async_client.post("/v1/worker-imports", json={"kind": "leave_balances", "file_name": "u.csv", "total_rows": 2})
    ).json()
    chk = (
        await async_client.post(
            f"/v1/worker-imports/{job['id']}/rows",
            json={
                "rows": [
                    {"row_no": 2, "values": {"worker_code": wcode, "leave_plan_code": "UNLIM", "days": "5", "effective_date": "2026-01-01"}},
                    {"row_no": 3, "values": {"worker_code": wcode, "leave_plan_code": "LIM", "days": "5", "effective_date": "2026-01-01"}},
                ]
            },
        )
    ).json()
    assert chk["rows"][0]["action"] == "error"
    assert any(e["column"] == "leave_plan_code" for e in chk["rows"][0]["errors"])
    assert chk["rows"][1]["action"] == "create"

    # Flip LIM -> unlimited between check and run: run must also refuse with error on leave_plan_code
    await async_client.patch(f"{BASE}/leave-plans/{lim['id']}", json={"is_unlimited": True})
    run_res = await async_client.post(f"/v1/worker-imports/{job['id']}/run", json={"skip_errors": True})
    assert run_res.status_code == 200, run_res.text
    assert run_res.json()["created"] == 0
    assert (await db_session.execute(select(LeaveAccrualLedger))).scalars().all() == []
    from models.worker_import import WorkerImportRow
    row_lim = (
        await db_session.execute(
            select(WorkerImportRow).where(
                WorkerImportRow.import_id == uuid.UUID(job["id"]),
                WorkerImportRow.row_no == 3,
            )
        )
    ).scalar_one()
    await db_session.refresh(row_lim)
    assert row_lim.action == "error"
    assert any(e["column"] == "leave_plan_code" for e in row_lim.errors)


async def test_balance_summary_yearly_totals_and_single_grouped_query(async_client: httpx.AsyncClient, db_session, test_engine):
    w = await _worker(async_client)
    p1 = await _plan(async_client, "P1")
    p2 = await _plan(async_client, "P2")
    p3 = await _plan(async_client, "P3", unlimited=True)
    await _credit(async_client, w["id"], p1["id"], 10)
    await _credit(async_client, w["id"], p2["id"], 8)

    today = date.today()
    cur_year = today.year
    # Approved this year
    db_session.add_all(
        [
            LeaveRequest(
                organization_id=TEST_ORG_ID,
                worker_id=uuid.UUID(w["id"]),
                leave_plan_id=uuid.UUID(p1["id"]),
                start_date=date(cur_year, 1, 10),
                end_date=date(cur_year, 1, 11),
                days_count=Decimal("2"),
                day_part="full_day",
                reason="A",
                status="approved",
            ),
            LeaveRequest(
                organization_id=TEST_ORG_ID,
                worker_id=uuid.UUID(w["id"]),
                leave_plan_id=uuid.UUID(p1["id"]),
                start_date=date(cur_year - 1, 12, 30),
                end_date=date(cur_year, 1, 2),
                days_count=Decimal("3"),
                day_part="full_day",
                reason="Prior year start",
                status="approved",
            ),
            LeaveRequest(
                organization_id=TEST_ORG_ID,
                worker_id=uuid.UUID(w["id"]),
                leave_plan_id=uuid.UUID(p3["id"]),
                start_date=date(cur_year, 2, 1),
                end_date=date(cur_year, 2, 1),
                days_count=Decimal("0"),
                day_part="short_leave",
                start_time=time(10, 0),
                end_time=time(10, 45),
                minutes=45,
                reason="Short",
                status="approved",
            ),
            LeaveRequest(
                organization_id=TEST_ORG_ID,
                worker_id=uuid.UUID(w["id"]),
                leave_plan_id=uuid.UUID(p3["id"]),
                start_date=date(cur_year, 2, 2),
                end_date=date(cur_year, 2, 2),
                days_count=Decimal("0.5"),
                day_part="first_half",
                reason="Half",
                status="approved",
            ),
        ]
    )
    await db_session.commit()

    statements: list[str] = []

    def count_sql(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(test_engine.sync_engine, "before_cursor_execute", count_sql)
    try:
        res = await async_client.get(f"{BASE}/leaves/balances/{w['id']}")
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", count_sql)

    assert res.status_code == 200, res.text
    by_code = {b["plan_code"]: b for b in res.json()}
    assert Decimal(str(by_code["P1"]["current_balance"])) == Decimal("10")
    assert Decimal(str(by_code["P1"]["taken_this_year"])) == Decimal("2")
    assert by_code["P1"]["is_unlimited"] is False
    assert by_code["P1"]["short_leave_minutes_this_year"] == 0

    assert Decimal(str(by_code["P2"]["taken_this_year"])) == Decimal("0")

    assert Decimal(str(by_code["P3"]["current_balance"])) == Decimal("0")
    assert by_code["P3"]["is_unlimited"] is True
    assert Decimal(str(by_code["P3"]["taken_this_year"])) == Decimal("0.5")
    assert by_code["P3"]["short_leave_minutes_this_year"] == 45

    # One grouped query for ledger, one grouped query for usage (not per-plan)
    ledger_queries = [s for s in statements if "leave_accrual_ledger" in s]
    request_queries = [s for s in statements if "leave_requests" in s]
    assert len(ledger_queries) == 1
    assert len(request_queries) == 1


# ── Cancel ───────────────────────────────────────────────────────────────────────


async def test_cancel_pending_approved_started_control_down_and_scope(async_client: httpx.AsyncClient, db_session, control, identity):
    identity.timezones[TEST_ORG_ID] = "Asia/Kolkata"
    owner_user = uuid.uuid4()
    w = await _worker(async_client, user_id=str(owner_user))
    lim = await _plan(async_client, "LIM")
    unlim = await _plan(async_client, "UNLIM", unlimited=True)
    await _credit(async_client, w["id"], lim["id"], 10)

    future = (date.today() + timedelta(days=10)).isoformat()
    # 1. Pending with control request: withdraws; control down leaves it pending
    r1 = (
        await async_client.post(
            f"{BASE}/leaves/requests",
            json={
                "worker_id": w["id"],
                "leave_plan_id": lim["id"],
                "start_date": future,
                "end_date": future,
                "days_count": 1,
                "reason": "Pending",
            },
        )
    ).json()
    control.down = True
    down_res = await async_client.post(f"{BASE}/leaves/requests/{r1['id']}/cancel")
    assert down_res.status_code == 503 and down_res.json()["code"] == "APPROVALS_UNAVAILABLE"
    control.down = False
    assert (await db_session.get(LeaveRequest, uuid.UUID(r1["id"]))).status == "pending"

    c1 = await async_client.post(f"{BASE}/leaves/requests/{r1['id']}/cancel")
    assert c1.status_code == 200 and c1.json()["status"] == "cancelled"
    assert control.requests[uuid.UUID(r1["approval_request_id"])]["status"] == "cancelled"

    # Already cancelled -> 409
    assert (await async_client.post(f"{BASE}/leaves/requests/{r1['id']}/cancel")).status_code == 409

    # 2. Pending without control request skips withdraw
    r2_obj = LeaveRequest(
        organization_id=TEST_ORG_ID,
        worker_id=uuid.UUID(w["id"]),
        leave_plan_id=uuid.UUID(lim["id"]),
        start_date=date.today() + timedelta(days=12),
        end_date=date.today() + timedelta(days=12),
        days_count=Decimal("1"),
        reason="Legacy",
        status="pending",
        approval_request_id=None,
    )
    db_session.add(r2_obj)
    await db_session.commit()
    c2 = await async_client.post(f"{BASE}/leaves/requests/{r2_obj.id}/cancel")
    assert c2.status_code == 200 and c2.json()["status"] == "cancelled"

    # 3. Approved future limited leave: reverses exact debited amount
    r3 = (
        await async_client.post(
            f"{BASE}/leaves/requests",
            json={
                "worker_id": w["id"],
                "leave_plan_id": lim["id"],
                "start_date": (date.today() + timedelta(days=15)).isoformat(),
                "end_date": (date.today() + timedelta(days=16)).isoformat(),
                "days_count": 2,
                "reason": "Trip",
            },
        )
    ).json()
    await async_client.patch(f"{BASE}/leaves/requests/{r3['id']}/approve?approved=true", headers=AS_APPROVER)
    assert Decimal(str(await leave_service.get_leave_balance(db_session, TEST_ORG_ID, uuid.UUID(w["id"]), uuid.UUID(lim["id"])))) == Decimal("8")

    # Other org cannot cancel -> 404
    assert (
        await async_client.post(
            f"{BASE}/leaves/requests/{r3['id']}/cancel",
            headers={"X-Organization-Id": str(uuid.uuid4())},
        )
    ).status_code == 404

    # Another regular employee cannot cancel -> 404
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Stranger",
        permissions=frozenset({LEAVE_APPLY}),
    )
    assert (await async_client.post(f"{BASE}/leaves/requests/{r3['id']}/cancel")).status_code == 404

    # Owner can cancel their own future approved leave
    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=owner_user,
        organization_id=TEST_ORG_ID,
        user_type="employee",
        name="Owner",
        permissions=frozenset({LEAVE_APPLY}),
    )
    c3 = await async_client.post(f"{BASE}/leaves/requests/{r3['id']}/cancel")
    assert c3.status_code == 200 and c3.json()["status"] == "cancelled"
    assert Decimal(str(await leave_service.get_leave_balance(db_session, TEST_ORG_ID, uuid.UUID(w["id"]), uuid.UUID(lim["id"])))) == Decimal("10")
    reversals = (
        await db_session.execute(
            select(LeaveAccrualLedger).where(
                LeaveAccrualLedger.reference_id == r3["id"],
                LeaveAccrualLedger.transaction_type == "reversal",
            )
        )
    ).scalars().all()
    assert len(reversals) == 1 and Decimal(str(reversals[0].units_days)) == Decimal("2")

    # 4. Approved unlimited future leave cancels with no ledger row
    now_ist = local_wall_time(datetime.now(timezone.utc), zone_named("Asia/Kolkata"))
    r4 = LeaveRequest(
        organization_id=TEST_ORG_ID,
        worker_id=uuid.UUID(w["id"]),
        leave_plan_id=uuid.UUID(unlim["id"]),
        start_date=now_ist.date() + timedelta(days=2),
        end_date=now_ist.date() + timedelta(days=2),
        days_count=Decimal("1"),
        day_part="full_day",
        reason="Unlim",
        status="approved",
    )
    # 5. Approved today with start_time in the past -> LEAVE_STARTED
    r_started = LeaveRequest(
        organization_id=TEST_ORG_ID,
        worker_id=uuid.UUID(w["id"]),
        leave_plan_id=uuid.UUID(unlim["id"]),
        start_date=now_ist.date(),
        end_date=now_ist.date(),
        days_count=Decimal("0"),
        day_part="short_leave",
        start_time=time(0, 0),
        end_time=time(0, 30),
        minutes=30,
        reason="Already started",
        status="approved",
    )
    # 6. Approved today with start_time=None -> LEAVE_STARTED
    r_today_full = LeaveRequest(
        organization_id=TEST_ORG_ID,
        worker_id=uuid.UUID(w["id"]),
        leave_plan_id=uuid.UUID(unlim["id"]),
        start_date=now_ist.date(),
        end_date=now_ist.date(),
        days_count=Decimal("1"),
        day_part="full_day",
        reason="Started full",
        status="approved",
    )
    # 7. Approved today with future start_time (if not in final minute of day)
    r_today_later = None
    if now_ist.hour < 23 or now_ist.minute < 58:
        future_start = (now_ist + timedelta(minutes=2)).time().replace(microsecond=0)
        future_end = time(23, 59, 59)
        r_today_later = LeaveRequest(
            organization_id=TEST_ORG_ID,
            worker_id=uuid.UUID(w["id"]),
            leave_plan_id=uuid.UUID(unlim["id"]),
            start_date=now_ist.date(),
            end_date=now_ist.date(),
            days_count=Decimal("0"),
            day_part="short_leave",
            start_time=future_start,
            end_time=future_end,
            minutes=10,
            reason="Later today",
            status="approved",
        )
        db_session.add(r_today_later)
    # 8. Rejected -> 409
    r_rej = LeaveRequest(
        organization_id=TEST_ORG_ID,
        worker_id=uuid.UUID(w["id"]),
        leave_plan_id=uuid.UUID(unlim["id"]),
        start_date=now_ist.date() + timedelta(days=5),
        end_date=now_ist.date() + timedelta(days=5),
        days_count=Decimal("1"),
        reason="Rejected",
        status="rejected",
    )
    db_session.add_all([r4, r_started, r_today_full, r_rej])
    await db_session.commit()

    assert (await async_client.post(f"{BASE}/leaves/requests/{r4.id}/cancel")).status_code == 200
    assert (
        await db_session.execute(
            select(LeaveAccrualLedger).where(LeaveAccrualLedger.reference_id == str(r4.id))
        )
    ).scalars().all() == []

    st1 = await async_client.post(f"{BASE}/leaves/requests/{r_started.id}/cancel")
    assert st1.status_code == 409 and st1.json()["code"] == "LEAVE_STARTED"
    st2 = await async_client.post(f"{BASE}/leaves/requests/{r_today_full.id}/cancel")
    assert st2.status_code == 409 and st2.json()["code"] == "LEAVE_STARTED"
    if r_today_later is not None:
        assert (await async_client.post(f"{BASE}/leaves/requests/{r_today_later.id}/cancel")).status_code == 200
    assert (await async_client.post(f"{BASE}/leaves/requests/{r_rej.id}/cancel")).status_code == 409


# ── Approval titles, context & notices ───────────────────────────────────────────


async def test_control_titles_month_totals_length_limit_and_notices(async_client: httpx.AsyncClient, db_session, control, notices):
    u = uuid.uuid4()
    w = await _worker(async_client, first_name="Ravi", last_name="Kumar", user_id=str(u))
    w_long = await _worker(async_client, first_name="A" * 100, last_name="B" * 100)
    from models.worker import Worker
    w_long_obj = await db_session.get(Worker, uuid.UUID(w_long["id"]))
    w_long_obj.first_name = "A" * 140
    w_long_obj.last_name = "B" * 140
    await db_session.commit()
    unlim = await _plan(async_client, "UNLIM", unlimited=True)
    await _shift(async_client, "09:30:00", "18:30:00")

    # Seed approved leave in June 2027: 3 days + 80 min
    db_session.add_all(
        [
            LeaveRequest(
                organization_id=TEST_ORG_ID,
                worker_id=uuid.UUID(w["id"]),
                leave_plan_id=uuid.UUID(unlim["id"]),
                start_date=date(2027, 6, 1),
                end_date=date(2027, 6, 3),
                days_count=Decimal("3"),
                day_part="full_day",
                reason="Prior",
                status="approved",
            ),
            LeaveRequest(
                organization_id=TEST_ORG_ID,
                worker_id=uuid.UUID(w["id"]),
                leave_plan_id=uuid.UUID(unlim["id"]),
                start_date=date(2027, 6, 4),
                end_date=date(2027, 6, 4),
                days_count=Decimal("0"),
                day_part="short_leave",
                start_time=time(10, 0),
                end_time=time(11, 20),
                minutes=80,
                reason="Prior short",
                status="approved",
            ),
        ]
    )
    await db_session.commit()

    # Half day in June 2027 appends month summary
    h = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-06-10",
            "end_date": "2027-06-10",
            "day_part": "first_half",
            "reason": "Morning",
        },
    )
    assert h.status_code == 201
    raised_h = control.raised[-1]
    assert raised_h["title"] == "Leave: Ravi Kumar, first half of 2027-06-10 (this month: 3 days, 80 min)"
    assert raised_h["context"]["day_part"] == "first_half"
    assert raised_h["context"]["start_time"] == "09:30"
    assert raised_h["context"]["end_time"] == "14:00"
    assert raised_h["context"]["minutes"] is None

    # Short leave in July 2027 omits empty month summary
    s = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-07-05",
            "end_date": "2027-07-05",
            "day_part": "short_leave",
            "start_time": "15:00:00",
            "end_time": "15:45:00",
            "reason": "Dentist",
        },
    )
    assert s.status_code == 201
    raised_s = control.raised[-1]
    assert raised_s["title"] == "Leave: Ravi Kumar, 15:00 to 15:45 (45 min) on 2027-07-05"
    assert raised_s["context"]["day_part"] == "short_leave"
    assert raised_s["context"]["minutes"] == 45

    # Long worker name stays inside 255 characters
    rl = await async_client.post(
        f"{BASE}/leaves/requests",
        json={
            "worker_id": w_long["id"],
            "leave_plan_id": unlim["id"],
            "start_date": "2027-07-05",
            "end_date": "2027-07-05",
            "days_count": 1,
            "reason": "Long",
        },
    )
    assert rl.status_code == 201
    assert len(control.raised[-1]["title"]) <= 255

    # Notices URL and body
    assert people_notices.LEAVE_URL == "/people/leaves"
    await async_client.patch(f"{BASE}/leaves/requests/{h.json()['id']}/approve?approved=true", headers=AS_APPROVER)
    await async_client.patch(f"{BASE}/leaves/requests/{s.json()['id']}/approve?approved=true", headers=AS_APPROVER)
    assert notices[0]["action_url"] == "/people/leaves"
    assert "first half" in notices[0]["body"].lower()
    assert "15:00 to 15:45" in notices[1]["body"]


# ── Attendance lateness & recompute on approval ──────────────────────────────────


async def test_lateness_chaining_full_day_and_recompute_on_approval(async_client: httpx.AsyncClient, db_session, identity):
    identity.timezones[TEST_ORG_ID] = "Asia/Kolkata"
    w = await _worker(async_client)
    unlim = await _plan(async_client, "UNLIM", unlimited=True)
    await _shift(async_client, "09:30:00", "18:30:00", grace=15)

    # Clock in at 11:10 IST (05:40 UTC) on 2027-08-02 -> initially 100 min late
    c1 = await async_client.post(
        f"{BASE}/attendance/clock-in",
        json={"worker_id": w["id"], "clock_in_time": "2027-08-02T05:40:00Z"},
    )
    assert c1.status_code == 200
    assert (c1.json()["is_late"], c1.json()["late_minutes"]) == (True, 100)

    # Manual row on same worker/day (different date) stays untouched when approved
    await async_client.post(
        f"{BASE}/attendance/record",
        json={"worker_id": w["id"], "work_date": "2027-08-03", "clock_in_time": "2027-08-03T06:00:00Z"},
    )
    manual_row = (
        await db_session.execute(
            select(DailyAttendance).where(DailyAttendance.work_date == date(2027, 8, 3))
        )
    ).scalar_one()
    manual_row.is_late = True
    manual_row.late_minutes = 120
    await db_session.commit()

    # Chain two adjacent short leaves covering 09:30-10:15 and 10:15-11:00
    sl1 = (
        await async_client.post(
            f"{BASE}/leaves/requests",
            json={
                "worker_id": w["id"],
                "leave_plan_id": unlim["id"],
                "start_date": "2027-08-02",
                "end_date": "2027-08-02",
                "day_part": "short_leave",
                "start_time": "09:30:00",
                "end_time": "10:15:00",
                "reason": "Part 1",
            },
        )
    ).json()
    sl2 = (
        await async_client.post(
            f"{BASE}/leaves/requests",
            json={
                "worker_id": w["id"],
                "leave_plan_id": unlim["id"],
                "start_date": "2027-08-02",
                "end_date": "2027-08-02",
                "day_part": "short_leave",
                "start_time": "10:15:00",
                "end_time": "11:00:00",
                "reason": "Part 2",
            },
        )
    ).json()
    await async_client.patch(f"{BASE}/leaves/requests/{sl1['id']}/approve?approved=true", headers=AS_APPROVER)
    # After only 09:30-10:15, expected start is 10:15 -> 11:10 is 55 min late
    att_mid = (await db_session.execute(select(DailyAttendance).where(DailyAttendance.work_date == date(2027, 8, 2)))).scalar_one()
    await db_session.refresh(att_mid)
    assert (att_mid.is_late, att_mid.late_minutes) == (True, 55)

    # After 10:15-11:00 is approved, chain moves expected start to 11:00 -> 11:10 is within 15m grace -> on time!
    await async_client.patch(f"{BASE}/leaves/requests/{sl2['id']}/approve?approved=true", headers=AS_APPROVER)
    await db_session.refresh(att_mid)
    assert (att_mid.is_late, att_mid.late_minutes) == (False, 0)

    # Full day approval over 2027-08-03 does NOT touch source="manual"
    full = (
        await async_client.post(
            f"{BASE}/leaves/requests",
            json={
                "worker_id": w["id"],
                "leave_plan_id": unlim["id"],
                "start_date": "2027-08-03",
                "end_date": "2027-08-03",
                "days_count": 1,
                "reason": "Full day",
            },
        )
    ).json()
    await async_client.patch(f"{BASE}/leaves/requests/{full['id']}/approve?approved=true", headers=AS_APPROVER)
    await db_session.refresh(manual_row)
    assert (manual_row.is_late, manual_row.late_minutes) == (True, 120)

    # Full day covering a new app clock-in -> never late
    c_full = await async_client.post(
        f"{BASE}/attendance/clock-in",
        json={"worker_id": w["id"], "clock_in_time": "2027-08-03T07:00:00Z"},
    )
    assert c_full.status_code == 200
    assert (c_full.json()["is_late"], c_full.json()["late_minutes"]) == (False, 0)


async def test_legacy_one_day_partial_full_day_leave_does_not_excuse_lateness(
    async_client: httpx.AsyncClient, db_session, identity
):
    identity.timezones[TEST_ORG_ID] = "Asia/Kolkata"
    w = await _worker(async_client)
    unlim = await _plan(async_client, "UNLIM", unlimited=True)
    await _shift(async_client, "09:30:00", "18:30:00", grace=15)

    # Legacy one-day request: day_part='full_day', start_date == end_date, days_count < 1, no window
    db_session.add(
        LeaveRequest(
            organization_id=TEST_ORG_ID,
            worker_id=uuid.UUID(w["id"]),
            leave_plan_id=uuid.UUID(unlim["id"]),
            start_date=date(2027, 8, 4),
            end_date=date(2027, 8, 4),
            days_count=Decimal("0.5"),
            day_part="full_day",
            start_time=None,
            end_time=None,
            reason="Legacy half day",
            status="approved",
        )
    )
    await db_session.commit()

    # Clock in at 11:00 IST (05:30 UTC) -> 90 min past 09:30 shift start (not excused)
    res = await async_client.post(
        f"{BASE}/attendance/clock-in",
        json={"worker_id": w["id"], "clock_in_time": "2027-08-04T05:30:00Z"},
    )
    assert res.status_code == 200, res.text
    assert (res.json()["is_late"], res.json()["late_minutes"]) == (True, 90)
    assert leave_service.is_half_day_request("full_day", date(2027, 8, 4), date(2027, 8, 4), Decimal("0.5")) is True


# ── Payroll, attendance import, summaries, internal feed ─────────────────────────


async def test_payroll_absent_days_with_full_half_legacy_both_halves_and_short(async_client: httpx.AsyncClient, db_session):
    w = await _worker(async_client)
    unlim = await _plan(async_client, "UNLIM", unlimited=True)
    # Leave types are unpaid unless HR says otherwise; this one is paid, so approved leave covers an absence.
    (await db_session.get(LeavePlan, uuid.UUID(unlim["id"]))).is_paid = True
    await db_session.commit()
    await async_client.post(
        f"{BASE}/salary-structures",
        json={
            "worker_id": w["id"],
            "currency": "INR",
            "basic_salary": 30000,
            "gross_monthly": 30000,
            "annual_ctc": 360000,
            "effective_from": "2024-01-01",
            "is_current": True,
        },
    )

    # 5 absent days in 2026-04:
    # day 1: approved full_day -> 0 unpaid
    # day 2: approved first_half -> 0.5 unpaid
    # day 3: legacy one-day 0.5 (day_part='full_day', days_count=0.5) -> 0.5 unpaid
    # day 4: both halves -> 0 unpaid
    # day 5: short_leave -> 1 unpaid
    # Total unpaid = 0 + 0.5 + 0.5 + 0 + 1 = 2.0
    for d in range(1, 6):
        db_session.add(
            DailyAttendance(
                organization_id=TEST_ORG_ID,
                worker_id=uuid.UUID(w["id"]),
                work_date=date(2026, 4, d),
                status="absent",
            )
        )
    db_session.add_all(
        [
            LeaveRequest(organization_id=TEST_ORG_ID, worker_id=uuid.UUID(w["id"]), leave_plan_id=uuid.UUID(unlim["id"]),
                         start_date=date(2026, 4, 1), end_date=date(2026, 4, 1), days_count=Decimal("1"), day_part="full_day", reason="f", status="approved"),
            LeaveRequest(organization_id=TEST_ORG_ID, worker_id=uuid.UUID(w["id"]), leave_plan_id=uuid.UUID(unlim["id"]),
                         start_date=date(2026, 4, 2), end_date=date(2026, 4, 2), days_count=Decimal("0.5"), day_part="first_half", reason="h1", status="approved"),
            LeaveRequest(organization_id=TEST_ORG_ID, worker_id=uuid.UUID(w["id"]), leave_plan_id=uuid.UUID(unlim["id"]),
                         start_date=date(2026, 4, 3), end_date=date(2026, 4, 3), days_count=Decimal("0.5"), day_part="full_day", reason="legacy", status="approved"),
            LeaveRequest(organization_id=TEST_ORG_ID, worker_id=uuid.UUID(w["id"]), leave_plan_id=uuid.UUID(unlim["id"]),
                         start_date=date(2026, 4, 4), end_date=date(2026, 4, 4), days_count=Decimal("0.5"), day_part="first_half", reason="bh1", status="approved"),
            LeaveRequest(organization_id=TEST_ORG_ID, worker_id=uuid.UUID(w["id"]), leave_plan_id=uuid.UUID(unlim["id"]),
                         start_date=date(2026, 4, 4), end_date=date(2026, 4, 4), days_count=Decimal("0.5"), day_part="second_half", reason="bh2", status="approved"),
            LeaveRequest(organization_id=TEST_ORG_ID, worker_id=uuid.UUID(w["id"]), leave_plan_id=uuid.UUID(unlim["id"]),
                         start_date=date(2026, 4, 5), end_date=date(2026, 4, 5), days_count=Decimal("0"), day_part="short_leave",
                         start_time=time(10, 0), end_time=time(11, 0), minutes=60, reason="sl", status="approved"),
        ]
    )
    await db_session.commit()

    run = await async_client.post(f"{BASE}/payroll/runs", json={"year": 2026, "month": 4})
    assert run.status_code == 201, run.text
    slip = run.json()["payslips"][0]
    assert Decimal(str(slip["unpaid_days"])) == Decimal("2.00")
    assert Decimal(str(slip["payable_days"])) == Decimal("28.00")


async def test_import_protection_summaries_and_internal_absences_feed(async_client: httpx.AsyncClient, db_session):
    u1, u2, u3, u4 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    w1 = await _worker(async_client, user_id=str(u1))
    w2 = await _worker(async_client, user_id=str(u2))
    w3 = await _worker(async_client, user_id=str(u3))
    w4 = await _worker(async_client, user_id=str(u4))
    unlim = await _plan(async_client, "UNLIM", unlimited=True)
    today = date(2026, 11, 10)

    db_session.add_all(
        [
            LeaveRequest(organization_id=TEST_ORG_ID, worker_id=uuid.UUID(w1["id"]), leave_plan_id=uuid.UUID(unlim["id"]),
                         start_date=today, end_date=today, days_count=Decimal("1"), day_part="full_day", reason="f", status="approved"),
            LeaveRequest(organization_id=TEST_ORG_ID, worker_id=uuid.UUID(w2["id"]), leave_plan_id=uuid.UUID(unlim["id"]),
                         start_date=today, end_date=today, days_count=Decimal("0.5"), day_part="first_half", reason="h", status="approved"),
            LeaveRequest(organization_id=TEST_ORG_ID, worker_id=uuid.UUID(w3["id"]), leave_plan_id=uuid.UUID(unlim["id"]),
                         start_date=today, end_date=today, days_count=Decimal("0.5"), day_part="full_day", reason="legacy", status="approved"),
            LeaveRequest(organization_id=TEST_ORG_ID, worker_id=uuid.UUID(w4["id"]), leave_plan_id=uuid.UUID(unlim["id"]),
                         start_date=today, end_date=today, days_count=Decimal("0"), day_part="short_leave",
                         start_time=time(10, 0), end_time=time(11, 0), minutes=60, reason="s", status="approved"),
            LeaveRequest(organization_id=TEST_ORG_ID, worker_id=uuid.UUID(w4["id"]), leave_plan_id=uuid.UUID(unlim["id"]),
                         start_date=today + timedelta(days=2), end_date=today + timedelta(days=2), days_count=Decimal("0"),
                         day_part="short_leave", start_time=time(10, 0), end_time=time(10, 30), minutes=30, reason="ps", status="pending"),
        ]
    )
    await db_session.commit()

    # Attendance import protects only full_day (w1 and legacy full_day w3, NOT first_half w2 or short_leave w4)
    protected = await _load_approved_leave_days(
        db_session,
        TEST_ORG_ID,
        [uuid.UUID(w["id"]) for w in (w1, w2, w3, w4)],
        date(2026, 11, 1),
        date(2026, 11, 30),
    )
    assert (uuid.UUID(w1["id"]), today) in protected
    assert (uuid.UUID(w3["id"]), today) in protected
    assert (uuid.UUID(w2["id"]), today) not in protected
    assert (uuid.UUID(w4["id"]), today) not in protected

    # Summaries exclude short_leave from on_leave_today and starting_next_7_days, keep pending
    all_scope = WorkerScope(everyone=True, unit_ids=frozenset(), own_user_id=None)
    wf = await summary_service.workforce(db_session, TEST_ORG_ID, all_scope, None, all_scope, 1, today=today)
    assert wf.leave.on_leave_today == 3
    assert wf.leave.starting_next_7_days == 0
    assert wf.leave.pending_requests == 1

    bs = await business_summary.people_summary(db_session, TEST_ORG_ID, date(2026, 11, 1), date(2026, 11, 30), today=today)
    assert bs.on_leave_today == 3

    # Internal absences feed
    feed = await async_client.get(
        f"{BASE}/internal/absences",
        params={"organization_id": str(TEST_ORG_ID), "from": "2026-11-01", "to": "2026-11-30"},
    )
    assert feed.status_code == 200, feed.text
    by_user = {r["user_id"]: r for r in feed.json()["data"]}
    assert (by_user[str(u1)]["half_day"], by_user[str(u1)]["minutes"]) == (False, None)
    assert (by_user[str(u2)]["half_day"], by_user[str(u2)]["minutes"]) == (True, None)
    assert (by_user[str(u3)]["half_day"], by_user[str(u3)]["minutes"]) == (True, None)
    assert (by_user[str(u4)]["half_day"], by_user[str(u4)]["minutes"]) == (False, 60)
