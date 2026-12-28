"""Service-level tests for Part 1 payroll review behaviour."""

from datetime import date, datetime, time, timezone
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import select, update

from exceptions import ConflictError, WorkerNotFoundError
from models.absence import LeavePlan, LeaveRequest
from models.attendance import AttendanceRegularization, DailyAttendance, WorkShift
from models.payroll import (
    LatePermission,
    PayrollPolicy,
    PayrollRun,
    ReimbursementClaim,
)
from models.platform import Outbox
from models.progression import BonusDisbursement
from models.worker import Worker
from schemas.payroll import PayrollRunCreate, SalaryStructureCreate
from services.attendance_service import approve_regularization
from services.payroll_service import (
    add_adjustment,
    approve_payroll_run,
    calculate_payroll_run,
    create_salary_structure,
    disburse_payroll_run,
    get_payroll_run,
    recalculate_payroll_run,
    recalculate_worker,
    remove_adjustment,
    reopen_payroll_run,
    set_day_decision,
)
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

OTHER_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2bbb")
EXPECTED_OUTBOX_KEYS = {
    "run_id",
    "organization_id",
    "payroll_code",
    "year",
    "month",
    "disbursed_date",
    "total_gross",
    "reimbursements_by_category",
    "total_bonus",
    "total_pf",
    "total_pt",
    "total_tds",
    "total_net",
    "workers_count",
}


async def _make_worker(
    session,
    email: str,
    *,
    org_id: uuid.UUID = TEST_ORG_ID,
    unit_id: uuid.UUID | None = None,
    status: str = "active",
    joined: date = date(2025, 1, 1),
    last_working_date: date | None = None,
) -> Worker:
    worker = Worker(
        organization_id=org_id,
        worker_code=f"EMP-{uuid.uuid4().hex[:6].upper()}",
        first_name="Test",
        last_name=email.split("@")[0],
        work_email=email,
        designation="Engineer",
        employment_type="full_time",
        unit_id=unit_id,
        status=status,
        date_of_joining=joined,
        last_working_date=last_working_date,
    )
    session.add(worker)
    await session.flush()
    return worker


async def _give_salary(
    session,
    worker: Worker,
    *,
    basic: str = "30000.00",
    hra: str = "0.00",
    special: str = "0.00",
    pf: str = "1800.00",
    pt: str = "200.00",
    tds: str = "1000.00",
    currency: str = "INR",
    effective_from: date = date(2025, 1, 1),
) -> None:
    gross = Decimal(basic) + Decimal(hra) + Decimal(special)
    await create_salary_structure(
        session,
        worker.organization_id,
        SalaryStructureCreate(
            worker_id=worker.id,
            currency=currency,
            basic_salary=Decimal(basic),
            hra=Decimal(hra),
            special_allowance=Decimal(special),
            pf_deduction=Decimal(pf),
            pt_deduction=Decimal(pt),
            tds_tax=Decimal(tds),
            gross_monthly=gross,
            annual_ctc=gross * 12,
            effective_from=effective_from,
            is_current=True,
        ),
    )


def _assert_balanced(run: PayrollRun) -> None:
    for slip in run.payslips:
        assert slip.gross_earned - slip.total_deductions == slip.net_payable
        assert slip.net_payable >= Decimal("0.00")


