"""Knowledge base (C1) routes: categories, articles, revisions, feedback, and ticket links."""

from datetime import date
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, Query, Response, status

from dependencies import CurrentActor, DatabaseSession, OrgId, require_any_permission, require_permission
from permissions import KNOWLEDGE_MANAGE, KNOWLEDGE_READ, KNOWLEDGE_WRITE, SUPPORT_READ, SUPPORT_WRITE
from schemas.common import PageResponse
from schemas.knowledge import (
    KbArticleCreate,
    KbArticleFeedbackInput,
    KbArticleResponse,
    KbArticleRevisionResponse,
    KbArticleSummaryResponse,
    KbArticleUpdate,
    KbAudience,
    KbCategoryCreate,
    KbCategoryResponse,
    KbCategoryUpdate,
    KbStatus,
    KbSuggestionResponse,
)
from schemas.support import SupportTicketResponse
from services import knowledge_service

router = APIRouter(tags=["knowledge-base"])

CAN_KB_READ = Depends(require_permission(KNOWLEDGE_READ))
CAN_KB_WRITE = Depends(require_permission(KNOWLEDGE_WRITE))
CAN_KB_MANAGE = Depends(require_permission(KNOWLEDGE_MANAGE))
CAN_KB_WRITE_OR_MANAGE = Depends(require_any_permission(KNOWLEDGE_WRITE, KNOWLEDGE_MANAGE))
CAN_SUPPORT_READ = Depends(require_permission(SUPPORT_READ))
CAN_SUPPORT_WRITE = Depends(require_permission(SUPPORT_WRITE))


@router.get("/kb-categories", response_model=list[KbCategoryResponse], dependencies=[CAN_KB_READ])
async def list_kb_categories(
    session: DatabaseSession,
    org_id: OrgId,
    include_archived: bool = Query(False),
) -> list[KbCategoryResponse]:
    """List knowledge base categories for the organization."""
    return await knowledge_service.list_categories(session, org_id, include_archived=include_archived)


@router.post(
    "/kb-categories",
    response_model=KbCategoryResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_KB_MANAGE],
)
async def create_kb_category(
    payload: KbCategoryCreate,
    session: DatabaseSession,
    org_id: OrgId,
) -> KbCategoryResponse:
    """Create a knowledge base category."""
    category = await knowledge_service.create_category(session, org_id, payload)
    await session.commit()
    return category


@router.patch("/kb-categories/{category_id}", response_model=KbCategoryResponse, dependencies=[CAN_KB_MANAGE])
async def update_kb_category(
    category_id: uuid.UUID,
    payload: KbCategoryUpdate,
    session: DatabaseSession,
    org_id: OrgId,
) -> KbCategoryResponse:
    """Rename, reorder, or archive a knowledge base category."""
    category = await knowledge_service.update_category(session, org_id, category_id, payload)
    await session.commit()
    return category


