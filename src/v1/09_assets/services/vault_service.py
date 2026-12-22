"""Secrets Vault service: access rules, scope checks, versioned secrets, sharing, and reveal auditing."""

from datetime import datetime, timedelta, timezone
import logging
from typing import Optional
import uuid

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from exceptions import (
    PermissionDeniedError,
    ValidationFailedError,
    VaultClientNotFoundError,
    VaultGrantExistsError,
    VaultInvalidScopeError,
    VaultLastManagerError,
    VaultLookupUnavailableError,
    VaultProjectNotFoundError,
    VaultReasonRequiredError,
    VaultRevealLimitError,
    VaultSecretNotFoundError,
    VaultSelfGrantError,
)
from models.asset import (
    Credential,
    CredentialAccessEvent,
    CredentialGrant,
    CredentialVersion,
)
import permissions
from schemas.common import PageResponse
from schemas.vault import (
    ExtraFieldItem,
    GrantLevel,
    VaultAccessEventResponse,
    VaultGrantCreate,
    VaultGrantResponse,
    VaultRevealRequest,
    VaultRevealResponse,
    VaultSecretCreate,
    VaultSecretResponse,
    VaultSecretUpdate,
    VaultVersionResponse,
)
from services import audit_client, vault_crypto
from services.delivery_client import DeliveryClient, WorkUnitRef
from services.identity_client import Actor
from services.notification_client import notification_client
from services.pagination import paginate
from services.revenue_client import ClientRef, RevenueClient

logger = logging.getLogger("assets.vault")

_LEVEL_RANK: dict[str, int] = {"view": 1, "edit": 2, "manage": 3}
_RANK_LEVEL: dict[int, GrantLevel] = {1: "view", 2: "edit", 3: "manage"}
_BREAK_GLASS_REASON_MIN = 10


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_active_grant(grant: CredentialGrant, now: datetime) -> bool:
    return grant.valid_to is None or _as_utc(grant.valid_to) > now


async def _fetch_project_memberships(
    actor: Actor,
    delivery: DeliveryClient,
    *,
    fail_closed: bool = False,
) -> frozenset[uuid.UUID]:
    """Fetch the caller's Delivery project memberships at most once per request."""
    try:
        return await delivery.work_unit_memberships(actor.organization_id, actor.user_id)
    except VaultLookupUnavailableError:
        if fail_closed:
            raise
        logger.warning(
            "Delivery unreachable while resolving project_team grants for org %s user %s; treating memberships as empty",
            actor.organization_id,
            actor.user_id,
        )
        return frozenset()


def _compute_level_from_grants(
    actor: Actor,
    grants: list[CredentialGrant],
    now: datetime,
    project_ids: frozenset[uuid.UUID],
) -> Optional[GrantLevel]:
    """
    Single source of truth for resolving an actor's effective grant level on a secret.

    D3: A user with `user_type == "client_admin"` has `manage` level on every secret in their
    active organization. Any other caller's level is the highest active grant matching them
    (with unknown grant levels such as legacy `"read"` treated as no access).
    """
    if actor.user_type == "client_admin":
        return "manage"

    best_rank = 0
    for grant in grants:
        if not _is_active_grant(grant, now):
            continue
        rank = _LEVEL_RANK.get(grant.level, 0)
        if rank <= best_rank:
            continue
        if grant.principal_type == "user" and grant.principal_id == actor.user_id:
            best_rank = rank
        elif grant.principal_type == "org_unit" and grant.principal_id in actor.member_unit_ids:
            best_rank = rank
        elif grant.principal_type == "project_team" and grant.principal_id in project_ids:
            best_rank = rank

    return _RANK_LEVEL.get(best_rank)