async def test_recalculation_keeps_decisions_adjustments_and_payslip_ids(db_session, identity):
    w1 = await _make_worker(db_session, "keep1@example.com")
    w2 = await _make_worker(db_session, "leave2@example.com")
    await _give_salary(db_session, w1)
    await _give_salary(db_session, w2)

    db_session.add(
        PayrollPolicy(
            organization_id=TEST_ORG_ID,
            late_method="fixed",
            fixed_amount_per_late=Decimal("250.00"),
            free_lates_per_month=0,
        )
    )
    db_session.add(
        DailyAttendance(
            organization_id=TEST_ORG_ID,
            worker_id=w1.id,
            work_date=date(2026, 10, 5),
            status="present",
            clock_in_time=datetime(2026, 10, 5, 4, 30, tzinfo=timezone.utc),
            is_late=True,
            late_minutes=30,
        )
    )
    await db_session.commit()

    run = await calculate_payroll_run(
        db_session, TEST_ORG_ID, TEST_USER_ID, PayrollRunCreate(year=2026, month=10), identity=identity
    )
    original_ids = {s.worker_id: s.id for s in run.payslips}
    assert set(original_ids) == {w1.id, w2.id}
    slip_w1_initial = next(s for s in run.payslips if s.worker_id == w1.id)
    assert slip_w1_initial.late_deduction == Decimal("250.00")

    # Allow the late via day decision and add an earning + deduction adjustment
    await set_day_decision(
        db_session,
        TEST_ORG_ID,
        run.id,
        w1.id,
        date(2026, 10, 5),
        TEST_USER_ID,
        late_decision="allowed",
        reason="Traffic jam",
        identity=identity,
    )
    adj_earn = await add_adjustment(
        db_session,
        TEST_ORG_ID,
        run.id,
        w1.id,
        TEST_USER_ID,
        kind="earning",
        label="Arrears",
        amount=Decimal("500.00"),
        identity=identity,
    )
    await add_adjustment(
        db_session,
        TEST_ORG_ID,
        run.id,
        w1.id,
        TEST_USER_ID,
        kind="deduction",
        label="Uniform",
        amount=Decimal("100.00"),
        identity=identity,
    )

    # Make w2 unpayable and add a newly payable w3
    w2.status = "exited"
    w2.last_working_date = date(2026, 9, 15)
    w3 = await _make_worker(db_session, "new3@example.com")
    await _give_salary(db_session, w3)
    await db_session.commit()

    recalc = await recalculate_payroll_run(db_session, TEST_ORG_ID, run.id, identity=identity)
    by_worker = {s.worker_id: s for s in recalc.payslips}
    assert set(by_worker) == {w1.id, w3.id}
    assert by_worker[w1.id].id == original_ids[w1.id]
    assert by_worker[w1.id].late_deduction == Decimal("0.00")
    assert by_worker[w1.id].adjustment_earnings == Decimal("500.00")
    assert by_worker[w1.id].adjustment_deductions == Decimal("100.00")
    # w1 gross: 30000 + 500 - 100 = 30400; deductions: 3000; net: 27400
    assert by_worker[w1.id].gross_earned == Decimal("30400.00")
    assert by_worker[w1.id].total_deductions == Decimal("3000.00")
    assert by_worker[w1.id].net_payable == Decimal("27400.00")
    assert recalc.total_workers == 2
    _assert_balanced(recalc)

    # Removing an adjustment recalculates cleanly
    updated = await remove_adjustment(db_session, TEST_ORG_ID, run.id, w1.id, adj_earn.id, identity=identity)
    assert updated.adjustment_earnings == Decimal("0.00")
    assert updated.gross_earned == Decimal("29900.00")
    assert updated.gross_earned - updated.total_deductions == updated.net_payable


