"""
Growing the permission catalog: codes added later (a new service's permissions) reach the
organizations that already exist. `admin` holders get every new code organization-wide;
the `member` preset gets the new member codes (reads, sending requests), and so does
everyone holding it, in the scope each of them was given it.
"""
from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import delete, select

from models.rbac import Permission, Role, RoleAssignment, RolePermission
from models.user_permission import UserPermission
from services import permission_catalog
from services.organization_service import organization_service
from tests.conftest import TEST_ORG_ID
from tests.test_user_access import make_units, make_user

NEW_CODES = [("test.widget.read", "test", "View widgets"), ("test.widget.write", "test", "Change widgets")]


async def preset(db_session, code: str) -> Role:
    return (
        await db_session.execute(select(Role).where(Role.organization_id == TEST_ORG_ID, Role.code == code))
    ).scalar_one()


async def assign(db_session, user, role: Role, scope_unit_id=None, self_only=False, valid_to=None) -> None:
    db_session.add(RoleAssignment(
        id=uuid.uuid4(), organization_id=TEST_ORG_ID, user_id=user.id, role_id=role.id,
        scope_unit_id=scope_unit_id, self_only=self_only, valid_to=valid_to, reason="test",
    ))
    await db_session.commit()


async def grants_of(db_session, user_id: uuid.UUID, code: str) -> list[UserPermission]:
    return list((
        await db_session.execute(
            select(UserPermission).where(UserPermission.user_id == user_id, UserPermission.permission_code == code)
        )
    ).unique().scalars())


@pytest.mark.asyncio
async def test_new_read_codes_reach_member_presets_and_their_holders(async_client, db_session, monkeypatch):
    units = await make_units(async_client)
    first_admin = await make_user(db_session, "first-admin@example.com")
    await organization_service.bootstrap_org(db_session, TEST_ORG_ID, admin_user_id=first_admin.id)
    await db_session.commit()
    admin_role, member_role = await preset(db_session, "admin"), await preset(db_session, "member")

    member = await make_user(db_session, "member@example.com")
    await assign(db_session, member, member_role)
    team_member = await make_user(db_session, "team-member@example.com")
    await assign(db_session, team_member, member_role, scope_unit_id=uuid.UUID(units["DEPT-A"]), self_only=True)
    former_member = await make_user(db_session, "former-member@example.com")
    expired = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
    await assign(db_session, former_member, member_role, valid_to=expired)
    # Holds both presets organization-wide: the admin top-up already grants the read code.
    admin_and_member = await make_user(db_session, "both@example.com")
    await assign(db_session, admin_and_member, admin_role)
    await assign(db_session, admin_and_member, member_role)
    # Read before expire_all(): an expired instance would reload synchronously.
    member_role_id = member_role.id
    member_id, team_member_id, former_member_id, admin_and_member_id = (
        member.id, team_member.id, former_member.id, admin_and_member.id,
    )

    monkeypatch.setattr(permission_catalog, "PERMISSION_CATALOG", [*permission_catalog.PERMISSION_CATALOG, *NEW_CODES])
    added = await permission_catalog.ensure_permission_catalog(db_session)
    await db_session.commit()
    db_session.expire_all()

    assert sorted(added) == ["test.widget.read", "test.widget.write"]
    member_codes = {rp.permission_code for rp in (await preset(db_session, "member")).role_permissions}
    assert "test.widget.read" in member_codes
    assert "test.widget.write" not in member_codes

    [org_wide] = await grants_of(db_session, member_id, "test.widget.read")
    assert (org_wide.scope_unit_id, org_wide.self_only, org_wide.source_role_id) == (None, False, member_role_id)
    assert await grants_of(db_session, member_id, "test.widget.write") == []

    [scoped] = await grants_of(db_session, team_member_id, "test.widget.read")
    assert (scoped.scope_unit_id, scoped.self_only) == (uuid.UUID(units["DEPT-A"]), True)

    assert await grants_of(db_session, former_member_id, "test.widget.read") == []

    assert len(await grants_of(db_session, admin_and_member_id, "test.widget.read")) == 1
    assert len(await grants_of(db_session, admin_and_member_id, "test.widget.write")) == 1

    # Nothing new the second time: revocations made after the top-up stick.
    assert await permission_catalog.ensure_permission_catalog(db_session) == []



