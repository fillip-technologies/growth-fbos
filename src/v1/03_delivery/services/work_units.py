"""Business logic for the Work units module (work unit types, templates,
work units, milestones, risks and change requests).

Simplification note: creating a work unit from a template is documented as
copying "phases, milestones and packages from the published template
version". The spec types the template version's ``structure`` field as a
bare JSON ``object`` with no published schema, so there is no fixed shape to
copy from. This service accepts an optional, best-effort shape
(``{"phases": [...], "milestones": [...], "packages": [...]}``, each item
using the same field names as the corresponding response schema, plus a
milestone's ``offset_days`` from the project's start and a package's
``owner_unit_id``) and copies whatever is present, ignoring values it can't
use; an organization free to shape ``structure`` however it
likes would need a real template-authoring contract, which is out of scope
here.

List responses load related rows (types, templates, budgets, deliverables) for the whole
page in one query each, never one query per row.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import ColumnElement, and_, case, func, or_, select
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    BaselineChangeRequiresCrError,
    BuiltInReadOnlyError,
    ChangeRequestNotFoundError,
    ClientRequiredError,
    ContractAlreadyHasProjectError,
    ContractCustomerMismatchError,
    ContractNotFoundError,
    ContractNotLinkableError,
    DuplicateCodeError,
    InvalidStateTransitionError,
    MilestoneNotFoundError,
    PhaseNotFoundError,
    PreconditionRequiredError,
    ProjectAlreadyHasContractError,
    RiskNotFoundError,
    TaskTypeNotFoundError,
    TemplateInvalidError,
    TemplateNotFoundError,
    TemplateNotPublishedError,
    TemplateRetiredError,
    TemplateVersionNotFoundError,
    ValidationFailedError,
    VersionConflictError,
    VersionNotDraftError,
    WorkUnitHasOpenItemsError,
    WorkUnitNotFoundError,
    WorkUnitTypeNotFoundError,
    WorkstreamFollowsProjectError,
)
from models.control_register import ChangeRequest, Closure, Risk
from models.delivery import Deliverable, Milestone, Phase, WorkPackage
from models.financial import WorkBudget
from models.task import Task
from models.task_tracking import TaskReview, TimeEntry
from models.work_unit import WorkUnit, WorkUnitMember, WorkUnitPeriod
from services.project_categories import (
    PrefetchedCategoryContext,
    prefetch_category_context,
    sync_project_category_tasks,
)
from models.work_unit_template import WorkTemplate, WorkTemplateVersion, WorkUnitType
from models.work_unit_tracking import ProgressSnapshot, StatusHistory
from schemas.common import Money, PageResponse
from schemas.work_units import (
    ProjectMonthResponse,
    ChangeRequestApprove,
    ChangeRequestCreate,
    ChangeRequestProject,
    ChangeRequestResponse,
    DeliverableResponse,
    MemberResponse,
    MembersReplace,
    TeamMemberResponse,
    MilestoneAccept,
    MilestoneCreate,
    MilestoneReject,
    MilestoneResponse,
    MilestoneSubmit,
    MilestoneUpdate,
    PeriodResponse,
    ProgressResponse,
    RiskCreate,
    RiskResponse,
    RiskUpdate,
    WorkTemplateCreate,
    WorkTemplateResponse,
    WorkTemplateUpdate,
    WorkTemplateVersionCreate,
    WorkTemplateVersionResponse,
    WorkPackageResponse,
    WorkUnitCategoryAttributesUpdate,
    WorkUnitContractLink,
    WorkUnitCreate,
    WorkUnitRef,
    WorkUnitResponse,
    WorkstreamCreate,
    WorkUnitStatusChange,
    WorkUnitSummaryResponse,
    WorkUnitTypeCreate,
    WorkUnitTypeResponse,
    WorkUnitTypeUpdate,
    WorkUnitUpdate,
)
from services import billing_milestones, project_price
from services.codes import next_change_request_no, next_work_unit_code
from services.ongoing import is_ongoing_type, ongoing_type_ids
from services.pagination import paginate
from services.period_summary import list_periods
from services.periods import attach_waiting_tasks, period_for, require_no_missed_tasks
from services.refs import client_ref, unit_ref, user_ref, vertical_ref
from services.revenue_client import ContractRef
from services.tasks import PROJECT_ENDS_RULES, WORK_UNIT_SUBJECT, end_project_rules, own_tasks, task_type_by_code
from schemas.template_structure import TemplateStructure, is_structure_v2

logger = logging.getLogger(__name__)

WORK_UNIT_TRANSITIONS: dict[str, set[str]] = {
    "draft": {"planned", "active", "cancelled"},
    "planned": {"active", "on_hold", "cancelled"},
    "active": {"on_hold", "completed", "cancelled"},
    "on_hold": {"active", "cancelled"},
    "completed": {"closed"},
    "closed": set(),
    "cancelled": set(),
}
_CLOSED_RISK_STATUSES = ("closed", "occurred")
_CLOSED_CHANGE_REQUEST_STATUSES = ("implemented", "rejected", "withdrawn")


def _check_if_match(if_match: Optional[str], current_version: int) -> None:
    if if_match is None:
        raise PreconditionRequiredError()
    expected = if_match.strip(' "').replace("W/", "")
    if not expected.isdigit() or int(expected) != current_version:
        raise VersionConflictError(current_version)


# --- Work unit types & templates -----------------------------------------


def _visible_types(org_id: uuid.UUID):
    """The organization's own work unit types plus the built-in ones every organization shares."""
    return or_(WorkUnitType.organization_id == org_id, WorkUnitType.organization_id.is_(None))


async def _find_work_unit_type(session: AsyncSession, org_id: uuid.UUID, code: str) -> WorkUnitType:
    unit_type = (
        await session.execute(select(WorkUnitType).where(_visible_types(org_id), WorkUnitType.code == code))
    ).scalars().first()
    if not unit_type:
        raise WorkUnitTypeNotFoundError(code)
    return unit_type


async def list_work_unit_types(
    session: AsyncSession, org_id: uuid.UUID, limit: int, cursor: Optional[str]
) -> PageResponse[WorkUnitTypeResponse]:
    query = select(WorkUnitType).where(_visible_types(org_id))
    rows, page = await paginate(session, query, WorkUnitType, limit, cursor, order_by=WorkUnitType.code)
    return PageResponse(data=[_work_unit_type_response(r) for r in rows], page=page)


def _work_unit_type_response(unit_type: WorkUnitType) -> WorkUnitTypeResponse:
    return WorkUnitTypeResponse(
        id=unit_type.id,
        code=unit_type.code,
        name=unit_type.name,
        category=unit_type.category,
        requires_client=unit_type.requires_client,
        built_in=unit_type.organization_id is None,
    )


async def create_work_unit_type(
    session: AsyncSession, org_id: uuid.UUID, data: WorkUnitTypeCreate
) -> WorkUnitTypeResponse:
    # A code may exist once among the organization's types and the built-ins, so a lookup
    # by code always finds exactly one type.
    taken = (await session.execute(select(WorkUnitType.id).where(_visible_types(org_id), WorkUnitType.code == data.code))).first()
    if taken:
        raise DuplicateCodeError(data.code)
    unit_type = WorkUnitType(organization_id=org_id, **data.model_dump())
    session.add(unit_type)
    await session.flush()
    return _work_unit_type_response(unit_type)


async def update_work_unit_type(
    session: AsyncSession, org_id: uuid.UUID, type_id: uuid.UUID, data: WorkUnitTypeUpdate
) -> WorkUnitTypeResponse:
    unit_type = (
        await session.execute(select(WorkUnitType).where(_visible_types(org_id), WorkUnitType.id == type_id))
    ).scalars().first()
    if not unit_type:
        raise WorkUnitTypeNotFoundError(str(type_id))
    if unit_type.organization_id is None:
        raise BuiltInReadOnlyError(unit_type.code)
    for field, value in data.model_dump(exclude_unset=True).items():
        if value is not None:
            setattr(unit_type, field, value)
    await session.flush()
    return _work_unit_type_response(unit_type)


async def create_template(session: AsyncSession, org_id: uuid.UUID, data: WorkTemplateCreate) -> WorkTemplateResponse:
    taken = (
        await session.execute(
            select(WorkTemplate.id).where(WorkTemplate.organization_id == org_id, WorkTemplate.code == data.code)
        )
    ).first()
    if taken:
        raise DuplicateCodeError(data.code)
    unit_type = await _find_work_unit_type(session, org_id, data.work_unit_type_code)
    template = WorkTemplate(
        organization_id=org_id, work_unit_type_id=unit_type.id, owning_unit_id=data.owning_unit_id,
        code=data.code, name=data.name, status="active",
    )
    session.add(template)
    await session.flush()
    return (await _template_responses(session, [template]))[0]


async def update_template(
    session: AsyncSession, org_id: uuid.UUID, template_code: str, data: WorkTemplateUpdate
) -> WorkTemplateResponse:
    """Rename a template, give it to another team, or retire it (or bring it back). Its code, its
    kind of project and its versions don't change; projects already made from it keep theirs."""
    template = await _get_template_by_code(session, org_id, template_code)
    changes = data.model_dump(exclude_unset=True)
    if changes.get("name") is not None:
        template.name = changes["name"]
    if changes.get("owning_unit_id") is not None:
        template.owning_unit_id = changes["owning_unit_id"]
    if changes.get("status") is not None:
        template.status = changes["status"]
    await session.flush()
    return (await _template_responses(session, [template]))[0]


async def list_template_versions(
    session: AsyncSession, org_id: uuid.UUID, template_code: str, limit: int, cursor: Optional[str]
) -> PageResponse[WorkTemplateVersionResponse]:
    template = await _get_template_by_code(session, org_id, template_code)
    query = select(WorkTemplateVersion).where(WorkTemplateVersion.template_id == template.id)
    rows, page = await paginate(
        session, query, WorkTemplateVersion, limit, cursor, order_by=WorkTemplateVersion.version_no, descending=True
    )
    return PageResponse(data=[_to_template_version_response(v, template.code) for v in rows], page=page)


