"""
Copy tax setup and billing settings from Revenue's database into Money (Money plan phase 2, P2-h).

Reads Revenue tables via plain SQL so Money never imports Revenue models:
- org_tax_registrations
- tax_config_entries, tax_config_revisions, tax_pack_applications
- client_tax_profiles (checks each customer exists in Money's `customers` table first)
- finance_settings (Money-side billing columns only; preserves Money's own expense/currency/account fields)
- invoice_series rows for billing doc types (skips Revenue's lead, quotation and market_segment series)

Safe to repeat: rows whose UUID (or unique key) already exists in Money are skipped.
Checks every row before writing; with `apply=True`, writes everything in a single transaction.
"""
from dataclasses import dataclass, field
from datetime import date, datetime
import json
from typing import Any, Optional
import uuid

from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from models.client_tax_profile import ClientTaxProfile
from models.customer import Customer
from models.finance import FinanceSettings
from models.invoice_series import InvoiceSeries
from models.tax_config import TaxConfigEntry, TaxConfigRevision, TaxPackApplication
from models.tax_registration import OrgTaxRegistration

CRM_SERIES_DOC_TYPES = ("lead", "quotation", "market_segment")
MONEY_SETTINGS_FIELDS = (
    "invoice_requires_schedule",
    "credit_note_deadline_mode",
    "collections_on_net",
    "default_payment_terms_days",
    "default_tax_category",
    "deductee_type",
)


@dataclass
class CopyCounts:
    table: str
    source: int = 0
    to_copy: int = 0
    skipped: int = 0
    copied: int = 0


@dataclass
class CopyReport:
    applied: bool
    counts: list[CopyCounts] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _as_uuid(value: Any) -> Optional[uuid.UUID]:
    if value is None:
        return None
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def _as_date(value: Any) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])