@pytest.mark.asyncio
async def test_a_new_member_action_code_reaches_member_presets_and_their_holders(async_client, db_session, monkeypatch):
    """Not only reads: a code members may use (like sending requests) reaches existing members too."""
    first_admin = await make_user(db_session, "first-admin@example.com")
    await organization_service.bootstrap_org(db_session, TEST_ORG_ID, admin_user_id=first_admin.id)
    await db_session.commit()
    member = await make_user(db_session, "member@example.com")
    await assign(db_session, member, await preset(db_session, "member"))
    member_id = member.id

    request_code = ("test.widget.request", "test", "Ask for widgets")
    monkeypatch.setattr(permission_catalog, "PERMISSION_CATALOG", [*permission_catalog.PERMISSION_CATALOG, request_code])
    monkeypatch.setattr(permission_catalog, "MEMBER_ACTION_CODES", {*permission_catalog.MEMBER_ACTION_CODES, "test.widget.request"})
    assert await permission_catalog.ensure_permission_catalog(db_session) == ["test.widget.request"]
    await db_session.commit()
    db_session.expire_all()

    member_codes = {rp.permission_code for rp in (await preset(db_session, "member")).role_permissions}
    # A new organization's preset has delivery's request code from the start.
    assert {"test.widget.request", "delivery.task.request"} <= member_codes
    assert len(await grants_of(db_session, member_id, "test.widget.request")) == 1

def test_member_preset_leaves_out_sensitive_reads():
    # Approval requests show deals, discounts and costs company-wide: granted per person instead.
    codes = ["control.approval.read", "control.sla.read", "control.sla.write", "identity.audit_log.read"]
    assert permission_catalog.member_permission_codes(codes) == ["control.sla.read"]


def test_members_may_send_requests_and_keep_personal_tasks_but_not_manage_tasks():
    codes = ["delivery.task.read", "delivery.task.request", "delivery.task.personal", "delivery.task.write", "delivery.task.review"]
    assert permission_catalog.member_permission_codes(codes) == [
        "delivery.task.read", "delivery.task.request", "delivery.task.personal",
    ]


def test_inventory_reads_that_show_costs_or_every_customer_stay_out_of_the_member_preset():
    catalog_codes = [code for code, _, _ in permission_catalog.PERMISSION_CATALOG]
    member_codes = set(permission_catalog.member_permission_codes(catalog_codes))
    for code in (
        "inventory.cost.read", "inventory.purchase_order.read", "inventory.repair_order.read",
        "inventory.disposal.read", "inventory.report.read",
    ):
        assert code in catalog_codes
        assert code not in member_codes
    assert "inventory.device.read" in member_codes


def test_ad_campaign_read_joins_member_and_manage_stays_out():
    catalog_codes = [code for code, _, _ in permission_catalog.PERMISSION_CATALOG]
    member_codes = set(permission_catalog.member_permission_codes(catalog_codes))
    assert "revenue.campaign.read" in catalog_codes
    assert "revenue.campaign.manage" in catalog_codes
    assert "revenue.campaign.read" in member_codes
    assert "revenue.campaign.manage" not in member_codes


def test_mail_send_joins_member_and_mail_admin_codes_stay_out():
    catalog_codes = [code for code, _, _ in permission_catalog.PERMISSION_CATALOG]
    member_codes = set(permission_catalog.member_permission_codes(catalog_codes))
    for code in (
        "communication.mail_account.manage",
        "communication.mail.send",
        "communication.mail_log.read",
    ):
        assert code in catalog_codes
    assert "communication.mail.send" in member_codes
    assert "communication.mail_account.manage" not in member_codes
    assert "communication.mail_log.read" not in member_codes


def test_vault_read_joins_member_and_write_manage_stay_out():
    catalog_codes = [code for code, _, _ in permission_catalog.PERMISSION_CATALOG]
    member_codes = set(permission_catalog.member_permission_codes(catalog_codes))
    for code in (
        "assets.vault.read",
        "assets.vault.write",
        "assets.vault.manage",
    ):
        assert code in catalog_codes
    assert "assets.vault.read" in member_codes
    assert "assets.vault.write" not in member_codes
    assert "assets.vault.manage" not in member_codes


def test_meeting_read_joins_member_and_write_manage_stay_out():
    catalog_codes = [code for code, _, _ in permission_catalog.PERMISSION_CATALOG]
    member_codes = set(permission_catalog.member_permission_codes(catalog_codes))
    for code in (
        "management.meeting.read",
        "management.meeting.write",
        "management.meeting.manage",
    ):
        assert code in catalog_codes
    assert "management.meeting.read" in member_codes
    assert "management.meeting.write" not in member_codes
    assert "management.meeting.manage" not in member_codes


