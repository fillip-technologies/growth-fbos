from datetime import date
from decimal import Decimal
import json
import sys
import uuid
from pathlib import Path
from typing import AsyncGenerator, Iterable, Iterator, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from fastapi import Header

from database.session import get_db_session
from dependencies import get_actor, get_control_client, get_delivery_client, get_documents_client, get_identity_client
from exceptions import DeleteIncompleteError, DeliveryServiceUnavailableError, FinanceServiceUnavailableError
from finance.errors import TaxConfigError
from finance.money import ZERO, as_float, to_decimal
from tests.fakes.packs import load_packs
from tests.fakes.tax.context import CustomerParty, LineInput, SupplierParty, TaxContext
from tests.fakes.tax.engine import calculate
from finance.tax.registrations import gstin_check_character, jurisdiction_from_registration
from finance.tax.snapshot import ConfigSnapshot
from main import app
from models import Base
from schemas.deletion import ImpactRow, InternalSubjectImpact
from services import finance_client
from services.delivery_client import CallTasks, Completion, TaskRef
from services.documents_client import SubjectRef
from services.finance_client import InvoiceFacts, JourneyBilling, JourneyPayment, SearchHit, TaxAnswer
from services.identity_client import Actor, Person
from services.import_status import ImportFacts
from services.subject_cleanup_client import CleanupImpact

TEST_ORG_ID = uuid.UUID("0191f3a2-0011-7011-8077-0000001b2aa9")
TEST_USER_ID = uuid.UUID("0191f3a2-0015-7015-8093-000000218f0d")
APPROVER_USER_ID = uuid.UUID("0191f3a2-0015-7015-8093-0000000a9900")
AS_APPROVER = {"X-Test-User-Id": str(APPROVER_USER_ID)}


def valid_gstin(state_code: str, pan: str = "AABCF9876L") -> str:
    """A GSTIN with a correct check character, for a state."""
    first_fourteen = f"{state_code}{pan}1Z"
    return first_fourteen + gstin_check_character(first_fourteen)


# The test organization is registered for GST in Karnataka (state code 29).
TEST_SUPPLIER_GSTIN = valid_gstin("29")


class FakeDocuments:
    """Stands in for the documents service: holds documents tests put there."""

    def __init__(self) -> None:
        self.documents: dict[str, dict] = {}
        self.copied: list[tuple[SubjectRef, SubjectRef, Optional[str]]] = []
        self.excluded: list[list[uuid.UUID]] = []

    def add_linked(self, subject_type: str, subject_id: str) -> str:
        document_id = str(uuid.uuid4())
        self.documents[document_id] = {
            "id": document_id,
            "links": [{"subject": {"type": subject_type, "id": subject_id}, "link_role": "signed_copy"}],
        }
        return document_id

    async def copy_links(
        self, authorization, organization_id, source, target, target_label=None, exclude_document_ids=(),
    ) -> int:
        self.copied.append((source, target, target_label))
        self.excluded.append(list(exclude_document_ids))
        copied = 0
        for doc in self.documents.values():
            links = doc["links"]
            if uuid.UUID(doc["id"]) in set(exclude_document_ids):
                continue
            if any(link["subject"] == source.as_json() for link in links) and not any(
                link["subject"] == target.as_json() for link in links
            ):
                links.append({"subject": target.as_json()})
                copied += 1
        return copied

    async def find_document(self, authorization, organization_id, document_id):
        return self.documents.get(str(document_id))

    # Files revenue generates (proposal and quotation PDFs): kept with their bytes per version.
    async def store_file(
        self, authorization, organization_id, subject, file_name, content, title,
        mime_type="application/pdf", category_code="quotation", document_id=None, change_note=None,
    ) -> dict:
        doc = self.documents.get(str(document_id)) if document_id else None
        if doc is None:
            doc = {"id": str(uuid.uuid4()), "title": title, "links": [{"subject": subject.as_json()}], "versions": {}}
            self.documents[doc["id"]] = doc
        version_no = len(doc["versions"]) + 1
        doc["versions"][version_no] = content
        doc["current_version"] = {
            "version_no": version_no, "file_name": file_name, "mime_type": mime_type, "size_bytes": len(content),
        }
        return doc

    async def list_for_subject(self, authorization, organization_id, subject) -> list[dict]:
        return [
            doc for doc in self.documents.values()
            if doc.get("current_version") and any(link["subject"] == subject.as_json() for link in doc["links"])
        ]

    async def download(self, authorization, organization_id, document_id, version_no, timeout) -> bytes:
        return self.documents[str(document_id)]["versions"][version_no]


@pytest.fixture
def fake_documents() -> FakeDocuments:
    return FakeDocuments()


