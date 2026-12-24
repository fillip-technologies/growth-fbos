"""
Authentication through the identity service.

People holds no users or sessions, so it never trusts caller-supplied ids or token claims.
Each request's `Authorization` and `X-Organization-Id` headers are forwarded to identity's
internal `/authz/actor` endpoint, which runs identity's own checks (token, revoked session,
client lock, active user, organization within the client) and answers with who the caller is,
which organization they act in and the permissions they hold.
"""

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Optional
import uuid

import httpx

from exceptions import AuthServiceUnavailableError, PeopleServiceError, PermissionDeniedError

ACTOR_PATH = "/api/identity/v1/internal/authz/actor"
GRANTS_PATH = "/api/identity/v1/internal/authz/grants"
EMPLOYEES_PATH = "/api/identity/v1/internal/people/employees"
UNIT_HEADS_PATH = "/api/identity/v1/internal/unit-heads"
ORG_UNITS_PATH = "/api/identity/v1/internal/org-units"
ORG_UNITS_BY_CODE_PATH = "/api/identity/v1/internal/org-units/by-code"
EMPLOYMENT_PATH = "/api/identity/v1/internal/people/users"
EMAILS_TAKEN_PATH = "/api/identity/v1/internal/people/emails-taken"
PEOPLE_PATH = "/api/identity/v1/internal/people"
PEOPLE_NAMES_PATH = "/api/identity/v1/internal/people/names"
ROLES_PATH = "/api/identity/v1/internal/people/roles"
ORGANIZATIONS_PATH = "/api/identity/v1/internal/organizations"
WORK_CALENDARS_PATH = "/api/identity/v1/internal/work-calendars"


ALL_PEOPLE_PERMISSIONS: frozenset[str] = frozenset([
    "people.recruitment.read",
    "people.recruitment.manage",
    "people.recruitment.interview",
    "people.employee.read",
    "people.employee.manage",
    "people.attendance.read",
    "people.attendance.manage",
    "people.leave.apply",
    "people.leave.approve",
    "people.compensation.read",
    "people.compensation.manage",
    "people.separation.manage",
    "people.appraisal.read",
    "people.appraisal.manage",
    "people.training.read",
    "people.training.manage",
    "people.role_change.approve",
    "people.role_change.manage",
    "people.worker.import",
    "people.job_description.write",
    "people.job_description.manage",
    "people.letter.read",
    "people.letter.manage",
    "people.discipline.read",
    "people.discipline.manage",
    "people.employee_file.submit_own",
    "people.employee_file.read",
    "people.employee_file.manage",
    "people.employee_file.verify",
    "people.verification.read",
    "people.verification.manage",
])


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

    def require_permission(self, permission: str) -> None:
        if not self.has(permission):
            raise PermissionDeniedError(permission)

    def only_own(self, permission: str) -> bool:
        """Whether `permission` covers only the user's own records rather than everyone's."""
        return not self.is_superuser and permission in self.own_records_only

    def units_for(self, permission: str) -> Optional[frozenset[uuid.UUID]]:
        """The units `permission` is held within, or None when it isn't limited to units."""
        return None if self.is_superuser else self.unit_scopes.get(permission)


@dataclass(frozen=True)
class EmployeeRole:
    """A role applied to the user in Identity."""

    code: str
    name: str


@dataclass(frozen=True)
class IdentityEmployee:
    """An active employee user in identity."""

    id: uuid.UUID
    name: str
    email: str
    phone: Optional[str] = None
    employee_code: Optional[str] = None
    manager_user_id: Optional[uuid.UUID] = None
    home_unit_id: Optional[uuid.UUID] = None
    date_of_joining: Optional[date] = None
    invitation_accepted_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    roles: tuple[EmployeeRole, ...] = ()  # earliest first: the first is the main role


@dataclass(frozen=True)
class UnitHead:
    """A unit and who heads it (None when nobody active does)."""

    unit_id: uuid.UUID
    name: str
    head_user_id: Optional[uuid.UUID] = None


@dataclass(frozen=True)
class IdentityOrgUnit:
    id: uuid.UUID
    code: str
    name: str
    status: str
    path: str = ""


@dataclass(frozen=True)
class ProvisionedUser:
    user_id: uuid.UUID
    email: str
    status: str