async def test_bonus_approved_after_calculate_is_not_marked_paid(db_session):
    w = await _make_worker(db_session, "bonus@example.com")
    await _give_salary(db_session, w)

    b_before = BonusDisbursement(
        organization_id=TEST_ORG_ID,
        worker_id=w.id,
        amount=Decimal("2000.00"),
        currency="INR",
        payout_month="2026-10",
        reason="Early bonus",
        status="approved",
    )
    db_session.add(b_before)
    await db_session.commit()

    run = await calculate_payroll_run(db_session, TEST_ORG_ID, TEST_USER_ID, PayrollRunCreate(year=2026, month=10))
    await db_session.refresh(b_before)
    assert b_before.payroll_run_id == run.id

    # Bonus approved AFTER calculating
    b_after = BonusDisbursement(
        organization_id=TEST_ORG_ID,
        worker_id=w.id,
        amount=Decimal("1500.00"),
        currency="INR",
        payout_month="2026-10",
        reason="Late bonus",
        status="approved",
    )
    db_session.add(b_after)
    await db_session.commit()

    await approve_payroll_run(db_session, TEST_ORG_ID, run.id, TEST_USER_ID)
    disbursed = await disburse_payroll_run(db_session, TEST_ORG_ID, run.id)
    await db_session.commit()

    await db_session.refresh(b_before)
    await db_session.refresh(b_after)
    assert b_before.status == "paid"
    assert b_after.status == "approved"
    assert b_after.payroll_run_id is None
    _assert_balanced(disbursed)

    outbox = (
        await db_session.execute(select(Outbox).where(Outbox.aggregate_id == run.id))
    ).scalar_one()
    assert set(outbox.payload.keys()) == EXPECTED_OUTBOX_KEYS


async def test_claims_released_and_relinked_on_recalculation(db_session):
    w = await _make_worker(db_session, "claims@example.com")
    await _give_salary(db_session, w)

    c1 = ReimbursementClaim(
        organization_id=TEST_ORG_ID,
        worker_id=w.id,
        claim_code="EXP-T1",
        category="travel",
        amount=Decimal("300.00"),
        currency="INR",
        spent_date=date(2026, 10, 2),
        description="Cab",
        status="approved",
    )
    db_session.add(c1)
    await db_session.commit()

    run = await calculate_payroll_run(db_session, TEST_ORG_ID, TEST_USER_ID, PayrollRunCreate(year=2026, month=10))
    await db_session.refresh(c1)
    assert c1.settled_in_payroll_run_id == run.id
    assert run.payslips[0].reimbursements_pay == Decimal("300.00")

    # Add a new approved claim c2 before recalculating
    c2 = ReimbursementClaim(
        organization_id=TEST_ORG_ID,
        worker_id=w.id,
        claim_code="EXP-T2",
        category="food",
        amount=Decimal("450.00"),
        currency="INR",
        spent_date=date(2026, 10, 3),
        description="Lunch",
        status="approved",
    )
    db_session.add(c2)
    await db_session.commit()

    recalc = await recalculate_payroll_run(db_session, TEST_ORG_ID, run.id)
    await db_session.refresh(c1)
    await db_session.refresh(c2)
    assert c1.settled_in_payroll_run_id == run.id
    assert c2.settled_in_payroll_run_id == run.id
    assert recalc.payslips[0].reimbursements_pay == Decimal("750.00")

    # Now mark c1 currency changed so it is released and NOT relinked
    c1.currency = "USD"
    await db_session.commit()
    recalc2 = await recalculate_payroll_run(db_session, TEST_ORG_ID, run.id)
    await db_session.refresh(c1)
    await db_session.refresh(c2)
    assert c1.settled_in_payroll_run_id is None
    assert c2.settled_in_payroll_run_id == run.id
    assert recalc2.payslips[0].reimbursements_pay == Decimal("450.00")
    _assert_balanced(recalc2)


