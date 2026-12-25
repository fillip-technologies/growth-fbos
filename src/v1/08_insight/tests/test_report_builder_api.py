"""Report sources catalog and saved report CRUD endpoints (RB-3)."""
import uuid

import pytest

from models.analytics import ReportRun
import permissions
from tests.conftest import BASE, OTHER_ORG_ID, TEST_ORG_ID

pytestmark = pytest.mark.asyncio


async def test_report_sources_lists_four_sources_and_excludes_leave_reason(client_as):
    reader = client_as(permissions.REPORT_READ)
    res = await reader.get(f"{BASE}/report-sources")
    assert res.status_code == 200, res.text
    sources = {s["key"]: s for s in res.json()}
    assert list(sources.keys()) == ["sales", "tasks", "leave", "expenses"]

    for src in sources.values():
        assert src["label"]
        assert src["columns"]
        for col in src["columns"]:
            assert set(col.keys()) == {"key", "label", "type"}

    leave_cols = {c["key"] for c in sources["leave"]["columns"]}
    assert "reason" not in leave_cols
    assert {
        "employee_code", "employee_name", "department_name", "leave_type_name", "start_date", "end_date",
        "days_count", "day_part", "minutes", "status", "approved_by_name", "requested_on",
    } == leave_cols

    # None of the user-facing source/column/filter labels contain internal service names
    payload_text = str(res.json()).lower()
    for internal_name in ("revenue", "delivery", "identity", "documents", "insight", "finance", "people"):
        assert internal_name not in payload_text