async def list_templates(
    session: AsyncSession,
    org_id: uuid.UUID,
    status: Optional[str],
    limit: int,
    cursor: Optional[str],
    owning_unit_ids: Optional[list[uuid.UUID]] = None,
) -> PageResponse[WorkTemplateResponse]:
    query = select(WorkTemplate).where(WorkTemplate.organization_id == org_id)
    if owning_unit_ids:
        # Those teams' templates, and the whole company's (made before teams kept them).
        query = query.where(or_(WorkTemplate.owning_unit_id.in_(owning_unit_ids), WorkTemplate.owning_unit_id.is_(None)))
    if status is not None:
        query = query.where(WorkTemplate.status == status)
    rows, page = await paginate(session, query, WorkTemplate, limit, cursor, order_by=WorkTemplate.code)
    return PageResponse(data=await _template_responses(session, rows), page=page)


async def _get_template_by_code(session: AsyncSession, org_id: uuid.UUID, template_code: str) -> WorkTemplate:
    # Templates are always the organization's own: nothing global can be versioned from here.
    res = await session.execute(
        select(WorkTemplate).where(WorkTemplate.organization_id == org_id, WorkTemplate.code == template_code)
    )
    template = res.scalars().first()
    if not template:
        raise TemplateNotFoundError(template_code)
    return template


async def _template_responses(session: AsyncSession, templates: list[WorkTemplate]) -> list[WorkTemplateResponse]:
    if not templates:
        return []
    type_codes = dict(
        (
            await session.execute(
                select(WorkUnitType.id, WorkUnitType.code).where(
                    WorkUnitType.id.in_({t.work_unit_type_id for t in templates})
                )
            )
        ).all()
    )
    # The version a new project copies is each template's latest published one.
    published: dict[uuid.UUID, int] = {}
    rows = await session.execute(
        select(WorkTemplateVersion.template_id, WorkTemplateVersion.version_no)
        .where(
            WorkTemplateVersion.template_id.in_({t.id for t in templates}),
            WorkTemplateVersion.status == "published",
        )
        .order_by(WorkTemplateVersion.version_no)
    )
    for template_id, version_no in rows.all():
        published[template_id] = version_no
    return [
        WorkTemplateResponse(
            id=template.id,
            code=template.code,
            name=template.name,
            work_unit_type_code=type_codes[template.work_unit_type_id],
            owning_unit=unit_ref(template.owning_unit_id),
            status=template.status,
            published_version_no=published.get(template.id),
        )
        for template in templates
    ]


async def create_template_version(
    session: AsyncSession, org_id: uuid.UUID, template_code: str, data: WorkTemplateVersionCreate
) -> WorkTemplateVersionResponse:
    template = await _get_template_by_code(session, org_id, template_code)
    await _check_ongoing_blocks(session, template, data.structure)
    await _check_task_types(session, org_id, data.structure)
    res = await session.execute(
        select(func.max(WorkTemplateVersion.version_no)).where(WorkTemplateVersion.template_id == template.id)
    )
    last_version_no = res.scalar_one() or 0

    version = WorkTemplateVersion(
        template_id=template.id,
        version_no=last_version_no + 1,
        structure=data.structure.model_dump(mode="json"),
        status="draft",
    )
    session.add(version)
    await session.flush()
    return _to_template_version_response(version, template.code)


async def _check_ongoing_blocks(
    session: AsyncSession, template: WorkTemplate, structure: TemplateStructure
) -> None:
    """Ongoing streams are only allowed inside ongoing (retainer) templates."""
    ongoing_blocks = [m for m in structure.milestones if m.ongoing]
    if not ongoing_blocks:
        return
    unit_type = await session.get(WorkUnitType, template.work_unit_type_id)
    if unit_type is not None and is_ongoing_type(unit_type):
        return
    raise ValidationFailedError(
        f"milestones.{ongoing_blocks[0].key}.ongoing",
        "Only an ongoing (retainer) template can have ongoing workstreams.",
    )


async def _check_task_types(session: AsyncSession, org_id: uuid.UUID, structure: TemplateStructure) -> None:
    """Every task's type is one the organization can use, so installing never fails on it."""
    for code in sorted(structure.task_type_codes()):
        try:
            await task_type_by_code(session, org_id, code)
        except TaskTypeNotFoundError:
            raise TemplateInvalidError(f"There is no task type '{code}'.") from None


async def publish_template_version(
    session: AsyncSession, org_id: uuid.UUID, template_code: str, version_no: int, if_match: Optional[str]
) -> WorkTemplateVersionResponse:
    template = await _get_template_by_code(session, org_id, template_code)
    version = await _get_template_version(session, template, version_no)

    if if_match is None:
        raise PreconditionRequiredError()

    if version.status != "draft":
        raise VersionNotDraftError(version_no)
    if is_structure_v2(version.structure) and not version.structure.get("milestones"):
        raise TemplateInvalidError("Add at least one milestone before publishing.")

    # A retired template stays retired: bringing it back is a decision of its own (PATCH).
    version.status = "published"
    version.published_at = datetime.now(timezone.utc)
    await session.flush()
    return _to_template_version_response(version, template.code)


async def _get_template_version(session: AsyncSession, template: WorkTemplate, version_no: int) -> WorkTemplateVersion:
    res = await session.execute(
        select(WorkTemplateVersion).where(
            WorkTemplateVersion.template_id == template.id, WorkTemplateVersion.version_no == version_no
        )
    )
    version = res.scalars().first()
    if not version:
        raise TemplateVersionNotFoundError(version_no)
    return version


async def _published_version(
    session: AsyncSession, template: WorkTemplate, version_no: Optional[int]
) -> WorkTemplateVersion:
    """The version a new project copies: the one asked for, or the latest published."""
    if version_no is not None:
        version = await _get_template_version(session, template, version_no)
        if version.status != "published":
            raise TemplateNotPublishedError()
        return version
    version = (
        await session.execute(
            select(WorkTemplateVersion)
            .where(WorkTemplateVersion.template_id == template.id, WorkTemplateVersion.status == "published")
            .order_by(WorkTemplateVersion.version_no.desc())
        )
    ).scalars().first()
    if not version:
        raise TemplateNotPublishedError()
    return version


def _to_template_version_response(version: WorkTemplateVersion, template_code: str) -> WorkTemplateVersionResponse:
    return WorkTemplateVersionResponse(
        id=version.id,
        template_code=template_code,
        version_no=version.version_no,
        status=version.status,
        structure=version.structure or {},
        published_at=version.published_at,
    )


# --- Work units --------------------------------------------------------


async def _work_unit_responses(session: AsyncSession, work_units: list[WorkUnit]) -> list[WorkUnitResponse]:
    """Responses for a page of work units, loading what they refer to once for the whole page."""
    if not work_units:
        return []
    work_unit_ids = [w.id for w in work_units]
    unit_types = {
        t.id: t
        for t in (
            await session.execute(
                select(WorkUnitType).where(WorkUnitType.id.in_({w.work_unit_type_id for w in work_units}))
            )
        ).scalars()
    }

    template_by_version: dict[uuid.UUID, WorkTemplate] = {}
    version_ids = {w.template_version_id for w in work_units if w.template_version_id is not None}
    if version_ids:
        template_by_version = dict(
            (
                await session.execute(
                    select(WorkTemplateVersion.id, WorkTemplate)
                    .join(WorkTemplate, WorkTemplate.id == WorkTemplateVersion.template_id)
                    .where(WorkTemplateVersion.id.in_(version_ids))
                )
            ).all()
        )
    templates = list({t.id: t for t in template_by_version.values()}.values())
    template_responses = {r.id: r for r in await _template_responses(session, templates)}

    # The latest budget version of each work unit.
    budgets = {
        b.work_unit_id: b
        for b in (
            await session.execute(
                select(WorkBudget).where(WorkBudget.work_unit_id.in_(work_unit_ids)).order_by(WorkBudget.version_no)
            )
        ).scalars()
    }

    progress = dict(
        (await session.execute(select(WorkUnit.id, progress_pct(today=date.today())).where(WorkUnit.id.in_(work_unit_ids)))).all()
    )
    parent_ids = {w.parent_work_unit_id for w in work_units if w.parent_work_unit_id}
    parents = (
        {p.id: p for p in (await session.execute(select(WorkUnit).where(WorkUnit.id.in_(parent_ids)))).scalars()}
        if parent_ids
        else {}
    )
    workstream_counts = dict(
        (
            await session.execute(
                select(WorkUnit.parent_work_unit_id, func.count())
                .where(WorkUnit.parent_work_unit_id.in_(work_unit_ids))
                .group_by(WorkUnit.parent_work_unit_id)
            )
        ).all()
    )

    responses = []
    for work_unit in work_units:
        template = template_by_version.get(work_unit.template_version_id)
        budget = budgets.get(work_unit.id)
        responses.append(
            WorkUnitResponse(
                id=work_unit.id,
                code=work_unit.code,
                name=work_unit.name,
                objective=work_unit.objective,
                type=_work_unit_type_response(unit_types[work_unit.work_unit_type_id]),
                template=template_responses[template.id] if template else None,
                status=work_unit.status,
                priority=work_unit.priority,
                health=work_unit.health,
                progress_pct=float(progress.get(work_unit.id) or 0),
                owning_unit=unit_ref(work_unit.owning_unit_id),
                vertical=vertical_ref(work_unit.vertical_id),
                client=client_ref(work_unit.client_id),
                contract={"id": str(work_unit.contract_id)} if work_unit.contract_id else None,
                partner_organization_id=work_unit.partner_organization_id,
                manager=user_ref(work_unit.manager_user_id),
                planned_start=work_unit.planned_start,
                planned_end=work_unit.planned_end,
                ongoing=is_ongoing_type(unit_types[work_unit.work_unit_type_id]),
                actual_start=work_unit.actual_start,
                actual_end=work_unit.actual_end,
                billable=work_unit.billable,
                budget=_budget_amounts(budget),
                currency=work_unit.currency or "INR",
                agreed_price=work_unit.agreed_price,
                agreed_gst_pct=work_unit.agreed_gst_pct,
                plan_installed_at=work_unit.template_installed_at,
                needs_setup=needs_setup(work_unit),
                attributes=work_unit.attributes or {},
                parent=_parent_ref(parents.get(work_unit.parent_work_unit_id)),
                workstream_count=int(workstream_counts.get(work_unit.id, 0)),
                version=work_unit.version,
                created_at=work_unit.created_at,
                updated_at=work_unit.updated_at,
            )
        )
    return responses


