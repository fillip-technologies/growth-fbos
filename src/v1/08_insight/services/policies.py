"""Policy & SOP management (M5 + SP1) reusing GovernancePolicy and PolicyAcknowledgement."""

from datetime import date, datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import and_, delete, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    CreateNewVersionRequiredError,
    DuplicatePolicyCodeError,
    InvalidStateTransitionError,
    NotInAudienceError,
    PeopleUnavailableError,
    PermissionDeniedError,
    PolicyNotFoundError,
    ValidationFailedError,
)
from models.audit import GovernancePolicy, GovernancePolicyVersion, PolicyAcknowledgement, PolicyLink
import permissions
from schemas.common import PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.policies import (
    PolicyAcknowledgedPerson,
    PolicyAcknowledgementResponse,
    PolicyAcknowledgementStatusResponse,
    PolicyCreate,
    PolicyLinkInput,
    PolicyLinkResponse,
    PolicyPendingPerson,
    PolicyResponse,
    PolicyStep,
    PolicyUpdate,
    PolicyVersionCreate,
    PolicyVersionResponse,
)
from services.identity_client import Actor, IdentityClient, Person

_VERSIONED_FIELDS = frozenset(
    {"kind", "category", "summary", "content", "steps", "document_id", "effective_from", "review_by"}
)
_METADATA_FIELDS = frozenset({"title", "owner_user_id", "owner_unit_id", "audience_unit_ids", "acknowledgement_required"})


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _is_manager(actor: Actor) -> bool:
    return actor.has(permissions.POLICY_MANAGE)


def _can_manage_or_own(actor: Actor, policy: GovernancePolicy) -> bool:
    return _is_manager(actor) or policy.owner_user_id == actor.user_id


def _dedupe_uuids(ids: list[uuid.UUID]) -> list[str]:
    return [str(uid) for uid in dict.fromkeys(ids)]


def _parse_uuids(raw: Optional[list]) -> list[uuid.UUID]:
    return [uuid.UUID(str(u)) for u in (raw or [])]


def _steps_to_json(steps: Optional[list[PolicyStep]]) -> Optional[list[dict]]:
    if steps is None:
        return None
    return [step.model_dump() for step in steps]


async def _get_policy(session: AsyncSession, org_id: uuid.UUID, policy_id: uuid.UUID) -> GovernancePolicy:
    policy = (
        await session.execute(
            select(GovernancePolicy).where(
                GovernancePolicy.id == policy_id,
                GovernancePolicy.organization_id == org_id,
            )
        )
    ).scalar_one_or_none()
    if policy is None:
        raise PolicyNotFoundError(str(policy_id))
    return policy


async def _versions_for(session: AsyncSession, policy_id: uuid.UUID) -> list[GovernancePolicyVersion]:
    return list(
        (
            await session.execute(
                select(GovernancePolicyVersion)
                .where(GovernancePolicyVersion.policy_id == policy_id)
                .order_by(GovernancePolicyVersion.version_no.desc())
            )
        ).scalars().all()
    )


async def _links_for(session: AsyncSession, policy_id: uuid.UUID) -> list[PolicyLink]:
    return list(
        (
            await session.execute(
                select(PolicyLink)
                .where(PolicyLink.policy_id == policy_id)
                .order_by(PolicyLink.created_at.asc(), PolicyLink.label.asc())
            )
        ).scalars().all()
    )


async def _is_user_in_audience(
    identity_client: IdentityClient,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    unit_ids: list[uuid.UUID],
    cache: Optional[dict[uuid.UUID, bool]] = None,
) -> bool:
    if not unit_ids:
        return True
    for unit_id in unit_ids:
        if cache is not None and unit_id in cache:
            in_unit = cache[unit_id]
        else:
            matches = await identity_client.people(org_id, unit_id=unit_id, user_id=user_id)
            in_unit = len(matches) > 0
            if cache is not None:
                cache[unit_id] = in_unit
        if in_unit:
            return True
    return False


