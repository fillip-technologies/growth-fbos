"""QA & testing service (M8): test cases, test runs, defects, and blocker-gated release sign-off."""

from datetime import datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    DeliveryServiceError,
    DevReleaseNotFoundError,
    DevRequirementNotFoundError,
    InvalidStateTransitionError,
    QaDefectNotFoundError,
    QaTestCaseNotFoundError,
    QaTestRunNotFoundError,
    WorkUnitNotFoundError,
)
from models.qa import QaDefect, QaReleaseSignoff, QaTestCase, QaTestRun, QaTestRunResult
from models.software_dev import DevRelease, DevRequirement
from models.work_unit import WorkUnit
from schemas.common import PageMeta, PageResponse
from schemas.qa import (
    QaDefectCreate,
    QaDefectResponse,
    QaDefectUpdate,
    QaReleaseSignoffCreate,
    QaReleaseSignoffResponse,
    QaSummaryResponse,
    QaTestCaseCreate,
    QaTestCaseResponse,
    QaTestCaseUpdate,
    QaTestRunCreate,
    QaTestRunResponse,
    QaTestRunResultResponse,
    QaTestRunResultsBatch,
)

OPEN_DEFECT_STATUSES = {"open", "triaged", "fixing", "ready_for_qa"}
GATE_SEVERITIES = {"blocker", "critical"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _next_key(session: AsyncSession, model, col, org_id: uuid.UUID, prefix: str) -> str:
    existing = set(
        (
            await session.execute(select(col).where(model.organization_id == org_id, col.like(f"{prefix}%")))
        ).scalars()
    )
    seq = len(existing) + 1
    while f"{prefix}{seq:04d}" in existing:
        seq += 1
    return f"{prefix}{seq:04d}"


async def _check_links(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    work_unit_id: Optional[uuid.UUID] = None,
    requirement_id: Optional[uuid.UUID] = None,
    release_id: Optional[uuid.UUID] = None,
) -> None:
    if work_unit_id is not None:
        if (await session.execute(select(WorkUnit.id).where(WorkUnit.id == work_unit_id, WorkUnit.organization_id == org_id))).scalar_one_or_none() is None:
            raise WorkUnitNotFoundError(str(work_unit_id))
    if requirement_id is not None:
        if (await session.execute(select(DevRequirement.id).where(DevRequirement.id == requirement_id, DevRequirement.organization_id == org_id))).scalar_one_or_none() is None:
            raise DevRequirementNotFoundError(str(requirement_id))
    if release_id is not None:
        if (await session.execute(select(DevRelease.id).where(DevRelease.id == release_id, DevRelease.organization_id == org_id))).scalar_one_or_none() is None:
            raise DevReleaseNotFoundError(str(release_id))


async def _run_response(session: AsyncSession, run: QaTestRun, *, include_results: bool = True) -> QaTestRunResponse:
    rows = list(
        (
            await session.execute(select(QaTestRunResult).where(QaTestRunResult.test_run_id == run.id))
        ).scalars().all()
    )
    return QaTestRunResponse(
        id=run.id,
        organization_id=run.organization_id,
        work_unit_id=run.work_unit_id,
        release_id=run.release_id,
        run_no=run.run_no,
        name=run.name,
        environment=run.environment,
        status=run.status,
        executed_by=run.executed_by,
        started_at=run.started_at,
        completed_at=run.completed_at,
        created_at=run.created_at,
        passed_count=sum(1 for r in rows if r.outcome == "passed"),
        failed_count=sum(1 for r in rows if r.outcome == "failed"),
        blocked_count=sum(1 for r in rows if r.outcome == "blocked"),
        pending_count=sum(1 for r in rows if r.outcome == "pending"),
        results=[QaTestRunResultResponse.model_validate(r) for r in rows] if include_results else [],
    )


async def summary(session: AsyncSession, org_id: uuid.UUID, work_unit_id: Optional[uuid.UUID] = None) -> QaSummaryResponse:
    tc_q = select(QaTestCase).where(QaTestCase.organization_id == org_id)
    tr_q = select(QaTestRun).where(QaTestRun.organization_id == org_id)
    df_q = select(QaDefect).where(QaDefect.organization_id == org_id)
    so_q = select(QaReleaseSignoff).where(QaReleaseSignoff.organization_id == org_id)
    if work_unit_id is not None:
        tc_q = tc_q.where(QaTestCase.work_unit_id == work_unit_id)
        tr_q = tr_q.where(QaTestRun.work_unit_id == work_unit_id)
        df_q = df_q.where(QaDefect.work_unit_id == work_unit_id)

    tcs = list((await session.execute(tc_q)).scalars().all())
    trs = list((await session.execute(tr_q)).scalars().all())
    dfs = list((await session.execute(df_q)).scalars().all())
    sos = list((await session.execute(so_q)).scalars().all())
    return QaSummaryResponse(
        total_test_cases=len(tcs),
        active_test_cases=sum(1 for c in tcs if c.status == "active"),
        test_runs_count=len(trs),
        open_defects=sum(1 for d in dfs if d.status in OPEN_DEFECT_STATUSES),
        open_blockers_or_critical=sum(1 for d in dfs if d.status in OPEN_DEFECT_STATUSES and d.severity in GATE_SEVERITIES),
        approved_signoffs=sum(1 for s in sos if s.decision == "approved"),
    )


# --- Test Cases ---------------------------------------------------------------


async def list_test_cases(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    work_unit_id: Optional[uuid.UUID] = None,
    requirement_id: Optional[uuid.UUID] = None,
    status: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 25,
    offset: int = 0,
) -> PageResponse[QaTestCaseResponse]:
    query = select(QaTestCase).where(QaTestCase.organization_id == org_id)
    if work_unit_id is not None:
        query = query.where(QaTestCase.work_unit_id == work_unit_id)
    if requirement_id is not None:
        query = query.where(QaTestCase.requirement_id == requirement_id)
    if status is not None:
        query = query.where(QaTestCase.status == status)
    if q and q.strip():
        pat = f"%{q.strip()}%"
        query = query.where(or_(QaTestCase.case_key.ilike(pat), QaTestCase.title.ilike(pat)))
    rows = list((await session.execute(query.order_by(QaTestCase.created_at.desc()).offset(offset).limit(limit + 1))).scalars().all())
    return PageResponse(
        data=[QaTestCaseResponse.model_validate(r) for r in rows[:limit]],
        page=PageMeta(has_more=len(rows) > limit, limit=limit),
    )


async def create_test_case(
    session: AsyncSession, org_id: uuid.UUID, actor_user_id: uuid.UUID, data: QaTestCaseCreate
) -> QaTestCaseResponse:
    await _check_links(session, org_id, work_unit_id=data.work_unit_id, requirement_id=data.requirement_id)
    now = _now()
    tc = QaTestCase(
        id=uuid.uuid4(),
        organization_id=org_id,
        work_unit_id=data.work_unit_id,
        requirement_id=data.requirement_id,
        case_key=await _next_key(session, QaTestCase, QaTestCase.case_key, org_id, "TC-"),
        title=data.title.strip(),
        preconditions=data.preconditions,
        steps=[s.model_dump() for s in data.steps],
        expected_result=data.expected_result,
        priority=data.priority,
        case_type=data.case_type,
        status=data.status,
        created_by=actor_user_id,
        created_at=now,
        updated_at=now,
    )
    session.add(tc)
    await session.flush()
    return QaTestCaseResponse.model_validate(tc)


async def update_test_case(
    session: AsyncSession, org_id: uuid.UUID, case_id: uuid.UUID, data: QaTestCaseUpdate
) -> QaTestCaseResponse:
    tc = (
        await session.execute(select(QaTestCase).where(QaTestCase.id == case_id, QaTestCase.organization_id == org_id))
    ).scalar_one_or_none()
    if tc is None:
        raise QaTestCaseNotFoundError(str(case_id))
    changes = data.model_dump(exclude_unset=True)
    for k, v in changes.items():
        setattr(tc, k, v.strip() if k == "title" and v else v)
    tc.updated_at = _now()
    await session.flush()
    return QaTestCaseResponse.model_validate(tc)


# --- Test Runs ----------------------------------------------------------------


async def list_test_runs(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    work_unit_id: Optional[uuid.UUID] = None,
    release_id: Optional[uuid.UUID] = None,
    status: Optional[str] = None,
    limit: int = 25,
    offset: int = 0,
) -> PageResponse[QaTestRunResponse]:
    q = select(QaTestRun).where(QaTestRun.organization_id == org_id)
    if work_unit_id is not None:
        q = q.where(QaTestRun.work_unit_id == work_unit_id)
    if release_id is not None:
        q = q.where(QaTestRun.release_id == release_id)
    if status is not None:
        q = q.where(QaTestRun.status == status)
    rows = list((await session.execute(q.order_by(QaTestRun.created_at.desc()).offset(offset).limit(limit + 1))).scalars().all())
    return PageResponse(
        data=[await _run_response(session, r, include_results=False) for r in rows[:limit]],
        page=PageMeta(has_more=len(rows) > limit, limit=limit),
    )


async def create_test_run(
    session: AsyncSession, org_id: uuid.UUID, actor_user_id: uuid.UUID, data: QaTestRunCreate
) -> QaTestRunResponse:
    await _check_links(session, org_id, work_unit_id=data.work_unit_id, release_id=data.release_id)
    unique_ids = list(dict.fromkeys(data.test_case_ids))
    if unique_ids:
        found = set(
            (await session.execute(select(QaTestCase.id).where(QaTestCase.organization_id == org_id, QaTestCase.id.in_(unique_ids)))).scalars()
        )
        missing = [cid for cid in unique_ids if cid not in found]
        if missing:
            raise QaTestCaseNotFoundError(str(missing[0]))
    now = _now()
    run = QaTestRun(
        id=uuid.uuid4(),
        organization_id=org_id,
        work_unit_id=data.work_unit_id,
        release_id=data.release_id,
        run_no=await _next_key(session, QaTestRun, QaTestRun.run_no, org_id, "TR-"),
        name=data.name.strip(),
        environment=data.environment,
        status="planned",
        executed_by=actor_user_id,
        created_by=actor_user_id,
        created_at=now,
    )
    session.add(run)
    for cid in unique_ids:
        session.add(QaTestRunResult(id=uuid.uuid4(), test_run_id=run.id, test_case_id=cid, outcome="pending"))
    await session.flush()
    return await _run_response(session, run)


async def get_test_run_response(session: AsyncSession, org_id: uuid.UUID, run_id: uuid.UUID) -> QaTestRunResponse:
    run = (await session.execute(select(QaTestRun).where(QaTestRun.id == run_id, QaTestRun.organization_id == org_id))).scalar_one_or_none()
    if run is None:
        raise QaTestRunNotFoundError(str(run_id))
    return await _run_response(session, run)


async def record_run_results(
    session: AsyncSession, org_id: uuid.UUID, actor_user_id: uuid.UUID, run_id: uuid.UUID, data: QaTestRunResultsBatch
) -> QaTestRunResponse:
    run = (await session.execute(select(QaTestRun).where(QaTestRun.id == run_id, QaTestRun.organization_id == org_id))).scalar_one_or_none()
    if run is None:
        raise QaTestRunNotFoundError(str(run_id))
    if run.status in {"completed", "aborted"}:
        raise InvalidStateTransitionError(run.status, "record test results")

    existing = {
        r.test_case_id: r
        for r in (await session.execute(select(QaTestRunResult).where(QaTestRunResult.test_run_id == run.id))).scalars().all()
    }
    valid_ids = set(
        (
            await session.execute(
                select(QaTestCase.id).where(
                    QaTestCase.organization_id == org_id,
                    QaTestCase.id.in_([item.test_case_id for item in data.results]),
                )
            )
        ).scalars()
    )
    now = _now()
    for item in data.results:
        if item.test_case_id not in valid_ids:
            raise QaTestCaseNotFoundError(str(item.test_case_id))
        row = existing.get(item.test_case_id)
        if row is None:
            row = QaTestRunResult(
                id=uuid.uuid4(),
                test_run_id=run.id,
                test_case_id=item.test_case_id,
                outcome=item.outcome,
                notes=item.notes,
                executed_by=actor_user_id,
                executed_at=now,
            )
            session.add(row)
            existing[item.test_case_id] = row
        else:
            row.outcome = item.outcome
            row.notes = item.notes
            row.executed_by = actor_user_id
            row.executed_at = now

    if run.status == "planned":
        run.status = "in_progress"
        run.started_at = run.started_at or now
    await session.flush()
    return await _run_response(session, run)


async def complete_test_run(
    session: AsyncSession, org_id: uuid.UUID, actor_user_id: uuid.UUID, run_id: uuid.UUID
) -> QaTestRunResponse:
    run = (await session.execute(select(QaTestRun).where(QaTestRun.id == run_id, QaTestRun.organization_id == org_id))).scalar_one_or_none()
    if run is None:
        raise QaTestRunNotFoundError(str(run_id))
    if run.status in {"completed", "aborted"}:
        raise InvalidStateTransitionError(run.status, "complete test run")
    now = _now()
    run.status = "completed"
    run.started_at = run.started_at or now
    run.completed_at = now
    run.executed_by = actor_user_id
    await session.flush()
    return await _run_response(session, run)


# --- Defects ------------------------------------------------------------------


async def list_defects(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    release_id: Optional[uuid.UUID] = None,
    test_run_id: Optional[uuid.UUID] = None,
    severity: Optional[str] = None,
    status: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 25,
    offset: int = 0,
) -> PageResponse[QaDefectResponse]:
    query = select(QaDefect).where(QaDefect.organization_id == org_id)
    if release_id is not None:
        query = query.where(QaDefect.release_id == release_id)
    if test_run_id is not None:
        query = query.where(QaDefect.test_run_id == test_run_id)
    if severity is not None:
        query = query.where(QaDefect.severity == severity)
    if status is not None:
        query = query.where(QaDefect.status == status)
    if q and q.strip():
        pat = f"%{q.strip()}%"
        query = query.where(or_(QaDefect.defect_key.ilike(pat), QaDefect.title.ilike(pat)))
    rows = list((await session.execute(query.order_by(QaDefect.created_at.desc()).offset(offset).limit(limit + 1))).scalars().all())
    return PageResponse(
        data=[QaDefectResponse.model_validate(d) for d in rows[:limit]],
        page=PageMeta(has_more=len(rows) > limit, limit=limit),
    )


async def create_defect(
    session: AsyncSession, org_id: uuid.UUID, actor_user_id: uuid.UUID, data: QaDefectCreate
) -> QaDefectResponse:
    await _check_links(session, org_id, work_unit_id=data.work_unit_id, release_id=data.release_id)
    now = _now()
    defect = QaDefect(
        id=uuid.uuid4(),
        organization_id=org_id,
        work_unit_id=data.work_unit_id,
        test_run_id=data.test_run_id,
        test_case_id=data.test_case_id,
        release_id=data.release_id,
        defect_key=await _next_key(session, QaDefect, QaDefect.defect_key, org_id, "BUG-"),
        title=data.title.strip(),
        description=data.description,
        severity=data.severity,
        status="open",
        assignee_user_id=data.assignee_user_id,
        reported_by=actor_user_id,
        created_at=now,
        updated_at=now,
    )
    session.add(defect)
    await session.flush()
    return QaDefectResponse.model_validate(defect)


async def update_defect(
    session: AsyncSession, org_id: uuid.UUID, defect_id: uuid.UUID, data: QaDefectUpdate
) -> QaDefectResponse:
    defect = (
        await session.execute(select(QaDefect).where(QaDefect.id == defect_id, QaDefect.organization_id == org_id))
    ).scalar_one_or_none()
    if defect is None:
        raise QaDefectNotFoundError(str(defect_id))
    for k, v in data.model_dump(exclude_unset=True).items():
        setattr(defect, k, v.strip() if k == "title" and v else v)
    defect.updated_at = _now()
    await session.flush()
    return QaDefectResponse.model_validate(defect)


# --- Release Sign-off ---------------------------------------------------------


async def sign_off_release(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    release_id: uuid.UUID,
    data: QaReleaseSignoffCreate,
) -> QaReleaseSignoffResponse:
    await _check_links(session, org_id, release_id=release_id)

    defects = (
        await session.execute(
            select(QaDefect).where(
                QaDefect.organization_id == org_id,
                QaDefect.release_id == release_id,
                QaDefect.status.in_(OPEN_DEFECT_STATUSES),
                QaDefect.severity.in_(GATE_SEVERITIES),
            )
        )
    ).scalars().all()
    open_blockers = len(defects)
    if data.decision == "approved" and open_blockers > 0:
        raise DeliveryServiceError(
            409,
            "QA_BLOCKERS_OPEN",
            f"Cannot approve QA sign-off while {open_blockers} open blocker/critical defect(s) remain on the release.",
            meta={"open_blocker_defects": open_blockers},
        )

    run_ids = list(
        (
            await session.execute(
                select(QaTestRun.id).where(QaTestRun.organization_id == org_id, QaTestRun.release_id == release_id)
            )
        ).scalars()
    )
    results = (
        (await session.execute(select(QaTestRunResult).where(QaTestRunResult.test_run_id.in_(run_ids)))).scalars().all()
        if run_ids
        else []
    )
    now = _now()
    signoff = QaReleaseSignoff(
        id=uuid.uuid4(),
        organization_id=org_id,
        release_id=release_id,
        decision=data.decision,
        passed_count=sum(1 for r in results if r.outcome == "passed"),
        failed_count=sum(1 for r in results if r.outcome == "failed"),
        open_blocker_defects=open_blockers,
        notes=data.notes,
        signed_off_by=actor_user_id,
        signed_off_at=now,
    )
    session.add(signoff)
    if data.decision == "approved":
        release = await session.get(DevRelease, release_id)
        if release is not None and release.status == "draft":
            release.status = "candidate"
            release.updated_at = now
    await session.flush()
    return QaReleaseSignoffResponse.model_validate(signoff)


async def list_release_signoffs(
    session: AsyncSession, org_id: uuid.UUID, release_id: uuid.UUID
) -> list[QaReleaseSignoffResponse]:
    await _check_links(session, org_id, release_id=release_id)
    rows = (
        await session.execute(
            select(QaReleaseSignoff)
            .where(QaReleaseSignoff.organization_id == org_id, QaReleaseSignoff.release_id == release_id)
            .order_by(QaReleaseSignoff.signed_off_at.desc())
        )
    ).scalars().all()
    return [QaReleaseSignoffResponse.model_validate(r) for r in rows]
