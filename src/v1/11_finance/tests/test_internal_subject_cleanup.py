"""Tests for Finance internal subject impact & cleanup endpoints (DEL-5)."""

from datetime import date
from decimal import Decimal
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.finance import Expense, ExpenseCategory
from tests.conftest import OTHER_ORG_ID, TEST_ORG_ID, TEST_USER_ID

pytestmark = pytest.mark.asyncio

BASE = "/api/finance/v1/internal/subjects"


async def test_unlinks_expense_work_unit_keeping_expense_and_respecting_org(client_as, db_session: AsyncSession):
    client = client_as()
    wu_id = uuid.uuid4()

    cat = ExpenseCategory(organization_id=TEST_ORG_ID, code="travel", name="Travel")
    cat_other = ExpenseCategory(organization_id=OTHER_ORG_ID, code="travel", name="Travel")
    db_session.add_all([cat, cat_other])
    await db_session.flush()

    exp = Expense(
        organization_id=TEST_ORG_ID,
        category_id=cat.id,
        description="Flight",
        expense_date=date(2026, 1, 15),
        amount=Decimal("500.00"),
        work_unit_id=wu_id,
        created_by=TEST_USER_ID,
    )
    exp_other = Expense(
        organization_id=OTHER_ORG_ID,
        category_id=cat_other.id,
        description="Hotel",
        expense_date=date(2026, 1, 16),
        amount=Decimal("200.00"),
        work_unit_id=wu_id,
        created_by=TEST_USER_ID,
    )
    db_session.add_all([exp, exp_other])
    await db_session.commit()

    impact = await client.get(f"{BASE}/project/{wu_id}/impact", params={"organization_id": str(TEST_ORG_ID)})
    assert impact.status_code == 200
    assert impact.json() == {"deletes": [], "unlinks": [{"kind": "expenses", "label": "Expenses", "count": 1}]}

    res = await client.delete(f"{BASE}/work_unit/{wu_id}", params={"organization_id": str(TEST_ORG_ID)})
    assert res.status_code == 204
    res2 = await client.delete(f"{BASE}/work_unit/{wu_id}", params={"organization_id": str(TEST_ORG_ID)})
    assert res2.status_code == 204

    await db_session.refresh(exp)
    await db_session.refresh(exp_other)
    assert exp.work_unit_id is None
    assert exp_other.work_unit_id == wu_id


async def test_internal_token_required_when_configured(client_as, monkeypatch):
    client = client_as()
    monkeypatch.setattr(settings, "internal_service_token", "fin-secret")
    sid = uuid.uuid4()
    r = await client.get(f"{BASE}/work_unit/{sid}/impact", params={"organization_id": str(TEST_ORG_ID)})
    assert r.status_code == 403
    r_ok = await client.get(
        f"{BASE}/work_unit/{sid}/impact",
        params={"organization_id": str(TEST_ORG_ID)},
        headers={"X-FBOS-Internal-Token": "fin-secret"},
    )
    assert r_ok.status_code == 200
