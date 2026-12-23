"""
Copy Assets `vendors` and Revenue `service_providers` into Money's `vendors` table with the same ids
(Money plan step 4.3).

Report-only by default: classifies every source row as `new`, `same` (already present with the same
id) or `clash` (same name or GSTIN with a different id). With `apply=True`, writes only `new` rows
in one transaction; clashes are reported and never overwritten.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
from typing import Optional
import uuid

from sqlalchemy import Engine, MetaData, Table, select

from models.outbox import Outbox
from models.vendor import Vendor
from services.outbox_worker import VENDOR_ASSETS_UPSERT, VENDOR_REVENUE_UPSERT


@dataclass(frozen=True)
class VendorCopyItem:
    source: str  # "assets" | "revenue"
    source_id: str
    organization_id: str
    name: str
    action: str  # "new" | "same" | "clash"
    reason: str = ""
    code: Optional[str] = None


@dataclass
class VendorCopyReport:
    items: list[VendorCopyItem] = field(default_factory=list)
    copied: int = 0

    @property
    def clashes(self) -> list[VendorCopyItem]:
        return [item for item in self.items if item.action == "clash"]

    @property
    def new_count(self) -> int:
        return sum(1 for item in self.items if item.action == "new")

    @property
    def same_count(self) -> int:
        return sum(1 for item in self.items if item.action == "same")


def _norm_id(value) -> str:
    return str(value)


def _norm_uuid(value) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def _norm_text(value) -> Optional[str]:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def _state_from_gstin(gstin: Optional[str]) -> Optional[str]:
    if gstin and len(gstin) >= 2 and gstin[:2].isdigit():
        return gstin[:2]
    return None


def _pan_from_gstin(gstin: Optional[str]) -> Optional[str]:
    if gstin and len(gstin) >= 12 and re.match(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]", gstin):
        return gstin[2:12]
    return None


def _read_table(engine: Optional[Engine], table_name: str, organization_id: Optional[uuid.UUID]) -> list[dict]:
    if engine is None:
        return []
    meta = MetaData()
    table = Table(table_name, meta, autoload_with=engine)
    query = select(table)
    if organization_id is not None and "organization_id" in table.c:
        # Compare both UUID and str representations cleanly across SQLite/MySQL
        query = query.where(table.c.organization_id == organization_id)
    with engine.connect() as conn:
        return [dict(row._mapping) for row in conn.execute(query).all()]


def _next_code(used_codes: dict[str, set[str]], org_key: str) -> str:
    codes = used_codes.setdefault(org_key, set())
    n = 1
    while True:
        candidate = f"VND-{n:04d}"
        if candidate.lower() not in codes:
            codes.add(candidate.lower())
            return candidate
        n += 1


def copy_vendors(
    target_engine: Engine,
    *,
    assets_engine: Optional[Engine] = None,
    revenue_engine: Optional[Engine] = None,
    organization_id: Optional[uuid.UUID] = None,
    apply: bool = False,
) -> VendorCopyReport:
    report = VendorCopyReport()
    existing_rows = _read_table(target_engine, "vendors", organization_id)

    seen_ids: set[str] = set()
    seen_names: dict[str, dict[str, str]] = {}   # org -> lower(name) -> id
    seen_gstins: dict[str, dict[str, str]] = {}  # org -> upper(gstin) -> id
    used_codes: dict[str, set[str]] = {}

    for row in existing_rows:
        oid = _norm_id(row["organization_id"])
        vid = _norm_id(row["id"])
        seen_ids.add(vid)
        name = _norm_text(row.get("name"))
        if name:
            seen_names.setdefault(oid, {})[name.lower()] = vid
        gstin = _norm_text(row.get("gstin"))
        if gstin:
            seen_gstins.setdefault(oid, {})[gstin.upper()] = vid
        code = _norm_text(row.get("code"))
        if code:
            used_codes.setdefault(oid, set()).add(code.lower())

    to_insert: list[dict] = []
    now = datetime.now(timezone.utc)

    sources = [
        ("assets", _read_table(assets_engine, "vendors", organization_id)),
        ("revenue", _read_table(revenue_engine, "service_providers", organization_id)),
    ]

    for source_name, rows in sources:
        for row in rows:
            oid = _norm_id(row["organization_id"])
            sid = _norm_id(row["id"])
            name = _norm_text(row.get("name")) or sid
            gstin = (_norm_text(row.get("gstin")) or "").upper() or None

            if sid in seen_ids:
                report.items.append(VendorCopyItem(source_name, sid, oid, name, "same", "already exists with same id"))
                continue

            name_owner = seen_names.get(oid, {}).get(name.lower())
            if name_owner is not None and name_owner != sid:
                report.items.append(VendorCopyItem(
                    source_name, sid, oid, name, "clash", f"same name as {name_owner}"
                ))
                continue

            if gstin:
                gstin_owner = seen_gstins.get(oid, {}).get(gstin)
                if gstin_owner is not None and gstin_owner != sid:
                    report.items.append(VendorCopyItem(
                        source_name, sid, oid, name, "clash", f"same GSTIN {gstin} as {gstin_owner}"
                    ))
                    continue

            code = _norm_text(row.get("code"))
            if not code or code.lower() in used_codes.get(oid, set()):
                code = _next_code(used_codes, oid)
            else:
                used_codes.setdefault(oid, set()).add(code.lower())

            seen_ids.add(sid)
            seen_names.setdefault(oid, {})[name.lower()] = sid
            if gstin:
                seen_gstins.setdefault(oid, {})[gstin] = sid

            to_insert.append({
                "id": _norm_uuid(row["id"]),
                "organization_id": _norm_uuid(row["organization_id"]),
                "code": code,
                "name": name,
                "vendor_type": _norm_text(row.get("vendor_type")) or ("service_provider" if source_name == "revenue" else "supplier"),
                "gstin": gstin,
                "state_code": _state_from_gstin(gstin),
                "pan": _pan_from_gstin(gstin),
                "has_pan": True,
                "is_msme": False,
                "contact_name": _norm_text(row.get("contact_name")),
                "email": _norm_text(row.get("email")),
                "phone": _norm_text(row.get("phone")),
                "website": _norm_text(row.get("website")),
                "notes": _norm_text(row.get("notes")),
                "status": _norm_text(row.get("status")) or "active",
                "version": max(1, int(row.get("version") or 1)),
                "created_at": now,
                "updated_at": now,
            })
            report.items.append(VendorCopyItem(source_name, sid, oid, name, "new", code=code))

    if apply and to_insert:
        outbox_rows: list[dict] = []
        for row in to_insert:
            # Queue both copies in the same transaction so an Assets vendor reaches Revenue and vice versa (R4.7).
            outbox_rows.append({
                "id": uuid.uuid4(),
                "organization_id": row["organization_id"],
                "event_type": VENDOR_ASSETS_UPSERT,
                "aggregate_type": "vendor",
                "aggregate_id": row["id"],
                "payload": {
                    "id": str(row["id"]),
                    "organization_id": str(row["organization_id"]),
                    "code": row["code"],
                    "name": row["name"],
                    "vendor_type": row["vendor_type"],
                    "gstin": row["gstin"],
                    "status": row["status"],
                    "version": row["version"],
                },
                "attempts": 0,
                "created_at": now,
            })
            outbox_rows.append({
                "id": uuid.uuid4(),
                "organization_id": row["organization_id"],
                "event_type": VENDOR_REVENUE_UPSERT,
                "aggregate_type": "vendor",
                "aggregate_id": row["id"],
                "payload": {
                    "id": str(row["id"]),
                    "organization_id": str(row["organization_id"]),
                    "name": row["name"],
                    "contact_name": row["contact_name"],
                    "phone": row["phone"],
                    "email": row["email"],
                    "website": row["website"],
                    "notes": row["notes"],
                    "version": row["version"],
                },
                "attempts": 0,
                "created_at": now,
            })
        with target_engine.begin() as conn:
            conn.execute(Vendor.__table__.insert(), to_insert)
            conn.execute(Outbox.__table__.insert(), outbox_rows)
        report.copied = len(to_insert)

    return report