async def test_run_state_transitions_and_legacy_recalculation_guard(db_session):
    w = await _make_worker(db_session, "state@example.com")
    await _give_salary(db_session, w)
    await db_session.commit()

    run = await calculate_payroll_run(db_session, TEST_ORG_ID, TEST_USER_ID, PayrollRunCreate(year=2026, month=10))
    assert run.calculated_at is not None

    # Disbursing from calculated is refused
    with pytest.raises(ConflictError):
        await disburse_payroll_run(db_session, TEST_ORG_ID, run.id)

    # Reopening from calculated is refused
    with pytest.raises(ConflictError):
        await reopen_payroll_run(db_session, TEST_ORG_ID, run.id)

    # Legacy run (calculated_at=None) must be recalculated before approval
    run.calculated_at = None
    await db_session.flush()
    with pytest.raises(ConflictError) as exc_info:
        await approve_payroll_run(db_session, TEST_ORG_ID, run.id, TEST_USER_ID)
    assert exc_info.value.detail["code"] == "RECALCULATION_REQUIRED"

    await recalculate_payroll_run(db_session, TEST_ORG_ID, run.id)
    # Same user who calculated may approve (Q5)
    approved = await approve_payroll_run(db_session, TEST_ORG_ID, run.id, TEST_USER_ID)
    assert approved.status == "approved"
    assert approved.approved_by == TEST_USER_ID
    assert approved.approved_at is not None

    # Changes are refused while approved
    with pytest.raises(ConflictError):
        await recalculate_payroll_run(db_session, TEST_ORG_ID, run.id)
    with pytest.raises(ConflictError):
        await recalculate_worker(db_session, TEST_ORG_ID, run.id, w.id)
    with pytest.raises(ConflictError):
        await set_day_decision(db_session, TEST_ORG_ID, run.id, w.id, date(2026, 10, 1), TEST_USER_ID, leave_paid=True)
    with pytest.raises(ConflictError):
        await add_adjustment(db_session, TEST_ORG_ID, run.id, w.id, TEST_USER_ID, kind="earning", label="X", amount=10)

    # Reopen -> calculated -> approve -> disburse
    reopened = await reopen_payroll_run(db_session, TEST_ORG_ID, run.id)
    assert reopened.status == "calculated"
    assert reopened.approved_by is None
    assert reopened.approved_at is None

    await approve_payroll_run(db_session, TEST_ORG_ID, run.id, TEST_USER_ID)
    disbursed = await disburse_payroll_run(db_session, TEST_ORG_ID, run.id)
    assert disbursed.status == "disbursed"

    # Nothing allowed after disbursement
    with pytest.raises(ConflictError):
        await reopen_payroll_run(db_session, TEST_ORG_ID, run.id)
    with pytest.raises(ConflictError):
        await disburse_payroll_run(db_session, TEST_ORG_ID, run.id)


async def test_leave_unpaid_by_default_and_paid_by_plan_or_day(db_session):
    w = await _make_worker(db_session, "leavepay@example.com")
    await _give_salary(db_session, w, basic="31000.00", pf="0", pt="0", tds="0")

    unpaid_plan = LeavePlan(organization_id=TEST_ORG_ID, code="UL", name="Casual", is_paid=False)
    paid_plan = LeavePlan(organization_id=TEST_ORG_ID, code="PL", name="Annual", is_paid=True)
    db_session.add_all([unpaid_plan, paid_plan])
    await db_session.flush()

    assert unpaid_plan.is_paid is False
    # 2026-10-01 (Thu) unpaid leave, 2026-10-02 (Fri) paid leave
    db_session.add_all([
        LeaveRequest(
            organization_id=TEST_ORG_ID, worker_id=w.id, leave_plan_id=unpaid_plan.id,
            start_date=date(2026, 10, 1), end_date=date(2026, 10, 1),
            days_count=Decimal("1"), day_part="full_day", reason="r", status="approved",
        ),
        LeaveRequest(
            organization_id=TEST_ORG_ID, worker_id=w.id, leave_plan_id=paid_plan.id,
            start_date=date(2026, 10, 2), end_date=date(2026, 10, 2),
            days_count=Decimal("1"), day_part="full_day", reason="r", status="approved",
        ),
    ])
    await db_session.commit()

    run = await calculate_payroll_run(db_session, TEST_ORG_ID, TEST_USER_ID, PayrollRunCreate(year=2026, month=10))
    slip = run.payslips[0]
    assert slip.unpaid_leave_days == Decimal("1.00")
    assert slip.payable_days == Decimal("30.00")
    assert slip.basic_earned == Decimal("30000.00")
    _assert_balanced(run)

    # Override day 1 to paid
    updated = await set_day_decision(
        db_session, TEST_ORG_ID, run.id, w.id, date(2026, 10, 1), TEST_USER_ID, leave_paid=True, reason="Exception"
    )
    assert updated.unpaid_leave_days == Decimal("0.00")
    assert updated.payable_days == Decimal("31.00")
    assert updated.basic_earned == Decimal("31000.00")

    # Setting late_decision with leave_paid omitted keeps leave_paid=True
    updated2 = await set_day_decision(
        db_session, TEST_ORG_ID, run.id, w.id, date(2026, 10, 1), TEST_USER_ID, late_decision="allowed"
    )
    assert updated2.unpaid_leave_days == Decimal("0.00")

    # Sending leave_paid=None clears it back to plan default (unpaid)
    updated3 = await set_day_decision(
        db_session, TEST_ORG_ID, run.id, w.id, date(2026, 10, 1), TEST_USER_ID, leave_paid=None
    )
    assert updated3.unpaid_leave_days == Decimal("1.00")
    assert updated3.gross_earned - updated3.total_deductions == updated3.net_payable


