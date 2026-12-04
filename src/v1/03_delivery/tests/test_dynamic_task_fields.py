"""
Dynamic, conditional, and repeatable task inputs:
- `entries` fields on task types (multiple structured rows, e.g. SEO audit findings)
- `show_when` conditional visibility at task level and per row
- Runtime `custom_fields` and `custom_entries` with assignee-defined field names
"""
import pytest

from tests.conftest import TEST_USER_ID
from tests.test_smoke import BASE, create_task, if_match, ok
from tests.test_task_types import UNIT, problems, start

pytestmark = pytest.mark.asyncio


SEO_AUDIT_TYPE = {
    "code": "seo_audit",
    "name": "SEO audit",
    "discipline": "seo",
    "requires_review": True,
    "fields": [
        {"key": "website_url", "label": "Website URL", "type": "url", "required": True},
        {
            "key": "audit_scope",
            "label": "Audit scope",
            "type": "choice",
            "options": ["full_site", "landing_pages"],
            "required": True,
        },
        {
            "key": "target_page_url",
            "label": "Primary landing page",
            "type": "url",
            "required": True,
            "show_when": {"input": "audit_scope", "values": ["landing_pages"]},
        },
        {
            "key": "escalation_note",
            "label": "Urgent escalation summary",
            "type": "text",
            "required_on_submit": True,
            "show_when": {"input": "priority", "values": ["p1"]},
        },
        {
            "key": "findings",
            "label": "Audit findings",
            "type": "entries",
            "required_on_submit": True,
            "allow_custom_fields": True,
            "fields": [
                {
                    "key": "problem_type",
                    "label": "Problem type",
                    "type": "choice",
                    "required": True,
                    "options": ["technical", "on_page", "backlinks"],
                },
                {
                    "key": "affected_url",
                    "label": "Affected URL",
                    "type": "url",
                    "required_on_submit": True,
                },
                {
                    "key": "status_code",
                    "label": "HTTP status",
                    "type": "integer",
                    "required": True,
                    "show_when": {"input": "problem_type", "values": ["technical"]},
                },
                {
                    "key": "meta_issue",
                    "label": "On-page issue",
                    "type": "text",
                    "required_on_submit": True,
                    "show_when": {"input": "problem_type", "values": ["on_page"]},
                },
            ],
        },
    ],
}


async def test_entries_type_validation_rules(async_client):
    bad_payloads = [
        {"code": "t1", "name": "T1", "fields": [{"key": "rows", "label": "Rows", "type": "entries", "fields": []}]},
        {
            "code": "t2",
            "name": "T2",
            "fields": [{"key": "note", "label": "Note", "type": "text", "allow_custom_fields": True}],
        },
        {
            "code": "t3",
            "name": "T3",
            "fields": [
                {
                    "key": "rows",
                    "label": "Rows",
                    "type": "entries",
                    "fields": [{"key": "custom_fields", "label": "CF", "type": "text"}],
                }
            ],
        },
        {
            "code": "t4",
            "name": "T4",
            "fields": [
                {
                    "key": "rows",
                    "label": "Rows",
                    "type": "entries",
                    "fields": [
                        {"key": "a", "label": "A", "type": "text"},
                        {"key": "a", "label": "Again", "type": "text"},
                    ],
                }
            ],
        },
        {
            "code": "t5",
            "name": "T5",
            "fields": [
                {
                    "key": "rows",
                    "label": "Rows",
                    "type": "entries",
                    "fields": [{"key": "title", "label": "Title", "type": "text"}],
                },
                {"key": "extra", "label": "Extra", "type": "text", "show_when": {"input": "rows", "values": ["x"]}},
            ],
        },
    ]
    for payload in bad_payloads:
        res = await async_client.post(f"{BASE}/task-types", json=payload)
        assert res.status_code == 422, payload


