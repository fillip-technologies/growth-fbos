"""
Authentication through the identity service.

Delivery holds no users or sessions, so it never trusts caller-supplied ids. Each request's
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
    DeliveryServiceError,
    OrgUnitsUnavailableError,
    PeopleNamesUnavailableError,
    TeamMembersUnavailableError,
    WorkingCalendarsUnavailableError,
)

ACTOR_PATH = "/api/identity/v1/internal/authz/actor"
GRANTS_PATH = "/api/identity/v1/internal/authz/grants"
PEOPLE_PATH = "/api/identity/v1/internal/people"
PEOPLE_BY_EMAIL_PATH = "/api/identity/v1/internal/people/by-email"
PEOPLE_NAMES_PATH = "/api/identity/v1/internal/people/names"
ORG_UNITS_PATH = "/api/identity/v1/internal/org-units"
ORG_UNITS_BY_CODE_PATH = "/api/identity/v1/internal/org-units/by-code"
UNIT_HEADS_PATH = "/api/identity/v1/internal/unit-heads"
WORK_CALENDARS_PATH = "/api/identity/v1/internal/work-calendars"
FORMS_PATH = "/api/identity/v1/internal/forms"


@dataclass(frozen=True)
class Person:
    """Someone who may be given work, as identity names them."""

    id: uuid.UUID
    name: str
    home_unit_id: Optional[uuid.UUID] = None
    manager_user_id: Optional[uuid.UUID] = None


@dataclass(frozen=True)
class OrgUnit:
    """One of the organization's units, as identity describes it."""

    id: uuid.UUID
    name: str
    status: str
    code: str = ""
    path: Optional[str] = None
    unit_type: str = "team"