def _parent_ref(parent: Optional[WorkUnit]) -> Optional[WorkUnitRef]:
    return WorkUnitRef(id=parent.id, code=parent.code, name=parent.name) if parent else None


def _budget_amounts(budget: Optional[WorkBudget]) -> dict:
    if budget is None:
        return {}
    return {
        "planned": Money(amount=budget.planned_amount, currency=budget.currency).model_dump(mode="json"),
        "approved": Money(amount=budget.approved_amount, currency=budget.currency).model_dump(mode="json"),
    }


async def _work_unit_response(session: AsyncSession, work_unit: WorkUnit) -> WorkUnitResponse:
    return (await _work_unit_responses(session, [work_unit]))[0]


_SETUP_DONE_STATUSES = ("completed", "closed", "cancelled")


def needs_setup(work_unit: WorkUnit) -> bool:
    """Waiting for its team head to install a template (T6)."""
    return (
        work_unit.setup_requested_at is not None
        and work_unit.template_installed_at is None
        and work_unit.status not in _SETUP_DONE_STATUSES
    )


async def list_work_units(
    session: AsyncSession,
    org_id: uuid.UUID,
    status: Optional[str],
    owning_unit_id: Optional[uuid.UUID],
    vertical_id: Optional[uuid.UUID],
    client_id: Optional[uuid.UUID],
    manager_user_id: Optional[uuid.UUID],
    health: Optional[str],
    q: Optional[str],
    limit: int,
    cursor: Optional[str],
    view: Optional["ProjectView"] = None,
    contract_id: Optional[uuid.UUID] = None,
    top_level: bool = False,
    parent_id: Optional[uuid.UUID] = None,
    setup_needed: Optional[bool] = None,
    page: Optional[int] = None,
) -> PageResponse[WorkUnitResponse]:
    """
    Projects matching the filters; only those in `view` when someone may not see every project.
    `top_level` leaves workstreams out (they show under their project); `parent_id` lists one
    project's workstreams.
    """
    query = select(WorkUnit).where(WorkUnit.organization_id == org_id)
    if top_level:
        query = query.where(WorkUnit.parent_work_unit_id.is_(None))
    if setup_needed:
        query = query.where(
            WorkUnit.setup_requested_at.is_not(None),
            WorkUnit.template_installed_at.is_(None),
            WorkUnit.status.notin_(_SETUP_DONE_STATUSES),
        )
    if parent_id is not None:
        query = query.where(WorkUnit.parent_work_unit_id == parent_id)
    if view is not None:
        query = query.where(visible_work_units(org_id, view))
    if status is not None:
        query = query.where(WorkUnit.status == status)
    if owning_unit_id is not None:
        query = query.where(WorkUnit.owning_unit_id == owning_unit_id)
    if vertical_id is not None:
        query = query.where(WorkUnit.vertical_id == vertical_id)
    if client_id is not None:
        query = query.where(WorkUnit.client_id == client_id)
    if contract_id is not None:
        query = query.where(WorkUnit.contract_id == contract_id)
    if manager_user_id is not None:
        query = query.where(WorkUnit.manager_user_id == manager_user_id)
    if health is not None:
        query = query.where(WorkUnit.health == health)
    if q:
        term = f"%{q}%"
        query = query.where((WorkUnit.name.ilike(term)) | (WorkUnit.code.ilike(term)))

    rows, meta = await paginate(
        session, query, WorkUnit, limit, cursor, order_by=WorkUnit.created_at, descending=True, page=page
    )
    return PageResponse(data=await _work_unit_responses(session, rows), page=meta)


async def _type_and_template_version(
    session: AsyncSession, org_id: uuid.UUID, data: WorkUnitCreate
) -> tuple[WorkUnitType, Optional[WorkTemplateVersion]]:
    """What a new work unit is: a template's type and published version, or just a type."""
    if not data.template_code:
        return await _find_work_unit_type(session, org_id, data.work_unit_type_code), None

    template = await _get_template_by_code(session, org_id, data.template_code)
    if template.status != "active":
        raise TemplateRetiredError(template.code)
    version = await _published_version(session, template, data.template_version_no)
    unit_type = await session.get(WorkUnitType, template.work_unit_type_id)
    if data.work_unit_type_code and data.work_unit_type_code != unit_type.code:
        raise ValidationFailedError("work_unit_type_code", f"The template makes '{unit_type.code}' projects")
    return unit_type, version


async def create_work_unit(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    data: WorkUnitCreate,
    *,
    category_ctx: Optional[PrefetchedCategoryContext] = None,
) -> WorkUnitResponse:
    """A project, with its workstreams if given; or, with `parent_work_unit_id`, a workstream of a project."""
    parent = None
    if data.parent_work_unit_id is not None:
        parent = await _get_work_unit(session, org_id, data.parent_work_unit_id)
        if parent.parent_work_unit_id is not None or data.workstreams:
            raise ValidationFailedError("parent_work_unit_id", "Workstreams belong to a project, one level deep")

    work_unit = await _new_work_unit(session, org_id, user_id, data, parent)
    project_type = (await session.get(WorkUnitType, work_unit.work_unit_type_id)).code
    if category_ctx is not None and parent is None:
        await sync_project_category_tasks(
            session,
            org_id,
            work_unit,
            project_type,
            category_ctx,
            actor_user_id=user_id,
            create_missing=True,
        )
    if data.workstreams:
        for stream in data.workstreams:
            await _new_work_unit(session, org_id, user_id, _workstream_create(data, stream, project_type), work_unit)
    return await _work_unit_response(session, work_unit)


def _workstream_create(project: WorkUnitCreate, stream: WorkstreamCreate, project_type: str) -> WorkUnitCreate:
    """A workstream shares its project's customer, contract, sale, dates and terms; its team and manager are its own."""
    same_type = None if stream.template_code else (stream.work_unit_type_code or project_type)
    return WorkUnitCreate(
        template_code=stream.template_code,
        work_unit_type_code=same_type,
        name=stream.name,
        objective=stream.objective,
        owning_unit_id=stream.owning_unit_id,
        vertical_id=stream.vertical_id,
        client_id=project.client_id,
        contract_id=project.contract_id,
        partner_organization_id=project.partner_organization_id,
        manager_user_id=stream.manager_user_id,
        planned_start=project.planned_start,
        planned_end=project.planned_end,
        priority=project.priority,
        billable=project.billable,
        deal_id=project.deal_id,
    )


async def _new_work_unit(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, data: WorkUnitCreate, parent: Optional[WorkUnit]
) -> WorkUnit:
    unit_type, template_version = await _type_and_template_version(session, org_id, data)
    client_id = data.client_id or (parent.client_id if parent else None)
    if unit_type.requires_client and client_id is None:
        raise ClientRequiredError()
    if data.planned_end is None and not is_ongoing_type(unit_type):
        raise ValidationFailedError("planned_end", "A due date is needed, except for an ongoing project")

    work_unit = WorkUnit(
        organization_id=org_id,
        parent_work_unit_id=parent.id if parent else None,
        code=await next_work_unit_code(session, org_id),
        name=data.name,
        objective=data.objective,
        work_unit_type_id=unit_type.id,
        template_version_id=template_version.id if template_version else None,
        # Made from a template to install (T5): it waits for its team head to set it up.
        setup_requested_at=datetime.now(timezone.utc) if template_version and is_structure_v2(template_version.structure) else None,
        vertical_id=data.vertical_id,
        owning_unit_id=data.owning_unit_id,
        client_id=client_id,
        contract_id=data.contract_id or (parent.contract_id if parent else None),
        deal_id=data.deal_id or (parent.deal_id if parent else None),
        partner_organization_id=_partner(org_id, data.partner_organization_id),
        manager_user_id=data.manager_user_id,
        planned_start=data.planned_start,
        planned_end=data.planned_end,
        status="planned",
        priority=data.priority or "medium",
        billable=data.billable if data.billable is not None else True,
        attributes=data.attributes or {},
        agreed_price=data.agreed_price,
        agreed_gst_pct=data.agreed_gst_pct,
        version=1,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    session.add(work_unit)
    await session.flush()
    session.add(StatusHistory(work_unit_id=work_unit.id, from_status=None, to_status=work_unit.status, changed_by=user_id))

    # Versions in the older shape are copied as before; a version 2 one is installed by the
    # team head (T5), so the project waits for that.
    if template_version and not is_structure_v2(template_version.structure):
        await _copy_template_structure(session, work_unit, template_version.structure or {})
    return work_unit


async def _copy_template_structure(session: AsyncSession, work_unit: WorkUnit, structure: dict) -> None:
    """Best-effort copy of phases/milestones/packages from the template
    version's freeform ``structure`` JSON. See module docstring."""

    phase_id_by_seq: dict[int, uuid.UUID] = {}
    for item in structure.get("phases", []) if isinstance(structure, dict) else []:
        phase = Phase(
            work_unit_id=work_unit.id,
            seq=item.get("seq", 0),
            name=item.get("name", "Phase"),
            planned_start=_template_date(item.get("planned_start")),
            planned_end=_template_date(item.get("planned_end")),
            status="pending",
        )
        session.add(phase)
        await session.flush()
        phase_id_by_seq[phase.seq] = phase.id

    for item in structure.get("milestones", []) if isinstance(structure, dict) else []:
        session.add(
            Milestone(
                work_unit_id=work_unit.id,
                phase_id=phase_id_by_seq.get(item.get("phase_seq")),
                code=item.get("code", f"MS-{item.get('seq', 0)}"),
                name=item.get("name", "Milestone"),
                seq=item.get("seq", 0),
                weight=item.get("weight", 0),
                planned_date=_templated_milestone_date(item, work_unit),
                is_billing_milestone=item.get("is_billing_milestone", False),
                requires_client_acceptance=item.get("requires_client_acceptance", False),
                status="pending",
            )
        )

    for item in structure.get("packages", []) if isinstance(structure, dict) else []:
        session.add(
            WorkPackage(
                work_unit_id=work_unit.id,
                phase_id=phase_id_by_seq.get(item.get("phase_seq")),
                name=_template_text(item.get("name")) or "Work package",
                owner_unit_id=_template_uuid(item.get("owner_unit_id")),
                estimated_hours=_template_hours(item.get("estimated_hours")),
                status="planned",
            )
        )

    await session.flush()


def _template_text(value) -> Optional[str]:
    """A name written in a template's structure, cut to what the column holds; None when blank."""
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:255]


