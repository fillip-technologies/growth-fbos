"""M7 Software development: sprints, requirements/backlog, PR links, releases & velocity."""
import uuid

import pytest

import permissions
from tests.test_permissions import BASE, client_as  # noqa: F401

pytestmark = pytest.mark.asyncio

DEV = f"{BASE}/dev"


async def test_sprints_requirements_pr_links_and_releases_flow(async_client):
    # Create & start sprint.
    sp = (
        await async_client.post(
            f"{DEV}/sprints",
            json={"name": "Sprint 42", "goal": "Launch OAuth2 SSO", "start_date": "2026-12-01", "end_date": "2026-12-14"},
        )
    )
    assert sp.status_code == 201, sp.text
    sprint = sp.json()
    assert sprint["status"] == "planned"
    assert (await async_client.post(f"{DEV}/sprints/{sprint['id']}/start")).json()["status"] == "active"

    # Create requirements in backlog, assign sprint, link PR, complete one story.
    r1 = (
        await async_client.post(
            f"{DEV}/requirements",
            json={"item_type": "story", "title": "OIDC Callback Handler", "priority": "high", "story_points": 5},
        )
    ).json()
    assert r1["req_key"].startswith("DEV-") and r1["status"] == "backlog"

    r2 = (
        await async_client.post(
            f"{DEV}/requirements",
            json={"item_type": "bug", "title": "Fix PKCE verifier padding", "priority": "critical", "story_points": 3},
        )
    ).json()

    assigned = (await async_client.post(f"{DEV}/requirements/{r1['id']}/assign-sprint", json={"sprint_id": sprint["id"]})).json()
    assert assigned["sprint_id"] == sprint["id"] and assigned["status"] == "ready"
    await async_client.post(f"{DEV}/requirements/{r2['id']}/assign-sprint", json={"sprint_id": sprint["id"]})

    # Link PR -> moves status to in_review cleanly and validates URL.
    assert (
        await async_client.post(f"{DEV}/requirements/{r1['id']}/link-pr", json={"pr_url": "not-a-url", "pr_status": "open"})
    ).status_code == 422
    linked = (
        await async_client.post(
            f"{DEV}/requirements/{r1['id']}/link-pr",
            json={"pr_url": "https://github.com/org/repo/pull/104", "pr_status": "merged"},
        )
    ).json()
    assert linked["pr_url"] == "https://github.com/org/repo/pull/104"

    # ETag required on PATCH; complete r1 -> sprint velocity captures 5 pts!
    assert (await async_client.patch(f"{DEV}/requirements/{r1['id']}", json={"status": "done"})).status_code == 428
    done_r1 = await async_client.patch(
        f"{DEV}/requirements/{r1['id']}",
        json={"status": "done"},
        headers={"If-Match": f'"{linked["version"]}"'},
    )
    assert done_r1.status_code == 200 and done_r1.json()["status"] == "done"

    completed = (await async_client.post(f"{DEV}/sprints/{sprint['id']}/complete")).json()
    assert completed["status"] == "completed" and completed["velocity_points"] == 5

    # Release to production with PR links & rollback check.
    rel = (
        await async_client.post(
            f"{DEV}/releases",
            json={
                "sprint_id": sprint["id"],
                "version_tag": "v2.4.0",
                "environment": "production",
                "release_notes": "OAuth2 SSO rollout",
                "pr_links": [{"url": "https://github.com/org/repo/pull/104", "repo": "fbos", "pr_number": 104}],
            },
        )
    )
    assert rel.status_code == 201 and rel.json()["status"] == "draft"
    release_id = rel.json()["id"]

    deployed = (await async_client.post(f"{DEV}/releases/{release_id}/deploy")).json()
    assert deployed["status"] == "released" and deployed["deployed_at"] is not None

    summary = (await async_client.get(f"{DEV}/summary")).json()
    assert (summary["total_requirements"], summary["done_count"], summary["production_releases"]) == (2, 1, 1)

    rolled = (await async_client.post(f"{DEV}/releases/{release_id}/rollback")).json()
    assert rolled["status"] == "rolled_back"


async def test_software_dev_permissions(client_as):
    reader = client_as(uuid.uuid4(), permissions.DEV_READ)
    assert (await reader.get(f"{DEV}/summary")).status_code == 200
    assert (await reader.get(f"{DEV}/requirements")).status_code == 200
    assert (await reader.post(f"{DEV}/requirements", json={"title": "Denied"})).status_code == 403
