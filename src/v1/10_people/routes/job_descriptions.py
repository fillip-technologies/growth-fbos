"""
Job descriptions of designations, the company switch, linking posts to designations, and the
employee's own job description (self-service, under /workers/me, open to every signed-in employee).
"""

import uuid
from datetime import date, datetime, timezone
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, Query, Response, status

import permissions
from dependencies import CurrentActor, DatabaseSession, get_management_client, require_any_permission, require_permission, worker_in_reach
from exceptions import JobDescriptionNotFoundError
from routes.positions import _may_read_pay_bands, _profile_response
from schemas.job_description import (
    JobDescriptionAcknowledgementCreate,
    JobDescriptionAcknowledgementResponse,
    JobDescriptionComparison,
    JobDescriptionDraftCreate,
    JobDescriptionHolders,
    JobDescriptionImportCreate,
    JobDescriptionImportResult,
    JobDescriptionPublish,
    JobDescriptionResponse,
    JobDescriptionSettings,
    JobDescriptionSettingsUpdate,
    JobDescriptionTemplate,
    JobDescriptionTemplateCreate,
    JobDescriptionTemplateUpdate,
    JobDescriptionUpdate,
    JobProfileUpdate,
    MyJobDescriptions,
    PostJobProfileUpdate,
    TitleMatches,
    WorkerSkillRequirements,
)
from schemas.position import JobProfileResponse
from schemas.post import WorkerPostResponse
import services.company_templates as company_templates
import services.job_descriptions as service
from services import posts
from services.management_client import ManagementClient
from services.worker_documents import ensure_worker

router = APIRouter(tags=["job descriptions"])
Management = Annotated[ManagementClient, Depends(get_management_client)]

READERS = (
    permissions.EMPLOYEE_READ, permissions.RECRUITMENT_READ, permissions.JOB_DESCRIPTION_WRITE, permissions.JOB_DESCRIPTION_MANAGE,
)
CAN_READ = Depends(require_any_permission(*READERS))
# Reach over current employees (recruitment.read reads job descriptions, not employees).
EMPLOYEE_READERS = (permissions.EMPLOYEE_READ, permissions.JOB_DESCRIPTION_WRITE, permissions.JOB_DESCRIPTION_MANAGE)
CAN_WRITE = Depends(require_any_permission(permissions.JOB_DESCRIPTION_WRITE, permissions.JOB_DESCRIPTION_MANAGE))
CAN_MANAGE = Depends(require_permission(permissions.JOB_DESCRIPTION_MANAGE))
CAN_LINK = Depends(require_any_permission(permissions.JOB_DESCRIPTION_MANAGE, permissions.EMPLOYEE_MANAGE))


def _today() -> date:
    return datetime.now(timezone.utc).date()  # as the designation sync dates its timeline events


def _match_response(matches: list[dict], linked: int) -> TitleMatches:
    rows = [{k: v for k, v in m.items() if not k.startswith("_")} for m in matches]
    return TitleMatches(data=rows, linked=linked)


# --- Company switch -------------------------------------------------------------------------------


@router.get("/job-description-settings", response_model=JobDescriptionSettings, dependencies=[CAN_READ])
async def get_job_description_settings(session: DatabaseSession, actor: CurrentActor):
    """Whether job descriptions are on for the company (off by default) and whether employees are asked to accept them."""
    return await service.get_settings(session, actor.organization_id)


@router.patch("/job-description-settings", response_model=JobDescriptionSettings, dependencies=[CAN_MANAGE])
async def update_job_description_settings(session: DatabaseSession, actor: CurrentActor, payload: JobDescriptionSettingsUpdate):
    """Switch job descriptions on or off. Switching on (with acceptance) asks everyone holding a published one to accept it."""
    row = await service.update_settings(session, actor, payload)
    await session.commit()
    return row


@router.get("/job-description-templates", response_model=List[JobDescriptionTemplate], dependencies=[CAN_WRITE])
async def list_job_description_templates(session: DatabaseSession, actor: CurrentActor):
    """
    Templates to start a draft from: the company's own (`source: company`, start one with template_id), then the
    built-in starters (`source: builtin`, start one with template_code).
    """
    return await company_templates.list_all(session, actor.organization_id)