def _template_uuid(value) -> Optional[uuid.UUID]:
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _template_hours(value) -> float:
    """A package's estimate in hours: a number from 0 up to a million, anything else is none (0)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return value if 0 <= value < 1_000_000 else 0


def _template_date(value) -> Optional[date]:
    """A date written in a template's structure ("2026-10-12"), or None when there's none to use."""
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


# How far after its start an ongoing project's templated milestone may be placed (ten years).
_ONGOING_MILESTONE_HORIZON_DAYS = 3650


def _templated_milestone_date(item: dict, work_unit: WorkUnit) -> date:
    """When a templated milestone is planned: its own fixed date; else `offset_days` after the
    project starts, never after it is due; else the project's due date. An offset that isn't a
    whole number of days, zero or more, is ignored like any other unusable part of the structure."""
    fixed = _template_date(item.get("planned_date"))
    if fixed:
        return fixed
    offset = item.get("offset_days")
    # An ongoing project has no due date: its milestones are placed from its start only.
    # A project imported without a start date is counted from today.
    start = work_unit.planned_start or work_unit.planned_end or datetime.now(timezone.utc).date()
    last_day = work_unit.planned_end or start + timedelta(days=_ONGOING_MILESTONE_HORIZON_DAYS)
    if isinstance(offset, int) and not isinstance(offset, bool) and offset >= 0:
        # Capped before adding, so a huge offset can't overflow the date.
        return start + timedelta(days=min(offset, (last_day - start).days))
    return work_unit.planned_end or start


def own_work_units(org_id: uuid.UUID, user_id: uuid.UUID, unit=WorkUnit) -> ColumnElement[bool]:
    """Someone's own projects: they manage it, are on its team, or have a task in it."""
    on_the_team = select(WorkUnitMember.work_unit_id).where(
        WorkUnitMember.user_id == user_id,
        or_(WorkUnitMember.valid_to.is_(None), WorkUnitMember.valid_to >= date.today()),
    )
    with_own_tasks = select(Task.work_unit_id).where(
        Task.organization_id == org_id, Task.work_unit_id.is_not(None), own_tasks(user_id)
    )
    return or_(unit.manager_user_id == user_id, unit.id.in_(on_the_team), unit.id.in_(with_own_tasks))


@dataclass(frozen=True)
class ProjectView:
    """The projects someone who may not see every project may see (services/views.py builds it)."""

    user_id: uuid.UUID
    # Projects these units deliver: a read held within them.
    unit_ids: frozenset[uuid.UUID] = frozenset()


def _directly_visible(org_id: uuid.UUID, view: ProjectView, unit=WorkUnit) -> ColumnElement[bool]:
    own = own_work_units(org_id, view.user_id, unit)
    return or_(own, unit.owning_unit_id.in_(view.unit_ids)) if view.unit_ids else own


def visible_work_units(org_id: uuid.UUID, view: ProjectView) -> ColumnElement[bool]:
    """
    Their own projects, the projects of the units their read covers, and the project any of
    those is a workstream of: whoever works on one department's part sees the whole it is part of.
    """
    workstream = aliased(WorkUnit)
    parents_of_visible = select(workstream.parent_work_unit_id).where(
        workstream.organization_id == org_id,
        workstream.parent_work_unit_id.is_not(None),
        _directly_visible(org_id, view, workstream),
    )
    return or_(_directly_visible(org_id, view), WorkUnit.id.in_(parents_of_visible))


def progress_pct(unit=WorkUnit, today: Optional[date] = None) -> ColumnElement:
    """
    How far along a project is: ongoing retainers (and their workstreams) use only the
    current month (the period containing `today`, else the latest month); fixed projects
    use done out of non-cancelled tasks across the project and its workstreams.
    """
    today = today or date.today()
    workstream = aliased(WorkUnit)
    in_project = or_(
        Task.work_unit_id == unit.id,
        Task.work_unit_id.in_(
            select(workstream.id).where(workstream.parent_work_unit_id == unit.id).correlate(unit).scalar_subquery()
        ),
    )
    fixed_counted = and_(in_project, Task.status != "cancelled")
    fixed_total = select(func.count(Task.id)).where(fixed_counted).correlate(unit).scalar_subquery()
    fixed_done = select(func.count(Task.id)).where(fixed_counted, Task.status == "done").correlate(unit).scalar_subquery()
    fixed_pct = case((fixed_total == 0, unit.progress_pct), else_=func.round(fixed_done * 100.0 / fixed_total, 2))

    parent_unit = aliased(WorkUnit)
    ongoing_ids = ongoing_type_ids()
    is_ongoing_unit = or_(
        and_(unit.parent_work_unit_id.is_(None), unit.work_unit_type_id.in_(ongoing_ids)),
        and_(
            unit.parent_work_unit_id.is_not(None),
            unit.parent_work_unit_id.in_(
                select(parent_unit.id).where(parent_unit.work_unit_type_id.in_(ongoing_ids))
            ),
        ),
    )
    owner_id = case((unit.parent_work_unit_id.is_(None), unit.id), else_=unit.parent_work_unit_id)
    current_period_id = (
        select(WorkUnitPeriod.id)
        .where(WorkUnitPeriod.work_unit_id == owner_id)
        .order_by(
            case(
                (and_(WorkUnitPeriod.starts_on <= today, today <= WorkUnitPeriod.ends_on), 0),
                else_=1,
            ),
            WorkUnitPeriod.month.desc(),
        )
        .limit(1)
        .correlate(unit)
        .scalar_subquery()
    )
    month_counted = and_(
        Task.period_id == current_period_id,
        or_(unit.parent_work_unit_id.is_(None), Task.work_unit_id == unit.id),
        Task.status != "cancelled",
    )
    month_total = select(func.count(Task.id)).where(month_counted).correlate(unit).scalar_subquery()
    month_done = select(func.count(Task.id)).where(month_counted, Task.status == "done").correlate(unit).scalar_subquery()
    month_pct = case((month_total == 0, 0.0), else_=func.round(month_done * 100.0 / month_total, 2))

    return case((is_ongoing_unit, month_pct), else_=fixed_pct)


async def ensure_work_unit_visible(
    session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID, view: ProjectView
) -> None:
    """A project outside someone's view is "not found" for them."""
    found = await session.execute(
        select(WorkUnit.id).where(
            WorkUnit.id == work_unit_id, WorkUnit.organization_id == org_id, visible_work_units(org_id, view)
        )
    )
    if found.scalar_one_or_none() is None:
        raise WorkUnitNotFoundError(str(work_unit_id))


async def _get_work_unit(session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID) -> WorkUnit:
    res = await session.execute(
        select(WorkUnit).where(WorkUnit.id == work_unit_id, WorkUnit.organization_id == org_id)
    )
    work_unit = res.scalars().first()
    if not work_unit:
        raise WorkUnitNotFoundError(str(work_unit_id))
    return work_unit


async def get_work_unit(session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID) -> WorkUnitResponse:
    work_unit = await _get_work_unit(session, org_id, work_unit_id)
    return await _work_unit_response(session, work_unit)


def _partner(org_id: uuid.UUID, partner_organization_id: Optional[uuid.UUID]) -> Optional[uuid.UUID]:
    """An associate is another company: work can't be given to the organization that owns it."""
    if partner_organization_id == org_id:
        raise ValidationFailedError("partner_organization_id", "must be another company, not this one")
    return partner_organization_id


async def update_work_unit(
    session: AsyncSession,
    org_id: uuid.UUID,
    work_unit_id: uuid.UUID,
    data: WorkUnitUpdate,
    if_match: Optional[str],
    *,
    actor_user_id: Optional[uuid.UUID] = None,
    category_ctx: Optional[PrefetchedCategoryContext] = None,
) -> WorkUnitResponse:
    work_unit = await _get_work_unit(session, org_id, work_unit_id)
    _check_if_match(if_match, work_unit.version)

    clear_due_date = "planned_end" in data.model_fields_set and data.planned_end is None
    if clear_due_date and not is_ongoing_type(await session.get(WorkUnitType, work_unit.work_unit_type_id)):
        raise ValidationFailedError("planned_end", "Only an ongoing project can be without a due date")
    if data.planned_end is not None and work_unit.status not in ("draft", "planned"):
        raise BaselineChangeRequiresCrError()

    if data.name is not None:
        work_unit.name = data.name
    if data.objective is not None:
        work_unit.objective = data.objective
    if data.manager_user_id is not None:
        work_unit.manager_user_id = data.manager_user_id
    if data.planned_end is not None or clear_due_date:
        work_unit.planned_end = data.planned_end
    if data.priority is not None:
        work_unit.priority = data.priority
    if data.attributes is not None:
        merged = dict(work_unit.attributes or {})
        merged.update(data.attributes)
        work_unit.attributes = merged
    if "partner_organization_id" in data.model_fields_set:
        work_unit.partner_organization_id = _partner(org_id, data.partner_organization_id)
    project_price.apply_price(work_unit, data)

    work_unit.updated_at = datetime.now(timezone.utc)
    work_unit.version += 1
    await session.flush()
    if data.attributes is not None and category_ctx is not None:
        unit_type = await session.get(WorkUnitType, work_unit.work_unit_type_id)
        await sync_project_category_tasks(
            session,
            org_id,
            work_unit,
            unit_type.code if unit_type else None,
            category_ctx,
            actor_user_id=actor_user_id,
            create_missing=False,
        )
    return await _work_unit_response(session, work_unit)