def _as_datetime(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _as_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        return json.loads(value)
    return value


def _fetch_rows(source_engine: Engine, table: str, columns: tuple[str, ...], org_id: Optional[uuid.UUID]) -> list[dict[str, Any]]:
    col_sql = ", ".join(columns)
    sql = f"SELECT {col_sql} FROM {table}"
    params: dict[str, Any] = {}
    if org_id is not None:
        sql += " WHERE organization_id = :org_id"
        params["org_id"] = str(org_id)
    with source_engine.connect() as conn:
        return [dict(row._mapping) for row in conn.execute(text(sql), params)]


def copy_tax_setup(
    source_engine: Engine,
    target_engine: Engine,
    *,
    organization_id: Optional[uuid.UUID] = None,
    apply: bool = False,
) -> CopyReport:
    """Inspect source tables against target Money tables, validate all rows, and optionally apply in one transaction."""
    report = CopyReport(applied=apply)

    reg_rows = _fetch_rows(
        source_engine,
        "org_tax_registrations",
        (
            "id", "organization_id", "regime_code", "registration_no", "legal_name", "trade_name",
            "jurisdiction_code", "registration_type", "address", "lut_number", "lut_valid_from",
            "lut_valid_to", "is_default", "valid_from", "valid_to", "status", "created_at", "version",
        ),
        organization_id,
    )
    entry_rows = _fetch_rows(
        source_engine,
        "tax_config_entries",
        (
            "id", "organization_id", "kind", "code", "effective_from", "effective_to", "data",
            "origin", "locally_modified", "created_by", "created_at", "updated_at", "version",
        ),
        organization_id,
    )
    rev_rows = _fetch_rows(
        source_engine,
        "tax_config_revisions",
        ("id", "organization_id", "revision", "source", "summary", "changed_by", "changed_at"),
        organization_id,
    )
    pack_rows = _fetch_rows(
        source_engine,
        "tax_pack_applications",
        ("id", "organization_id", "pack_code", "pack_version", "revision", "summary", "applied_by", "applied_at"),
        organization_id,
    )
    profile_rows = _fetch_rows(
        source_engine,
        "client_tax_profiles",
        (
            "client_id", "organization_id", "registration_type", "registration_no", "place_of_supply",
            "country", "tds_section_code", "lower_deduction_certificates", "version", "updated_by", "updated_at",
        ),
        organization_id,
    )
    settings_rows = _fetch_rows(
        source_engine,
        "finance_settings",
        ("organization_id", *MONEY_SETTINGS_FIELDS, "updated_by"),
        organization_id,
    )
    series_rows = [
        row for row in _fetch_rows(
            source_engine,
            "invoice_series",
            ("id", "organization_id", "fin_registration_id", "scope_key", "doc_type", "prefix", "fiscal_year", "format", "next_number"),
            organization_id,
        )
        if row["doc_type"] not in CRM_SERIES_DOC_TYPES
    ]

    with Session(target_engine) as session:
        # 1. Existing IDs and unique keys in Money
        reg_ids = set(session.scalars(select(OrgTaxRegistration.id)))
        reg_keys = set(session.execute(select(OrgTaxRegistration.organization_id, OrgTaxRegistration.regime_code, OrgTaxRegistration.registration_no)))

        entry_ids = set(session.scalars(select(TaxConfigEntry.id)))
        entry_keys = set(session.execute(select(TaxConfigEntry.organization_id, TaxConfigEntry.kind, TaxConfigEntry.code, TaxConfigEntry.effective_from)))

        rev_ids = set(session.scalars(select(TaxConfigRevision.id)))
        rev_keys = set(session.execute(select(TaxConfigRevision.organization_id, TaxConfigRevision.revision)))

        pack_ids = set(session.scalars(select(TaxPackApplication.id)))

        profile_ids = set(session.scalars(select(ClientTaxProfile.client_id)))
        known_customers = set(session.scalars(select(Customer.id)))

        settings_by_org = {row.organization_id: row for row in session.scalars(select(FinanceSettings))}

        series_ids = set(session.scalars(select(InvoiceSeries.id)))
        series_keys = set(session.execute(select(InvoiceSeries.organization_id, InvoiceSeries.scope_key, InvoiceSeries.doc_type, InvoiceSeries.fiscal_year)))

        # 2. Validate & plan every table before writing anything
        new_regs: list[OrgTaxRegistration] = []
        c_reg = CopyCounts("org_tax_registrations", source=len(reg_rows))
        for r in reg_rows:
            rid, oid = _as_uuid(r["id"]), _as_uuid(r["organization_id"])
            if rid in reg_ids or (oid, r["regime_code"], r["registration_no"]) in reg_keys:
                c_reg.skipped += 1
                continue
            new_regs.append(OrgTaxRegistration(
                id=rid, organization_id=oid, regime_code=r["regime_code"], registration_no=r["registration_no"],
                legal_name=r["legal_name"], trade_name=r["trade_name"], jurisdiction_code=r["jurisdiction_code"],
                registration_type=r["registration_type"], address=_as_json(r["address"], None),
                lut_number=r["lut_number"], lut_valid_from=_as_date(r["lut_valid_from"]), lut_valid_to=_as_date(r["lut_valid_to"]),
                is_default=bool(r["is_default"]), valid_from=_as_date(r["valid_from"]), valid_to=_as_date(r["valid_to"]),
                status=r["status"], created_at=_as_datetime(r["created_at"]), version=int(r["version"] or 1),
            ))
        c_reg.to_copy = len(new_regs)

        new_entries: list[TaxConfigEntry] = []
        c_entry = CopyCounts("tax_config_entries", source=len(entry_rows))
        for r in entry_rows:
            eid, oid = _as_uuid(r["id"]), _as_uuid(r["organization_id"])
            eff_from = _as_date(r["effective_from"])
            if eid in entry_ids or (oid, r["kind"], r["code"], eff_from) in entry_keys:
                c_entry.skipped += 1
                continue
            new_entries.append(TaxConfigEntry(
                id=eid, organization_id=oid, kind=r["kind"], code=r["code"], effective_from=eff_from,
                effective_to=_as_date(r["effective_to"]), data=_as_json(r["data"], {}), origin=r["origin"],
                locally_modified=bool(r["locally_modified"]), created_by=_as_uuid(r["created_by"]),
                created_at=_as_datetime(r["created_at"]), updated_at=_as_datetime(r["updated_at"]),
                version=int(r["version"] or 1),
            ))
        c_entry.to_copy = len(new_entries)

        new_revs: list[TaxConfigRevision] = []
        c_rev = CopyCounts("tax_config_revisions", source=len(rev_rows))
        for r in rev_rows:
            rid, oid = _as_uuid(r["id"]), _as_uuid(r["organization_id"])
            if rid in rev_ids or (oid, int(r["revision"])) in rev_keys:
                c_rev.skipped += 1
                continue
            new_revs.append(TaxConfigRevision(
                id=rid, organization_id=oid, revision=int(r["revision"]), source=r["source"], summary=r["summary"],
                changed_by=_as_uuid(r["changed_by"]), changed_at=_as_datetime(r["changed_at"]),
            ))
        c_rev.to_copy = len(new_revs)

        new_packs: list[TaxPackApplication] = []
        c_pack = CopyCounts("tax_pack_applications", source=len(pack_rows))
        for r in pack_rows:
            pid, oid = _as_uuid(r["id"]), _as_uuid(r["organization_id"])
            if pid in pack_ids:
                c_pack.skipped += 1
                continue
            new_packs.append(TaxPackApplication(
                id=pid, organization_id=oid, pack_code=r["pack_code"], pack_version=int(r["pack_version"]),
                revision=int(r["revision"]), summary=_as_json(r["summary"], {}),
                applied_by=_as_uuid(r["applied_by"]), applied_at=_as_datetime(r["applied_at"]),
            ))
        c_pack.to_copy = len(new_packs)

        new_profiles: list[ClientTaxProfile] = []
        c_prof = CopyCounts("client_tax_profiles", source=len(profile_rows))
        for r in profile_rows:
            cid, oid = _as_uuid(r["client_id"]), _as_uuid(r["organization_id"])
            if cid in profile_ids:
                c_prof.skipped += 1
                continue
            if cid not in known_customers:
                report.errors.append(
                    f"client_tax_profiles: client {cid} (org {oid}) is missing from Money's customers table; sync customers first."
                )
                continue
            new_profiles.append(ClientTaxProfile(
                client_id=cid, organization_id=oid, registration_type=r["registration_type"],
                registration_no=r["registration_no"], place_of_supply=r["place_of_supply"], country=r["country"],
                tds_section_code=r["tds_section_code"],
                lower_deduction_certificates=_as_json(r["lower_deduction_certificates"], []),
                version=int(r["version"] or 1), updated_by=_as_uuid(r["updated_by"]),
                updated_at=_as_datetime(r["updated_at"]),
            ))
        c_prof.to_copy = len(new_profiles)

        settings_updates: list[tuple[uuid.UUID, dict[str, Any], Optional[uuid.UUID]]] = []
        c_set = CopyCounts("finance_settings", source=len(settings_rows))
        for r in settings_rows:
            oid = _as_uuid(r["organization_id"])
            desired = {
                "invoice_requires_schedule": bool(r["invoice_requires_schedule"]),
                "credit_note_deadline_mode": r["credit_note_deadline_mode"],
                "collections_on_net": bool(r["collections_on_net"]),
                "default_payment_terms_days": int(r["default_payment_terms_days"]),
                "default_tax_category": r["default_tax_category"],
                "deductee_type": r["deductee_type"],
            }
            existing = settings_by_org.get(oid)
            if existing is not None and all(getattr(existing, k) == v for k, v in desired.items()):
                c_set.skipped += 1
                continue
            settings_updates.append((oid, desired, _as_uuid(r["updated_by"])))
        c_set.to_copy = len(settings_updates)

        new_series: list[InvoiceSeries] = []
        c_ser = CopyCounts("invoice_series", source=len(series_rows))
        for r in series_rows:
            sid, oid = _as_uuid(r["id"]), _as_uuid(r["organization_id"])
            if sid in series_ids or (oid, r["scope_key"], r["doc_type"], r["fiscal_year"]) in series_keys:
                c_ser.skipped += 1
                continue
            new_series.append(InvoiceSeries(
                id=sid, organization_id=oid, fin_registration_id=_as_uuid(r["fin_registration_id"]),
                scope_key=r["scope_key"], doc_type=r["doc_type"], prefix=r["prefix"],
                fiscal_year=r["fiscal_year"], format=r["format"], next_number=int(r["next_number"] or 1),
            ))
        c_ser.to_copy = len(new_series)

        report.counts = [c_reg, c_entry, c_rev, c_pack, c_prof, c_set, c_ser]

        if not apply or report.errors:
            return report

        # 3. Single transaction write
        session.add_all(new_regs)
        session.add_all(new_entries)
        session.add_all(new_revs)
        session.add_all(new_packs)
        session.add_all(new_profiles)
        session.add_all(new_series)
        for oid, desired, updated_by in settings_updates:
            existing = settings_by_org.get(oid)
            if existing is None:
                session.add(FinanceSettings(organization_id=oid, updated_by=updated_by, **desired))
            else:
                for field_name, value in desired.items():
                    setattr(existing, field_name, value)
                existing.version += 1
                if updated_by is not None:
                    existing.updated_by = updated_by
        session.commit()

        for counts in report.counts:
            counts.copied = counts.to_copy

    return report