class FakeDelivery:
    """
    Stands in for delivery's /internal/tasks: records what it was asked and answers with a
    task (done when finished), plus the follow-up when one was asked for. `refusal` makes it
    raise that error instead, as delivery refusing (or being down) would.
    """

    def __init__(self) -> None:
        self.recorded: list[dict] = []
        self.completed: list[dict] = []
        self.refusal: Optional[Exception] = None
        # contract id -> the projects made from it (ad spend billed on the contract, B4)
        self.contract_projects: dict[uuid.UUID, list[uuid.UUID]] = {}
        # What Delivery says about its project and team imports (the file record reads it); `imports_down` = unreachable.
        self.imports: dict[uuid.UUID, ImportFacts] = {}
        self.imports_down = False

    def add_import(self, import_id: uuid.UUID, kind: str = "projects", status: str = "checking", total_rows: int = 1, **counts) -> ImportFacts:
        facts = ImportFacts(
            id=import_id, kind=kind, status=status, total_rows=total_rows, checked_rows=counts.pop("checked_rows", total_rows),
            error_rows=counts.pop("error_rows", 0), created=counts.pop("created", 0), updated=counts.pop("updated", 0),
            skipped=counts.pop("skipped", 0), failure=counts.pop("failure", None),
        )
        self.imports[import_id] = facts
        return facts

    async def project_import_statuses(self, organization_id, ids) -> dict[uuid.UUID, ImportFacts]:
        if self.imports_down:
            raise DeliveryServiceUnavailableError()
        return {i: self.imports[i] for i in ids if i in self.imports}

    async def contract_project_ids(self, organization_id, contract_id) -> list[uuid.UUID]:
        if self.refusal is not None:
            raise self.refusal
        return list(self.contract_projects.get(uuid.UUID(str(contract_id)), []))

    def _answer(self, title: str, completion: Optional[Completion], task_id: Optional[uuid.UUID] = None) -> CallTasks:
        if self.refusal is not None:
            raise self.refusal
        task = TaskRef(id=task_id or uuid.uuid4(), code="TSK-1", title=title, status="done" if completion else "assigned")
        follow_up = None
        if completion and completion.follow_up_at:
            follow_up = TaskRef(id=uuid.uuid4(), code="TSK-2", title=completion.follow_up_title or "Follow up", status="assigned")
        return CallTasks(task=task, follow_up_task=follow_up)

    async def record_task(self, authorization, organization_id, subject, title, completion=None, due_at=None, task_type_code="call"):
        self.recorded.append({"subject": subject, "title": title, "completion": completion, "due_at": due_at, "task_type_code": task_type_code})
        return self._answer(title, completion)

    async def complete_task(self, authorization, organization_id, task_id, subject, completion):
        self.completed.append({"task_id": task_id, "subject": subject, "completion": completion})
        return self._answer("Planned call", completion, task_id)

    async def end_contract_work(self, organization_id, contract_id, end_date) -> None:
        """A retainer ended (B7): recorded; `refusal` makes it fail as Delivery being down would."""
        if self.refusal is not None:
            raise self.refusal
        if not hasattr(self, "work_ends"):
            self.work_ends = []
        self.work_ends.append({"contract_id": contract_id, "end_date": end_date})

    async def sync_subject_recurring_rules(
        self,
        organization_id,
        *,
        subject_type,
        subject_id,
        target_status,
        actor_user_id=None,
        owner_user_id=None,
        owning_unit_id=None,
        items=None,
        starts_at=None,
        ends_at=None,
    ) -> list[str]:
        if not hasattr(self, "recurring_syncs"):
            self.recurring_syncs = []
        self.recurring_syncs.append(
            {
                "organization_id": organization_id,
                "subject_type": subject_type,
                "subject_id": subject_id,
                "target_status": target_status,
                "items": list(items or []),
            }
        )
        if target_status == "ended":
            return []
        return [
            str(uuid.uuid5(uuid.NAMESPACE_OID, f"{subject_id}:{item['code']}"))
            for item in (items or [])
        ]


@pytest.fixture
def fake_delivery() -> FakeDelivery:
    return FakeDelivery()


class FakeIdentity:
    """
    Stands in for identity's people lookup: who may take leads. By default anyone asked about
    may; a test that needs a refusal names the only people who may (`allowed`).
    """

    def __init__(self) -> None:
        self.allowed: Optional[dict[uuid.UUID, str]] = None
        self.asked: list[tuple[str, Optional[uuid.UUID]]] = []
        # Who the lead import finds by email (lower-cased email → person); nobody unless a test names them.
        self.people_with_email: dict[str, Person] = {}
        self.emails_asked: list[list[str]] = []

    async def people_by_email(self, organization_id, emails, permission=None) -> dict[str, Person]:
        self.emails_asked.append(list(emails))
        return {email: person for email, person in self.people_with_email.items() if email in {e.lower() for e in emails}}

    async def people(self, organization_id, permission, user_id=None) -> list[Person]:
        self.asked.append((permission, user_id))
        if self.allowed is None:
            return [Person(id=user_id, name="Someone")] if user_id else [Person(id=TEST_USER_ID, name="Test Admin")]
        return [Person(id=pid, name=name) for pid, name in self.allowed.items() if user_id in (None, pid)]


@pytest.fixture
def fake_identity() -> FakeIdentity:
    return FakeIdentity()


