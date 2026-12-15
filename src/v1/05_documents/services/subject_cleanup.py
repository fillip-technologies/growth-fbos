"""Internal subject impact & cleanup for Documents (links, orphaned documents & storage)."""

import uuid

from sqlalchemy import delete, not_, and_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.document import (
    Document,
    DocumentAccessLog,
    DocumentGrant,
    DocumentLink,
    DocumentShare,
    DocumentVersion,
    StorageObject,
    UploadSession,
)
from services.storage_service import storage_service

SUBJECT_ALIASES: dict[str, tuple[str, ...]] = {
    "task": ("delivery.task", "task.task", "task"),
    "work_unit": ("delivery.work_unit", "delivery.project", "work.work_unit", "work_unit", "project"),
    "lead": ("revenue.lead", "commercial.lead", "lead"),
    "client": ("revenue.client", "revenue.customer", "commercial.client", "commercial.customer", "client", "customer"),
}
_ALIAS_TO_GROUP: dict[str, tuple[str, ...]] = {
    alias: group for group in SUBJECT_ALIASES.values() for alias in group
}


def resolve_aliases(subject_type: str) -> tuple[str, ...]:
    return _ALIAS_TO_GROUP.get(subject_type.strip().lower(), (subject_type,))


async def get_subject_impact(
    session: AsyncSession,
    organization_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
) -> dict[str, list[dict]]:
    aliases = resolve_aliases(subject_type)
    matching_doc_ids = list(
        set(
            (
                await session.execute(
                    select(DocumentLink.document_id)
                    .join(Document, Document.id == DocumentLink.document_id)
                    .where(
                        Document.organization_id == organization_id,
                        DocumentLink.subject_type.in_(aliases),
                        DocumentLink.subject_id == subject_id,
                    )
                )
            )
            .scalars()
            .all()
        )
    )
    if not matching_doc_ids:
        return {"deletes": [], "unlinks": []}

    shared_doc_ids = set(
        (
            await session.execute(
                select(DocumentLink.document_id).where(
                    DocumentLink.document_id.in_(matching_doc_ids),
                    not_(and_(DocumentLink.subject_type.in_(aliases), DocumentLink.subject_id == subject_id)),
                )
            )
        )
        .scalars()
        .all()
    )
    orphan_count = len(matching_doc_ids) - len(shared_doc_ids)
    shared_count = len(shared_doc_ids)
    deletes = [{"kind": "documents", "label": "Documents", "count": orphan_count}] if orphan_count > 0 else []
    unlinks = [{"kind": "document_links", "label": "File links", "count": shared_count}] if shared_count > 0 else []
    return {"deletes": deletes, "unlinks": unlinks}


async def delete_subject(
    session: AsyncSession,
    organization_id: uuid.UUID,
    subject_type: str,
    subject_id: uuid.UUID,
) -> list[str]:
    """Delete subject links (and unlinked documents/storage objects). Returns object_keys to purge from ImageKit."""
    aliases = resolve_aliases(subject_type)

    await session.execute(
        update(UploadSession)
        .where(
            UploadSession.organization_id == organization_id,
            UploadSession.link_subject_type.in_(aliases),
            UploadSession.link_subject_id == subject_id,
        )
        .values(link_subject_type=None, link_subject_id=None)
    )

    matching_links = (
        await session.execute(
            select(DocumentLink.id, DocumentLink.document_id)
            .join(Document, Document.id == DocumentLink.document_id)
            .where(
                Document.organization_id == organization_id,
                DocumentLink.subject_type.in_(aliases),
                DocumentLink.subject_id == subject_id,
            )
        )
    ).all()
    if not matching_links:
        return []

    link_ids = [row[0] for row in matching_links]
    candidate_doc_ids = list({row[1] for row in matching_links})
    await session.execute(delete(DocumentLink).where(DocumentLink.id.in_(link_ids)))

    still_linked = set(
        (
            await session.execute(
                select(DocumentLink.document_id).where(DocumentLink.document_id.in_(candidate_doc_ids))
            )
        ).scalars().all()
    )
    orphan_doc_ids = [doc_id for doc_id in candidate_doc_ids if doc_id not in still_linked]
    if not orphan_doc_ids:
        return []

    storage_obj_ids = list(
        set(
            (
                await session.execute(
                    select(DocumentVersion.storage_object_id).where(DocumentVersion.document_id.in_(orphan_doc_ids))
                )
            ).scalars().all()
        )
    )

    await session.execute(delete(DocumentAccessLog).where(DocumentAccessLog.document_id.in_(orphan_doc_ids)))
    await session.execute(delete(DocumentShare).where(DocumentShare.document_id.in_(orphan_doc_ids)))
    await session.execute(delete(DocumentGrant).where(DocumentGrant.document_id.in_(orphan_doc_ids)))
    await session.execute(delete(DocumentVersion).where(DocumentVersion.document_id.in_(orphan_doc_ids)))
    await session.execute(delete(Document).where(Document.id.in_(orphan_doc_ids)))

    keys_to_delete: list[str] = []
    if storage_obj_ids:
        still_used = set(
            (
                await session.execute(
                    select(DocumentVersion.storage_object_id).where(
                        DocumentVersion.storage_object_id.in_(storage_obj_ids)
                    )
                )
            ).scalars().all()
        )
        orphan_storage_ids = [sid for sid in storage_obj_ids if sid not in still_used]
        if orphan_storage_ids:
            keys_to_delete = list(
                (
                    await session.execute(
                        select(StorageObject.object_key).where(StorageObject.id.in_(orphan_storage_ids))
                    )
                ).scalars().all()
            )
            await session.execute(delete(StorageObject).where(StorageObject.id.in_(orphan_storage_ids)))

    return keys_to_delete


async def purge_storage_keys(keys: list[str]) -> None:
    for key in keys:
        await storage_service.delete_object(key)