@pytest.mark.asyncio
async def test_a_code_that_splits_off_another_reaches_its_roles_and_holders(async_client, db_session, monkeypatch):
    """A custom HR role with `people.employee.manage` picks up the job description codes, and so do its holders."""
    units = await make_units(async_client)
    first_admin = await make_user(db_session, "first-admin@example.com")
    await organization_service.bootstrap_org(db_session, TEST_ORG_ID, admin_user_id=first_admin.id)
    hr_role = Role(id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="hr", name="HR")
    db_session.add(hr_role)
    await db_session.flush()
    db_session.add(RolePermission(role_id=hr_role.id, permission_code="people.employee.manage"))
    await db_session.commit()

    hr_head = await make_user(db_session, "hr-head@example.com")
    dept_hr = await make_user(db_session, "dept-hr@example.com")
    former_hr = await make_user(db_session, "former-hr@example.com")
    clerk = await make_user(db_session, "clerk@example.com")
    expired = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
    dept = uuid.UUID(units["DEPT-A"])
    for user, scope, self_only, valid_to in (
        (hr_head, None, False, None),
        (dept_hr, dept, True, None),
        (former_hr, None, False, expired),
    ):
        db_session.add(UserPermission(
            organization_id=TEST_ORG_ID, user_id=user.id, permission_code="people.employee.manage",
            scope_unit_id=scope, self_only=self_only, source_role_id=hr_role.id, valid_to=valid_to,
        ))
    db_session.add(UserPermission(
        organization_id=TEST_ORG_ID, user_id=clerk.id, permission_code="people.employee.read", scope_unit_id=None,
    ))
    await db_session.commit()
    hr_role_id, hr_head_id, dept_hr_id, former_hr_id, clerk_id = hr_role.id, hr_head.id, dept_hr.id, former_hr.id, clerk.id

    # As on an Identity that does not know the job description codes yet.
    new_codes = set(permission_catalog.GRANTED_WITH)
    await db_session.execute(delete(UserPermission).where(UserPermission.permission_code.in_(new_codes)))
    await db_session.execute(delete(RolePermission).where(RolePermission.permission_code.in_(new_codes)))
    await db_session.execute(delete(Permission).where(Permission.code.in_(new_codes)))
    await db_session.commit()

    assert sorted(await permission_catalog.ensure_permission_catalog(db_session)) == sorted(new_codes)
    await db_session.commit()
    db_session.expire_all()

    hr_only_codes = {
        code for code, target in permission_catalog.GRANTED_WITH.items() if target == "people.employee.manage"
    }
    hr_codes = set((
        await db_session.execute(select(RolePermission.permission_code).where(RolePermission.role_id == hr_role_id))
    ).scalars())
    assert hr_only_codes <= hr_codes
    for code in hr_only_codes:
        [head_grant] = await grants_of(db_session, hr_head_id, code)
        assert (head_grant.scope_unit_id, head_grant.self_only, head_grant.source_role_id) == (None, False, hr_role_id)
        [dept_grant] = await grants_of(db_session, dept_hr_id, code)
        assert (dept_grant.scope_unit_id, dept_grant.self_only) == (dept, True)
        assert await grants_of(db_session, former_hr_id, code) == []
        assert await grants_of(db_session, clerk_id, code) == []

    # Only the first time: a revocation made afterwards sticks.
    await db_session.execute(delete(UserPermission).where(UserPermission.user_id == hr_head_id, UserPermission.permission_code.in_(new_codes)))
    await db_session.commit()
    assert await permission_catalog.ensure_permission_catalog(db_session) == []
    assert await grants_of(db_session, hr_head_id, "people.job_description.manage") == []


def test_training_codes_and_hr_skill_reads_are_wired_in_catalog():
    catalog_codes = {code for code, _, _ in permission_catalog.PERMISSION_CATALOG}
    member_codes = set(permission_catalog.member_permission_codes(list(catalog_codes)))
    assert {"people.training.read", "people.training.manage"} <= catalog_codes
    assert "people.training.read" in permission_catalog.SENSITIVE_READ_CODES
    assert "people.training.read" not in member_codes
    assert ("people.training.read", True) in permission_catalog.EVERYONE_HOLDS
    assert ("people.leave.apply", True) in permission_catalog.EVERYONE_HOLDS
    for code in (
        "people.training.read",
        "people.training.manage",
        "management.skill.read",
        "management.resource.read",
    ):
        assert permission_catalog.GRANTED_WITH[code] == "people.employee.manage"