class FakeControl:
    """
    Stands in for control's approvals (C4.4). Every raised request is open; a decision finishes it
    unless `steps_left` says more approvers come first. A test sets `refuse` to have control answer
    with an error (e.g. NOT_ALLOWED_TO_DECIDE), or `down` to have it unreachable.
    """

    def __init__(self) -> None:
        self.raised: list[dict] = []
        self.decisions: list[dict] = []
        self.known: set[uuid.UUID] = set()
        self.steps_left = 0
        self.refuse: Optional[Exception] = None
        self.down = False

    async def raise_request(self, actor, *, subject_type, subject_id, subject_version, request_type, title, context):
        from exceptions import ApprovalsUnavailableError
        from services.control_client import ApprovalState

        if self.down:
            raise ApprovalsUnavailableError()
        request_id = uuid.uuid4()
        self.known.add(request_id)
        self.raised.append({
            "id": request_id, "requester": actor.user_id, "subject_type": subject_type,
            "subject_id": subject_id, "subject_version": subject_version,
            "request_type": request_type, "title": title, "context": context,
        })
        return ApprovalState(id=request_id, status="in_progress")

    async def decide(self, actor, request_id, *, decision, subject_version, comment=None):
        from exceptions import ApprovalsUnavailableError, RevenueServiceError
        from services.control_client import ApprovalState, DecisionOutcome

        if self.down:
            raise ApprovalsUnavailableError()
        if request_id not in self.known:
            raise RevenueServiceError(404, "NOT_FOUND", "Approval request not found")
        if self.refuse is not None:
            raise self.refuse
        self.decisions.append({"request_id": request_id, "actor": actor.user_id, "decision": decision,
                               "subject_version": subject_version, "comment": comment})
        if decision == "approve" and self.steps_left > 0:
            self.steps_left -= 1
            return DecisionOutcome(ApprovalState(request_id, "in_progress"), step_completed=True, request_completed=False)
        status = {"approve": "approved", "reject": "rejected", "request_revision": "revision_required"}[decision]
        return DecisionOutcome(ApprovalState(request_id, status), step_completed=True, request_completed=True)


@pytest.fixture
def fake_control() -> FakeControl:
    return FakeControl()


class FakeSubjectCleanupClient:
    """Stands in for SubjectCleanupClient in revenue tests: records calls and can simulate failures."""

    def __init__(self) -> None:
        self.impact_calls: list[tuple[uuid.UUID, str, uuid.UUID, Optional[tuple[str, ...]]]] = []
        self.delete_calls: list[tuple[uuid.UUID, str, uuid.UUID, Optional[tuple[str, ...]]]] = []
        self.impacts: dict[tuple[str, str, uuid.UUID], InternalSubjectImpact] = {}
        self.unavailable_services: set[str] = set()
        self.fail_on_delete: bool = False
        self.fail_on_delete_services: set[str] = set()

    def add_impact(
        self,
        service: str,
        subject_type: str,
        subject_id: uuid.UUID,
        *,
        deletes: Optional[list[ImpactRow]] = None,
        unlinks: Optional[list[ImpactRow]] = None,
    ) -> None:
        self.impacts[(service, subject_type, subject_id)] = InternalSubjectImpact(
            deletes=deletes or [],
            unlinks=unlinks or [],
        )

    async def get_impact(
        self,
        organization_id: uuid.UUID,
        subject_type: str,
        subject_id: uuid.UUID,
        *,
        services: Optional[list[str]] = None,
    ) -> CleanupImpact:
        return await self.get_impacts_for_subjects(
            organization_id, [(subject_type, subject_id)], services=services
        )

    async def get_impacts_for_subjects(
        self,
        organization_id: uuid.UUID,
        subjects: list[tuple[str, uuid.UUID]],
        *,
        services: Optional[list[str]] = None,
    ) -> CleanupImpact:
        scope = tuple(services) if services is not None else None
        deletes_map: dict[tuple[str, str], int] = {}
        unlinks_map: dict[tuple[str, str], int] = {}
        by_service: dict[str, InternalSubjectImpact] = {}
        unavailable: list[str] = []

        target_services = list(services) if services is not None else [
            "control", "documents", "communication", "management", "assets", "delivery"
        ]
        for stype, sid in subjects:
            self.impact_calls.append((organization_id, stype, sid, scope))
            for svc in target_services:
                if svc in self.unavailable_services:
                    if svc not in unavailable:
                        unavailable.append(svc)
                    continue
                item = self.impacts.get((svc, stype, sid))
                if item is None:
                    continue
                svc_entry = by_service.setdefault(svc, InternalSubjectImpact())
                for row in item.deletes:
                    if row.count > 0:
                        key = (row.kind, row.label)
                        deletes_map[key] = deletes_map.get(key, 0) + row.count
                        svc_entry.deletes.append(row)
                for row in item.unlinks:
                    if row.count > 0:
                        key = (row.kind, row.label)
                        unlinks_map[key] = unlinks_map.get(key, 0) + row.count
                        svc_entry.unlinks.append(row)

        return CleanupImpact(
            deletes=[ImpactRow(kind=k, label=lbl, count=c) for (k, lbl), c in deletes_map.items()],
            unlinks=[ImpactRow(kind=k, label=lbl, count=c) for (k, lbl), c in unlinks_map.items()],
            by_service=by_service,
            unavailable_services=unavailable,
        )

    async def delete_subject(
        self,
        organization_id: uuid.UUID,
        subject_type: str,
        subject_id: uuid.UUID,
        *,
        services: Optional[list[str]] = None,
    ) -> None:
        await self.delete_subjects(organization_id, [(subject_type, subject_id)], services=services)

    async def delete_subjects(
        self,
        organization_id: uuid.UUID,
        subjects: list[tuple[str, uuid.UUID]],
        *,
        services: Optional[list[str]] = None,
    ) -> None:
        scope = tuple(services) if services is not None else None
        for stype, sid in subjects:
            self.delete_calls.append((organization_id, stype, sid, scope))
        if self.fail_on_delete:
            raise DeleteIncompleteError()
        if services is not None and any(svc in self.fail_on_delete_services for svc in services):
            raise DeleteIncompleteError()
        if services is None and self.fail_on_delete_services:
            raise DeleteIncompleteError()


