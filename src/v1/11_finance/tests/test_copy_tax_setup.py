"""Tests for copy_tax_setup (Money plan phase 2, P2-h): report-only, --apply with same UUIDs, validation, idempotency."""
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import uuid

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from database.base import Base
import models  # noqa: F401
from models.client_tax_profile import ClientTaxProfile
from models.customer import Customer
from models.finance import FinanceSettings
from models.invoice_series import InvoiceSeries
from models.tax_config import TaxConfigEntry, TaxConfigRevision, TaxPackApplication
from models.tax_registration import OrgTaxRegistration
from services.tax_setup_copy import copy_tax_setup

ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2aa9")
CLIENT_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2cc1")
REG_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2dd1")
ENTRY_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2ee1")
REV_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2ff1")
PACK_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2aa2")
INV_SERIES_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2bb2")
LEAD_SERIES_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2cc2")
QUOTE_SERIES_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2dd2")


def _make_source(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'revenue.db'}")
    now = datetime.now(timezone.utc).isoformat()
    with engine.begin() as conn:
        conn.exec_driver_sql("""
            CREATE TABLE org_tax_registrations (
                id TEXT PRIMARY KEY, organization_id TEXT, regime_code TEXT, registration_no TEXT,
                legal_name TEXT, trade_name TEXT, jurisdiction_code TEXT, registration_type TEXT,
                address TEXT, lut_number TEXT, lut_valid_from TEXT, lut_valid_to TEXT,
                is_default INTEGER, valid_from TEXT, valid_to TEXT, status TEXT, created_at TEXT, version INTEGER
            )
        """)
        conn.exec_driver_sql(
            "INSERT INTO org_tax_registrations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(REG_ID), str(ORG_ID), "IN-GST", "29AABCF9876L1Z5", "Fillip Pvt Ltd", None, "29",
             "regular", json.dumps({"city": "Bengaluru"}), None, None, None, 1, None, None, "active", now, 2),
        )
        conn.exec_driver_sql("""
            CREATE TABLE tax_config_entries (
                id TEXT PRIMARY KEY, organization_id TEXT, kind TEXT, code TEXT, effective_from TEXT,
                effective_to TEXT, data TEXT, origin TEXT, locally_modified INTEGER,
                created_by TEXT, created_at TEXT, updated_at TEXT, version INTEGER
            )
        """)
        conn.exec_driver_sql(
            "INSERT INTO tax_config_entries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(ENTRY_ID), str(ORG_ID), "rate", "GST_18", "2017-07-01", None,
             json.dumps({"percent": "18"}), "pack:in_gst@1", 0, None, now, now, 1),
        )
        conn.exec_driver_sql("""
            CREATE TABLE tax_config_revisions (
                id TEXT PRIMARY KEY, organization_id TEXT, revision INTEGER, source TEXT,
                summary TEXT, changed_by TEXT, changed_at TEXT
            )
        """)
        conn.exec_driver_sql(
            "INSERT INTO tax_config_revisions VALUES (?,?,?,?,?,?,?)",
            (str(REV_ID), str(ORG_ID), 1, "pack", "Applied in_gst@1", None, now),
        )
        conn.exec_driver_sql("""
            CREATE TABLE tax_pack_applications (
                id TEXT PRIMARY KEY, organization_id TEXT, pack_code TEXT, pack_version INTEGER,
                revision INTEGER, summary TEXT, applied_by TEXT, applied_at TEXT
            )
        """)
        conn.exec_driver_sql(
            "INSERT INTO tax_pack_applications VALUES (?,?,?,?,?,?,?,?)",
            (str(PACK_ID), str(ORG_ID), "in_gst", 1, 1, json.dumps({"added": 1}), None, now),
        )
        conn.exec_driver_sql("""
            CREATE TABLE client_tax_profiles (
                client_id TEXT PRIMARY KEY, organization_id TEXT, registration_type TEXT, registration_no TEXT,
                place_of_supply TEXT, country TEXT, tds_section_code TEXT, lower_deduction_certificates TEXT,
                version INTEGER, updated_by TEXT, updated_at TEXT
            )
        """)
        conn.exec_driver_sql(
            "INSERT INTO client_tax_profiles VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (str(CLIENT_ID), str(ORG_ID), "registered", "27AABCF9876L1Z9", "27", "IN", "194J", "[]", 1, None, now),
        )
        conn.exec_driver_sql("""
            CREATE TABLE finance_settings (
                organization_id TEXT PRIMARY KEY, invoice_requires_schedule INTEGER,
                credit_note_deadline_mode TEXT, collections_on_net INTEGER, default_payment_terms_days INTEGER,
                default_tax_category TEXT, deductee_type TEXT, updated_by TEXT
            )
        """)
        conn.exec_driver_sql(
            "INSERT INTO finance_settings VALUES (?,?,?,?,?,?,?,?)",
            (str(ORG_ID), 0, "warn_with_reason", 0, 30, "SVC_18", "company", None),
        )
        conn.exec_driver_sql("""
            CREATE TABLE invoice_series (
                id TEXT PRIMARY KEY, organization_id TEXT, fin_registration_id TEXT, scope_key TEXT,
                doc_type TEXT, prefix TEXT, fiscal_year TEXT, format TEXT, next_number INTEGER
            )
        """)
        conn.exec_driver_sql(
            "INSERT INTO invoice_series VALUES (?,?,?,?,?,?,?,?,?)",
            (str(INV_SERIES_ID), str(ORG_ID), str(REG_ID), str(REG_ID), "tax_invoice", "INV", "2026-27", None, 4),
        )
        conn.exec_driver_sql(
            "INSERT INTO invoice_series VALUES (?,?,?,?,?,?,?,?,?)",
            (str(LEAD_SERIES_ID), str(ORG_ID), None, "organization", "lead", "LD", "all", None, 9),
        )
        conn.exec_driver_sql(
            "INSERT INTO invoice_series VALUES (?,?,?,?,?,?,?,?,?)",
            (str(QUOTE_SERIES_ID), str(ORG_ID), None, "organization", "quotation", "QT", "2026", None, 5),
        )
    return engine


