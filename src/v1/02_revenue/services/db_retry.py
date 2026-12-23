"""Runs a self-contained database operation again when MariaDB picked it as a deadlock victim."""

import asyncio
import logging
import random
from typing import Awaitable, Callable, TypeVar

from sqlalchemy.exc import OperationalError

logger = logging.getLogger("revenue.db_retry")

T = TypeVar("T")
# 1213: deadlock, the transaction was rolled back. 1020: "record has changed since last read" under snapshot
# isolation. 1305: "SAVEPOINT does not exist": the server already ended the transaction (a deadlock victim) when
# the driver asked to roll back to a savepoint, which hides the deadlock's own error.
RETRYABLE_ERROR_CODES = (1213, 1020, 1305)


def is_conflict(exc: OperationalError) -> bool:
    arguments = getattr(exc.orig, "args", ())
    return bool(arguments) and arguments[0] in RETRYABLE_ERROR_CODES


async def retry_on_conflict(operation: Callable[[], Awaitable[T]], *, attempts: int = 4) -> T:
    """
    Calls `operation` (which opens its own session and transaction and keeps no state outside them, or puts
    it back itself) again after a deadlock or snapshot conflict, a few times with a short random wait.
    Any other error, and the last conflict, are raised.
    """
    for attempt in range(1, attempts + 1):
        try:
            return await operation()
        except OperationalError as exc:
            if not is_conflict(exc) or attempt == attempts:
                raise
            logger.info("Database conflict (error %s), trying again (%s of %s)", exc.orig.args[0], attempt, attempts)
            await asyncio.sleep(random.uniform(0.02, 0.1) * attempt)
    raise AssertionError("unreachable")
