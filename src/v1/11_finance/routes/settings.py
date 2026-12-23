from fastapi import APIRouter, Depends

from dependencies import CurrentActor, DatabaseSession, OrgId, UserId, require_permission
from exceptions import PermissionDeniedError
import permissions
from schemas.finance import SettingsResponse, SettingsUpdate
from services import settings_service

router = APIRouter(prefix="/settings", tags=["settings"])


@router.get("", response_model=SettingsResponse, dependencies=[Depends(require_permission(permissions.EXPENSE_READ))])
async def get_finance_settings(session: DatabaseSession, org_id: OrgId) -> SettingsResponse:
    return await settings_service.read(session, org_id)


@router.patch("", response_model=SettingsResponse, dependencies=[Depends(require_permission(permissions.SETUP_MANAGE))])
async def update_finance_settings(
    body: SettingsUpdate, session: DatabaseSession, org_id: OrgId, user_id: UserId, actor: CurrentActor
) -> SettingsResponse:
    """A new threshold applies to expenses recorded or changed from now on. The default bank or cash account also needs finance.ledger.manage, and switching journal
    approval on or off needs finance.journal.approve (else it could be switched off to post unapproved)."""
    if "default_money_account_id" in body.model_fields_set and not actor.has(permissions.LEDGER_MANAGE):
        raise PermissionDeniedError(permissions.LEDGER_MANAGE)
    wanted = body.journal_approval_required
    if wanted is not None and not actor.has(permissions.JOURNAL_APPROVE):
        if wanted != await settings_service.journal_approval_required(session, org_id):
            raise PermissionDeniedError(permissions.JOURNAL_APPROVE)
    return await settings_service.update(session, org_id, user_id, body)
