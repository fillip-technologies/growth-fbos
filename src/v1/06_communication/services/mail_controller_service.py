"""Business logic for Mail Controller accounts, user access assignments, testing and sent-mail logs."""

from datetime import datetime, timezone
from typing import Literal, Optional
import uuid

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    MailAccountNameTakenError,
    MailAccountNotAssignedError,
    MailAccountNotFoundError,
    MailAccountPausedError,
    MailHostNotAllowedError,
    MailMessageNotFoundError,
    MailSendFailedError,
    PermissionDeniedError,
    ValidationFailedError,
)
from models.mail import MailAccount, MailAccountAccess, MailMessage
import permissions
from schemas.common import PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.emails import EmailContent, MailSend
from schemas.mail_controller import (
    AssignableUser,
    AssignableUsersResponse,
    AttachmentMeta,
    MailAccountCreate,
    MailAccountMineResponse,
    MailAccountResponse,
    MailAccountTestResult,
    MailAccountUpdate,
    MailMessageDetail,
    MailMessageSummary,
)
import services.crypto as crypto
from services.identity_client import Actor, IdentityClient
import services.mail_service as mail_service
import services.public_hosts as public_hosts

_NON_NULLABLE_UPDATE_FIELDS = (
    "name",
    "host",
    "port",
    "encryption",
    "from_name",
    "from_address",
    "is_default",
    "status",
    "user_ids",
)


def can_use_any(actor: Actor) -> bool:
    return actor.has(permissions.MAIL_ACCOUNT_MANAGE)


async def _get_account(session: AsyncSession, org_id: uuid.UUID, account_id: uuid.UUID) -> MailAccount:
    account = (
        await session.execute(
            select(MailAccount).where(MailAccount.id == account_id, MailAccount.organization_id == org_id)
        )
    ).scalars().first()
    if account is None:
        raise MailAccountNotFoundError()
    return account


async def _actor_can_use_account(session: AsyncSession, actor: Actor, account: MailAccount) -> bool:
    """Admins may use any account; everyone else the company's default and the ones assigned to them."""
    if can_use_any(actor) or account.is_default:
        return True
    row = (
        await session.execute(
            select(MailAccountAccess.id).where(
                MailAccountAccess.mail_account_id == account.id,
                MailAccountAccess.user_id == actor.user_id,
            )
        )
    ).scalar_one_or_none()
    return row is not None


def _validate_encryption_auth(encryption: str, username: Optional[str], has_password: bool) -> None:
    if encryption == "none" and (username or has_password):
        raise ValidationFailedError(
            [
                {
                    "field": "encryption",
                    "code": "encryption_required",
                    "message": "Use TLS or SSL when the server needs a password.",
                }
            ]
        )


async def _validate_user_ids(
    identity: IdentityClient,
    org_id: uuid.UUID,
    user_ids: list[uuid.UUID],
) -> tuple[list[uuid.UUID], dict[uuid.UUID, str]]:
    unique_ids = list(dict.fromkeys(user_ids))
    if not unique_ids:
        return [], {}

    people, has_more = await identity.people(org_id)
    known = {p.id: p.name for p in people}
    missing = [uid for uid in unique_ids if uid not in known]
    if missing and has_more:
        still_missing: list[uuid.UUID] = []
        for uid in missing:
            found, _ = await identity.people(org_id, user_id=uid)
            if found:
                known[found[0].id] = found[0].name
            else:
                still_missing.append(uid)
        missing = still_missing

    if missing:
        bad = ", ".join(str(uid) for uid in missing)
        raise ValidationFailedError(
            [{"field": "user_ids", "code": "unknown_users", "message": f"Unknown or inactive user(s): {bad}"}]
        )
    return unique_ids, known


