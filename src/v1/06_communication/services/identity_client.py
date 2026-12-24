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
STAFF_PATH = "/api/identity/v1/internal/people/staff"
ORGANIZATIONS_PATH = "/api/identity/v1/internal/organizations"
CONTACTS_CHUNK_SIZE = 100
NAMES_CHUNK_SIZE = 200
STAFF_PAGE_SIZE = 200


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
    own_records_only: frozenset[str] = field(default_factory=frozenset)
    unit_scopes: Optional[dict[str, frozenset[uuid.UUID]]] = None
    member_unit_ids: Optional[frozenset[uuid.UUID]] = None

    def has(self, permission: str) -> bool:
        return self.is_superuser or permission in self.permissions

    def only_own(self, permission: str) -> bool:
        return not self.is_superuser and permission in self.own_records_only

    def is_company_wide(self, permission: str) -> bool:
        if self.is_superuser:
            return True
        if permission not in self.permissions or permission in self.own_records_only:
            return False
        return not (self.unit_scopes is not None and permission in self.unit_scopes)

    def allowed_units(self, permission: str) -> Optional[frozenset[uuid.UUID]]:
        """None = company-wide; empty frozenset = no reach; otherwise covered unit ids."""
        if self.is_company_wide(permission):
            return None
        if not self.has(permission) or self.only_own(permission):
            return frozenset()
        if self.unit_scopes is None:
            return frozenset()
        return self.unit_scopes.get(permission, frozenset())


class IdentityClient:
    def __init__(self, http: httpx.AsyncClient, internal_token: str) -> None:
        self._http = http
        self._internal_token = internal_token

    async def resolve_actor(
        self, authorization: str, organization_id: Optional[uuid.UUID], *, with_units: bool = False
    ) -> Actor:
        headers = {"Authorization": authorization}
        if organization_id:
            headers["X-Organization-Id"] = str(organization_id)
        if self._internal_token:
            headers["X-FBOS-Internal-Token"] = self._internal_token
        params = {"with_units": "true"} if with_units else None

        try:
            response = await self._http.get(ACTOR_PATH, headers=headers, params=params)
        except httpx.HTTPError as exc:
            raise AuthServiceUnavailableError() from exc

        if response.status_code >= 400:
            # A rejection without an error code (a 5xx, or a 404 from an identity that
            # predates this endpoint) means identity couldn't answer, not that the caller is wrong.
            relayed = _relayed_error(response) if response.status_code < 500 else None
            raise relayed or AuthServiceUnavailableError()

        body = response.json()
        raw_scopes = body.get("unit_scopes")
        unit_scopes = (
            {code: frozenset(uuid.UUID(uid) for uid in ids) for code, ids in raw_scopes.items()}
            if isinstance(raw_scopes, dict)
            else None
        )
        raw_member_units = body.get("member_unit_ids")
        member_unit_ids = (
            frozenset(uuid.UUID(uid) for uid in raw_member_units)
            if isinstance(raw_member_units, list)
            else None
        )
        return Actor(
            user_id=uuid.UUID(body["user_id"]),
            organization_id=uuid.UUID(body["organization_id"]),
            user_type=body["user_type"],
            name=body["name"],
            is_superuser=body["is_superuser"],
            permissions=frozenset(body["permissions"]),
            own_records_only=frozenset(body.get("own_records_only") or ()),
            unit_scopes=unit_scopes,
            member_unit_ids=member_unit_ids,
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

    async def staff_people(
        self,
        organization_id: uuid.UUID,
        unit_ids: Optional[list[uuid.UUID]] = None,
    ) -> tuple[list[Person], list[uuid.UUID]]:
        """
        Every active staff user (including client admins, excluding customer/platform users)
        of `organization_id`, optionally within `unit_ids` and descendants, paged to completion.
        Returns `(people, expanded_unit_ids)`.
        """
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        unique_units = list(dict.fromkeys(unit_ids or ()))
        people_by_id: dict[uuid.UUID, Person] = {}
        expanded_unit_ids: list[uuid.UUID] = []
        offset = 0
        while True:
            params: list[tuple[str, str]] = [
                ("organization_id", str(organization_id)),
                ("limit", str(STAFF_PAGE_SIZE)),
                ("offset", str(offset)),
            ]
            params += [("unit_id", str(uid)) for uid in unique_units]
            try:
                response = await self._http.get(STAFF_PATH, params=params, headers=headers)
            except httpx.HTTPError as exc:
                raise PeopleDirectoryUnavailableError() from exc
            if response.status_code == 404 and unique_units:
                raise CommunicationServiceError(
                    422, "VALIDATION_FAILED", "One or more selected units do not exist in this organization."
                )
            if response.status_code >= 400:
                raise PeopleDirectoryUnavailableError()
            try:
                body = response.json()
                batch = [Person(id=uuid.UUID(p["id"]), name=p["name"]) for p in body["data"]]
                if not expanded_unit_ids and body.get("expanded_unit_ids"):
                    expanded_unit_ids = [uuid.UUID(uid) for uid in body["expanded_unit_ids"]]
                has_more = bool(body.get("has_more", False))
            except (ValueError, KeyError, TypeError) as exc:
                raise PeopleDirectoryUnavailableError() from exc
            for person in batch:
                people_by_id.setdefault(person.id, person)
            if not has_more or not batch:
                break
            offset += len(batch)
        return list(people_by_id.values()), expanded_unit_ids

    async def organization_timezones(self) -> dict[uuid.UUID, str]:
        """Every active organization's IANA time zone from identity's /internal/organizations."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(ORGANIZATIONS_PATH, headers=headers)
        except httpx.HTTPError as exc:
            raise PeopleDirectoryUnavailableError() from exc
        if response.status_code >= 400:
            raise PeopleDirectoryUnavailableError()
        try:
            body = response.json()
            return {uuid.UUID(row["id"]): row["timezone"] for row in body["data"] if row.get("timezone")}
        except (ValueError, KeyError, TypeError) as exc:
            raise PeopleDirectoryUnavailableError() from exc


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
