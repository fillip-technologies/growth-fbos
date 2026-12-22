"""
Authentication through the identity service.

Communication holds no users or sessions, so it never trusts caller-supplied ids. Each request's
`Authorization` and `X-Organization-Id` headers are forwarded to identity's internal
`/authz/actor` endpoint, which runs identity's own checks (token, revoked session, client
lock, active user, organization within the client) and answers with who the caller is,
which organization they act in and the permissions they hold.
"""

from dataclasses import dataclass, field
from typing import Any, Optional
import uuid

import httpx

from exceptions import (
    AuthServiceUnavailableError,
    CommunicationServiceError,
    PeopleDirectoryUnavailableError,
)

ACTOR_PATH = "/api/identity/v1/internal/authz/actor"
PEOPLE_PATH = "/api/identity/v1/internal/people"
PEOPLE_NAMES_PATH = "/api/identity/v1/internal/people/names"
CONTACTS_PATH = "/api/identity/v1/internal/people/contacts"
CONTACTS_CHUNK_SIZE = 100
NAMES_CHUNK_SIZE = 200


@dataclass(frozen=True)
class Person:
    """An active person in the organization, as identity names them."""

    id: uuid.UUID
    name: str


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
        )

    async def people(
        self,
        organization_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
    ) -> tuple[list[Person], bool]:
        """Active people of the organization (or one person when `user_id` is given) and `has_more`."""
        params = {"organization_id": str(organization_id)}
        if user_id is not None:
            params["user_id"] = str(user_id)
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(PEOPLE_PATH, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise PeopleDirectoryUnavailableError() from exc

        if response.status_code >= 400:
            raise PeopleDirectoryUnavailableError()
        try:
            body = response.json()
            people = [Person(id=uuid.UUID(p["id"]), name=p["name"]) for p in body["data"]]
            has_more = bool(body.get("has_more", False))
        except (ValueError, KeyError, TypeError) as exc:
            raise PeopleDirectoryUnavailableError() from exc
        return people, has_more

    async def people_names(self, organization_id: uuid.UUID, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
        """Names of these users of the organization, active or not (chunked in batches of 200)."""
        unique_ids = list(dict.fromkeys(user_ids))
        if not unique_ids:
            return {}
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        names: dict[uuid.UUID, str] = {}
        for start in range(0, len(unique_ids), NAMES_CHUNK_SIZE):
            chunk = unique_ids[start : start + NAMES_CHUNK_SIZE]
            params = [("organization_id", str(organization_id)), *(("user_id", str(uid)) for uid in chunk)]
            try:
                response = await self._http.get(PEOPLE_NAMES_PATH, params=params, headers=headers)
            except httpx.HTTPError as exc:
                raise PeopleDirectoryUnavailableError() from exc
            if response.status_code >= 400:
                raise PeopleDirectoryUnavailableError()
            try:
                for p in response.json()["data"]:
                    names[uuid.UUID(p["id"])] = p["name"]
            except (ValueError, KeyError, TypeError) as exc:
                raise PeopleDirectoryUnavailableError() from exc
        return names


    async def admin_ids(self, organization_id: uuid.UUID) -> list[uuid.UUID]:
        """The organization's active admins: client admins and holders of the admin role."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(
                CONTACTS_PATH, params={"organization_id": str(organization_id), "admins": "true"}, headers=headers
            )
        except httpx.HTTPError as exc:
            raise PeopleDirectoryUnavailableError() from exc
        if response.status_code >= 400:
            raise PeopleDirectoryUnavailableError()
        try:
            return [uuid.UUID(person["id"]) for person in response.json()["data"]]
        except (ValueError, KeyError, TypeError) as exc:
            raise PeopleDirectoryUnavailableError() from exc

    async def contacts(self, organization_id: uuid.UUID, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, "Recipient"]:
        """
        Name, email and phone of these users: the active ones of the organization, of any type
        (client admins included). Anyone else is not answered. Used to address a message when the
        channel worker sends it.
        """
        from channels.base import Recipient  # local: channels import services that import this module

        unique_ids = list(dict.fromkeys(user_ids))
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        found: dict[uuid.UUID, Recipient] = {}
        for start in range(0, len(unique_ids), CONTACTS_CHUNK_SIZE):
            chunk = unique_ids[start : start + CONTACTS_CHUNK_SIZE]
            params = [("organization_id", str(organization_id))]
            params += [("user_id", str(uid)) for uid in chunk]
            try:
                response = await self._http.get(CONTACTS_PATH, params=params, headers=headers)
            except httpx.HTTPError as exc:
                raise PeopleDirectoryUnavailableError() from exc
            if response.status_code >= 400:
                raise PeopleDirectoryUnavailableError()
            try:
                for person in response.json()["data"]:
                    found[uuid.UUID(person["id"])] = Recipient(
                        type="user", name=person.get("name"), email=person.get("email"), phone=person.get("phone")
                    )
            except (ValueError, KeyError, TypeError) as exc:
                raise PeopleDirectoryUnavailableError() from exc
        return found


def _relayed_error(response: httpx.Response) -> Optional[CommunicationServiceError]:
    """
    Identity's rejection (expired token, revoked session, unknown organization...) passed on
    with its status and code, so the console reacts exactly as it does to identity itself
    (a 401 refreshes the session, a 404 organization is "not found"). None when the
    response carries no error code.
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
    return CommunicationServiceError(response.status_code, code, message, meta=problem.get("meta"))
