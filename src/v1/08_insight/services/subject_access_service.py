"""
Subject-access rules for files stored in Documents and linked to Insight report runs.

Report run outputs may only be read by the user who ran the report or someone holding
`insight.report.manage` in the same organization: the rows follow the runner's own visibility,
so another reader (even with `insight.report.read`) could see more than their own screens show. Files are stored internally by the report
worker, so manual `attach` calls from users are locked (`409 SUBJECT_LOCKED`).
"""

from typing import Literal
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import PermissionDeniedError, SubjectLockedError, SubjectNotFoundError
from models.analytics import ReportDefinition, ReportRun
import permissions
from schemas.subject_access import SubjectAccessResponse
from services.identity_client import Actor

SubjectAction = Literal["read", "attach"]
REPORT_RUN_SUBJECT = "insight.report_run"


async def check_subject_access(
    session: AsyncSession,
    actor: Actor,
    subject_type: str,
    subject_id: uuid.UUID,
    action: SubjectAction,
) -> SubjectAccessResponse:
    """Validate whether `actor` may read or attach documents for `subject_type` / `subject_id`."""
    if subject_type != REPORT_RUN_SUBJECT:
        raise SubjectNotFoundError(subject_type)

    row = (
        await session.execute(
            select(ReportRun, ReportDefinition.name, ReportDefinition.organization_id)
            .join(ReportDefinition, ReportDefinition.id == ReportRun.report_id)
            .where(
                ReportRun.id == subject_id,
                ReportDefinition.organization_id == actor.organization_id,
            )
        )
    ).first()
    if not row:
        raise SubjectNotFoundError(subject_type)

    run, report_name, organization_id = row
    can_read = (run.requested_by == actor.user_id) or actor.has(permissions.REPORT_MANAGE)
    if not can_read:
        raise PermissionDeniedError(permissions.REPORT_MANAGE)

    if action == "attach":
        raise SubjectLockedError(subject_type, run.status)

    return SubjectAccessResponse(
        type=subject_type,
        id=run.id,
        organization_id=organization_id,
        label=report_name,
    )
