"""Employees by code and what their time cost, asked of People (data import plan, C1).

Unlike the lookups that fall back quietly, these are checks an import depends on: when People cannot answer
they refuse (PeopleCostUnavailableError) and nothing is skipped. Nothing here logs or returns pay in a message.
"""
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Optional
import uuid

import httpx

from exceptions import PeopleCostUnavailableError

WORKERS_BY_CODE_PATH = "/api/people/v1/internal/workers/by-code"
TEAM_COSTS_PATH = "/api/people/v1/internal/team-costs"
BATCH = 200


@dataclass(frozen=True)
class WorkerRef:
    code: str
    worker_id: uuid.UUID
    name: str
    has_login: bool = False
    left: bool = False
    last_working_date: Optional[date] = None


@dataclass(frozen=True)
class CostQuery:
    key: str
    worker_id: uuid.UUID
    start: date
    end: Optional[date]
    share_pct: Decimal
    currency: str


@dataclass
class CostAnswer:
    key: str
    total: Decimal
    currency: str
    no_salary: list[tuple[date, date]] = field(default_factory=list)
    other_currency: list[tuple[date, date]] = field(default_factory=list)


class PeopleCostClient:
    def __init__(self, http: Optional[httpx.AsyncClient], internal_token: str) -> None:
        self._http = http
        self._internal_token = internal_token

    async def _post(self, path: str, body: dict) -> list[dict]:
        if self._http is None:
            raise PeopleCostUnavailableError()
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.post(path, json=body, headers=headers)
        except httpx.HTTPError:
            raise PeopleCostUnavailableError() from None
        if response.status_code >= 400:
            raise PeopleCostUnavailableError()
        try:
            return list(response.json()["data"])
        except (ValueError, KeyError, TypeError):
            raise PeopleCostUnavailableError() from None

    async def workers_by_code(self, organization_id: uuid.UUID, codes: list[str]) -> dict[str, WorkerRef]:
        """Employees by code, keyed by the code in lower case; codes nobody has are missing."""
        unique = list(dict.fromkeys(c.strip() for c in codes if c.strip()))
        found: dict[str, WorkerRef] = {}
        for start in range(0, len(unique), BATCH):
            rows = await self._post(
                WORKERS_BY_CODE_PATH, {"organization_id": str(organization_id), "codes": unique[start : start + BATCH]}
            )
            try:
                for row in rows:
                    ref = WorkerRef(
                        code=row["code"], worker_id=uuid.UUID(row["worker_id"]), name=row["name"],
                        has_login=bool(row.get("has_login")), left=bool(row.get("left")),
                        last_working_date=date.fromisoformat(row["last_working_date"]) if row.get("last_working_date") else None,
                    )
                    found[ref.code.strip().lower()] = ref
            except (KeyError, ValueError, TypeError, AttributeError):
                raise PeopleCostUnavailableError() from None
        return found

    async def team_costs(self, organization_id: uuid.UUID, queries: list[CostQuery]) -> dict[str, CostAnswer]:
        answers: dict[str, CostAnswer] = {}
        for start in range(0, len(queries), 500):
            items = [
                {
                    "key": q.key, "worker_id": str(q.worker_id), "from": q.start.isoformat(),
                    "to": q.end.isoformat() if q.end else None, "share_pct": str(q.share_pct), "currency": q.currency,
                }
                for q in queries[start : start + 500]
            ]
            rows = await self._post(TEAM_COSTS_PATH, {"organization_id": str(organization_id), "items": items})
            try:
                for row in rows:
                    answers[row["key"]] = CostAnswer(
                        key=row["key"], total=Decimal(row["total"]), currency=row["currency"],
                        no_salary=[(date.fromisoformat(r["from"]), date.fromisoformat(r["to"])) for r in row["no_salary"]],
                        other_currency=[(date.fromisoformat(r["from"]), date.fromisoformat(r["to"])) for r in row["other_currency"]],
                    )
            except (KeyError, ValueError, TypeError, ArithmeticError):
                raise PeopleCostUnavailableError() from None
        return answers
