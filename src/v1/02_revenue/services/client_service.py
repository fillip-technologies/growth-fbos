import json
import re
import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    ClientAddressRequiredError,
    ClientNotFoundError,
    DuplicateClientError,
    GSTINInvalidError,
    InvalidFilterError,
    KeyAccountManageRequiredError,
    PreconditionRequiredError,
    VersionConflictError,
)
import permissions
from models.client import Client, ClientContact
from schemas.client import ClientCreate, ClientResponse, ClientUpdate, ContactCreate, ContactResponse, ProspectCreate
from schemas.common import Address, PageMeta, PageResponse, decode_cursor, encode_cursor
from schemas.opportunity import UserRef
from services.identity_client import Actor
from services.list_search import contains, search_term
from services.market_segment_service import segment_names_by_id, validate_active_segment
from services.pagination import count_rows, page_offset
from services.tax_service import parse_address

HOME_COUNTRY = "IN"
GSTIN_REGEX = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$")


def validate_gstin(gstin: Optional[str], state_code: str) -> None:
    """Validate Indian GSTIN format and state code prefix match."""
    if not gstin:
        return
    cleaned = gstin.strip().upper()
    if not GSTIN_REGEX.match(cleaned):
        raise GSTINInvalidError("Invalid GSTIN structure or checksum")
    if not cleaned.startswith(state_code):
        raise GSTINInvalidError(f"GSTIN state prefix '{cleaned[:2]}' does not match billing state code '{state_code}'")


def has_billing_address(client: Client) -> bool:
    """Whether a billing address is kept: structured, or free text as some older customers' are."""
    raw = client.billing_address
    if parse_address(raw):
        return True
    return isinstance(raw, str) and raw.strip() not in ("", "{}", "null")


def require_billing_address(client: Client, action: str) -> None:
    """A quotation sent or an invoice issued needs the customer's billing address (a prospect may have none yet)."""
    if not has_billing_address(client):
        raise ClientAddressRequiredError(client.id, client.name, action)


def address_location(address: Address) -> tuple[str, Optional[str]]:
    """The (country, state_code) columns kept in step with a billing address."""
    country = (address.country or HOME_COUNTRY).strip().upper()[:2] or HOME_COUNTRY
    state_code = (address.state_code or "").strip()[:2] or None
    return country, state_code


def format_client_response(
    client: Client,
    contacts: list[ClientContact],
    segment_names: Optional[dict[uuid.UUID, str]] = None,
) -> ClientResponse:
    billing_addr: Optional[Address] = None
    if client.billing_address:
        try:
            addr_dict = json.loads(client.billing_address) if isinstance(client.billing_address, str) else client.billing_address
            billing_addr = Address(**addr_dict)
        except (json.JSONDecodeError, TypeError, ValueError):
            billing_addr = None

    segment_id = getattr(client, "market_segment_id", None)
    segment_name = segment_names.get(segment_id) if (segment_names and segment_id) else None

    return ClientResponse(
        id=client.id,
        code=client.code,
        name=client.name,
        legal_name=client.legal_name,
        client_type=client.client_type,
        pan=client.pan,
        gstin=client.gstin,
        state_code=billing_addr.state_code if billing_addr else None,
        billing_address=billing_addr,
        owner=UserRef(id=client.owner_user_id, name="Assigned Owner"),
        is_key_account=bool(getattr(client, "is_key_account", False)),
        account_manager_user_id=getattr(client, "account_manager_user_id", None),
        market_segment_id=segment_id,
        market_segment_name=segment_name,
        status=client.status,
        source=client.source,
        attributes=client.attributes or {},
        version=client.version,
        created_at=client.created_at,
        contacts=[ContactResponse.model_validate(c) for c in contacts],
    )


