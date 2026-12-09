from fastapi import APIRouter

from routes.analytics import router as analytics_router
from routes.audit import internal_router as audit_internal_router, router as audit_router
from routes.compliance import router as compliance_router
from routes.forecasting import router as forecasting_router
from routes.internal import router as internal_router
from routes.metric_snapshots import router as metric_snapshots_router
from routes.policies import router as policies_router

core_router = APIRouter()
core_router.include_router(audit_router)
core_router.include_router(audit_internal_router)
core_router.include_router(analytics_router)
core_router.include_router(metric_snapshots_router)
core_router.include_router(policies_router)
core_router.include_router(compliance_router)
core_router.include_router(forecasting_router)
core_router.include_router(internal_router)

# Mount both /v1 and /api/insight/v1 for complete compatibility
router = APIRouter()
router.include_router(core_router, prefix="/v1")
router.include_router(core_router, prefix="/api/insight/v1")
