from fastapi import APIRouter, Depends

from dependencies import DatabaseSession, OrgId, UserId, require_permission
import permissions
from routes.approvals import router as approvals_router
from routes.internal import router as internal_router, subjects_router
import services.approvals as approval_service

core_router = APIRouter()
core_router.include_router(approvals_router)
# Control SLA routes retired per Q4/C8 (Delivery owns SLA alerts); tables kept until D1 counts / D2 drop.
core_router.include_router(internal_router)
core_router.include_router(subjects_router)


@core_router.get("/approval-requests/summary", dependencies=[Depends(require_permission(permissions.APPROVAL_READ))])
@core_router.get("/approvals/requests/summary", dependencies=[Depends(require_permission(permissions.APPROVAL_READ))])
async def get_approvals_summary(
    session: DatabaseSession,
    org_id: OrgId,
    caller_user_id: UserId,
) -> dict:
    return await approval_service.get_approvals_summary(session, org_id, caller_user_id)


# Mount both /v1 and /api/control/v1 for complete compatibility
router = APIRouter()
router.include_router(core_router, prefix="/v1")
router.include_router(core_router, prefix="/api/control/v1")

