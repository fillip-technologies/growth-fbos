"""
Vendor CRUD and outbox sync to Assets and Revenue (Money plan step 4.2, P4-a, P4-b, P4-m).

Every create, update and deactivate writes outbox rows for Assets (`/internal/vendors`) and
Revenue (`/internal/service-providers`) inside the same transaction. Deleting a vendor refuses
when bills exist; otherwise it marks the vendor inactive so foreign keys in other services stay valid.
"""
from datetime import datetime, timezone
from decimal import Decimal
import logging
import re
from typing import Optional
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import (
    VendorAccountNumberMissingError,
    VendorCodeTakenError,
    VendorHasBillsError,
    VendorNameTakenError,
    VendorNotFoundError,
)
from models.vendor import Vendor
from schemas.common import PageResponse
from schemas.vendor import VendorCreate, VendorResponse, VendorUpdate
from services.crypto import decrypt, encrypt
from services.outbox_worker import (
    VENDOR_ASSETS_UPSERT,
    VENDOR_REVENUE_UPSERT,
    queue_event,
)
from services.pagination import paginate
from services.versioning import check_version

logger = logging.getLogger("finance.vendors")


def vendor_assets_payload(vendor: Vendor) -> dict:
    return {
        "id": str(vendor.id),
        "organization_id": str(vendor.organization_id),
        "code": vendor.code,
        "name": vendor.name,
        "vendor_type": vendor.vendor_type,
        "gstin": vendor.gstin,
        "status": vendor.status,
        "version": vendor.version,
    }


def vendor_revenue_payload(vendor: Vendor) -> dict:
    return {
        "id": str(vendor.id),
        "organization_id": str(vendor.organization_id),
        "name": vendor.name,
        "contact_name": vendor.contact_name,
        "phone": vendor.phone,
        "email": vendor.email,
        "website": vendor.website,
        "notes": vendor.notes,
        "version": vendor.version,
    }


def queue_vendor_sync(session: AsyncSession, vendor: Vendor) -> None:
    queue_event(
        session,
        vendor.organization_id,
        event_type=VENDOR_ASSETS_UPSERT,
        aggregate_type="vendor",
        aggregate_id=vendor.id,
        payload=vendor_assets_payload(vendor),
    )
    queue_event(
        session,
        vendor.organization_id,
        event_type=VENDOR_REVENUE_UPSERT,
        aggregate_type="vendor",
        aggregate_id=vendor.id,
        payload=vendor_revenue_payload(vendor),
    )


def _derive_state_code(gstin: Optional[str], state_code: Optional[str]) -> Optional[str]:
    if state_code:
        return state_code
    if gstin and len(gstin) >= 2 and gstin[:2].isdigit():
        return gstin[:2]
    return None


def _derive_pan(gstin: Optional[str], pan: Optional[str]) -> Optional[str]:
    if pan:
        return pan
    if gstin and len(gstin) >= 12 and re.match(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}", gstin):
        return gstin[2:12]
    return None


async def _next_code(session: AsyncSession, org_id: uuid.UUID) -> str:
    rows = (
        await session.execute(select(Vendor.code).where(Vendor.organization_id == org_id, Vendor.code.like("VND-%")))
    ).scalars().all()
    best = 0
    for code in rows:
        match = re.match(r"^VND-(\d+)$", code or "")
        if match:
            best = max(best, int(match.group(1)))
    return f"VND-{best + 1:04d}"


async def _ensure_unique(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    code: Optional[str] = None,
    name: Optional[str] = None,
    exclude_id: Optional[uuid.UUID] = None,
) -> None:
    if code is not None:
        q = select(Vendor.id).where(Vendor.organization_id == org_id, func.lower(Vendor.code) == code.lower())
        if exclude_id is not None:
            q = q.where(Vendor.id != exclude_id)
        if await session.scalar(q) is not None:
            raise VendorCodeTakenError(code)
    if name is not None:
        q = select(Vendor.id).where(Vendor.organization_id == org_id, func.lower(Vendor.name) == name.lower())
        if exclude_id is not None:
            q = q.where(Vendor.id != exclude_id)
        if await session.scalar(q) is not None:
            raise VendorNameTakenError(name)


async def _get_vendor_model(session: AsyncSession, org_id: uuid.UUID, vendor_id: uuid.UUID) -> Vendor:
    vendor = await session.get(Vendor, vendor_id)
    if vendor is None or vendor.organization_id != org_id:
        raise VendorNotFoundError(str(vendor_id))
    return vendor


