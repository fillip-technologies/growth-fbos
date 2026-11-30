"""
Which documents are attached to a record, by category and since when: other services check a
record's evidence with it (delivery: a workflow stage that needs, say, a signed approval
attached while the task is in that stage). Ids, categories and link times only.
"""
from datetime import datetime
from typing import Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.document import Document, DocumentCategory, DocumentLink
from schemas.document import SubjectDocument, SubjectDocumentsResponse

# The most links one answer carries.
SUBJECT_DOCUMENTS_LIMIT = 500


async def subject_documents(
    session: AsyncSession,
    organization_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
    linked_since: Optional[datetime],
) -> SubjectDocumentsResponse:
    """The organization's active documents linked to the record (since `linked_since`), newest link first."""
    query = (
        select(DocumentLink.document_id, DocumentCategory.code, DocumentLink.linked_at)
        .join(Document, Document.id == DocumentLink.document_id)
        .join(DocumentCategory, DocumentCategory.id == Document.category_id)
        .where(
            Document.organization_id == organization_id,
            Document.status == "active",
            DocumentLink.subject_type == subject_type,
            DocumentLink.subject_id == subject_id,
        )
        .order_by(DocumentLink.linked_at.desc())
        .limit(SUBJECT_DOCUMENTS_LIMIT)
    )
    if linked_since is not None:
        query = query.where(DocumentLink.linked_at >= linked_since)
    rows = (await session.execute(query)).all()
    return SubjectDocumentsResponse(
        data=[SubjectDocument(document_id=row[0], category_code=row[1], linked_at=row[2]) for row in rows]
    )
