"""
Authentication through the identity service.

Insight holds no users or sessions, so it never trusts caller-supplied ids or token claims.
Each request's `Authorization` and `X-Organization-Id` headers are forwarded to identity's
internal `/authz/actor` endpoint, which runs identity's own checks (token, revoked session,
client lock, active user, organization within the client) and answers with who the caller is,
which organization they act in and the permissions they hold.
"""

from dataclasses import dataclass, field
from typing import Any, Optional
import uuid

import httpx

from exceptions import AuthServiceUnavailableError, InsightServiceError, PeopleUnavailableError

ACTOR_PATH = "/api/identity/v1/internal/authz/actor"
PEOPLE_PATH = "/api/identity/v1/internal/people"
PEOPLE_NAMES_PATH = "/api/identity/v1/internal/people/names"
NAMES_LIMIT = 200  # identity's own limit on /internal/people/names


@dataclass(frozen=True)
class Person:
    """An active person of the organization, as identity names them."""

    id: uuid.UUID
    name: str
    home_unit_id: Optional[uuid.UUID] = None
    manager_user_id: Optional[uuid.UUID] = None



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
            response = await self._http.get(ACTOR_PATH, headers=headers)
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

    async def people(
        self,
        organization_id: uuid.UUID,
        unit_id: Optional[uuid.UUID] = None,
        user_id: Optional[uuid.UUID] = None,
    ) -> list[Person]:
        """Active people of the organization (optionally narrowed to a unit and/or user)."""
        found, _has_more = await self.people_page(organization_id, unit_id=unit_id, user_id=user_id)
        return found

    async def people_page(
        self,
        organization_id: uuid.UUID,
        unit_id: Optional[uuid.UUID] = None,
        user_id: Optional[uuid.UUID] = None,
    ) -> tuple[list[Person], bool]:
        """
        Active people as identity answers them, and whether more matched than one answer
        carries (identity stops at 1000). A caller listing a whole audience must say so.
        """
        params: dict[str, str] = {"organization_id": str(organization_id)}
        if unit_id is not None:
            params["unit_id"] = str(unit_id)
        if user_id is not None:
            params["user_id"] = str(user_id)
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}

        try:
            response = await self._http.get(PEOPLE_PATH, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise PeopleUnavailableError() from exc

        if response.status_code == 404 and _error_code(response) == "NOT_FOUND":
            return [], False  # a unit that no longer exists has nobody in it
        if response.status_code >= 400:
            raise PeopleUnavailableError()
        try:
            body = response.json()
            found = [
                Person(
                    id=uuid.UUID(p["id"]),
                    name=p["name"],
                    home_unit_id=uuid.UUID(p["home_unit_id"]) if p.get("home_unit_id") else None,
                    manager_user_id=uuid.UUID(p["manager_user_id"]) if p.get("manager_user_id") else None,
                )
                for p in body["data"]
            ]
            return found, bool(body.get("has_more"))
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise PeopleUnavailableError() from exc

    async def people_names(self, organization_id: uuid.UUID, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
        """Names of specific users (active or not) via identity's /internal/people/names."""
        unique_ids = list(dict.fromkeys(user_ids))
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        names: dict[uuid.UUID, str] = {}
        # Identity names at most NAMES_LIMIT users per call.
        for start in range(0, len(unique_ids), NAMES_LIMIT):
            chunk = unique_ids[start : start + NAMES_LIMIT]
            params = [("organization_id", str(organization_id)), *(("user_id", str(uid)) for uid in chunk)]
            try:
                response = await self._http.get(PEOPLE_NAMES_PATH, params=params, headers=headers)
            except httpx.HTTPError as exc:
                raise PeopleUnavailableError() from exc
            if response.status_code >= 400:
                raise PeopleUnavailableError()
            try:
                names.update({uuid.UUID(p["id"]): p["name"] for p in response.json()["data"]})
            except (ValueError, KeyError, TypeError) as exc:
                raise PeopleUnavailableError() from exc
        return names


def _error_code(response: httpx.Response) -> Optional[str]:
    try:
        body: Any = response.json()
    except ValueError:
        return None
    code = body.get("code") if isinstance(body, dict) else None
    return code if isinstance(code, str) else None


def _relayed_error(response: httpx.Response) -> Optional[InsightServiceError]:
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
    return InsightServiceError(response.status_code, code, message)