@router.post(
    "/job-description-templates",
    response_model=JobDescriptionTemplate,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def create_job_description_template(
    session: DatabaseSession, actor: CurrentActor, payload: JobDescriptionTemplateCreate, management: Management
):
    """A company template: from scratch, a copy of a built-in starter (from_code), or of a job description (from_job_description_id)."""
    row = await company_templates.create(session, actor, payload, management=management)
    await session.commit()
    return company_templates.to_response(row)


@router.get("/job-description-templates/{template_id}", response_model=JobDescriptionTemplate, dependencies=[CAN_WRITE])
async def get_job_description_template(session: DatabaseSession, actor: CurrentActor, template_id: uuid.UUID):
    return company_templates.to_response(await company_templates.get(session, actor.organization_id, template_id))


@router.patch("/job-description-templates/{template_id}", response_model=JobDescriptionTemplate, dependencies=[CAN_WRITE])
async def update_job_description_template(
    session: DatabaseSession, actor: CurrentActor, template_id: uuid.UUID, payload: JobDescriptionTemplateUpdate, management: Management
):
    row = await company_templates.update(session, actor, template_id, payload, management=management)
    await session.commit()
    return company_templates.to_response(row)


@router.delete("/job-description-templates/{template_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_WRITE])
async def delete_job_description_template(session: DatabaseSession, actor: CurrentActor, template_id: uuid.UUID):
    """Drafts already started from the template keep their copy."""
    await company_templates.delete(session, actor, template_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Designations ---------------------------------------------------------------------------------
# /job-profiles/title-matches is declared before /job-profiles/{profile_id} so the id route does not take it.


@router.get("/job-profiles/title-matches", response_model=TitleMatches, dependencies=[CAN_LINK])
async def preview_title_matches(session: DatabaseSession, actor: CurrentActor):
    """Posts with no designation whose title is a designation's title: what linking them would do."""
    return _match_response(await service.title_matches(session, actor.organization_id), 0)


@router.post("/job-profiles/title-matches", response_model=TitleMatches, dependencies=[CAN_LINK])
async def link_title_matches(session: DatabaseSession, actor: CurrentActor):
    """Link every post in the preview to its designation."""
    matches = await service.link_title_matches(session, actor, _today())
    await session.commit()
    return _match_response(matches, len(matches))


@router.get("/job-profiles/{profile_id}", response_model=JobProfileResponse, dependencies=[CAN_READ])
async def get_job_profile(session: DatabaseSession, actor: CurrentActor, profile_id: uuid.UUID):
    """One designation, with its job description versions and how many hold it."""
    profile = await service.get_profile(session, actor.organization_id, profile_id)
    response = _profile_response(profile, _may_read_pay_bands(actor))
    summary = (await service.profile_summaries(session, actor.organization_id)).get(profile_id, {})
    if not service.can_write(actor):
        summary.pop("draft_version", None)
    return response.model_copy(update=summary)


@router.patch("/job-profiles/{profile_id}", response_model=JobProfileResponse, dependencies=[CAN_MANAGE])
async def update_job_profile(session: DatabaseSession, actor: CurrentActor, profile_id: uuid.UUID, payload: JobProfileUpdate):
    """Edit or retire a designation. A new title renames the posts that hold it, and their holders' designation."""
    profile = await service.update_profile(session, actor, profile_id, payload)
    await session.commit()
    return _profile_response(profile, _may_read_pay_bands(actor))


@router.get("/job-profiles/{profile_id}/job-descriptions", response_model=List[JobDescriptionResponse], dependencies=[CAN_READ])
async def list_job_description_versions(session: DatabaseSession, actor: CurrentActor, profile_id: uuid.UUID):
    """Every version, newest first. Drafts only for those who write job descriptions."""
    return [service.to_response(jd) for jd in await service.list_versions(session, actor, profile_id)]


@router.get("/job-profiles/{profile_id}/job-description", response_model=JobDescriptionResponse, dependencies=[CAN_READ])
async def get_published_job_description(session: DatabaseSession, actor: CurrentActor, profile_id: uuid.UUID):
    """The published version (404 JOB_DESCRIPTION_NOT_FOUND when there is none yet)."""
    await service.get_profile(session, actor.organization_id, profile_id)
    current = await service.published_for(session, actor.organization_id, profile_id)
    if current is None:
        raise JobDescriptionNotFoundError()
    return service.to_response(current)


@router.post(
    "/job-profiles/{profile_id}/job-descriptions",
    response_model=JobDescriptionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def create_job_description_draft(
    session: DatabaseSession, actor: CurrentActor, profile_id: uuid.UUID, payload: JobDescriptionDraftCreate
):
    """Start a draft: from a starter template, else a copy of the published version. One draft at a time."""
    draft = await service.create_draft(session, actor, profile_id, payload)
    await session.commit()
    return service.to_response(draft)


@router.get("/job-profiles/{profile_id}/holders", response_model=JobDescriptionHolders, dependencies=[CAN_MANAGE])
async def list_job_description_holders(session: DatabaseSession, actor: CurrentActor, profile_id: uuid.UUID):
    """Who holds the designation now, and whether they accepted its job description."""
    return await service.holders(session, actor.organization_id, profile_id)


# --- Versions -------------------------------------------------------------------------------------


@router.get("/job-descriptions/{jd_id}", response_model=JobDescriptionResponse, dependencies=[CAN_READ])
async def get_job_description(session: DatabaseSession, actor: CurrentActor, jd_id: uuid.UUID):
    return service.to_response(await service.get_job_description(session, actor, jd_id))


@router.patch("/job-descriptions/{jd_id}", response_model=JobDescriptionResponse, dependencies=[CAN_WRITE])
async def update_job_description_draft(
    session: DatabaseSession, actor: CurrentActor, jd_id: uuid.UUID, payload: JobDescriptionUpdate, management: Management
):
    """Change a draft (409 JOB_DESCRIPTION_PUBLISHED for a published or retired version)."""
    jd = await service.update_draft(session, actor, jd_id, payload, management=management)
    await session.commit()
    return service.to_response(jd)


@router.delete("/job-descriptions/{jd_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_WRITE])
async def delete_job_description_draft(session: DatabaseSession, actor: CurrentActor, jd_id: uuid.UUID):
    """Throw a draft away. Published versions are kept for good."""
    await service.delete_draft(session, actor, jd_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/job-descriptions/{jd_id}/publish", response_model=JobDescriptionResponse, dependencies=[CAN_MANAGE])
async def publish_job_description(session: DatabaseSession, actor: CurrentActor, jd_id: uuid.UUID, payload: JobDescriptionPublish):
    """Publish a draft; the version before it is retired. Holders are asked to accept it on a first version or when asked for."""
    jd = await service.publish(session, actor, jd_id, payload)
    await session.commit()
    return service.to_response(jd)


@router.get("/job-descriptions/{jd_id}/compare/{other_id}", response_model=JobDescriptionComparison, dependencies=[CAN_READ])
async def compare_job_descriptions(session: DatabaseSession, actor: CurrentActor, jd_id: uuid.UUID, other_id: uuid.UUID):
    """What changed from `jd_id` to `other_id`: two versions, or two designations' job descriptions for a role change."""
    before = await service.get_job_description(session, actor, jd_id)
    after = await service.get_job_description(session, actor, other_id)
    return service.compare(before, after)


@router.post("/job-description-imports", response_model=JobDescriptionImportResult, dependencies=[CAN_MANAGE])
async def import_job_descriptions(session: DatabaseSession, actor: CurrentActor, payload: JobDescriptionImportCreate):
    """Designations and their responsibilities from a file's rows: checked first; with apply, written all at once or not at all."""
    result = await service.import_rows(session, actor, payload)
    if result["applied"]:
        await session.commit()
    return result


# --- Linking a post -------------------------------------------------------------------------------


@router.put(
    "/workers/{worker_id}/posts/{post_ref}/job-profile",
    response_model=WorkerPostResponse,
    dependencies=[CAN_LINK, Depends(worker_in_reach(permissions.JOB_DESCRIPTION_MANAGE, permissions.EMPLOYEE_MANAGE))],
)
async def set_post_job_profile(
    session: DatabaseSession, actor: CurrentActor, worker_id: uuid.UUID, post_ref: uuid.UUID, payload: PostJobProfileUpdate
):
    """Say which designation a post is (null: none). A primary post, and its holder, take the designation's title."""
    worker = await ensure_worker(session, actor.organization_id, worker_id)
    post = await posts.get_post(session, worker, post_ref)
    profile = await service.profile_for_linking(session, actor.organization_id, payload.job_profile_id) if payload.job_profile_id else None
    post = await service.link_post(session, actor, worker, post, profile, _today())
    await session.commit()
    [response] = await posts.to_responses(session, actor, [post])
    return response


# --- My job (self-service) ------------------------------------------------------------------------


@router.get("/workers/me/job-descriptions", response_model=MyJobDescriptions)
async def get_my_job_descriptions(session: DatabaseSession, actor: CurrentActor):
    """The caller's job description for each post they hold (empty while the company has job descriptions off)."""
    return await service.my_job_descriptions(session, actor)


@router.post(
    "/workers/me/job-description-acknowledgements",
    response_model=JobDescriptionAcknowledgementResponse,
    status_code=status.HTTP_201_CREATED,
)
async def acknowledge_my_job_description(session: DatabaseSession, actor: CurrentActor, payload: JobDescriptionAcknowledgementCreate):
    """The caller has read and accepts the published job description of a designation they hold."""
    ack = await service.acknowledge(session, actor, payload.job_description_id)
    await session.commit()
    return ack


@router.get("/job-description-skill-requirements", response_model=WorkerSkillRequirements, dependencies=[CAN_READ])
async def list_worker_skill_requirements(
    session: DatabaseSession,
    actor: CurrentActor,
    unit_id: Optional[uuid.UUID] = Query(None),
    worker_id: Optional[uuid.UUID] = Query(None),
):
    """
    The skills each employee's published job description asks for, for one unit or one employee
    (422 without either). Only employees in the caller's reach: recruiters reach no one here.
    """
    data = await service.skill_requirements_for_workers(
        session, actor, unit_id=unit_id, worker_id=worker_id, permissions_checked=EMPLOYEE_READERS
    )
    return {"data": data}