def test_knowledge_codes_are_wired_in_catalog():
    catalog_codes = {code for code, _, _ in permission_catalog.PERMISSION_CATALOG}
    member_codes = set(permission_catalog.member_permission_codes(list(catalog_codes)))
    assert {"delivery.knowledge.read", "delivery.knowledge.write", "delivery.knowledge.manage"} <= catalog_codes
    assert "delivery.knowledge.read" not in permission_catalog.SENSITIVE_READ_CODES
    assert "delivery.knowledge.read" in member_codes
    assert "delivery.knowledge.write" not in member_codes
    assert "delivery.knowledge.manage" not in member_codes
    assert permission_catalog.GRANTED_WITH["delivery.knowledge.write"] == "delivery.support.write"
    assert permission_catalog.GRANTED_WITH["delivery.knowledge.manage"] == "delivery.support.write"


@pytest.mark.asyncio
async def test_knowledge_codes_reach_support_write_holders(async_client, db_session):
    first_admin = await make_user(db_session, "first-admin-kb@example.com")
    await organization_service.bootstrap_org(db_session, TEST_ORG_ID, admin_user_id=first_admin.id)
    support_role = Role(id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="support_lead", name="Support lead")
    db_session.add(support_role)
    await db_session.flush()
    db_session.add(RolePermission(role_id=support_role.id, permission_code="delivery.support.write"))
    lead = await make_user(db_session, "support-lead@example.com")
    db_session.add(UserPermission(
        organization_id=TEST_ORG_ID, user_id=lead.id, permission_code="delivery.support.write",
        source_role_id=support_role.id,
    ))
    await db_session.commit()
    support_role_id, lead_id = support_role.id, lead.id

    kb_codes = {"delivery.knowledge.write", "delivery.knowledge.manage"}
    await db_session.execute(delete(UserPermission).where(UserPermission.permission_code.in_(kb_codes)))
    await db_session.execute(delete(RolePermission).where(RolePermission.permission_code.in_(kb_codes)))
    await db_session.execute(delete(Permission).where(Permission.code.in_(kb_codes)))
    await db_session.commit()

    added = await permission_catalog.ensure_permission_catalog(db_session)
    await db_session.commit()
    assert kb_codes <= set(added)

    role_codes = set((
        await db_session.execute(select(RolePermission.permission_code).where(RolePermission.role_id == support_role_id))
    ).scalars())
    assert kb_codes <= role_codes
    for code in kb_codes:
        assert len(await grants_of(db_session, lead_id, code)) == 1


def test_committee_codes_are_wired_in_catalog():
    catalog_codes = {code for code, _, _ in permission_catalog.PERMISSION_CATALOG}
    member_codes = set(permission_catalog.member_permission_codes(list(catalog_codes)))
    assert {"management.committee.read", "management.committee.manage"} <= catalog_codes
    assert "management.committee.read" not in permission_catalog.SENSITIVE_READ_CODES
    assert "management.committee.read" in member_codes
    assert "management.committee.manage" not in member_codes
    assert permission_catalog.GRANTED_WITH["management.committee.manage"] == "management.meeting.manage"


def test_revenue_key_account_and_segment_codes_are_wired_in_catalog():
    catalog_codes = {code for code, _, _ in permission_catalog.PERMISSION_CATALOG}
    member_codes = set(permission_catalog.member_permission_codes(list(catalog_codes)))
    assert {"revenue.key_account.manage", "revenue.market_segment.manage"} <= catalog_codes
    assert "revenue.key_account.manage" not in member_codes
    assert "revenue.market_segment.manage" not in member_codes
    assert permission_catalog.GRANTED_WITH["revenue.key_account.manage"] == "revenue.lead.assign"


LEDGER_CODES = {"finance.ledger.read", "finance.ledger.manage", "finance.journal.write", "finance.period.close"}


async def _role_codes(db_session, role_id) -> set[str]:
    return set((
        await db_session.execute(select(RolePermission.permission_code).where(RolePermission.role_id == role_id))
    ).scalars())


def test_ledger_codes_are_wired_and_reading_the_books_stays_out_of_the_member_preset():
    catalog = {code for code, _, _ in permission_catalog.PERMISSION_CATALOG}
    assert LEDGER_CODES <= catalog
    assert "finance.ledger.read" not in permission_catalog.member_permission_codes(sorted(catalog))