# A contract can be linked while it waits for its signature or runs (B1).
LINKABLE_CONTRACT_STATUSES = ("pending_signature", "active")


async def project_to_link(
    session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID, if_match: Optional[str]
) -> WorkUnit:
    """The project about to be linked to its contract, checked before revenue is asked about the
    contract: a project (not a workstream) without one, at the version the caller saw."""
    work_unit = await _get_work_unit(session, org_id, work_unit_id)
    _check_if_match(if_match, work_unit.version)
    if work_unit.parent_work_unit_id is not None:
        raise WorkstreamFollowsProjectError(work_unit.parent_work_unit_id)
    if work_unit.contract_id is not None:
        raise ProjectAlreadyHasContractError(work_unit.contract_id)
    return work_unit


async def link_contract(
    session: AsyncSession,
    org_id: uuid.UUID,
    work_unit: WorkUnit,
    data: WorkUnitContractLink,
    contract: Optional[ContractRef],
    *,
    actor_user_id: Optional[uuid.UUID] = None,
) -> WorkUnitResponse:
    """
    Link a project made without its contract (from the customer page, Projects or an import) to
    it, as a project made from the contract is: the project and its workstreams carry the
    contract and its sale. `contract` is revenue's answer read as the caller; None when they may
    not see it. Repeating work and monthly progress find the project by its contract, so nothing
    else is started here.
    """
    if contract is None or contract.id != data.contract_id:
        raise ContractNotFoundError()
    if work_unit.client_id != contract.client_id:
        raise ContractCustomerMismatchError()
    if contract.status not in LINKABLE_CONTRACT_STATUSES:
        raise ContractNotLinkableError(contract.status)
    # Checked here, not by the database: workstreams share their project's contract_id, so it can't
    # be unique. Two links of the same contract at the same moment could both pass.
    other = (
        await session.execute(
            select(WorkUnit.id, WorkUnit.code).where(
                WorkUnit.organization_id == org_id,
                WorkUnit.contract_id == contract.id,
                WorkUnit.parent_work_unit_id.is_(None),
                WorkUnit.id != work_unit.id,
            ).limit(1)
        )
    ).first()
    if other is not None:
        raise ContractAlreadyHasProjectError(other.id, other.code)

    # The sale as the website names it (an opportunity's deal, else the opportunity); a sale the
    # project was given when it was made is kept.
    deal_id = contract.deal_id or contract.opportunity_id
    workstreams = (
        await session.execute(
            select(WorkUnit).where(WorkUnit.organization_id == org_id, WorkUnit.parent_work_unit_id == work_unit.id)
        )
    ).scalars().all()
    now = datetime.now(timezone.utc)
    for unit in (work_unit, *workstreams):
        unit.contract_id = contract.id
        unit.deal_id = unit.deal_id or deal_id
        unit.updated_at = now
        unit.version += 1
    session.add(
        StatusHistory(
            work_unit_id=work_unit.id, from_status=work_unit.status, to_status=work_unit.status,
            changed_by=actor_user_id, reason=f"Linked to contract {contract.contract_no}",
        )
    )
    await session.flush()
    return await _work_unit_response(session, work_unit)


async def update_work_unit_category_attributes(
    session: AsyncSession,
    org_id: uuid.UUID,
    work_unit_id: uuid.UUID,
    category_key: str,
    data: WorkUnitCategoryAttributesUpdate,
    if_match: Optional[str],
    people: object,
    *,
    actor_user_id: Optional[uuid.UUID] = None,
    category_ctx: Optional[PrefetchedCategoryContext] = None,
) -> WorkUnitResponse:
    """
    Partially update `work_unit.attributes` for one declared form category only (PD-2)
    and close that category's fill task when its required fields are complete (PD-4).
    """
    ctx = category_ctx if category_ctx is not None else await prefetch_category_context(people, org_id)
    form = ctx.form if ctx is not None else await people.form_fields(org_id, "work.work_unit")

    work_unit = await _get_work_unit(session, org_id, work_unit_id)
    _check_if_match(if_match, work_unit.version)

    categories = [c for c in (form.get("categories") or []) if isinstance(c, dict) and c.get("key")]
    fields = [f for f in (form.get("fields") or []) if isinstance(f, dict) and f.get("key")]
    declared_cat_keys = {str(c["key"]) for c in categories}

    if not categories:
        if category_key != "more_details":
            raise ValidationFailedError("category_key", f"Unknown detail category '{category_key}'.")
        allowed_fields = fields
    elif category_key == "more_details" and "more_details" not in declared_cat_keys:
        allowed_fields = [
            f for f in fields if not f.get("category") or str(f.get("category")) not in declared_cat_keys
        ]
        if not allowed_fields:
            raise ValidationFailedError("category_key", f"Unknown detail category '{category_key}'.")
    elif category_key not in declared_cat_keys:
        raise ValidationFailedError("category_key", f"Unknown detail category '{category_key}'.")
    else:
        allowed_fields = [f for f in fields if f.get("category") == category_key]

    allowed_keys = {str(f["key"]) for f in allowed_fields}
    foreign_keys = sorted(set(data.values.keys()) - allowed_keys)
    if foreign_keys:
        raise ValidationFailedError(
            "values",
            f"Fields do not belong to category '{category_key}': {', '.join(foreign_keys)}.",
        )

    merged = dict(work_unit.attributes or {})
    for key, val in data.values.items():
        if val is None:
            merged.pop(key, None)
        else:
            merged[key] = val
    work_unit.attributes = merged
    work_unit.updated_at = datetime.now(timezone.utc)
    work_unit.version += 1
    await session.flush()

    unit_type = await session.get(WorkUnitType, work_unit.work_unit_type_id)
    await sync_project_category_tasks(
        session,
        org_id,
        work_unit,
        unit_type.code if unit_type else None,
        ctx,
        actor_user_id=actor_user_id,
        only_category_key=category_key,
        create_missing=False,
    )
    return await _work_unit_response(session, work_unit)


async def change_work_unit_status(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    work_unit_id: uuid.UUID,
    data: WorkUnitStatusChange,
    if_match: Optional[str],
) -> WorkUnitResponse:
    work_unit = await _get_work_unit(session, org_id, work_unit_id)
    _check_if_match(if_match, work_unit.version)

    allowed = WORK_UNIT_TRANSITIONS.get(work_unit.status, set())
    if data.to_status not in allowed:
        raise InvalidStateTransitionError(work_unit.status, data.to_status)

    # Milestones of an ongoing project never all finish: only its months that are over count.
    ongoing = is_ongoing_type(await session.get(WorkUnitType, work_unit.work_unit_type_id))
    if data.to_status == "completed":
        if ongoing:
            await require_no_missed_tasks(session, work_unit.id)
        else:
            await _require_all_milestones_completed(session, work_unit.id)

    if data.lessons and data.to_status != "closed":
        raise ValidationFailedError("lessons", "Lessons can only be attached when closing a project.")

    if data.to_status == "closed":
        await _require_no_open_items(session, work_unit.id, milestones=not ongoing)
        session.add(Closure(work_unit_id=work_unit.id, summary=data.reason, closed_by=user_id))
        if data.lessons:
            from services.stakeholder_lesson_service import build_lesson_row

            for lesson_input in data.lessons:
                session.add(build_lesson_row(org_id, user_id, work_unit.id, lesson_input))

    session.add(
        StatusHistory(
            work_unit_id=work_unit.id, from_status=work_unit.status, to_status=data.to_status,
            changed_by=user_id, reason=data.reason,
        )
    )
    work_unit.status = data.to_status
    if data.to_status in PROJECT_ENDS_RULES:
        await end_project_rules(session, org_id, work_unit.id)
    effective_on = data.effective_on or date.today()
    if data.to_status == "active" and work_unit.actual_start is None:
        work_unit.actual_start = effective_on
    if data.to_status in ("completed", "closed") and work_unit.actual_end is None:
        work_unit.actual_end = effective_on
    if data.to_status == "completed":
        await billing_milestones.project_completed(session, work_unit, work_unit.actual_end)

    if ongoing and work_unit.parent_work_unit_id is None and data.to_status == "active":
        today = date.today()
        if work_unit.planned_start is None or work_unit.planned_start <= today:
            period = await period_for(session, work_unit, today, today)
            if period is not None:
                await attach_waiting_tasks(session, work_unit, period)

    work_unit.updated_at = datetime.now(timezone.utc)
    work_unit.version += 1
    await session.flush()
    return await _work_unit_response(session, work_unit)


async def list_work_unit_periods(
    session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID, limit: int
) -> list[PeriodResponse]:
    """An ongoing project's months, newest first; none for any other project."""
    return await list_periods(session, await _get_work_unit(session, org_id, work_unit_id), limit)


MAX_CONTRACTS_PER_MONTH_QUERY = 200


async def list_project_months(
    session: AsyncSession,
    org_id: uuid.UUID,
    month: date,
    contract_ids: list[uuid.UUID],
    view: Optional["ProjectView"] = None,
) -> list[ProjectMonthResponse]:
    """The ongoing projects made from these contracts that the caller may see, each with how
    `month` went."""
    wanted = list(dict.fromkeys(contract_ids))[:MAX_CONTRACTS_PER_MONTH_QUERY]
    if not wanted:
        return []
    query = select(WorkUnit).where(
        WorkUnit.organization_id == org_id,
        WorkUnit.contract_id.in_(wanted),
        WorkUnit.work_unit_type_id.in_(ongoing_type_ids()),
    )
    if view is not None:
        query = query.where(visible_work_units(org_id, view))
    projects = (await session.execute(query.order_by(WorkUnit.name, WorkUnit.id))).scalars().all()
    rows = []
    for project in projects:
        periods = await list_periods(session, project, 1, month=month)
        rows.append(ProjectMonthResponse(
            work_unit_id=project.id, code=project.code, name=project.name, status=project.status,
            contract_id=project.contract_id, client_id=project.client_id, period=periods[0] if periods else None,
        ))
    return rows