async def _to_response(
    session: AsyncSession,
    policy: GovernancePolicy,
    actor: Actor,
    *,
    include_versions: bool = True,
) -> PolicyResponse:
    versions = await _versions_for(session, policy.id)
    latest_v = versions[0] if versions else None
    active_v = next((v for v in versions if v.version_no == policy.version_no), latest_v)
    links = await _links_for(session, policy.id)

    ack_rows = list(
        (
            await session.execute(
                select(PolicyAcknowledgement).where(
                    PolicyAcknowledgement.policy_id == policy.id,
                    PolicyAcknowledgement.policy_version == policy.version_no,
                )
            )
        ).scalars().all()
    )
    can_see_history = _can_manage_or_own(actor, policy)
    return PolicyResponse(
        id=policy.id,
        organization_id=policy.organization_id,
        code=policy.code,
        title=policy.title,
        version_no=policy.version_no,
        kind=policy.kind or (active_v.kind if active_v else "policy"),
        category=active_v.category if active_v else None,
        summary=active_v.summary if active_v else None,
        content=active_v.content if active_v else None,
        steps=active_v.steps if active_v else None,
        document_id=policy.document_id or (active_v.document_id if active_v else None),
        effective_from=policy.effective_from or (active_v.effective_from if active_v else None),
        review_by=policy.review_by or (active_v.review_by if active_v else None),
        owner_user_id=policy.owner_user_id,
        owner_unit_id=policy.owner_unit_id,
        audience_unit_ids=_parse_uuids(policy.audience_unit_ids),
        acknowledgement_required=bool(policy.acknowledgement_required),
        status=policy.status,
        acknowledgement_count=len(ack_rows),
        acknowledged_by_me=any(a.user_id == actor.user_id for a in ack_rows),
        links=[PolicyLinkResponse.model_validate(link) for link in links],
        versions=[PolicyVersionResponse.model_validate(v) for v in versions]
        if (include_versions and can_see_history)
        else [],
    )


def _apply_base_filters(
    org_id: uuid.UUID,
    actor: Actor,
    *,
    kind: Optional[str],
    status_: Optional[str],
    review_due_before: Optional[date],
    q: Optional[str],
    for_me: bool,
    task_type_id: Optional[uuid.UUID],
    workflow_definition_id: Optional[uuid.UUID],
):
    query = select(GovernancePolicy).where(GovernancePolicy.organization_id == org_id)

    if kind is not None:
        query = query.where(GovernancePolicy.kind == kind)

    target_clauses = []
    if task_type_id is not None:
        target_clauses.append(and_(PolicyLink.target_type == "task_type", PolicyLink.target_id == task_type_id))
    if workflow_definition_id is not None:
        target_clauses.append(
            and_(PolicyLink.target_type == "workflow_definition", PolicyLink.target_id == workflow_definition_id)
        )
    if target_clauses:
        query = query.where(
            GovernancePolicy.status == "active",
            exists(select(PolicyLink.id).where(PolicyLink.policy_id == GovernancePolicy.id, or_(*target_clauses))),
        )

    if for_me:
        already_acked = exists(
            select(PolicyAcknowledgement.id).where(
                PolicyAcknowledgement.policy_id == GovernancePolicy.id,
                PolicyAcknowledgement.user_id == actor.user_id,
                PolicyAcknowledgement.policy_version == GovernancePolicy.version_no,
            )
        )
        query = query.where(
            GovernancePolicy.status == "active",
            GovernancePolicy.acknowledgement_required.is_(True),
            ~already_acked,
        )
        if status_ is not None:
            query = query.where(GovernancePolicy.status == status_)
    elif not target_clauses:
        if status_ is not None:
            if status_ == "draft" and not _is_manager(actor):
                query = query.where(
                    GovernancePolicy.status == "draft",
                    GovernancePolicy.owner_user_id == actor.user_id,
                )
            else:
                query = query.where(GovernancePolicy.status == status_)
        elif not _is_manager(actor):
            query = query.where(
                or_(
                    GovernancePolicy.status == "active",
                    and_(GovernancePolicy.owner_user_id == actor.user_id, GovernancePolicy.status == "draft"),
                )
            )
    elif status_ is not None:
        query = query.where(GovernancePolicy.status == status_)

    if review_due_before is not None:
        query = query.where(GovernancePolicy.review_by.is_not(None), GovernancePolicy.review_by <= review_due_before)
    if q and q.strip():
        pat = f"%{q.strip()}%"
        query = query.where(or_(GovernancePolicy.code.ilike(pat), GovernancePolicy.title.ilike(pat)))

    return query


