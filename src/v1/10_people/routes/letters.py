"""
HR letters routes: HR management of letters and templates, plus employee self-service under
/workers/me/letters. Thin handlers; access and state rules live in services/letter_access.py and
services/letters.py.
"""

from typing import Annotated, Optional
import uuid

from fastapi import APIRouter, Depends, Query, Response, status

from dependencies import (
    CurrentActor,
    DatabaseSession,
    get_documents_client,
    get_identity_client,
    get_revenue_client,
    require_permission,
)
import permissions
from schemas.common import PageResponse
from schemas.letters import (
    FiledLetterCreate,
    IssueManyRequest,
    IssueManyResponse,
    LetterDetailResponse,
    LetterDraftCreate,
    LetterListItem,
    LetterTemplateResponse,
    LetterTemplateUpdate,
    LetterUpdate,
    MyLetterDetailResponse,
    MyLetterListItem,
    RecordAcknowledgementRequest,
)
from schemas.worker_documents import PhotoLinkResponse
from services import letters as service, people_notices
from services.documents_client import DocumentsClient
from services.identity_client import IdentityClient
from services.revenue_client import RevenueClient

router = APIRouter(tags=["letters"])

CAN_READ = Depends(require_permission(permissions.LETTER_READ))
CAN_MANAGE = Depends(require_permission(permissions.LETTER_MANAGE))
Identity = Annotated[IdentityClient, Depends(get_identity_client)]
Revenue = Annotated[RevenueClient, Depends(get_revenue_client)]
Documents = Annotated[DocumentsClient, Depends(get_documents_client)]

PDF_HEADERS = {"Cache-Control": "no-store"}


# --- HR: letters ------------------------------------------------------------------------------


@router.get("/letters", response_model=PageResponse[LetterListItem], dependencies=[CAN_READ])
async def list_letters(
    session: DatabaseSession,
    actor: CurrentActor,
    type_: Optional[str] = Query(None, alias="type"),
    status_: Optional[str] = Query(None, alias="status"),
    worker_id: Optional[uuid.UUID] = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[LetterListItem]:
    """Newest-first list of letters the caller may read (pay types require compensation read too)."""
    return await service.list_letters(
        session, actor, letter_type=type_, status=status_, worker_id=worker_id, limit=limit, cursor=cursor
    )


@router.post(
    "/letters",
    response_model=LetterDetailResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE],
)
async def create_letter_draft(
    payload: LetterDraftCreate, session: DatabaseSession, actor: CurrentActor
) -> LetterDetailResponse:
    """Draft an increment letter for a past salary raise that has no live letter."""
    letter = await service.create_draft_for_revision(session, actor, payload.revision_id)
    await session.commit()
    return letter


# Static routes must stay above /letters/{letter_id} so FastAPI never parses them as UUIDs.
@router.post("/letters/issue-many", response_model=IssueManyResponse, dependencies=[CAN_MANAGE])
async def issue_many_letters(
    payload: IssueManyRequest,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
    revenue: Revenue,
    documents: Documents,
) -> IssueManyResponse:
    """Issue up to 50 drafts; each runs in its own transaction so one failure never stops the rest."""
    results = []
    for letter_id in dict.fromkeys(payload.letter_ids):
        item, notice = await service.issue_one_for_batch(session, actor, letter_id, identity, revenue, documents)
        if item.ok:
            await session.commit()
            if notice is not None:
                people_notices.letter_issued(*notice)
        results.append(item)
    return IssueManyResponse(results=results)


@router.post(
    "/letters/filed",
    response_model=LetterDetailResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE],
)
async def file_old_letter(
    payload: FiledLetterCreate,
    session: DatabaseSession,
    actor: CurrentActor,
    documents: Documents,
) -> LetterDetailResponse:
    """Keep a scan of an old letter issued outside FBOS (status `filed`, no number)."""
    letter = await service.file_old_letter(session, actor, payload, documents)
    await session.commit()
    return letter


@router.get("/letters/{letter_id}", response_model=LetterDetailResponse, dependencies=[CAN_READ])
async def get_letter(
    letter_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor
) -> LetterDetailResponse:
    return await service.get_letter(session, actor, letter_id)


@router.patch("/letters/{letter_id}", response_model=LetterDetailResponse, dependencies=[CAN_MANAGE])
async def update_letter_draft(
    letter_id: uuid.UUID, payload: LetterUpdate, session: DatabaseSession, actor: CurrentActor
) -> LetterDetailResponse:
    letter = await service.update_draft(session, actor, letter_id, payload)
    await session.commit()
    return letter


@router.get("/letters/{letter_id}/preview", dependencies=[CAN_MANAGE])
async def preview_letter_draft(
    letter_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
    revenue: Revenue,
) -> Response:
    pdf_bytes = await service.preview_draft(session, actor, letter_id, identity, revenue)
    return Response(content=pdf_bytes, media_type="application/pdf", headers=PDF_HEADERS)


@router.post("/letters/{letter_id}/issue", response_model=LetterDetailResponse, dependencies=[CAN_MANAGE])
async def issue_letter(
    letter_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
    revenue: Revenue,
    documents: Documents,
) -> LetterDetailResponse:
    detail, notice = await service.issue_letter(session, actor, letter_id, identity, revenue, documents)
    await session.commit()
    if notice is not None:
        people_notices.letter_issued(*notice)
    return detail