@pytest.mark.asyncio
async def test_a_new_organization_gets_the_accountant_preset(async_client, db_session):
    first_admin = await make_user(db_session, "first-admin-books@example.com")
    await organization_service.bootstrap_org(db_session, TEST_ORG_ID, admin_user_id=first_admin.id)
    await db_session.commit()
    codes = await _role_codes(db_session, (await preset(db_session, "accountant")).id)
    assert LEDGER_CODES | {"finance.expense.approve", "revenue.invoice.read", "revenue.tds_receivable.read"} <= codes
    assert not {code for code in codes if code.startswith(("people.", "identity."))}
    assert "revenue.invoice.write" not in codes
    assert "finance.period.lock" not in codes  # administrators only
    assert "finance.period.lock" in await _role_codes(db_session, (await preset(db_session, "admin")).id)


@pytest.mark.asyncio
async def test_existing_organizations_get_the_accountant_preset_once_when_the_ledger_arrives(async_client, db_session):
    first_admin = await make_user(db_session, "first-admin-books2@example.com")
    await organization_service.bootstrap_org(db_session, TEST_ORG_ID, admin_user_id=first_admin.id)
    await db_session.commit()
    # As before the ledger: no accountant preset and no ledger codes.
    accountant = await preset(db_session, "accountant")
    await db_session.execute(delete(RolePermission).where(RolePermission.role_id == accountant.id))
    await db_session.execute(delete(Role).where(Role.id == accountant.id))
    await db_session.execute(delete(UserPermission).where(UserPermission.permission_code.in_(LEDGER_CODES)))
    await db_session.execute(delete(RolePermission).where(RolePermission.permission_code.in_(LEDGER_CODES)))
    await db_session.execute(delete(Permission).where(Permission.code.in_(LEDGER_CODES)))
    await db_session.commit()

    added = await permission_catalog.ensure_permission_catalog(db_session)
    await db_session.commit()
    assert LEDGER_CODES <= set(added)
    role = await preset(db_session, "accountant")
    assert LEDGER_CODES <= await _role_codes(db_session, role.id)

    # Deleted by the administrator afterwards: the next seed does not bring it back.
    await db_session.execute(delete(RolePermission).where(RolePermission.role_id == role.id))
    await db_session.execute(delete(Role).where(Role.id == role.id))
    await db_session.commit()
    await permission_catalog.ensure_permission_catalog(db_session)
    await db_session.commit()
    left = (await db_session.execute(
        select(Role.id).where(Role.organization_id == TEST_ORG_ID, Role.code == "accountant")
    )).scalars().all()
    assert left == []


@pytest.mark.asyncio
async def test_subscription_codes_granted_from_client_service_and_accountant(async_client, db_session):
    first_admin = await make_user(db_session, "first-admin-subs@example.com")
    await organization_service.bootstrap_org(db_session, TEST_ORG_ID, admin_user_id=first_admin.id)
    await db_session.commit()

    sub_codes = {"finance.subscription.read", "finance.subscription.write"}
    custom = Role(id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="ops_services", name="Ops Services", is_system=False, version=1)
    db_session.add(custom)
    await db_session.flush()
    db_session.add(RolePermission(role_id=custom.id, permission_code="revenue.client_service.read"))
    db_session.add(RolePermission(role_id=custom.id, permission_code="revenue.client_service.write"))

    # Simulate before finance.subscription.* entered the catalog.
    await db_session.execute(delete(UserPermission).where(UserPermission.permission_code.in_(sub_codes)))
    await db_session.execute(delete(RolePermission).where(RolePermission.permission_code.in_(sub_codes)))
    await db_session.execute(delete(Permission).where(Permission.code.in_(sub_codes)))
    await db_session.commit()

    added = await permission_catalog.ensure_permission_catalog(db_session)
    await db_session.commit()
    assert sub_codes <= set(added)
    assert sub_codes <= await _role_codes(db_session, custom.id)
    accountant_codes = await _role_codes(db_session, (await preset(db_session, "accountant")).id)
    assert "finance.subscription.read" in accountant_codes
    assert "finance.subscription.write" not in accountant_codes
    member_codes = await _role_codes(db_session, (await preset(db_session, "member")).id)
    # Existing member role holds revenue.client_service.read, so GRANTED_WITH preserves its read access.
    assert "finance.subscription.read" in member_codes
    assert "finance.subscription.write" not in member_codes
    # New member presets exclude it (it is in SENSITIVE_READ_CODES).
    assert "finance.subscription.read" not in permission_catalog.member_permission_codes(["finance.subscription.read"])