async def list_policies(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    identity_client: IdentityClient,
    *,
    kind: Optional[str] = None,
    status_: Optional[str] = None,
    review_due_before: Optional[date] = None,
    q: Optional[str] = None,
    for_me: bool = False,
    task_type_id: Optional[uuid.UUID] = None,
    workflow_definition_id: Optional[uuid.UUID] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[PolicyResponse]:
    base_query = _apply_base_filters(
        org_id,
        actor,
        kind=kind,
        status_=status_,
        review_due_before=review_due_before,
        q=q,
        for_me=for_me,
        task_type_id=task_type_id,
        workflow_definition_id=workflow_definition_id,
    )
    last_code = decode_cursor(cursor).get("code") if cursor else None

    if not for_me:
        query = base_query
        if last_code:
            query = query.where(GovernancePolicy.code > last_code)
        policies = list((await session.execute(query.order_by(GovernancePolicy.code.asc()).limit(limit + 1))).scalars().all())
        page_policies = policies[:limit]
        has_more = len(policies) > limit
        next_cursor = encode_cursor({"code": page_policies[-1].code}) if has_more and page_policies else None
    else:
        matched: list[GovernancePolicy] = []
        unit_cache: dict[uuid.UUID, bool] = {}
        batch_size = max(limit + 1, 50)
        scan_after = last_code
        while len(matched) <= limit:
            batch_query = base_query
            if scan_after:
                batch_query = batch_query.where(GovernancePolicy.code > scan_after)
            batch = list(
                (await session.execute(batch_query.order_by(GovernancePolicy.code.asc()).limit(batch_size)))
                .scalars()
                .all()
            )
            if not batch:
                break
            for policy in batch:
                unit_ids = _parse_uuids(policy.audience_unit_ids)
                if await _is_user_in_audience(identity_client, org_id, actor.user_id, unit_ids, cache=unit_cache):
                    matched.append(policy)
                    if len(matched) > limit:
                        break
            scan_after = batch[-1].code
            if len(batch) < batch_size:
                break
        page_policies = matched[:limit]
        has_more = len(matched) > limit
        next_cursor = encode_cursor({"code": page_policies[-1].code}) if has_more and page_policies else None

    items = [await _to_response(session, policy, actor, include_versions=False) for policy in page_policies]
    return PageResponse(data=items, page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit))


async def create_policy(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    data: PolicyCreate,
) -> PolicyResponse:
    code = data.code.strip().upper()
    dup = (
        await session.execute(
            select(GovernancePolicy.id).where(GovernancePolicy.organization_id == org_id, GovernancePolicy.code == code)
        )
    ).scalar_one_or_none()
    if dup is not None:
        raise DuplicatePolicyCodeError(code)

    now = _now()
    eff = data.effective_from or (now.date() if data.publish else None)
    ack_required = data.acknowledgement_required if data.acknowledgement_required is not None else (data.kind == "sop")
    policy = GovernancePolicy(
        id=uuid.uuid4(),
        organization_id=org_id,
        code=code,
        title=data.title.strip(),
        kind=data.kind,
        version_no=1,
        document_id=data.document_id,
        effective_from=eff,
        review_by=data.review_by,
        owner_user_id=data.owner_user_id or actor.user_id,
        owner_unit_id=data.owner_unit_id,
        audience_unit_ids=_dedupe_uuids(data.audience_unit_ids),
        acknowledgement_required=ack_required,
        status="active" if data.publish else "draft",
    )
    session.add(policy)
    await session.flush()

    ver = GovernancePolicyVersion(
        id=uuid.uuid4(),
        policy_id=policy.id,
        version_no=1,
        kind=data.kind,
        category=data.category,
        summary=data.summary,
        content=data.content,
        steps=_steps_to_json(data.steps),
        document_id=data.document_id,
        effective_from=eff,
        review_by=data.review_by,
        status="published" if data.publish else "draft",
        published_at=now if data.publish else None,
        published_by=actor.user_id if data.publish else None,
        created_by=actor.user_id,
    )
    session.add(ver)
    await session.flush()
    await session.refresh(ver)
    return await _to_response(session, policy, actor)