@router.post("/letters/{letter_id}/cancel", response_model=LetterDetailResponse, dependencies=[CAN_MANAGE])
async def cancel_letter(
    letter_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor
) -> LetterDetailResponse:
    letter = await service.cancel_letter(session, actor, letter_id)
    await session.commit()
    return letter


@router.post(
    "/letters/{letter_id}/replace",
    response_model=LetterDetailResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_MANAGE],
)
async def replace_letter(
    letter_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor
) -> LetterDetailResponse:
    letter = await service.replace_letter(session, actor, letter_id)
    await session.commit()
    return letter


@router.post(
    "/letters/{letter_id}/record-acknowledgement",
    response_model=LetterDetailResponse,
    dependencies=[CAN_MANAGE],
)
async def record_letter_acknowledgement(
    letter_id: uuid.UUID,
    payload: RecordAcknowledgementRequest,
    session: DatabaseSession,
    actor: CurrentActor,
    identity: Identity,
    documents: Documents,
) -> LetterDetailResponse:
    letter = await service.record_acknowledgement(session, actor, letter_id, payload, identity, documents)
    await session.commit()
    return letter


@router.get("/letters/{letter_id}/file", response_model=PhotoLinkResponse, dependencies=[CAN_READ])
async def get_letter_file(
    letter_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor, documents: Documents
) -> PhotoLinkResponse:
    link = await service.get_letter_file(session, actor, letter_id, documents)
    return PhotoLinkResponse(url=link.url, expires_at=link.expires_at, file_name=link.file_name)


@router.get(
    "/letters/{letter_id}/acknowledgements/{acknowledgement_id}/file",
    response_model=PhotoLinkResponse,
    dependencies=[CAN_READ],
)
async def get_letter_acknowledgement_file(
    letter_id: uuid.UUID,
    acknowledgement_id: uuid.UUID,
    session: DatabaseSession,
    actor: CurrentActor,
    documents: Documents,
) -> PhotoLinkResponse:
    link = await service.get_acknowledgement_scan(session, actor, letter_id, acknowledgement_id, documents)
    return PhotoLinkResponse(url=link.url, expires_at=link.expires_at, file_name=link.file_name)


# --- HR: templates ----------------------------------------------------------------------------


@router.get("/letter-templates", response_model=list[LetterTemplateResponse], dependencies=[CAN_READ])
async def list_letter_templates(
    session: DatabaseSession, actor: CurrentActor
) -> list[LetterTemplateResponse]:
    return await service.list_templates(session, actor)


@router.put(
    "/letter-templates/{letter_type}",
    response_model=LetterTemplateResponse,
    dependencies=[CAN_MANAGE],
)
async def upsert_letter_template(
    letter_type: str, payload: LetterTemplateUpdate, session: DatabaseSession, actor: CurrentActor
) -> LetterTemplateResponse:
    template = await service.upsert_template(session, actor, letter_type, payload)
    await session.commit()
    return template


@router.delete(
    "/letter-templates/{letter_type}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[CAN_MANAGE],
)
async def delete_letter_template(
    letter_type: str, session: DatabaseSession, actor: CurrentActor
) -> Response:
    await service.delete_template(session, actor, letter_type)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/letter-templates/{letter_type}/preview", dependencies=[CAN_MANAGE])
async def preview_letter_template(
    letter_type: str,
    payload: LetterTemplateUpdate,
    actor: CurrentActor,
    identity: Identity,
    revenue: Revenue,
) -> Response:
    pdf_bytes = await service.preview_template(actor, letter_type, payload, identity, revenue)
    return Response(content=pdf_bytes, media_type="application/pdf", headers=PDF_HEADERS)


# --- Employee self-service (no permission required) -------------------------------------------


@router.get("/workers/me/letters", response_model=PageResponse[MyLetterListItem])
async def list_my_letters(
    session: DatabaseSession,
    actor: CurrentActor,
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
) -> PageResponse[MyLetterListItem]:
    return await service.list_my_letters(session, actor, limit=limit, cursor=cursor)


@router.get("/workers/me/letters/{letter_id}", response_model=MyLetterDetailResponse)
async def get_my_letter(
    letter_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor
) -> MyLetterDetailResponse:
    return await service.get_my_letter(session, actor, letter_id)


@router.post("/workers/me/letters/{letter_id}/acknowledge", response_model=MyLetterDetailResponse)
async def acknowledge_my_letter(
    letter_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor
) -> MyLetterDetailResponse:
    letter = await service.acknowledge_my_letter(session, actor, letter_id)
    await session.commit()
    return letter


@router.get("/workers/me/letters/{letter_id}/file", response_model=PhotoLinkResponse)
async def get_my_letter_file(
    letter_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor, documents: Documents
) -> PhotoLinkResponse:
    link = await service.get_my_letter_file(session, actor, letter_id, documents)
    return PhotoLinkResponse(url=link.url, expires_at=link.expires_at, file_name=link.file_name)
