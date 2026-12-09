"""
Bank details CSV import (I9, G9): check-first, encrypts account numbers immediately, shows only
masked values (•••• last4) in check results/summaries, NEVER puts account numbers in error rows
or stored import JSON, writes SensitiveAccessLog, and sends zero notifications.
"""
from datetime import date
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from config import settings
from dependencies import get_actor
from main import app
from models.worker import SensitiveAccessLog, Worker, WorkerBankAccount
import permissions
from services import notification_client, worker_import
from services.identity_client import Actor
from services.worker_import import BANK_FORMAT, check_bank_values
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

IMPORTS = "/v1/worker-imports"


async def _seed_worker(db_session):
    w = Worker(
        id=uuid.uuid4(),
        organization_id=TEST_ORG_ID,
        worker_code="EMP-001",
        first_name="Asha",
        last_name="Rao",
        work_email="asha@company.in",
        designation="Engineer",
        employment_type="full_time",
        status="active",
        date_of_joining=date(2024, 1, 1),
    )
    db_session.add(w)
    await db_session.commit()
    return w


async def test_bank_format_validation_never_leaks_raw_account_number():
    header, *rows = BANK_FORMAT.template_csv.strip().splitlines()
    keys = header.split(",")
    assert set(keys) <= {c.key for c in BANK_FORMAT.columns}
    for line in rows:
        checked = check_bank_values(dict(zip(keys, line.split(","))))
        assert checked.errors == []
        assert "50100123456789" not in repr(checked.data)
        assert "•••• 6789" in (checked.data.get("summary") or "")

    bad_acc = "999999BAD12345"
    bad = check_bank_values(
        {
            "worker_code": "EMP-1",
            "account_holder_name": "Asha",
            "bank_name": "HDFC",
            "account_number": bad_acc,
            "ifsc": "HDFC0001234",
        }
    )
    assert "account_number" in {p.column for p in bad.errors}
    # Raw input is never echoed in error messages or data (G9).
    assert bad_acc not in repr(bad.errors)
    assert bad_acc not in repr(bad.data)
    assert "ifsc" in {p.column for p in check_bank_values({"worker_code": "EMP-1", "account_holder_name": "Asha", "bank_name": "HDFC", "account_number": "1234567890", "ifsc": "BADIFSC"}).errors}


async def test_bank_import_masks_results_writes_sensitive_log_and_respects_reimport_and_rollback(
    async_client, db_session, monkeypatch
):
    w = await _seed_worker(db_session)
    notified: list = []
    monkeypatch.setattr(notification_client.notification_client, "notify", lambda *a, **kw: notified.append(a))

    secret_acc = "50100123456789"
    job = (
        await async_client.post(IMPORTS, json={"kind": "bank_details", "file_name": "banks.csv", "total_rows": 1})
    ).json()
    chk_res = await async_client.post(
        f"{IMPORTS}/{job['id']}/rows",
        json={
            "rows": [
                {
                    "row_no": 2,
                    "values": {
                        "worker_code": "EMP-001",
                        "account_holder_name": "Asha Rao",
                        "bank_name": "HDFC Bank",
                        "account_number": secret_acc,
                        "ifsc": "hdfc0001234",
                        "account_type": "savings",
                    },
                }
            ]
        },
    )
    assert chk_res.status_code == 200
    assert secret_acc not in chk_res.text
    assert "•••• 6789" in chk_res.text

    rows_page = await async_client.get(f"{IMPORTS}/{job['id']}/rows")
    assert secret_acc not in rows_page.text
    assert "•••• 6789" in rows_page.text

    assert (await async_client.post(f"{IMPORTS}/{job['id']}/run", json={})).json()["created"] == 1
    [acct] = (await db_session.execute(select(WorkerBankAccount).where(WorkerBankAccount.worker_id == w.id))).scalars()
    assert (acct.account_last4, acct.ifsc, acct.is_primary, acct.status) == ("6789", "HDFC0001234", True, "pending")
    assert notified == []

    logs = list((await db_session.execute(select(SensitiveAccessLog).where(SensitiveAccessLog.worker_id == w.id))).scalars())
    assert len(logs) == 1 and logs[0].target == f"bank_account:{acct.id}"

    # Re-import same account skips by default, updates when update_existing=True.
    re_upd = (
        await async_client.post(
            IMPORTS, json={"kind": "bank_details", "file_name": "upd.csv", "total_rows": 1, "update_existing": True}
        )
    ).json()
    upd_chk = (
        await async_client.post(
            f"{IMPORTS}/{re_upd['id']}/rows",
            json={
                "rows": [
                    {
                        "row_no": 2,
                        "values": {
                            "work_email": "asha@company.in",
                            "account_holder_name": "Asha Rao-Sen",
                            "bank_name": "HDFC Bank",
                            "branch": "Koramangala",
                            "account_number": secret_acc,
                            "ifsc": "HDFC0001234",
                        },
                    }
                ]
            },
        )
    ).json()
    assert upd_chk["rows"][0]["action"] == "update"
    assert (await async_client.post(f"{IMPORTS}/{re_upd['id']}/run", json={})).json()["updated"] == 1
    await db_session.refresh(acct)
    assert (acct.account_holder_name, acct.branch) == ("Asha Rao-Sen", "Koramangala")

    # Failure rollback writes zero extra accounts.
    fail = (await async_client.post(IMPORTS, json={"kind": "bank_details", "file_name": "f.csv", "total_rows": 1})).json()
    await async_client.post(
        f"{IMPORTS}/{fail['id']}/rows",
        json={
            "rows": [
                {
                    "row_no": 2,
                    "values": {
                        "worker_code": "EMP-001",
                        "account_holder_name": "Asha Rao",
                        "bank_name": "ICICI",
                        "account_number": "998877665544",
                        "ifsc": "ICIC0000001",
                    },
                }
            ]
        },
    )
    real_write = worker_import._write_rows

    async def fail_write(s, ident, actor, j):
        await real_write(s, ident, actor, j)
        raise OperationalError("INSERT", {}, Exception("lost"))

    monkeypatch.setattr(worker_import, "_write_rows", fail_write)
    assert (await async_client.post(f"{IMPORTS}/{fail['id']}/run", json={})).status_code == 500
    assert len(list((await db_session.execute(select(WorkerBankAccount))).scalars())) == 1

    # Encryption key missing answers 503 safely.
    monkeypatch.setattr(settings, "field_encryption_key", "")
    no_key = (await async_client.post(IMPORTS, json={"kind": "bank_details", "file_name": "nk.csv", "total_rows": 1})).json()
    res_503 = await async_client.post(
        f"{IMPORTS}/{no_key['id']}/rows",
        json={
            "rows": [
                {
                    "row_no": 2,
                    "values": {
                        "worker_code": "EMP-001",
                        "account_holder_name": "Asha Rao",
                        "bank_name": "SBI",
                        "account_number": "12345678901",
                        "ifsc": "SBIN0000001",
                    },
                }
            ]
        },
    )
    assert res_503.status_code == 503

    app.dependency_overrides[get_actor] = lambda: Actor(
        user_id=uuid.uuid4(), organization_id=TEST_ORG_ID, user_type="employee", name="HR",
        permissions=frozenset({permissions.COMPENSATION_MANAGE}),
    )
    assert (await async_client.get(f"{IMPORTS}/format", params={"kind": "bank_details"})).status_code == 403
