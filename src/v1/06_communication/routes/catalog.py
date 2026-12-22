from fastapi import APIRouter

import services.event_catalog as event_catalog
from dependencies import CurrentActor
from schemas.catalog import CatalogResponse

router = APIRouter(tags=["notification-catalog"])


@router.get("/notification-catalog", response_model=CatalogResponse)
async def get_notification_catalog(_actor: CurrentActor) -> CatalogResponse:
    """Every event FBOS can notify about, grouped by module. Open to any signed-in user."""
    return CatalogResponse.model_validate({"modules": event_catalog.grouped_catalog()}, from_attributes=True)
