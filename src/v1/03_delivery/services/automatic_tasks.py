"""
Canonical W5 automatic task events catalog and per-organization configuration helpers (T5-1 / W-T2).
All events default to `enabled=True` with sensible due offsets and assignee defaults.
"""

from typing import Any, Optional

AUTOMATIC_TASK_CATALOG: list[dict[str, Any]] = [
    {
        "key": "revenue.lead.assigned",
        "area": "Sales",
        "label": "Call new or assigned lead",
        "description": "Created when a lead is added or assigned; closes when an activity is logged.",
        "default_due_in_days": 0,
        "default_assignee_label": "Lead owner",
        "default_assignee_rule": {"type": "record_owner"},
    },
    {
        "key": "revenue.lead.follow_up",
        "area": "Sales",
        "label": "Follow up lead on scheduled date",
        "description": "Created when a follow-up date is set on a lead; closes when an activity is logged.",
        "default_due_in_days": 0,
        "default_assignee_label": "Lead owner",
        "default_assignee_rule": {"type": "record_owner"},
    },
    {
        "key": "revenue.opportunity.proposal",
        "area": "Sales",
        "label": "Prepare proposal for opportunity",
        "description": "Created when an opportunity reaches proposal stage; closes when quotation/proposal is sent.",
        "default_due_in_days": 2,
        "default_assignee_label": "Opportunity owner",
        "default_assignee_rule": {"type": "record_owner"},
    },
    {
        "key": "revenue.quotation.sent",
        "area": "Sales",
        "label": "Follow up sent quotation",
        "description": "Created when a quotation is sent to the customer; closes on acceptance, rejection, or revision.",
        "default_due_in_days": 3,
        "default_assignee_label": "Quotation owner",
        "default_assignee_rule": {"type": "record_owner"},
    },
    {
        "key": "revenue.quotation.accepted",
        "area": "Sales",
        "label": "Prepare contract after quotation acceptance",
        "description": "Created when a quotation is accepted; closes when the contract is created.",
        "default_due_in_days": 2,
        "default_assignee_label": "Quotation owner",
        "default_assignee_rule": {"type": "record_owner"},
    },
    {
        "key": "revenue.contract.sent",
        "area": "Sales",
        "label": "Get contract signed",
        "description": "Created when a contract is sent for signature; closes when signed or cancelled.",
        "default_due_in_days": 5,
        "default_assignee_label": "Contract owner",
        "default_assignee_rule": {"type": "record_owner"},
    },
    {
        "key": "revenue.contract.renewal",
        "area": "Sales",
        "label": "Handle upcoming contract renewal",
        "description": "Created ahead of contract expiry; closes when renewed or ended.",
        "default_due_in_days": 23,
        "default_assignee_label": "Contract account owner",
        "default_assignee_rule": {"type": "record_owner"},
    },
    {
        "key": "revenue.client_service.renewal",
        "area": "Sales",
        "label": "Renew a client subscription",
        "description": "Created ahead of a client subscription's renewal date; closes when the date moves on or the subscription ends.",
        "default_due_in_days": 8,
        "default_assignee_label": "Customer owner",
        "default_assignee_rule": {"type": "record_owner"},
    },
    {
        "key": "identity.user.invited",
        "area": "Hiring & people",
        "label": "Make sure invited person joins",
        "description": "Created when a user invitation is sent; closes when accepted or revoked.",
        "default_due_in_days": 3,
        "default_assignee_label": "Inviter",
        "default_assignee_rule": None,
    },
    {
        "key": "people.opening.opened",
        "area": "Hiring & people",
        "label": "Fill open job position",
        "description": "Created when a hiring requisition opens; closes when filled or cancelled.",
        "default_due_in_days": 14,
        "default_assignee_label": "Recruiter / hiring owner",
        "default_assignee_rule": None,
    },
    {
        "key": "people.interview.scheduled",
        "area": "Hiring & people",
        "label": "Conduct scheduled interview",
        "description": "Created for the interviewer at the interview time; closes on scorecard submit or cancel.",
        "default_due_in_days": 0,
        "default_assignee_label": "Interviewer",
        "default_assignee_rule": None,
    },
    {
        "key": "people.offer.approved",
        "area": "Hiring & people",
        "label": "Send approved job offer",
        "description": "Created when an offer is approved; closes when sent to the candidate.",
        "default_due_in_days": 1,
        "default_assignee_label": "Recruiter",
        "default_assignee_rule": None,
    },
    {
        "key": "people.onboarding.joining",
        "area": "Hiring & people",
        "label": "Complete new-hire onboarding checklist",
        "description": "Created when an employee joining date is set; closes when onboarding completes.",
        "default_due_in_days": 0,
        "default_assignee_label": "HR / manager",
        "default_assignee_rule": None,
    },
    {
        "key": "people.job_description.accept",
        "area": "Hiring & people",
        "label": "Read and accept your job description",
        "description": "Created for an employee when they get a designation or its job description asks to be accepted again; closes when they accept.",
        "default_due_in_days": 7,
        "default_assignee_label": "The employee",
        "default_assignee_rule": None,
    },
    {
        "key": "delivery.project.category",
        "area": "Projects",
        "label": "Fill team project detail category",
        "description": "Created at project start/handover for each category assigned to a team; closes when filled.",
        "default_due_in_days": 3,
        "default_assignee_label": "Category team head",
        "default_assignee_rule": None,
    },
    {
        "key": "delivery.task.review",
        "area": "Projects",
        "label": "Review a task handed in",
        "description": "Created for the reviewer when a task goes for review; closes when they pass it or send it back.",
        "default_due_in_days": 1,
        "default_assignee_label": "The task's reviewer",
        "default_assignee_rule": None,
    },
    {
        "key": "revenue.ad_campaign.live",
        "area": "Marketing",
        "label": "Review live ad campaign",
        "description": "Repeating check created while an ad campaign is live; stops when ended.",
        "default_due_in_days": 7,
        "default_assignee_label": "Campaign owner",
        "default_assignee_rule": None,
    },
]

