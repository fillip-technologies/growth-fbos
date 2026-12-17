"""Knowledge base (C1) service: categories, articles, revisions, feedback, and ticket integration."""

from datetime import date, datetime, timezone
import re
from typing import Optional
import uuid

from sqlalchemy import String, and_, cast, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    InvalidStateTransitionError,
    KbArticleNotFoundError,
    KbCategoryExistsError,
    KbCategoryNotFoundError,
    KbVersionConflictError,
    PermissionDeniedError,
    SupportTicketNotFoundError,
    ValidationFailedError,
)
from models.knowledge import (
    KbArticle,
    KbArticleFeedback,
    KbArticleRevision,
    KbCategory,
    KbTicketLink,
)
from models.support import SupportTicket, SupportTicketComment
import permissions
from schemas.common import PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.knowledge import (
    KbArticleCreate,
    KbArticleFeedbackInput,
    KbArticleFeedbackResponse,
    KbArticleResponse,
    KbArticleRevisionResponse,
    KbArticleSummaryResponse,
    KbArticleUpdate,
    KbCategoryCreate,
    KbCategoryResponse,
    KbCategoryUpdate,
    KbSuggestionResponse,
)
from schemas.support import SupportTicketKbArticleRef, SupportTicketResponse
from services.codes import next_number
from services.identity_client import Actor
from services.pagination import paginate


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _refuse_nulls(changes: dict, fields: tuple[str, ...]) -> None:
    """These columns always hold a value: an explicit null is a mistake, not "clear it"."""
    for field in fields:
        if field in changes and changes[field] is None:
            raise ValidationFailedError(field, f"{field} cannot be empty")


def _is_manager(actor: Actor) -> bool:
    return actor.has(permissions.KNOWLEDGE_MANAGE)


def _is_writer(actor: Actor) -> bool:
    return actor.has(permissions.KNOWLEDGE_WRITE) or _is_manager(actor)


def _is_author_or_owner(actor: Actor, article: KbArticle) -> bool:
    return article.created_by == actor.user_id or article.owner_user_id == actor.user_id


def _is_visible(actor: Actor, article: KbArticle) -> bool:
    if _is_manager(actor):
        return True
    if article.status == "published":
        return True
    if article.status == "draft" and _is_writer(actor):
        return _is_author_or_owner(actor, article)
    return False


