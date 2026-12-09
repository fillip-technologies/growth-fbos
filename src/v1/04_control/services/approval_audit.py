"""Every approval decision goes in the audit trail (gap plan F3), whichever screen it was taken on."""

from typing import Optional
import uuid

from schemas.approvals import DecisionResult
from services.audit_client import audit_client

# One id per decision: a retried call with the same Idempotency-Key is the same decision.
_NAMESPACE = uuid.UUID("6f1c0b9e-2d4a-4c71-9a3e-5b8d7e0f4a21")


def audit_decision(
    org_id: uuid.UUID,
    result: DecisionResult,
    decision: str,
    comment: Optional[str],
    actor_id: uuid.UUID,
    actor_name: Optional[str],
    idempotency_key: Optional[str],
) -> None:
    req = result.request
    event_id = uuid.uuid5(_NAMESPACE, f"{req.id}:{actor_id}:{idempotency_key}") if idempotency_key else None
    changes = [("decision", None, decision), ("request_status", None, req.status)]
    if comment:
        changes.append(("comment", None, comment))
    if result.acted_for:
        changes.append(("acted_for", None, result.acted_for))
    audit_client.record(
        org_id,
        category="approvals",
        event_type="approval.decided",
        action=decision,
        subject_type=req.subject.type,
        subject_id=req.subject.id,
        subject_label=req.title,
        actor_id=actor_id,
        actor_name=actor_name,
        changes=changes,
        event_id=event_id,
    )