@dataclass(frozen=True)
class Actor:
    """The signed-in user acting inside one organization."""

    user_id: uuid.UUID
    organization_id: uuid.UUID
    user_type: str
    name: str
    is_superuser: bool = False
    permissions: frozenset[str] = field(default_factory=frozenset)
    # Codes held only for the user's own records (identity's "own records only" on every grant).
    own_records_only: frozenset[str] = field(default_factory=frozenset)
    # Codes held within units and never company-wide, each with every unit its grants cover.
    unit_scopes: dict[str, frozenset[uuid.UUID]] = field(default_factory=dict)
    # The units the user belongs to: home unit and current extra teams, each with the units above.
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
            # with_units: which units each code covers and which the user belongs to (services/views.py).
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
            # An identity that predates these fields limits nothing.
            own_records_only=frozenset(body.get("own_records_only", [])),
            unit_scopes={
                code: frozenset(uuid.UUID(unit_id) for unit_id in unit_ids)
                for code, unit_ids in (body.get("unit_scopes") or {}).items()
            },
            member_unit_ids=frozenset(uuid.UUID(unit_id) for unit_id in body.get("member_unit_ids") or []),
        )

    async def resolve_user_grants(self, user_id: uuid.UUID, organization_id: uuid.UUID) -> Actor:
        """Resolve effective grants and unit scopes for `user_id` inside `organization_id`."""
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

    async def people(
        self,
        organization_id: uuid.UUID,
        unit_id: Optional[uuid.UUID] = None,
        user_id: Optional[uuid.UUID] = None,
    ) -> list[Person]:
        """
        The organization's active people; with `unit_id`, those who belong to that unit (identity's
        rule: home unit there or below, or a current extra team member); with `user_id`, only that
        person when they qualify. A unit identity doesn't know has nobody.
        """
        params = {"organization_id": str(organization_id)}
        if unit_id:
            params["unit_id"] = str(unit_id)
        if user_id:
            params["user_id"] = str(user_id)
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}

        try:
            response = await self._http.get(PEOPLE_PATH, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise TeamMembersUnavailableError() from exc

        if response.status_code == 404 and _error_code(response) == "NOT_FOUND":
            return []
        # Anything else (a 5xx, or a 404 from an identity that predates this endpoint) means
        # identity couldn't answer: never read it as "nobody belongs to the team".
        if response.status_code >= 400:
            raise TeamMembersUnavailableError()
        return [
            Person(
                id=uuid.UUID(p["id"]),
                name=p["name"],
                home_unit_id=uuid.UUID(p["home_unit_id"]) if p.get("home_unit_id") else None,
                manager_user_id=uuid.UUID(p["manager_user_id"]) if p.get("manager_user_id") else None,
            )
            for p in response.json()["data"]
        ]


    async def people_names(self, organization_id: uuid.UUID, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
        """
        The names of these users of the organization, active or not (identity's
        /internal/people/names, at most 200 ids at once). Ids identity doesn't know are left out.
        """
        if not user_ids:
            return {}
        params = [("organization_id", str(organization_id)), *(("user_id", str(user_id)) for user_id in user_ids)]
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(PEOPLE_NAMES_PATH, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise PeopleNamesUnavailableError() from exc
        if response.status_code >= 400:
            raise PeopleNamesUnavailableError()
        try:
            return {uuid.UUID(p["id"]): p["name"] for p in response.json()["data"]}
        except (ValueError, KeyError, TypeError) as exc:
            raise PeopleNamesUnavailableError() from exc

    async def org_units(self, organization_id: uuid.UUID, unit_ids: list[uuid.UUID]) -> dict[uuid.UUID, OrgUnit]:
        """
        These units of the organization, with their status (identity's /internal/org-units, at most
        200 at once). Units of another organization, or unknown, are left out.
        """
        if not unit_ids:
            return {}
        params = [("organization_id", str(organization_id)), *(("unit_id", str(unit_id)) for unit_id in unit_ids)]
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(ORG_UNITS_PATH, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise OrgUnitsUnavailableError() from exc
        if response.status_code >= 400:
            raise OrgUnitsUnavailableError()
        try:
            return {
                uuid.UUID(u["id"]): OrgUnit(
                    id=uuid.UUID(u["id"]),
                    name=u["name"],
                    status=u["status"],
                    code=u.get("code", ""),
                    path=u.get("path"),
                    unit_type=u.get("unit_type") or "team",
                )
                for u in response.json()["data"]
            }
        except (ValueError, KeyError, TypeError) as exc:
            raise OrgUnitsUnavailableError() from exc

    async def people_by_email(
        self, organization_id: uuid.UUID, emails: list[str], permission: Optional[str] = None
    ) -> dict[str, Person]:
        """Lower-cased email -> active Person for the given emails."""
        if not emails:
            return {}
        params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
        params.extend(("email", e) for e in emails)
        if permission:
            params.append(("permission", permission))
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(PEOPLE_BY_EMAIL_PATH, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise PeopleNamesUnavailableError() from exc
        if response.status_code >= 400:
            raise PeopleNamesUnavailableError()
        try:
            return {
                p["email"].lower(): Person(id=uuid.UUID(p["id"]), name=p["name"])
                for p in response.json()["data"]
            }
        except (ValueError, KeyError, TypeError) as exc:
            raise PeopleNamesUnavailableError() from exc

    async def org_units_by_code(self, organization_id: uuid.UUID, codes: list[str]) -> dict[str, OrgUnit]:
        """Lower-cased unit code -> OrgUnit for active/known org units."""
        if not codes:
            return {}
        params: list[tuple[str, str]] = [("organization_id", str(organization_id))]
        params.extend(("code", c) for c in codes)
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(ORG_UNITS_BY_CODE_PATH, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise OrgUnitsUnavailableError() from exc
        if response.status_code >= 400:
            raise OrgUnitsUnavailableError()
        try:
            return {
                u["code"].lower(): OrgUnit(
                    id=uuid.UUID(u["id"]),
                    name=u["name"],
                    status=u["status"],
                    code=u["code"],
                    path=u.get("path"),
                    unit_type=u.get("unit_type") or "team",
                )
                for u in response.json()["data"]
            }
        except (ValueError, KeyError, TypeError) as exc:
            raise OrgUnitsUnavailableError() from exc

    async def unit_heads(self, organization_id: uuid.UUID, unit_id: uuid.UUID) -> list[uuid.UUID]:
        """
        Who heads the unit and the units above it, nearest first, each once, skipping units
        without an active head: whom to tell about the unit's work, and whom to escalate to.
        A unit identity doesn't know has nobody.
        """
        params = {"organization_id": str(organization_id), "unit_id": str(unit_id)}
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(UNIT_HEADS_PATH, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise TeamMembersUnavailableError() from exc
        if response.status_code == 404 and _error_code(response) == "NOT_FOUND":
            return []
        if response.status_code >= 400:
            raise TeamMembersUnavailableError()
        heads = [uuid.UUID(u["head_user_id"]) for u in response.json()["data"] if u.get("head_user_id")]
        return list(dict.fromkeys(heads))


    async def work_calendars(self, organization_id: uuid.UUID) -> dict[str, Any]:
        """
        Which working calendar each of the organization's units follows, with the calendars
        (identity's /internal/work-calendars). An organization identity doesn't know has none.
        """
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(
                WORK_CALENDARS_PATH, params={"organization_id": str(organization_id)}, headers=headers
            )
        except httpx.HTTPError as exc:
            raise WorkingCalendarsUnavailableError() from exc
        if response.status_code == 404 and _error_code(response) == "ORGANIZATION_NOT_FOUND":
            return {}
        if response.status_code >= 400:
            raise WorkingCalendarsUnavailableError()
        return response.json()

    async def form_fields(
        self, organization_id: uuid.UUID, object_type: str = "work.work_unit"
    ) -> dict[str, Any]:
        """Read the organization's live form categories & fields from Identity."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(
                f"{FORMS_PATH}/{object_type}",
                params={"organization_id": str(organization_id)},
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise DeliveryServiceError(503, "FORMS_UNAVAILABLE", "Custom field setup is temporarily unavailable") from exc
        if response.status_code == 404:
            return {"object_type": object_type, "revision": 0, "categories": [], "fields": [], "notes": []}
        if response.status_code >= 400:
            raise DeliveryServiceError(503, "FORMS_UNAVAILABLE", "Custom field setup is temporarily unavailable")
        return response.json()


def _error_code(response: httpx.Response) -> Optional[str]:
    """The error code of an identity problem response (top-level `code`), if it carries one."""
    try:
        body: Any = response.json()
    except ValueError:
        return None
    code = body.get("code") if isinstance(body, dict) else None
    return code if isinstance(code, str) else None


def _relayed_error(response: httpx.Response) -> Optional[DeliveryServiceError]:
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
    return DeliveryServiceError(response.status_code, code, message, meta=problem.get("meta"))
