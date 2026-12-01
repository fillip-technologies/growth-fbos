"""
People's names on what Delivery returns (B11).

Delivery stores only user ids, so every `UserRef` it builds has `name = None` (services/refs.py).
Before a response goes out, `fill_user_names` collects the unnamed `UserRef`s in it, asks
identity's /internal/people/names once (in chunks of its limit) for those ids within the
caller's organization, and writes the names in. Names only: nothing else about anyone.

Only people already on a record the caller may read are named, so nobody unrelated is looked up.
When identity can't answer, the names stay null: a missing name never fails the request.

Names identity gave are kept for a few minutes per organization (`NameCache`), so a page asks
identity only for people it hasn't named lately: most requests ask it nothing. A name changed in
identity shows here within that time. Nothing identity didn't answer is kept.
"""

import logging
import time
import uuid
from collections.abc import Iterable
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

from exceptions import PeopleNamesUnavailableError
from schemas.common import UserRef

logger = logging.getLogger("delivery.names")

# identity's /internal/people/names answers at most this many ids at once.
NAMES_CHUNK = 200
# How long a name is kept, and how many at most (the oldest go first).
NAME_TTL_SECONDS = 300
NAME_CACHE_SIZE = 5000


class NameCache:
    """Names identity gave, per (organization, person), for `ttl` seconds."""

    def __init__(self, ttl: float = NAME_TTL_SECONDS, size: int = NAME_CACHE_SIZE) -> None:
        self._ttl = ttl
        self._size = size
        self._entries: dict[tuple[uuid.UUID, uuid.UUID], tuple[float, str]] = {}

    def get(self, organization_id: uuid.UUID, user_id: uuid.UUID) -> str | None:
        entry = self._entries.get((organization_id, user_id))
        if entry is None:
            return None
        stored_at, name = entry
        if time.monotonic() - stored_at > self._ttl:
            del self._entries[(organization_id, user_id)]
            return None
        return name

    def put(self, organization_id: uuid.UUID, names: dict[uuid.UUID, str]) -> None:
        now = time.monotonic()
        for user_id, name in names.items():
            self._entries.pop((organization_id, user_id), None)
            self._entries[(organization_id, user_id)] = (now, name)
        # Dicts keep insertion order: the first keys are the oldest.
        while len(self._entries) > self._size:
            del self._entries[next(iter(self._entries))]

    def clear(self) -> None:
        self._entries.clear()


name_cache = NameCache()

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
    for user_id in ids:
        known = name_cache.get(organization_id, user_id)
        if known is not None:
            names[user_id] = known
    missing = [user_id for user_id in ids if user_id not in names]
    try:
        for start in range(0, len(missing), NAMES_CHUNK):
            found = await directory.people_names(organization_id, missing[start : start + NAMES_CHUNK])
            name_cache.put(organization_id, found)
            names.update(found)
    except PeopleNamesUnavailableError:
        # A missing name never fails the request: the console shows what it has.
        logger.warning("Could not name %d people for organization %s", len(missing), organization_id)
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
