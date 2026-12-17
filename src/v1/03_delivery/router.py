from fastapi import APIRouter

from routes.boards import router as boards_router
from routes.internal import router as internal_router
from routes.knowledge import router as knowledge_router
from routes.project_imports import router as project_imports_router
from routes.qa import router as qa_router
from routes.routing import router as routing_router
from routes.settings import router as settings_router
from routes.software_dev import router as software_dev_router
from routes.stakeholders_lessons import router as stakeholders_lessons_router
from routes.summaries import router as summaries_router
from routes.support_tickets import router as support_tickets_router
from routes.task_types import router as task_types_router
from routes.tasks import router as tasks_router
from routes.work_units import router as work_units_router
from routes.workflows import router as workflows_router

core_router = APIRouter()
core_router.include_router(work_units_router)
core_router.include_router(project_imports_router)
core_router.include_router(workflows_router)
core_router.include_router(task_types_router)
core_router.include_router(tasks_router)
core_router.include_router(boards_router)
core_router.include_router(support_tickets_router)
core_router.include_router(knowledge_router)
core_router.include_router(stakeholders_lessons_router)
core_router.include_router(software_dev_router)
core_router.include_router(qa_router)
core_router.include_router(settings_router)
core_router.include_router(routing_router)
core_router.include_router(summaries_router)
core_router.include_router(internal_router)

# Mount both /v1 and /api/delivery/v1 for complete compatibility
router = APIRouter()
router.include_router(core_router, prefix="/v1")
router.include_router(core_router, prefix="/api/delivery/v1")