async def _require_all_milestones_completed(session: AsyncSession, work_unit_id: uuid.UUID) -> None:
    res = await session.execute(
        select(Milestone.id).where(Milestone.work_unit_id == work_unit_id, Milestone.status != "completed")
    )
    if res.first():
        raise WorkUnitHasOpenItemsError()


async def _require_no_open_items(session: AsyncSession, work_unit_id: uuid.UUID, *, milestones: bool = True) -> None:
    open_items = (
        select(Task.id).where(Task.work_unit_id == work_unit_id, Task.status.notin_(["done", "cancelled"])),
        select(Risk.id).where(Risk.work_unit_id == work_unit_id, Risk.status.notin_(_CLOSED_RISK_STATUSES)),
        select(ChangeRequest.id).where(
            ChangeRequest.work_unit_id == work_unit_id, ChangeRequest.status.notin_(_CLOSED_CHANGE_REQUEST_STATUSES)
        ),
    )
    for query in open_items:
        if (await session.execute(query.limit(1))).first():
            raise WorkUnitHasOpenItemsError()
    if milestones:
        await _require_all_milestones_completed(session, work_unit_id)


async def _count(session: AsyncSession, query) -> int:
    return int((await session.execute(query)).scalar_one() or 0)


async def get_work_unit_summary(session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID) -> WorkUnitSummaryResponse:
    work_unit = await _get_work_unit(session, org_id, work_unit_id)
    work_unit_response = await _work_unit_response(session, work_unit)

    phases_res = await session.execute(select(Phase).where(Phase.work_unit_id == work_unit_id).order_by(Phase.seq))
    phases = [
        {
            "id": str(p.id),
            "seq": p.seq,
            "name": p.name,
            "status": p.status,
            "planned_start": p.planned_start.isoformat() if p.planned_start else None,
            "planned_end": p.planned_end.isoformat() if p.planned_end else None,
        }
        for p in phases_res.scalars().all()
    ]

    milestones_res = await session.execute(
        select(Milestone)
        .where(Milestone.work_unit_id == work_unit_id, Milestone.ongoing.is_(False))
        .order_by(Milestone.seq, Milestone.id)
    )
    milestones = await _milestone_responses(session, list(milestones_res.scalars().all()))

    tasks_by_status = dict(
        (
            await session.execute(
                select(Task.status, func.count(Task.id)).where(Task.work_unit_id == work_unit_id).group_by(Task.status)
            )
        ).all()
    )
    risks_open = await _count(
        session,
        select(func.count(Risk.id)).where(Risk.work_unit_id == work_unit_id, Risk.status.notin_(_CLOSED_RISK_STATUSES)),
    )
    # Change requests waiting for a decision (drafts aren't asking for one yet).
    pending_approvals = await _count(
        session,
        select(func.count(ChangeRequest.id)).where(
            ChangeRequest.work_unit_id == work_unit_id, ChangeRequest.status == "submitted"
        ),
    )

    current_period = None
    current_month_tasks_by_status: dict = {}
    if work_unit_response.ongoing:
        today = date.today()
        period_owner_id = work_unit.parent_work_unit_id or work_unit.id
        target_period = (
            await session.execute(
                select(WorkUnitPeriod)
                .where(WorkUnitPeriod.work_unit_id == period_owner_id)
                .order_by(
                    case(
                        (and_(WorkUnitPeriod.starts_on <= today, today <= WorkUnitPeriod.ends_on), 0),
                        else_=1,
                    ),
                    WorkUnitPeriod.month.desc(),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if target_period is not None:
            owner_unit = work_unit if period_owner_id == work_unit.id else await session.get(WorkUnit, period_owner_id)
            if owner_unit is not None:
                # A workstream shows its own share of its retainer's month, as its progress_pct does.
                stream_id = work_unit.id if work_unit.parent_work_unit_id is not None else None
                periods = await list_periods(
                    session, owner_unit, limit=1, month=target_period.month, stream_id=stream_id
                )
                current_period = periods[0] if periods else None
                month_filter = [Task.period_id == target_period.id]
                if stream_id is not None:
                    month_filter.append(Task.work_unit_id == stream_id)
                current_month_tasks_by_status = dict(
                    (
                        await session.execute(
                            select(Task.status, func.count(Task.id)).where(*month_filter).group_by(Task.status)
                        )
                    ).all()
                )

    return WorkUnitSummaryResponse(
        work_unit=work_unit_response,
        phases=phases,
        milestones=milestones,
        tasks_by_status=tasks_by_status,
        current_period=current_period,
        current_month_tasks_by_status=current_month_tasks_by_status,
        sla={},
        risks_open=risks_open,
        issues_open=0,
        pending_approvals=pending_approvals,
    )


# --- Milestones ----------------------------------------------------------


async def _milestone_responses(session: AsyncSession, milestones: list[Milestone]) -> list[MilestoneResponse]:
    deliverables: dict[uuid.UUID, list[DeliverableResponse]] = {m.id: [] for m in milestones}
    if milestones:
        res = await session.execute(select(Deliverable).where(Deliverable.milestone_id.in_(deliverables)))
        for deliverable in res.scalars().all():
            deliverables[deliverable.milestone_id].append(DeliverableResponse.model_validate(deliverable))
    return [
        MilestoneResponse(
            id=milestone.id,
            code=milestone.code,
            name=milestone.name,
            phase_id=milestone.phase_id,
            seq=milestone.seq,
            weight=float(milestone.weight),
            ongoing=milestone.ongoing,
            planned_start=milestone.planned_start,
            planned_date=milestone.planned_date,
            forecast_date=milestone.forecast_date,
            actual_date=milestone.actual_date,
            is_billing_milestone=milestone.is_billing_milestone,
            requires_client_acceptance=milestone.requires_client_acceptance,
            status=milestone.status,
            deliverables=deliverables[milestone.id],
        )
        for milestone in milestones
    ]


async def _milestone_response(session: AsyncSession, milestone: Milestone) -> MilestoneResponse:
    return (await _milestone_responses(session, [milestone]))[0]


async def list_milestones(
    session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID, limit: int, cursor: Optional[str]
) -> PageResponse[MilestoneResponse]:
    await _get_work_unit(session, org_id, work_unit_id)
    query = select(Milestone).where(Milestone.work_unit_id == work_unit_id)
    rows, page = await paginate(session, query, Milestone, limit, cursor, order_by=Milestone.seq)
    return PageResponse(data=await _milestone_responses(session, rows), page=page)


async def list_work_packages(session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID) -> list[WorkPackageResponse]:
    """The project's work packages (copied from its template), phase by phase; those in no phase last."""
    await _get_work_unit(session, org_id, work_unit_id)
    rows = await session.execute(
        select(WorkPackage)
        .outerjoin(Phase, Phase.id == WorkPackage.phase_id)
        .where(WorkPackage.work_unit_id == work_unit_id)
        .order_by(Phase.seq.is_(None), Phase.seq, WorkPackage.name, WorkPackage.id)
    )
    return [
        WorkPackageResponse(
            id=package.id,
            phase_id=package.phase_id,
            name=package.name,
            owner_unit=unit_ref(package.owner_unit_id),
            estimated_hours=float(package.estimated_hours),
            status=package.status,
        )
        for package in rows.scalars().all()
    ]


async def create_milestone(
    session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID, data: MilestoneCreate
) -> MilestoneResponse:
    work_unit = await _get_work_unit(session, org_id, work_unit_id)
    if data.ongoing:
        unit_type = await session.get(WorkUnitType, work_unit.work_unit_type_id)
        if unit_type is None or not is_ongoing_type(unit_type):
            raise ValidationFailedError(
                "ongoing", "Only an ongoing (retainer) project can have ongoing workstreams."
            )
    elif data.planned_date is None:
        raise ValidationFailedError("planned_date", "A due date is needed for a milestone.")
    taken = (
        await session.execute(select(Milestone.id).where(Milestone.work_unit_id == work_unit_id, Milestone.code == data.code))
    ).first()
    if taken:
        raise DuplicateCodeError(data.code)
    if data.phase_id is not None:
        phase = await session.get(Phase, data.phase_id)
        if not phase or phase.work_unit_id != work_unit_id:
            raise PhaseNotFoundError(str(data.phase_id))
    last_seq = (
        await session.execute(select(func.max(Milestone.seq)).where(Milestone.work_unit_id == work_unit_id))
    ).scalar_one()
    payload = data.model_dump()
    if data.ongoing:
        payload.update(planned_date=None, weight=0, is_billing_milestone=False, requires_client_acceptance=False)
    milestone = Milestone(work_unit_id=work_unit_id, seq=(last_seq or 0) + 1, status="pending", **payload)
    session.add(milestone)
    await session.flush()
    return await _milestone_response(session, milestone)


async def _get_milestone(session: AsyncSession, org_id: uuid.UUID, milestone_id: uuid.UUID) -> Milestone:
    milestone = await session.get(Milestone, milestone_id)
    if not milestone:
        raise MilestoneNotFoundError(str(milestone_id))
    # Ownership check via the parent work unit's organization.
    await _get_work_unit(session, org_id, milestone.work_unit_id)
    return milestone


async def update_milestone(
    session: AsyncSession, org_id: uuid.UUID, milestone_id: uuid.UUID, data: MilestoneUpdate, if_match: Optional[str]
) -> MilestoneResponse:
    milestone = await _get_milestone(session, org_id, milestone_id)
    if if_match is None:
        raise PreconditionRequiredError()

    if data.planned_date is not None and milestone.status != "pending":
        raise BaselineChangeRequiresCrError()
    if milestone.ongoing and (data.planned_date is not None or data.forecast_date is not None):
        raise ValidationFailedError("planned_date", "Ongoing workstreams don't have milestone target dates")

    if data.forecast_date is not None:
        milestone.forecast_date = data.forecast_date
    if data.planned_date is not None:
        milestone.planned_date = data.planned_date

    await session.flush()
    return await _milestone_response(session, milestone)


async def submit_milestone(
    session: AsyncSession, org_id: uuid.UUID, milestone_id: uuid.UUID, data: MilestoneSubmit, if_match: Optional[str]
) -> MilestoneResponse:
    milestone = await _get_milestone(session, org_id, milestone_id)
    if if_match is None:
        raise PreconditionRequiredError()
    if milestone.status not in ("pending", "in_progress", "rejected"):
        raise InvalidStateTransitionError(milestone.status, "submitted")

    for document_id in data.deliverable_document_ids:
        session.add(Deliverable(milestone_id=milestone.id, name="Deliverable", document_id=document_id, status="submitted"))

    milestone.status = "submitted"
    await session.flush()
    return await _milestone_response(session, milestone)


async def accept_milestone(
    session: AsyncSession, org_id: uuid.UUID, milestone_id: uuid.UUID, data: MilestoneAccept, if_match: Optional[str]
) -> MilestoneResponse:
    milestone = await _get_milestone(session, org_id, milestone_id)
    if if_match is None:
        raise PreconditionRequiredError()
    if milestone.status != "submitted":
        raise InvalidStateTransitionError(milestone.status, "accepted")

    milestone.status = "completed" if not milestone.requires_client_acceptance else "accepted"
    milestone.actual_date = data.accepted_on

    deliverables_res = await session.execute(select(Deliverable).where(Deliverable.milestone_id == milestone.id))
    for deliverable in deliverables_res.scalars().all():
        deliverable.status = "accepted"
        deliverable.accepted_by = data.accepted_by_name
        deliverable.accepted_at = datetime.now(timezone.utc)

    await billing_milestones.milestone_reached(session, milestone)
    await session.flush()
    return await _milestone_response(session, milestone)


async def reject_milestone(
    session: AsyncSession, org_id: uuid.UUID, milestone_id: uuid.UUID, data: MilestoneReject, if_match: Optional[str]
) -> MilestoneResponse:
    milestone = await _get_milestone(session, org_id, milestone_id)
    if if_match is None:
        raise PreconditionRequiredError()
    if milestone.status != "submitted":
        raise InvalidStateTransitionError(milestone.status, "rejected")

    milestone.status = "rejected"
    await session.flush()
    return await _milestone_response(session, milestone)


# --- Risks & change requests ------------------------------------------------


async def create_risk(session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID, data: RiskCreate) -> RiskResponse:
    await _get_work_unit(session, org_id, work_unit_id)
    risk = Risk(
        work_unit_id=work_unit_id,
        title=data.title,
        probability=data.probability,
        impact=data.impact,
        score=data.probability * data.impact,
        mitigation=data.mitigation,
        owner_user_id=data.owner_user_id,
        status="open",
    )
    session.add(risk)
    await session.flush()
    return _to_risk_response(risk)


def _to_risk_response(risk: Risk) -> RiskResponse:
    return RiskResponse(
        id=risk.id,
        title=risk.title,
        probability=risk.probability,
        impact=risk.impact,
        score=risk.score,
        mitigation=risk.mitigation,
        owner=user_ref(risk.owner_user_id),
        status=risk.status,
    )


async def list_risks(
    session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID, limit: int, cursor: Optional[str]
) -> PageResponse[RiskResponse]:
    await _get_work_unit(session, org_id, work_unit_id)
    query = select(Risk).where(Risk.work_unit_id == work_unit_id)
    rows, page = await paginate(session, query, Risk, limit, cursor, order_by=Risk.score, descending=True)
    return PageResponse(data=[_to_risk_response(r) for r in rows], page=page)


async def update_risk(session: AsyncSession, org_id: uuid.UUID, risk_id: uuid.UUID, data: RiskUpdate) -> RiskResponse:
    risk = await session.get(Risk, risk_id)
    if not risk:
        raise RiskNotFoundError(str(risk_id))
    await _get_work_unit(session, org_id, risk.work_unit_id)
    for field, value in data.model_dump(exclude_unset=True).items():
        if value is not None or field in ("mitigation", "owner_user_id"):
            setattr(risk, field, value)
    risk.score = risk.probability * risk.impact
    await session.flush()
    return _to_risk_response(risk)


def _in_project_currency(work_unit: WorkUnit, cost: Money) -> Decimal:
    """A change's cost goes into the project's budget, so it must be in the project's currency."""
    if cost.currency != work_unit.currency:
        raise ValidationFailedError("cost_impact.currency", f"Use the project's currency, {work_unit.currency}")
    return Decimal(str(cost.amount))


async def create_change_request(
    session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID, data: ChangeRequestCreate
) -> ChangeRequestResponse:
    work_unit = await _get_work_unit(session, org_id, work_unit_id)
    cr = ChangeRequest(
        work_unit_id=work_unit_id,
        cr_no=await next_change_request_no(session, org_id, work_unit_id),
        title=data.title,
        reason=data.reason,
        scope_impact=data.scope_impact,
        schedule_impact_days=data.schedule_impact_days,
        cost_impact=_in_project_currency(work_unit, data.cost_impact),
        status="draft",
        amends_contract=data.amends_contract,
    )
    session.add(cr)
    await session.flush()
    return _to_change_request_response(cr)


def _to_change_request_response(cr: ChangeRequest, project: Optional[WorkUnit] = None) -> ChangeRequestResponse:
    return ChangeRequestResponse(
        id=cr.id,
        work_unit_id=cr.work_unit_id,
        project=ChangeRequestProject(id=project.id, code=project.code, name=project.name) if project is not None else None,
        cr_no=cr.cr_no,
        title=cr.title,
        reason=cr.reason or "",
        scope_impact=cr.scope_impact or "",
        schedule_impact_days=cr.schedule_impact_days,
        cost_impact=Money(amount=cr.cost_impact),
        status=cr.status,
        approval_request_id=cr.approval_request_id,
        amends_contract=cr.amends_contract,
        decided_by=user_ref(cr.decided_by),
        decided_at=cr.decided_at,
        decision_note=cr.decision_note,
        approved_schedule_impact_days=cr.approved_schedule_impact_days,
        approved_cost_impact=Money(amount=cr.approved_cost_impact) if cr.approved_cost_impact is not None else None,
    )


async def list_change_requests(
    session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID, limit: int, cursor: Optional[str]
) -> PageResponse[ChangeRequestResponse]:
    await _get_work_unit(session, org_id, work_unit_id)
    query = select(ChangeRequest).where(ChangeRequest.work_unit_id == work_unit_id)
    rows, page = await paginate(session, query, ChangeRequest, limit, cursor, order_by=ChangeRequest.cr_no)
    return PageResponse(data=[_to_change_request_response(cr) for cr in rows], page=page)


async def list_change_requests_across_projects(
    session: AsyncSession,
    org_id: uuid.UUID,
    view: Optional[ProjectView],
    status: Optional[str],
    limit: int,
    cursor: Optional[str],
) -> PageResponse[ChangeRequestResponse]:
    """
    Change requests of every project the caller may see (all of them when `view` is None), with
    their project: the approval dashboard's list, e.g. `status=submitted`.
    """
    conditions = [WorkUnit.organization_id == org_id]
    if view is not None:
        conditions.append(visible_work_units(org_id, view))
    query = select(ChangeRequest).join(WorkUnit, WorkUnit.id == ChangeRequest.work_unit_id).where(*conditions)
    if status:
        query = query.where(ChangeRequest.status == status)
    rows, page = await paginate(session, query, ChangeRequest, limit, cursor)
    projects = {
        wu.id: wu
        for wu in (
            await session.execute(select(WorkUnit).where(WorkUnit.id.in_({cr.work_unit_id for cr in rows})))
        ).scalars()
    } if rows else {}
    return PageResponse(data=[_to_change_request_response(cr, projects.get(cr.work_unit_id)) for cr in rows], page=page)


async def _get_change_request(session: AsyncSession, org_id: uuid.UUID, change_request_id: uuid.UUID) -> ChangeRequest:
    cr = await session.get(ChangeRequest, change_request_id)
    if not cr:
        raise ChangeRequestNotFoundError(str(change_request_id))
    await _get_work_unit(session, org_id, cr.work_unit_id)
    return cr


async def _submitted_change_request(
    session: AsyncSession, org_id: uuid.UUID, change_request_id: uuid.UUID, decision: str, if_match: Optional[str]
) -> ChangeRequest:
    cr = await _get_change_request(session, org_id, change_request_id)
    if if_match is None:
        raise PreconditionRequiredError()
    if cr.status != "submitted":
        raise InvalidStateTransitionError(cr.status, decision)
    return cr


def _record_decision(cr: ChangeRequest, decision: str, user_id: uuid.UUID, note: Optional[str]) -> None:
    cr.status = decision
    cr.decided_by = user_id
    cr.decided_at = datetime.now(timezone.utc)
    cr.decision_note = note


async def approve_change_request(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    change_request_id: uuid.UUID,
    data: ChangeRequestApprove,
    if_match: Optional[str],
) -> ChangeRequestResponse:
    """
    Approve a submitted change request with the impact the approver decided from the change in
    work (what was asked for when they don't say). The approved impact applies at once: the
    project's due date moves by its days, and its cost is added to the budget as a new version.
    """
    cr = await _submitted_change_request(session, org_id, change_request_id, "approved", if_match)
    work_unit = await _get_work_unit(session, org_id, cr.work_unit_id)
    if work_unit.status in ("closed", "cancelled"):
        raise InvalidStateTransitionError(work_unit.status, "change approved")

    days = data.schedule_impact_days if data.schedule_impact_days is not None else cr.schedule_impact_days
    cost = _in_project_currency(work_unit, data.cost_impact) if data.cost_impact is not None else Decimal(str(cr.cost_impact))
    _record_decision(cr, "approved", user_id, data.note)
    cr.approved_schedule_impact_days = days
    cr.approved_cost_impact = cost

    if days and work_unit.planned_end is not None:
        work_unit.planned_end = work_unit.planned_end + timedelta(days=days)
    if cost:
        logger.info(
            "Approved change request %s cost impact (%s %s) on project %s; Delivery WorkBudgets are retired (manage budgets in Management, C7).",
            cr.cr_no,
            cost,
            work_unit.currency,
            work_unit.id,
        )
    work_unit.updated_at = datetime.now(timezone.utc)
    work_unit.version += 1
    await session.flush()
    return _to_change_request_response(cr)


async def reject_change_request(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    change_request_id: uuid.UUID,
    reason: str,
    if_match: Optional[str],
) -> ChangeRequestResponse:
    """Reject a submitted change request; nothing about the project changes."""
    cr = await _submitted_change_request(session, org_id, change_request_id, "rejected", if_match)
    _record_decision(cr, "rejected", user_id, reason)
    await session.flush()
    return _to_change_request_response(cr)


async def submit_change_request(
    session: AsyncSession, org_id: uuid.UUID, change_request_id: uuid.UUID, if_match: Optional[str]
) -> ChangeRequestResponse:
    cr = await _get_change_request(session, org_id, change_request_id)

    if if_match is None:
        raise PreconditionRequiredError()
    if cr.status != "draft":
        raise InvalidStateTransitionError(cr.status, "submitted")

    cr.status = "submitted"
    await session.flush()
    return _to_change_request_response(cr)


# --- Members ---------------------------------------------------------------


async def list_members(session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID) -> list[MemberResponse]:
    await _get_work_unit(session, org_id, work_unit_id)
    members = await session.execute(
        select(WorkUnitMember).where(WorkUnitMember.work_unit_id == work_unit_id).order_by(WorkUnitMember.valid_from)
    )
    return [
        MemberResponse(
            user=user_ref(m.user_id), member_role=m.member_role, allocation_pct=float(m.allocation_pct),
            valid_from=m.valid_from, valid_to=m.valid_to,
        )
        for m in members.scalars().all()
    ]


def project_tasks(org_id: uuid.UUID, work_unit: WorkUnit) -> ColumnElement[bool]:
    """The tasks linked to a project, by the rule of its Tasks tab (GET /tasks?work_unit_id=): linked
    to it, or for a top-level project also to one of its workstreams (include_workstreams)."""
    ids = [work_unit.id]
    units = (
        select(WorkUnit.id).where(WorkUnit.organization_id == org_id, WorkUnit.parent_work_unit_id == work_unit.id)
        if work_unit.parent_work_unit_id is None
        else None
    )

    def linked(column) -> ColumnElement[bool]:
        return or_(column.in_(ids), column.in_(units)) if units is not None else column.in_(ids)

    return and_(
        Task.organization_id == org_id,
        or_(linked(Task.work_unit_id), and_(Task.subject_type == WORK_UNIT_SUBJECT, linked(Task.subject_id))),
    )


async def list_team(session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID) -> list[TeamMemberResponse]:
    """The project's team, worked out when asked: its manager, the people added by hand, and everyone
    with a task of the project (assigned to them, or time logged on it), each with what they did in
    it. The tasks are the ones its Tasks tab lists, its workstreams' included for a top-level
    project. Nothing is stored, so moving a task to someone else moves them on the team too."""
    work_unit = await _get_work_unit(session, org_id, work_unit_id)
    today = date.today()
    now = datetime.now(timezone.utc)
    counted = and_(project_tasks(org_id, work_unit), Task.status != "cancelled")
    rows: dict[uuid.UUID, TeamMemberResponse] = {}

    def row(user_id: uuid.UUID) -> TeamMemberResponse:
        if user_id not in rows:
            rows[user_id] = TeamMemberResponse(user=user_ref(user_id), sources=[])
        return rows[user_id]

    def add_source(member: TeamMemberResponse, source: str) -> None:
        if source not in member.sources:
            member.sources.append(source)

    def touch(member: TeamMemberResponse, when: Optional[datetime]) -> None:
        if when is None:
            return
        when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)  # SQLite drops the zone
        if member.last_active_at is None or when > member.last_active_at:
            member.last_active_at = when

    if work_unit.manager_user_id is not None:
        add_source(row(work_unit.manager_user_id), "manager")

    manual = await session.execute(
        select(WorkUnitMember)
        .where(
            WorkUnitMember.work_unit_id == work_unit_id,
            or_(WorkUnitMember.valid_to.is_(None), WorkUnitMember.valid_to >= today),
        )
        .order_by(WorkUnitMember.valid_from)
    )
    for m in manual.scalars().all():
        member = row(m.user_id)
        add_source(member, "manual")
        member.member_role = m.member_role
        member.allocation_pct = float(m.allocation_pct)
        member.valid_from = m.valid_from

    done = Task.status == "done"
    late = and_(Task.status != "done", Task.due_at.is_not(None), Task.due_at < now)
    task_rows = await session.execute(
        select(
            Task.assignee_user_id,
            func.count(),
            func.sum(case((done, 1), else_=0)),
            func.sum(case((late, 1), else_=0)),
            func.max(Task.updated_at),
        )
        .where(counted, Task.assignee_user_id.is_not(None))
        .group_by(Task.assignee_user_id)
    )
    for user_id, total, done_count, late_count, last in task_rows.all():
        member = row(user_id)
        add_source(member, "tasks")
        member.tasks_total = int(total or 0)
        member.tasks_done = int(done_count or 0)
        member.tasks_open = member.tasks_total - member.tasks_done
        member.tasks_late = int(late_count or 0)
        touch(member, last)

    time_rows = await session.execute(
        select(TimeEntry.user_id, func.sum(TimeEntry.minutes), func.max(TimeEntry.created_at))
        .join(Task, Task.id == TimeEntry.task_id)
        .where(counted, TimeEntry.organization_id == org_id)
        .group_by(TimeEntry.user_id)
    )
    for user_id, minutes, last in time_rows.all():
        member = row(user_id)
        add_source(member, "tasks")
        member.logged_minutes = int(minutes or 0)
        touch(member, last)

    # Reviews add to what someone did, but checking work alone doesn't put them on the team.
    review_rows = (
        await session.execute(
            select(TaskReview.reviewer_id, func.count(), func.max(TaskReview.reviewed_at))
            .join(Task, Task.id == TaskReview.task_id)
            .where(counted, TaskReview.reviewer_id.in_(list(rows)))
            .group_by(TaskReview.reviewer_id)
        )
        if rows
        else None
    )
    for user_id, count, last in review_rows.all() if review_rows is not None else []:
        member = rows[user_id]
        member.reviews_done = int(count or 0)
        touch(member, last)

    order = {"manager": 0, "manual": 1, "tasks": 2}
    return sorted(
        rows.values(),
        key=lambda m: (min(order[s] for s in m.sources), -m.tasks_total, -m.logged_minutes, str(m.user.id)),
    )


async def replace_members(
    session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID, data: MembersReplace, if_match: Optional[str]
) -> WorkUnitResponse:
    work_unit = await _get_work_unit(session, org_id, work_unit_id)
    _check_if_match(if_match, work_unit.version)

    existing_res = await session.execute(select(WorkUnitMember).where(WorkUnitMember.work_unit_id == work_unit_id))
    for member in existing_res.scalars().all():
        await session.delete(member)
    await session.flush()

    today = date.today()
    for member_input in data.members:
        session.add(
            WorkUnitMember(
                work_unit_id=work_unit_id,
                user_id=member_input.user_id,
                member_role=member_input.member_role,
                allocation_pct=member_input.allocation_pct if member_input.allocation_pct is not None else 100.0,
                valid_from=today,
            )
        )

    work_unit.updated_at = datetime.now(timezone.utc)
    work_unit.version += 1
    await session.flush()
    return await _work_unit_response(session, work_unit)


# --- Progress --------------------------------------------------------------


async def get_progress(session: AsyncSession, org_id: uuid.UUID, work_unit_id: uuid.UUID) -> ProgressResponse:
    work_unit = await _get_work_unit(session, org_id, work_unit_id)

    res = await session.execute(
        select(ProgressSnapshot)
        .where(ProgressSnapshot.work_unit_id == work_unit_id)
        .order_by(ProgressSnapshot.as_of.desc())
    )
    snapshot = res.scalars().first()

    trend_res = await session.execute(
        select(ProgressSnapshot)
        .where(ProgressSnapshot.work_unit_id == work_unit_id)
        .order_by(ProgressSnapshot.as_of.asc())
        .limit(12)
    )
    trend = [
        {"as_of": s.as_of.isoformat(), "planned_pct": float(s.planned_pct), "actual_pct": float(s.actual_pct)}
        for s in trend_res.scalars().all()
    ]

    if snapshot:
        return ProgressResponse(
            as_of=snapshot.as_of,
            planned_pct=float(snapshot.planned_pct),
            actual_pct=float(snapshot.actual_pct),
            spi=float(snapshot.spi) if snapshot.spi is not None else 1.0,
            cpi=float(snapshot.cpi) if snapshot.cpi is not None else 1.0,
            health={
                "overall": snapshot.health_overall,
                "schedule": snapshot.health_schedule,
                "cost": snapshot.health_cost,
                "resource": snapshot.health_resource,
                "risk": snapshot.health_risk,
            },
            trend=trend,
        )

    # No snapshot recorded yet: fall back to the work unit's own progress_pct.
    return ProgressResponse(
        as_of=date.today(),
        planned_pct=0.0,
        actual_pct=float(work_unit.progress_pct),
        spi=1.0,
        cpi=1.0,
        health={"overall": work_unit.health},
        trend=trend,
    )