@pytest.mark.asyncio
async def test_gateway_manage_is_admin_only():
    catalog = [code for code, _, _ in permission_catalog.PERMISSION_CATALOG]
    assert "finance.gateway.manage" in catalog
    assert "finance.gateway.manage" not in permission_catalog.accountant_permission_codes(catalog)
    assert "finance.gateway.manage" not in permission_catalog.member_permission_codes(catalog)
    assert "finance.gateway.manage" not in permission_catalog.GRANTED_WITH


@pytest.mark.asyncio
async def test_payment_import_is_admin_only():
    catalog = [code for code, _, _ in permission_catalog.PERMISSION_CATALOG]
    assert "finance.payment.import" in catalog
    assert "finance.payment.import" not in permission_catalog.accountant_permission_codes(catalog)
    assert "finance.payment.import" not in permission_catalog.member_permission_codes(catalog)
    assert "finance.payment.import" not in permission_catalog.GRANTED_WITH


@pytest.mark.asyncio
async def test_expense_import_is_admin_only():
    catalog = [code for code, _, _ in permission_catalog.PERMISSION_CATALOG]
    assert "finance.expense.import" in catalog
    assert "finance.expense.import" not in permission_catalog.accountant_permission_codes(catalog)
    assert "finance.expense.import" not in permission_catalog.member_permission_codes(catalog)
    assert "finance.expense.import" not in permission_catalog.GRANTED_WITH


@pytest.mark.asyncio
async def test_a_later_accountant_code_reaches_the_people_already_holding_the_preset(async_client, db_session):
    first_admin = await make_user(db_session, "first-admin-later@example.com")
    accountant = await make_user(db_session, "accountant-later@example.com")
    await organization_service.bootstrap_org(db_session, TEST_ORG_ID, admin_user_id=first_admin.id)
    role = await preset(db_session, "accountant")
    db_session.add(RoleAssignment(
        organization_id=TEST_ORG_ID, user_id=accountant.id, role_id=role.id, scope_unit_id=None, self_only=False,
    ))
    await db_session.commit()

    await permission_catalog._top_up_preset(db_session, "accountant", ["finance.journal.approve_test"])
    granted = set((await db_session.execute(
        select(UserPermission.permission_code).where(UserPermission.user_id == accountant.id)
    )).scalars())
    assert "finance.journal.approve_test" in granted


def test_revenue_prospect_codes_are_wired_in_catalog():
    catalog_codes = {code for code, _, _ in permission_catalog.PERMISSION_CATALOG}
    member_codes = set(permission_catalog.member_permission_codes(list(catalog_codes)))
    codes = {
        "revenue.prospect.read", "revenue.prospect.write", "revenue.prospect.spend_credits",
        "revenue.prospect.reveal_mobile", "revenue.prospect.manage",
    }
    assert codes <= catalog_codes
    # Names and contacts of people nobody has asked yet: read stays off the member preset.
    assert "revenue.prospect.read" in permission_catalog.SENSITIVE_READ_CODES
    assert not codes & member_codes
    assert permission_catalog.GRANTED_WITH["revenue.prospect.read"] == "revenue.lead.write"
    assert permission_catalog.GRANTED_WITH["revenue.prospect.write"] == "revenue.lead.write"
    for code in ("spend_credits", "reveal_mobile", "manage"):
        assert permission_catalog.GRANTED_WITH[f"revenue.prospect.{code}"] == "revenue.lead.assign"