class FakeFinance:
    """Stands in for Money (11_finance) in revenue tests: runs the tax engine on the default packs
    and keeps drafted invoices, payments, customers and record counts in memory."""

    def __init__(self) -> None:
        self.down = False
        self.customers: dict[uuid.UUID, dict] = {}
        self.synced_customers: list[dict] = []
        self.deleted_customers: list[tuple[uuid.UUID, uuid.UUID]] = []
        self.record_counts: dict[uuid.UUID, dict[str, int]] = {}
        self.registrations_by_org: dict[uuid.UUID, list[dict]] = {
            TEST_ORG_ID: [{
                "id": uuid.UUID("0191f3a2-0011-7011-8077-0000001b2cc1"),
                "regime_code": "IN-GST",
                "registration_no": TEST_SUPPLIER_GSTIN,
                "legal_name": "Fillip Test Pvt Ltd",
                "jurisdiction_code": "29",
                "address": {"line1": "MG Road", "city": "Bengaluru", "state": "Karnataka", "postal_code": "560001"},
                "is_default": True,
                "active_today": True,
            }]
        }
        self.invoices: dict[uuid.UUID, dict] = {}
        self.by_schedule_line: dict[tuple[uuid.UUID, uuid.UUID], uuid.UUID] = {}
        self.payments: list[dict] = []
        # What Money says about its payment ("payments") and other cost ("costs") imports.
        self.imports: dict[str, dict[uuid.UUID, ImportFacts]] = {"payments": {}, "costs": {}}
        self.draft_calls: list[dict] = []
        self._packs = load_packs()
        self._seq = 0

    def _check(self) -> None:
        if self.down:
            raise FinanceServiceUnavailableError()

    def _raw_entries(self) -> list[tuple]:
        entries = []
        for code, versions in self._packs.items():
            latest = versions[max(versions)]
            for entry in latest.entries:
                entries.append((entry.kind, entry.code, entry.effective_from, entry.effective_to, entry.data))
        return entries

    def _snapshot(self, on: date) -> ConfigSnapshot:
        return ConfigSnapshot.from_raw(on, 1, self._raw_entries())

    def _parse_address(self, raw) -> dict:
        if not raw:
            return {}
        if isinstance(raw, dict):
            return raw
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _registration(self, org_id: uuid.UUID, registration_id: Optional[str]) -> dict:
        regs = self.registrations_by_org.get(org_id) or []
        if registration_id:
            for reg in regs:
                if str(reg["id"]) == str(registration_id):
                    return reg
        default = next((r for r in regs if r.get("is_default") and r.get("active_today")), regs[0] if regs else None)
        if default is None:
            raise TaxConfigError("SUPPLIER_REGISTRATION_REQUIRED", "No tax registration is set up for this organization.")
        return default

    def _compute_tax(self, org_id: uuid.UUID, customer: dict, lines: list[dict], on: date, doc_type: str,
                     currency: str, registration_id: Optional[str], place_of_supply: Optional[str]):
        reg = self._registration(org_id, registration_id)
        snap = self._snapshot(on)
        regime = snap.regime(reg["regime_code"])
        supplier = SupplierParty(
            regime_code=reg["regime_code"], country=regime.country, jurisdiction_code=reg.get("jurisdiction_code"),
            registration_no=reg["registration_no"], registration_type="regular", lut_valid=False,
        )
        addr = self._parse_address(customer.get("billing_address"))
        country = (customer.get("country") or addr.get("country") or regime.country).upper()
        gstin = customer.get("gstin")
        pos = place_of_supply
        if not pos:
            pos = jurisdiction_from_registration(regime, gstin) if gstin else None
        if not pos:
            pos = customer.get("state_code") or addr.get("state_code") or (country if country != regime.country else None)
        reg_type = "regular" if gstin else "unregistered"
        if country != regime.country:
            reg_type = "overseas"
        cust = CustomerParty(country=country, registration_type=reg_type, place_of_supply=pos, registration_no=gstin)
        default_cat = regime.default_category
        line_inputs = []
        for idx, line in enumerate(lines, start=1):
            cat = line.get("category_code")
            if not cat and line.get("legacy_rate") is not None:
                rate_val = to_decimal(line["legacy_rate"])
                for entry in snap.entries("category"):
                    data = entry.data
                    if data.regime == reg["regime_code"] and data.treatment == "taxable" and data.rate:
                        rate_entry = snap.rate(data.rate)
                        if rate_entry and to_decimal(rate_entry.percent) == rate_val:
                            cat = entry.code
                            break
            if not cat:
                cat = default_cat
            line_inputs.append(LineInput(
                line_no=int(line.get("line_no") or idx),
                category_code=cat,
                quantity=to_decimal(line.get("quantity", 1)),
                unit_price=to_decimal(line.get("unit_price", 0)),
                discount_amount=to_decimal(line.get("discount_amount", 0)),
                discount_percent=to_decimal(line.get("discount_percent", 0)),
                price_includes_tax=bool(line.get("price_includes_tax", False)),
                classification_code=line.get("classification_code"),
            ))
        ctx = TaxContext(
            tax_point_date=on, document_type=doc_type, currency=currency,
            supplier=supplier, customer=cust, lines=tuple(line_inputs),
        )
        return reg, calculate(ctx, snap)

    def add_import(self, kind: str, import_id: uuid.UUID, status: str = "checking", total_rows: int = 1, **counts) -> ImportFacts:
        facts = ImportFacts(
            id=import_id, kind=None, status=status, total_rows=total_rows, checked_rows=counts.pop("checked_rows", total_rows),
            error_rows=counts.pop("error_rows", 0), created=counts.pop("created", 0), updated=0,
            skipped=counts.pop("skipped", 0), failure=counts.pop("failure", None),
        )
        self.imports[kind][import_id] = facts
        return facts

    async def import_statuses(self, kind: str, organization_id: uuid.UUID, ids) -> dict[uuid.UUID, ImportFacts]:
        self._check()
        return {i: self.imports[kind][i] for i in ids if i in self.imports[kind]}

    async def sync_customer(self, body: dict) -> None:
        self._check()
        cid = uuid.UUID(str(body["id"]))
        self.synced_customers.append(dict(body))
        existing = self.customers.get(cid)
        if existing is not None and int(existing.get("version") or 0) > int(body.get("version") or 0):
            return
        self.customers[cid] = dict(body)

    async def customer_versions(self, organization_id: uuid.UUID) -> dict[str, int]:
        self._check()
        return {
            str(cid): int(data.get("version") or 0)
            for cid, data in self.customers.items()
            if str(data.get("organization_id")) == str(organization_id)
        }

    async def delete_customer(self, organization_id: uuid.UUID, customer_id: uuid.UUID) -> None:
        self._check()
        self.customers.pop(customer_id, None)
        self.deleted_customers.append((organization_id, customer_id))

    async def customer_record_counts(self, organization_id: uuid.UUID, customer_id: uuid.UUID) -> dict[str, int]:
        self._check()
        if customer_id in self.record_counts:
            return dict(self.record_counts[customer_id])
        invs = sum(
            1 for inv in self.invoices.values()
            if inv["organization_id"] == organization_id and inv["client_id"] == customer_id
        )
        pays = sum(
            1 for pay in self.payments
            if pay["organization_id"] == organization_id and pay["client_id"] == customer_id
        )
        return {"invoices": invs, "payments": pays, "collection_cases": 0, "tds_receivables": 0}

    async def calculate_tax(self, body: dict) -> TaxAnswer:
        self._check()
        org_id = uuid.UUID(str(body["organization_id"]))
        on = date.fromisoformat(body["tax_point_date"])
        reg, result = self._compute_tax(
            org_id, body["customer"], body["lines"], on, body.get("document_type", "quotation"),
            body.get("currency", "INR"), body.get("registration_id"), body.get("place_of_supply"),
        )
        return TaxAnswer(registration_id=uuid.UUID(str(reg["id"])), result=result)

    async def snapshot(self, organization_id: uuid.UUID, on: date) -> ConfigSnapshot:
        self._check()
        return self._snapshot(on)

    async def registrations(self, organization_id: uuid.UUID) -> list[dict]:
        self._check()
        return [
            {**r, "id": str(r["id"])} for r in self.registrations_by_org.get(organization_id, [])
        ]

    async def draft_plan_invoice(self, body: dict) -> dict:
        self._check()
        self.draft_calls.append(body)
        org_id = uuid.UUID(str(body["organization_id"]))
        line_id = uuid.UUID(str(body["schedule_line_id"]))
        existing_id = self.by_schedule_line.get((org_id, line_id))
        if existing_id is not None:
            return self.invoices[existing_id]["response"]

        self._seq += 1
        inv_id = uuid.uuid4()
        cust = body["customer"]
        client_id = uuid.UUID(str(cust["id"]))
        self.customers[client_id] = dict(cust)
        currency = body.get("currency", "INR")
        today = date.today()
        reg, result = self._compute_tax(
            org_id, cust, body["lines"], today, "tax_invoice", currency, None, None,
        )

        def money(val):
            return {"amount": as_float(val), "currency": currency}

        line_responses = []
        for idx, (inp, res) in enumerate(zip(body["lines"], result.lines), start=1):
            cgst = sum((t.amount for t in res.taxes if t.return_box == "cgst"), ZERO)
            sgst = sum((t.amount for t in res.taxes if t.return_box == "sgst"), ZERO)
            igst = sum((t.amount for t in res.taxes if t.return_box == "igst"), ZERO)
            rate_sum = sum((t.percent for t in res.taxes if t.behaviour in ("added", "collected")), ZERO)
            line_responses.append({
                "line_no": idx,
                "description": inp["description"],
                "sac_code": inp.get("classification_code"),
                "quantity": float(inp.get("quantity", 1)),
                "unit_price": money(inp.get("unit_price", 0)),
                "discount": money(inp.get("discount_amount", 0)),
                "taxable_value": money(res.taxable_value),
                "gst_rate": as_float(rate_sum),
                "cgst": money(cgst), "sgst": money(sgst), "igst": money(igst),
                "line_total": money(res.line_total),
                "tax_category_code": res.category_code,
                "taxes": [],
            })
        cgst_t = sum((t.amount for t in result.taxes if t.return_box == "cgst"), ZERO)
        sgst_t = sum((t.amount for t in result.taxes if t.return_box == "sgst"), ZERO)
        igst_t = sum((t.amount for t in result.taxes if t.return_box == "igst"), ZERO)
        response = {
            "id": str(inv_id),
            "invoice_no": None,
            "doc_type": "tax_invoice",
            "status": "draft",
            "client": {"id": str(client_id), "name": cust["name"]},
            "contract_id": body.get("contract_id"),
            "schedule_line_id": str(line_id),
            "service_period_start": body.get("service_period_start"),
            "service_period_end": body.get("service_period_end"),
            "due_date": body.get("due_date"),
            "supplier_gstin": reg["registration_no"],
            "recipient_gstin": cust.get("gstin"),
            "place_of_supply": result.place_of_supply or "",
            "currency": currency,
            "lines": line_responses,
            "totals": {
                "taxable_total": money(result.taxable_total),
                "cgst_total": money(cgst_t), "sgst_total": money(sgst_t), "igst_total": money(igst_t),
                "grand_total": money(result.grand_total),
                "taxes": [],
                "tax_total": money(result.tax_total),
                "round_off": money(result.round_off),
            },
            "amount_settled": money(0),
            "balance_due": money(result.grand_total),
            "version": 1,
            "tax_registration_id": str(reg["id"]),
            "supply_type": result.supply_type,
            "tax_point_date": today.isoformat(),
            "customer_po_number": body.get("customer_po_number"),
            "customer_po_date": body.get("customer_po_date"),
        }
        self.invoices[inv_id] = {
            "id": inv_id,
            "organization_id": org_id,
            "invoice_no": None,
            "doc_type": "tax_invoice",
            "status": "draft",
            "client_id": client_id,
            "contract_id": uuid.UUID(body["contract_id"]) if body.get("contract_id") else None,
            "work_unit_id": None,
            "original_invoice_id": None,
            "schedule_line_id": line_id,
            "service_period_start": date.fromisoformat(body["service_period_start"]) if body.get("service_period_start") else None,
            "issue_date": None,
            "due_date": date.fromisoformat(body["due_date"]) if body.get("due_date") else None,
            "created_on": today,
            "place_of_supply": result.place_of_supply,
            "country": (cust.get("country") or "IN").upper(),
            "currency": currency,
            "taxable_total": result.taxable_total,
            "grand_total": result.grand_total,
            "amount_settled": ZERO,
            "balance_due": result.grand_total,
            "lines": [
                {
                    "offering_id": inp.get("offering_id"),
                    "quantity": to_decimal(inp.get("quantity", 1)),
                    "taxable_value": res.taxable_value,
                }
                for inp, res in zip(body["lines"], result.lines)
            ],
            "response": response,
        }
        self.by_schedule_line[(org_id, line_id)] = inv_id
        return response

    def issue_invoice(self, invoice_id: uuid.UUID, issue_date: Optional[date] = None, invoice_no: Optional[str] = None) -> dict:
        row = self.invoices[uuid.UUID(str(invoice_id))]
        self._seq += 1
        row["status"] = "issued"
        row["issue_date"] = issue_date or date.today()
        row["invoice_no"] = invoice_no or f"INV/26-27/{self._seq:06d}"
        row["response"]["status"] = "issued"
        row["response"]["issue_date"] = row["issue_date"].isoformat()
        row["response"]["invoice_no"] = row["invoice_no"]
        row["response"]["version"] += 1
        return row["response"]

    def add_invoice(
        self,
        *,
        organization_id: uuid.UUID = TEST_ORG_ID,
        client_id: uuid.UUID,
        doc_type: str = "tax_invoice",
        status: str = "issued",
        grand_total: float = 0,
        balance_due: float = 0,
        taxable_total: Optional[float] = None,
        amount_settled: Optional[float] = None,
        issue_date: Optional[date] = None,
        due_date: Optional[date] = None,
        created_on: Optional[date] = None,
        contract_id: Optional[uuid.UUID] = None,
        work_unit_id: Optional[uuid.UUID] = None,
        original_invoice_id: Optional[uuid.UUID] = None,
        schedule_line_id: Optional[uuid.UUID] = None,
        service_period_start: Optional[date] = None,
        place_of_supply: Optional[str] = "29",
        country: str = "IN",
        currency: str = "INR",
        invoice_no: Optional[str] = None,
        lines: Optional[list[dict]] = None,
    ) -> uuid.UUID:
        inv_id = uuid.uuid4()
        taxable = to_decimal(grand_total if taxable_total is None else taxable_total)
        settled = to_decimal(0 if amount_settled is None else amount_settled)
        self.invoices[inv_id] = {
            "id": inv_id,
            "organization_id": organization_id,
            "invoice_no": invoice_no,
            "doc_type": doc_type,
            "status": status,
            "client_id": client_id,
            "contract_id": contract_id,
            "work_unit_id": work_unit_id,
            "original_invoice_id": original_invoice_id,
            "schedule_line_id": schedule_line_id,
            "service_period_start": service_period_start,
            "issue_date": issue_date,
            "due_date": due_date,
            "created_on": created_on or issue_date or date.today(),
            "place_of_supply": place_of_supply,
            "country": country.upper(),
            "currency": currency,
            "taxable_total": taxable,
            "grand_total": to_decimal(grand_total),
            "amount_settled": settled,
            "balance_due": to_decimal(balance_due),
            "lines": [
                {
                    "offering_id": str(l["offering_id"]) if l.get("offering_id") else None,
                    "quantity": to_decimal(l.get("quantity", 1)),
                    "taxable_value": to_decimal(l.get("taxable_value", 0)),
                }
                for l in (lines or [])
            ],
            "response": {"id": str(inv_id), "invoice_no": invoice_no, "status": status},
        }
        return inv_id

    def add_payment(
        self,
        *,
        organization_id: uuid.UUID = TEST_ORG_ID,
        client_id: uuid.UUID,
        receipt_no: str = "RCP/26-27/000001",
        amount: float = 0,
        currency: str = "INR",
        method: str = "bank_transfer",
        status: str = "confirmed",
        received_on: Optional[date] = None,
        bank_reference: Optional[str] = None,
        allocations: Optional[list[tuple[uuid.UUID, float, float]]] = None,
    ) -> uuid.UUID:
        pay_id = uuid.uuid4()
        self.payments.append({
            "id": pay_id,
            "organization_id": organization_id,
            "client_id": client_id,
            "receipt_no": receipt_no,
            "amount": to_decimal(amount),
            "currency": currency,
            "method": method,
            "status": status,
            "received_on": received_on or date.today(),
            "bank_reference": bank_reference,
            "allocations": list(allocations or []),
        })
        return pay_id

    def _facts(self, row: dict) -> InvoiceFacts:
        return InvoiceFacts(
            id=row["id"], invoice_no=row["invoice_no"], doc_type=row["doc_type"], status=row["status"],
            client_id=row["client_id"], contract_id=row["contract_id"], original_invoice_id=row["original_invoice_id"],
            schedule_line_id=row["schedule_line_id"], service_period_start=row["service_period_start"],
            issue_date=row["issue_date"], created_on=row["created_on"], currency=row["currency"],
            taxable_total=row["taxable_total"], grand_total=row["grand_total"],
            amount_settled=row["amount_settled"], balance_due=row["balance_due"],
        )

    async def contract_invoices(self, organization_id: uuid.UUID, contract_ids: Iterable[uuid.UUID]) -> list[InvoiceFacts]:
        self._check()
        wanted = set(contract_ids)
        matched = [
            row for row in self.invoices.values()
            if row["organization_id"] == organization_id and row["contract_id"] in wanted
        ]
        known = {row["id"] for row in matched}
        matched.extend(
            row for row in self.invoices.values()
            if row["organization_id"] == organization_id and row["original_invoice_id"] in known and row["id"] not in known
        )
        return [self._facts(row) for row in matched]

    async def journey_billing(
        self, organization_id: uuid.UUID, contract_ids: Iterable[uuid.UUID], invoice_id: Optional[uuid.UUID]
    ) -> JourneyBilling:
        self._check()
        wanted = set(contract_ids)
        invs = [
            row for row in self.invoices.values()
            if row["organization_id"] == organization_id and row["contract_id"] in wanted
        ]
        if invoice_id is not None and all(r["id"] != invoice_id for r in invs):
            asked = self.invoices.get(invoice_id)
            if asked is not None and asked["organization_id"] == organization_id:
                invs.append(asked)
        inv_ids = {r["id"] for r in invs}
        pays = []
        for p in self.payments:
            if p["organization_id"] != organization_id:
                continue
            applied = sum(
                (to_decimal(amt) + to_decimal(tds) for iid, amt, tds in p["allocations"] if iid in inv_ids), ZERO
            )
            if applied > 0:
                pays.append(JourneyPayment(
                    id=p["id"], receipt_no=p["receipt_no"], method=p["method"], status=p["status"],
                    currency=p["currency"], received_on=p["received_on"], applied=applied,
                ))
        return JourneyBilling(invoices=[self._facts(r) for r in invs], payments=pays)

    async def search_hits(
        self, organization_id: uuid.UUID, q: str, kinds: Iterable[str], limit: int
    ) -> list[SearchHit]:
        self._check()
        term = q.strip().lower()
        hits: list[SearchHit] = []
        if "invoice" in kinds:
            for r in self.invoices.values():
                if r["organization_id"] == organization_id and r["invoice_no"] and term in r["invoice_no"].lower():
                    cust = self.customers.get(r["client_id"])
                    hits.append(SearchHit(
                        type="invoice", id=r["id"], title=r["invoice_no"], subtitle=cust["name"] if cust else None,
                        status=r["status"], amount=r["grand_total"], currency=r["currency"],
                    ))
                    if len([h for h in hits if h.type == "invoice"]) >= limit:
                        break
        if "payment" in kinds:
            for p in self.payments:
                hay = f"{p['receipt_no']} {p['bank_reference'] or ''}".lower()
                if p["organization_id"] == organization_id and term in hay:
                    cust = self.customers.get(p["client_id"])
                    hits.append(SearchHit(
                        type="payment", id=p["id"], title=p["receipt_no"], subtitle=cust["name"] if cust else None,
                        status=p["status"], amount=p["amount"], currency=p["currency"],
                    ))
                    if len([h for h in hits if h.type == "payment"]) >= limit:
                        break
        return hits

    async def revenue_lines(self, organization_id: uuid.UUID, from_date: date, to_date: date) -> dict:
        self._check()
        earned = [
            r for r in self.invoices.values()
            if r["organization_id"] == organization_id
            and r["doc_type"] in ("tax_invoice", "debit_note", "credit_note")
            and r["status"] not in ("draft", "pending_approval")
            and r["issue_date"] is not None
            and from_date <= r["issue_date"] <= to_date
        ]
        currencies = {r["currency"] for r in self.invoices.values()
                      if r["organization_id"] == organization_id and r["doc_type"] in ("tax_invoice", "debit_note", "credit_note")}
        currency = next(iter(currencies), "INR")
        inv_rows = []
        line_rows = []
        for r in earned:
            sign = -1 if r["doc_type"] == "credit_note" else 1
            inv_rows.append({
                "id": str(r["id"]),
                "doc_type": r["doc_type"],
                "issue_date": r["issue_date"].isoformat(),
                "client_id": str(r["client_id"]),
                "contract_id": str(r["contract_id"]) if r["contract_id"] else None,
                "work_unit_id": str(r["work_unit_id"]) if r["work_unit_id"] else None,
                "place_of_supply": r["place_of_supply"],
                "currency": r["currency"],
                "taxable_total": str(sign * r["taxable_total"]),
                "country": r["country"],
            })
            for l in r["lines"]:
                line_rows.append({
                    "invoice_id": str(r["id"]),
                    "offering_id": str(l["offering_id"]) if l.get("offering_id") else None,
                    "quantity": str(sign * l["quantity"]),
                    "taxable_value": str(sign * l["taxable_value"]),
                })
        return {"currency": currency, "mixed_currencies": len(currencies) > 1, "invoices": inv_rows, "lines": line_rows}

    async def receivables(self, organization_id: uuid.UUID, on: date) -> dict:
        self._check()
        owed = [
            r for r in self.invoices.values()
            if r["organization_id"] == organization_id
            and r["doc_type"] in ("tax_invoice", "debit_note")
            and r["status"] in ("issued", "partially_paid", "overdue")
            and r["balance_due"] > 0
        ]
        outstanding = sum((r["balance_due"] for r in owed), ZERO)
        overdue = sum((r["balance_due"] for r in owed if r["due_date"] is not None and r["due_date"] < on), ZERO)
        return {"currency": "INR", "outstanding": str(outstanding), "overdue": str(overdue)}