async def _replace_access_rows(
    session: AsyncSession,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    unique_ids: list[uuid.UUID],
    granted_by: uuid.UUID,
) -> None:
    existing_rows = (
        await session.execute(
            select(MailAccountAccess).where(MailAccountAccess.mail_account_id == account_id)
        )
    ).scalars().all()
    wanted = set(unique_ids)
    kept_ids: set[uuid.UUID] = set()
    for row in existing_rows:
        if row.user_id not in wanted:
            await session.delete(row)
        else:
            kept_ids.add(row.user_id)
    for uid in unique_ids:
        if uid not in kept_ids:
            session.add(
                MailAccountAccess(
                    organization_id=org_id,
                    mail_account_id=account_id,
                    user_id=uid,
                    granted_by=granted_by,
                )
            )
    await session.flush()


def _to_account_response(account: MailAccount, users: list[AssignableUser]) -> MailAccountResponse:
    return MailAccountResponse(
        id=account.id,
        name=account.name,
        description=account.description,
        host=account.host,
        port=account.port,
        encryption=account.encryption,
        username=account.username,
        has_password=account.password_encrypted is not None,
        from_name=account.from_name,
        from_address=account.from_address,
        reply_to=account.reply_to,
        is_default=account.is_default,
        status=account.status,
        last_tested_at=account.last_tested_at,
        last_test_ok=account.last_test_ok,
        last_test_error=account.last_test_error,
        users=users,
        created_at=account.created_at,
        updated_at=account.updated_at,
    )


async def _hydrate_accounts(
    session: AsyncSession,
    identity: IdentityClient,
    org_id: uuid.UUID,
    accounts: list[MailAccount],
) -> list[MailAccountResponse]:
    if not accounts:
        return []
    access_rows = (
        await session.execute(
            select(MailAccountAccess)
            .where(MailAccountAccess.mail_account_id.in_([acc.id for acc in accounts]))
            .order_by(MailAccountAccess.created_at.asc())
        )
    ).scalars().all()
    all_user_ids = [row.user_id for row in access_rows]
    names = await identity.people_names(org_id, all_user_ids) if all_user_ids else {}

    by_account: dict[uuid.UUID, list[AssignableUser]] = {}
    for row in access_rows:
        by_account.setdefault(row.mail_account_id, []).append(
            AssignableUser(id=row.user_id, name=names.get(row.user_id, ""))
        )
    return [_to_account_response(acc, by_account.get(acc.id, [])) for acc in accounts]


async def list_assignable_users(identity: IdentityClient, org_id: uuid.UUID) -> AssignableUsersResponse:
    people, has_more = await identity.people(org_id)
    return AssignableUsersResponse(
        data=[AssignableUser(id=p.id, name=p.name) for p in people],
        has_more=has_more,
    )


async def list_mine(session: AsyncSession, actor: Actor) -> MailAccountMineResponse:
    """
    The accounts the signed-in person may send from: the company's default and every account assigned
    to them (all of them for an admin), default first. The same choice the record email forms offer.
    """
    query = select(MailAccount).where(
        MailAccount.organization_id == actor.organization_id,
        MailAccount.status == "active",
    )
    if not can_use_any(actor):
        assigned = select(MailAccountAccess.mail_account_id).where(
            MailAccountAccess.organization_id == actor.organization_id,
            MailAccountAccess.user_id == actor.user_id,
        )
        query = query.where(or_(MailAccount.is_default.is_(True), MailAccount.id.in_(assigned)))
    accounts = (
        await session.execute(query.order_by(MailAccount.is_default.desc(), MailAccount.name.asc()))
    ).scalars().all()
    return MailAccountMineResponse(data=[mail_service.account_to_option(acc) for acc in accounts])


def _account_after_cursor(cursor: Optional[str]):
    if not cursor:
        return None
    position = decode_cursor(cursor)
    try:
        created_at = datetime.fromisoformat(position["created_at"])
        account_id = uuid.UUID(position["id"])
    except (KeyError, TypeError, ValueError):
        return None
    return or_(
        MailAccount.created_at < created_at,
        and_(MailAccount.created_at == created_at, MailAccount.id < account_id),
    )


