import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Query, status

from dependencies import CurrentActor, DatabaseSession, OrgId, require_permission
from permissions import QA_READ, QA_WRITE
from schemas.common import PageResponse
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
    QaTestRunResultsBatch,
)
from services import qa_service as service

router = APIRouter(prefix="/qa", tags=["qa"])

CAN_READ = Depends(require_permission(QA_READ))
CAN_WRITE = Depends(require_permission(QA_WRITE))


@router.get("/summary", response_model=QaSummaryResponse, dependencies=[CAN_READ])
async def qa_summary(
    session: DatabaseSession, org_id: OrgId, work_unit_id: Optional[uuid.UUID] = Query(None)
) -> QaSummaryResponse:
    return await service.summary(session, org_id, work_unit_id)


@router.get("/test-cases", response_model=PageResponse[QaTestCaseResponse], dependencies=[CAN_READ])
async def list_test_cases(
    session: DatabaseSession,
    org_id: OrgId,
    work_unit_id: Optional[uuid.UUID] = Query(None),
    requirement_id: Optional[uuid.UUID] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
    q: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> PageResponse[QaTestCaseResponse]:
    return await service.list_test_cases(
        session,
        org_id,
        work_unit_id=work_unit_id,
        requirement_id=requirement_id,
        status=status_,
        q=q,
        limit=limit,
        offset=offset,
    )


@router.post("/test-cases", response_model=QaTestCaseResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_test_case(
    payload: QaTestCaseCreate, session: DatabaseSession, org_id: OrgId, actor: CurrentActor
) -> QaTestCaseResponse:
    tc = await service.create_test_case(session, org_id, actor.user_id, payload)
    await session.commit()
    return tc


@router.patch("/test-cases/{case_id}", response_model=QaTestCaseResponse, dependencies=[CAN_WRITE])
async def update_test_case(
    case_id: uuid.UUID, payload: QaTestCaseUpdate, session: DatabaseSession, org_id: OrgId
) -> QaTestCaseResponse:
    tc = await service.update_test_case(session, org_id, case_id, payload)
    await session.commit()
    return tc


@router.get("/test-runs", response_model=PageResponse[QaTestRunResponse], dependencies=[CAN_READ])
async def list_test_runs(
    session: DatabaseSession,
    org_id: OrgId,
    work_unit_id: Optional[uuid.UUID] = Query(None),
    release_id: Optional[uuid.UUID] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> PageResponse[QaTestRunResponse]:
    return await service.list_test_runs(
        session, org_id, work_unit_id=work_unit_id, release_id=release_id, status=status_, limit=limit, offset=offset
    )


@router.post("/test-runs", response_model=QaTestRunResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_test_run(
    payload: QaTestRunCreate, session: DatabaseSession, org_id: OrgId, actor: CurrentActor
) -> QaTestRunResponse:
    run = await service.create_test_run(session, org_id, actor.user_id, payload)
    await session.commit()
    return run


@router.get("/test-runs/{run_id}", response_model=QaTestRunResponse, dependencies=[CAN_READ])
async def get_test_run(run_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> QaTestRunResponse:
    return await service.get_test_run_response(session, org_id, run_id)


@router.post("/test-runs/{run_id}/results", response_model=QaTestRunResponse, dependencies=[CAN_WRITE])
async def record_test_run_results(
    run_id: uuid.UUID,
    payload: QaTestRunResultsBatch,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> QaTestRunResponse:
    run = await service.record_run_results(session, org_id, actor.user_id, run_id, payload)
    await session.commit()
    return run


@router.post("/test-runs/{run_id}/complete", response_model=QaTestRunResponse, dependencies=[CAN_WRITE])
async def complete_test_run(
    run_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, actor: CurrentActor
) -> QaTestRunResponse:
    run = await service.complete_test_run(session, org_id, actor.user_id, run_id)
    await session.commit()
    return run


@router.get("/defects", response_model=PageResponse[QaDefectResponse], dependencies=[CAN_READ])
async def list_defects(
    session: DatabaseSession,
    org_id: OrgId,
    release_id: Optional[uuid.UUID] = Query(None),
    test_run_id: Optional[uuid.UUID] = Query(None),
    severity: Optional[str] = Query(None),
    status_: Optional[str] = Query(None, alias="status"),
    q: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> PageResponse[QaDefectResponse]:
    return await service.list_defects(
        session,
        org_id,
        release_id=release_id,
        test_run_id=test_run_id,
        severity=severity,
        status=status_,
        q=q,
        limit=limit,
        offset=offset,
    )


@router.post("/defects", response_model=QaDefectResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def create_defect(
    payload: QaDefectCreate, session: DatabaseSession, org_id: OrgId, actor: CurrentActor
) -> QaDefectResponse:
    defect = await service.create_defect(session, org_id, actor.user_id, payload)
    await session.commit()
    return defect


@router.patch("/defects/{defect_id}", response_model=QaDefectResponse, dependencies=[CAN_WRITE])
async def update_defect(
    defect_id: uuid.UUID, payload: QaDefectUpdate, session: DatabaseSession, org_id: OrgId
) -> QaDefectResponse:
    defect = await service.update_defect(session, org_id, defect_id, payload)
    await session.commit()
    return defect


@router.post("/releases/{release_id}/signoff", response_model=QaReleaseSignoffResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_WRITE])
async def sign_off_release(
    release_id: uuid.UUID,
    payload: QaReleaseSignoffCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> QaReleaseSignoffResponse:
    """Record QA release sign-off; refuses 'approved' when open blocker/critical defects remain."""
    signoff = await service.sign_off_release(session, org_id, actor.user_id, release_id, payload)
    await session.commit()
    return signoff


@router.get("/releases/{release_id}/signoffs", response_model=list[QaReleaseSignoffResponse], dependencies=[CAN_READ])
async def list_release_signoffs(
    release_id: uuid.UUID, session: DatabaseSession, org_id: OrgId
) -> list[QaReleaseSignoffResponse]:
    return await service.list_release_signoffs(session, org_id, release_id)
