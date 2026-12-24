"""
Disciplinary cases routes: HR case handling under /disciplinary-cases, and employee self-service
under /workers/me/disciplinary-cases. Mounted ahead of /workers/{worker_id}/... routes.
"""

from typing import Annotated, Optional
import uuid

from fastapi import APIRouter, Depends, Query, status

from dependencies import CurrentActor, DatabaseSession, get_identity_client, require_permission
import permissions
from schemas.common import PageResponse
from schemas.disciplinary_cases import (
    AskExplanationRequest,
    CaseReplyRequest,
    DecideCaseRequest,
    DisciplinaryCaseCreate,
    DisciplinaryCaseDetailResponse,
    DisciplinaryCaseListItem,
    DisciplinaryCaseUpdate,
    MyDisciplinaryCaseDetailResponse,
    MyDisciplinaryCaseListItem,
    RecordReplyRequest,
    WithdrawCaseRequest,
)
from services import disciplinary_cases as service, people_notices
from services.identity_client import IdentityClient

router = APIRouter(tags=["disciplinary cases"])

CAN_READ = Depends(require_permission(permissions.DISCIPLINE_READ))
CAN_MANAGE = Depends(require_permission(permissions.DISCIPLINE_MANAGE))
Identity = Annotated[IdentityClient, Depends(get_identity_client)]


# --- Employee self-service (no permission required; kept ahead of /workers/{worker_id}/...) ----


@router.get("/workers/me/disciplinary-cases", response_model=PageResponse[MyDisciplinaryCaseListItem])
async def list_my_disciplinary_cases(
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[MyDisciplinaryCaseListItem]:
    return await service.list_my_cases(session, actor, identity, limit=limit, cursor=cursor)


@router.get("/workers/me/disciplinary-cases/{case_id}", response_model=MyDisciplinaryCaseDetailResponse)
async def get_my_disciplinary_case(
    case_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
) -> MyDisciplinaryCaseDetailResponse:
    return await service.get_my_case(session, actor, case_id, identity)


@router.post("/workers/me/disciplinary-cases/{case_id}/reply", response_model=MyDisciplinaryCaseDetailResponse)
async def reply_to_my_disciplinary_case(
    case_id: uuid.UUID,
    payload: CaseReplyRequest,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
) -> MyDisciplinaryCaseDetailResponse:
    detail, notice = await service.reply_to_my_case(session, actor, case_id, payload, identity)
    await session.commit()
    if notice is not None:
        people_notices.discipline_reply_received(*notice)
    return detail


# --- HR: disciplinary cases --------------------------------------------------------------------


@router.get("/disciplinary-cases", response_model=PageResponse[DisciplinaryCaseListItem], dependencies=[CAN_READ])
async def list_disciplinary_cases(
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
    status_: Optional[str] = Query(None, alias="status"),
    worker_id: Optional[uuid.UUID] = Query(None),
    category: Optional[str] = Query(None),
    active: Optional[bool] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[DisciplinaryCaseListItem]:
    return await service.list_cases(
        session,
        actor,
        identity,
        status=status_,
        worker_id=worker_id,
        category=category,
        active=active,
        limit=limit,
        cursor=cursor,
    )


@router.post(
    "/disciplinary-cases",
    response_model=DisciplinaryCaseDetailResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE],
)
async def create_disciplinary_case(
    payload: DisciplinaryCaseCreate,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
) -> DisciplinaryCaseDetailResponse:
    detail = await service.create_case(session, actor, payload, identity)
    await session.commit()
    return detail


@router.get("/disciplinary-cases/{case_id}", response_model=DisciplinaryCaseDetailResponse, dependencies=[CAN_READ])
async def get_disciplinary_case(
    case_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
) -> DisciplinaryCaseDetailResponse:
    return await service.get_case(session, actor, case_id, identity)


@router.patch("/disciplinary-cases/{case_id}", response_model=DisciplinaryCaseDetailResponse, dependencies=[CAN_MANAGE])
async def update_disciplinary_case(
    case_id: uuid.UUID,
    payload: DisciplinaryCaseUpdate,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
) -> DisciplinaryCaseDetailResponse:
    detail = await service.update_case(session, actor, case_id, payload, identity)
    await session.commit()
    return detail


@router.post(
    "/disciplinary-cases/{case_id}/ask-explanation",
    response_model=DisciplinaryCaseDetailResponse,
    dependencies=[CAN_MANAGE],
)
async def ask_explanation(
    case_id: uuid.UUID,
    payload: AskExplanationRequest,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
) -> DisciplinaryCaseDetailResponse:
    detail = await service.ask_explanation(session, actor, case_id, payload, identity)
    await session.commit()
    return detail


@router.post(
    "/disciplinary-cases/{case_id}/record-reply",
    response_model=DisciplinaryCaseDetailResponse,
    dependencies=[CAN_MANAGE],
)
async def record_reply(
    case_id: uuid.UUID,
    payload: RecordReplyRequest,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
) -> DisciplinaryCaseDetailResponse:
    detail = await service.record_reply(session, actor, case_id, payload, identity)
    await session.commit()
    return detail


@router.post(
    "/disciplinary-cases/{case_id}/decide",
    response_model=DisciplinaryCaseDetailResponse,
    dependencies=[CAN_MANAGE],
)
async def decide_case(
    case_id: uuid.UUID,
    payload: DecideCaseRequest,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
) -> DisciplinaryCaseDetailResponse:
    detail, notice = await service.decide_case(session, actor, case_id, payload, identity)
    await session.commit()
    if notice is not None:
        people_notices.discipline_case_updated(*notice)
    return detail


@router.post(
    "/disciplinary-cases/{case_id}/withdraw",
    response_model=DisciplinaryCaseDetailResponse,
    dependencies=[CAN_MANAGE],
)
async def withdraw_case(
    case_id: uuid.UUID,
    payload: WithdrawCaseRequest,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
) -> DisciplinaryCaseDetailResponse:
    detail, notice = await service.withdraw_case(session, actor, case_id, payload, identity)
    await session.commit()
    if notice is not None:
        people_notices.discipline_case_updated(*notice)
    return detail
