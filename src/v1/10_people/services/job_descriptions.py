"""
Job descriptions of designations (job profiles), the people who hold them, and their acceptance.

- A designation's job description is kept as versions (models/job_description.py). Drafts are written by
  holders of `people.job_description.write` or `.manage` and seen only by them; publishing needs `.manage`.
- A post is linked to a designation (`worker_posts.job_profile_id`). A primary post linked to one takes its
  title, and the employee's designation then follows the designation, not their Identity role
  (services/designation.py skips them).
- Nothing reaches employees until the company switches job descriptions on (`people_settings`): their own
  job description, the "accept your job description" item in My work, and job openings filled from it.
"""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Iterable, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import permissions
from exceptions import (
    ConflictError,
    JobDescriptionNotFoundError,
    JobDescriptionTemplateNotFoundError,
    JobProfileNotFoundError,
    ManagementUnavailableError,
    PermissionDeniedError,
    ValidationFailedError,
    WorkerNotFoundError,
)
from models.job_architecture import JobProfile, PayBand, Position
from models.job_description import (
    DRAFT,
    PUBLISHED,
    RETIRED,
    CompanyJobDescriptionTemplate,
    JobDescription,
    JobDescriptionAcknowledgement,
    PeopleSettings,
)
from models.worker import Worker, WorkerTimelineEvent
from models.worker_post import WorkerPost
from schemas.job_description import (
    JobDescriptionDraftCreate,
    JobDescriptionImportCreate,
    JobDescriptionPublish,
    JobDescriptionSettingsUpdate,
    JobDescriptionUpdate,
    JobProfileUpdate,
    Requirement,
    Responsibility,
)
from services import posts
from services.access_scope import worker_scope
from services.identity_client import Actor
from services.identity_sync import queue_sync
from services.job_description_templates import get_template
from services.management_client import ManagementClient, validate_skill_codes
from services.outbox_tasks import queue_linked_task, queue_linked_task_close

ACCEPT_EVENT = "people.job_description.accept"
ACTIVE_PROFILE, RETIRED_PROFILE = "active", "retired"
FREQUENCIES = ("daily", "weekly", "monthly", "quarterly", "yearly", "as_needed")


def can_write(actor: Actor) -> bool:
    return actor.has(permissions.JOB_DESCRIPTION_WRITE) or actor.has(permissions.JOB_DESCRIPTION_MANAGE)


def _require_write(actor: Actor) -> None:
    if not can_write(actor):
        raise PermissionDeniedError(permissions.JOB_DESCRIPTION_WRITE)


require_write = _require_write  # for the company templates service


def _accept_link_key(worker_id: uuid.UUID, jd_id: uuid.UUID) -> str:
    return f"people.job_description:{worker_id}:{jd_id}"


def _name(worker: Worker) -> str:
    return f"{worker.first_name} {worker.last_name}".strip() or worker.work_email or worker.worker_code or "Employee"


# --- The company switch ---------------------------------------------------------------------------


async def get_settings(session: AsyncSession, organization_id: uuid.UUID) -> PeopleSettings:
    """The company's switches; the defaults (off) when it never set them. Not added to the session."""
    found = await session.get(PeopleSettings, organization_id)
    return found or PeopleSettings(
        organization_id=organization_id,
        job_descriptions_enabled=False,
        job_description_acceptance=True,
        warning_active_months=12,
        verification_required=False,
    )


def _asks_acceptance(settings: PeopleSettings) -> bool:
    return bool(settings.job_descriptions_enabled and settings.job_description_acceptance)


async def update_settings(session: AsyncSession, actor: Actor, data: JobDescriptionSettingsUpdate) -> PeopleSettings:
    row = await session.get(PeopleSettings, actor.organization_id)
    if row is None:
        row = PeopleSettings(
            organization_id=actor.organization_id,
            job_descriptions_enabled=False,
            job_description_acceptance=True,
            warning_active_months=12,
            verification_required=False,
        )
        session.add(row)
    asked_before = _asks_acceptance(row)
    if data.job_descriptions_enabled is not None:
        row.job_descriptions_enabled = data.job_descriptions_enabled
    if data.job_description_acceptance is not None:
        row.job_description_acceptance = data.job_description_acceptance
    if data.warning_active_months is not None:
        row.warning_active_months = data.warning_active_months
    if data.verification_required is not None:
        row.verification_required = data.verification_required
    row.updated_by = actor.user_id
    await session.flush()
    if _asks_acceptance(row) and not asked_before:
        # Switched on later: everyone already holding a published job description is asked now.
        for jd in await _published_in_org(session, actor.organization_id):
            await _ask_holders(session, actor, jd, row)
    return row


# --- Designations ---------------------------------------------------------------------------------


async def get_profile(session: AsyncSession, organization_id: uuid.UUID, profile_id: uuid.UUID) -> JobProfile:
    profile = (
        await session.execute(select(JobProfile).where(JobProfile.organization_id == organization_id, JobProfile.id == profile_id))
    ).scalar_one_or_none()
    if profile is None:
        raise JobProfileNotFoundError()
    return profile


