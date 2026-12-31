from fastapi import APIRouter

from routes.live import router as live_router
from routes.proxy import router as proxy_router
from routes.screens import router as screens_router

core_router = APIRouter()
core_router.include_router(screens_router, tags=["aggregated-screens"])

# Mount both /v1 and /api/bff/v1 for complete compatibility
router = APIRouter()
router.include_router(core_router, prefix="/v1")
router.include_router(core_router, prefix="/api/bff/v1")

# Live updates: before the proxy, whose /api/{service}/... would take the path
router.include_router(live_router)

# Mount reverse proxy router for downstream microservices
router.include_router(proxy_router)
