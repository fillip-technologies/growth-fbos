"""The event catalog: unique codes, and every event a producer sends is listed in it."""

import re
from pathlib import Path

import pytest

from services.event_catalog import CATALOG, MODULE_LABELS, catalog_codes, get_event

pytestmark = pytest.mark.asyncio

SERVICES = Path(__file__).resolve().parents[2]
# A service file raises notifications when it goes through a notification client. Delivery
# queues them through its outbox instead, so its notifications module is named explicitly.
CLIENT_MARKERS = ("notification_client", "communication_client")
OUTBOX_PRODUCERS = {"03_delivery/services/notifications.py"}
EXCLUDED_SERVICES = {"06_communication"}
LITERAL = re.compile(r'(?:event_type|EVENT_TYPE)\s*=\s*"([a-z_][a-z_.0-9]*)"')
DELIVERY_TASK = re.compile(r'_about_task\(\s*(?:session,\s*task,\s*)?"([a-z_]+)"')
DELIVERY_LITERAL = re.compile(r'^\s*"(delivery\.[a-z_.]+\.v1)",?\s*$', re.MULTILINE)


def _producer_files() -> list[Path]:
    files = []
    for path in sorted(SERVICES.glob("*/services/*.py")):
        rel = f"{path.parent.parent.name}/services/{path.name}"
        if path.parent.parent.name in EXCLUDED_SERVICES or path.name.endswith("_client.py"):
            continue
        if rel in OUTBOX_PRODUCERS or any(m in path.read_text(encoding="utf-8") for m in CLIENT_MARKERS):
            files.append(path)
    return files


def _produced_codes() -> set[str]:
    codes: set[str] = set()
    for path in _producer_files():
        text = path.read_text(encoding="utf-8")
        codes |= set(LITERAL.findall(text))
        if path.parent.parent.name == "03_delivery":
            codes |= {f"delivery.task.{name}.v1" for name in DELIVERY_TASK.findall(text)}
            codes |= set(DELIVERY_LITERAL.findall(text))
    return codes


async def test_codes_are_unique():
    codes = [event.code for event in CATALOG]
    assert len(codes) == len(set(codes))


async def test_every_produced_event_is_in_the_catalog():
    produced = _produced_codes()
    # the scan must really find things, or the test proves nothing
    assert "delivery.task.assigned.v1" in produced
    assert "approval.waiting" in produced
    assert "people.role_change.applied.v1" in produced
    assert "management.meeting.scheduled.v1" in produced
    assert sorted(produced - catalog_codes()) == []


async def test_new_task_events_start_off():
    for code in ("created", "status_changed", "started", "blocked"):
        event = get_event(f"delivery.task.{code}.v1")
        assert event is not None and event.default_channels == ()
    assert "from_status" in get_event("delivery.task.status_changed.v1").variables


async def test_sla_levels_are_in_the_catalog():
    for level in ("at_risk", "breached", "escalated"):
        assert get_event(f"delivery.task.sla_{level}.v1") is not None


async def test_new_producers_are_scanned():
    names = {f"{p.parent.parent.name}/{p.name}" for p in _producer_files()}
    assert {"07_management/meeting_service.py", "02_revenue/notifications.py", "04_control/approval_notices.py"} <= names


async def test_catalog_events_are_well_formed():
    for event in CATALOG:
        assert event.audience in ("staff", "customer", "both")
        assert event.module in MODULE_LABELS, event.code
        if event.audience in ("customer", "both"):
            assert "customer" in event.default_recipients, event.code


async def test_catalog_route_groups_by_module(async_client):
    res = await async_client.get("/api/communication/v1/notification-catalog")
    assert res.status_code == 200, res.text
    modules = {m["module"]: m for m in res.json()["modules"]}
    assert {"delivery", "revenue", "identity", "security", "management", "leave", "expenses", "finance"} <= set(modules)
    assert "documents" not in modules and "attendance" not in modules  # nothing raises their events
    assert any(e["code"] == "revenue.proposal.sent.v1" for e in modules["revenue"]["events"])
    assert not any(e["code"].startswith("revenue.meeting") for e in modules["revenue"]["events"])


# What each delivery event reached before the notification settings existed (services/notifications.py in
# 03_delivery, read from the code at the time): a catalog default that differs changes who people hear from.
# unit_head = the head of the owning/receiving team that delivery asks identity for.
DELIVERY_BEFORE = {
    "assigned": {"assignee"},
    "review_requested": {"reviewer"},
    "sent_back": {"assignee"},
    "done": {"watchers"},
    "cancelled": {"assignee", "watchers"},
    "held": {"assignee", "reviewer", "requester"},
    "resumed": {"assignee", "reviewer", "requester"},
    "requested": {"unit_head"},
    "unassigned_place": {"unit_head"},
    # time limits: the assignee (or the team head when nobody has it), the head on a breach, only the head when escalated
    "sla_at_risk": {"assignee", "unit_head"},
    "sla_breached": {"assignee", "unit_head"},
    "sla_escalated": {"unit_head"},
}


async def test_every_delivery_event_reaches_the_same_people_as_before_the_settings():
    for name, before in DELIVERY_BEFORE.items():
        assert set(get_event(f"delivery.task.{name}.v1").default_recipients) == before, name
    assert set(get_event("delivery.handover.requested.v1").default_recipients) == {"unit_head"}