async def _vendor_bill_count(session: AsyncSession, org_id: uuid.UUID, vendor_id: uuid.UUID) -> int:
    from models.bill import Bill

    return int(
        await session.scalar(
            select(func.count()).select_from(Bill).where(Bill.organization_id == org_id, Bill.vendor_id == vendor_id)
        )
        or 0
    )


async def _vendor_balances(
    session: AsyncSession, org_id: uuid.UUID, vendor_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[Decimal, Decimal]]:
    if not vendor_ids:
        return {}
    from models.bill import Bill, VendorPayment

    owed_rows = (
        await session.execute(
            select(Bill.vendor_id, func.coalesce(func.sum(Bill.balance_due), 0))
            .where(
                Bill.organization_id == org_id,
                Bill.vendor_id.in_(vendor_ids),
                Bill.status.in_(("open", "partially_paid")),
            )
            .group_by(Bill.vendor_id)
        )
    ).all()
    pay_rows = (
        await session.execute(
            select(VendorPayment.vendor_id, func.coalesce(func.sum(VendorPayment.unallocated_amount), 0))
            .where(VendorPayment.organization_id == org_id, VendorPayment.vendor_id.in_(vendor_ids))
            .group_by(VendorPayment.vendor_id)
        )
    ).all()
    owed = {vid: Decimal(str(amt)) for vid, amt in owed_rows}
    adv = {vid: Decimal(str(amt)) for vid, amt in pay_rows}
    return {vid: (owed.get(vid, Decimal("0.00")), adv.get(vid, Decimal("0.00"))) for vid in vendor_ids}


def _to_response(vendor: Vendor, balance_owed: Decimal = Decimal("0.00"), advance_balance: Decimal = Decimal("0.00")) -> VendorResponse:
    data = VendorResponse.model_validate(vendor)
    return data.model_copy(update={"balance_owed": balance_owed, "advance_balance": advance_balance})


async def list_vendors(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    q: Optional[str] = None,
    vendor_type: Optional[str] = None,
    status: Optional[str] = None,
    is_msme: Optional[bool] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
    page: Optional[int] = None,
) -> PageResponse[VendorResponse]:
    query = select(Vendor).where(Vendor.organization_id == org_id)
    if vendor_type:
        query = query.where(Vendor.vendor_type == vendor_type)
    if status:
        query = query.where(Vendor.status == status)
    if is_msme is not None:
        query = query.where(Vendor.is_msme.is_(is_msme))
    if q and q.strip():
        like = f"%{q.strip().lower()}%"
        query = query.where(
            or_(
                func.lower(Vendor.name).like(like),
                func.lower(Vendor.code).like(like),
                func.lower(func.coalesce(Vendor.gstin, "")).like(like),
                func.lower(func.coalesce(Vendor.email, "")).like(like),
            )
        )
    rows, meta = await paginate(session, query, Vendor, limit, cursor, order_by=Vendor.name, page=page)
    balances = await _vendor_balances(session, org_id, [v.id for v in rows])
    return PageResponse(
        data=[_to_response(v, *balances.get(v.id, (Decimal("0.00"), Decimal("0.00")))) for v in rows],
        page=meta,
    )


async def get_vendor(session: AsyncSession, org_id: uuid.UUID, vendor_id: uuid.UUID) -> VendorResponse:
    vendor = await _get_vendor_model(session, org_id, vendor_id)
    balances = await _vendor_balances(session, org_id, [vendor.id])
    return _to_response(vendor, *balances.get(vendor.id, (Decimal("0.00"), Decimal("0.00"))))


async def create_vendor(session: AsyncSession, org_id: uuid.UUID, payload: VendorCreate) -> VendorResponse:
    code = payload.code or await _next_code(session, org_id)
    await _ensure_unique(session, org_id, code=code, name=payload.name)

    pan = _derive_pan(payload.gstin, payload.pan)
    has_pan = payload.has_pan if payload.pan is None else True
    if payload.account_number is not None:
        account_number_encrypted: Optional[str] = encrypt(payload.account_number)
        account_last4 = payload.account_number[-4:]
    else:
        account_number_encrypted = None
        account_last4 = payload.account_last4

    vendor = Vendor(
        id=uuid.uuid4(),
        organization_id=org_id,
        code=code,
        name=payload.name,
        vendor_type=payload.vendor_type,
        gstin=payload.gstin,
        state_code=_derive_state_code(payload.gstin, payload.state_code),
        pan=pan,
        has_pan=has_pan,
        default_tds_section=payload.default_tds_section,
        deductee_type=payload.deductee_type,
        is_msme=payload.is_msme,
        udyam_no=payload.udyam_no,
        payment_terms_days=payload.payment_terms_days,
        contact_name=payload.contact_name,
        email=payload.email,
        phone=payload.phone,
        address=payload.address,
        website=payload.website,
        ifsc=payload.ifsc,
        bank_name=payload.bank_name,
        account_holder_name=payload.account_holder_name,
        account_number_encrypted=account_number_encrypted,
        account_last4=account_last4,
        notes=payload.notes,
        status="active",
        version=1,
    )
    session.add(vendor)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise VendorNameTakenError(payload.name) from exc
    queue_vendor_sync(session, vendor)
    await session.commit()
    await session.refresh(vendor)
    return _to_response(vendor)