async def test_two_organizations_kept_apart(db_session):
    unit_shared = uuid.uuid4()
    w_a = await _make_worker(db_session, "a@orga.com", org_id=TEST_ORG_ID, unit_id=unit_shared)
    w_b = await _make_worker(db_session, "b@orgb.com", org_id=OTHER_ORG_ID, unit_id=unit_shared)
    await _give_salary(db_session, w_a)
    await _give_salary(db_session, w_b)

    # Permission in org B must never affect org A even with same unit_id
    db_session.add(
        LatePermission(
            organization_id=OTHER_ORG_ID,
            scope="unit",
            unit_id=unit_shared,
            start_date=date(2026, 10, 1),
            end_date=date(2026, 10, 31),
            reason="Org B only",
        )
    )
    db_session.add(
        PayrollPolicy(organization_id=TEST_ORG_ID, late_method="fixed", fixed_amount_per_late=Decimal("100.00"))
    )
    db_session.add(
        DailyAttendance(
            organization_id=TEST_ORG_ID, worker_id=w_a.id, work_date=date(2026, 10, 5), status="present", is_late=True, late_minutes=20
        )
    )
    await db_session.commit()

    run_a = await calculate_payroll_run(db_session, TEST_ORG_ID, TEST_USER_ID, PayrollRunCreate(year=2026, month=10))
    run_b = await calculate_payroll_run(db_session, OTHER_ORG_ID, TEST_USER_ID, PayrollRunCreate(year=2026, month=10))

    assert [s.worker_id for s in run_a.payslips] == [w_a.id]
    assert run_a.payslips[0].late_count == 1
    assert run_a.payslips[0].late_deduction == Decimal("100.00")
    assert [s.worker_id for s in run_b.payslips] == [w_b.id]

    # Cross-org calls are rejected
    with pytest.raises(WorkerNotFoundError):
        await recalculate_payroll_run(db_session, OTHER_ORG_ID, run_a.id)
    with pytest.raises(WorkerNotFoundError):
        await recalculate_worker(db_session, OTHER_ORG_ID, run_a.id, w_a.id)
    with pytest.raises(WorkerNotFoundError):
        await approve_payroll_run(db_session, OTHER_ORG_ID, run_a.id, TEST_USER_ID)
    with pytest.raises(WorkerNotFoundError):
        await disburse_payroll_run(db_session, OTHER_ORG_ID, run_a.id)
    with pytest.raises(WorkerNotFoundError):
        await set_day_decision(db_session, TEST_ORG_ID, run_a.id, w_b.id, date(2026, 10, 5), TEST_USER_ID, late_decision="allowed")
    with pytest.raises(WorkerNotFoundError):
        await add_adjustment(db_session, TEST_ORG_ID, run_a.id, w_b.id, TEST_USER_ID, kind="earning", label="X", amount=10)

    adj_a = await add_adjustment(
        db_session, TEST_ORG_ID, run_a.id, w_a.id, TEST_USER_ID, kind="earning", label="Bonus", amount=100
    )
    with pytest.raises(WorkerNotFoundError):
        await remove_adjustment(db_session, OTHER_ORG_ID, run_a.id, w_a.id, adj_a.id)

    run_a = await get_payroll_run(db_session, TEST_ORG_ID, run_a.id)
    _assert_balanced(run_a)
    _assert_balanced(run_b)


