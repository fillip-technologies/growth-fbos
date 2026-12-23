"""The fixed-asset register: assets, monthly depreciation and disposal."""
import uuid

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy import select

from dependencies import DatabaseSession, OrgId, UserId, require_permission
from exceptions import ValidationFailedError
from finance.errors import FinanceConflictError
from models.fixed_asset import FixedAsset
import permissions
from schemas.common import PageResponse
from schemas.fixed_assets import (
    DepreciationResult, DepreciationRunCreate, DisposalCreate, FixedAssetCreate, FixedAssetFromBill,
    FixedAssetResponse, FixedAssetUpdate,
)
from services import fixed_assets
from services.pagination import paginate
from services.posting import Source, sync_source

router = APIRouter(prefix="/fixed-assets", tags=["fixed assets"])

CAN_READ = Depends(require_permission(permissions.LEDGER_READ))
CAN_MANAGE = Depends(require_permission(permissions.LEDGER_MANAGE))
CAN_POST = Depends(require_permission(permissions.JOURNAL_WRITE))
TERMS = ("salvage_value", "method", "rate_percent", "life_months")


async def _respond(session, rows: list[FixedAsset]) -> list[FixedAssetResponse]:
    done = await fixed_assets.charged(session, [row.id for row in rows])
    return [
        FixedAssetResponse.model_validate(row).model_copy(update=fixed_assets.describe(row, done.get(row.id)))
        for row in rows
    ]


@router.get("", response_model=PageResponse[FixedAssetResponse], dependencies=[CAN_READ], summary="The asset register")
async def list_assets(
    session: DatabaseSession, org_id: OrgId,
    status_is: str | None = Query(None, alias="status", pattern="^(in_use|disposed)$"),
    page: int = Query(1, ge=1), limit: int = Query(25, ge=1, le=100),
) -> PageResponse[FixedAssetResponse]:
    query = select(FixedAsset).where(FixedAsset.organization_id == org_id)
    if status_is:
        query = query.where(FixedAsset.status == status_is)
    rows, meta = await paginate(
        session, query, FixedAsset, limit, None, order_by=FixedAsset.put_to_use_on, descending=True, page=page,
    )
    return PageResponse(data=await _respond(session, rows), page=meta)


async def _new(session, org_id, user_id, body, cost, put_to_use_on, **extra) -> FixedAsset:
    fixed_assets.check_terms(cost, body.salvage_value, body.method, body.rate_percent, body.life_months)
    account = await fixed_assets.asset_account(session, org_id, body.account_id)
    asset = FixedAsset(
        id=uuid.uuid4(), organization_id=org_id, name=body.name.strip(), account_id=account.id, cost=cost,
        salvage_value=body.salvage_value, put_to_use_on=put_to_use_on, method=body.method,
        rate_percent=body.rate_percent, life_months=body.life_months, org_unit_id=body.org_unit_id,
        asset_id=body.asset_id, created_by=user_id, **extra,
    )
    session.add(asset)
    await session.flush()
    return asset


@router.post("", response_model=FixedAssetResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_MANAGE],
             summary="Add an asset to the register (its cost must already be in the books)")
async def create_asset(body: FixedAssetCreate, session: DatabaseSession, org_id: OrgId, user_id: UserId):
    if bool(body.opening_depreciation) != bool(body.opening_month):
        raise ValidationFailedError("opening_month", "give both the opening depreciation and the month it runs to")
    if body.opening_depreciation > body.cost - body.salvage_value:
        raise ValidationFailedError("opening_depreciation", "is more than can be depreciated")
    asset = await _new(
        session, org_id, user_id, body, body.cost, body.put_to_use_on,
        opening_depreciation=body.opening_depreciation, opening_month=body.opening_month,
    )
    await session.commit()
    return (await _respond(session, [asset]))[0]


@router.post("/from-bill-line", response_model=FixedAssetResponse, status_code=status.HTTP_201_CREATED,
             dependencies=[CAN_MANAGE, CAN_POST], summary="Make a fixed asset from a bill line")
