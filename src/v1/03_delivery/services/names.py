"""
People's names on what Delivery returns (B11).

Delivery stores only user ids, so every `UserRef` it builds has `name = None` (services/refs.py).
Before a response goes out, `fill_user_names` collects the unnamed `UserRef`s in it, asks
identity's /internal/people/names once (in chunks of its limit) for those ids within the
caller's organization, and writes the names in. Names only: nothing else about anyone.

Only people already on a record the caller may read are named, so nobody unrelated is looked up.
When identity can't answer, the names stay null: a missing name never fails the request.
"""

import logging
import uuid
from collections.abc import Iterable
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

from exceptions import PeopleNamesUnavailableError
from schemas.common import UserRef

logger = logging.getLogger("delivery.names")

# identity's /internal/people/names answers at most this many ids at once.
NAMES_CHUNK = 200

T = TypeVar("T")


class NameDirectory(Protocol):
    async def people_names(self, organization_id: uuid.UUID, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]: ...


def _collect(value: Any, found: list[UserRef], seen: set[int]) -> None:
    if isinstance(value, UserRef):
        found.append(value)
        return
    if isinstance(value, BaseModel):
        if id(value) in seen:
            return
        seen.add(id(value))
        for field_name in type(value).model_fields:
            _collect(getattr(value, field_name, None), found, seen)
        return
    if isinstance(value, dict):
        for item in value.values():
            _collect(item, found, seen)
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            _collect(item, found, seen)


def unnamed_refs(values: Iterable[Any]) -> list[UserRef]:
    """Every `UserRef` without a name inside `values` (models, lists, dicts), in order."""
    found: list[UserRef] = []
    seen: set[int] = set()
    for value in values:
        _collect(value, found, seen)
    return [ref for ref in found if ref.name is None]


async def fill_user_names(directory: NameDirectory, organization_id: uuid.UUID, *values: Any) -> None:
    """Names the unnamed people in `values`, in place. Leaves them null when identity can't say."""
    refs = unnamed_refs(values)
    if not refs:
        return
    ids = list(dict.fromkeys(ref.id for ref in refs))
    names: dict[uuid.UUID, str] = {}
    try:
        for start in range(0, len(ids), NAMES_CHUNK):
            names.update(await directory.people_names(organization_id, ids[start : start + NAMES_CHUNK]))
    except PeopleNamesUnavailableError:
        # A missing name never fails the request: the console shows what it has.
        logger.warning("Could not name %d people for organization %s", len(ids), organization_id)
        return
    for ref in refs:
        ref.name = names.get(ref.id)


class UserNamer:
    """What a route calls on its result: `return await names(result)`."""

    def __init__(self, directory: NameDirectory, organization_id: uuid.UUID) -> None:
        self._directory = directory
        self._organization_id = organization_id

    async def __call__(self, result: T) -> T:
        await fill_user_names(self._directory, self._organization_id, result)
        return result