async def test_regularization_approval_recomputes_lateness(db_session):
    w = await _make_worker(db_session, "reg@example.com")
    shift = WorkShift(
        organization_id=TEST_ORG_ID,
        name="Morning",
        start_time=time(9, 0),
        end_time=time(17, 0),
        grace_period_minutes=15,
        is_default=True,
    )
    db_session.add(shift)
    await db_session.flush()

    att = DailyAttendance(
        organization_id=TEST_ORG_ID,
        worker_id=w.id,
        shift_id=shift.id,
        work_date=date(2026, 10, 5),
        clock_in_time=datetime(2026, 10, 5, 10, 0, tzinfo=timezone.utc),
        clock_out_time=datetime(2026, 10, 5, 17, 0, tzinfo=timezone.utc),
        is_late=True,
        late_minutes=60,
        status="present",
    )
    db_session.add(att)
    await db_session.flush()

    # Correct clock-in to 09:05 UTC (within 15 min grace) -> no longer late
    reg = AttendanceRegularization(
        organization_id=TEST_ORG_ID,
        worker_id=w.id,
        attendance_id=att.id,
        work_date=date(2026, 10, 5),
        requested_clock_in=datetime(2026, 10, 5, 9, 5, tzinfo=timezone.utc),
        requested_clock_out=datetime(2026, 10, 5, 17, 0, tzinfo=timezone.utc),
        reason="Biometric glitch",
        status="pending",
    )
    db_session.add(reg)
    await db_session.commit()

    await approve_regularization(db_session, TEST_ORG_ID, reg.id, TEST_USER_ID, True, zone=timezone.utc)
    await db_session.refresh(att)
    assert att.is_late is False
    assert att.late_minutes == 0
    assert att.status == "regularized"

    # Now a second regularization setting clock-in to 09:40 UTC -> marks late by 40 minutes
    reg2 = AttendanceRegularization(
        organization_id=TEST_ORG_ID,
        worker_id=w.id,
        attendance_id=att.id,
        work_date=date(2026, 10, 5),
        requested_clock_in=datetime(2026, 10, 5, 9, 40, tzinfo=timezone.utc),
        requested_clock_out=datetime(2026, 10, 5, 17, 0, tzinfo=timezone.utc),
        reason="Correction",
        status="pending",
    )
    db_session.add(reg2)
    await db_session.commit()

    await approve_regularization(db_session, TEST_ORG_ID, reg2.id, TEST_USER_ID, True, zone=timezone.utc)
    await db_session.refresh(att)
    assert att.is_late is True
    assert att.late_minutes == 40