_CATALOG_BY_KEY = {item["key"]: item for item in AUTOMATIC_TASK_CATALOG}


def resolve_automatic_task_settings(raw: Optional[dict]) -> dict[str, dict[str, Any]]:
    """Return full per-event config merged with canonical W5 defaults (all on by default)."""
    overrides = raw if isinstance(raw, dict) else {}
    result: dict[str, dict[str, Any]] = {}
    for item in AUTOMATIC_TASK_CATALOG:
        key = item["key"]
        ov = overrides.get(key) if isinstance(overrides.get(key), dict) else {}
        enabled = bool(ov["enabled"]) if "enabled" in ov and ov["enabled"] is not None else True
        due_in_days = (
            ov["due_in_days"]
            if "due_in_days" in ov and ov["due_in_days"] is not None
            else item["default_due_in_days"]
        )
        assignee_rule = ov["assignee_rule"] if "assignee_rule" in ov else item["default_assignee_rule"]
        result[key] = {
            "enabled": enabled,
            "due_in_days": due_in_days,
            "assignee_rule": assignee_rule,
        }
    # Preserve any custom event keys stored by callers
    for key, ov in overrides.items():
        if key not in result and isinstance(ov, dict):
            result[key] = {
                "enabled": bool(ov["enabled"]) if "enabled" in ov and ov["enabled"] is not None else True,
                "due_in_days": ov.get("due_in_days"),
                "assignee_rule": ov.get("assignee_rule"),
            }
    return result


def get_event_override(raw: Optional[dict], event_key: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (effective_config, explicit_override_dict) for an event_key."""
    merged = resolve_automatic_task_settings(raw)
    effective = merged.get(
        event_key,
        {"enabled": True, "due_in_days": None, "assignee_rule": None},
    )
    overrides = raw if isinstance(raw, dict) else {}
    explicit = overrides.get(event_key) if isinstance(overrides.get(event_key), dict) else {}
    return effective, explicit


def merge_automatic_task_updates(existing: Optional[dict], updates: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Validate and merge incoming PATCH `automatic_tasks` entries onto existing stored overrides."""
    merged = dict(existing) if isinstance(existing, dict) else {}
    for key, patch in updates.items():
        clean_key = key.strip()
        if not clean_key:
            continue
        prev = dict(merged.get(clean_key)) if isinstance(merged.get(clean_key), dict) else {}
        if "enabled" in patch and patch["enabled"] is not None:
            prev["enabled"] = bool(patch["enabled"])
        if "due_in_days" in patch:
            if patch["due_in_days"] is None:
                prev.pop("due_in_days", None)
            else:
                days = int(patch["due_in_days"])
                if days < 0 or days > 3650:
                    raise ValueError(f"due_in_days for {clean_key} must be between 0 and 3650")
                prev["due_in_days"] = days
        if "assignee_rule" in patch:
            if patch["assignee_rule"] is None:
                prev["assignee_rule"] = None
            else:
                from services.assignee_rules import validate_assignee_rule_dict

                prev["assignee_rule"] = validate_assignee_rule_dict(patch["assignee_rule"])
        merged[clean_key] = prev
    return merged