async def test_seo_audit_entries_conditional_fields_and_review_rework(async_client):
    await ok(await async_client.post(f"{BASE}/task-types", json=SEO_AUDIT_TYPE), 201)

    # Full-site scope hides required `target_page_url`, so create succeeds without it.
    task = await create_task(
        async_client,
        task_type_code="seo_audit",
        subject=None,
        priority="p3",
        assignee_user_id=str(TEST_USER_ID),
        attributes={"website_url": "https://example.com", "audit_scope": "full_site"},
    )
    assert task["attributes"]["audit_scope"] == "full_site"

    # Landing-pages scope makes `target_page_url` visible and required.
    missing_target = await async_client.post(
        f"{BASE}/tasks",
        json={
            "title": "Landing page audit",
            "task_type_code": "seo_audit",
            "owning_unit_id": UNIT,
            "attributes": {"website_url": "https://example.com", "audit_scope": "landing_pages"},
        },
    )
    assert problems(missing_target) == {"attributes.target_page_url": "Primary landing page is required"}

    task = await start(async_client, task)

    # Invalid conditional sub-field & missing required technical `status_code` fail with row pointers.
    bad_rows = await async_client.patch(
        f"{BASE}/tasks/{task['id']}",
        json={
            "attributes": {
                "findings": [
                    {"problem_type": "technical", "affected_url": "not-a-url"},
                    {"problem_type": "on_page", "affected_url": "https://example.com/pricing"},
                ]
            }
        },
        headers=if_match(task),
    )
    row_issues = problems(bad_rows)
    assert set(row_issues) == {
        "attributes.findings.0.affected_url",
        "attributes.findings.0.status_code",
    }

    # Add two findings of different problem types plus per-row custom fields while in progress.
    updated = await ok(
        await async_client.patch(
            f"{BASE}/tasks/{task['id']}",
            json={
                "attributes": {
                    "findings": [
                        {
                            "problem_type": "technical",
                            "affected_url": "https://example.com/broken",
                            "status_code": 404,
                            "custom_fields": [{"name": "Redirect target", "type": "url", "value": "https://example.com/new"}],
                        },
                        {
                            "problem_type": "on_page",
                            "affected_url": "https://example.com/blog",
                            # `meta_issue` missing on purpose; required_on_submit blocks submit, not mid-work save.
                        },
                    ]
                }
            },
            headers=if_match(task),
        )
    )
    assert len(updated["attributes"]["findings"]) == 2
    assert updated["attributes"]["findings"][0]["custom_fields"][0]["name"] == "Redirect target"

    # Submit refuses because item 2's conditional `meta_issue` is required_on_submit when `problem_type == "on_page"`.
    incomplete_submit = await async_client.post(f"{BASE}/tasks/{task['id']}/submit", json={}, headers=if_match(updated))
    assert problems(incomplete_submit) == {"attributes.findings.1.meta_issue": "On-page issue is needed before submitting (item 2)"}

    # Fill `meta_issue` and submit -> priority p3 hides `escalation_note`, so submit succeeds.
    submitted = await ok(
        await async_client.post(
            f"{BASE}/tasks/{task['id']}/submit",
            json={
                "attributes": {
                    "findings": [
                        updated["attributes"]["findings"][0],
                        {
                            "problem_type": "on_page",
                            "affected_url": "https://example.com/blog",
                            "meta_issue": "Missing H1 and canonical tag",
                        },
                    ]
                }
            },
            headers=if_match(updated),
        )
    )
    assert submitted["status"] in ("submitted", "in_review")
    assert "escalation_note" not in submitted["attributes"]

    # Reviewer sends it back for rework -> assignee updates findings & switches to p1 -> `escalation_note` is now required on submit.
    await ok(
        await async_client.post(
            f"{BASE}/tasks/{submitted['id']}/reviews",
            json={"result": "fail", "feedback": "Add backlink findings and escalate"},
        ),
        201,
    )
    reworked = await ok(await async_client.get(f"{BASE}/tasks/{submitted['id']}"))
    assert reworked["status"] == "rework"

    reopened = await start(async_client, reworked)
    added_third = await ok(
        await async_client.patch(
            f"{BASE}/tasks/{reopened['id']}",
            json={
                "priority": "p1",
                "attributes": {
                    "findings": [
                        *reopened["attributes"]["findings"],
                        {"problem_type": "backlinks", "affected_url": "https://spam.example.com"},
                    ]
                },
            },
            headers=if_match(reopened),
        )
    )
    assert len(added_third["attributes"]["findings"]) == 3

    needs_escalation = await async_client.post(f"{BASE}/tasks/{added_third['id']}/submit", json={}, headers=if_match(added_third))
    assert problems(needs_escalation) == {"attributes.escalation_note": "Urgent escalation summary is needed before submitting"}

    resubmitted = await ok(
        await async_client.post(
            f"{BASE}/tasks/{added_third['id']}/submit",
            json={"attributes": {"escalation_note": "Disavow list ready for client approval"}},
            headers=if_match(added_third),
        )
    )
    await ok(await async_client.post(f"{BASE}/tasks/{resubmitted['id']}/reviews", json={"result": "pass"}), 201)
    finished = await ok(await async_client.get(f"{BASE}/tasks/{resubmitted['id']}"))
    assert finished["status"] == "done"