async def test_report_builder_crud_lifecycle_and_permissions(client_as, db_session):
    admin = client_as(permissions.REPORT_MANAGE, permissions.REPORT_READ)

    created = await admin.post(
        f"{BASE}/reports",
        json={
            "name": "Q4 Tax Invoices",
            "source": "sales",
            "columns": ["invoice_no", "customer_name", "grand_total", "status"],
            "filters": {"issue_from": "2026-10-01", "issue_to": "2026-12-31", "status": "issued", "customer": ""},
        },
    )
    assert created.status_code == 201, created.text
    report = created.json()
    assert report["code"] == "q4-tax-invoices"
    assert report["source"] == "sales"
    assert report["dataset"] == "sales"
    assert report["columns"] == ["invoice_no", "customer_name", "grand_total", "status"]
    assert report["filters"] == {"issue_from": "2026-10-01", "issue_to": "2026-12-31", "status": "issued"}

    # Duplicate auto-generated slug gets a unique suffix; explicit duplicate code is rejected (409)
    dup_name = await admin.post(
        f"{BASE}/reports",
        json={
            "name": "Q4 Tax Invoices",
            "source": "sales",
            "columns": ["invoice_no"],
        },
    )
    assert dup_name.status_code == 201
    assert dup_name.json()["code"].startswith("q4-tax-invoices-")

    explicit_dup = await admin.post(
        f"{BASE}/reports",
        json={
            "name": "Duplicate Code",
            "code": "q4-tax-invoices",
            "source": "sales",
            "columns": ["invoice_no"],
        },
    )
    assert explicit_dup.status_code == 409

    # PATCH works by id or code
    patched = await admin.patch(
        f"{BASE}/reports/{report['id']}",
        json={
            "name": "Q4 Paid Invoices",
            "columns": ["invoice_no", "grand_total", "amount_settled"],
            "filters": {"status": "paid"},
        },
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["name"] == "Q4 Paid Invoices"
    assert patched.json()["columns"] == ["invoice_no", "grand_total", "amount_settled"]
    assert patched.json()["filters"] == {"status": "paid"}

    # Manager with report.read (no report.manage) can list & queue CSV run, but cannot edit/delete/create
    manager = client_as(permissions.REPORT_READ)
    listed = await manager.get(f"{BASE}/reports")
    assert listed.status_code == 200
    assert any(r["id"] == report["id"] for r in listed.json()["data"])

    assert (await manager.post(f"{BASE}/reports", json={"name": "Nope", "source": "sales", "columns": ["invoice_no"]})).status_code == 403
    assert (await manager.patch(f"{BASE}/reports/{report['id']}", json={"name": "Nope"})).status_code == 403
    assert (await manager.delete(f"{BASE}/reports/{report['id']}")).status_code == 403

    queued = await manager.post(
        f"{BASE}/reports/{report['code']}/runs",
        json={"parameters": {"issue_from": "2026-10-01"}, "format": "csv"},
    )
    assert queued.status_code == 202, queued.text
    run_id = uuid.UUID(queued.json()["id"])

    # Update run to failed via model and verify error/row_count/format surface cleanly in API
    run_obj = await db_session.get(ReportRun, run_id)
    run_obj.status = "failed"
    run_obj.error = "Too many rows; narrow the filters."
    run_obj.row_count = 50001
    await db_session.commit()

    fetched = await manager.get(f"{BASE}/report-runs/{run_id}")
    assert fetched.status_code == 200
    assert fetched.json()["status"] == "failed"
    assert fetched.json()["format"] == "csv"
    assert fetched.json()["row_count"] == 50001
    assert fetched.json()["error"] == "Too many rows; narrow the filters."

    # Cannot see or modify another organization's report
    other_admin = client_as(permissions.REPORT_MANAGE, permissions.REPORT_READ, org_id=OTHER_ORG_ID)
    assert (await other_admin.patch(f"{BASE}/reports/{report['id']}", json={"name": "Cross org"})).status_code == 404
    assert (await other_admin.delete(f"{BASE}/reports/{report['id']}")).status_code == 404

    # Delete succeeds for owning org admin
    admin2 = client_as(permissions.REPORT_MANAGE)
    deleted = await admin2.delete(f"{BASE}/reports/{report['code']}")
    assert deleted.status_code == 204


async def test_invalid_source_columns_filters_or_format_return_422(client_as):
    admin = client_as(permissions.REPORT_MANAGE, permissions.REPORT_READ)

    # Unknown source
    bad_source = await admin.post(
        f"{BASE}/reports",
        json={"name": "Bad", "source": "payroll", "columns": ["amount"]},
    )
    assert bad_source.status_code == 422

    # Empty columns
    empty_cols = await admin.post(
        f"{BASE}/reports",
        json={"name": "Empty", "source": "sales", "columns": []},
    )
    assert empty_cols.status_code == 422

    # Forbidden/unknown column (`reason` on leave is explicitly excluded)
    leave_reason = await admin.post(
        f"{BASE}/reports",
        json={"name": "Leave Reasons", "source": "leave", "columns": ["employee_name", "reason"]},
    )
    assert leave_reason.status_code == 422

    # Unknown filter key
    bad_filter = await admin.post(
        f"{BASE}/reports",
        json={"name": "Bad Filter", "source": "tasks", "columns": ["code"], "filters": {"secret_field": "x"}},
    )
    assert bad_filter.status_code == 422

    # Reversed date range
    bad_range = await admin.post(
        f"{BASE}/reports",
        json={
            "name": "Bad Dates",
            "source": "expenses",
            "columns": ["description"],
            "filters": {"from_date": "2026-12-10", "to_date": "2026-12-01"},
        },
    )
    assert bad_range.status_code == 422

    # Valid source report rejects non-csv run format
    valid = await admin.post(
        f"{BASE}/reports",
        json={"name": "Expenses", "source": "expenses", "columns": ["expense_date", "amount"]},
    )
    assert valid.status_code == 201
    non_csv = await admin.post(
        f"{BASE}/reports/{valid.json()['code']}/runs",
        json={"parameters": {}, "format": "pdf"},
    )
    assert non_csv.status_code == 422

    # Unknown runtime parameter on source report is rejected
    bad_run_param = await admin.post(
        f"{BASE}/reports/{valid.json()['code']}/runs",
        json={"parameters": {"unknown_key": "1"}, "format": "csv"},
    )
    assert bad_run_param.status_code == 422

    # Non-catalog columns refused on every source (POST and PATCH)
    for src, valid_col in (("sales", "invoice_no"), ("tasks", "code"), ("leave", "employee_name"), ("expenses", "amount")):
        bad_post = await admin.post(
            f"{BASE}/reports",
            json={"name": f"Bad {src}", "source": src, "columns": [valid_col, "nonexistent_col"]},
        )
        assert bad_post.status_code == 422

    bad_patch = await admin.patch(
        f"{BASE}/reports/{valid.json()['id']}",
        json={"columns": ["nonexistent_col"]},
    )
    assert bad_patch.status_code == 422