async def profile_for_linking(session: AsyncSession, organization_id: uuid.UUID, profile_id: uuid.UUID) -> JobProfile:
    """A designation a post may be given: in the organization and not retired (422 otherwise)."""
    profile = (
        await session.execute(select(JobProfile).where(JobProfile.organization_id == organization_id, JobProfile.id == profile_id))
    ).scalar_one_or_none()
    if profile is None:
        raise ValidationFailedError("job_profile_id", "No such designation in this organization")
    if profile.status == RETIRED_PROFILE:
        raise ValidationFailedError("job_profile_id", "This designation is retired")
    return profile


async def update_profile(session: AsyncSession, actor: Actor, profile_id: uuid.UUID, data: JobProfileUpdate) -> JobProfile:
    profile = await get_profile(session, actor.organization_id, profile_id)
    if data.pay_band_id is not None:
        band = (
            await session.execute(select(PayBand.id).where(PayBand.organization_id == actor.organization_id, PayBand.id == data.pay_band_id))
        ).scalar_one_or_none()
        if band is None:
            raise ValidationFailedError("pay_band_id", "No such pay band in this organization")
        profile.pay_band_id = data.pay_band_id
    elif data.clear_pay_band:
        profile.pay_band_id = None
    if data.job_family is not None:
        profile.job_family = data.job_family.strip()
    if data.job_level is not None:
        profile.job_level = data.job_level.strip()
    if data.default_role_codes is not None:
        profile.default_role_codes = [spec.model_dump(mode="json", exclude_none=True) for spec in data.default_role_codes]
    if data.status is not None:
        profile.status = data.status
    if data.title is not None and data.title.strip() != profile.title:
        profile.title = data.title.strip()
        await _rename_holders(session, profile)
    await session.flush()
    await session.refresh(profile, ["pay_band"])
    return profile


async def _rename_holders(session: AsyncSession, profile: JobProfile) -> None:
    """A renamed designation renames the posts that hold it; a primary post's holder takes the new designation."""
    held = (
        await session.execute(
            select(WorkerPost).where(
                WorkerPost.organization_id == profile.organization_id,
                WorkerPost.job_profile_id == profile.id,
                WorkerPost.status == posts.ACTIVE,
            )
        )
    ).scalars().all()
    for post in held:
        post.title = profile.title
        if post.post_type == posts.PRIMARY:
            worker = await session.get(Worker, post.worker_id)
            posts.copy_primary_to_worker(worker, post)
            await queue_sync(session, worker)


async def profile_summaries(session: AsyncSession, organization_id: uuid.UUID) -> dict[uuid.UUID, dict]:
    """Per designation: its published and draft version numbers and how many live posts hold it."""
    summaries: dict[uuid.UUID, dict] = {}
    versions = await session.execute(
        select(JobDescription.job_profile_id, JobDescription.status, JobDescription.version).where(
            JobDescription.organization_id == organization_id, JobDescription.status.in_((PUBLISHED, DRAFT))
        )
    )
    for profile_id, status, version in versions:
        key = "published_version" if status == PUBLISHED else "draft_version"
        summaries.setdefault(profile_id, {})[key] = version
    counts = await session.execute(
        select(WorkerPost.job_profile_id, func.count(WorkerPost.id))
        .where(
            WorkerPost.organization_id == organization_id,
            WorkerPost.job_profile_id.is_not(None),
            WorkerPost.status == posts.ACTIVE,
        )
        .group_by(WorkerPost.job_profile_id)
    )
    for profile_id, count in counts:
        summaries.setdefault(profile_id, {})["holder_count"] = count
    return summaries


# --- Versions -------------------------------------------------------------------------------------


def _numbered(items: Iterable[Responsibility]) -> list[dict]:
    """Responsibilities as stored: each keeps its id, a new one gets one; two with one id are refused."""
    out: list[dict] = []
    seen: set[uuid.UUID] = set()
    for item in items:
        rid = item.id or uuid.uuid4()
        if rid in seen:
            raise ValidationFailedError("responsibilities", "Two responsibilities have the same id")
        seen.add(rid)
        out.append({**item.model_dump(mode="json"), "id": str(rid)})
    return out


def _requirements(items: Iterable[Requirement]) -> list[dict]:
    return [item.model_dump(mode="json", exclude_none=True) for item in items]


async def validate_requirement_skills(
    management: Optional[ManagementClient],
    organization_id: uuid.UUID,
    items: Optional[Iterable[Requirement | dict]],
) -> None:
    if not items:
        return
    codes = [
        (item.get("skill_code") if isinstance(item, dict) else item.skill_code)
        for item in items
    ]
    clean = [str(code).strip() for code in codes if code]
    if not clean:
        return
    if management is None:  # every route passes one; a caller without it can't check the codes
        raise ManagementUnavailableError()
    await validate_skill_codes(management, organization_id, clean)


def weight_total(jd: JobDescription) -> Optional[float]:
    weights = [r.get("weight_pct") for r in jd.responsibilities or [] if r.get("weight_pct") is not None]
    return round(sum(weights), 2) if weights else None