async def get_policy_response(
    session: AsyncSession,
    org_id: uuid.UUID,
    policy_id: uuid.UUID,
    actor: Actor,
) -> PolicyResponse:
    policy = await _get_policy(session, org_id, policy_id)
    if policy.status == "draft" and not _can_manage_or_own(actor, policy):
        raise PolicyNotFoundError(str(policy_id))
    return await _to_response(session, policy, actor)


async def update_policy(
    session: AsyncSession,
    org_id: uuid.UUID,
    policy_id: uuid.UUID,
    actor: Actor,
    data: PolicyUpdate,
) -> PolicyResponse:
    policy = await _get_policy(session, org_id, policy_id)
    if policy.status == "retired":
        raise InvalidStateTransitionError("Retired policies cannot be edited.")

    changes = data.model_dump(exclude_unset=True)
    versions = await _versions_for(session, policy.id)
    current = versions[0] if versions else None

    versioned_changes = {
        field: changes[field]
        for field in _VERSIONED_FIELDS
        if field in changes and not (field == "kind" and changes[field] == policy.kind)
    }
    if versioned_changes and (current is None or current.status != "draft"):
        raise CreateNewVersionRequiredError()

    for field in _METADATA_FIELDS:
        if field not in changes:
            continue
        val = changes[field]
        if field == "title" and val:
            val = val.strip()
        elif field == "audience_unit_ids":
            val = _dedupe_uuids(val or [])
        setattr(policy, field, val)

    if current is not None and current.status == "draft":
        for field in _VERSIONED_FIELDS:
            if field not in changes:
                continue
            if field == "steps":
                current.steps = _steps_to_json(data.steps)
            else:
                setattr(current, field, changes[field])
            if field == "kind":
                if policy.status == "draft":
                    policy.kind = changes["kind"]  # an active policy takes the kind when the draft is published
            elif policy.status == "draft" and field in ("document_id", "effective_from", "review_by"):
                setattr(policy, field, changes[field])

    await session.flush()
    return await _to_response(session, policy, actor)


async def create_version(
    session: AsyncSession,
    org_id: uuid.UUID,
    policy_id: uuid.UUID,
    actor: Actor,
    data: PolicyVersionCreate,
) -> PolicyResponse:
    policy = await _get_policy(session, org_id, policy_id)
    if policy.status == "retired":
        raise InvalidStateTransitionError("Retired policies cannot add new versions.")

    versions = await _versions_for(session, policy.id)
    prev = versions[0] if versions else None
    next_no = (prev.version_no if prev else policy.version_no) + 1
    now = _now()
    eff = data.effective_from if data.effective_from is not None else (now.date() if data.publish else policy.effective_from)
    rev = data.review_by if data.review_by is not None else policy.review_by
    doc_id = data.document_id if data.document_id is not None else policy.document_id
    resolved_kind = data.kind or (prev.kind if prev else None) or policy.kind or "policy"
    if data.publish or policy.status == "draft":
        policy.kind = resolved_kind

    if data.publish:
        for old in versions:
            if old.status == "published":
                old.status = "superseded"
        policy.version_no = next_no
        policy.status = "active"
        policy.document_id = doc_id
        policy.effective_from = eff
        policy.review_by = rev

    steps_value = _steps_to_json(data.steps) if "steps" in data.model_fields_set else (prev.steps if prev else None)

    ver = GovernancePolicyVersion(
        id=uuid.uuid4(),
        policy_id=policy.id,
        version_no=next_no,
        kind=resolved_kind,
        # A field sent (even as null) is the new version's; a field left out carries over.
        category=data.category if "category" in data.model_fields_set else (prev.category if prev else None),
        summary=data.summary if "summary" in data.model_fields_set else (prev.summary if prev else None),
        content=data.content if "content" in data.model_fields_set else (prev.content if prev else None),
        steps=steps_value,
        document_id=doc_id,
        effective_from=eff,
        review_by=rev,
        status="published" if data.publish else "draft",
        published_at=now if data.publish else None,
        published_by=actor.user_id if data.publish else None,
        created_by=actor.user_id,
    )
    session.add(ver)
    await session.flush()
    await session.refresh(ver)
    return await _to_response(session, policy, actor)


