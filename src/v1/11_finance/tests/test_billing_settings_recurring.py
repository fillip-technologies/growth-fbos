"""Tests for recurring settings on /billing-settings (Money plan step 5.10)."""
import pytest

from tests.conftest import BASE

pytestmark = pytest.mark.asyncio


async def test_billing_settings_subscription_fields(client_as):
    admin = client_as("revenue.tax.read", "revenue.tax.manage")
    initial = await admin.get(f"{BASE}/billing-settings")
    assert initial.status_code == 200, initial.text
    body = initial.json()
    assert body["subscription_invoice_mode"] == "draft"
    assert body["subscription_reminder_days"] == 30

    bad = await admin.patch(
        f"{BASE}/billing-settings",
        json={"subscription_invoice_mode": "auto"},
        headers={"If-Match": '"0"'},
    )
    assert bad.status_code == 422

    updated = await admin.patch(
        f"{BASE}/billing-settings",
        json={"subscription_invoice_mode": "issue", "subscription_reminder_days": 14},
        headers={"If-Match": '"0"'},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["subscription_invoice_mode"] == "issue"
    assert updated.json()["subscription_reminder_days"] == 14
    assert updated.json()["version"] == 1