def to_response(jd: JobDescription) -> dict:
    return {
        **{column: getattr(jd, column) for column in (
            "id", "organization_id", "job_profile_id", "version", "status", "purpose", "reports_to_job_profile_id",
            "working_conditions", "change_note", "needs_reacceptance", "published_at", "published_by", "created_by",
            "created_at", "updated_at",
        )},
        "responsibilities": jd.responsibilities or [],
        "requirements": jd.requirements or [],
        "weight_total": weight_total(jd),
    }


async def _load(session: AsyncSession, organization_id: uuid.UUID, jd_id: uuid.UUID, lock: bool = False) -> JobDescription:
    stmt = select(JobDescription).where(JobDescription.organization_id == organization_id, JobDescription.id == jd_id)
    if lock:
        stmt = stmt.with_for_update()
    jd = (await session.execute(stmt)).scalar_one_or_none()
    if jd is None:
        raise JobDescriptionNotFoundError()
    return jd


async def get_job_description(session: AsyncSession, actor: Actor, jd_id: uuid.UUID) -> JobDescription:
    """A version; a draft only for those who write them (404 for anyone else)."""
    jd = await _load(session, actor.organization_id, jd_id)
    if jd.status == DRAFT and not can_write(actor):
        raise JobDescriptionNotFoundError()
    return jd


async def list_versions(session: AsyncSession, actor: Actor, profile_id: uuid.UUID) -> list[JobDescription]:
    await get_profile(session, actor.organization_id, profile_id)
    stmt = select(JobDescription).where(
        JobDescription.organization_id == actor.organization_id, JobDescription.job_profile_id == profile_id
    )
    if not can_write(actor):
        stmt = stmt.where(JobDescription.status != DRAFT)
    return list((await session.execute(stmt.order_by(JobDescription.version.desc()))).scalars().all())


async def published_for(session: AsyncSession, organization_id: uuid.UUID, profile_id: uuid.UUID) -> Optional[JobDescription]:
    return (
        await session.execute(
            select(JobDescription).where(
                JobDescription.organization_id == organization_id,
                JobDescription.job_profile_id == profile_id,
                JobDescription.status == PUBLISHED,
            )
        )
    ).scalar_one_or_none()


async def _published_in_org(session: AsyncSession, organization_id: uuid.UUID) -> list[JobDescription]:
    return list(
        (
            await session.execute(
                select(JobDescription).where(JobDescription.organization_id == organization_id, JobDescription.status == PUBLISHED)
            )
        ).scalars().all()
    )


async def _draft_for(session: AsyncSession, organization_id: uuid.UUID, profile_id: uuid.UUID) -> Optional[JobDescription]:
    return (
        await session.execute(
            select(JobDescription).where(
                JobDescription.organization_id == organization_id,
                JobDescription.job_profile_id == profile_id,
                JobDescription.status == DRAFT,
            )
        )
    ).scalar_one_or_none()


async def _next_version(session: AsyncSession, profile_id: uuid.UUID) -> int:
    highest = (
        await session.execute(select(func.max(JobDescription.version)).where(JobDescription.job_profile_id == profile_id))
    ).scalar_one_or_none()
    return (highest or 0) + 1


async def create_draft(
    session: AsyncSession, actor: Actor, profile_id: uuid.UUID, data: JobDescriptionDraftCreate
) -> JobDescription:
    _require_write(actor)
    profile = await get_profile(session, actor.organization_id, profile_id)
    if profile.status == RETIRED_PROFILE:
        raise ConflictError("This designation is retired", code="JOB_PROFILE_RETIRED")
    if await _draft_for(session, actor.organization_id, profile_id) is not None:
        raise ConflictError("This designation already has a draft job description", code="JOB_DESCRIPTION_DRAFT_EXISTS")

    draft = JobDescription(
        organization_id=actor.organization_id,
        job_profile_id=profile_id,
        version=await _next_version(session, profile_id),
        status=DRAFT,
        responsibilities=[],
        requirements=[],
        needs_reacceptance=False,
        created_by=actor.user_id,
    )
    if data.template_code and data.template_id:
        raise ValidationFailedError("template_id", "Start from one template, not two")
    if data.template_code:
        template = get_template(data.template_code)
        if template is None:
            raise ValidationFailedError("template_code", "No such starter job description")
        draft.purpose = template.purpose
        draft.responsibilities = _numbered(template.responsibilities)
        draft.requirements = _requirements(template.requirements)
    elif data.template_id:
        own = (
            await session.execute(
                select(CompanyJobDescriptionTemplate).where(
                    CompanyJobDescriptionTemplate.organization_id == actor.organization_id,
                    CompanyJobDescriptionTemplate.id == data.template_id,
                )
            )
        ).scalar_one_or_none()
        if own is None:
            raise JobDescriptionTemplateNotFoundError()
        draft.purpose = own.purpose
        draft.responsibilities = _numbered([Responsibility.model_validate(r) for r in own.responsibilities or []])
        draft.requirements = _requirements([Requirement.model_validate(r) for r in own.requirements or []])
        draft.working_conditions = own.working_conditions
    else:
        current = await published_for(session, actor.organization_id, profile_id)
        if current is not None:
            draft.purpose = current.purpose
            draft.responsibilities = list(current.responsibilities or [])
            draft.requirements = list(current.requirements or [])
            draft.reports_to_job_profile_id = current.reports_to_job_profile_id
            draft.working_conditions = current.working_conditions
    session.add(draft)
    await session.flush()
    await session.refresh(draft)  # the dates come from the database
    return draft


