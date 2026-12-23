"""
One-off copy of Revenue `client_services` into Money's `subscriptions` table with the same ids
(Money plan phase 5, step 5.6, P5-b).

- `billing = "invoice"` only when `managed_by == "us"`, `price` is set, and `billing_cycle` is a
  recurring cycle (`monthly|quarterly|half_yearly|yearly`); otherwise `"none"`.
- `next_bill_date` is always left empty so nothing is billed twice for periods already invoiced.
- Missing customer copy in Money `customers` -> skipped and listed.
- Writes everything in one transaction when `apply=True`; re-running shows `same`.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import json
from typing import Optional
import uuid

from sqlalchemy import Engine, MetaData, Table, select
from sqlalchemy.orm import Session

from finance.money import round_money, to_decimal
from finance.recurring import CLIENT_SERVICE_CYCLE_MAP, is_recurring_period
from models.customer import Customer
from models.recurring import Subscription, SubscriptionItem
from models.vendor import Vendor

VALID_STATUSES = {"active", "expired", "cancelled"}
VALID_MANAGED_BY = {"us", "client", "third_party"}


@dataclass(frozen=True)
class CopyItem:
    action: str  # "new" | "same" | "skip"
    source_id: uuid.UUID
    name: str
    billing: str = "none"
    reason: Optional[str] = None


@dataclass
class CopyReport:
    items: list[CopyItem] = field(default_factory=list)
    copied: int = 0

    @property
    def new_count(self) -> int:
        return sum(1 for i in self.items if i.action == "new")

    @property
    def same_count(self) -> int:
        return sum(1 for i in self.items if i.action == "same")

    @property
    def skipped(self) -> list[CopyItem]:
        return [i for i in self.items if i.action == "skip"]


def _as_uuid(val) -> Optional[uuid.UUID]:
    if val is None:
        return None
    if isinstance(val, uuid.UUID):
        return val
    return uuid.UUID(str(val))


def _parse_json(val):
    if val is None:
        return None
    if isinstance(val, (dict, list)):
        return val
    try:
        return json.loads(val)
    except (ValueError, TypeError):
        return None


def copy_client_services(
    target_engine: Engine,
    revenue_engine: Engine,
    *,
    organization_id: Optional[uuid.UUID] = None,
    apply: bool = False,
) -> CopyReport:
    report = CopyReport()
    rev_meta = MetaData()
    cs_table = Table("client_services", rev_meta, autoload_with=revenue_engine)
    cat_table = Table("service_categories", rev_meta, autoload_with=revenue_engine)

    with revenue_engine.connect() as rev_conn:
        cat_rows = rev_conn.execute(select(cat_table.c.id, cat_table.c.name)).all()
        categories = {_as_uuid(cid): cname for cid, cname in cat_rows}

        query = select(cs_table)
        if organization_id is not None:
            query = query.where(cs_table.c.organization_id == str(organization_id))
        source_rows = list(rev_conn.execute(query).mappings().all())

    with Session(target_engine) as target:
        existing_ids = {
            _as_uuid(row)
            for row in target.execute(select(Subscription.id)).scalars().all()
        }
        customer_rows = target.execute(select(Customer.id, Customer.organization_id, Customer.owner_user_id)).all()
        customers = {_as_uuid(cid): (_as_uuid(oid), _as_uuid(owner)) for cid, oid, owner in customer_rows}
        vendor_ids = {_as_uuid(vid) for vid in target.execute(select(Vendor.id)).scalars().all()}

        now = datetime.now(timezone.utc)
        for row in source_rows:
            sid = _as_uuid(row["id"])
            org_id = _as_uuid(row["organization_id"])
            cust_id = _as_uuid(row["client_id"])
            name = (row["name"] or "Service").strip()[:255]

            if sid in existing_ids:
                report.items.append(CopyItem("same", sid, name))
                continue

            cust_info = customers.get(cust_id)
            if cust_info is None or cust_info[0] != org_id:
                report.items.append(CopyItem("skip", sid, name, reason=f"missing customer copy {cust_id}"))
                continue

            raw_cycle = (row.get("billing_cycle") or "").strip().lower()
            period = CLIENT_SERVICE_CYCLE_MAP.get(raw_cycle, "other")
            managed_by = row.get("managed_by") if row.get("managed_by") in VALID_MANAGED_BY else "client"
            price_raw = row.get("price")
            cost_raw = row.get("cost")
            currency = (row.get("currency") or "INR").upper()[:3]
            billing = (
                "invoice"
                if (managed_by == "us" and price_raw is not None and is_recurring_period(period))
                else "none"
            )
            status = row.get("status") if row.get("status") in VALID_STATUSES else "active"
            raw_vendor_id = _as_uuid(row.get("provider_id"))
            vendor_id = raw_vendor_id if raw_vendor_id in vendor_ids else None
            cat_name = categories.get(_as_uuid(row.get("category_id")))

            note = None
            if raw_vendor_id is not None and vendor_id is None:
                note = f"provider {raw_vendor_id} not in vendors; vendor_id set null"
            report.items.append(CopyItem("new", sid, name, billing=billing, reason=note))

            if not apply:
                continue

            sub = Subscription(
                id=sid,
                organization_id=org_id,
                customer_id=cust_id,
                source="client_service",
                vendor_id=vendor_id,
                category=cat_name[:120] if cat_name else None,
                name=name,
                reference_no=row.get("reference_no"),
                managed_by=managed_by,
                billing=billing,
                currency=currency,
                period=period,
                bill_timing="advance",
                prorate_first_period=True,
                start_date=row.get("start_date"),
                end_date=row.get("end_date"),
                next_bill_date=None,  # Left empty on purpose so nothing is billed twice.
                renewal_date=row.get("renewal_date"),
                auto_renew=bool(row.get("auto_renew")),
                renewal_reminded_for=row.get("renewal_reminded_for"),
                cost_amount=round_money(to_decimal(cost_raw), currency) if cost_raw is not None else None,
                cost_period=period if cost_raw is not None else None,
                status=status,
                attributes=_parse_json(row.get("attributes")),
                notes=row.get("notes"),
                owner_user_id=cust_info[1],
                version=int(row.get("version") or 1),
                created_at=row.get("created_at") or now,
                updated_at=now,
            )
            target.add(sub)
            target.flush()
            if price_raw is not None:
                target.add(
                    SubscriptionItem(
                        subscription_id=sid,
                        line_no=1,
                        description=name[:500],
                        quantity=Decimal("1.000"),
                        unit_price=round_money(to_decimal(price_raw), currency),
                    )
                )
            report.copied += 1

        if apply:
            target.commit()

    return report