class ClientService:
    """Manage customer accounts (`clients` table, C2)."""

    @staticmethod
    async def list_clients(
        session: AsyncSession,
        org_id: uuid.UUID,
        status: Optional[str] = None,
        limit: int = 25,
        cursor: Optional[str] = None,
        page: Optional[int] = None,
        q: Optional[str] = None,
        key_account: Optional[bool] = None,
        market_segment_id: Optional[str] = None,
    ) -> PageResponse[ClientResponse]:
        query = select(Client).where(Client.organization_id == org_id)
        if status:
            query = query.where(Client.status == status)
        if key_account is not None:
            query = query.where(Client.is_key_account.is_(key_account))
        if market_segment_id is not None:
            if market_segment_id == "none":
                query = query.where(Client.market_segment_id.is_(None))
            else:
                try:
                    seg_uuid = uuid.UUID(market_segment_id)
                except ValueError as exc:
                    raise InvalidFilterError(f"Invalid market_segment_id '{market_segment_id}'.") from exc
                query = query.where(Client.market_segment_id == seg_uuid)
        term = search_term(q)
        if term:
            by_contact = select(ClientContact.client_id).where(
                contains(term, ClientContact.name, ClientContact.email, ClientContact.phone)
            )
            query = query.where(
                or_(contains(term, Client.code, Client.name, Client.legal_name, Client.gstin), Client.id.in_(by_contact))
            )

        total = None
        if page is not None:
            total = await count_rows(session, query)
            query = query.offset(page_offset(page, limit))
        elif cursor:
            cursor_data = decode_cursor(cursor)
            if "last_code" in cursor_data:
                query = query.where(Client.code > cursor_data["last_code"])

        query = query.order_by(Client.code.asc()).limit(limit + 1)
        result = await session.execute(query)
        rows = list(result.scalars().all())

        has_more = len(rows) > limit
        data_rows = rows[:limit]

        next_cursor = None
        if has_more and data_rows:
            next_cursor = encode_cursor({"last_code": data_rows[-1].code})

        client_ids = [c.id for c in data_rows]
        contact_map: dict[uuid.UUID, list[ClientContact]] = {cid: [] for cid in client_ids}
        if client_ids:
            c_query = select(ClientContact).where(ClientContact.client_id.in_(client_ids))
            c_res = await session.execute(c_query)
            for contact in c_res.scalars().all():
                contact_map[contact.client_id].append(contact)

        seg_names = await segment_names_by_id(session, org_id, [c.market_segment_id for c in data_rows])
        return PageResponse(
            data=[format_client_response(c, contact_map.get(c.id, []), seg_names) for c in data_rows],
            page=PageMeta(next_cursor=next_cursor, has_more=has_more, limit=limit, total=total, page=page),
        )

    @staticmethod
    async def create_client(
        session: AsyncSession,
        org_id: uuid.UUID,
        payload: ClientCreate | ProspectCreate,
        status: str = "active",
    ) -> ClientResponse:
        """Create a client. Converting a lead creates a `prospect`, which may have no billing
        address yet; it turns `active` when a quotation is accepted."""
        address = payload.billing_address
        # Without an address yet, a GSTIN is checked for its own form; its state is the address's later.
        validate_gstin(payload.gstin, address.state_code if address else (payload.gstin or "").strip()[:2])

        # Check for duplicates by GSTIN or PAN
        if payload.gstin:
            dup_gstin = await session.execute(
                select(Client).where(Client.organization_id == org_id, Client.gstin == payload.gstin.strip().upper())
            )
            existing = dup_gstin.scalars().first()
            if existing:
                raise DuplicateClientError(existing.id, field="GSTIN")

        if payload.pan:
            dup_pan = await session.execute(
                select(Client).where(Client.organization_id == org_id, Client.pan == payload.pan.strip().upper())
            )
            existing = dup_pan.scalars().first()
            if existing:
                raise DuplicateClientError(existing.id, field="PAN")

        segment = await validate_active_segment(session, org_id, getattr(payload, "market_segment_id", None))

        count_res = await session.execute(
            select(func.count(Client.id)).where(Client.organization_id == org_id)
        )
        total_count = count_res.scalar_one() or 0
        code = f"CL-{total_count + 1:04d}"

        client = Client(
            organization_id=org_id,
            code=code,
            name=payload.name,
            legal_name=payload.legal_name,
            client_type=payload.client_type,
            pan=payload.pan.strip().upper() if payload.pan else None,
            gstin=payload.gstin.strip().upper() if payload.gstin else None,
            status=status,
            billing_address=address.model_dump_json() if address else None,
            owner_user_id=payload.owner_user_id,
            market_segment_id=segment.id if segment else None,
            source=payload.source,
            version=1,
        )
        if address:
            client.country, client.state_code = address_location(address)
        if payload.created_on:
            client.created_at = datetime.combine(payload.created_on, datetime.min.time())
        session.add(client)
        await session.flush()
        seg_names = {segment.id: segment.name} if segment else {}
        return format_client_response(client, [], seg_names)

    @staticmethod
    async def get_client(
        session: AsyncSession,
        client_id: uuid.UUID,
        org_id: uuid.UUID,
    ) -> ClientResponse:
        res = await session.execute(
            select(Client).where(Client.id == client_id, Client.organization_id == org_id)
        )
        client = res.scalars().first()
        if not client:
            raise ClientNotFoundError(str(client_id))

        c_res = await session.execute(
            select(ClientContact).where(ClientContact.client_id == client.id)
        )
        contacts = list(c_res.scalars().all())
        seg_names = await segment_names_by_id(session, org_id, [client.market_segment_id])
        return format_client_response(client, contacts, seg_names)

    @staticmethod
    async def update_client(
        session: AsyncSession,
        client_id: uuid.UUID,
        org_id: uuid.UUID,
        payload: ClientUpdate,
        if_match: Optional[str] = None,
        actor: Optional[Actor] = None,
    ) -> ClientResponse:
        if (
            "is_key_account" in payload.model_fields_set
            or "account_manager_user_id" in payload.model_fields_set
        ):
            if actor is None or not actor.has(permissions.KEY_ACCOUNT_MANAGE):
                raise KeyAccountManageRequiredError()

        res = await session.execute(
            select(Client).where(Client.id == client_id, Client.organization_id == org_id)
        )
        client = res.scalars().first()
        if not client:
            raise ClientNotFoundError(str(client_id))

        if if_match is None:
            raise PreconditionRequiredError()
        expected_version = int(if_match.strip('"').replace("W/", ""))
        if client.version != expected_version:
            raise VersionConflictError(client.version)

        if "market_segment_id" in payload.model_fields_set:
            if payload.market_segment_id is not None:
                await validate_active_segment(session, org_id, payload.market_segment_id)
            client.market_segment_id = payload.market_segment_id

        if payload.gstin:
            state_code = "10"
            if payload.billing_address:
                state_code = payload.billing_address.state_code
            elif client.billing_address:
                try:
                    state_code = json.loads(client.billing_address).get("state_code", "10")
                except (json.JSONDecodeError, AttributeError, TypeError):
                    state_code = "10"
            validate_gstin(payload.gstin, state_code)
            client.gstin = payload.gstin.strip().upper()

        if payload.name is not None:
            client.name = payload.name
        if payload.legal_name is not None:
            client.legal_name = payload.legal_name
        if payload.billing_address is not None:
            client.billing_address = payload.billing_address.model_dump_json()
            client.country, client.state_code = address_location(payload.billing_address)
        if payload.owner_user_id is not None:
            client.owner_user_id = payload.owner_user_id
        if payload.status is not None:
            client.status = payload.status
        if "is_key_account" in payload.model_fields_set and payload.is_key_account is not None:
            client.is_key_account = payload.is_key_account
        if "account_manager_user_id" in payload.model_fields_set:
            client.account_manager_user_id = payload.account_manager_user_id

        client.version += 1
        await session.flush()

        c_res = await session.execute(
            select(ClientContact).where(ClientContact.client_id == client.id)
        )
        contacts = list(c_res.scalars().all())
        seg_names = await segment_names_by_id(session, org_id, [client.market_segment_id])
        return format_client_response(client, contacts, seg_names)

    @staticmethod
    async def add_contact(
        session: AsyncSession,
        client_id: uuid.UUID,
        org_id: uuid.UUID,
        payload: ContactCreate,
    ) -> ContactResponse:
        res = await session.execute(
            select(Client).where(Client.id == client_id, Client.organization_id == org_id)
        )
        client = res.scalars().first()
        if not client:
            raise ClientNotFoundError(str(client_id))

        contact = ClientContact(
            client_id=client.id,
            name=payload.name,
            designation=payload.designation,
            email=str(payload.email) if payload.email else None,
            phone=payload.phone,
            is_primary=payload.is_primary,
        )
        session.add(contact)
        await session.flush()
        return ContactResponse.model_validate(contact)


CustomerService = ClientService