@router.get("/kb-articles", response_model=PageResponse[KbArticleSummaryResponse], dependencies=[CAN_KB_READ])
async def list_kb_articles(
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
    q: Optional[str] = Query(None),
    category_id: Optional[uuid.UUID] = Query(None),
    audience: Optional[KbAudience] = Query(None),
    status_: Optional[KbStatus] = Query(None, alias="status"),
    tag: Optional[str] = Query(None),
    ticket_category: Optional[str] = Query(None),
    review_due_before: Optional[date] = Query(None),
    mine: bool = Query(False),
    limit: int = Query(25, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    page: Optional[int] = Query(None, ge=1),
) -> PageResponse[KbArticleSummaryResponse]:
    """Search and list knowledge base articles (excluding body text)."""
    return await knowledge_service.list_articles(
        session,
        org_id,
        actor,
        q=q,
        category_id=category_id,
        audience=audience,
        status=status_,
        tag=tag,
        ticket_category=ticket_category,
        review_due_before=review_due_before,
        mine=mine,
        limit=limit,
        cursor=cursor,
        page=page,
    )


@router.post(
    "/kb-articles",
    response_model=KbArticleResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CAN_KB_WRITE],
)
async def create_kb_article(
    payload: KbArticleCreate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> KbArticleResponse:
    """Create a draft knowledge base article (optionally prefilled from a support ticket)."""
    article = await knowledge_service.create_article(session, org_id, actor, payload)
    await session.commit()
    return article


@router.get("/kb-articles/{article_id}", response_model=KbArticleResponse, dependencies=[CAN_KB_READ])
async def get_kb_article(
    article_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> KbArticleResponse:
    """Get full article content, linked ticket count, and caller feedback."""
    return await knowledge_service.get_article_response(session, org_id, actor, article_id)


@router.patch("/kb-articles/{article_id}", response_model=KbArticleResponse, dependencies=[CAN_KB_WRITE_OR_MANAGE])
async def update_kb_article(
    article_id: uuid.UUID,
    payload: KbArticleUpdate,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> KbArticleResponse:
    """Edit a draft or published knowledge base article with optimistic version checking."""
    article = await knowledge_service.update_article(session, org_id, actor, article_id, payload)
    await session.commit()
    return article


@router.post("/kb-articles/{article_id}/publication", response_model=KbArticleResponse, dependencies=[CAN_KB_MANAGE])
async def publish_kb_article(
    article_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> KbArticleResponse:
    """Publish a draft knowledge base article."""
    article = await knowledge_service.publish_article(session, org_id, actor, article_id)
    await session.commit()
    return article


@router.post("/kb-articles/{article_id}/archival", response_model=KbArticleResponse, dependencies=[CAN_KB_MANAGE])
async def archive_kb_article(
    article_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> KbArticleResponse:
    """Archive a knowledge base article (stays linked to tickets, excluded from suggestions)."""
    article = await knowledge_service.archive_article(session, org_id, actor, article_id)
    await session.commit()
    return article


@router.get(
    "/kb-articles/{article_id}/revisions",
    response_model=list[KbArticleRevisionResponse],
    dependencies=[CAN_KB_WRITE_OR_MANAGE],
)
async def list_kb_article_revisions(
    article_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> list[KbArticleRevisionResponse]:
    """List saved revisions of a knowledge base article, newest first."""
    return await knowledge_service.list_revisions(session, org_id, actor, article_id)


@router.post("/kb-articles/{article_id}/feedback", response_model=KbArticleResponse, dependencies=[CAN_KB_READ])
async def submit_kb_article_feedback(
    article_id: uuid.UUID,
    payload: KbArticleFeedbackInput,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> KbArticleResponse:
    """Record or update whether a published article was helpful."""
    article = await knowledge_service.record_feedback(session, org_id, actor, article_id, payload)
    await session.commit()
    return article


@router.get(
    "/support-tickets/{ticket_id}/kb-suggestions",
    response_model=list[KbSuggestionResponse],
    dependencies=[CAN_SUPPORT_READ, CAN_KB_READ],
)
async def suggest_kb_articles_for_ticket(
    ticket_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> list[KbSuggestionResponse]:
    """Suggest up to 5 published articles matching the ticket's category or subject words."""
    return await knowledge_service.suggest_for_ticket(session, org_id, ticket_id)


@router.put(
    "/support-tickets/{ticket_id}/kb-links/{article_id}",
    response_model=SupportTicketResponse,
    dependencies=[CAN_SUPPORT_WRITE, CAN_KB_READ],
)
async def link_kb_article_to_ticket(
    ticket_id: uuid.UUID,
    article_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
    actor: CurrentActor,
) -> SupportTicketResponse:
    """Link a published knowledge base article to a support ticket idempotently."""
    ticket = await knowledge_service.link_article_to_ticket(session, org_id, actor, ticket_id, article_id)
    await session.commit()
    return ticket


@router.delete(
    "/support-tickets/{ticket_id}/kb-links/{article_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[CAN_SUPPORT_WRITE],
)
async def unlink_kb_article_from_ticket(
    ticket_id: uuid.UUID,
    article_id: uuid.UUID,
    session: DatabaseSession,
    org_id: OrgId,
) -> Response:
    """Remove a knowledge base article link from a support ticket."""
    await knowledge_service.unlink_article_from_ticket(session, org_id, ticket_id, article_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
