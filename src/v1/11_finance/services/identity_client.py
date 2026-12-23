"""
Authentication through the identity service.

Finance holds no users or sessions, so it never trusts caller-supplied ids or token claims.
Each request's `Authorization` and `X-Organization-Id` headers are forwarded to identity's
internal `/authz/actor` endpoint, which runs identity's own checks (token, revoked session,
client lock, active user, organization within the client) and answers with who the caller is,
which organization they act in and the permissions they hold.
"""

from dataclasses import dataclass, field
from typing import Any, Optional
import uuid

import httpx

from exceptions import FinanceServiceError, AuthServiceUnavailableError

ACTOR_PATH = "/api/identity/v1/internal/authz/actor"
GRANTS_PATH = "/api/identity/v1/internal/authz/grants"
ORG_UNITS_PATH = "/api/identity/v1/internal/org-units"
PEOPLE_NAMES_PATH = "/api/identity/v1/internal/people/names"
ORGANIZATIONS_PATH = "/api/identity/v1/internal/organizations"


@dataclass(frozen=True)
class OrgUnitRef:
    id: uuid.UUID
    code: str
    name: str
    status: str



@dataclass(frozen=True)
class Actor:
    """The signed-in user acting inside one organization."""

    user_id: uuid.UUID
    organization_id: uuid.UUID
    user_type: str
    name: str
    is_superuser: bool = False
    permissions: frozenset[str] = field(default_factory=frozenset)
    own_records_only: frozenset[str] = field(default_factory=frozenset)
    unit_scopes: dict[str, frozenset[uuid.UUID]] = field(default_factory=dict)
    member_unit_ids: frozenset[uuid.UUID] = field(default_factory=frozenset)

    def has(self, permission: str) -> bool:
        return self.is_superuser or permission in self.permissions

    def only_own(self, permission: str) -> bool:
        """Whether `permission` covers only the user's own records rather than everyone's."""
        return not self.is_superuser and permission in self.own_records_only

    def units_for(self, permission: str) -> Optional[frozenset[uuid.UUID]]:
        """The units `permission` is held within, or None when it isn't limited to units."""
        return None if self.is_superuser else self.unit_scopes.get(permission)


class IdentityClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str) -> None:
        self._http = http
        self._internal_token = internal_token

    async def resolve_actor(self, authorization: str, organization_id: Optional[uuid.UUID]) -> Actor:
        headers = {"Authorization": authorization}
        if organization_id:
            headers["X-Organization-Id"] = str(organization_id)
        if self._internal_token:
            headers["X-FBOS-Internal-Token"] = self._internal_token

        try:
            # with_units: the units each code is held within (expenses a unit-scoped reader may see).
            response = await self._http.get(ACTOR_PATH, params={"with_units": "true"}, headers=headers)
        except httpx.HTTPError as exc:
            raise AuthServiceUnavailableError() from exc

        if response.status_code >= 400:
            # A rejection without an error code (a 5xx, or a 404 from an identity that
            # predates this endpoint) means identity couldn't answer, not that the caller is wrong.
            relayed = _relayed_error(response) if response.status_code < 500 else None
            raise relayed or AuthServiceUnavailableError()

        body = response.json()
        return Actor(
            user_id=uuid.UUID(body["user_id"]),
            organization_id=uuid.UUID(body["organization_id"]),
            user_type=body["user_type"],
            name=body["name"],
            is_superuser=body["is_superuser"],
            permissions=frozenset(body["permissions"]),
            own_records_only=frozenset(body.get("own_records_only", [])),
            unit_scopes={k: frozenset(uuid.UUID(u) for u in v) for k, v in (body.get("unit_scopes") or {}).items()},
            member_unit_ids=frozenset(uuid.UUID(u) for u in (body.get("member_unit_ids") or [])),
        )

    async def resolve_user_grants(self, user_id: uuid.UUID, organization_id: uuid.UUID) -> Actor:
        """Resolve effective grants and scopes for `user_id` inside `organization_id`."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(
                GRANTS_PATH,
                params={"user_id": str(user_id), "organization_id": str(organization_id), "with_units": "true"},
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise AuthServiceUnavailableError() from exc

        if response.status_code == 404:
            return Actor(
                user_id=user_id,
                organization_id=organization_id,
                user_type="employee",
                name="",
                is_superuser=False,
                permissions=frozenset(),
            )
        if response.status_code >= 400:
            raise AuthServiceUnavailableError()

        body = response.json()
        is_superuser = bool(body.get("is_superuser", False))
        resp_org_id = body.get("organization_id")
        if not is_superuser and resp_org_id and str(resp_org_id) != str(organization_id):
            return Actor(
                user_id=user_id,
                organization_id=organization_id,
                user_type=body.get("user_type") or "employee",
                name=body.get("name") or "",
                is_superuser=False,
                permissions=frozenset(),
            )

        raw_grants = [g for g in body.get("grants", []) if g.get("permission")]
        codes = frozenset(g["permission"] for g in raw_grants)
        if "own_records_only" in body:
            own_only = frozenset(body["own_records_only"])
        else:
            own_only = frozenset(
                code for code in codes if all(g.get("self_only") for g in raw_grants if g["permission"] == code)
            )

        unit_scopes: dict[str, frozenset[uuid.UUID]] = {}
        if body.get("unit_scopes") is not None:
            unit_scopes = {
                code: frozenset(uuid.UUID(uid) for uid in unit_ids)
                for code, unit_ids in body["unit_scopes"].items()
            }
        elif not is_superuser:
            for code in codes:
                code_grants = [g for g in raw_grants if g["permission"] == code]
                if any(g.get("scope_path") is None and not g.get("self_only") for g in code_grants):
                    continue
                unit_ids_for_code: set[uuid.UUID] = set()
                for g in code_grants:
                    path = g.get("scope_path")
                    if path and not g.get("self_only"):
                        tail = [part for part in path.strip("/").split("/") if part]
                        if tail:
                            unit_ids_for_code.add(uuid.UUID(tail[-1]))
                if unit_ids_for_code:
                    unit_scopes[code] = frozenset(unit_ids_for_code)

        return Actor(
            user_id=uuid.UUID(body["user_id"]) if body.get("user_id") else user_id,
            organization_id=organization_id,
            user_type=body.get("user_type") or "employee",
            name=body.get("name") or "",
            is_superuser=is_superuser,
            permissions=codes,
            own_records_only=own_only,
            unit_scopes=unit_scopes,
            member_unit_ids=frozenset(uuid.UUID(uid) for uid in (body.get("member_unit_ids") or [])),
        )

    async def org_units(self, organization_id: uuid.UUID, unit_ids: list[uuid.UUID]) -> dict[uuid.UUID, OrgUnitRef]:
        unique = list(dict.fromkeys(unit_ids))
        if not unique:
            return {}
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        units: dict[uuid.UUID, OrgUnitRef] = {}
        for start in range(0, len(unique), 200):
            chunk = unique[start : start + 200]
            try:
                response = await self._http.get(
                    ORG_UNITS_PATH,
                    params=[("organization_id", str(organization_id)), *(("unit_id", str(u)) for u in chunk)],
                    headers=headers,
                )
            except httpx.HTTPError:
                continue
            if response.status_code >= 400:
                continue
            for row in response.json().get("data", []):
                units[uuid.UUID(row["id"])] = OrgUnitRef(
                    id=uuid.UUID(row["id"]), code=row.get("code", ""), name=row["name"], status=row["status"]
                )
        return units

    async def people_names(self, organization_id: uuid.UUID, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
        unique = list(dict.fromkeys(user_ids))
        if not unique:
            return {}
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        names: dict[uuid.UUID, str] = {}
        for start in range(0, len(unique), 200):
            chunk = unique[start : start + 200]
            try:
                response = await self._http.get(
                    PEOPLE_NAMES_PATH,
                    params=[("organization_id", str(organization_id)), *(("user_id", str(u)) for u in chunk)],
                    headers=headers,
                )
            except httpx.HTTPError:
                continue
            if response.status_code >= 400:
                continue
            for row in response.json().get("data", []):
                if row.get("id") and row.get("name"):
                    names[uuid.UUID(row["id"])] = row["name"]
        return names

    async def organization_fiscal_year_starts(self) -> dict[uuid.UUID, str]:
        """
        Every active organization's fiscal year start as identity stores it: DD-MM ("01-04" = 1 April).
        Raises AuthServiceUnavailableError when identity can't answer.
        """
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(ORGANIZATIONS_PATH, headers=headers)
        except httpx.HTTPError as exc:
            raise AuthServiceUnavailableError() from exc
        if response.status_code >= 400:
            raise AuthServiceUnavailableError()
        return {
            uuid.UUID(row["id"]): row["fiscal_year_start"]
            for row in response.json().get("data", [])
            if row.get("fiscal_year_start")
        }


def _relayed_error(response: httpx.Response) -> Optional[FinanceServiceError]:
    """
    Identity's rejection (expired token, revoked session, unknown organization...) passed on
    with its status and code, so the console reacts exactly as it does to identity itself.
    None when the response carries no error code.
    """
    try:
        body: Any = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    # Identity answers with an RFC 7807 problem (`code` at the top level, `detail` a
    # string) or, for token errors, with `detail` = {code, message, status}.
    problem = body["detail"] if isinstance(body.get("detail"), dict) else body
    code = problem.get("code")
    if not isinstance(code, str):
        return None
    detail = problem.get("detail")
    message = problem.get("message") or (detail if isinstance(detail, str) else code)
    return FinanceServiceError(response.status_code, code, message)