@pytest.mark.asyncio
async def test_discipline_codes_are_never_granted_automatically(db_session):
    discipline_codes = {"people.discipline.read", "people.discipline.manage"}
    catalog_codes = [code for code, _, _ in permission_catalog.PERMISSION_CATALOG]
    assert discipline_codes <= set(catalog_codes)
    assert "people.discipline.read" in permission_catalog.SENSITIVE_READ_CODES
    assert not (discipline_codes & set(permission_catalog.GRANTED_WITH))
    assert not (discipline_codes & set(permission_catalog.member_permission_codes(catalog_codes)))
    assert not (discipline_codes & set(permission_catalog.accountant_permission_codes(catalog_codes)))
    assert not (discipline_codes & {code for code, _ in permission_catalog.EVERYONE_HOLDS})

    # Simulate the two discipline codes arriving for the first time in an org that already has
    # member, accountant, admin, and a custom HR role holding people.employee.manage.
    first_admin = await make_user(db_session, "admin-disc@example.com")
    await organization_service.bootstrap_org(db_session, TEST_ORG_ID, admin_user_id=first_admin.id)
    member_role = await preset(db_session, "member")
    accountant_role = await preset(db_session, "accountant")
    admin_role = await preset(db_session, "admin")
    hr_role = Role(id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="hr", name="HR", is_system=False, version=1)
    db_session.add(hr_role)
    await db_session.flush()
    db_session.add(RolePermission(role_id=hr_role.id, permission_code="people.employee.manage"))
    hr_user = await make_user(db_session, "hr-disc@example.com", grants=[("people.employee.manage", None, False)])

    member_role_id, accountant_role_id, admin_role_id, hr_role_id, hr_user_id = (
        member_role.id, accountant_role.id, admin_role.id, hr_role.id, hr_user.id,
    )

    await db_session.execute(RolePermission.__table__.delete().where(RolePermission.permission_code.in_(discipline_codes)))
    await db_session.execute(UserPermission.__table__.delete().where(UserPermission.permission_code.in_(discipline_codes)))
    await db_session.execute(delete(Permission).where(Permission.code.in_(discipline_codes)))
    await db_session.flush()
    db_session.expire_all()

    await permission_catalog.ensure_permission_catalog(db_session)

    for name, role_id in (("hr", hr_role_id), ("member", member_role_id), ("accountant", accountant_role_id)):
        codes = set(
            (await db_session.execute(select(RolePermission.permission_code).where(RolePermission.role_id == role_id))).scalars().all()
        )
        assert not (discipline_codes & codes), name
    admin_codes = set(
        (await db_session.execute(select(RolePermission.permission_code).where(RolePermission.role_id == admin_role_id))).scalars().all()
    )
    assert discipline_codes <= admin_codes
    hr_user_codes = set(
        (await db_session.execute(select(UserPermission.permission_code).where(UserPermission.user_id == hr_user_id))).scalars().all()
    )
    assert not (discipline_codes & hr_user_codes)


@pytest.mark.asyncio
async def test_employee_file_codes_member_gets_only_submit_own_and_hr_gets_rest(db_session):
    submit_own = "people.employee_file.submit_own"
    hr_codes = {"people.employee_file.read", "people.employee_file.manage", "people.employee_file.verify"}
    all_codes = {submit_own, *hr_codes}
    catalog_codes = [code for code, _, _ in permission_catalog.PERMISSION_CATALOG]

    assert all_codes <= set(catalog_codes)
    assert "people.employee_file.read" in permission_catalog.SENSITIVE_READ_CODES
    assert not (all_codes & {code for code, _ in permission_catalog.EVERYONE_HOLDS})

    member_preset_codes = set(permission_catalog.member_permission_codes(catalog_codes))
    assert submit_own in member_preset_codes
    assert not (hr_codes & member_preset_codes)
    assert not (all_codes & set(permission_catalog.accountant_permission_codes(catalog_codes)))
    for code in hr_codes:
        assert permission_catalog.GRANTED_WITH[code] == "people.employee.manage"

    # Simulate the four codes arriving for the first time in an existing organization.
    first_admin = await make_user(db_session, "admin-ef@example.com")
    await organization_service.bootstrap_org(db_session, TEST_ORG_ID, admin_user_id=first_admin.id)
    member_role = await preset(db_session, "member")
    accountant_role = await preset(db_session, "accountant")
    admin_role = await preset(db_session, "admin")
    hr_role = Role(id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="hr_ef", name="HR EF", is_system=False, version=1)
    db_session.add(hr_role)
    await db_session.flush()
    db_session.add(RolePermission(role_id=hr_role.id, permission_code="people.employee.manage"))
    member_user = await make_user(db_session, "member-ef@example.com")
    await assign(db_session, member_user, member_role)
    hr_user = await make_user(db_session, "hr-ef@example.com", grants=[("people.employee.manage", None, False)])
    reader_user = await make_user(db_session, "reader-ef@example.com", grants=[("people.employee.read", None, False)])

    member_role_id, accountant_role_id, admin_role_id, hr_role_id = (
        member_role.id, accountant_role.id, admin_role.id, hr_role.id,
    )
    member_user_id, hr_user_id, reader_user_id = member_user.id, hr_user.id, reader_user.id

    await db_session.execute(RolePermission.__table__.delete().where(RolePermission.permission_code.in_(all_codes)))
    await db_session.execute(UserPermission.__table__.delete().where(UserPermission.permission_code.in_(all_codes)))
    await db_session.execute(delete(Permission).where(Permission.code.in_(all_codes)))
    await db_session.commit()
    db_session.expire_all()

    added = await permission_catalog.ensure_permission_catalog(db_session)
    await db_session.commit()
    assert all_codes <= set(added)

    member_role_codes = await _role_codes(db_session, member_role_id)
    assert submit_own in member_role_codes
    assert not (hr_codes & member_role_codes)

    member_user_codes = set(
        (await db_session.execute(select(UserPermission.permission_code).where(UserPermission.user_id == member_user_id))).scalars()
    )
    assert submit_own in member_user_codes
    assert not (hr_codes & member_user_codes)

    assert not (all_codes & await _role_codes(db_session, accountant_role_id))
    assert all_codes <= await _role_codes(db_session, admin_role_id)

    hr_role_codes = await _role_codes(db_session, hr_role_id)
    assert hr_codes <= hr_role_codes
    assert submit_own not in hr_role_codes

    hr_user_codes = set(
        (await db_session.execute(select(UserPermission.permission_code).where(UserPermission.user_id == hr_user_id))).scalars()
    )
    assert hr_codes <= hr_user_codes
    assert submit_own not in hr_user_codes

    reader_user_codes = set(
        (await db_session.execute(select(UserPermission.permission_code).where(UserPermission.user_id == reader_user_id))).scalars()
    )
    assert not (all_codes & reader_user_codes)