def _make_target(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'finance.db'}")
    Base.metadata.create_all(engine)
    return engine


def test_refuses_to_write_when_customer_copy_is_missing(tmp_path):
    source, target = _make_source(tmp_path), _make_target(tmp_path)
    report = copy_tax_setup(source, target, apply=True)
    assert not report.ok
    assert any(str(CLIENT_ID) in err for err in report.errors)
    with Session(target) as session:
        assert session.scalars(select(OrgTaxRegistration)).all() == []
        assert session.scalars(select(InvoiceSeries)).all() == []
    source.dispose()
    target.dispose()


def test_report_only_then_apply_then_repeat_is_idempotent(tmp_path):
    source, target = _make_source(tmp_path), _make_target(tmp_path)
    with Session(target) as session:
        session.add(Customer(id=CLIENT_ID, organization_id=ORG_ID, code="C-1", name="Acme"))
        session.add(FinanceSettings(organization_id=ORG_ID, expense_approval_threshold=Decimal("5000.00"), default_currency="INR"))
        session.commit()

    # 1. Default report-only mode writes nothing.
    dry = copy_tax_setup(source, target, apply=False)
    assert dry.ok
    assert {c.table: c.to_copy for c in dry.counts} == {
        "org_tax_registrations": 1,
        "tax_config_entries": 1,
        "tax_config_revisions": 1,
        "tax_pack_applications": 1,
        "client_tax_profiles": 1,
        "finance_settings": 1,
        "invoice_series": 1,  # lead & quotation skipped
    }
    with Session(target) as session:
        assert session.scalars(select(OrgTaxRegistration)).all() == []

    # 2. --apply copies everything with matching UUIDs and preserves Money's own settings columns.
    applied = copy_tax_setup(source, target, apply=True)
    assert applied.ok
    assert {c.table: c.copied for c in applied.counts} == {
        "org_tax_registrations": 1,
        "tax_config_entries": 1,
        "tax_config_revisions": 1,
        "tax_pack_applications": 1,
        "client_tax_profiles": 1,
        "finance_settings": 1,
        "invoice_series": 1,
    }
    with Session(target) as session:
        assert session.get(OrgTaxRegistration, REG_ID).legal_name == "Fillip Pvt Ltd"
        assert session.get(TaxConfigEntry, ENTRY_ID).effective_from == date(2017, 7, 1)
        assert session.get(TaxConfigRevision, REV_ID).revision == 1
        assert session.get(TaxPackApplication, PACK_ID).pack_code == "in_gst"
        assert session.get(ClientTaxProfile, CLIENT_ID).tds_section_code == "194J"
        settings = session.get(FinanceSettings, ORG_ID)
        assert settings.expense_approval_threshold == Decimal("5000.00")  # preserved
        assert settings.default_payment_terms_days == 30
        assert settings.credit_note_deadline_mode == "warn_with_reason"
        assert settings.invoice_requires_schedule is False
        assert [s.id for s in session.scalars(select(InvoiceSeries))] == [INV_SERIES_ID]

    # 3. Re-running skips every row.
    again = copy_tax_setup(source, target, apply=True)
    assert again.ok
    assert all(c.to_copy == 0 and c.copied == 0 for c in again.counts)
    source.dispose()
    target.dispose()
