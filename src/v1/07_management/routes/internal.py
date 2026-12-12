"""Endpoints other FBOS services call (X-FBOS-Internal-Token), never the console."""

from typing import Literal
import uuid

from fastapi import APIRouter, Depends, Query, Response, status

import services.budget_service as budget_service
import services.meeting_service as meeting_service
from dependencies import CurrentActor, DatabaseSession, verify_internal_caller
from schemas.budget import BudgetActualResponse, InternalBudgetActualCreate
from schemas.subject_access import SubjectAccessResponse

router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Depends(verify_internal_caller)])


@router.get("/subject-access/{subject_type}/{subject_id}", response_model=SubjectAccessResponse)
async def check_subject_access(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    action: Literal["read", "attach"] = Query("read"),
) -> SubjectAccessResponse:
    """Confirm whether the caller may read or attach files to a management record."""
    return await meeting_service.check_subject_access(session, actor, subject_type, subject_id, action)


@router.post("/budget-actuals", response_model=BudgetActualResponse, status_code=status.HTTP_201_CREATED)
async def mirror_budget_actual(
    payload: InternalBudgetActualCreate, session: DatabaseSession, response: Response
) -> BudgetActualResponse:
    """An actual from the service that owns the money. Posting the same `source_event_id` again changes nothing (200)."""
    actual, created = await budget_service.mirror_actual(session, payload)
    await session.commit()
    if not created:
        response.status_code = status.HTTP_200_OK
    return actual