async def _resolve_secret_access(
    session: AsyncSession,
    actor: Actor,
    credential_id: uuid.UUID,
    delivery: DeliveryClient,
    *,
    allow_archived_for_manager: bool = False,
) -> tuple[Credential, Optional[GrantLevel], list[CredentialGrant]]:
    """
    Load a secret inside `actor.organization_id`, compute `my_level`, and enforce visibility.

    Returns 404 (`VAULT_SECRET_NOT_FOUND`) when the secret is outside the org, not visible
    to the caller, or archived (unless `allow_archived_for_manager` and caller holds `vault.manage`).
    """
    row = (
        await session.execute(
            select(Credential).where(
                Credential.id == credential_id,
                Credential.organization_id == actor.organization_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise VaultSecretNotFoundError()

    grants = list(
        (
            await session.execute(
                select(CredentialGrant)
                .where(CredentialGrant.credential_id == row.id)
                .order_by(CredentialGrant.created_at.asc(), CredentialGrant.id.asc())
            )
        ).scalars().all()
    )

    now = datetime.now(timezone.utc)
    if actor.user_type == "client_admin":
        my_level: Optional[GrantLevel] = "manage"
    else:
        needs_projects = any(
            g.principal_type == "project_team"
            and _LEVEL_RANK.get(g.level, 0) > 0
            and _is_active_grant(g, now)
            for g in grants
        )
        project_ids = (
            await _fetch_project_memberships(actor, delivery)
            if needs_projects
            else frozenset()
        )
        my_level = _compute_level_from_grants(actor, grants, now, project_ids)

    is_manager = actor.has(permissions.VAULT_MANAGE)
    if my_level is None and not is_manager:
        raise VaultSecretNotFoundError()
    if row.archived_at is not None and not (allow_archived_for_manager and is_manager):
        raise VaultSecretNotFoundError()

    return row, my_level, grants


def _require_manage_access(my_level: Optional[GrantLevel], actor: Actor) -> None:
    if my_level != "manage" and not actor.has(permissions.VAULT_MANAGE):
        raise PermissionDeniedError(permissions.VAULT_MANAGE)


def _active_user_manager_ids(
    grants: list[CredentialGrant],
    now: datetime,
    *,
    exclude_user_id: Optional[uuid.UUID] = None,
    exclude_grant_id: Optional[uuid.UUID] = None,
) -> list[uuid.UUID]:
    return [
        g.principal_id
        for g in grants
        if g.id != exclude_grant_id
        and g.principal_type == "user"
        and g.level == "manage"
        and _is_active_grant(g, now)
        and g.principal_id != exclude_user_id
    ]


def _record_event(
    session: AsyncSession,
    actor: Actor,
    credential: Credential,
    action: str,
    *,
    version: Optional[int] = None,
    reason: Optional[str] = None,
    detail: Optional[str] = None,
) -> None:
    session.add(
        CredentialAccessEvent(
            organization_id=actor.organization_id,
            credential_id=credential.id,
            user_id=actor.user_id,
            action=action,
            version=version,
            reason=reason,
            detail=detail[:255] if detail else None,
        )
    )
    if action in ("reveal", "break_glass_reveal"):
        category = "sensitive_access"
    elif action in ("grant_add", "grant_remove"):
        category = "access"
    else:
        category = "vault"
    audit_client.stage(
        session,
        actor.organization_id,
        category=category,
        event_type=f"assets.vault.{action}",
        action=action,
        subject_type="assets.credential",
        subject_id=credential.id,
        subject_label=credential.name,
        actor_id=actor.user_id,
        actor_name=actor.name,
        severity="warning" if action == "break_glass_reveal" else "info",
    )


async def _enrich_refs(
    org_id: uuid.UUID,
    rows: list[Credential],
    delivery: DeliveryClient,
    revenue: RevenueClient,
) -> tuple[dict[uuid.UUID, ClientRef], dict[uuid.UUID, WorkUnitRef]]:
    client_ids = [r.client_id for r in rows if r.client_id is not None]
    work_unit_ids = [r.work_unit_id for r in rows if r.work_unit_id is not None]

    clients: dict[uuid.UUID, ClientRef] = {}
    if client_ids:
        try:
            clients = await revenue.client_refs(org_id, client_ids)
        except VaultLookupUnavailableError:
            logger.warning("Revenue unreachable while enriching client names for org %s", org_id)

    projects: dict[uuid.UUID, WorkUnitRef] = {}
    if work_unit_ids:
        try:
            projects = await delivery.work_unit_refs(org_id, work_unit_ids)
        except VaultLookupUnavailableError:
            logger.warning("Delivery unreachable while enriching project names for org %s", org_id)

    return clients, projects


def _to_secret_response(
    row: Credential,
    my_level: Optional[GrantLevel],
    clients: dict[uuid.UUID, ClientRef],
    projects: dict[uuid.UUID, WorkUnitRef],
) -> VaultSecretResponse:
    client_ref = clients.get(row.client_id) if row.client_id is not None else None
    project_ref = projects.get(row.work_unit_id) if row.work_unit_id is not None else None
    return VaultSecretResponse(
        id=row.id,
        name=row.name,
        kind=row.kind,
        scope=row.scope,
        client_id=row.client_id,
        client_name=client_ref.name if client_ref else None,
        client_status=client_ref.status if client_ref else None,
        work_unit_id=row.work_unit_id,
        project_name=project_ref.name if project_ref else None,
        username=row.username,
        url=row.url,
        description=row.description,
        current_version=row.current_version,
        my_level=my_level,
        created_by=row.created_by,
        updated_by=row.updated_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
        archived_at=row.archived_at,
    )


async def list_secrets(
    session: AsyncSession,
    actor: Actor,
    delivery: DeliveryClient,
    revenue: RevenueClient,
    *,
    scope: Optional[str] = None,
    client_id: Optional[uuid.UUID] = None,
    work_unit_id: Optional[uuid.UUID] = None,
    kind: Optional[str] = None,
    q: Optional[str] = None,
    include_archived: bool = False,
    limit: int = 25,
    cursor: Optional[str] = None,
    page: Optional[int] = None,
) -> PageResponse[VaultSecretResponse]:
    now = datetime.now(timezone.utc)
    is_client_admin = actor.user_type == "client_admin"
    is_manager = actor.has(permissions.VAULT_MANAGE)

    query = select(Credential).where(Credential.organization_id == actor.organization_id)

    if not (include_archived and is_manager):
        query = query.where(Credential.archived_at.is_(None))
    if scope:
        query = query.where(Credential.scope == scope)
    if client_id is not None:
        query = query.where(Credential.client_id == client_id)
    if work_unit_id is not None:
        query = query.where(Credential.work_unit_id == work_unit_id)
    if kind:
        query = query.where(Credential.kind == kind)
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        query = query.where(
            Credential.name.ilike(pattern)
            | Credential.username.ilike(pattern)
            | Credential.url.ilike(pattern)
        )

    project_ids: frozenset[uuid.UUID] = frozenset()
    if not is_client_admin:
        active_project_grant_exists = (
            await session.execute(
                select(CredentialGrant.id)
                .join(Credential, Credential.id == CredentialGrant.credential_id)
                .where(
                    Credential.organization_id == actor.organization_id,
                    CredentialGrant.principal_type == "project_team",
                    CredentialGrant.level.in_(tuple(_LEVEL_RANK.keys())),
                    or_(CredentialGrant.valid_to.is_(None), CredentialGrant.valid_to > now),
                )
                .limit(1)
            )
        ).first()
        if active_project_grant_exists is not None:
            project_ids = await _fetch_project_memberships(actor, delivery)

    if not is_client_admin and not is_manager:
        principal_clauses = [
            and_(
                CredentialGrant.principal_type == "user",
                CredentialGrant.principal_id == actor.user_id,
            )
        ]
        if actor.member_unit_ids:
            principal_clauses.append(
                and_(
                    CredentialGrant.principal_type == "org_unit",
                    CredentialGrant.principal_id.in_(tuple(actor.member_unit_ids)),
                )
            )
        if project_ids:
            principal_clauses.append(
                and_(
                    CredentialGrant.principal_type == "project_team",
                    CredentialGrant.principal_id.in_(tuple(project_ids)),
                )
            )
        query = query.where(
            exists(
                select(CredentialGrant.id).where(
                    CredentialGrant.credential_id == Credential.id,
                    CredentialGrant.level.in_(tuple(_LEVEL_RANK.keys())),
                    or_(CredentialGrant.valid_to.is_(None), CredentialGrant.valid_to > now),
                    or_(*principal_clauses),
                )
            )
        )

    rows, page_meta = await paginate(
        session,
        query,
        Credential,
        limit=limit,
        cursor=cursor,
        order_by=Credential.updated_at,
        descending=True,
        page=page,
    )

    grants_by_cred: dict[uuid.UUID, list[CredentialGrant]] = {}
    if rows and not is_client_admin:
        cred_ids = [r.id for r in rows]
        grants = (
            await session.execute(
                select(CredentialGrant).where(CredentialGrant.credential_id.in_(cred_ids))
            )
        ).scalars().all()
        for g in grants:
            grants_by_cred.setdefault(g.credential_id, []).append(g)

    clients, projects = await _enrich_refs(actor.organization_id, rows, delivery, revenue)

    items: list[VaultSecretResponse] = []
    for row in rows:
        level = _compute_level_from_grants(actor, grants_by_cred.get(row.id, []), now, project_ids)
        items.append(_to_secret_response(row, level, clients, projects))

    return PageResponse(data=items, page=page_meta)


async def create_secret(
    session: AsyncSession,
    actor: Actor,
    payload: VaultSecretCreate,
    delivery: DeliveryClient,
    revenue: RevenueClient,
) -> VaultSecretResponse:
    clients: dict[uuid.UUID, ClientRef] = {}
    projects: dict[uuid.UUID, WorkUnitRef] = {}
    resolved_client_id: Optional[uuid.UUID] = None
    resolved_work_unit_id: Optional[uuid.UUID] = None
    create_detail = f"scope={payload.scope}"

    if payload.scope == "company":
        if payload.client_id is not None or payload.work_unit_id is not None:
            raise VaultInvalidScopeError("Company secrets cannot specify client_id or work_unit_id.")
        if payload.share_with_project_team:
            raise VaultInvalidScopeError("Project team sharing is only valid for project secrets.")
    elif payload.scope == "client":
        if payload.client_id is None or payload.work_unit_id is not None:
            raise VaultInvalidScopeError("Client secrets require client_id and must omit work_unit_id.")
        if payload.share_with_project_team:
            raise VaultInvalidScopeError("Project team sharing is only valid for project secrets.")
        client_ref = await revenue.client_ref(actor.organization_id, payload.client_id)
        if client_ref is None:
            raise VaultClientNotFoundError()
        resolved_client_id = client_ref.id
        clients[client_ref.id] = client_ref
        create_detail = f"scope=client client_status={client_ref.status}"
    elif payload.scope == "project":
        if payload.work_unit_id is None:
            raise VaultInvalidScopeError("Project secrets require work_unit_id.")
        project_ref = await delivery.work_unit_ref(actor.organization_id, payload.work_unit_id)
        if project_ref is None:
            raise VaultProjectNotFoundError()
        resolved_work_unit_id = project_ref.id
        resolved_client_id = project_ref.client_id
        projects[project_ref.id] = project_ref
        if resolved_client_id is not None:
            try:
                client_ref = await revenue.client_ref(actor.organization_id, resolved_client_id)
                if client_ref is not None:
                    clients[client_ref.id] = client_ref
            except VaultLookupUnavailableError:
                logger.warning(
                    "Revenue unreachable while naming project client %s for org %s",
                    resolved_client_id,
                    actor.organization_id,
                )

    cred_id = uuid.uuid4()
    plain_payload = {
        "secret": payload.secret,
        "notes": payload.notes,
        "extra_fields": [item.model_dump() for item in payload.extra_fields],
    }
    ciphertext = await vault_crypto.encrypt_payload(
        session, actor.organization_id, cred_id, 1, plain_payload
    )

    now = datetime.now(timezone.utc)
    cred = Credential(
        id=cred_id,
        organization_id=actor.organization_id,
        scope=payload.scope,
        client_id=resolved_client_id,
        work_unit_id=resolved_work_unit_id,
        name=payload.name,
        kind=payload.kind,
        username=payload.username,
        url=payload.url,
        description=payload.description,
        secret_ref=None,
        current_version=1,
        status="active",
        created_by=actor.user_id,
        updated_by=actor.user_id,
        created_at=now,
        updated_at=now,
    )
    session.add(cred)
    await session.flush()

    session.add(
        CredentialVersion(
            credential_id=cred.id,
            version=1,
            ciphertext=ciphertext,
            created_by=actor.user_id,
            created_at=now,
        )
    )
    session.add(
        CredentialGrant(
            credential_id=cred.id,
            principal_type="user",
            principal_id=actor.user_id,
            level="manage",
            granted_by=actor.user_id,
            created_at=now,
        )
    )
    if payload.share_with_project_team and resolved_work_unit_id is not None:
        session.add(
            CredentialGrant(
                credential_id=cred.id,
                principal_type="project_team",
                principal_id=resolved_work_unit_id,
                level="view",
                granted_by=actor.user_id,
                created_at=now,
            )
        )

    _record_event(session, actor, cred, "create", version=1, detail=create_detail)
    await session.commit()
    await session.refresh(cred)
    return _to_secret_response(cred, "manage", clients, projects)


async def get_secret(
    session: AsyncSession,
    actor: Actor,
    credential_id: uuid.UUID,
    delivery: DeliveryClient,
    revenue: RevenueClient,
) -> VaultSecretResponse:
    row, my_level, _ = await _resolve_secret_access(
        session, actor, credential_id, delivery, allow_archived_for_manager=True
    )
    clients, projects = await _enrich_refs(actor.organization_id, [row], delivery, revenue)
    return _to_secret_response(row, my_level, clients, projects)


async def update_secret(
    session: AsyncSession,
    actor: Actor,
    credential_id: uuid.UUID,
    payload: VaultSecretUpdate,
    delivery: DeliveryClient,
    revenue: RevenueClient,
) -> VaultSecretResponse:
    row, my_level, _ = await _resolve_secret_access(
        session, actor, credential_id, delivery, allow_archived_for_manager=False
    )
    if _LEVEL_RANK.get(my_level or "", 0) < _LEVEL_RANK["edit"]:
        raise PermissionDeniedError(permissions.VAULT_WRITE)

    fields_set = payload.model_fields_set
    if fields_set & {"scope", "client_id", "work_unit_id"}:
        raise VaultInvalidScopeError("Scope, client, and project cannot be changed after creation.")

    if "name" in fields_set:
        if payload.name is None:
            raise ValidationFailedError("name", "name cannot be null")
        row.name = payload.name
    if "kind" in fields_set:
        if payload.kind is None:
            raise ValidationFailedError("kind", "kind cannot be null")
        row.kind = payload.kind
    if "username" in fields_set:
        row.username = payload.username
    if "url" in fields_set:
        row.url = payload.url
    if "description" in fields_set:
        row.description = payload.description

    has_secret_input = "secret" in fields_set and payload.secret is not None
    has_other_payload = bool(fields_set & {"notes", "extra_fields"})
    value_updated = has_secret_input or has_other_payload

    now = datetime.now(timezone.utc)
    if value_updated:
        existing_payload: dict = {}
        if row.current_version is not None:
            latest_ver = (
                await session.execute(
                    select(CredentialVersion).where(
                        CredentialVersion.credential_id == row.id,
                        CredentialVersion.version == row.current_version,
                    )
                )
            ).scalar_one_or_none()
            if latest_ver is not None:
                existing_payload = await vault_crypto.decrypt_payload(
                    session, actor.organization_id, row.id, row.current_version, latest_ver.ciphertext
                )

        new_secret = payload.secret if has_secret_input else existing_payload.get("secret")
        if not new_secret:
            raise ValidationFailedError("secret", "secret is required when storing the initial value")
        new_notes = payload.notes if "notes" in fields_set else existing_payload.get("notes")
        new_extra_fields = (
            [item.model_dump() for item in (payload.extra_fields or [])]
            if "extra_fields" in fields_set
            else existing_payload.get("extra_fields", [])
        )

        new_version = (row.current_version or 0) + 1
        ciphertext = await vault_crypto.encrypt_payload(
            session,
            actor.organization_id,
            row.id,
            new_version,
            {"secret": new_secret, "notes": new_notes, "extra_fields": new_extra_fields},
        )
        session.add(
            CredentialVersion(
                credential_id=row.id,
                version=new_version,
                ciphertext=ciphertext,
                created_by=actor.user_id,
                created_at=now,
            )
        )
        row.current_version = new_version
        row.last_rotated_at = now

    row.updated_by = actor.user_id
    row.updated_at = now

    changed_meta = sorted(fields_set & {"name", "kind", "username", "url", "description"})
    action = "update_value" if value_updated else "update"
    detail = f"fields={','.join(changed_meta)}" if changed_meta else None
    _record_event(session, actor, row, action, version=row.current_version, detail=detail)

    await session.commit()
    await session.refresh(row)
    clients, projects = await _enrich_refs(actor.organization_id, [row], delivery, revenue)
    return _to_secret_response(row, my_level, clients, projects)


async def archive_secret(
    session: AsyncSession,
    actor: Actor,
    credential_id: uuid.UUID,
    delivery: DeliveryClient,
) -> None:
    row, my_level, _ = await _resolve_secret_access(
        session, actor, credential_id, delivery, allow_archived_for_manager=True
    )
    if my_level != "manage":
        raise PermissionDeniedError(permissions.VAULT_MANAGE)
    if row.archived_at is not None:
        return

    now = datetime.now(timezone.utc)
    row.archived_at = now
    row.status = "archived"
    row.updated_by = actor.user_id
    row.updated_at = now
    _record_event(session, actor, row, "archive", version=row.current_version)
    await session.commit()


async def reveal_secret(
    session: AsyncSession,
    actor: Actor,
    credential_id: uuid.UUID,
    payload: VaultRevealRequest,
    delivery: DeliveryClient,
) -> VaultRevealResponse:
    row, my_level, grants = await _resolve_secret_access(
        session, actor, credential_id, delivery, allow_archived_for_manager=False
    )

    is_break_glass = False
    cleaned_reason: Optional[str] = None
    if my_level is not None:
        if payload.version is not None and payload.version != row.current_version and my_level != "manage":
            raise PermissionDeniedError(permissions.VAULT_MANAGE)
    elif actor.has(permissions.VAULT_MANAGE):
        is_break_glass = True
        if payload.version is not None and payload.version != row.current_version:
            raise PermissionDeniedError(permissions.VAULT_MANAGE)
        cleaned_reason = (payload.reason or "").strip()
        if len(cleaned_reason) < _BREAK_GLASS_REASON_MIN:
            raise VaultReasonRequiredError()
    else:
        raise VaultSecretNotFoundError()

    target_version = payload.version if payload.version is not None else row.current_version
    if target_version is None:
        raise VaultSecretNotFoundError("No encrypted value is stored for this secret.")

    version_row = (
        await session.execute(
            select(CredentialVersion).where(
                CredentialVersion.credential_id == row.id,
                CredentialVersion.version == target_version,
            )
        )
    ).scalar_one_or_none()
    if version_row is None:
        raise VaultSecretNotFoundError("Secret version not found.")

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=settings.vault_reveal_window_minutes)
    recent_reveals = (
        await session.execute(
            select(func.count(CredentialAccessEvent.id)).where(
                CredentialAccessEvent.organization_id == actor.organization_id,
                CredentialAccessEvent.user_id == actor.user_id,
                CredentialAccessEvent.action.in_(("reveal", "break_glass_reveal")),
                CredentialAccessEvent.created_at >= cutoff,
            )
        )
    ).scalar_one()
    if recent_reveals >= settings.vault_reveal_limit:
        raise VaultRevealLimitError()

    decrypted = await vault_crypto.decrypt_payload(
        session, actor.organization_id, row.id, target_version, version_row.ciphertext
    )

    action = "break_glass_reveal" if is_break_glass else "reveal"
    _record_event(
        session,
        actor,
        row,
        action,
        version=target_version,
        reason=cleaned_reason if is_break_glass else None,
    )
    await session.commit()

    if is_break_glass:
        manager_user_ids = _active_user_manager_ids(grants, now, exclude_user_id=actor.user_id)
        if manager_user_ids:
            notification_client.notify(
                actor.organization_id,
                [],
                roles={"owner": manager_user_ids},
                data={"secret_name": row.name, "actor_name": actor.name, "reason": cleaned_reason, "link": f"/vault?secret={row.id}"},
                urgency="high",
                event_type="assets.vault.break_glass_reveal",
                title=f"Break-glass reveal of {row.name}",
                body=f"{actor.name} revealed {row.name} without a direct grant. Reason: {cleaned_reason}",
                action_url=f"/vault?secret={row.id}",
                subject_type="assets.credential",
                subject_id=row.id,
                skip_user_id=actor.user_id,
            )

    raw_extra = decrypted.get("extra_fields") or []
    extra_items = [ExtraFieldItem.model_validate(item) for item in raw_extra]
    return VaultRevealResponse(
        secret=decrypted["secret"],
        notes=decrypted.get("notes"),
        extra_fields=extra_items,
        version=target_version,
        revealed_at=now,
    )


async def list_versions(
    session: AsyncSession,
    actor: Actor,
    credential_id: uuid.UUID,
    delivery: DeliveryClient,
) -> list[VaultVersionResponse]:
    row, my_level, _ = await _resolve_secret_access(
        session, actor, credential_id, delivery, allow_archived_for_manager=True
    )
    _require_manage_access(my_level, actor)

    versions = (
        await session.execute(
            select(CredentialVersion)
            .where(CredentialVersion.credential_id == row.id)
            .order_by(CredentialVersion.version.desc())
        )
    ).scalars().all()
    return [VaultVersionResponse.model_validate(v) for v in versions]


async def list_grants(
    session: AsyncSession,
    actor: Actor,
    credential_id: uuid.UUID,
    delivery: DeliveryClient,
) -> list[VaultGrantResponse]:
    _, my_level, grants = await _resolve_secret_access(
        session, actor, credential_id, delivery, allow_archived_for_manager=True
    )
    _require_manage_access(my_level, actor)
    return [VaultGrantResponse.model_validate(g) for g in grants]


async def add_grant(
    session: AsyncSession,
    actor: Actor,
    credential_id: uuid.UUID,
    payload: VaultGrantCreate,
    delivery: DeliveryClient,
) -> VaultGrantResponse:
    row, my_level, grants = await _resolve_secret_access(
        session, actor, credential_id, delivery, allow_archived_for_manager=False
    )
    _require_manage_access(my_level, actor)

    if payload.principal_type == "project_team":
        if row.scope != "project" or payload.principal_id != row.work_unit_id:
            raise VaultInvalidScopeError(
                "project_team grants are only allowed on project secrets and must match the secret's project."
            )

    if my_level != "manage":
        if payload.principal_type == "user" and payload.principal_id == actor.user_id:
            raise VaultSelfGrantError()
        if payload.principal_type == "org_unit" and payload.principal_id in actor.member_unit_ids:
            raise VaultSelfGrantError()
        if payload.principal_type == "project_team":
            project_ids = await _fetch_project_memberships(actor, delivery, fail_closed=True)
            if payload.principal_id in project_ids:
                raise VaultSelfGrantError()

    now = datetime.now(timezone.utc)
    valid_to = _as_utc(payload.valid_to) if payload.valid_to is not None else None
    if valid_to is not None and valid_to <= now:
        raise ValidationFailedError("valid_to", "Expiration must be in the future.")

    duplicate = any(
        g.principal_type == payload.principal_type and g.principal_id == payload.principal_id
        for g in grants
    )
    if duplicate:
        raise VaultGrantExistsError()

    grant = CredentialGrant(
        credential_id=row.id,
        principal_type=payload.principal_type,
        principal_id=payload.principal_id,
        level=payload.level,
        granted_by=actor.user_id,
        valid_to=valid_to,
        created_at=now,
    )
    try:
        async with session.begin_nested():
            session.add(grant)
            await session.flush()
    except IntegrityError:
        raise VaultGrantExistsError() from None

    _record_event(
        session,
        actor,
        row,
        "grant_add",
        detail=f"{payload.principal_type}:{payload.principal_id}:{payload.level}",
    )
    await session.commit()
    await session.refresh(grant)

    if my_level != "manage":
        manager_user_ids = _active_user_manager_ids(grants, now, exclude_user_id=actor.user_id)
        if manager_user_ids:
            notification_client.notify(
                actor.organization_id,
                [],
                roles={"owner": manager_user_ids},
                data={"secret_name": row.name, "actor_name": actor.name, "link": f"/vault?secret={row.id}"},
                event_type="assets.vault.sharing_changed",
                title=f"Sharing changed on {row.name}",
                body=f"{actor.name} added {payload.level} access ({payload.principal_type}) on {row.name}.",
                action_url=f"/vault?secret={row.id}",
                subject_type="assets.credential",
                subject_id=row.id,
                skip_user_id=actor.user_id,
            )

    return VaultGrantResponse.model_validate(grant)


async def remove_grant(
    session: AsyncSession,
    actor: Actor,
    credential_id: uuid.UUID,
    grant_id: uuid.UUID,
    delivery: DeliveryClient,
) -> None:
    row, my_level, grants = await _resolve_secret_access(
        session, actor, credential_id, delivery, allow_archived_for_manager=False
    )
    _require_manage_access(my_level, actor)

    target = next((g for g in grants if g.id == grant_id), None)
    if target is None:
        raise VaultSecretNotFoundError("Grant not found.")

    now = datetime.now(timezone.utc)
    if target.level == "manage":
        other_active_managers = sum(
            1
            for g in grants
            if g.id != target.id and g.level == "manage" and _is_active_grant(g, now)
        )
        if other_active_managers == 0:
            raise VaultLastManagerError()

    _record_event(
        session,
        actor,
        row,
        "grant_remove",
        detail=f"{target.principal_type}:{target.principal_id}:{target.level}",
    )
    await session.delete(target)
    await session.commit()

    recipient_ids_list: list[uuid.UUID] = []  # the secret's managers (role "owner")
    if my_level != "manage":
        recipient_ids_list.extend(
            _active_user_manager_ids(
                grants,
                now,
                exclude_user_id=actor.user_id,
                exclude_grant_id=target.id,
            )
        )
    affected = [target.principal_id] if target.principal_type == "user" and target.principal_id != actor.user_id else []

    recipient_ids = list(dict.fromkeys([*recipient_ids_list, *affected]))
    if recipient_ids:
        notification_client.notify(
            actor.organization_id,
            [],
            roles={"owner": recipient_ids_list, "affected_user": affected},
            data={"secret_name": row.name, "actor_name": actor.name, "link": f"/vault?secret={row.id}"},
            event_type="assets.vault.sharing_changed",
            title=f"Sharing changed on {row.name}",
            body=f"{actor.name} removed {target.level} access ({target.principal_type}) on {row.name}.",
            action_url=f"/vault?secret={row.id}",
            subject_type="assets.credential",
            subject_id=row.id,
            skip_user_id=actor.user_id,
        )


async def list_access_events(
    session: AsyncSession,
    actor: Actor,
    credential_id: uuid.UUID,
    delivery: DeliveryClient,
    *,
    limit: int = 25,
    cursor: Optional[str] = None,
    page: Optional[int] = None,
) -> PageResponse[VaultAccessEventResponse]:
    row, my_level, _ = await _resolve_secret_access(
        session, actor, credential_id, delivery, allow_archived_for_manager=True
    )
    _require_manage_access(my_level, actor)

    query = select(CredentialAccessEvent).where(
        CredentialAccessEvent.organization_id == actor.organization_id,
        CredentialAccessEvent.credential_id == row.id,
    )
    rows, page_meta = await paginate(
        session,
        query,
        CredentialAccessEvent,
        limit=limit,
        cursor=cursor,
        order_by=CredentialAccessEvent.created_at,
        descending=True,
        page=page,
    )
    return PageResponse(
        data=[VaultAccessEventResponse.model_validate(event) for event in rows],
        page=page_meta,
    )
