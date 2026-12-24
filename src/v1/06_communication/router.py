from fastapi import APIRouter

from routes.announcements import router as announcements_router
from routes.catalog import router as catalog_router
from routes.inbox import router as inbox_router
from routes.internal import router as internal_router
from routes.mail import router as mail_router
from routes.notification_channels import router as notification_channels_router
from routes.notification_defaults import router as notification_defaults_router
from routes.notification_deliveries import router as notification_deliveries_router
from routes.notification_mine import router as notification_mine_router
from routes.notification_settings import router as notification_settings_router
from routes.notification_templates import router as notification_templates_router
from routes.preferences import router as preferences_router
from routes.rules import router as rules_router
from routes.webhooks import router as webhooks_router

core_router = APIRouter()
core_router.include_router(announcements_router)
core_router.include_router(catalog_router)
core_router.include_router(inbox_router)
core_router.include_router(mail_router)
core_router.include_router(notification_mine_router)
core_router.include_router(notification_settings_router)
core_router.include_router(notification_channels_router)
core_router.include_router(notification_defaults_router)
core_router.include_router(notification_templates_router)
core_router.include_router(notification_deliveries_router)
core_router.include_router(preferences_router)
core_router.include_router(rules_router)
core_router.include_router(webhooks_router)

# Mount both /v1 and /api/communication/v1 for complete compatibility
router = APIRouter()
router.include_router(core_router, prefix="/v1")
router.include_router(core_router, prefix="/api/communication/v1")
# Other services call these on the service directly (http://communication:8000/internal/...).
router.include_router(internal_router)
