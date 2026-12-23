"""Service categories and service providers (kept in Revenue; client_services moved to Money in step 5.6)."""
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    DuplicateNameError,
    ServiceCategoryNotFoundError,
    ServiceProviderNotFoundError,
)
from models.client_service import ServiceCategory, ServiceProvider
from schemas.client_service import (
    CategoryRef,
    ProviderUsage,
    ServiceCategoryCreate,
    ServiceCategoryResponse,
    ServiceCategoryUpdate,
    ServiceProviderCreate,
    ServiceProviderResponse,
    ServiceProviderUpdate,
)
from schemas.common import PageMeta, PageResponse, decode_cursor, encode_cursor
from services.versioning import check_version

DEFAULT_CATEGORIES = (
    "Hosting",
    "Domain",
    "Email",
    "Software / SaaS",
    "Insurance",
    "Accounting / Tax",
    "Legal",
    "Banking / Finance",
    "Telecom / Internet",
    "Utilities",
    "Logistics",
    "Maintenance",
    "Equipment / Rental",
    "Other",
)


async def _get_category(session: AsyncSession, org_id: uuid.UUID, category_id: uuid.UUID) -> ServiceCategory:
    category = await session.get(ServiceCategory, category_id)
    if not category or category.organization_id != org_id:
        raise ServiceCategoryNotFoundError(str(category_id))
    return category


async def _get_provider(session: AsyncSession, org_id: uuid.UUID, provider_id: uuid.UUID) -> ServiceProvider:
    provider = await session.get(ServiceProvider, provider_id)
    if not provider or provider.organization_id != org_id:
        raise ServiceProviderNotFoundError(str(provider_id))
    return provider


async def _ensure_unique_name(session: AsyncSession, model, org_id: uuid.UUID, name: str, exclude_id=None) -> None:
    query = select(model.id).where(model.organization_id == org_id, func.lower(model.name) == name.lower())
    if exclude_id:
        query = query.where(model.id != exclude_id)
    if (await session.execute(query)).first():
        raise DuplicateNameError(name)


async def _category_refs(session: AsyncSession, ids: set) -> dict[uuid.UUID, CategoryRef]:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    res = await session.execute(select(ServiceCategory).where(ServiceCategory.id.in_(ids)))
    return {c.id: CategoryRef(id=c.id, name=c.name) for c in res.scalars().all()}


def _format_provider(
    provider: ServiceProvider, categories: dict[uuid.UUID, CategoryRef]
) -> ServiceProviderResponse:
    return ServiceProviderResponse(
        id=provider.id,
        name=provider.name,
        category=categories.get(provider.category_id),
        contact_name=provider.contact_name,
        phone=provider.phone,
        email=provider.email,
        website=provider.website,
        notes=provider.notes,
        version=provider.version,
        usage=ProviderUsage(),
    )


