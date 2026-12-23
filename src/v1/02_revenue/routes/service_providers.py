"""Routes for service categories and providers (client_services moved to Money in step 5.6)."""
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Query, Response, status

from dependencies import DatabaseSession, OrgId, require_permission
from schemas.client_service import (
    ServiceCategoryCreate,
    ServiceCategoryResponse,
    ServiceCategoryUpdate,
    ServiceProviderResponse,
)
from schemas.common import PageResponse
from services.service_providers import ServiceProviderService

router = APIRouter(tags=["service-providers"])

CAN_READ = Depends(require_permission("revenue.client_service.read"))
CAN_WRITE = Depends(require_permission("revenue.client_service.write"))


@router.get("/service-categories", response_model=PageResponse[ServiceCategoryResponse], dependencies=[CAN_READ])
async def list_service_categories(session: DatabaseSession, org_id: OrgId) -> PageResponse[ServiceCategoryResponse]:
    """List the organization's service categories (a default set is created on first use)."""
    categories = await ServiceProviderService.list_categories(session=session, org_id=org_id)
    await session.commit()
    return categories


@router.post(
    "/service-categories", response_model=ServiceCategoryResponse, status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_WRITE],
)
async def create_service_category(
    payload: ServiceCategoryCreate, session: DatabaseSession, org_id: OrgId
) -> ServiceCategoryResponse:
    """Add a service category."""
    category = await ServiceProviderService.create_category(session=session, org_id=org_id, payload=payload)
    await session.commit()
    return category


@router.patch("/service-categories/{category_id}", response_model=ServiceCategoryResponse, dependencies=[CAN_WRITE])
async def update_service_category(
    category_id: uuid.UUID, payload: ServiceCategoryUpdate, session: DatabaseSession, org_id: OrgId
) -> ServiceCategoryResponse:
    """Rename or deactivate a service category."""
    category = await ServiceProviderService.update_category(
        session=session, org_id=org_id, category_id=category_id, payload=payload
    )
    await session.commit()
    return category


@router.get("/service-providers", response_model=PageResponse[ServiceProviderResponse], dependencies=[CAN_READ])
async def list_service_providers(
    session: DatabaseSession,
    org_id: OrgId,
    category_id: Optional[uuid.UUID] = Query(None, description="Filter by default category"),
    q: Optional[str] = Query(None, description="Search by name"),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[ServiceProviderResponse]:
    """List service providers, alphabetically."""
    return await ServiceProviderService.list_providers(
        session=session, org_id=org_id, category_id=category_id, q=q, limit=limit, cursor=cursor
    )


@router.get("/service-providers/{provider_id}", response_model=ServiceProviderResponse, dependencies=[CAN_READ])
async def get_service_provider(
    provider_id: uuid.UUID, session: DatabaseSession, org_id: OrgId, response: Response
) -> ServiceProviderResponse:
    """Retrieve a service provider (copy kept from Money)."""
    provider = await ServiceProviderService.get_provider(session=session, org_id=org_id, provider_id=provider_id)
    response.headers["ETag"] = f'"{provider.version}"'
    return provider