async def _editable_draft(session: AsyncSession, actor: Actor, jd_id: uuid.UUID) -> JobDescription:
    _require_write(actor)
    jd = await _load(session, actor.organization_id, jd_id, lock=True)
    if jd.status != DRAFT:
        raise ConflictError("A published job description cannot be changed: start a new draft", code="JOB_DESCRIPTION_PUBLISHED")
    return jd


async def update_draft(
    session: AsyncSession,
    actor: Actor,
    jd_id: uuid.UUID,
    data: JobDescriptionUpdate,
    management: Optional[ManagementClient] = None,
) -> JobDescription:
    jd = await _editable_draft(session, actor, jd_id)
    sent = data.model_fields_set
    if "purpose" in sent:
        jd.purpose = (data.purpose or "").strip() or None
    if "working_conditions" in sent:
        jd.working_conditions = (data.working_conditions or "").strip() or None
    if data.responsibilities is not None:
        jd.responsibilities = _numbered(data.responsibilities)
    if data.requirements is not None:
        await validate_requirement_skills(management, actor.organization_id, data.requirements)
        jd.requirements = _requirements(data.requirements)
    if "reports_to_job_profile_id" in sent:
        target = data.reports_to_job_profile_id
        if target is not None:
            if target == jd.job_profile_id:
                raise ValidationFailedError("reports_to_job_profile_id", "A designation cannot report to itself")
            exists = (
                await session.execute(
                    select(JobProfile.id).where(JobProfile.organization_id == actor.organization_id, JobProfile.id == target)
                )
            ).scalar_one_or_none()
            if exists is None:
                raise ValidationFailedError("reports_to_job_profile_id", "No such designation in this organization")
        jd.reports_to_job_profile_id = target
    await session.flush()
    await session.refresh(jd)
    return jd


async def delete_draft(session: AsyncSession, actor: Actor, jd_id: uuid.UUID) -> None:
    jd = await _editable_draft(session, actor, jd_id)
    await session.delete(jd)
    await session.flush()


async def publish(session: AsyncSession, actor: Actor, jd_id: uuid.UUID, data: JobDescriptionPublish) -> JobDescription:
    if not actor.has(permissions.JOB_DESCRIPTION_MANAGE):
        raise PermissionDeniedError(permissions.JOB_DESCRIPTION_MANAGE)
    jd = await _load(session, actor.organization_id, jd_id, lock=True)
    if jd.status != DRAFT:
        raise ConflictError("Only a draft can be published", code="JOB_DESCRIPTION_PUBLISHED")
    if not (jd.purpose or "").strip():
        raise ValidationFailedError("purpose", "Say why the job exists before publishing")
    if not jd.responsibilities:
        raise ValidationFailedError("responsibilities", "Add at least one responsibility before publishing")

    previous = await published_for(session, actor.organization_id, jd.job_profile_id)
    if previous is not None:
        previous.status = RETIRED
    jd.status = PUBLISHED
    jd.change_note = (data.change_note or "").strip() or None
    # The first version is always accepted by its holders; a later one only when asked for.
    jd.needs_reacceptance = previous is None or data.needs_reacceptance
    jd.published_at = datetime.now(timezone.utc)
    jd.published_by = actor.user_id
    await session.flush()
    await session.refresh(jd)

    settings = await get_settings(session, actor.organization_id)
    if jd.needs_reacceptance and _asks_acceptance(settings):
        await _ask_holders(session, actor, jd, settings, superseded=previous)
    return jd


# --- Comparing ------------------------------------------------------------------------------------


def _requirement_key(item: dict) -> tuple:
    return (
        item.get("kind"),
        (item.get("text") or "").strip().lower(),
        item.get("years"),
        item.get("required"),
        item.get("skill_code"),
        item.get("min_level"),
    )


def compare(before: JobDescription, after: JobDescription) -> dict:
    """Responsibilities are matched by id (so an edited duty is "changed"); requirements by their content."""
    old = {r["id"]: r for r in before.responsibilities or []}
    new = {r["id"]: r for r in after.responsibilities or []}
    old_reqs = {_requirement_key(r): r for r in before.requirements or []}
    new_reqs = {_requirement_key(r): r for r in after.requirements or []}
    return {
        "from_id": before.id,
        "from_job_profile_id": before.job_profile_id,
        "from_version": before.version,
        "to_id": after.id,
        "to_job_profile_id": after.job_profile_id,
        "to_version": after.version,
        "purpose_changed": (before.purpose or "") != (after.purpose or ""),
        "working_conditions_changed": (before.working_conditions or "") != (after.working_conditions or ""),
        "responsibilities": {
            "added": [r for rid, r in new.items() if rid not in old],
            "removed": [r for rid, r in old.items() if rid not in new],
            "changed": [{"before": old[rid], "after": r} for rid, r in new.items() if rid in old and old[rid] != r],
        },
        "requirements": {
            "added": [r for key, r in new_reqs.items() if key not in old_reqs],
            "removed": [r for key, r in old_reqs.items() if key not in new_reqs],
        },
    }