async def test_every_delivery_event_is_either_compared_or_new():
    """New ones are off, but for comments: those reach everyone on the task (the user's decision, 2026-12-31)."""
    new = {"created", "status_changed", "started", "blocked"}
    assert set(get_event("delivery.task.commented.v1").default_recipients) == {"assignee", "reviewer", "requester", "watchers"}
    for event in CATALOG:
        if not event.code.startswith("delivery.task."):
            continue
        name = event.code.removeprefix("delivery.task.").removesuffix(".v1")
        if name == "commented":
            continue
        assert name in DELIVERY_BEFORE or (name in new and event.default_channels == ()), name


# ── the roles a producer sends ─────────────────────────────────────────────────────
ROLE_NAMES = ("assignee", "reviewer", "watchers", "owner", "unit_head", "approvers", "requester", "affected_user", "manager", "admins")
ROLE_KEY = re.compile(r'["\'](' + "|".join(ROLE_NAMES) + r')["\']\s*:|\[\s*["\'](' + "|".join(ROLE_NAMES) + r')["\']\s*\]')
# Delivery adds the head of a unit in its outbox worker, not in the file that names the event.
EXTRA_ROLE_FILES = {"03_delivery/services/notifications.py": ("03_delivery/services/outbox_worker.py",)}


def _codes_in(path: Path) -> set[str]:
    text = path.read_text(encoding="utf-8")
    codes = set(LITERAL.findall(text))
    if path.parent.parent.name == "03_delivery":
        codes |= {f"delivery.task.{name}.v1" for name in DELIVERY_TASK.findall(text)}
        codes |= set(DELIVERY_LITERAL.findall(text))
    return {c for c in codes if get_event(c) is not None}


def _roles_in(path: Path) -> set[str]:
    rel = f"{path.parent.parent.name}/services/{path.name}"
    files = [path] + [SERVICES / extra for extra in EXTRA_ROLE_FILES.get(rel, ())]
    return {a or b for f in files for a, b in ROLE_KEY.findall(f.read_text(encoding="utf-8"))}


async def test_defaults_are_always_available():
    for event in CATALOG:
        assert set(event.default_recipients) - {"customer"} <= set(event.available_recipients), event.code
        assert "admins" in event.available_recipients
        assert "customer" not in event.available_recipients


async def test_available_recipients_match_the_roles_each_producer_sends():
    checked = 0
    for path in _producer_files():
        codes = _codes_in(path)
        sent = _roles_in(path) | {"admins"}
        for code in codes:
            offered = set(get_event(code).available_recipients)
            # nothing is offered that the file never sends (admins are named by communication)
            assert offered <= sent, f"{code} offers {sorted(offered - sent)} which {path.name} never sends"
            checked += 1
        # nothing is sent that no event of the file offers
        if codes:
            offered_by_file = {r for code in codes for r in get_event(code).available_recipients}
            assert sent <= offered_by_file, f"{path.name} sends {sorted(sent - offered_by_file)} that no event offers"
    assert checked >= 40  # the scan must really find things, or the test proves nothing


FSTRING = re.compile(r'f"([a-z_][a-z_.0-9]*(?:\{[^}"]+\}[a-z_.0-9]*)+)"')


def _raised_codes() -> set[str]:
    """
    Every catalog event a producer file names: by the usual `event_type=` literal, by quoting the
    code (identity's table of notices), or by an f-string that builds it (`f"revenue.{kind}.sent.v1"`,
    delivery's `f"sla_{level}"`). Only codes the catalog lists are counted.
    """
    found = set(_produced_codes())
    # access_audit hands identity's role and permission changes to identity_notices, so it names the codes
    for path in [
        *_producer_files(),
        SERVICES / "01_identity/services/access_audit.py",
        SERVICES / "06_communication/services/announcement_worker.py",
    ]:
        text = path.read_text(encoding="utf-8")
        found |= {code for code in catalog_codes() if f'"{code}"' in text}
        for template in FSTRING.findall(text):
            pattern = re.compile("^" + re.sub(r"\\\{[^}]+\\\}", "[a-z_]+", re.escape(template)) + "$")
            found |= {code for code in catalog_codes() if pattern.match(code)}
        if path.parent.parent.name == "03_delivery" and re.search(r'f"sla_\{', text):
            found |= {code for code in catalog_codes() if code.startswith("delivery.task.sla_")}
    return found


async def test_every_event_marked_raised_is_found_in_a_producer():
    produced = _raised_codes()
    raised = {event.code for event in CATALOG if event.raised}
    assert sorted(raised - produced) == []  # the screen would offer an event nothing raises
    assert {event.code for event in CATALOG if not event.raised} == {
        "finance.invoice.issued.v1", "finance.invoice.overdue.v1", "finance.payment.received.v1"}
    assert not (produced & {event.code for event in CATALOG if not event.raised})  # and the reverse


async def test_customer_side_flags_agree_with_the_defaults():
    for event in CATALOG:
        if not event.customer_raised:
            assert event.default_customer_channels == (), event.code
        assert not set(event.default_customer_channels) & set(event.blocked_customer_channels), event.code