async def list_accounts(
    session: AsyncSession,
    identity: IdentityClient,
    org_id: uuid.UUID,
    limit: int,
    cursor: Optional[str],
    page: Optional[int] = None,
) -> PageResponse[MailAccountResponse]:
    query = select(MailAccount).where(MailAccount.organization_id == org_id)
    total = None
    if page is not None:
        counted = query.subquery()
        total = (await session.execute(select(func.count()).select_from(counted))).scalar_one()
        query = query.offset((page - 1) * limit)
    elif (after := _account_after_cursor(cursor)) is not None:
        query = query.where(after)

    query = query.order_by(MailAccount.created_at.desc(), MailAccount.id.desc()).limit(limit + 1)
    rows = list((await session.execute(query)).scalars().all())
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if has_more and rows:
        last = rows[-1]
        next_cursor = encode_cursor({"created_at": last.created_at.isoformat(), "id": str(last.id)})
    data = await _hydrate_accounts(session, identity, org_id, rows)
    return PageResponse(
        data=data,
        page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit, total=total, page=page),
    )


async def get_account(
    session: AsyncSession,
    identity: IdentityClient,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
) -> MailAccountResponse:
    account = await _get_account(session, org_id, account_id)
    [hydrated] = await _hydrate_accounts(session, identity, org_id, [account])
    return hydrated