class ServiceProviderService:
    @staticmethod
    async def list_categories(session: AsyncSession, org_id: uuid.UUID) -> PageResponse[ServiceCategoryResponse]:
        query = select(ServiceCategory).where(ServiceCategory.organization_id == org_id)
        categories = list((await session.execute(query.order_by(ServiceCategory.name.asc()))).scalars().all())
        if not categories:
            for name in DEFAULT_CATEGORIES:
                session.add(ServiceCategory(organization_id=org_id, name=name))
            await session.flush()
            categories = list((await session.execute(query.order_by(ServiceCategory.name.asc()))).scalars().all())
        return PageResponse(
            data=[ServiceCategoryResponse.model_validate(c) for c in categories],
            page=PageMeta(next_cursor=None, has_more=False, limit=len(categories)),
        )

    @staticmethod
    async def create_category(
        session: AsyncSession, org_id: uuid.UUID, payload: ServiceCategoryCreate
    ) -> ServiceCategoryResponse:
        name = payload.name.strip()
        await _ensure_unique_name(session, ServiceCategory, org_id, name)
        category = ServiceCategory(organization_id=org_id, name=name)
        session.add(category)
        await session.flush()
        return ServiceCategoryResponse.model_validate(category)

    @staticmethod
    async def update_category(
        session: AsyncSession, org_id: uuid.UUID, category_id: uuid.UUID, payload: ServiceCategoryUpdate
    ) -> ServiceCategoryResponse:
        category = await _get_category(session, org_id, category_id)
        if payload.name is not None:
            name = payload.name.strip()
            await _ensure_unique_name(session, ServiceCategory, org_id, name, exclude_id=category.id)
            category.name = name
        if payload.is_active is not None:
            category.is_active = payload.is_active
        await session.flush()
        return ServiceCategoryResponse.model_validate(category)

    @staticmethod
    async def list_providers(
        session: AsyncSession,
        org_id: uuid.UUID,
        category_id: Optional[uuid.UUID] = None,
        q: Optional[str] = None,
        limit: int = 25,
        cursor: Optional[str] = None,
    ) -> PageResponse[ServiceProviderResponse]:
        query = select(ServiceProvider).where(ServiceProvider.organization_id == org_id)
        if category_id:
            query = query.where(ServiceProvider.category_id == category_id)
        if q:
            query = query.where(func.lower(ServiceProvider.name).contains(q.lower()))
        if cursor:
            cursor_data = decode_cursor(cursor)
            if "last_name" in cursor_data:
                query = query.where(ServiceProvider.name > cursor_data["last_name"])

        query = query.order_by(ServiceProvider.name.asc()).limit(limit + 1)
        rows = list((await session.execute(query)).scalars().all())
        has_more = len(rows) > limit
        data_rows = rows[:limit]
        next_cursor = encode_cursor({"last_name": data_rows[-1].name}) if has_more and data_rows else None
        categories = await _category_refs(session, {p.category_id for p in data_rows})
        return PageResponse(
            data=[_format_provider(p, categories) for p in data_rows],
            page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit),
        )

    @staticmethod
    async def get_provider(session: AsyncSession, org_id: uuid.UUID, provider_id: uuid.UUID) -> ServiceProviderResponse:
        provider = await _get_provider(session, org_id, provider_id)
        return _format_provider(provider, await _category_refs(session, {provider.category_id}))

    @staticmethod
    async def create_provider(
        session: AsyncSession, org_id: uuid.UUID, payload: ServiceProviderCreate
    ) -> ServiceProviderResponse:
        name = payload.name.strip()
        await _ensure_unique_name(session, ServiceProvider, org_id, name)
        if payload.category_id:
            await _get_category(session, org_id, payload.category_id)
        provider = ServiceProvider(
            organization_id=org_id,
            name=name,
            category_id=payload.category_id,
            contact_name=payload.contact_name,
            phone=payload.phone,
            email=payload.email,
            website=payload.website,
            notes=payload.notes,
            version=1,
        )
        session.add(provider)
        await session.flush()
        return _format_provider(provider, await _category_refs(session, {provider.category_id}))

    @staticmethod
    async def update_provider(
        session: AsyncSession,
        org_id: uuid.UUID,
        provider_id: uuid.UUID,
        payload: ServiceProviderUpdate,
        if_match: Optional[str] = None,
    ) -> ServiceProviderResponse:
        provider = await _get_provider(session, org_id, provider_id)
        check_version(if_match, provider.version)
        changes = payload.model_dump(exclude_unset=True)
        if changes.get("name") is not None:
            changes["name"] = changes["name"].strip()
            await _ensure_unique_name(session, ServiceProvider, org_id, changes["name"], exclude_id=provider.id)
        if changes.get("category_id"):
            await _get_category(session, org_id, changes["category_id"])
        for field, value in changes.items():
            setattr(provider, field, value)
        provider.version += 1
        await session.flush()
        return _format_provider(provider, await _category_refs(session, {provider.category_id}))

    @staticmethod
    async def upsert_provider(session: AsyncSession, payload) -> ServiceProviderResponse:
        """Upsert Money's copy of a vendor into service_providers (keeps any existing category)."""
        provider = await session.get(ServiceProvider, payload.id)
        if provider is not None and provider.organization_id != payload.organization_id:
            raise ServiceProviderNotFoundError(str(payload.id))
        if provider is not None and provider.version > payload.version:
            categories = await _category_refs(session, {provider.category_id})
            return _format_provider(provider, categories)
        if provider is None:
            provider = ServiceProvider(
                id=payload.id,
                organization_id=payload.organization_id,
                name=payload.name,
                contact_name=payload.contact_name,
                phone=payload.phone,
                email=payload.email,
                website=payload.website,
                notes=payload.notes,
                version=payload.version,
            )
            session.add(provider)
        else:
            provider.name = payload.name
            provider.contact_name = payload.contact_name
            provider.phone = payload.phone
            provider.email = payload.email
            provider.website = payload.website
            provider.notes = payload.notes
            provider.version = payload.version
        await session.flush()
        return _format_provider(provider, await _category_refs(session, {provider.category_id}))
