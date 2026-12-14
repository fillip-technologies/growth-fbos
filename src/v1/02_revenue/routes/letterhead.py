"""The organization's letterhead: the top and bottom images on its proposal, quotation and proforma PDFs."""

from fastapi import APIRouter, Depends, Response

from dependencies import DatabaseSession, OrgId, UserId, require_permission
import permissions
from schemas.letterhead import LetterheadImageUpload, LetterheadPart, LetterheadResponse
from services.letterhead_service import LetterheadService

router = APIRouter(prefix="/letterhead", tags=["tax"])

# Part of the organization's document setup, next to its tax registrations (who it is on its documents).
CAN_READ = Depends(require_permission(permissions.TAX_READ))
CAN_MANAGE = Depends(require_permission(permissions.TAX_MANAGE))


@router.get("", response_model=LetterheadResponse, dependencies=[CAN_READ])
async def get_letterhead(session: DatabaseSession, org_id: OrgId) -> LetterheadResponse:
    return await LetterheadService.get(session, org_id)


@router.get(
    "/{part}",
    dependencies=[CAN_READ],
    response_class=Response,
    responses={200: {"content": {"image/png": {}, "image/jpeg": {}}, "description": "The image"}},
)
async def get_letterhead_image(part: LetterheadPart, session: DatabaseSession, org_id: OrgId) -> Response:
    content, mime, version = await LetterheadService.image(session, org_id, part)
    return Response(
        content=content,
        media_type=mime,
        headers={"ETag": f'"{version}"', "Cache-Control": "private, no-cache", "X-Content-Type-Options": "nosniff"},
    )


@router.put("/{part}", response_model=LetterheadResponse, dependencies=[CAN_MANAGE])
async def set_letterhead_image(
    part: LetterheadPart, payload: LetterheadImageUpload, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> LetterheadResponse:
    """Set or replace the top (header) or bottom (footer) image. PDFs already sent keep their old letterhead."""
    letterhead = await LetterheadService.set_image(session, org_id, user_id, part, payload.content_base64)
    await session.commit()
    return letterhead


@router.delete("/{part}", response_model=LetterheadResponse, dependencies=[CAN_MANAGE])
async def clear_letterhead_image(
    part: LetterheadPart, session: DatabaseSession, org_id: OrgId, user_id: UserId
) -> LetterheadResponse:
    """Remove the image; new PDFs go back to the plain heading (or footer) for that place."""
    letterhead = await LetterheadService.clear_image(session, org_id, user_id, part)
    await session.commit()
    return letterhead
