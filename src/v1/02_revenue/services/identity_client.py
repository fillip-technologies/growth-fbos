"""
Authentication through the identity service.

Revenue holds no users or sessions, so it never trusts caller-supplied ids. Each request's
`Authorization` and `X-Organization-Id` headers are forwarded to identity's internal
`/authz/actor` endpoint, which runs identity's own checks (token, revoked session, client
lock, active user, organization within the client) and answers with who the caller is,
which organization they act in and the permissions they hold.
"""

from dataclasses import dataclass, field
from typing import Any, Optional
import uuid

import httpx

from exceptions import AuthServiceUnavailableError, PeopleUnavailableError, RevenueServiceError

ACTOR_PATH = "/api/identity/v1/internal/authz/actor"
GRANTS_PATH = "/api/identity/v1/internal/authz/grants"
PEOPLE_PATH = "/api/identity/v1/internal/people"
PEOPLE_BY_EMAIL_PATH = "/api/identity/v1/internal/people/by-email"
ORGANIZATIONS_PATH = "/api/identity/v1/internal/organizations"


@dataclass(frozen=True)
class Person:
    """Someone of the organization, as identity names them."""

    id: uuid.UUID
    name: str
    # Their home unit, when identity's /internal/people gives it.
    home_unit_id: Optional[uuid.UUID] = None


@dataclass(frozen=True)
class Actor:
    """The signed-in user acting inside one organization."""

    user_id: uuid.UUID
    organization_id: uuid.UUID
    user_type: str
    name: str
    is_superuser: bool = False
    permissions: frozenset[str] = field(default_factory=frozenset)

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
            relayed = relayed_error(response) if response.status_code < 500 else None
            raise relayed or AuthServiceUnavailableError()

        body = response.json()
        return Actor(
            user_id=uuid.UUID(body["user_id"]),
            organization_id=uuid.UUID(body["organization_id"]),
            user_type=body["user_type"],
            name=body["name"],
            is_superuser=body["is_superuser"],
            permissions=frozenset(body["permissions"]),
        )

    async def resolve_user_grants(self, user_id: uuid.UUID, organization_id: uuid.UUID) -> Actor:
        """Resolve effective grants for `user_id` inside `organization_id` via /internal/authz/grants."""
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
            grants_permissions: frozenset[str] = frozenset()
        else:
            grants_permissions = frozenset(g["permission"] for g in body.get("grants", []) if g.get("permission"))
        return Actor(
            user_id=uuid.UUID(body["user_id"]) if body.get("user_id") else user_id,
            organization_id=organization_id,
            user_type=body.get("user_type") or "employee",
            name=body.get("name") or "",
            is_superuser=is_superuser,
            permissions=grants_permissions,
        )

    async def people(
        self, organization_id: uuid.UUID, permission: Optional[str], user_id: Optional[uuid.UUID] = None
    ) -> list[Person]:
        """
        The organization's active people, those holding `permission` (in any scope) when given;
        with `user_id`, only that person when they qualify. Raises PeopleUnavailableError when
        identity can't answer: never read as "nobody".
        """
        params = {"organization_id": str(organization_id)}
        if permission:
            params["permission"] = permission
        if user_id:
            params["user_id"] = str(user_id)
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(PEOPLE_PATH, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise PeopleUnavailableError() from exc
        if response.status_code >= 400:
            raise PeopleUnavailableError()
        return [
            Person(
                id=uuid.UUID(p["id"]), name=p["name"],
                home_unit_id=uuid.UUID(p["home_unit_id"]) if p.get("home_unit_id") else None,
            )
            for p in response.json()["data"]
        ]

    async def people_by_email(
        self, organization_id: uuid.UUID, emails: list[str], permission: Optional[str] = None
    ) -> dict[str, Person]:
        """
        Which of these emails (at most 200) belong to active people of the organization, those
        holding `permission` when given: lower-cased email → person. Raises PeopleUnavailableError
        when identity can't answer: never read as "nobody".
        """
        if not emails:
            return {}
        params: dict[str, Any] = {"organization_id": str(organization_id), "email": emails}
        if permission:
            params["permission"] = permission
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(PEOPLE_BY_EMAIL_PATH, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise PeopleUnavailableError() from exc
        if response.status_code >= 400:
            raise PeopleUnavailableError()
        return {p["email"].lower(): Person(id=uuid.UUID(p["id"]), name=p["name"]) for p in response.json()["data"]}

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


def relayed_error(response: httpx.Response) -> Optional[RevenueServiceError]:
    """
    Another service's rejection (expired token, revoked session, unknown organization...)
    passed on with its status and code, so the console reacts exactly as it does to that
    service itself (a 401 refreshes the session, a 404 organization is "not found"). None
    when the response carries no error code.
    """
    try:
        body: Any = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    # FBOS services answer with an RFC 7807 problem (`code` at the top level, `detail` a
    # string) or, for token errors, with `detail` = {code, message, status}.
    problem = body["detail"] if isinstance(body.get("detail"), dict) else body
    code = problem.get("code")
    if not isinstance(code, str):
        return None
    detail = problem.get("detail")
    message = problem.get("message") or (detail if isinstance(detail, str) else code)
    return RevenueServiceError(response.status_code, code, message, meta=problem.get("meta"))
