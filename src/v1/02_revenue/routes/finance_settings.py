"""How the organization runs CRM billing, approvals and renewals (finance_settings): one resource per organization."""

from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, Response

from dependencies import DatabaseSession, OrgId, UserId, require_permission
from finance import policies
from models.finance_settings import BillingSettings
import permissions
from schemas.tax import BillingSettingsResponse, BillingSettingsUpdate
from services.versioning import check_version

router = APIRouter(prefix="/finance-settings", tags=["tax"])

CAN_READ = Depends(require_permission(permissions.TAX_READ))
CAN_MANAGE = Depends(require_permission(permissions.TAX_MANAGE))


@router.get("", response_model=BillingSettingsResponse, dependencies=[CAN_READ])
async def get_billing_settings(session: DatabaseSession, org_id: OrgId, response: Response) -> BillingSettingsResponse:
    """The organization's CRM billing settings; every one at its default until changed (version 0)."""
    settings = await policies.load_settings(session, org_id)
    result = BillingSettingsResponse.model_validate(settings)
    if await session.get(BillingSettings, org_id) is None:
        result.version = 0
    response.headers["ETag"] = f'"{result.version}"'
    return result


@router.patch("", response_model=BillingSettingsResponse, dependencies=[CAN_MANAGE])
async def update_billing_settings(
    payload: BillingSettingsUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> BillingSettingsResponse:
    saved = await session.get(BillingSettings, org_id)
    check_version(if_match, saved.version if saved else 0)
    changes = payload.model_dump(exclude_unset=True)
    if saved is None:
        saved = policies.defaults(org_id)
        saved.version = 0
        session.add(saved)
    for field, value in changes.items():
        setattr(saved, field, value)
    saved.version += 1
    saved.updated_by = user_id
    saved.updated_at = datetime.now(timezone.utc)
    await session.commit()
    result = BillingSettingsResponse.model_validate(saved)
    response.headers["ETag"] = f'"{result.version}"'
    return result
