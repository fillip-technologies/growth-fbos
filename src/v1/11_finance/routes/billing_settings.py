"""The money side of how the organization bills (columns of finance_settings): one resource per organization."""

from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Header, Response

from dependencies import DatabaseSession, OrgId, UserId, get_razorpay_client, require_permission
import permissions
from schemas.gateway import (
    RazorpaySettingsResponse,
    RazorpaySettingsUpdate,
    RazorpayTestResponse,
)
from schemas.tax import BillingSettingsResponse, BillingSettingsUpdate
from services import gateway_settings
from services.razorpay_client import RazorpayClient
from services.tax_config_service import TaxConfigService

router = APIRouter(prefix="/billing-settings", tags=["tax"])

CAN_READ = Depends(require_permission(permissions.TAX_READ))
CAN_MANAGE = Depends(require_permission(permissions.TAX_MANAGE))
CAN_MANAGE_GATEWAY = Depends(require_permission(permissions.GATEWAY_MANAGE))
RzpClient = Annotated[RazorpayClient, Depends(get_razorpay_client)]


@router.get("", response_model=BillingSettingsResponse, dependencies=[CAN_READ])
async def get_billing_settings(session: DatabaseSession, org_id: OrgId, response: Response) -> BillingSettingsResponse:
    """The organization's billing settings; every one at its default until changed (version 0)."""
    settings = await TaxConfigService.get_settings(session, org_id)
    response.headers["ETag"] = f'"{settings.version}"'
    return settings


@router.get("/razorpay", response_model=RazorpaySettingsResponse, dependencies=[CAN_MANAGE_GATEWAY])
async def get_razorpay_connection(session: DatabaseSession, org_id: OrgId) -> RazorpaySettingsResponse:
    """This company's Razorpay connection settings (secrets are never returned)."""
    return await gateway_settings.get_razorpay_settings(session, org_id)


@router.put("/razorpay", response_model=RazorpaySettingsResponse, dependencies=[CAN_MANAGE_GATEWAY])
async def update_razorpay_connection(
    payload: RazorpaySettingsUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> RazorpaySettingsResponse:
    """Save this company's Razorpay credentials (encrypted at rest)."""
    result = await gateway_settings.update_razorpay_settings(session, org_id, user_id, payload)
    await session.commit()
    return result


@router.post("/razorpay/test", response_model=RazorpayTestResponse, dependencies=[CAN_MANAGE_GATEWAY])
async def test_razorpay_connection(
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    client: RzpClient,
) -> RazorpayTestResponse:
    """Verify the saved Razorpay Key ID and Key Secret against Razorpay's API."""
    result = await gateway_settings.test_razorpay_connection(session, org_id, user_id, client)
    await session.commit()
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
    settings = await TaxConfigService.update_settings(session, org_id, user_id, payload, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{settings.version}"'
    return settings


@router.get("/razorpay", response_model=RazorpaySettingsResponse, dependencies=[CAN_MANAGE_GATEWAY])
async def get_razorpay_connection(session: DatabaseSession, org_id: OrgId) -> RazorpaySettingsResponse:
    """This company's Razorpay connection settings (secrets are never returned)."""
    return await gateway_settings.get_razorpay_settings(session, org_id)


@router.put("/razorpay", response_model=RazorpaySettingsResponse, dependencies=[CAN_MANAGE_GATEWAY])
async def update_razorpay_connection(
    payload: RazorpaySettingsUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
) -> RazorpaySettingsResponse:
    """Save this company's Razorpay credentials (encrypted at rest)."""
    result = await gateway_settings.update_razorpay_settings(session, org_id, user_id, payload)
    await session.commit()
    return result


@router.post("/razorpay/test", response_model=RazorpayTestResponse, dependencies=[CAN_MANAGE_GATEWAY])
async def test_razorpay_connection(
    session: DatabaseSession,
    org_id: OrgId,
    user_id: UserId,
    client: RzpClient,
) -> RazorpayTestResponse:
    """Verify the saved Razorpay Key ID and Key Secret against Razorpay's API."""
    result = await gateway_settings.test_razorpay_connection(session, org_id, user_id, client)
    await session.commit()
    return result
