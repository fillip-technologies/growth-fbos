"""Tests for phase 4 chart additions: RCM GST payable and per-section TDS sub-accounts (step 4.4)."""
import pytest
from sqlalchemy import func, select

from models.ledger import LedgerAccount
from services import chart_of_accounts as chart
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio


async def test_rcm_accounts_added_and_idempotent(db_session):
    await chart.ensure_chart(db_session, TEST_ORG_ID)
    await db_session.commit()

    count1 = await db_session.scalar(
        select(func.count()).select_from(LedgerAccount).where(LedgerAccount.organization_id == TEST_ORG_ID)
    )
    for key, code in (
        ("gst_rcm_payable_cgst", "2104"),
        ("gst_rcm_payable_sgst", "2105"),
        ("gst_rcm_payable_igst", "2106"),
    ):
        acct = await chart.system_account(db_session, TEST_ORG_ID, key)
        assert acct.code == code
        assert acct.account_type == "liability"
        assert acct.sub_type == "tax"

    # Second call creates nothing
    await chart.ensure_chart(db_session, TEST_ORG_ID)
    await db_session.commit()
    count2 = await db_session.scalar(
        select(func.count()).select_from(LedgerAccount).where(LedgerAccount.organization_id == TEST_ORG_ID)
    )
    assert count2 == count1


async def test_tds_section_sub_accounts_under_tds_payable(db_session):
    parent = await chart.system_account(db_session, TEST_ORG_ID, "tds_payable")
    prof = await chart.tds_section_account(db_session, TEST_ORG_ID, "PROFESSIONAL_FEES")
    prof2 = await chart.tds_section_account(db_session, TEST_ORG_ID, "194J")
    prof3 = await chart.tds_section_account(db_session, TEST_ORG_ID, "194J(b)")
    sal = await chart.tds_section_account(db_session, TEST_ORG_ID, "salary")
    sal2 = await chart.tds_section_account(db_session, TEST_ORG_ID, "192")
    await db_session.commit()

    assert prof.id == prof2.id == prof3.id
    assert prof.parent_id == parent.id
    assert prof.tds_section == "194J"
    assert prof.code == "2110-194J"

    assert sal.id == sal2.id
    assert sal.parent_id == parent.id
    assert sal.tds_section == "192"
    assert sal.code == "2110-192"

    # Unknown long code is safely truncated to fit column limits
    custom = await chart.tds_section_account(db_session, TEST_ORG_ID, "VERY_LONG_CUSTOM_SECTION_NAME")
    assert len(custom.tds_section) <= 10
    assert len(custom.code) <= 20