async def _get_category(session: AsyncSession, org_id: uuid.UUID, category_id: uuid.UUID) -> KbCategory:
    row = (
        await session.execute(
            select(KbCategory).where(KbCategory.id == category_id, KbCategory.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise KbCategoryNotFoundError(str(category_id))
    return row


async def _get_article(session: AsyncSession, org_id: uuid.UUID, article_id: uuid.UUID) -> KbArticle:
    row = (
        await session.execute(
            select(KbArticle).where(KbArticle.id == article_id, KbArticle.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise KbArticleNotFoundError(str(article_id))
    return row


async def _get_visible_article(
    session: AsyncSession, org_id: uuid.UUID, actor: Actor, article_id: uuid.UUID
) -> KbArticle:
    article = await _get_article(session, org_id, article_id)
    if not _is_visible(actor, article):
        raise KbArticleNotFoundError(str(article_id))
    return article


async def _category_names_for(session: AsyncSession, org_id: uuid.UUID, category_ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not category_ids:
        return {}
    rows = (
        await session.execute(
            select(KbCategory.id, KbCategory.name).where(
                KbCategory.organization_id == org_id,
                KbCategory.id.in_(category_ids),
            )
        )
    ).all()
    return {row.id: row.name for row in rows}


def _to_summary(article: KbArticle, category_name: Optional[str]) -> KbArticleSummaryResponse:
    return KbArticleSummaryResponse(
        id=article.id,
        organization_id=article.organization_id,
        number=article.number,
        title=article.title,
        summary=article.summary,
        category_id=article.category_id,
        category_name=category_name,
        audience=article.audience,
        status=article.status,
        tags=list(article.tags or []),
        ticket_categories=list(article.ticket_categories or []),
        sop_code=article.sop_code,
        owner_user_id=article.owner_user_id,
        unit_id=article.unit_id,
        review_by=article.review_by,
        published_at=article.published_at,
        published_by=article.published_by,
        helpful_yes=article.helpful_yes,
        helpful_no=article.helpful_no,
        created_by=article.created_by,
        created_at=article.created_at,
        updated_at=article.updated_at,
        version=article.version,
    )


async def _to_detail(session: AsyncSession, article: KbArticle, actor: Actor) -> KbArticleResponse:
    cat_name: Optional[str] = None
    if article.category_id is not None:
        cat_map = await _category_names_for(session, article.organization_id, {article.category_id})
        cat_name = cat_map.get(article.category_id)

    linked_ticket_count = (
        await session.execute(select(func.count(KbTicketLink.id)).where(KbTicketLink.article_id == article.id))
    ).scalar_one()

    my_fb = (
        await session.execute(
            select(KbArticleFeedback).where(
                KbArticleFeedback.article_id == article.id,
                KbArticleFeedback.user_id == actor.user_id,
            )
        )
    ).scalar_one_or_none()

    summary = _to_summary(article, cat_name)
    return KbArticleResponse(
        **summary.model_dump(),
        body=article.body,
        linked_ticket_count=linked_ticket_count,
        my_feedback=KbArticleFeedbackResponse.model_validate(my_fb) if my_fb is not None else None,
    )


async def list_categories(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    include_archived: bool = False,
) -> list[KbCategoryResponse]:
    query = select(KbCategory).where(KbCategory.organization_id == org_id)
    if not include_archived:
        query = query.where(KbCategory.archived.is_(False))
    rows = (
        await session.execute(query.order_by(KbCategory.sort_order.asc(), KbCategory.name.asc()))
    ).scalars().all()
    return [KbCategoryResponse.model_validate(r) for r in rows]


async def create_category(
    session: AsyncSession,
    org_id: uuid.UUID,
    data: KbCategoryCreate,
) -> KbCategoryResponse:
    name = data.name.strip()
    dup = (
        await session.execute(
            select(KbCategory.id).where(
                KbCategory.organization_id == org_id,
                func.lower(KbCategory.name) == name.lower(),
            )
        )
    ).scalar_one_or_none()
    if dup is not None:
        raise KbCategoryExistsError(name)

    now = _utcnow()
    cat = KbCategory(
        id=uuid.uuid4(),
        organization_id=org_id,
        name=name,
        description=data.description,
        sort_order=data.sort_order,
        archived=False,
        created_at=now,
        updated_at=now,
    )
    session.add(cat)
    await session.flush()
    return KbCategoryResponse.model_validate(cat)


async def update_category(
    session: AsyncSession,
    org_id: uuid.UUID,
    category_id: uuid.UUID,
    data: KbCategoryUpdate,
) -> KbCategoryResponse:
    cat = await _get_category(session, org_id, category_id)
    changes = data.model_dump(exclude_unset=True)
    if "name" in changes and changes["name"] is not None:
        dup = (
            await session.execute(
                select(KbCategory.id).where(
                    KbCategory.organization_id == org_id,
                    KbCategory.id != cat.id,
                    func.lower(KbCategory.name) == changes["name"].lower(),
                )
            )
        ).scalar_one_or_none()
        if dup is not None:
            raise KbCategoryExistsError(changes["name"])
    _refuse_nulls(changes, ("name", "sort_order", "archived"))
    for field in ("name", "description", "sort_order", "archived"):
        if field in changes:
            setattr(cat, field, changes[field])
    cat.updated_at = _utcnow()
    await session.flush()
    return KbCategoryResponse.model_validate(cat)


def _matches_text_filters(
    article: KbArticle,
    *,
    q_lower: Optional[str],
    tag_lower: Optional[str],
    ticket_category_lower: Optional[str],
) -> bool:
    if tag_lower:
        if not any(str(t).strip().lower() == tag_lower for t in (article.tags or [])):
            return False
    if ticket_category_lower:
        if not any(str(c).strip().lower() == ticket_category_lower for c in (article.ticket_categories or [])):
            return False
    if q_lower:
        haystack = " ".join(
            [
                article.number or "",
                article.title or "",
                article.summary or "",
                article.body or "",
                " ".join(str(t) for t in (article.tags or [])),
            ]
        ).lower()
        if q_lower not in haystack:
            return False
    return True


async def list_articles(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    *,
    q: Optional[str] = None,
    category_id: Optional[uuid.UUID] = None,
    audience: Optional[str] = None,
    status: Optional[str] = None,
    tag: Optional[str] = None,
    ticket_category: Optional[str] = None,
    review_due_before: Optional[date] = None,
    mine: bool = False,
    limit: int = 25,
    cursor: Optional[str] = None,
    page: Optional[int] = None,
) -> PageResponse[KbArticleSummaryResponse]:
    query = select(KbArticle).where(KbArticle.organization_id == org_id)

    if not _is_manager(actor):
        if _is_writer(actor):
            query = query.where(
                or_(
                    KbArticle.status == "published",
                    and_(
                        KbArticle.status == "draft",
                        or_(KbArticle.created_by == actor.user_id, KbArticle.owner_user_id == actor.user_id),
                    ),
                )
            )
        else:
            query = query.where(KbArticle.status == "published")

    if category_id is not None:
        query = query.where(KbArticle.category_id == category_id)
    if audience is not None:
        query = query.where(KbArticle.audience == audience)
    if status is not None:
        query = query.where(KbArticle.status == status)
    if mine:
        query = query.where(or_(KbArticle.created_by == actor.user_id, KbArticle.owner_user_id == actor.user_id))
    if review_due_before is not None:
        query = query.where(KbArticle.review_by.is_not(None), KbArticle.review_by <= review_due_before)
        if status is None:
            query = query.where(KbArticle.status != "archived")

    q_lower = q.strip().lower() if q and q.strip() else None
    tag_lower = tag.strip().lower() if tag and tag.strip() else None
    tc_lower = ticket_category.strip().lower() if ticket_category and ticket_category.strip() else None

    # Narrow in the database first, so a search never reads every article (bodies are up to
    # 100 000 characters); the exact matches below then run on the few rows left.
    if q_lower:
        pat = f"%{q_lower}%"
        query = query.where(
            or_(
                KbArticle.number.ilike(pat),
                KbArticle.title.ilike(pat),
                KbArticle.summary.ilike(pat),
                KbArticle.body.ilike(pat),
                cast(KbArticle.tags, String).ilike(pat),
            )
        )
    if tag_lower:
        query = query.where(cast(KbArticle.tags, String).ilike(f"%{tag_lower}%"))
    if tc_lower:
        query = query.where(cast(KbArticle.ticket_categories, String).ilike(f"%{tc_lower}%"))

    if not (q_lower or tag_lower or tc_lower):
        rows, page_meta = await paginate(
            session,
            query,
            KbArticle,
            limit,
            cursor,
            order_by=KbArticle.updated_at,
            descending=True,
            page=page,
        )
    else:
        candidates = list(
            (await session.execute(query.order_by(KbArticle.updated_at.desc(), KbArticle.id.desc())))
            .scalars()
            .all()
        )
        filtered = [
            row
            for row in candidates
            if _matches_text_filters(row, q_lower=q_lower, tag_lower=tag_lower, ticket_category_lower=tc_lower)
        ]
        total = len(filtered) if page is not None else None
        if page is not None:
            start = (page - 1) * limit
            rows = filtered[start : start + limit]
            has_more = total > start + limit
            next_cursor = None
        else:
            offset = 0
            if cursor:
                raw_offset = decode_cursor(cursor).get("offset")
                if not isinstance(raw_offset, int) or raw_offset < 0:
                    raise ValidationFailedError("cursor", "Unknown cursor: start again from the first page")
                offset = raw_offset
            rows = filtered[offset : offset + limit]
            has_more = len(filtered) > offset + limit
            next_cursor = encode_cursor({"offset": offset + limit}) if has_more else None
        page_meta = PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit, total=total, page=page)

    cat_map = await _category_names_for(session, org_id, {r.category_id for r in rows if r.category_id is not None})
    items = [_to_summary(row, cat_map.get(row.category_id) if row.category_id else None) for row in rows]
    return PageResponse(data=items, page=page_meta)


async def get_article_response(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    article_id: uuid.UUID,
) -> KbArticleResponse:
    article = await _get_visible_article(session, org_id, actor, article_id)
    return await _to_detail(session, article, actor)


async def _prefill_from_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    ticket_id: uuid.UUID,
) -> tuple[SupportTicket, str, str]:
    ticket = (
        await session.execute(
            select(SupportTicket).where(SupportTicket.id == ticket_id, SupportTicket.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if ticket is None:
        raise SupportTicketNotFoundError(str(ticket_id))

    latest_public_comment = (
        await session.execute(
            select(SupportTicketComment)
            .where(SupportTicketComment.ticket_id == ticket.id, SupportTicketComment.is_internal.is_(False))
            .order_by(SupportTicketComment.created_at.desc(), SupportTicketComment.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    parts = [part.strip() for part in (ticket.description, latest_public_comment.body if latest_public_comment else None) if part and part.strip()]
    body = "\n\n".join(parts)
    return ticket, ticket.subject, body


async def create_article(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    data: KbArticleCreate,
) -> KbArticleResponse:
    if data.category_id is not None:
        await _get_category(session, org_id, data.category_id)

    ticket: Optional[SupportTicket] = None
    prefill_title: Optional[str] = None
    prefill_body = ""
    if data.from_ticket_id is not None:
        if not actor.has(permissions.SUPPORT_READ):
            raise PermissionDeniedError(permissions.SUPPORT_READ)
        ticket, prefill_title, prefill_body = await _prefill_from_ticket(session, org_id, data.from_ticket_id)

    resolved_title = (data.title or "").strip() or (prefill_title or "")
    if not resolved_title:
        raise ValidationFailedError("title", "Title is required.")

    resolved_body = data.body if data.body is not None else prefill_body
    resolved_ticket_categories = list(data.ticket_categories)
    if ticket is not None and not resolved_ticket_categories and ticket.category:
        resolved_ticket_categories = [ticket.category]

    seq = await next_number(session, org_id, "KB")
    now = _utcnow()
    article = KbArticle(
        id=uuid.uuid4(),
        organization_id=org_id,
        number=f"KB-{seq:04d}",
        title=resolved_title,
        summary=data.summary,
        body=resolved_body,
        category_id=data.category_id,
        audience=data.audience,
        status="draft",
        tags=list(data.tags),
        ticket_categories=resolved_ticket_categories,
        sop_code=data.sop_code,
        owner_user_id=data.owner_user_id or actor.user_id,
        unit_id=data.unit_id,
        review_by=data.review_by,
        helpful_yes=0,
        helpful_no=0,
        created_by=actor.user_id,
        created_at=now,
        updated_at=now,
        version=1,
    )
    session.add(article)
    await session.flush()

    if ticket is not None:
        session.add(
            KbTicketLink(
                id=uuid.uuid4(),
                ticket_id=ticket.id,
                article_id=article.id,
                kind="created_from",
                linked_by=actor.user_id,
                created_at=now,
            )
        )
        await session.flush()

    return await _to_detail(session, article, actor)


async def update_article(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    article_id: uuid.UUID,
    data: KbArticleUpdate,
) -> KbArticleResponse:
    article = await _get_visible_article(session, org_id, actor, article_id)

    if article.status == "draft":
        if not (_is_manager(actor) or _is_author_or_owner(actor, article)):
            raise PermissionDeniedError(permissions.KNOWLEDGE_MANAGE)
    elif article.status == "published":
        if not (_is_manager(actor) or (actor.has(permissions.KNOWLEDGE_WRITE) and article.owner_user_id == actor.user_id)):
            raise PermissionDeniedError(permissions.KNOWLEDGE_MANAGE)
    elif not _is_manager(actor):
        raise PermissionDeniedError(permissions.KNOWLEDGE_MANAGE)

    if data.version != article.version:
        raise KbVersionConflictError(article.version)

    changes = data.model_dump(exclude_unset=True)
    changes.pop("version", None)
    _refuse_nulls(changes, ("title", "audience", "owner_user_id"))
    for field in ("tags", "ticket_categories"):
        if field in changes and changes[field] is None:
            changes[field] = []
    if "category_id" in changes and changes["category_id"] is not None:
        await _get_category(session, org_id, changes["category_id"])

    now = _utcnow()
    if article.status == "published":
        latest_rev = (
            await session.execute(
                select(func.max(KbArticleRevision.revision_no)).where(KbArticleRevision.article_id == article.id)
            )
        ).scalar_one()
        next_rev = (latest_rev or 0) + 1
        session.add(
            KbArticleRevision(
                id=uuid.uuid4(),
                article_id=article.id,
                revision_no=next_rev,
                title=article.title,
                summary=article.summary,
                body=article.body,
                edited_by=actor.user_id,
                created_at=now,
            )
        )

    for field in (
        "title",
        "summary",
        "body",
        "category_id",
        "audience",
        "tags",
        "ticket_categories",
        "sop_code",
        "owner_user_id",
        "unit_id",
        "review_by",
    ):
        if field in changes:
            val = changes[field]
            if field == "body" and val is None:
                val = ""
            setattr(article, field, val)

    article.version += 1
    article.updated_at = now
    await session.flush()
    return await _to_detail(session, article, actor)


async def publish_article(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    article_id: uuid.UUID,
) -> KbArticleResponse:
    article = await _get_article(session, org_id, article_id)
    if article.status != "draft":
        raise InvalidStateTransitionError(article.status, "published", "Only draft articles can be published.")
    now = _utcnow()
    article.status = "published"
    article.published_at = now
    article.published_by = actor.user_id
    article.version += 1
    article.updated_at = now
    await session.flush()
    return await _to_detail(session, article, actor)


async def archive_article(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    article_id: uuid.UUID,
) -> KbArticleResponse:
    article = await _get_article(session, org_id, article_id)
    if article.status == "archived":
        raise InvalidStateTransitionError(article.status, "archived", "Article is already archived.")
    now = _utcnow()
    article.status = "archived"
    article.version += 1
    article.updated_at = now
    await session.flush()
    return await _to_detail(session, article, actor)


async def list_revisions(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    article_id: uuid.UUID,
) -> list[KbArticleRevisionResponse]:
    article = await _get_visible_article(session, org_id, actor, article_id)
    rows = (
        await session.execute(
            select(KbArticleRevision)
            .where(KbArticleRevision.article_id == article.id)
            .order_by(KbArticleRevision.revision_no.desc())
        )
    ).scalars().all()
    return [KbArticleRevisionResponse.model_validate(r) for r in rows]


async def record_feedback(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    article_id: uuid.UUID,
    data: KbArticleFeedbackInput,
) -> KbArticleResponse:
    article = await _get_visible_article(session, org_id, actor, article_id)
    if article.status != "published":
        raise InvalidStateTransitionError(article.status, "feedback", "Only published articles accept feedback.")

    existing = (
        await session.execute(
            select(KbArticleFeedback).where(
                KbArticleFeedback.article_id == article.id,
                KbArticleFeedback.user_id == actor.user_id,
            )
        )
    ).scalar_one_or_none()

    if existing is None:
        session.add(
            KbArticleFeedback(
                id=uuid.uuid4(),
                article_id=article.id,
                user_id=actor.user_id,
                helpful=data.helpful,
                comment=data.comment,
                created_at=_utcnow(),
            )
        )
        if data.helpful:
            article.helpful_yes += 1
        else:
            article.helpful_no += 1
    else:
        if existing.helpful != data.helpful:
            if existing.helpful:
                article.helpful_yes = max(0, article.helpful_yes - 1)
                article.helpful_no += 1
            else:
                article.helpful_no = max(0, article.helpful_no - 1)
                article.helpful_yes += 1
            existing.helpful = data.helpful
        existing.comment = data.comment

    await session.flush()
    return await _to_detail(session, article, actor)


async def suggest_for_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    ticket_id: uuid.UUID,
) -> list[KbSuggestionResponse]:
    ticket = (
        await session.execute(
            select(SupportTicket).where(SupportTicket.id == ticket_id, SupportTicket.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if ticket is None:
        raise SupportTicketNotFoundError(str(ticket_id))

    published = list(
        (
            await session.execute(
                select(KbArticle).where(
                    KbArticle.organization_id == org_id,
                    KbArticle.status == "published",
                )
            )
        ).scalars().all()
    )
    if not published:
        return []

    raw_words = re.findall(r"[A-Za-z0-9]{4,}", (ticket.subject or "").lower())
    subject_words = list(dict.fromkeys(raw_words))[:8]
    ticket_cat = (ticket.category or "").strip().lower()

    ranked: list[tuple[tuple, KbArticle, str, list[str]]] = []
    for article in published:
        cat_match = bool(
            ticket_cat
            and any(str(c).strip().lower() == ticket_cat for c in (article.ticket_categories or []))
        )
        haystack = " ".join(
            [
                article.title or "",
                article.summary or "",
                " ".join(str(t) for t in (article.tags or [])),
            ]
        ).lower()
        matched_words = [word for word in subject_words if word in haystack]
        if not cat_match and not matched_words:
            continue

        score = (
            1 if cat_match else 0,
            len(matched_words),
            article.helpful_yes - article.helpful_no,
            article.helpful_yes,
            article.updated_at.timestamp() if article.updated_at else 0.0,
        )
        reason = "category" if cat_match else ", ".join(matched_words)
        ranked.append((score, article, reason, matched_words))

    ranked.sort(key=lambda item: item[0], reverse=True)
    top = ranked[:5]
    cat_map = await _category_names_for(
        session, org_id, {item[1].category_id for item in top if item[1].category_id is not None}
    )

    return [
        KbSuggestionResponse(
            id=article.id,
            number=article.number,
            title=article.title,
            summary=article.summary,
            audience=article.audience,
            category_id=article.category_id,
            category_name=cat_map.get(article.category_id) if article.category_id else None,
            helpful_yes=article.helpful_yes,
            helpful_no=article.helpful_no,
            reason=reason,
            matched_words=matched_words,
        )
        for _score, article, reason, matched_words in top
    ]


async def kb_articles_for_ticket(
    session: AsyncSession,
    ticket_id: uuid.UUID,
) -> list[SupportTicketKbArticleRef]:
    rows = (
        await session.execute(
            select(
                KbArticle.id,
                KbArticle.number,
                KbArticle.title,
                KbArticle.audience,
                KbTicketLink.kind,
            )
            .join(KbTicketLink, KbTicketLink.article_id == KbArticle.id)
            .where(KbTicketLink.ticket_id == ticket_id)
            .order_by(KbTicketLink.created_at.asc())
        )
    ).all()
    return [
        SupportTicketKbArticleRef(
            id=row.id,
            number=row.number,
            title=row.title,
            audience=row.audience,
            kind=row.kind,
        )
        for row in rows
    ]


async def link_article_to_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor: Actor,
    ticket_id: uuid.UUID,
    article_id: uuid.UUID,
) -> SupportTicketResponse:
    from services import support_service

    ticket = (
        await session.execute(
            select(SupportTicket).where(SupportTicket.id == ticket_id, SupportTicket.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if ticket is None:
        raise SupportTicketNotFoundError(str(ticket_id))

    article = await _get_visible_article(session, org_id, actor, article_id)
    if article.status != "published":
        raise InvalidStateTransitionError(article.status, "link", "Only published articles can be linked to tickets.")

    existing = (
        await session.execute(
            select(KbTicketLink).where(KbTicketLink.ticket_id == ticket.id, KbTicketLink.article_id == article.id)
        )
    ).scalar_one_or_none()
    if existing is None:
        session.add(
            KbTicketLink(
                id=uuid.uuid4(),
                ticket_id=ticket.id,
                article_id=article.id,
                kind="used",
                linked_by=actor.user_id,
                created_at=_utcnow(),
            )
        )
        await session.flush()

    return await support_service.get_ticket_response(session, org_id, ticket.id)


async def unlink_article_from_ticket(
    session: AsyncSession,
    org_id: uuid.UUID,
    ticket_id: uuid.UUID,
    article_id: uuid.UUID,
) -> None:
    ticket = (
        await session.execute(
            select(SupportTicket).where(SupportTicket.id == ticket_id, SupportTicket.organization_id == org_id)
        )
    ).scalar_one_or_none()
    if ticket is None:
        raise SupportTicketNotFoundError(str(ticket_id))

    await session.execute(
        delete(KbTicketLink).where(KbTicketLink.ticket_id == ticket.id, KbTicketLink.article_id == article_id)
    )
    await session.flush()