async def publish_policy(
    session: AsyncSession,
    org_id: uuid.UUID,
    policy_id: uuid.UUID,
    actor: Actor,
) -> PolicyResponse:
    policy = await _get_policy(session, org_id, policy_id)
    if policy.status == "retired":
        raise InvalidStateTransitionError("Retired policies cannot be published.")

    versions = await _versions_for(session, policy.id)
    now = _now()
    if not versions:
        policy.status = "active"
        policy.effective_from = policy.effective_from or now.date()
        await session.flush()
        return await _to_response(session, policy, actor)

    target = versions[0]
    for old in versions:
        if old.id != target.id and old.status == "published":
            old.status = "superseded"

    target.status = "published"
    target.published_at = now
    target.published_by = actor.user_id
    target.effective_from = target.effective_from or now.date()

    policy.version_no = target.version_no
    policy.kind = target.kind
    policy.status = "active"
    policy.document_id = target.document_id
    policy.effective_from = target.effective_from
    policy.review_by = target.review_by
    await session.flush()
    return await _to_response(session, policy, actor)


async def retire_policy(
    session: AsyncSession,
    org_id: uuid.UUID,
    policy_id: uuid.UUID,
    actor: Actor,
) -> PolicyResponse:
    policy = await _get_policy(session, org_id, policy_id)
    policy.status = "retired"
    await session.flush()
    return await _to_response(session, policy, actor)


async def replace_links(
    session: AsyncSession,
    org_id: uuid.UUID,
    policy_id: uuid.UUID,
    actor: Actor,
    links: list[PolicyLinkInput],
) -> PolicyResponse:
    policy = await _get_policy(session, org_id, policy_id)
    if policy.status == "retired":
        raise InvalidStateTransitionError("Retired policies cannot be edited.")

    seen: set[tuple[str, uuid.UUID]] = set()
    for idx, item in enumerate(links):
        key = (item.target_type, item.target_id)
        if key in seen:
            raise ValidationFailedError(
                [{"field": f"links[{idx}]", "code": "duplicate_link", "message": "Duplicate target link"}]
            )
        seen.add(key)

    await session.execute(delete(PolicyLink).where(PolicyLink.policy_id == policy.id))
    await session.flush()

    for item in links:
        session.add(
            PolicyLink(
                id=uuid.uuid4(),
                policy_id=policy.id,
                target_type=item.target_type,
                target_id=item.target_id,
                label=item.label,
                created_by=actor.user_id,
            )
        )
    await session.flush()
    return await _to_response(session, policy, actor)