# --- Holders and acceptance -----------------------------------------------------------------------


async def _baseline_version(session: AsyncSession, jd: JobDescription) -> int:
    """The oldest version an acceptance must be of for `jd` to count as accepted: the last that asked for one."""
    rows = (
        await session.execute(
            select(JobDescription.version, JobDescription.needs_reacceptance).where(
                JobDescription.job_profile_id == jd.job_profile_id,
                JobDescription.status != DRAFT,
                JobDescription.version <= jd.version,
            )
        )
    ).all()
    if not rows:
        return jd.version
    first = min(version for version, _ in rows)
    return max(version for version, asks in rows if asks or version == first)


async def _accepted_versions(
    session: AsyncSession, profile_id: uuid.UUID, worker_ids: list[uuid.UUID]
) -> dict[uuid.UUID, JobDescriptionAcknowledgement]:
    """Each worker's latest acceptance of this designation's job description."""
    if not worker_ids:
        return {}
    acks = (
        await session.execute(
            select(JobDescriptionAcknowledgement).where(
                JobDescriptionAcknowledgement.job_profile_id == profile_id,
                JobDescriptionAcknowledgement.worker_id.in_(worker_ids),
            )
        )
    ).scalars().all()
    latest: dict[uuid.UUID, JobDescriptionAcknowledgement] = {}
    for ack in acks:
        if ack.worker_id not in latest or ack.version > latest[ack.worker_id].version:
            latest[ack.worker_id] = ack
    return latest


async def _live_holders(session: AsyncSession, organization_id: uuid.UUID, profile_id: uuid.UUID) -> list[tuple[WorkerPost, Worker]]:
    return list(
        (
            await session.execute(
                select(WorkerPost, Worker)
                .join(Worker, Worker.id == WorkerPost.worker_id)
                .where(
                    WorkerPost.organization_id == organization_id,
                    WorkerPost.job_profile_id == profile_id,
                    WorkerPost.status == posts.ACTIVE,
                    Worker.status != "exited",
                )
                .order_by(Worker.first_name, Worker.last_name)
            )
        ).all()
    )


async def holders(session: AsyncSession, organization_id: uuid.UUID, profile_id: uuid.UUID) -> dict:
    await get_profile(session, organization_id, profile_id)
    current = await published_for(session, organization_id, profile_id)
    rows = await _live_holders(session, organization_id, profile_id)
    latest = await _accepted_versions(session, profile_id, [worker.id for _, worker in rows])
    baseline = await _baseline_version(session, current) if current else None
    data = []
    for post, worker in rows:
        ack = latest.get(worker.id)
        data.append({
            "worker_id": worker.id,
            "worker_code": worker.worker_code,
            "name": _name(worker),
            "has_login": worker.user_id is not None,
            "post_ref": post.post_ref,
            "post_type": post.post_type,
            "unit_id": post.unit_id,
            "start_date": post.start_date,
            "job_description_id": post.job_description_id,
            "accepted_version": ack.version if ack else None,
            "accepted_at": ack.acknowledged_at if ack else None,
            "needs_acceptance": baseline is not None and (ack is None or ack.version < baseline),
        })
    return {"job_profile_id": profile_id, "published_version": current.version if current else None, "data": data}


def _ask_one(session: AsyncSession, actor: Optional[Actor], jd: JobDescription, profile_title: str, worker: Worker) -> None:
    queue_linked_task(
        session,
        worker.organization_id,
        aggregate_type="worker",
        aggregate_id=worker.id,
        link_key=_accept_link_key(worker.id, jd.id),
        event_key=ACCEPT_EVENT,
        title=f"Read and accept your job description: {profile_title}",
        subject_type="people.worker",
        subject_id=worker.id,
        task_type_code="task",
        owning_unit_id=worker.unit_id,
        assignee_user_id=worker.user_id,
        description="Open My job in self-service, read your job description and accept it.",
        created_by=actor.user_id if actor else None,
    )


