"""
Employee background verification routes.

Employee self-service routes (`/workers/me/verification...`) are registered ahead of HR routes
(`/workers/{worker_id}/verification...`) so FastAPI never captures `me` as a `worker_id`.
"""

from typing import Annotated, Optional
import uuid

from fastapi import APIRouter, Depends, Query

from dependencies import (
    CurrentActor,
    DatabaseSession,
    get_documents_client,
    get_identity_client,
    require_permission,
)
import permissions
from schemas.letters import ScanUpload
from schemas.verification import (
    EmployeeConsentRequest,
    HrVerificationResponse,
    MyVerificationResponse,
    PaperConsentRequest,
    VerificationCheckUpdate,
)
from schemas.worker_documents import PhotoLinkResponse
from services import people_notices, verification as service
from services.documents_client import DocumentsClient
from services.identity_client import IdentityClient

router = APIRouter(tags=["verification"])

CAN_READ = Depends(require_permission(permissions.VERIFICATION_READ))
CAN_MANAGE = Depends(require_permission(permissions.VERIFICATION_MANAGE))

Identity = Annotated[IdentityClient, Depends(get_identity_client)]
Documents = Annotated[DocumentsClient, Depends(get_documents_client)]


# --- Employee side (/workers/me/...) MUST stay ahead of HR side (/workers/{worker_id}/...) ----


@router.get("/workers/me/verification", response_model=MyVerificationResponse)
async def get_my_verification(
    session: DatabaseSession,
    actor: CurrentActor,
) -> MyVerificationResponse:
    """Employee view of their own verification: consent state and stage per check type only."""
    return await service.get_my_verification(session, actor)


@router.post("/workers/me/verification/consent", response_model=MyVerificationResponse)
async def give_my_verification_consent(
    payload: EmployeeConsentRequest,
    session: DatabaseSession,
    actor: CurrentActor,
) -> MyVerificationResponse:
    """Record the employee's in-app consent for the current wording version."""
    result = await service.give_my_consent(session, actor, payload)
    await session.commit()
    return result


@router.delete("/workers/me/verification/consent", response_model=MyVerificationResponse)
async def withdraw_my_verification_consent(
    session: DatabaseSession,
    actor: CurrentActor,
) -> MyVerificationResponse:
    """Withdraw the employee's active verification consent. Existing check results remain with HR."""
    result = await service.withdraw_my_consent(session, actor)
    await session.commit()
    return result


# --- HR side (/workers/{worker_id}/...) -------------------------------------------------------


@router.get(
    "/workers/{worker_id}/verification",
    response_model=HrVerificationResponse,
    dependencies=[CAN_READ],
)
async def get_worker_verification(
    worker_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
) -> HrVerificationResponse:
    """HR view of verification consent, checks, results, and existing ID/education evidence."""
    return await service.get_hr_verification(session, actor, worker_id)


@router.put(
    "/workers/{worker_id}/verification/checks/{check_type}",
    response_model=HrVerificationResponse,
    dependencies=[CAN_MANAGE],
)
async def put_worker_verification_check(
    worker_id: uuid.UUID,
    check_type: str,
    payload: VerificationCheckUpdate,
    session: DatabaseSession,
    actor: CurrentActor,
) -> HrVerificationResponse:
    """Record or update one verification check result (requires active consent)."""
    result = await service.record_check(session, actor, worker_id, check_type, payload)
    await session.commit()
    return result


@router.post(
    "/workers/{worker_id}/verification/checks/{check_type}/proof",
    response_model=HrVerificationResponse,
    dependencies=[CAN_MANAGE],
)
async def upload_worker_verification_check_proof(
    worker_id: uuid.UUID,
    check_type: str,
    payload: ScanUpload,
    session: DatabaseSession,
    actor: CurrentActor,
    documents: Documents,
    education_entry_id: Optional[uuid.UUID] = Query(None),
) -> HrVerificationResponse:
    """Upload or replace the proof file for one check (requires active consent)."""
    result = await service.upload_check_proof(
        session,
        actor,
        documents,
        worker_id,
        check_type,
        payload.file_name,
        payload.content_base64,
        education_entry_id=education_entry_id,
    )
    await session.commit()
    return result


@router.get(
    "/workers/{worker_id}/verification/checks/{check_type}/proof",
    response_model=PhotoLinkResponse,
    dependencies=[CAN_READ],
)
async def get_worker_verification_check_proof(
    worker_id: uuid.UUID,
    check_type: str,
    session: DatabaseSession,
    actor: CurrentActor,
    documents: Documents,
    education_entry_id: Optional[uuid.UUID] = Query(None),
) -> PhotoLinkResponse:
    """Open the proof file for one check via a short-lived signed link (logged)."""
    link = await service.get_check_proof_link(
        session,
        actor,
        documents,
        worker_id,
        check_type,
        education_entry_id=education_entry_id,
    )
    return PhotoLinkResponse(url=link.url, expires_at=link.expires_at, file_name=link.file_name)


@router.post(
    "/workers/{worker_id}/verification/consent",
    response_model=HrVerificationResponse,
    dependencies=[CAN_MANAGE],
)
async def record_worker_paper_consent(
    worker_id: uuid.UUID,
    payload: PaperConsentRequest,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
    documents: Documents,
) -> HrVerificationResponse:
    """Record signed paper consent for an employee, with optional scan."""
    result = await service.record_paper_consent(session, actor, identity, documents, worker_id, payload)
    await session.commit()
    return result


@router.get(
    "/workers/{worker_id}/verification/consent/file",
    response_model=PhotoLinkResponse,
    dependencies=[CAN_READ],
)
async def get_worker_verification_consent_file(
    worker_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    documents: Documents,
    consent_id: Optional[uuid.UUID] = Query(None),
) -> PhotoLinkResponse:
    """Open a paper consent scan via a short-lived signed link (logged)."""
    link = await service.get_consent_scan_link(
        session, actor, documents, worker_id, consent_id=consent_id
    )
    return PhotoLinkResponse(url=link.url, expires_at=link.expires_at, file_name=link.file_name)


@router.post(
    "/workers/{worker_id}/verification/consent-requests",
    dependencies=[CAN_MANAGE],
)
async def request_worker_verification_consent(
    worker_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
) -> dict[str, bool]:
    """Send the employee a neutral in-app notice asking for verification consent."""
    notice_actor, worker = await service.request_consent(session, actor, worker_id)
    await session.commit()
    people_notices.verification_consent_requested(notice_actor, worker)
    return {"sent": True}