@dataclass(frozen=True)
class EmploymentOutcome:
    """What Identity did with a declaration, and what it could not do."""

    status: str
    fields: list[str]
    roles_added: list[str]
    roles_removed: list[str]
    deactivated: bool
    problems: list[str]


@dataclass(frozen=True)
class EmploymentState:
    """What Identity holds for a user, in the shape People declares it."""

    user_id: uuid.UUID
    status: str
    name: str
    phone: Optional[str]
    employee_code: Optional[str]
    home_unit_id: Optional[uuid.UUID]
    manager_user_id: Optional[uuid.UUID]
    managed_roles: frozenset[tuple[str, Optional[uuid.UUID]]]  # (role code lowercased, scope unit)


@dataclass(frozen=True)
class RoleOption:
    """A role of the organization and whether People may grant it."""

    code: str
    name: str
    assignable_by_people: bool


@dataclass(frozen=True)
class AdoptedRoles:
    adopted: list[tuple[str, Optional[uuid.UUID]]]  # (role code, scope unit)
    missing: list[str]


@dataclass(frozen=True)
class IdentityEmployeePage:
    data: list[IdentityEmployee]
    has_more: bool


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

        # with_units: which units each code is limited to, so People narrows records to them (services/access_scope.py).
        body = await self._get_json(ACTOR_PATH, headers=headers, params={"with_units": "true"})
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

    async def org_units(self, organization_id: uuid.UUID, unit_ids: list[uuid.UUID]) -> dict[uuid.UUID, IdentityOrgUnit]:
        unique = list(dict.fromkeys(unit_ids))
        if not unique:
            return {}
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        units: dict[uuid.UUID, IdentityOrgUnit] = {}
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
                units[uuid.UUID(row["id"])] = IdentityOrgUnit(
                    id=uuid.UUID(row["id"]),
                    code=row.get("code", ""),
                    name=row["name"],
                    status=row["status"],
                    path=row.get("path", ""),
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

    async def list_employees(
        self,
        organization_id: uuid.UUID,
        *,
        search: Optional[str] = None,
        user_ids: Optional[list[uuid.UUID]] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> IdentityEmployeePage:
        """Active employee users of the organization, optionally narrowed to `user_ids` or a search."""
        params: dict[str, Any] = {"organization_id": str(organization_id), "limit": limit, "offset": offset}
        if search:
            params["search"] = search
        if user_ids:
            params["user_id"] = [str(user_id) for user_id in user_ids]
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}

        body = await self._get_json(EMPLOYEES_PATH, headers=headers, params=params)
        return IdentityEmployeePage(
            data=[
                IdentityEmployee(
                    id=uuid.UUID(row["id"]),
                    name=row["name"],
                    email=row["email"],
                    phone=row.get("phone"),
                    employee_code=row.get("employee_code"),
                    manager_user_id=uuid.UUID(row["manager_user_id"]) if row.get("manager_user_id") else None,
                    home_unit_id=uuid.UUID(row["home_unit_id"]) if row.get("home_unit_id") else None,
                    date_of_joining=date.fromisoformat(row["date_of_joining"]) if row.get("date_of_joining") else None,
                    invitation_accepted_at=(
                        datetime.fromisoformat(row["invitation_accepted_at"])
                        if row.get("invitation_accepted_at")
                        else None
                    ),
                    created_at=datetime.fromisoformat(row["created_at"]) if row.get("created_at") else None,
                    roles=tuple(EmployeeRole(code=role["code"], name=role["name"]) for role in row.get("roles", [])),
                )
                for row in body["data"]
            ],
            has_more=body["has_more"],
        )

    async def is_active_employee(self, organization_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        """Whether the user is an active employee user of the organization in Identity."""
        page = await self.list_employees(organization_id, user_ids=[user_id], limit=1)
        return any(employee.id == user_id for employee in page.data)

    async def unit_heads(self, organization_id: uuid.UUID, unit_id: uuid.UUID) -> list[UnitHead]:
        """The unit and each unit above it, nearest first, with their heads."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        body = await self._get_json(
            UNIT_HEADS_PATH, headers=headers, params={"organization_id": str(organization_id), "unit_id": str(unit_id)}
        )
        return [
            UnitHead(
                unit_id=uuid.UUID(row["unit_id"]),
                name=row["name"],
                head_user_id=uuid.UUID(row["head_user_id"]) if row.get("head_user_id") else None,
            )
            for row in body["data"]
        ]

    async def declare_employment(self, organization_id: uuid.UUID, user_id: uuid.UUID, declaration: dict[str, Any]) -> EmploymentOutcome:
        """Tell Identity what People holds about the user's login. Repeating the same declaration changes nothing."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        body = await self._get_json(
            f"{EMPLOYMENT_PATH}/{user_id}/employment", headers=headers,
            params={"organization_id": str(organization_id)}, method="PUT", json=declaration,
        )
        applied = body["applied"]
        return EmploymentOutcome(
            status=body["status"], fields=applied["fields"], roles_added=applied["roles_added"],
            roles_removed=applied["roles_removed"], deactivated=applied["deactivated"],
            problems=[f"{problem['field']}: {problem['issue']}" for problem in body["problems"]],
        )

    async def list_roles(self, organization_id: uuid.UUID) -> list[RoleOption]:
        """The organization's roles, for the picker and to check a role exists and may be granted from People."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        body = await self._get_json(ROLES_PATH, headers=headers, params={"organization_id": str(organization_id)})
        return [
            RoleOption(code=row["code"], name=row["name"], assignable_by_people=row["assignable_by_people"])
            for row in body["data"]
        ]

    async def adopt_roles(self, organization_id: uuid.UUID, user_id: uuid.UUID, role_codes: list[str], source_ref: str) -> AdoptedRoles:
        """Make roles the user holds by hand People's own, tied to the post that gives them. Grants and removes nothing."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        body = await self._get_json(
            f"{EMPLOYMENT_PATH}/{user_id}/role-adoptions", headers=headers, method="POST",
            params={"organization_id": str(organization_id)},
            json={"role_codes": role_codes, "source_ref": source_ref},
        )
        return AdoptedRoles(
            adopted=[
                (row["role_code"], uuid.UUID(row["scope_unit_id"]) if row.get("scope_unit_id") else None)
                for row in body["adopted"]
            ],
            missing=body["missing"],
        )

    async def roles_beyond_requester(
        self, organization_id: uuid.UUID, requester_user_id: uuid.UUID, role_codes: list[str], scope_unit_id: Optional[uuid.UUID]
    ) -> list[str]:
        """The roles the requester could not grant themselves with the access they hold."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        body = await self._get_json(
            f"{PEOPLE_PATH}/role-grant-checks", headers=headers, method="POST",
            params={"organization_id": str(organization_id)},
            json={
                "requester_user_id": str(requester_user_id), "role_codes": role_codes,
                "scope_unit_id": str(scope_unit_id) if scope_unit_id else None,
            },
        )
        return body["not_grantable"]

    async def employment_states(self, organization_id: uuid.UUID, user_ids: list[uuid.UUID]) -> list[EmploymentState]:
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        body = await self._get_json(
            f"{EMPLOYMENT_PATH}/employment", headers=headers,
            params={"organization_id": str(organization_id), "user_id": [str(u) for u in user_ids]},
        )
        return [
            EmploymentState(
                user_id=uuid.UUID(row["user_id"]), status=row["status"], name=row["name"], phone=row.get("phone"),
                employee_code=row.get("employee_code"),
                home_unit_id=uuid.UUID(row["home_unit_id"]) if row.get("home_unit_id") else None,
                manager_user_id=uuid.UUID(row["manager_user_id"]) if row.get("manager_user_id") else None,
                managed_roles=frozenset(
                    (role["role_code"].lower(), uuid.UUID(role["scope_unit_id"]) if role.get("scope_unit_id") else None)
                    for role in row["managed_roles"]
                ),
            )
            for row in body["data"]
        ]

    async def organization_timezones(self) -> dict[uuid.UUID, str]:
        """Every active organization's time zone (IANA name), from identity's /internal/organizations."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        body = await self._get_json(ORGANIZATIONS_PATH, headers=headers)
        return {uuid.UUID(row["id"]): row["timezone"] for row in body["data"] if row.get("timezone")}

    async def active_organizations(self) -> list[tuple[uuid.UUID, Optional[str]]]:
        """Every active organization id and its IANA timezone from identity's /internal/organizations."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        body = await self._get_json(ORGANIZATIONS_PATH, headers=headers)
        return [(uuid.UUID(row["id"]), row.get("timezone")) for row in body.get("data", [])]

    async def organization_name(self, organization_id: uuid.UUID) -> Optional[str]:
        """The organization's name; None when identity does not list it as active."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        body = await self._get_json(ORGANIZATIONS_PATH, headers=headers)
        return next((row.get("name") for row in body.get("data", []) if row["id"] == str(organization_id)), None)

    async def org_units_by_code(self, organization_id: uuid.UUID, codes: list[str]) -> dict[str, IdentityOrgUnit]:
        if not codes:
            return {}
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        body = await self._get_json(
            ORG_UNITS_BY_CODE_PATH,
            headers=headers,
            params=[("organization_id", str(organization_id)), *(("code", c) for c in codes)],
        )
        return {
            row["code"].lower(): IdentityOrgUnit(
                id=uuid.UUID(row["id"]),
                code=row["code"],
                name=row["name"],
                status=row["status"],
                path=row.get("path", ""),
            )
            for row in body["data"]
        }

    async def emails_taken(self, emails: list[str], organization_id: Optional[uuid.UUID] = None) -> set[str]:
        """Emails that already have a login; with `organization_id`, its logins left unused by a failed import are free."""
        if not emails:
            return set()
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        params = [("email", e) for e in emails]
        if organization_id is not None:
            params.append(("organization_id", str(organization_id)))
        body = await self._get_json(
            EMAILS_TAKEN_PATH,
            headers=headers,
            params=params,
        )
        return {e.lower() for e in body["taken"]}

    async def provision_user_without_invite(
        self,
        organization_id: uuid.UUID,
        *,
        name: str,
        email: str,
        phone: Optional[str] = None,
        employee_code: Optional[str] = None,
        home_unit_id: Optional[uuid.UUID] = None,
        manager_user_id: Optional[uuid.UUID] = None,
    ) -> ProvisionedUser:
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        body = await self._get_json(
            EMPLOYMENT_PATH,
            headers=headers,
            method="POST",
            params={"organization_id": str(organization_id)},
            json={
                "name": name,
                "email": email,
                "phone": phone,
                "employee_code": employee_code,
                "home_unit_id": str(home_unit_id) if home_unit_id else None,
                "manager_user_id": str(manager_user_id) if manager_user_id else None,
            },
        )
        return ProvisionedUser(user_id=uuid.UUID(body["user_id"]), email=body["email"], status=body["status"])

    async def work_calendars(self, organization_id: uuid.UUID) -> dict[str, Any]:
        """Working calendars configured for the organization (/internal/work-calendars)."""
        headers = {"X-FBOS-Internal-Token": self._internal_token} if self._internal_token else {}
        try:
            response = await self._http.get(
                WORK_CALENDARS_PATH, params={"organization_id": str(organization_id)}, headers=headers
            )
        except httpx.HTTPError as exc:
            raise AuthServiceUnavailableError() from exc
        if response.status_code == 404:
            problem = response.json() if response.content else {}
            code = problem.get("code") if isinstance(problem, dict) else None
            if code == "ORGANIZATION_NOT_FOUND":
                return {}
        if response.status_code >= 400:
            raise relayed_error(response) or AuthServiceUnavailableError()
        return response.json()

    async def _get_json(
        self, path: str, *, headers: dict[str, str], params: Optional[dict[str, Any]] = None,
        method: str = "GET", json: Optional[dict[str, Any]] = None,
    ) -> Any:
        try:
            response = await self._http.request(method, path, headers=headers, params=params, json=json)
        except httpx.HTTPError as exc:
            raise AuthServiceUnavailableError() from exc

        if response.status_code >= 400:
            # A rejection without an error code (a 5xx, or a 404 from an identity that
            # predates this endpoint) means identity couldn't answer, not that the caller is wrong.
            relayed = relayed_error(response) if response.status_code < 500 else None
            raise relayed or AuthServiceUnavailableError()
        return response.json()


def relayed_error(response: httpx.Response) -> Optional[PeopleServiceError]:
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
    return PeopleServiceError(response.status_code, code, message)