async def test_calendar_from_identity_marks_holiday_and_weekly_off(db_session, identity):
    w = await _make_worker(db_session, "cal@example.com")
    await _give_salary(db_session, w, basic="31000.00", pf="0", pt="0", tds="0")

    # Mark Saturday & Sunday off, and 2026-10-02 as a company holiday
    identity.calendars[TEST_ORG_ID] = {
        "company_calendar_id": "cal-1",
        "calendars": [
            {
                "id": "cal-1",
                "weekly_hours": {"mon": 8, "tue": 8, "wed": 8, "thu": 8, "fri": 8, "sat": 0, "sun": 0},
                "holidays": [{"date": "2026-10-02", "is_half_day": False}],
            }
        ],
    }
    unpaid_plan = LeavePlan(organization_id=TEST_ORG_ID, code="CL", name="Casual", is_paid=False)
    db_session.add(unpaid_plan)
    await db_session.flush()
    db_session.add(
        LeaveRequest(
            organization_id=TEST_ORG_ID,
            worker_id=w.id,
            leave_plan_id=unpaid_plan.id,
            start_date=date(2026, 10, 2),
            end_date=date(2026, 10, 4),  # holiday Fri + Sat + Sun
            days_count=Decimal("3"),
            day_part="full_day",
            reason="Long weekend",
            status="approved",
        )
    )
    await db_session.commit()

    run = await calculate_payroll_run(
        db_session, TEST_ORG_ID, TEST_USER_ID, PayrollRunCreate(year=2026, month=10), identity=identity
    )
    slip = run.payslips[0]
    by_date = {line["date"]: line for line in slip.day_lines}
    assert by_date["2026-10-02"]["kind"] == "holiday"
    assert by_date["2026-10-03"]["kind"] == "weekly_off"
    assert by_date["2026-10-04"]["kind"] == "weekly_off"
    assert slip.unpaid_leave_days == Decimal("0.00")
    assert slip.payable_days == Decimal("31.00")
    _assert_balanced(run)


async def test_locking_a_run_reads_its_status_again(db_session):
    worker = await _make_worker(db_session, "stale@example.com")
    await _give_salary(db_session, worker)
    run = await calculate_payroll_run(
        db_session, TEST_ORG_ID, TEST_USER_ID, PayrollRunCreate(year=2026, month=4)
    )
    # Someone else approves it: the row changes while this session still holds the old copy.
    await db_session.execute(
        update(PayrollRun)
        .where(PayrollRun.id == run.id)
        .values(status="approved")
        .execution_options(synchronize_session=False)
    )
    assert run.status == "calculated"
    with pytest.raises(ConflictError):
        await recalculate_payroll_run(db_session, TEST_ORG_ID, run.id)


async def test_a_one_off_line_needs_a_payslip_in_the_run(db_session):
    worker = await _make_worker(db_session, "nosalary@example.com")
    run = await calculate_payroll_run(
        db_session, TEST_ORG_ID, TEST_USER_ID, PayrollRunCreate(year=2026, month=4)
    )
    with pytest.raises(ConflictError) as refused:
        await add_adjustment(
            db_session, TEST_ORG_ID, run.id, worker.id, TEST_USER_ID, kind="earning", label="Extra", amount="100"
        )
    assert refused.value.detail["code"] == "NO_PAYSLIP"


async def test_worked_example_absence_bonus_and_claim(db_session):
    worker = await _make_worker(db_session, "example@example.com")
    await _give_salary(db_session, worker, basic="30000", hra="10000", special="5000")
    db_session.add_all([
        DailyAttendance(organization_id=TEST_ORG_ID, worker_id=worker.id, work_date=date(2026, 11, 10), status="absent"),
        BonusDisbursement(
            organization_id=TEST_ORG_ID, worker_id=worker.id, bonus_type="spot_award", amount=Decimal("2000"),
            currency="INR", payout_month="2026-11", reason="Good work", status="approved",
        ),
        ReimbursementClaim(
            organization_id=TEST_ORG_ID, worker_id=worker.id, claim_code="EXP-EXAMPLE", category="travel",
            amount=Decimal("500"), currency="INR", spent_date=date(2026, 11, 15), description="Taxi", status="approved",
        ),
    ])
    await db_session.flush()
    run = await calculate_payroll_run(
        db_session, TEST_ORG_ID, TEST_USER_ID, PayrollRunCreate(year=2026, month=11)
    )
    slip = run.payslips[0]
    assert (slip.payable_days, slip.basic_earned, slip.allowances_earned) == (29, Decimal("29000"), Decimal("14500"))
    assert (slip.gross_earned, slip.total_deductions, slip.net_payable) == (
        Decimal("46000"), Decimal("2940"), Decimal("43060"),
    )
    _assert_balanced(run)