async def create_account(
    session: AsyncSession,
    identity: IdentityClient,
    actor: Actor,
    data: MailAccountCreate,
) -> MailAccountResponse:
    org_id = actor.organization_id
    if not public_hosts.looks_public(data.host):
        raise MailHostNotAllowedError()
    _validate_encryption_auth(data.encryption, data.username, data.password is not None)

    existing = (
        await session.execute(
            select(MailAccount.id).where(MailAccount.organization_id == org_id, MailAccount.name == data.name)
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise MailAccountNameTakenError(data.name)

    password_encrypted = crypto.encrypt(data.password) if data.password is not None else None
    unique_ids, known_names = await _validate_user_ids(identity, org_id, data.user_ids)

    if data.is_default:
        await session.execute(
            update(MailAccount)
            .where(MailAccount.organization_id == org_id, MailAccount.is_default.is_(True))
            .values(is_default=False)
        )

    account = MailAccount(
        organization_id=org_id,
        name=data.name,
        description=data.description,
        host=data.host,
        port=data.port,
        encryption=data.encryption,
        username=data.username,
        password_encrypted=password_encrypted,
        from_name=data.from_name,
        from_address=data.from_address,
        reply_to=data.reply_to,
        is_default=data.is_default,
        status="active",
        created_by=actor.user_id,
    )
    session.add(account)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise MailAccountNameTakenError(data.name) from exc

    if unique_ids:
        await _replace_access_rows(session, org_id, account.id, unique_ids, actor.user_id)

    users = [AssignableUser(id=uid, name=known_names.get(uid, "")) for uid in unique_ids]
    return _to_account_response(account, users)


async def update_account(
    session: AsyncSession,
    identity: IdentityClient,
    actor: Actor,
    account_id: uuid.UUID,
    data: MailAccountUpdate,
) -> MailAccountResponse:
    org_id = actor.organization_id
    account = await _get_account(session, org_id, account_id)
    fields_set = data.model_fields_set

    for field in _NON_NULLABLE_UPDATE_FIELDS:
        if field in fields_set and getattr(data, field) is None:
            raise ValidationFailedError([{"field": field, "code": "required", "message": f"{field} cannot be null."}])

    next_host = data.host if "host" in fields_set and data.host is not None else account.host
    if "host" in fields_set and not public_hosts.looks_public(next_host):
        raise MailHostNotAllowedError()

    next_encryption = (
        data.encryption if "encryption" in fields_set and data.encryption is not None else account.encryption
    )
    next_username = data.username if "username" in fields_set else account.username
    if "password" in fields_set:
        has_next_password = data.password is not None
    else:
        has_next_password = account.password_encrypted is not None
    _validate_encryption_auth(next_encryption, next_username, has_next_password)

    next_status = data.status if "status" in fields_set and data.status is not None else account.status
    if next_status == "paused" and "is_default" in fields_set and data.is_default is True:
        raise ValidationFailedError(
            [
                {
                    "field": "is_default",
                    "code": "account_paused",
                    "message": "A paused mail account cannot be set as the default.",
                }
            ]
        )

    if "name" in fields_set and data.name is not None and data.name != account.name:
        conflict = (
            await session.execute(
                select(MailAccount.id).where(
                    MailAccount.organization_id == org_id,
                    MailAccount.name == data.name,
                    MailAccount.id != account.id,
                )
            )
        ).scalar_one_or_none()
        if conflict is not None:
            raise MailAccountNameTakenError(data.name)

    if "password" in fields_set:
        next_password_encrypted = crypto.encrypt(data.password) if data.password is not None else None
    else:
        next_password_encrypted = account.password_encrypted

    validated_user_ids: Optional[list[uuid.UUID]] = None
    if "user_ids" in fields_set and data.user_ids is not None:
        validated_user_ids, _ = await _validate_user_ids(identity, org_id, data.user_ids)

    next_is_default = (
        data.is_default if "is_default" in fields_set and data.is_default is not None else account.is_default
    )
    if next_status == "paused":
        next_is_default = False

    if next_is_default:
        await session.execute(
            update(MailAccount)
            .where(
                MailAccount.organization_id == org_id,
                MailAccount.id != account.id,
                MailAccount.is_default.is_(True),
            )
            .values(is_default=False)
        )

    for attr in ("name", "description", "host", "port", "encryption", "username", "from_name", "from_address", "reply_to", "status"):
        if attr in fields_set:
            setattr(account, attr, getattr(data, attr))
    account.password_encrypted = next_password_encrypted
    account.is_default = next_is_default

    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise MailAccountNameTakenError(account.name) from exc

    if validated_user_ids is not None:
        await _replace_access_rows(session, org_id, account.id, validated_user_ids, actor.user_id)

    [hydrated] = await _hydrate_accounts(session, identity, org_id, [account])
    return hydrated


async def set_account_users(
    session: AsyncSession,
    identity: IdentityClient,
    actor: Actor,
    account_id: uuid.UUID,
    user_ids: list[uuid.UUID],
) -> MailAccountResponse:
    org_id = actor.organization_id
    account = await _get_account(session, org_id, account_id)
    unique_ids, _ = await _validate_user_ids(identity, org_id, user_ids)
    await _replace_access_rows(session, org_id, account.id, unique_ids, actor.user_id)
    [hydrated] = await _hydrate_accounts(session, identity, org_id, [account])
    return hydrated


async def delete_account(session: AsyncSession, org_id: uuid.UUID, account_id: uuid.UUID) -> None:
    account = await _get_account(session, org_id, account_id)
    await session.execute(delete(MailAccountAccess).where(MailAccountAccess.mail_account_id == account.id))
    await session.execute(
        update(MailMessage).where(MailMessage.mail_account_id == account.id).values(mail_account_id=None)
    )
    await session.delete(account)
    await session.flush()


async def test_account(
    session: AsyncSession,
    actor: Actor,
    account_id: uuid.UUID,
    to: Optional[str],
) -> MailAccountTestResult:
    account = await _get_account(session, actor.organization_id, account_id)
    if not await public_hosts.resolves_to_public(account.host):
        raise MailHostNotAllowedError()

    config = mail_service.config_for_account(account)
    tested_at = datetime.now(timezone.utc)
    error: Optional[str] = None
    ok = True

    if to is None:
        try:
            await mail_service.test_connection(config)
        except MailSendFailedError as exc:
            ok = False
            error = exc.reason[:500]
    else:
        subject = f"Test email from {account.name}"[:255]
        body_text = f"This is a test email from {account.name} ({account.from_address})."
        body_html = mail_service.text_to_html(body_text)
        test_email = EmailContent(to=[to], subject=subject, text=body_text, html=body_html)
        message_id: Optional[str] = None
        try:
            message_id = await mail_service.deliver(
                test_email,
                config,
                account.from_name,
                account.from_address,
                account.reply_to,
            )
        except MailSendFailedError as exc:
            ok = False
            error = exc.reason[:500]

        session.add(
            MailMessage(
                organization_id=actor.organization_id,
                mail_account_id=account.id,
                sent_by_user_id=actor.user_id,
                source="test",
                from_name=account.from_name,
                from_address=account.from_address,
                reply_to=account.reply_to,
                to_addresses=[to],
                cc_addresses=[],
                bcc_addresses=[],
                subject=subject,
                body_text=body_text,
                body_html=body_html,
                attachments_meta=[],
                message_id=message_id,
                status="sent" if ok else "failed",
                error_message=error,
                sent_at=tested_at,
            )
        )

    account.last_tested_at = tested_at
    account.last_test_ok = ok
    account.last_test_error = error
    await session.flush()
    return MailAccountTestResult(ok=ok, error=error, tested_at=tested_at)


def _to_mail_summary(
    msg: MailMessage,
    account_name: Optional[str],
    sent_by_name: Optional[str],
) -> MailMessageSummary:
    return MailMessageSummary(
        id=msg.id,
        mail_account_id=msg.mail_account_id,
        mail_account_name=account_name,
        sent_by_user_id=msg.sent_by_user_id,
        sent_by_name=sent_by_name,
        source=msg.source,
        from_address=msg.from_address,
        to_addresses=list(msg.to_addresses or []),
        cc_addresses=list(msg.cc_addresses or []),
        bcc_addresses=list(msg.bcc_addresses or []),
        subject=msg.subject,
        attachments_meta=[AttachmentMeta(**item) for item in (msg.attachments_meta or [])],
        status=msg.status,
        error_message=msg.error_message,
        sent_at=msg.sent_at,
    )


def _to_mail_detail(
    msg: MailMessage,
    account_name: Optional[str],
    sent_by_name: Optional[str],
) -> MailMessageDetail:
    summary = _to_mail_summary(msg, account_name, sent_by_name)
    return MailMessageDetail(
        **summary.model_dump(),
        from_name=msg.from_name,
        reply_to=msg.reply_to,
        body_text=msg.body_text,
        body_html=msg.body_html,
        message_id=msg.message_id,
    )


async def send_mail(
    session: AsyncSession,
    actor: Actor,
    payload: MailSend,
) -> MailMessageDetail:
    account = await _get_account(session, actor.organization_id, payload.mail_account_id)
    if account.status != "active":
        raise MailAccountPausedError()
    if not await _actor_can_use_account(session, actor, account):
        raise MailAccountNotAssignedError()

    decoded, attachments_meta = mail_service.decode_attachments(
        payload.attachments,
        max_total_bytes=mail_service.MAX_MAIL_ATTACHMENT_BYTES,
    )

    if not await public_hosts.resolves_to_public(account.host):
        raise MailHostNotAllowedError()

    config = mail_service.config_for_account(account)
    html_body = payload.html or mail_service.text_to_html(payload.text)
    email_to_send = payload.model_copy(update={"html": html_body})
    effective_reply_to = payload.reply_to or account.reply_to

    try:
        message_id = await mail_service.deliver(
            email_to_send,
            config,
            account.from_name,
            account.from_address,
            account.reply_to,
            decoded_attachments=decoded,
        )
    except MailSendFailedError as exc:
        session.add(
            MailMessage(
                organization_id=actor.organization_id,
                mail_account_id=account.id,
                sent_by_user_id=actor.user_id,
                source="compose",
                from_name=account.from_name,
                from_address=account.from_address,
                reply_to=effective_reply_to,
                to_addresses=list(payload.to),
                cc_addresses=list(payload.cc),
                bcc_addresses=list(payload.bcc),
                subject=payload.subject,
                body_text=payload.text,
                body_html=html_body,
                attachments_meta=attachments_meta,
                message_id=None,
                status="failed",
                error_message=exc.reason[:500],
            )
        )
        await session.commit()
        raise

    record = MailMessage(
        organization_id=actor.organization_id,
        mail_account_id=account.id,
        sent_by_user_id=actor.user_id,
        source="compose",
        from_name=account.from_name,
        from_address=account.from_address,
        reply_to=effective_reply_to,
        to_addresses=list(payload.to),
        cc_addresses=list(payload.cc),
        bcc_addresses=list(payload.bcc),
        subject=payload.subject,
        body_text=payload.text,
        body_html=html_body,
        attachments_meta=attachments_meta,
        message_id=message_id,
        status="sent",
        error_message=None,
    )
    session.add(record)
    await session.commit()
    return _to_mail_detail(record, account.name, actor.name)


def _mail_after_cursor(cursor: Optional[str]):
    if not cursor:
        return None
    position = decode_cursor(cursor)
    try:
        sent_at = datetime.fromisoformat(position["sent_at"])
        mail_id = uuid.UUID(position["id"])
    except (KeyError, TypeError, ValueError):
        return None
    return or_(
        MailMessage.sent_at < sent_at,
        and_(MailMessage.sent_at == sent_at, MailMessage.id < mail_id),
    )


async def list_mails(
    session: AsyncSession,
    identity: IdentityClient,
    actor: Actor,
    *,
    scope: Literal["mine", "all"] = "mine",
    mail_account_id: Optional[uuid.UUID] = None,
    status: Optional[str] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
    page: Optional[int] = None,
) -> PageResponse[MailMessageSummary]:
    if scope == "all" and not (
        actor.has(permissions.MAIL_LOG_READ) or actor.has(permissions.MAIL_ACCOUNT_MANAGE)
    ):
        raise PermissionDeniedError(permissions.MAIL_LOG_READ)

    query = (
        select(MailMessage, MailAccount.name)
        .outerjoin(MailAccount, MailAccount.id == MailMessage.mail_account_id)
        .where(MailMessage.organization_id == actor.organization_id)
    )
    if scope == "mine":
        query = query.where(MailMessage.sent_by_user_id == actor.user_id)
    if mail_account_id is not None:
        query = query.where(MailMessage.mail_account_id == mail_account_id)
    if status is not None:
        query = query.where(MailMessage.status == status)

    total = None
    if page is not None:
        counted = query.subquery()
        total = (await session.execute(select(func.count()).select_from(counted))).scalar_one()
        query = query.offset((page - 1) * limit)
    elif (after := _mail_after_cursor(cursor)) is not None:
        query = query.where(after)

    query = query.order_by(MailMessage.sent_at.desc(), MailMessage.id.desc()).limit(limit + 1)
    rows = (await session.execute(query)).all()
    has_more = len(rows) > limit
    rows = rows[:limit]

    next_cursor = None
    if has_more and rows:
        last_msg = rows[-1][0]
        next_cursor = encode_cursor({"sent_at": last_msg.sent_at.isoformat(), "id": str(last_msg.id)})

    sender_ids = [msg.sent_by_user_id for msg, _ in rows if msg.sent_by_user_id is not None]
    names = await identity.people_names(actor.organization_id, sender_ids) if sender_ids else {}

    return PageResponse(
        data=[
            _to_mail_summary(
                msg,
                account_name,
                names.get(msg.sent_by_user_id) if msg.sent_by_user_id is not None else None,
            )
            for msg, account_name in rows
        ],
        page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit, total=total, page=page),
    )


async def get_mail(
    session: AsyncSession,
    identity: IdentityClient,
    actor: Actor,
    mail_id: uuid.UUID,
) -> MailMessageDetail:
    row = (
        await session.execute(
            select(MailMessage, MailAccount.name)
            .outerjoin(MailAccount, MailAccount.id == MailMessage.mail_account_id)
            .where(MailMessage.id == mail_id, MailMessage.organization_id == actor.organization_id)
        )
    ).first()
    if row is None:
        raise MailMessageNotFoundError()
    msg, account_name = row

    can_see_all = actor.has(permissions.MAIL_LOG_READ) or actor.has(permissions.MAIL_ACCOUNT_MANAGE)
    if not can_see_all and msg.sent_by_user_id != actor.user_id:
        raise MailMessageNotFoundError()

    sent_by_name = None
    if msg.sent_by_user_id is not None:
        names = await identity.people_names(actor.organization_id, [msg.sent_by_user_id])
        sent_by_name = names.get(msg.sent_by_user_id)

    return _to_mail_detail(msg, account_name, sent_by_name)
