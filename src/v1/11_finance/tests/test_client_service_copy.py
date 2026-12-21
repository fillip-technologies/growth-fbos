"""Tests for copying Revenue client_services into Money subscriptions (step 5.6, P5-b)."""
from datetime import date
from decimal import Decimal
import uuid

from sqlalchemy import Column, Boolean, Date, DateTime, JSON, MetaData, Numeric, String, Table, Text, create_engine, select
from sqlalchemy.orm import Session

from database.base import Base
import models  # noqa: F401
from models.customer import Customer
from models.recurring import Subscription, SubscriptionItem
from models.vendor import Vendor
from services.client_service_copy import copy_client_services


def _build_revenue_db(path):
    engine = create_engine(f"sqlite:///{path}")
    meta = MetaData()
    cats = Table(
        "service_categories", meta,
        Column("id", String(36), primary_key=True),
        Column("organization_id", String(36), nullable=False),
        Column("name", String(100), nullable=False),
    )
    cs = Table(
        "client_services", meta,
        Column("id", String(36), primary_key=True),
        Column("organization_id", String(36), nullable=False),
        Column("client_id", String(36), nullable=False),
        Column("provider_id", String(36), nullable=True),
        Column("category_id", String(36), nullable=True),
        Column("name", String(255), nullable=False),
        Column("reference_no", String(255), nullable=True),
        Column("managed_by", String(20), nullable=False),
        Column("start_date", Date, nullable=True),
        Column("end_date", Date, nullable=True),
        Column("renewal_date", Date, nullable=True),
        Column("auto_renew", Boolean, nullable=False),
        Column("renewal_reminded_for", Date, nullable=True),
        Column("cost", Numeric(15, 2), nullable=True),
        Column("price", Numeric(15, 2), nullable=True),
        Column("currency", String(3), nullable=False),
        Column("billing_cycle", String(20), nullable=True),
        Column("status", String(20), nullable=False),
        Column("attributes", JSON, nullable=True),
        Column("notes", Text, nullable=True),
        Column("version", Numeric(10, 0), nullable=False),
        Column("created_at", DateTime, nullable=True),
    )
    meta.create_all(engine)
    return engine, cats, cs


def test_copy_client_services_report_apply_idempotent_and_skips_missing_customer(tmp_path):
    rev_engine, cats, cs = _build_revenue_db(tmp_path / "rev.db")
    target_engine = create_engine(f"sqlite:///{tmp_path / 'fin.db'}")
    Base.metadata.create_all(target_engine)

    org_id = uuid.uuid4()
    cust_id = uuid.uuid4()
    missing_cust_id = uuid.uuid4()
    vendor_id = uuid.uuid4()
    cat_id = uuid.uuid4()
    owner_id = uuid.uuid4()

    s_bill = uuid.uuid4()
    s_track = uuid.uuid4()
    s_skip = uuid.uuid4()

    with Session(target_engine) as target:
        target.add(Customer(
            id=cust_id, organization_id=org_id, code="C-1", name="Acme",
            country="IN", status="active", owner_user_id=owner_id,
        ))
        target.add(Vendor(
            id=vendor_id, organization_id=org_id, code="V-1", name="Hostinger", status="active",
        ))
        target.commit()

    with rev_engine.begin() as conn:
        conn.execute(cats.insert().values(id=str(cat_id), organization_id=str(org_id), name="Hosting"))
        conn.execute(cs.insert(), [
            {
                "id": str(s_bill), "organization_id": str(org_id), "client_id": str(cust_id),
                "provider_id": str(vendor_id), "category_id": str(cat_id), "name": "acme.com hosting",
                "reference_no": "H-1", "managed_by": "us", "start_date": date(2026, 1, 1),
                "end_date": None, "renewal_date": date(2027, 1, 1), "auto_renew": True,
                "renewal_reminded_for": None, "cost": Decimal("3000.00"), "price": Decimal("6000.00"),
                "currency": "INR", "billing_cycle": "yearly", "status": "active",
                "attributes": {"panel": "cpanel"}, "notes": "note", "version": 2, "created_at": None,
            },
            {
                "id": str(s_track), "organization_id": str(org_id), "client_id": str(cust_id),
                "provider_id": str(vendor_id), "category_id": str(cat_id), "name": "Client domain",
                "reference_no": None, "managed_by": "client", "start_date": None,
                "end_date": None, "renewal_date": date(2027, 2, 1), "auto_renew": False,
                "renewal_reminded_for": None, "cost": None, "price": Decimal("1000.00"),
                "currency": "INR", "billing_cycle": "yearly", "status": "active",
                "attributes": None, "notes": None, "version": 1, "created_at": None,
            },
            {
                "id": str(s_skip), "organization_id": str(org_id), "client_id": str(missing_cust_id),
                "provider_id": None, "category_id": None, "name": "Orphan service",
                "reference_no": None, "managed_by": "us", "start_date": None,
                "end_date": None, "renewal_date": None, "auto_renew": False,
                "renewal_reminded_for": None, "cost": None, "price": Decimal("500.00"),
                "currency": "INR", "billing_cycle": "monthly", "status": "active",
                "attributes": None, "notes": None, "version": 1, "created_at": None,
            },
        ])

    # Report only writes nothing
    rep = copy_client_services(target_engine, rev_engine, apply=False)
    assert rep.new_count == 2
    assert len(rep.skipped) == 1
    assert rep.copied == 0
    with Session(target_engine) as target:
        assert target.execute(select(Subscription)).scalars().all() == []

    # Apply copies in one transaction with same ids and empty next_bill_date
    applied = copy_client_services(target_engine, rev_engine, apply=True)
    assert applied.copied == 2
    with Session(target_engine) as target:
        b = target.get(Subscription, s_bill)
        assert b is not None
        assert b.source == "client_service"
        assert b.billing == "invoice"
        assert b.period == "year"
        assert b.category == "Hosting"
        assert b.vendor_id == vendor_id
        assert b.next_bill_date is None
        assert b.cost_amount == Decimal("3000.00")
        assert b.cost_period == "year"
        assert b.owner_user_id == owner_id
        item = target.execute(select(SubscriptionItem).where(SubscriptionItem.subscription_id == s_bill)).scalar_one()
        assert item.unit_price == Decimal("6000.00")

        t = target.get(Subscription, s_track)
        assert t is not None
        assert t.billing == "none"
        assert t.next_bill_date is None

    # Re-run shows same
    again = copy_client_services(target_engine, rev_engine, apply=True)
    assert again.same_count == 2
    assert again.new_count == 0
    assert len(again.skipped) == 1

    rev_engine.dispose()
    target_engine.dispose()
