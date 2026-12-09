"""Policy & SOP management (M5) reusing GovernancePolicy and PolicyAcknowledgement."""

from datetime import date, datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import DuplicatePolicyCodeError, InvalidStateTransitionError, PolicyNotFoundError
from models.audit import GovernancePolicy, GovernancePolicyVersion, PolicyAcknowledgement
from schemas.common import PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.policies import (
    PolicyAcknowledgementResponse,
    PolicyCreate,
    PolicyResponse,
    PolicyUpdate,
    PolicyVersionCreate,
    PolicyVersionResponse,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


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


async def _to_response(
    session: AsyncSession,
    policy: GovernancePolicy,
    user_id: uuid.UUID,
    *,
    include_versions: bool = True,
) -> PolicyResponse:
    versions = await _versions_for(session, policy.id)
    latest_v = versions[0] if versions else None
    active_v = next((v for v in versions if v.version_no == policy.version_no), latest_v)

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
    return PolicyResponse(
        id=policy.id,
        organization_id=policy.organization_id,
        code=policy.code,
        title=policy.title,
        version_no=policy.version_no,
        kind=active_v.kind if active_v else "policy",
        category=active_v.category if active_v else None,
        summary=active_v.summary if active_v else None,
        content=active_v.content if active_v else None,
        document_id=policy.document_id or (active_v.document_id if active_v else None),
        effective_from=policy.effective_from or (active_v.effective_from if active_v else None),
        review_by=policy.review_by or (active_v.review_by if active_v else None),
        owner_user_id=policy.owner_user_id,
        status=policy.status,
        acknowledgement_count=len(ack_rows),
        acknowledged_by_me=any(a.user_id == user_id for a in ack_rows),
        versions=[PolicyVersionResponse.model_validate(v) for v in versions] if include_versions else [],
    )


async def list_policies(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    kind: Optional[str] = None,
    status_: Optional[str] = None,
    review_due_before: Optional[date] = None,
    q: Optional[str] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
) -> PageResponse[PolicyResponse]:
    query = select(GovernancePolicy).where(GovernancePolicy.organization_id == org_id)
    if status_ is not None:
        query = query.where(GovernancePolicy.status == status_)
    if review_due_before is not None:
        query = query.where(GovernancePolicy.review_by.is_not(None), GovernancePolicy.review_by <= review_due_before)
    if q and q.strip():
        pat = f"%{q.strip()}%"
        query = query.where(or_(GovernancePolicy.code.ilike(pat), GovernancePolicy.title.ilike(pat)))
    if cursor:
        last_code = decode_cursor(cursor).get("code")
        if last_code:
            query = query.where(GovernancePolicy.code > last_code)

    policies = list((await session.execute(query.order_by(GovernancePolicy.code.asc()).limit(limit + 1))).scalars().all())
    items: list[PolicyResponse] = []
    for policy in policies[:limit]:
        resp = await _to_response(session, policy, user_id, include_versions=False)
        if kind is not None and resp.kind != kind:
            continue
        items.append(resp)

    has_more = len(policies) > limit
    next_cursor = encode_cursor({"code": policies[limit - 1].code}) if has_more and policies else None
    return PageResponse(data=items, page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit))


