"""
People's KPI targets, read from the management service on the internal token (appraisals, AP2).

Only approved targets set for one person count; Management decides which those are. When Management
can't be reached or answers with an error the caller gets None, so an appraisal cycle can still open
without KPI lines and say so (`kpis_available`).
"""

from dataclasses import dataclass
from datetime import date
from typing import Iterable, Optional
import logging
import uuid

import httpx

from exceptions import ManagementUnavailableError, PeopleServiceError

PERSON_TARGETS_PATH = "/api/management/v1/internal/kpi-targets"
SKILLS_PATH = "/api/management/v1/internal/skills"

logger = logging.getLogger("people.management_client")


@dataclass(frozen=True)
class PersonTarget:
    id: uuid.UUID
    user_id: uuid.UUID
    kpi_code: str
    kpi_name: str
    kpi_unit: str
    direction: str
    period_name: str
    period_start: date
    target_value: float
    stretch_value: Optional[float]


def _target(body: dict) -> PersonTarget:
    kpi, period = body["kpi"], body["period"]
    return PersonTarget(
        id=uuid.UUID(body["id"]), user_id=uuid.UUID(body["user_id"]),
        kpi_code=kpi["code"], kpi_name=kpi["name"], kpi_unit=kpi["unit"], direction=kpi["direction"],
        period_name=period["name"], period_start=date.fromisoformat(period["start_date"]),
        target_value=float(body["target_value"]),
        stretch_value=float(body["stretch_value"]) if body.get("stretch_value") is not None else None,
    )


class ManagementClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str = "") -> None:
        self._http = http
        self._internal_token = internal_token

    async def person_targets(
        self, organization_id: uuid.UUID, date_from: date, date_to: date
    ) -> Optional[dict[uuid.UUID, list[PersonTarget]]]:
        """Each person's approved KPI targets whose period overlaps the dates; None when Management can't say."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        params = {"organization_id": str(organization_id), "from": date_from.isoformat(), "to": date_to.isoformat()}
        try:
            response = await self._http.get(PERSON_TARGETS_PATH, headers=headers, params=params)
        except httpx.HTTPError as exc:
            logger.warning("KPI targets unavailable: %s", exc)
            return None
        if response.status_code >= 400:
            logger.warning("KPI targets unavailable: management answered %s", response.status_code)
            return None
        try:
            targets = [_target(item) for item in response.json()]
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning("KPI targets unreadable: %s", exc)
            return None
        by_person: dict[uuid.UUID, list[PersonTarget]] = {}
        for target in targets:
            by_person.setdefault(target.user_id, []).append(target)
        return by_person

    async def skill_codes(self, organization_id: uuid.UUID) -> set[str]:
        """Known skill codes for this organization; raises 503 when unavailable so nothing is saved unchecked."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(SKILLS_PATH, headers=headers, params={"organization_id": str(organization_id)})
        except httpx.HTTPError as exc:
            logger.warning("Skills catalog unavailable: %s", exc)
            raise ManagementUnavailableError() from exc
        if response.status_code >= 400:
            logger.warning("Skills catalog unavailable: answered %s", response.status_code)
            raise ManagementUnavailableError()
        try:
            rows = response.json()
            return {str(item["code"]) for item in rows}
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning("Skills catalog unreadable: %s", exc)
            raise ManagementUnavailableError() from exc


async def validate_skill_codes(management: ManagementClient, organization_id: uuid.UUID, codes: Iterable[str]) -> None:
    unique = list(dict.fromkeys(code for code in codes if code))
    if not unique:
        return
    known = await management.skill_codes(organization_id)
    unknown = [code for code in unique if code not in known]
    if unknown:
        raise PeopleServiceError(
            422,
            "UNKNOWN_SKILL",
            f"Unknown skill code(s): {', '.join(unknown)}",
        )
