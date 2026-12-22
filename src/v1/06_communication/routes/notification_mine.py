from fastapi import APIRouter

import services.notification_settings as service
from dependencies import CurrentActor, DatabaseSession, OrgId
from schemas.notification_settings import MyNotificationsResponse

# Personal and read-only: any signed-in user, for their own organization (no manage permission).
router = APIRouter(prefix="/notification-settings", tags=["notification-settings"])


@router.get("/mine", response_model=MyNotificationsResponse)
async def my_notification_categories(
    _actor: CurrentActor, session: DatabaseSession, org_id: OrgId
) -> MyNotificationsResponse:
    """Each kind of notice: the channels it can reach me on, and whether it is locked on."""
    return await service.my_notifications(session, org_id)