async def create_policy(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID,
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
    policy = GovernancePolicy(
        id=uuid.uuid4(),
        organization_id=org_id,
        code=code,
        title=data.title.strip(),
        version_no=1,
        document_id=data.document_id,
        effective_from=eff,
        review_by=data.review_by,
        owner_user_id=data.owner_user_id or actor_user_id,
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
        document_id=data.document_id,
        effective_from=eff,
        review_by=data.review_by,
        status="published" if data.publish else "draft",
        published_at=now if data.publish else None,
        published_by=actor_user_id if data.publish else None,
        created_by=actor_user_id,
    )
    session.add(ver)
    await session.flush()
    await session.refresh(ver)
    return await _to_response(session, policy, actor_user_id)


async def get_policy_response(
    session: AsyncSession,
    org_id: uuid.UUID,
    policy_id: uuid.UUID,
    user_id: uuid.UUID,
) -> PolicyResponse:
    policy = await _get_policy(session, org_id, policy_id)
    return await _to_response(session, policy, user_id)


async def update_policy(
    session: AsyncSession,
    org_id: uuid.UUID,
    policy_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    data: PolicyUpdate,
) -> PolicyResponse:
    policy = await _get_policy(session, org_id, policy_id)
    if policy.status == "retired":
        raise InvalidStateTransitionError("Retired policies cannot be edited.")

    changes = data.model_dump(exclude_unset=True)
    for field in ("title", "document_id", "effective_from", "review_by", "owner_user_id"):
        if field in changes:
            val = changes[field].strip() if field == "title" and changes[field] else changes[field]
            setattr(policy, field, val)

    versions = await _versions_for(session, policy.id)
    if versions:
        current = versions[0]
        for field in ("kind", "category", "summary", "content", "document_id", "effective_from", "review_by"):
            if field in changes:
                if field == "content" and current.status == "published":
                    raise InvalidStateTransitionError("Create a new version before changing published content.")
                setattr(current, field, changes[field])
    await session.flush()
    return await _to_response(session, policy, actor_user_id)


async def create_version(
    session: AsyncSession,
    org_id: uuid.UUID,
    policy_id: uuid.UUID,
    actor_user_id: uuid.UUID,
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

    if data.publish:
        for old in versions:
            if old.status == "published":
                old.status = "superseded"
        policy.version_no = next_no
        policy.status = "active"
        policy.document_id = doc_id
        policy.effective_from = eff
        policy.review_by = rev

    ver = GovernancePolicyVersion(
        id=uuid.uuid4(),
        policy_id=policy.id,
        version_no=next_no,
        kind=data.kind or (prev.kind if prev else "policy"),
        category=data.category if data.category is not None else (prev.category if prev else None),
        summary=data.summary if data.summary is not None else (prev.summary if prev else None),
        content=data.content if data.content is not None else (prev.content if prev else None),
        document_id=doc_id,
        effective_from=eff,
        review_by=rev,
        status="published" if data.publish else "draft",
        published_at=now if data.publish else None,
        published_by=actor_user_id if data.publish else None,
        created_by=actor_user_id,
    )
    session.add(ver)
    await session.flush()
    await session.refresh(ver)
    return await _to_response(session, policy, actor_user_id)


async def publish_policy(
    session: AsyncSession,
    org_id: uuid.UUID,
    policy_id: uuid.UUID,
    actor_user_id: uuid.UUID,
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
        return await _to_response(session, policy, actor_user_id)

    target = versions[0]
    for old in versions:
        if old.id != target.id and old.status == "published":
            old.status = "superseded"

    target.status = "published"
    target.published_at = now
    target.published_by = actor_user_id
    target.effective_from = target.effective_from or now.date()

    policy.version_no = target.version_no
    policy.status = "active"
    policy.document_id = target.document_id
    policy.effective_from = target.effective_from
    policy.review_by = target.review_by
    await session.flush()
    return await _to_response(session, policy, actor_user_id)


async def retire_policy(
    session: AsyncSession,
    org_id: uuid.UUID,
    policy_id: uuid.UUID,
    actor_user_id: uuid.UUID,
) -> PolicyResponse:
    policy = await _get_policy(session, org_id, policy_id)
    policy.status = "retired"
    await session.flush()
    return await _to_response(session, policy, actor_user_id)


async def acknowledge_policy(
    session: AsyncSession,
    org_id: uuid.UUID,
    policy_id: uuid.UUID,
    user_id: uuid.UUID,
) -> PolicyAcknowledgementResponse:
    policy = await _get_policy(session, org_id, policy_id)
    if policy.status != "active":
        raise InvalidStateTransitionError("Only active published policies or SOPs can be acknowledged.")

    existing = (
        await session.execute(
            select(PolicyAcknowledgement).where(
                PolicyAcknowledgement.policy_id == policy.id,
                PolicyAcknowledgement.user_id == user_id,
                PolicyAcknowledgement.policy_version == policy.version_no,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return PolicyAcknowledgementResponse.model_validate(existing)

    ack = PolicyAcknowledgement(
        id=uuid.uuid4(),
        policy_id=policy.id,
        user_id=user_id,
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
    version_no: Optional[int] = None,
) -> list[PolicyAcknowledgementResponse]:
    policy = await _get_policy(session, org_id, policy_id)
    query = select(PolicyAcknowledgement).where(PolicyAcknowledgement.policy_id == policy.id)
    if version_no is not None:
        query = query.where(PolicyAcknowledgement.policy_version == version_no)
    rows = (await session.execute(query.order_by(PolicyAcknowledgement.acknowledged_at.desc()))).scalars().all()
    return [PolicyAcknowledgementResponse.model_validate(r) for r in rows]