async def _ask_holders(
    session: AsyncSession,
    actor: Optional[Actor],
    jd: JobDescription,
    settings: PeopleSettings,
    superseded: Optional[JobDescription] = None,
) -> None:
    """Ask every holder with a login who has not accepted this version (or a later one) to accept it."""
    if not _asks_acceptance(settings):
        return
    profile = await session.get(JobProfile, jd.job_profile_id)
    rows = await _live_holders(session, jd.organization_id, jd.job_profile_id)
    workers = {worker.id: worker for _, worker in rows if worker.user_id is not None}
    latest = await _accepted_versions(session, jd.job_profile_id, list(workers))
    for worker in workers.values():
        ack = latest.get(worker.id)
        if ack is not None and ack.version >= jd.version:
            continue
        if superseded is not None:
            queue_linked_task_close(
                session, worker.organization_id, aggregate_type="worker", aggregate_id=worker.id,
                link_key=_accept_link_key(worker.id, superseded.id), outcome="superseded",
            )
        _ask_one(session, actor, jd, profile.title, worker)


async def ask_new_holder(session: AsyncSession, actor: Optional[Actor], worker: Worker, profile: JobProfile) -> None:
    """Someone was just given a designation: ask them to accept its job description, unless they already did."""
    settings = await get_settings(session, worker.organization_id)
    if worker.user_id is None or not _asks_acceptance(settings):
        return
    current = await published_for(session, worker.organization_id, profile.id)
    if current is None:
        return
    ack = (await _accepted_versions(session, profile.id, [worker.id])).get(worker.id)
    if ack is not None and ack.version >= await _baseline_version(session, current):
        return
    _ask_one(session, actor, current, profile.title, worker)


async def own_worker(session: AsyncSession, actor: Actor) -> Worker:
    worker = (
        await session.execute(select(Worker).where(Worker.organization_id == actor.organization_id, Worker.user_id == actor.user_id))
    ).scalar_one_or_none()
    if worker is None:
        raise WorkerNotFoundError()
    return worker


async def my_job_descriptions(session: AsyncSession, actor: Actor) -> dict:
    settings = await get_settings(session, actor.organization_id)
    result = {"enabled": bool(settings.job_descriptions_enabled), "acceptance": _asks_acceptance(settings), "posts": []}
    if not settings.job_descriptions_enabled:
        return result
    worker = await own_worker(session, actor)
    for post in await posts.live_posts(session, worker):
        entry = {"post_ref": post.post_ref, "post_type": post.post_type, "title": post.title, "job_profile_id": post.job_profile_id}
        current = await published_for(session, actor.organization_id, post.job_profile_id) if post.job_profile_id else None
        if current is not None:
            ack = (await _accepted_versions(session, current.job_profile_id, [worker.id])).get(worker.id)
            entry["job_description"] = to_response(current)
            entry["accepted_version"] = ack.version if ack else None
            entry["accepted_at"] = ack.acknowledged_at if ack else None
            entry["needs_acceptance"] = result["acceptance"] and (ack is None or ack.version < await _baseline_version(session, current))
        result["posts"].append(entry)
    return result