async def update_vendor(
    session: AsyncSession,
    org_id: uuid.UUID,
    vendor_id: uuid.UUID,
    payload: VendorUpdate,
    if_match: Optional[str],
) -> VendorResponse:
    vendor = await _get_vendor_model(session, org_id, vendor_id)
    check_version(if_match, vendor.version)
    changes = payload.model_dump(exclude_unset=True)
    if "code" in changes and changes["code"] is not None:
        await _ensure_unique(session, org_id, code=changes["code"], exclude_id=vendor.id)
    if "name" in changes and changes["name"] is not None:
        await _ensure_unique(session, org_id, name=changes["name"], exclude_id=vendor.id)
    if "code" in changes and changes["code"] is None:
        changes.pop("code")
    if "name" in changes and changes["name"] is None:
        changes.pop("name")

    has_account_number = "account_number" in changes
    account_number = changes.pop("account_number", None)
    has_last4 = "account_last4" in changes
    account_last4 = changes.pop("account_last4", None)

    bank_updates: dict[str, Optional[str]] = {}
    if has_account_number:
        if account_number is not None:
            bank_updates["account_number_encrypted"] = encrypt(account_number)
            bank_updates["account_last4"] = account_number[-4:]
        else:
            bank_updates["account_number_encrypted"] = None
            bank_updates["account_last4"] = None
    elif has_last4 and account_last4 != vendor.account_last4:
        bank_updates["account_last4"] = account_last4
        bank_updates["account_number_encrypted"] = None

    for field, value in changes.items():
        setattr(vendor, field, value)
    for field, value in bank_updates.items():
        setattr(vendor, field, value)
    if "gstin" in changes and "state_code" not in changes and vendor.gstin:
        vendor.state_code = _derive_state_code(vendor.gstin, None) or vendor.state_code
    if "gstin" in changes and "pan" not in changes and vendor.gstin and not vendor.pan:
        vendor.pan = _derive_pan(vendor.gstin, None)
    vendor.version += 1
    vendor.updated_at = datetime.now(timezone.utc)
    name = vendor.name  # read now: a rollback expires the object, and async code cannot reload it
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise VendorNameTakenError(name) from exc
    queue_vendor_sync(session, vendor)
    await session.commit()
    await session.refresh(vendor)
    return await get_vendor(session, org_id, vendor.id)


async def reveal_account_number(
    session: AsyncSession,
    org_id: uuid.UUID,
    vendor_id: uuid.UUID,
    user_id: uuid.UUID,
) -> str:
    vendor = await _get_vendor_model(session, org_id, vendor_id)
    if not vendor.account_number_encrypted:
        raise VendorAccountNumberMissingError()
    account_number = decrypt(vendor.account_number_encrypted)
    # Warning, not info: the service sets no logging config, so info lines are dropped.
    logger.warning(
        "Vendor account number revealed user_id=%s organization_id=%s vendor_id=%s",
        user_id,
        org_id,
        vendor.id,
    )
    return account_number


async def delete_vendor(session: AsyncSession, org_id: uuid.UUID, vendor_id: uuid.UUID) -> VendorResponse:
    """Refuse when bills exist; otherwise mark inactive and sync copies."""
    vendor = await _get_vendor_model(session, org_id, vendor_id)
    bill_count = await _vendor_bill_count(session, org_id, vendor.id)
    if bill_count > 0:
        raise VendorHasBillsError()
    if vendor.status != "inactive":
        vendor.status = "inactive"
        vendor.version += 1
        vendor.updated_at = datetime.now(timezone.utc)
        await session.flush()
        queue_vendor_sync(session, vendor)
        await session.commit()
        await session.refresh(vendor)
    return _to_response(vendor)