@pytest.fixture(autouse=True)
def fake_finance() -> Iterator[FakeFinance]:
    fake = FakeFinance()
    finance_client.start(fake)  # type: ignore[arg-type]
    yield fake
    finance_client.stop()


@pytest.fixture(autouse=True)
def fake_subject_cleanup() -> Iterator[FakeSubjectCleanupClient]:
    client = FakeSubjectCleanupClient()
    app.state.subject_cleanup_client = client
    yield client
    del app.state.subject_cleanup_client


@pytest_asyncio.fixture(scope="function")
async def test_engine():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest_asyncio.fixture(scope="function")
async def db_session(test_engine) -> AsyncGenerator[AsyncSession, None]:
    session_factory = async_sessionmaker(
        test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    async with session_factory() as session:
        yield session


@pytest_asyncio.fixture(scope="function")
async def async_client(
    db_session: AsyncSession, fake_documents: FakeDocuments, fake_identity: FakeIdentity, fake_delivery: FakeDelivery,
    fake_control: FakeControl,
) -> AsyncGenerator[httpx.AsyncClient, None]:
    async def override_get_db():
        yield db_session

    # Stands in for identity: a client admin who may act in any organization of the
    # client, chosen with X-Organization-Id. tests/test_auth.py covers the real lookup.
    async def override_get_actor(
        x_organization_id: Optional[uuid.UUID] = Header(None, alias="X-Organization-Id"),
        x_test_user_id: Optional[uuid.UUID] = Header(None, alias="X-Test-User-Id"),
    ) -> Actor:
        # X-Test-User-Id: act as a second person (e.g. an approver who is not the submitter).
        return Actor(
            user_id=x_test_user_id or TEST_USER_ID,
            organization_id=x_organization_id or TEST_ORG_ID,
            user_type="client_admin",
            name="Test Admin",
            is_superuser=True,
        )

    app.dependency_overrides[get_db_session] = override_get_db
    app.dependency_overrides[get_actor] = override_get_actor
    app.dependency_overrides[get_documents_client] = lambda: fake_documents
    app.dependency_overrides[get_identity_client] = lambda: fake_identity
    app.dependency_overrides[get_delivery_client] = lambda: fake_delivery
    app.dependency_overrides[get_control_client] = lambda: fake_control

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer test"},
    ) as client:
        yield client

    app.dependency_overrides.clear()
