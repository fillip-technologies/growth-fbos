"""
What an owning service says about one of its imports (counts and state only: never a row, an amount or pay). Delivery
answers for project and team imports, Money for payment and cost imports; the shape is the same everywhere.
"""
from dataclasses import dataclass
from typing import Any, Optional
import uuid


@dataclass(frozen=True)
class ImportFacts:
    id: uuid.UUID
    kind: Optional[str]  # delivery: "projects" | "team"; the others have one kind
    status: str
    total_rows: int
    checked_rows: int
    error_rows: int
    created: int
    updated: int
    skipped: int
    failure: Optional[str]


def facts_from(body: dict[str, Any]) -> ImportFacts:
    return ImportFacts(
        id=uuid.UUID(body["id"]),
        kind=body.get("kind"),
        status=body["status"],
        total_rows=int(body["total_rows"]),
        checked_rows=int(body["checked_rows"]),
        error_rows=int(body["error_rows"]),
        created=int(body.get("created") or 0),
        updated=int(body.get("updated") or 0),
        skipped=int(body.get("skipped") or 0),
        failure=body.get("failure"),
    )