async def create_from_bill_line(body: FixedAssetFromBill, session: DatabaseSession, org_id: OrgId, user_id: UserId):
    line, bill, cost = await fixed_assets.cost_from_bill(session, org_id, body.bill_line_id)
    used_on = body.put_to_use_on or bill.bill_date
    if used_on < bill.bill_date:
        raise ValidationFailedError("put_to_use_on", "cannot be before the bill date")
    asset = await _new(session, org_id, user_id, body, cost, used_on, bill_line_id=line.id)
    if asset.asset_id is None:
        asset.asset_id = line.asset_id
    await fixed_assets.move_to_asset_account(session, asset, line, bill, user_id)
    await session.commit()
    return (await _respond(session, [asset]))[0]


@router.get("/{fixed_asset_id}", response_model=FixedAssetResponse, dependencies=[CAN_READ])
async def get_asset(fixed_asset_id: uuid.UUID, session: DatabaseSession, org_id: OrgId):
    return (await _respond(session, [await fixed_assets.get(session, org_id, fixed_asset_id)]))[0]


@router.patch("/{fixed_asset_id}", response_model=FixedAssetResponse, dependencies=[CAN_MANAGE])
async def update_asset(fixed_asset_id: uuid.UUID, body: FixedAssetUpdate, session: DatabaseSession, org_id: OrgId):
    asset = await fixed_assets.get(session, org_id, fixed_asset_id, lock=True)
    changes = body.model_dump(exclude_unset=True)
    for required in ("name", "salvage_value", "method"):
        if required in changes and changes[required] is None:
            raise ValidationFailedError(required, "cannot be empty")
    if any(field in changes for field in TERMS):
        if asset.status != "in_use" or await fixed_assets.charged(session, [asset.id]):
            raise FinanceConflictError("ASSET_TERMS_FIXED", "Depreciation is already posted, so these terms can't change.")
        merged = {field: changes.get(field, getattr(asset, field)) for field in TERMS}
        fixed_assets.check_terms(
            asset.cost, merged["salvage_value"], merged["method"], merged["rate_percent"], merged["life_months"],
        )
    for field, value in changes.items():
        setattr(asset, field, value)
    await session.commit()
    return (await _respond(session, [asset]))[0]


@router.delete("/{fixed_asset_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_MANAGE],
               summary="Remove an asset added by mistake, before anything was posted for it")
async def delete_asset(fixed_asset_id: uuid.UUID, session: DatabaseSession, org_id: OrgId) -> Response:
    asset = await fixed_assets.get(session, org_id, fixed_asset_id, lock=True)
    if asset.status != "in_use" or await fixed_assets.charged(session, [asset.id]):
        raise FinanceConflictError(
            "ASSET_IN_BOOKS", "This asset has entries in the books, so dispose of it instead of deleting it.",
        )
    # One made from a bill line: its cost goes back to where the bill had booked it.
    await sync_source(session, Source(org_id, "finance", "fixed_asset", asset.id), {})
    await session.delete(asset)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/depreciation-runs", response_model=DepreciationResult, dependencies=[CAN_POST],
             summary="Post depreciation up to a finished month; months already posted are skipped")
async def run_depreciation(body: DepreciationRunCreate, session: DatabaseSession, org_id: OrgId, user_id: UserId):
    posted, total = await fixed_assets.run_month(session, org_id, body.month, user_id)
    await session.commit()
    return DepreciationResult(month=body.month, posted=posted, total=total)


@router.post("/{fixed_asset_id}/disposal", response_model=FixedAssetResponse, dependencies=[CAN_POST],
             summary="Sell or scrap an asset; posts the gain or loss")
async def dispose_asset(
    fixed_asset_id: uuid.UUID, body: DisposalCreate, session: DatabaseSession, org_id: OrgId, user_id: UserId,
):
    asset = await fixed_assets.get(session, org_id, fixed_asset_id, lock=True)
    await fixed_assets.dispose(session, asset, body.disposed_on, body.proceeds, body.money_account_id, user_id)
    await session.commit()
    return (await _respond(session, [asset]))[0]
