from fastapi import APIRouter

from routes.appraisals import router as appraisals_router
from routes.attendance import router as attendance_router
from routes.credentials import router as credentials_router
from routes.disciplinary_cases import router as disciplinary_cases_router
from routes.internal import router as internal_router
from routes.job_descriptions import router as job_descriptions_router
from routes.identity_sync import router as identity_sync_router
from routes.leaves import router as leaves_router
from routes.letters import router as letters_router
from routes.payroll import router as payroll_router
from routes.positions import router as positions_router
from routes.posts import router as posts_router
from routes.progression import router as progression_router
from routes.recruitment import router as recruitment_router
from routes.role_changes import router as role_changes_router
from routes.separation import router as separation_router
from routes.summaries import router as summaries_router
from routes.training import router as training_router
from routes.verification import router as verification_router
from routes.worker_documents import router as worker_documents_router
from routes.worker_imports import router as worker_imports_router
from routes.workers import router as workers_router

core_router = APIRouter()
core_router.include_router(positions_router)
core_router.include_router(recruitment_router)
core_router.include_router(job_descriptions_router)
core_router.include_router(disciplinary_cases_router)
core_router.include_router(credentials_router)
core_router.include_router(verification_router)
core_router.include_router(workers_router)
core_router.include_router(worker_imports_router)
core_router.include_router(worker_documents_router)
core_router.include_router(posts_router)
core_router.include_router(role_changes_router)
core_router.include_router(identity_sync_router)
core_router.include_router(internal_router)
core_router.include_router(attendance_router)
core_router.include_router(leaves_router)
core_router.include_router(payroll_router)
core_router.include_router(progression_router)
core_router.include_router(appraisals_router)
core_router.include_router(training_router)
core_router.include_router(letters_router)
core_router.include_router(separation_router)
core_router.include_router(summaries_router)







# Mount both /v1 and /api/people/v1 for complete gateway & direct compatibility
router = APIRouter()
router.include_router(core_router, prefix="/v1")
router.include_router(core_router, prefix="/api/people/v1")
