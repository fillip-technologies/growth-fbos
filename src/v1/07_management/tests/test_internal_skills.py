"""GET /internal/skills: the organization's skills catalog, for People's course and JD checks."""

import uuid

import pytest

from models.resource import Skill
from tests.conftest import TEST_ORG_ID

pytestmark = pytest.mark.asyncio

URL = "/api/management/v1/internal/skills"


async def test_lists_skills_for_the_organization_ordered_by_code(async_client, db_session):
    db_session.add_all([
        Skill(organization_id=TEST_ORG_ID, code="SEC-101", name="Security Basics", category="security"),
        Skill(organization_id=TEST_ORG_ID, code="PY-101", name="Python", category="technical"),
        Skill(organization_id=uuid.uuid4(), code="OTHER-1", name="Other Org", category="technical"),
    ])
    await db_session.flush()

    res = await async_client.get(URL, params={"organization_id": str(TEST_ORG_ID)})
    assert res.status_code == 200, res.text
    body = res.json()
    assert [row["code"] for row in body] == ["PY-101", "SEC-101"]
    assert body[0]["name"] == "Python" and body[0]["category"] == "technical"


async def test_returns_empty_list_when_organization_has_no_skills(async_client):
    res = await async_client.get(URL, params={"organization_id": str(uuid.uuid4())})
    assert res.status_code == 200
    assert res.json() == []