async def test_runtime_custom_fields_and_custom_entries_on_plain_task(async_client):
    plain = await create_task(async_client, task_type_code="task", subject=None, assignee_user_id=str(TEST_USER_ID))
    plain = await start(async_client, plain)

    # Reject duplicate custom field names or wrong typed values.
    bad_cf = await async_client.patch(
        f"{BASE}/tasks/{plain['id']}",
        json={
            "attributes": {
                "custom_fields": [
                    {"name": "Audit Tool", "type": "text", "value": "Screaming Frog"},
                    {"name": "audit tool", "type": "text", "value": "Ahrefs"},
                    {"name": "Report Link", "type": "url", "value": "bad-url"},
                ]
            }
        },
        headers=if_match(plain),
    )
    assert set(problems(bad_cf)) == {
        "attributes.custom_fields.1.name",
        "attributes.custom_fields.2.value",
    }

    # Add task-level custom fields and ad-hoc multi-field entries at any point.
    updated = await ok(
        await async_client.patch(
            f"{BASE}/tasks/{plain['id']}",
            json={
                "attributes": {
                    "custom_fields": [
                        {"name": "Website URL", "type": "url", "value": "https://client.example.com"},
                        {"name": "Follow-up count", "type": "integer", "value": 3},
                    ],
                    "custom_entries": [
                        {
                            "entry_type": "Core Web Vitals",
                            "title": "Slow LCP on mobile",
                            "custom_fields": [
                                {"name": "LCP (seconds)", "type": "number", "value": 4.8},
                                {"name": "Blocking script", "type": "text", "value": "analytics.js"},
                            ],
                        },
                        {
                            "entry_type": "Content",
                            "title": "Duplicate titles on 14 posts",
                            "custom_fields": [{"name": "Sample URL", "type": "url", "value": "https://client.example.com/posts"}],
                        },
                    ],
                }
            },
            headers=if_match(plain),
        )
    )
    assert len(updated["attributes"]["custom_fields"]) == 2
    assert len(updated["attributes"]["custom_entries"]) == 2
    assert updated["attributes"]["custom_entries"][0]["entry_type"] == "Core Web Vitals"

    # Empty list removes custom_entries cleanly while leaving custom_fields intact.
    cleared = await ok(
        await async_client.patch(
            f"{BASE}/tasks/{plain['id']}",
            json={"attributes": {"custom_entries": []}},
            headers=if_match(updated),
        )
    )
    assert "custom_entries" not in cleared["attributes"]
    assert len(cleared["attributes"]["custom_fields"]) == 2


async def test_custom_workflow_step_sends_back_flag_and_status_history_note(async_client):
    stages = [
        {"code": "work", "name": "Do work", "seq": 1, "stage_type": "start", "status_category": "in_progress"},
        {"code": "check", "name": "QA Check", "seq": 2, "stage_type": "normal", "status_category": "in_review"},
        {"code": "done", "name": "Done", "seq": 3, "stage_type": "end", "status_category": "done"},
    ]
    transitions = [
        {"code": "submit", "name": "Ready for QA", "from": "work", "to": "check", "trigger_type": "manual"},
        # Custom transition name with none of the legacy SENDS_BACK keywords.
        {"code": "loop_to_work", "name": "Layout polish", "from": "check", "to": "work", "trigger_type": "manual"},
        {"code": "finish", "name": "Ship it", "from": "check", "to": "done", "trigger_type": "manual"},
    ]
    await ok(
        await async_client.post(
            f"{BASE}/workflow/definitions",
            json={"code": "custom-qa", "name": "Custom QA", "subject_type": "task.task"},
        ),
        201,
    )
    await ok(
        await async_client.post(
            f"{BASE}/workflow/definitions/custom-qa/versions",
            json={"stages": stages, "transitions": transitions},
        ),
        201,
    )
    await ok(
        await async_client.post(f"{BASE}/workflow/definitions/custom-qa/versions/1/publish", headers={"If-Match": '"1"'})
    )
    task_type = await ok(
        await async_client.post(
            f"{BASE}/task-types",
            json={"code": "custom_qa_task", "name": "Custom QA Task"},
        ),
        201,
    )
    await ok(
        await async_client.put(f"{BASE}/task-types/{task_type['id']}/workflow", json={"definition_code": "custom-qa"})
    )

    task = await create_task(async_client, task_type_code="custom_qa_task", assignee_user_id=str(TEST_USER_ID))
    task = await ok(
        await async_client.post(
            f"{BASE}/tasks/{task['id']}/transitions",
            json={"transition_code": "submit"},
            headers=if_match(task),
        )
    )

    steps = (await ok(await async_client.get(f"{BASE}/tasks/{task['id']}/transitions")))["data"]
    by_code = {s["code"]: s for s in steps}
    assert by_code["loop_to_work"]["sends_back"] is True
    assert by_code["finish"]["sends_back"] is False

    stage_board = await ok(
        await async_client.get(f"{BASE}/tasks/board", params={"group_by": "stage", "workflow": "custom-qa"})
    )
    check_col = next(c for c in stage_board["columns"] if c["key"] == "check")
    board_steps = {s["code"]: s for s in check_col["steps"]}
    assert board_steps["loop_to_work"]["sends_back"] is True
    assert board_steps["finish"]["sends_back"] is False

    sent_back = await ok(
        await async_client.post(
            f"{BASE}/tasks/{task['id']}/transitions",
            json={"transition_code": "loop_to_work", "reason": "Spacing off on mobile"},
            headers=if_match(task),
        )
    )
    assert sent_back["review_round"] == 1

    history = (await ok(await async_client.get(f"{BASE}/tasks/{task['id']}/history")))["data"]
    assert "Spacing off on mobile" in history[-1]["reason"]
