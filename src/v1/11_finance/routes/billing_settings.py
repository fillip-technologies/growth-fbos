"""The money side of how the organization bills (columns of finance_settings): one resource per organization."""

from typing import Annotated, Optional
import uuid

from fastapi import APIRouter, Depends, Header, Query, Response

from dependencies import DatabaseSession, OrgId, UserId, get_razorpay_client, require_permission
import permissions
from schemas.gateway import (
    OnlinePaymentsStatus,
    RazorpaySettingsResponse,
    RazorpaySettingsUpdate,
    RazorpayTestResponse,
    WebhookEventListResponse,
    WebhookEventResponse,
)
from schemas.tax import BillingSettingsResponse, BillingSettingsUpdate
from services import customer_portal, gateway_settings, webhook_worker
from services.razorpay_client import RazorpayClient
from services.tax_config_service import TaxConfigService

router = APIRouter(prefix="/billing-settings", tags=["tax"])

CAN_READ = Depends(require_permission(permissions.TAX_READ))
CAN_MANAGE = Depends(require_permission(permissions.TAX_MANAGE))
CAN_MANAGE_GATEWAY = Depends(require_permission(permissions.GATEWAY_MANAGE))
CAN_READ_INVOICES = Depends(require_permission(permissions.INVOICE_READ))
RzpClient = Annotated[RazorpayClient, Depends(get_razorpay_client)]


@router.get("", response_model=BillingSettingsResponse, dependencies=[CAN_READ])
async def get_billing_settings(session: DatabaseSession, org_id: OrgId, response: Response) -> BillingSettingsResponse:
    """The organization's billing settings; every one at its default until changed (version 0)."""
    settings = await TaxConfigService.get_settings(session, org_id)
    response.headers["ETag"] = f'"{settings.version}"'
    return settings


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


@router.get("/online-payments", response_model=OnlinePaymentsStatus, dependencies=[CAN_READ_INVOICES])
async def get_online_payments_status(session: DatabaseSession, org_id: OrgId) -> OnlinePaymentsStatus:
    """Whether a pay link can be made, for staff who see invoices but not the Razorpay settings."""
    return OnlinePaymentsStatus(enabled=await customer_portal.gateway_ready(session, org_id))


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


@router.get("/razorpay/events", response_model=WebhookEventListResponse, dependencies=[CAN_MANAGE_GATEWAY])
async def list_razorpay_events(
    session: DatabaseSession,
    org_id: OrgId,
    status: Optional[str] = Query(None, description="Filter: pending, processed, ignored, failed"),
    limit: int = Query(50, ge=1, le=100),
) -> WebhookEventListResponse:
    """List this company's Razorpay webhook events newest first, with the count of failed events."""
    return await webhook_worker.list_events(session, org_id, status=status, limit=limit)


@router.post("/razorpay/events/{event_id}/retry", response_model=WebhookEventResponse, dependencies=[CAN_MANAGE_GATEWAY])
async def retry_razorpay_event(
    event_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> WebhookEventResponse:
    """Move a failed Razorpay webhook event back to pending for the worker to process again."""
    result = await webhook_worker.retry_event(session, org_id, event_id)
    await session.commit()
    return result