@pytest.mark.asyncio
async def test_verification_codes_go_to_employee_managers_and_admins_only(db_session):
    verification_codes = {"people.verification.read", "people.verification.manage"}
    catalog_codes = [code for code, _, _ in permission_catalog.PERMISSION_CATALOG]

    assert verification_codes <= set(catalog_codes)
    assert "people.verification.read" in permission_catalog.SENSITIVE_READ_CODES
    assert not (verification_codes & set(permission_catalog.member_permission_codes(catalog_codes)))
    assert not (verification_codes & set(permission_catalog.accountant_permission_codes(catalog_codes)))
    assert not (verification_codes & {code for code, _ in permission_catalog.EVERYONE_HOLDS})
    for code in verification_codes:
        assert permission_catalog.GRANTED_WITH[code] == "people.employee.manage"

    first_admin = await make_user(db_session, "admin-ver@example.com")
    await organization_service.bootstrap_org(db_session, TEST_ORG_ID, admin_user_id=first_admin.id)
    member_role = await preset(db_session, "member")
    accountant_role = await preset(db_session, "accountant")
    admin_role = await preset(db_session, "admin")
    hr_role = Role(id=uuid.uuid4(), organization_id=TEST_ORG_ID, code="hr_ver", name="HR Ver", is_system=False, version=1)
    db_session.add(hr_role)
    await db_session.flush()
    db_session.add(RolePermission(role_id=hr_role.id, permission_code="people.employee.manage"))
    member_user = await make_user(db_session, "member-ver@example.com")
    await assign(db_session, member_user, member_role)
    hr_user = await make_user(db_session, "hr-ver@example.com", grants=[("people.employee.manage", None, False)])
    reader_user = await make_user(db_session, "reader-ver@example.com", grants=[("people.employee.read", None, False)])

    member_role_id, accountant_role_id, admin_role_id, hr_role_id = (
        member_role.id, accountant_role.id, admin_role.id, hr_role.id,
    )
    member_user_id, hr_user_id, reader_user_id = member_user.id, hr_user.id, reader_user.id

    await db_session.execute(RolePermission.__table__.delete().where(RolePermission.permission_code.in_(verification_codes)))
    await db_session.execute(UserPermission.__table__.delete().where(UserPermission.permission_code.in_(verification_codes)))
    await db_session.execute(delete(Permission).where(Permission.code.in_(verification_codes)))
    await db_session.commit()
    db_session.expire_all()

    added = await permission_catalog.ensure_permission_catalog(db_session)
    await db_session.commit()
    assert verification_codes <= set(added)

    assert not (verification_codes & await _role_codes(db_session, member_role_id))
    assert not (verification_codes & await _role_codes(db_session, accountant_role_id))
    assert verification_codes <= await _role_codes(db_session, admin_role_id)
    assert verification_codes <= await _role_codes(db_session, hr_role_id)

    member_user_codes = set(
        (await db_session.execute(select(UserPermission.permission_code).where(UserPermission.user_id == member_user_id))).scalars()
    )
    assert not (verification_codes & member_user_codes)

    hr_user_codes = set(
        (await db_session.execute(select(UserPermission.permission_code).where(UserPermission.user_id == hr_user_id))).scalars()
    )
    assert verification_codes <= hr_user_codes

    reader_user_codes = set(
        (await db_session.execute(select(UserPermission.permission_code).where(UserPermission.user_id == reader_user_id))).scalars()
    )
    assert not (verification_codes & reader_user_codes)
