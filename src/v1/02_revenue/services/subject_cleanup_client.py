"""
Cross-service impact and cleanup calls for admin record deletion.

Each peer service exposes:
  GET    <base>/internal/subjects/{subject_type}/{subject_id}/impact?organization_id=<uuid>
  DELETE <base>/internal/subjects/{subject_type}/{subject_id}?organization_id=<uuid>

Configured with `{service: base_url}` (mirroring Documents' `subject_services`).
"""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
import logging
from typing import Optional
import uuid

import httpx

from exceptions import DeleteIncompleteError
from schemas.deletion import ImpactRow, InternalSubjectImpact

logger = logging.getLogger("subject_cleanup")

UNKNOWN_IMPACT_ROW = ImpactRow(
    kind="unknown",
    label="Linked records elsewhere (couldn't count)",
    count=0,
)


@dataclass
class CleanupImpact:
    deletes: list[ImpactRow] = field(default_factory=list)
    unlinks: list[ImpactRow] = field(default_factory=list)
    by_service: dict[str, InternalSubjectImpact] = field(default_factory=dict)
    unavailable_services: list[str] = field(default_factory=list)

    @property
    def had_unavailable(self) -> bool:
        return bool(self.unavailable_services)


class SubjectCleanupClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        service_urls: dict[str, str],
        internal_token: str = "",
    ) -> None:
        self._http = http
        self._service_urls = {name: url.rstrip("/") for name, url in service_urls.items() if url}
        self._internal_token = internal_token

    def _headers(self) -> dict[str, str]:
        return {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}

    def _targets(self, services: Optional[Sequence[str]]) -> list[tuple[str, str]]:
        if services is None:
            return list(self._service_urls.items())
        return [(name, self._service_urls[name]) for name in services if name in self._service_urls]

    async def get_impact(
        self,
        organization_id: uuid.UUID,
        subject_type: str,
        subject_id: uuid.UUID,
        *,
        services: Optional[Sequence[str]] = None,
    ) -> CleanupImpact:
        return await self.get_impacts_for_subjects(
            organization_id, [(subject_type, subject_id)], services=services
        )

    async def get_impacts_for_subjects(
        self,
        organization_id: uuid.UUID,
        subjects: Sequence[tuple[str, uuid.UUID]],
        *,
        services: Optional[Sequence[str]] = None,
    ) -> CleanupImpact:
        targets = self._targets(services)
        # A service asked for by name but not configured can't be asked, so its count is unknown:
        # callers that must hear from it (a project's invoices in Revenue) then fail closed.
        not_configured = [name for name in services or () if name not in self._service_urls]
        if not subjects:
            return CleanupImpact()
        if not targets:
            return CleanupImpact(unavailable_services=not_configured)

        semaphore = asyncio.Semaphore(10)

        async def _fetch_one(
            service_name: str, base_url: str, subject_type: str, subject_id: uuid.UUID
        ) -> tuple[str, Optional[InternalSubjectImpact]]:
            url = f"{base_url}/internal/subjects/{subject_type}/{subject_id}/impact"
            params = {"organization_id": str(organization_id)}
            async with semaphore:
                try:
                    response = await self._http.get(url, params=params, headers=self._headers())
                except httpx.HTTPError as exc:
                    logger.warning("Cleanup impact %s (%s/%s) failed: %s", service_name, subject_type, subject_id, exc)
                    return service_name, None
            if response.status_code >= 400:
                logger.warning(
                    "Cleanup impact %s (%s/%s) returned %s",
                    service_name,
                    subject_type,
                    subject_id,
                    response.status_code,
                )
                return service_name, None
            try:
                parsed = InternalSubjectImpact.model_validate(response.json())
            except ValueError as exc:
                logger.warning("Cleanup impact %s invalid JSON: %s", service_name, exc)
                return service_name, None
            return service_name, parsed

        results = await asyncio.gather(
            *[
                _fetch_one(name, url, stype, sid)
                for stype, sid in subjects
                for name, url in targets
            ]
        )

        deletes_map: dict[tuple[str, str], int] = {}
        unlinks_map: dict[tuple[str, str], int] = {}
        svc_deletes: dict[str, dict[tuple[str, str], int]] = {}
        svc_unlinks: dict[str, dict[tuple[str, str], int]] = {}
        unavailable: list[str] = list(not_configured)

        for service_name, parsed in results:
            if parsed is None:
                if service_name not in unavailable:
                    unavailable.append(service_name)
                continue
            sd = svc_deletes.setdefault(service_name, {})
            su = svc_unlinks.setdefault(service_name, {})
            for row in parsed.deletes:
                if row.count > 0:
                    key = (row.kind, row.label)
                    deletes_map[key] = deletes_map.get(key, 0) + row.count
                    sd[key] = sd.get(key, 0) + row.count
            for row in parsed.unlinks:
                if row.count > 0:
                    key = (row.kind, row.label)
                    unlinks_map[key] = unlinks_map.get(key, 0) + row.count
                    su[key] = su.get(key, 0) + row.count

        by_service = {
            name: InternalSubjectImpact(
                deletes=[ImpactRow(kind=k, label=lbl, count=c) for (k, lbl), c in svc_deletes.get(name, {}).items()],
                unlinks=[ImpactRow(kind=k, label=lbl, count=c) for (k, lbl), c in svc_unlinks.get(name, {}).items()],
            )
            for name, _ in targets
            if name not in unavailable
        }
        return CleanupImpact(
            deletes=[ImpactRow(kind=k, label=lbl, count=c) for (k, lbl), c in deletes_map.items()],
            unlinks=[ImpactRow(kind=k, label=lbl, count=c) for (k, lbl), c in unlinks_map.items()],
            by_service=by_service,
            unavailable_services=unavailable,
        )

    async def delete_subject(
        self,
        organization_id: uuid.UUID,
        subject_type: str,
        subject_id: uuid.UUID,
        *,
        services: Optional[Sequence[str]] = None,
    ) -> None:
        await self.delete_subjects(organization_id, [(subject_type, subject_id)], services=services)

    async def delete_subjects(
        self,
        organization_id: uuid.UUID,
        subjects: Sequence[tuple[str, uuid.UUID]],
        *,
        services: Optional[Sequence[str]] = None,
    ) -> None:
        targets = self._targets(services)
        if not targets or not subjects:
            return

        semaphore = asyncio.Semaphore(10)

        async def _delete_one(service_name: str, base_url: str, subject_type: str, subject_id: uuid.UUID) -> bool:
            url = f"{base_url}/internal/subjects/{subject_type}/{subject_id}"
            params = {"organization_id": str(organization_id)}
            async with semaphore:
                try:
                    response = await self._http.delete(url, params=params, headers=self._headers())
                except httpx.HTTPError as exc:
                    logger.warning("Cleanup delete %s (%s/%s) failed: %s", service_name, subject_type, subject_id, exc)
                    return False
            if response.status_code >= 400:
                logger.warning(
                    "Cleanup delete %s (%s/%s) returned %s",
                    service_name,
                    subject_type,
                    subject_id,
                    response.status_code,
                )
                return False
            return True

        outcomes = await asyncio.gather(
            *[
                _delete_one(name, url, stype, sid)
                for stype, sid in subjects
                for name, url in targets
            ]
        )
        if not all(outcomes):
            raise DeleteIncompleteError()
