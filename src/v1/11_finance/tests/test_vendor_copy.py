"""Tests for vendor copy script (step 4.3)."""
import uuid

from sqlalchemy import Column, Integer, MetaData, String, Table, Text, create_engine, select

from database.types import UUIDType
from models.outbox import Outbox
from models.vendor import Vendor
from services.outbox_worker import VENDOR_ASSETS_UPSERT, VENDOR_REVENUE_UPSERT
from services.vendor_copy import copy_vendors


def _make_engines():
    target = create_engine("sqlite:///:memory:")
    assets = create_engine("sqlite:///:memory:")
    revenue = create_engine("sqlite:///:memory:")

    Vendor.__table__.create(target)
    Outbox.__table__.create(target)

    ameta = MetaData()
    Table(
        "vendors", ameta,
        Column("id", UUIDType, primary_key=True),
        Column("organization_id", UUIDType, nullable=False),
        Column("code", String(100), nullable=False),
        Column("name", String(255), nullable=False),
        Column("vendor_type", String(50), nullable=False),
        Column("gstin", String(50), nullable=True),
        Column("status", String(50), nullable=False),
    )
    ameta.create_all(assets)

    rmeta = MetaData()
    Table(
        "service_providers", rmeta,
        Column("id", UUIDType, primary_key=True),
        Column("organization_id", UUIDType, nullable=False),
        Column("name", String(255), nullable=False),
        Column("contact_name", String(255), nullable=True),
        Column("phone", String(50), nullable=True),
        Column("email", String(255), nullable=True),
        Column("website", String(512), nullable=True),
        Column("notes", Text, nullable=True),
        Column("version", Integer, nullable=False),
    )
    rmeta.create_all(revenue)
    return target, assets, revenue, ameta.tables["vendors"], rmeta.tables["service_providers"]


def test_copy_vendors_report_apply_and_clashes():
    target, assets, revenue, av, rp = _make_engines()
    org = uuid.uuid4()
    id_asset = uuid.uuid4()
    id_rev = uuid.uuid4()
    id_clash_name = uuid.uuid4()
    id_clash_gstin = uuid.uuid4()

    with assets.begin() as conn:
        conn.execute(av.insert(), [
            {"id": id_asset, "organization_id": org, "code": "VND-0001", "name": "Dell India",
             "vendor_type": "oem", "gstin": "29AAACD1234A1Z5", "status": "active"},
            {"id": id_clash_gstin, "organization_id": org, "code": "VND-0002", "name": "Dell Branch",
             "vendor_type": "oem", "gstin": "29AAACD1234A1Z5", "status": "active"},
        ])
    with revenue.begin() as conn:
        conn.execute(rp.insert(), [
            {"id": id_rev, "organization_id": org, "name": "Hostinger", "contact_name": "Support",
             "phone": "123", "email": "hi@hostinger.test", "website": "https://hostinger.test",
             "notes": "Domains", "version": 2},
            {"id": id_clash_name, "organization_id": org, "name": "dell india", "contact_name": None,
             "phone": None, "email": None, "website": None, "notes": None, "version": 1},
        ])

    # Report only writes nothing
    dry = copy_vendors(target, assets_engine=assets, revenue_engine=revenue, apply=False)
    assert dry.new_count == 2
    assert len(dry.clashes) == 2
    assert dry.copied == 0
    with target.connect() as conn:
        assert conn.execute(select(Vendor)).all() == []
        assert conn.execute(select(Outbox)).all() == []

    # Apply writes the 2 non-clashing rows with the exact same ids and leaves clashes out
    applied = copy_vendors(target, assets_engine=assets, revenue_engine=revenue, apply=True)
    assert applied.copied == 2
    assert len(applied.clashes) == 2
    with target.connect() as conn:
        rows = {str(r.id): r for r in conn.execute(select(Vendor)).all()}
        outbox = conn.execute(select(Outbox)).all()
    assert set(rows) == {str(id_asset), str(id_rev)}
    assert rows[str(id_asset)].state_code == "29"
    assert rows[str(id_asset)].pan == "AAACD1234A"
    assert rows[str(id_rev)].code == "VND-0002"
    assert rows[str(id_rev)].email == "hi@hostinger.test"
    # Both copied vendors queue both Assets and Revenue upsert events (R4.7)
    assert len(outbox) == 4
    by_agg = {(str(o.aggregate_id), o.event_type) for o in outbox}
    assert by_agg == {
        (str(id_asset), VENDOR_ASSETS_UPSERT),
        (str(id_asset), VENDOR_REVENUE_UPSERT),
        (str(id_rev), VENDOR_ASSETS_UPSERT),
        (str(id_rev), VENDOR_REVENUE_UPSERT),
    }

    # Second run sees the copied rows as "same"
    again = copy_vendors(target, assets_engine=assets, revenue_engine=revenue, apply=True)
    assert again.new_count == 0
    assert again.same_count == 2
    assert len(again.clashes) == 2
    assert again.copied == 0