async def acknowledge_policy(
    session: AsyncSession,
    org_id: uuid.UUID,
    policy_id: uuid.UUID,
    actor: Actor,
    identity_client: IdentityClient,
) -> PolicyAcknowledgementResponse:
    policy = await _get_policy(session, org_id, policy_id)
    if policy.status != "active":
        raise InvalidStateTransitionError("Only active published policies or SOPs can be acknowledged.")

    unit_ids = _parse_uuids(policy.audience_unit_ids)
    if unit_ids and not await _is_user_in_audience(identity_client, org_id, actor.user_id, unit_ids):
        raise NotInAudienceError()

    existing = (
        await session.execute(
            select(PolicyAcknowledgement).where(
                PolicyAcknowledgement.policy_id == policy.id,
                PolicyAcknowledgement.user_id == actor.user_id,
                PolicyAcknowledgement.policy_version == policy.version_no,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return PolicyAcknowledgementResponse.model_validate(existing)

    ack = PolicyAcknowledgement(
        id=uuid.uuid4(),
        policy_id=policy.id,
        user_id=actor.user_id,
        policy_version=policy.version_no,
    )
    session.add(ack)
    await session.flush()
    await session.refresh(ack)
    return PolicyAcknowledgementResponse.model_validate(ack)


async def list_acknowledgements(
    session: AsyncSession,
    org_id: uuid.UUID,
    policy_id: uuid.UUID,
    actor: Actor,
    version_no: Optional[int] = None,
) -> list[PolicyAcknowledgementResponse]:
    policy = await _get_policy(session, org_id, policy_id)
    if not _can_manage_or_own(actor, policy):
        raise PermissionDeniedError(permissions.POLICY_MANAGE)

    query = select(PolicyAcknowledgement).where(PolicyAcknowledgement.policy_id == policy.id)
    if version_no is not None:
        query = query.where(PolicyAcknowledgement.policy_version == version_no)
    rows = (await session.execute(query.order_by(PolicyAcknowledgement.acknowledged_at.desc()))).scalars().all()
    return [PolicyAcknowledgementResponse.model_validate(r) for r in rows]


async def get_acknowledgement_status(
    session: AsyncSession,
    org_id: uuid.UUID,
    policy_id: uuid.UUID,
    actor: Actor,
    identity_client: IdentityClient,
) -> PolicyAcknowledgementStatusResponse:
    policy = await _get_policy(session, org_id, policy_id)
    if not _can_manage_or_own(actor, policy):
        raise PermissionDeniedError(permissions.POLICY_MANAGE)

    unit_ids = _parse_uuids(policy.audience_unit_ids)
    audience_by_id: dict[uuid.UUID, Person] = {}
    complete = True
    for unit_id in unit_ids or [None]:
        found, has_more = await identity_client.people_page(org_id, unit_id=unit_id)
        complete = complete and not has_more
        for person in found:
            audience_by_id[person.id] = person

    ack_rows = list(
        (
            await session.execute(
                select(PolicyAcknowledgement)
                .where(
                    PolicyAcknowledgement.policy_id == policy.id,
                    PolicyAcknowledgement.policy_version == policy.version_no,
                )
                .order_by(PolicyAcknowledgement.acknowledged_at.desc())
            )
        ).scalars().all()
    )

    missing_ids = [ack.user_id for ack in ack_rows if ack.user_id not in audience_by_id]
    extra_names: dict[uuid.UUID, str] = {}
    if missing_ids:
        try:
            extra_names = await identity_client.people_names(org_id, missing_ids)
        except PeopleUnavailableError:
            extra_names = {}

    acknowledged = [
        PolicyAcknowledgedPerson(
            user_id=ack.user_id,
            name=audience_by_id[ack.user_id].name
            if ack.user_id in audience_by_id
            else extra_names.get(ack.user_id, ""),
            acknowledged_at=ack.acknowledged_at,
        )
        for ack in ack_rows
    ]
    acked_ids = {ack.user_id for ack in ack_rows}
    pending = [
        PolicyPendingPerson(user_id=person.id, name=person.name, unit_id=person.home_unit_id)
        for person in sorted(audience_by_id.values(), key=lambda p: (p.name.lower(), str(p.id)))
        if person.id not in acked_ids
    ]

    return PolicyAcknowledgementStatusResponse(
        version_no=policy.version_no,
        audience_size=len(audience_by_id),
        complete=complete,
        acknowledged=acknowledged,
        pending=pending,
    )
