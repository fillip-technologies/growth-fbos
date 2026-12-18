"""Endpoints other FBOS services call (X-FBOS-Internal-Token), never the console."""

from datetime import date
from typing import Literal
import uuid

from fastapi import APIRouter, Depends, Query, Response, status

import services.budget_service as budget_service
import services.kpi_service as kpi_service
import services.meeting_service as meeting_service
import services.resource_service as resource_service
import services.subject_cleanup as subject_cleanup
from dependencies import CurrentActor, DatabaseSession, verify_internal_caller
from exceptions import ValidationFailedError
from schemas.budget import BudgetActualResponse, InternalBudgetActualCreate
from schemas.kpi import PersonTargetItem
from schemas.resource import SkillResponse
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


@router.get("/kpi-targets", response_model=list[PersonTargetItem])
async def list_person_targets(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
    date_from: date = Query(..., alias="from"),
    date_to: date = Query(..., alias="to"),
    user_id: uuid.UUID | None = Query(None),
) -> list[PersonTargetItem]:
    """Approved person-level KPI targets whose period overlaps `from`..`to` (People's appraisals)."""
    if date_to < date_from:
        raise ValidationFailedError("to", "must be on or after from")
    return await kpi_service.person_targets(session, organization_id, date_from, date_to, user_id)


@router.get("/skills", response_model=list[SkillResponse])
async def list_organization_skills(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
) -> list[SkillResponse]:
    """The organization's skills catalog (People checks course and job-description skill codes)."""
    return await resource_service.list_all_skills(session, organization_id)


@router.get("/subjects/{subject_type}/{subject_id}/impact")
async def get_subject_impact(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
) -> dict:
    return await subject_cleanup.get_subject_impact(session, organization_id, subject_type, subject_id)


@router.delete("/subjects/{subject_type}/{subject_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_subject_records(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
) -> Response:
    await subject_cleanup.delete_subject(session, organization_id, subject_type, subject_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
