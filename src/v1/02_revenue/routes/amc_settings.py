from fastapi import APIRouter, Depends

from dependencies import DatabaseSession, OrgId, require_permission
import permissions
from schemas.amc import AmcSettingsListUpdate, AmcSettingsResponse
from services.amc_settings import AmcSettingsService

router = APIRouter(prefix="/amc-settings", tags=["amc"])

CAN_READ = Depends(require_permission(permissions.AMC_READ))
CAN_MANAGE = Depends(require_permission(permissions.AMC_PLAN_MANAGE))


@router.get("", response_model=AmcSettingsResponse, dependencies=[CAN_READ])
async def get_amc_settings(session: DatabaseSession, org_id: OrgId) -> AmcSettingsResponse:
    """Get the organization's AMC building blocks (seeds defaults on first read)."""
    result = await AmcSettingsService.get_settings(session=session, org_id=org_id)
    await session.commit()
    return result


@router.put("/{list_slug}", response_model=AmcSettingsResponse, dependencies=[CAN_MANAGE])
async def replace_amc_settings_list(
    list_slug: str,
    payload: AmcSettingsListUpdate,
    session: DatabaseSession,
    org_id: OrgId,
) -> AmcSettingsResponse:
    """Replace one AMC settings list (coverage-types, entitlement-kinds, or exclusions)."""
    result = await AmcSettingsService.replace_list(
        session=session,
        org_id=org_id,
        list_slug=list_slug,
        payload=payload,
    )
    await session.commit()
    return result