async def acknowledge(session: AsyncSession, actor: Actor, jd_id: uuid.UUID) -> JobDescriptionAcknowledgement:
    """The caller accepts the published job description of a designation they hold."""
    settings = await get_settings(session, actor.organization_id)
    if not settings.job_descriptions_enabled:
        raise ConflictError("Job descriptions are not switched on for this company", code="JOB_DESCRIPTIONS_OFF")
    worker = await own_worker(session, actor)
    jd = await _load(session, actor.organization_id, jd_id)
    if jd.status != PUBLISHED:
        raise ConflictError("Only the published job description can be accepted", code="JOB_DESCRIPTION_NOT_PUBLISHED")
    if not any(post.job_profile_id == jd.job_profile_id for post in await posts.live_posts(session, worker)):
        raise JobDescriptionNotFoundError()
    existing = (
        await session.execute(
            select(JobDescriptionAcknowledgement).where(
                JobDescriptionAcknowledgement.worker_id == worker.id, JobDescriptionAcknowledgement.job_description_id == jd.id
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    ack = JobDescriptionAcknowledgement(
        organization_id=actor.organization_id,
        worker_id=worker.id,
        job_description_id=jd.id,
        job_profile_id=jd.job_profile_id,
        version=jd.version,
        user_id=actor.user_id,
        acknowledged_at=datetime.now(timezone.utc),
    )
    session.add(ack)
    queue_linked_task_close(
        session, actor.organization_id, aggregate_type="worker", aggregate_id=worker.id,
        link_key=_accept_link_key(worker.id, jd.id), outcome="accepted", actor_user_id=actor.user_id,
    )
    await session.flush()
    return ack


# --- Linking posts to designations ----------------------------------------------------------------


async def link_post(
    session: AsyncSession, actor: Optional[Actor], worker: Worker, post: WorkerPost, profile: Optional[JobProfile], today: date
) -> WorkerPost:
    """
    Give a post a designation, or take it away (None). The post is changed in place: this says which
    designation it is, it is not a career move. A primary post takes the designation's title, and so
    does the employee.
    """
    if profile is None:
        post.job_profile_id = None
        post.job_description_id = None
        await session.flush()
        return post
    current = await published_for(session, worker.organization_id, profile.id)
    post.job_profile_id = profile.id
    post.job_description_id = current.id if current else None
    if post.post_type == posts.PRIMARY and post.title != profile.title:
        previous = post.title
        post.title = profile.title
        posts.copy_primary_to_worker(worker, post)
        session.add(
            WorkerTimelineEvent(
                organization_id=worker.organization_id,
                worker_id=worker.id,
                event_category="role_correction",
                title=f"Designation is now {profile.title}",
                description="Linked to the designation.",
                effective_date=today,
                previous_state={"designation": previous},
                new_state={"designation": profile.title, "source": "job_profile", "job_profile_id": str(profile.id)},
            )
        )
        await queue_sync(session, worker)
    await session.flush()
    await ask_new_holder(session, actor, worker, profile)
    return post


async def title_matches(session: AsyncSession, organization_id: uuid.UUID) -> list[dict]:
    """Live posts with no designation whose title is an active designation's title, ignoring case and spaces."""
    profiles = (
        await session.execute(
            select(JobProfile).where(JobProfile.organization_id == organization_id, JobProfile.status == ACTIVE_PROFILE)
        )
    ).scalars().all()
    by_title: dict[str, JobProfile] = {}
    duplicated: set[str] = set()
    for profile in profiles:
        key = " ".join(profile.title.lower().split())
        if key in by_title:
            duplicated.add(key)  # two designations with one title: which one is meant is not clear
        by_title[key] = profile
    rows = (
        await session.execute(
            select(WorkerPost, Worker)
            .join(Worker, Worker.id == WorkerPost.worker_id)
            .where(
                WorkerPost.organization_id == organization_id,
                WorkerPost.status == posts.ACTIVE,
                WorkerPost.job_profile_id.is_(None),
                Worker.status != "exited",
            )
        )
    ).all()
    matches = []
    for post, worker in rows:
        key = " ".join((post.title or "").lower().split())
        profile = by_title.get(key)
        if profile is None or key in duplicated:
            continue
        matches.append({
            "worker_id": worker.id, "name": _name(worker), "post_ref": post.post_ref, "post_type": post.post_type,
            "title": post.title, "job_profile_id": profile.id, "job_profile_title": profile.title,
            "_post": post, "_worker": worker, "_profile": profile,
        })
    return matches


async def link_title_matches(session: AsyncSession, actor: Actor, today: date) -> list[dict]:
    matches = await title_matches(session, actor.organization_id)
    for match in matches:
        await link_post(session, actor, match["_worker"], match["_post"], match["_profile"], today)
    return matches


# --- Job openings ---------------------------------------------------------------------------------


def as_text(jd: JobDescription) -> str:
    """A job description as plain text, for a job posting."""
    parts = []
    if jd.purpose:
        parts.append(jd.purpose.strip())
    if jd.responsibilities:
        parts.append("Responsibilities:\n" + "\n".join(f"- {r['text']}" for r in jd.responsibilities))
    if jd.requirements:
        lines = []
        for r in jd.requirements:
            years = f" ({r['years']}+ years)" if r.get("years") else ""
            optional = " (preferred)" if not r.get("required", True) else ""
            lines.append(f"- {r['text']}{years}{optional}")
        parts.append("Requirements:\n" + "\n".join(lines))
    if jd.working_conditions:
        parts.append("Working conditions: " + jd.working_conditions.strip())
    return "\n\n".join(parts)


async def for_position(session: AsyncSession, organization_id: uuid.UUID, position_id: Optional[uuid.UUID]) -> Optional[JobDescription]:
    """The published job description of a seat's designation, when job descriptions are on."""
    if position_id is None or not (await get_settings(session, organization_id)).job_descriptions_enabled:
        return None
    profile_id = (
        await session.execute(select(Position.job_profile_id).where(Position.organization_id == organization_id, Position.id == position_id))
    ).scalar_one_or_none()
    if profile_id is None:
        return None
    return await published_for(session, organization_id, profile_id)


# --- Import ---------------------------------------------------------------------------------------


def _check_row(row, known: dict[str, JobProfile], new_profiles: dict[str, dict]) -> tuple[list[str], Optional[dict]]:
    errors: list[str] = []
    code = (row.designation_code or "").upper()
    if not code:
        errors.append("designation_code is required")
    elif len(code) > 50:
        errors.append("designation_code is longer than 50 characters")
    elif code in known:
        if known[code].status == RETIRED_PROFILE:
            errors.append(f"Designation {code} is retired")
    else:
        spec = new_profiles.setdefault(code, {"title": None, "job_family": None, "job_level": None})
        for field, value in (("title", row.designation), ("job_family", row.job_family), ("job_level", row.level)):
            spec[field] = spec[field] or value
        if not row.designation and not spec["title"]:
            errors.append(f"Designation {code} is new: give its name (designation)")
    if not row.responsibility:
        errors.append("responsibility is required")
    elif len(row.responsibility) > 1000:
        errors.append("responsibility is longer than 1000 characters")
    frequency = (row.frequency or "").lower().replace(" ", "_").replace("-", "_") or None
    if frequency is not None and frequency not in FREQUENCIES:
        errors.append(f"frequency must be one of {', '.join(FREQUENCIES)}")
    weight = None
    if row.weight_pct is not None:
        try:
            weight = float(Decimal(row.weight_pct.rstrip("%")))
        except InvalidOperation:
            errors.append("weight_pct is not a number")
        else:
            if not 0 <= weight <= 100:
                errors.append("weight_pct must be between 0 and 100")
    for field, value, limit in (("area", row.area, 100), ("measure", row.measure, 255), ("target", row.target, 100)):
        if value and len(value) > limit:
            errors.append(f"{field} is longer than {limit} characters")
    if errors:
        return errors, None
    return [], {
        "code": code,
        "responsibility": Responsibility(
            area=row.area, text=row.responsibility, frequency=frequency, weight_pct=weight, measure=row.measure, target=row.target
        ),
    }


async def import_rows(session: AsyncSession, actor: Actor, data: JobDescriptionImportCreate) -> dict:
    """
    Every row is checked first; with `apply`, and only when no row has an error, everything is written at
    once: missing designations are made, and each designation's draft gets the rows' responsibilities in
    file order (replacing the draft's list; a designation with no draft gets a new one).
    """
    known = {
        p.job_code.upper(): p
        for p in (await session.execute(select(JobProfile).where(JobProfile.organization_id == actor.organization_id))).scalars()
    }
    new_profiles: dict[str, dict] = {}
    results, by_code = [], {}
    for index, row in enumerate(data.rows, start=1):
        errors, checked = _check_row(row, known, new_profiles)
        results.append({"row": index, "designation_code": (row.designation_code or "").upper() or None, "errors": errors})
        if checked:
            by_code.setdefault(checked["code"], []).append(checked["responsibility"])
    for spec in new_profiles.values():
        if spec["title"] and not (spec["job_family"] and spec["job_level"]):
            spec["job_family"] = spec["job_family"] or "General"
            spec["job_level"] = spec["job_level"] or "L1"
    error_rows = sum(1 for r in results if r["errors"])
    summary = {
        "applied": False,
        "rows": results,
        "error_rows": error_rows,
        "designations_created": len(new_profiles),
        "drafts_written": len(by_code),
    }
    if not data.apply or error_rows:
        return summary

    for code, spec in new_profiles.items():
        profile = JobProfile(
            organization_id=actor.organization_id, job_code=code, title=spec["title"][:255],
            job_family=spec["job_family"][:100], job_level=spec["job_level"][:50], status=ACTIVE_PROFILE, default_role_codes=[],
        )
        session.add(profile)
        known[code] = profile
    await session.flush()
    for code, items in by_code.items():
        profile = known[code]
        draft = await _draft_for(session, actor.organization_id, profile.id)
        if draft is None:
            draft = await create_draft(session, actor, profile.id, JobDescriptionDraftCreate())
        draft.responsibilities = _numbered(items)
    await session.flush()
    summary["applied"] = True
    return summary


async def skill_requirements_for_workers(
    session: AsyncSession,
    actor: Actor,
    unit_id: Optional[uuid.UUID] = None,
    worker_id: Optional[uuid.UUID] = None,
    permissions_checked: tuple[str, ...] = (),
) -> list[dict]:
    """Published job description skill requirements per active worker and linked post."""
    if unit_id is None and worker_id is None:
        raise ValidationFailedError("unit_id", "Pick a unit or an employee")
    stmt = (
        select(Worker.id, Worker.user_id, Worker.unit_id, WorkerPost.job_profile_id, JobDescription.requirements)
        .join(WorkerPost, WorkerPost.worker_id == Worker.id)
        .join(
            JobDescription,
            (JobDescription.job_profile_id == WorkerPost.job_profile_id)
            & (JobDescription.organization_id == actor.organization_id)
            & (JobDescription.status == PUBLISHED),
        )
        .where(
            Worker.organization_id == actor.organization_id,
            Worker.status != "exited",
            WorkerPost.status == posts.ACTIVE,
            WorkerPost.job_profile_id.is_not(None),
        )
    )
    if unit_id is not None:
        stmt = stmt.where(Worker.unit_id == unit_id)
    if worker_id is not None:
        stmt = stmt.where(Worker.id == worker_id)
    if permissions_checked:
        scope_cond = worker_scope(actor, *permissions_checked).condition()
        if scope_cond is not None:
            stmt = stmt.where(scope_cond)

    rows = (await session.execute(stmt)).all()
    items: list[dict] = []
    seen: set[tuple] = set()
    for worker_id, user_id, w_unit_id, profile_id, reqs in rows:
        for req in reqs or []:
            if req.get("kind") != "skill" or not req.get("skill_code"):
                continue
            code = str(req["skill_code"]).strip()
            key = (worker_id, profile_id, code)
            if key in seen:
                continue
            seen.add(key)
            items.append({
                "worker_id": worker_id,
                "user_id": user_id,
                "unit_id": w_unit_id,
                "job_profile_id": profile_id,
                "skill_code": code,
                "min_level": req.get("min_level"),
                "text": req.get("text") or code,
                "required": req.get("required", True) is not False,
            })
    return items
