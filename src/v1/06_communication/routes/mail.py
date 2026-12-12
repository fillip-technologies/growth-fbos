from typing import Literal, Optional
import uuid

from fastapi import APIRouter, Body, Depends, Header, Query, status

from dependencies import CurrentActor, DatabaseSession, Identity, require_any_permission, require_permission
import permissions
from schemas.common import PageResponse
from schemas.emails import MailSend
from schemas.mail_controller import (
    AssignableUsersResponse,
    MailAccountCreate,
    MailAccountMineResponse,
    MailAccountResponse,
    MailAccountTest,
    MailAccountTestResult,
    MailAccountUpdate,
    MailAccountUsers,
    MailMessageDetail,
    MailMessageSummary,
)
import services.mail_controller_service as service

router = APIRouter(tags=["mail-controller"])

CAN_MANAGE = Depends(require_permission(permissions.MAIL_ACCOUNT_MANAGE))
CAN_SEND = Depends(require_permission(permissions.MAIL_SEND))
CAN_VIEW_MAILS = Depends(
    require_any_permission(permissions.MAIL_SEND, permissions.MAIL_LOG_READ, permissions.MAIL_ACCOUNT_MANAGE)
)


@router.get("/mail-accounts/assignable-users", response_model=AssignableUsersResponse, dependencies=[CAN_MANAGE])
async def list_assignable_users(
    actor: CurrentActor,
    identity: Identity,
) -> AssignableUsersResponse:
    """List active organization members who can be assigned to an SMTP mail account."""
    return await service.list_assignable_users(identity, actor.organization_id)


@router.get("/mail-accounts/mine", response_model=MailAccountMineResponse, dependencies=[CAN_SEND])
async def list_my_mail_accounts(
    session: DatabaseSession,
    actor: CurrentActor,
) -> MailAccountMineResponse:
    """List active mail accounts the current user is allowed to send from."""
    return await service.list_mine(session, actor)


@router.get("/mail-accounts", response_model=PageResponse[MailAccountResponse], dependencies=[CAN_MANAGE])
async def list_mail_accounts(
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    page: Optional[int] = Query(
        None, ge=1, description="Page number (from 1). Pages by number instead of cursor and answers page.total"
    ),
) -> PageResponse[MailAccountResponse]:
    """List configured SMTP mail accounts for the organization, newest first."""
    return await service.list_accounts(session, identity, actor.organization_id, limit, cursor, page=page)


@router.post(
    "/mail-accounts",
    response_model=MailAccountResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE],
)
async def create_mail_account(
    payload: MailAccountCreate,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> MailAccountResponse:
    """Create a new SMTP mail account with encrypted credentials."""
    account = await service.create_account(session, identity, actor, payload)
    await session.commit()
    return account


@router.get("/mail-accounts/{account_id}", response_model=MailAccountResponse, dependencies=[CAN_MANAGE])
async def get_mail_account(
    account_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
) -> MailAccountResponse:
    """Fetch a single SMTP mail account."""
    return await service.get_account(session, identity, actor.organization_id, account_id)


@router.patch("/mail-accounts/{account_id}", response_model=MailAccountResponse, dependencies=[CAN_MANAGE])
async def update_mail_account(
    account_id: uuid.UUID,
    payload: MailAccountUpdate,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
) -> MailAccountResponse:
    """Update an SMTP mail account (leave password absent to keep, null to clear)."""
    account = await service.update_account(session, identity, actor, account_id, payload)
    await session.commit()
    return account


@router.delete("/mail-accounts/{account_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_MANAGE])
async def delete_mail_account(
    account_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
) -> None:
    """Delete an SMTP mail account while keeping its sent-mail history."""
    await service.delete_account(session, actor.organization_id, account_id)
    await session.commit()


@router.put("/mail-accounts/{account_id}/users", response_model=MailAccountResponse, dependencies=[CAN_MANAGE])
async def set_mail_account_users(
    account_id: uuid.UUID,
    payload: MailAccountUsers,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
) -> MailAccountResponse:
    """Replace the list of users permitted to send from an SMTP mail account."""
    account = await service.set_account_users(session, identity, actor, account_id, payload.user_ids)
    await session.commit()
    return account


@router.post("/mail-accounts/{account_id}/test", response_model=MailAccountTestResult, dependencies=[CAN_MANAGE])
async def test_mail_account(
    account_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    payload: MailAccountTest = Body(default_factory=MailAccountTest),
) -> MailAccountTestResult:
    """Verify SMTP login/handshake, or send a test email when `to` is provided."""
    result = await service.test_account(session, actor, account_id, payload.to)
    await session.commit()
    return result


@router.post(
    "/mails",
    response_model=MailMessageDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_SEND],
)
async def send_mail(
    payload: MailSend,
    session: DatabaseSession,
    actor: CurrentActor,
) -> MailMessageDetail:
    """Compose and send an email using an assigned active Mail Controller account."""
    return await service.send_mail(session, actor, payload)


@router.get("/mails", response_model=PageResponse[MailMessageSummary], dependencies=[CAN_VIEW_MAILS])
async def list_mails(
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
    scope: Literal["mine", "all"] = Query("mine"),
    mail_account_id: Optional[uuid.UUID] = Query(None),
    status_filter: Optional[Literal["sent", "failed"]] = Query(None, alias="status"),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    page: Optional[int] = Query(
        None, ge=1, description="Page number (from 1). Pages by number instead of cursor and answers page.total"
    ),
) -> PageResponse[MailMessageSummary]:
    """List sent and failed emails newest first, scoped to own mail or all org mail."""
    return await service.list_mails(
        session,
        identity,
        actor,
        scope=scope,
        mail_account_id=mail_account_id,
        status=status_filter,
        limit=limit,
        cursor=cursor,
        page=page,
    )


@router.get("/mails/{mail_id}", response_model=MailMessageDetail, dependencies=[CAN_VIEW_MAILS])
async def get_mail(
    mail_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
) -> MailMessageDetail:
    """Fetch a single sent or failed email record."""
    return await service.get_mail(session, identity, actor, mail_id)
