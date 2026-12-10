"""Tests for S6-3: Revenue /internal/record-owner lookup across lead, client, opportunity, quotation, contract."""

from datetime import date
import uuid

import pytest

from config import settings
from models.client import Client
from models.contract import Contract
from models.lead import Lead
from models.opportunity import Opportunity
from models.quotation import Quotation
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

PATH = "/api/revenue/v1/internal/record-owner"


async def test_record_owner_across_revenue_entities_token_and_isolation(async_client, db_session, monkeypatch):
    lead_owner = uuid.uuid4()
    client_owner = uuid.uuid4()
    opp_owner = uuid.uuid4()
    other_org = uuid.uuid4()

    lead = Lead(
        organization_id=TEST_ORG_ID,
        name="Lead Co",
        company_name="Lead Co",
        owner_user_id=lead_owner,
        status="new",
    )
    client = Client(
        organization_id=TEST_ORG_ID,
        code="CLI-S63",
        name="Client Co",
        client_type="direct",
        owner_user_id=client_owner,
    )
    db_session.add_all([lead, client])
    await db_session.flush()

    opp = Opportunity(
        organization_id=TEST_ORG_ID,
        name="Big Deal",
        client_id=client.id,
        owner_user_id=opp_owner,
    )
    db_session.add(opp)
    await db_session.flush()

    quote = Quotation(
        client_id=client.id,
        opportunity_id=opp.id,
        quote_no="QUO-S63",
        revision_no=1,
        status="sent",
    )
    contract = Contract(
        organization_id=TEST_ORG_ID,
        client_id=client.id,
        contract_no="CON-S63",
        contract_type="retainer",
        start_date=date(2026, 10, 1),
    )
    db_session.add_all([quote, contract])
    await db_session.commit()

    for stype, sid, expected in [
        ("lead", lead.id, str(lead_owner)),
        ("revenue.lead", lead.id, str(lead_owner)),
        ("client", client.id, str(client_owner)),
        ("opportunity", opp.id, str(opp_owner)),
        ("quotation", quote.id, str(opp_owner)),
        ("contract", contract.id, str(client_owner)),
    ]:
        res = await async_client.get(
            PATH,
            params={"organization_id": str(TEST_ORG_ID), "subject_type": stype, "subject_id": str(sid)},
        )
        assert res.status_code == 200, res.text
        assert res.json()["owner_user_id"] == expected

    # Cross-org returns null owner
    cross = await async_client.get(
        PATH,
        params={"organization_id": str(other_org), "subject_type": "lead", "subject_id": str(lead.id)},
    )
    assert cross.status_code == 200
    assert cross.json()["owner_user_id"] is None

    # Internal token check
    monkeypatch.setattr(settings, "internal_service_token", "tok-1")
    assert (
        await async_client.get(
            PATH,
            params={"organization_id": str(TEST_ORG_ID), "subject_type": "lead", "subject_id": str(lead.id)},
        )
    ).status_code == 403
    assert (
        await async_client.get(
            PATH,
            params={"organization_id": str(TEST_ORG_ID), "subject_type": "lead", "subject_id": str(lead.id)},
            headers={"X-FBOS-Internal-Token": "tok-1"},
        )
    ).status_code == 200
