from datetime import datetime
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Query, Response, status

from dependencies import CurrentCaller, DatabaseSession, verify_internal_caller
from schemas.document import DocumentResponse, DownloadUrlResponse, LinkCopyCreate, LinkCopyResult, ServiceStoredFileCreate, StoredFileCreate, SubjectDocumentsResponse
from services.document_service import document_service
from services import subject_cleanup
from services.subject_documents import subject_documents
from services.upload_service import upload_service

router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Depends(verify_internal_caller)])


@router.post(
    "/link-copies",
    response_model=LinkCopyResult,
    status_code=status.HTTP_201_CREATED,
    summary="Link a record's documents to another record (internal)",
    description=(
        "For the service that owns both records, e.g. revenue carrying a quotation's attachments over to "
        "its new revision. Runs as the forwarded user, within their organization."
    ),
)
async def copy_links(data: LinkCopyCreate, session: DatabaseSession, caller: CurrentCaller) -> LinkCopyResult:
    return await document_service.copy_links(
        session=session,
        organization_id=caller.organization_id,
        user_id=caller.user_id,
        source=data.source,
        target=data.target,
        target_label=data.target_label,
        exclude_document_ids=data.exclude_document_ids,
    )


@router.post(
    "/documents",
    response_model=DocumentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Store a generated file on a record (internal)",
    description=(
        "For a service that generates a file for one of its records, e.g. revenue storing a proposal's "
        "PDF when it is sent. Runs as the forwarded user: the record's service must let them attach to it. "
        "With `document_id`, the file is a new version of that document."
    ),
)
async def store_file(data: StoredFileCreate, session: DatabaseSession, caller: CurrentCaller) -> DocumentResponse:
    return await upload_service.store_file(session=session, caller=caller, data=data)


@router.post(
    "/service-documents",
    response_model=DocumentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Store a service-generated file without a user login token (internal)",
    description=(
        "For background workers storing generated files (such as scheduled or queued reports) "
        "on behalf of an explicit organization and owner_user_id using X-FBOS-Internal-Token only."
    ),
)
async def store_service_file(data: ServiceStoredFileCreate, session: DatabaseSession) -> DocumentResponse:
    return await upload_service.store_service_file(session=session, data=data)


@router.get(
    "/service-documents/{document_id}/download",
    response_model=DownloadUrlResponse,
    summary="A download link for a record's file, for the service that owns the record (internal)",
    description=(
        "For a service that has already decided the user may see one file of its own record, e.g. "
        "People giving an employee their own photo. Internal token only; the document must be linked "
        "to `subject_type` / `subject_id` in `organization_id`, else 404. The current version's link "
        "is valid for 60 seconds and the download is logged under `user_id`."
    ),
)
async def get_service_download_url(
    document_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(..., description="The organization the record belongs to"),
    subject_type: str = Query(..., description="The record the file is linked to, e.g. people.employee"),
    subject_id: uuid.UUID = Query(..., description="That record's id"),
    user_id: uuid.UUID = Query(..., description="The person the link is for (written to the access log)"),
) -> DownloadUrlResponse:
    return await document_service.get_service_download_url(
        session=session,
        organization_id=organization_id,
        document_id=document_id,
        subject_type=subject_type,
        subject_id=subject_id,
        actor_user_id=user_id,
    )


@router.get(
    "/subject-documents",
    response_model=SubjectDocumentsResponse,
    summary="The documents attached to a record, with their categories (internal)",
    description=(
        "For a service checking a record's evidence, e.g. delivery checking that a workflow stage's required "
        "document was attached while the task was in that stage. Ids, categories and link times only."
    ),
)
async def list_subject_documents(
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(..., description="The organization the record belongs to"),
    subject_type: str = Query(..., min_length=1, max_length=100),
    subject_id: uuid.UUID = Query(...),
    linked_since: Optional[datetime] = Query(None, description="Only documents attached at or after this moment"),
) -> SubjectDocumentsResponse:
    return await subject_documents(session, organization_id, subject_type, subject_id, linked_since)


@router.get("/subjects/{subject_type}/{subject_id}/impact")
async def get_subject_impact(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
) -> dict:
    return await subject_cleanup.get_subject_impact(session, organization_id, subject_type, subject_id)


@router.delete("/subjects/{subject_type}/{subject_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_subject_links(
    subject_type: str,
    subject_id: uuid.UUID,
    session: DatabaseSession,
    organization_id: uuid.UUID = Query(...),
) -> Response:
    keys = await subject_cleanup.delete_subject(session, organization_id, subject_type, subject_id)
    await session.commit()
    await subject_cleanup.purge_storage_keys(keys)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
