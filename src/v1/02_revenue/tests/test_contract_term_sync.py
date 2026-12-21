"""Tests for Revenue contract-term outbox sync and subscription_id on plan invoice drafts (step 5.5)."""
from datetime import date
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import select

from models.client import Client
from models.contract import Contract, ContractPaymentTerm
from models.outbox import Outbox
from services.contract_term_sync import SYNC_EVENT, queue_contract_terms
from services.billing_schedule_service import DraftLine, _plan_line
from services.tax_service import DocumentLineSpec
from tests.conftest import TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio


async def test_queue_contract_terms_and_plan_line_subscription_id(db_session):
    client = Client(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="C-SYNC1", name="Sync Co",
        client_type="company", country="IN", state_code="29", status="active",
        owner_user_id=TEST_USER_ID, version=1,
    )
    contract = Contract(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, client_id=client.id,
        contract_no="CTR-SYNC-1", contract_type="retainer", status="active",
        start_date=date(2026, 4, 1), total_value=Decimal("25000.00"), currency="INR", version=2,
    )
    term = ContractPaymentTerm(
        id=uuid.uuid4(), contract_id=contract.id, seq=1, trigger_type="recurring",
        amount=Decimal("25000.00"), billing_period="month", bill_timing="advance",
        prorate=True, fee_type="fixed", description="Monthly SEO",
    )
    db_session.add_all([client, contract, term])
    await db_session.flush()

    queued = await queue_contract_terms(db_session, contract)
    await db_session.commit()
    assert queued == 1

    outbox_row = (await db_session.execute(
        select(Outbox).where(Outbox.event_type == SYNC_EVENT, Outbox.aggregate_id == term.id)
    )).scalar_one()
    assert outbox_row.payload["id"] == str(term.id)
    assert outbox_row.payload["contract_id"] == str(contract.id)
    assert outbox_row.payload["version"] == 2
    assert outbox_row.payload["amount"] == "25000.00"

    draft_line = DraftLine(
        description="Monthly SEO",
        offering_id=None,
        spec=DocumentLineSpec(line_no=1, quantity=Decimal("1"), unit_price=Decimal("25000.00")),
    )
    payload_line = _plan_line(draft_line, subscription_id=term.id)
    assert payload_line["subscription_id"] == str(term.id)
