"""Caching and time limits for the MusicBrainz lookups behind the JSON API.

A player opening an artist page must not wait on MusicBrainz' one request per second
for something this server already knows. So a cached answer is served whatever its age,
and refreshed in the background once it is older than ``REFRESH_AFTER``. The lookups
never overwrite their cache with a failed fetch, so an unreachable MusicBrainz leaves
the old answer standing.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import cast

from service.config import settings
from service.metadata.musicbrainz import _CACHE_TTL, ANY_AGE

logger = logging.getLogger(__name__)

REFRESH_AFTER = float(_CACHE_TTL)  # as long as the web UI and the pipeline keep one

# How long a caller waits for something never looked up before. A prolific artist takes
# many requests at one a second, which can outlast a proxy's patience.
FIRST_LOOKUP_WAIT = 20.0

# Lookups in flight, so three devices on one page cause one. Holding the task also keeps
# asyncio from garbage-collecting it mid-flight.
_running: dict[tuple[str, ...], asyncio.Task[object]] = {}


class StillLookingUpError(Exception):
    """Not known yet. The lookup continues, so asking again soon will find it."""


async def bounded_lookup[T](
    key: tuple[str, ...], call: Callable[[], T], wait: float | None = None
) -> T:
    """Run a blocking lookup once per key, and give up waiting — not looking — in time
    to answer the caller. ``call`` must cache its own result for the next attempt."""
    try:
        result = await asyncio.wait_for(
            asyncio.shield(_run_once(key, call)), FIRST_LOOKUP_WAIT if wait is None else wait
        )
    except TimeoutError as exc:
        raise StillLookingUpError from exc
    return cast(T, result)


async def cached_lookup[T](fn: Callable[..., T], mbid: str, wait: float | None = None) -> T:
    """``fn(mbid, cache_dir, max_age=…)`` from cache at any age, else fetched now."""
    def lookup(max_age: float) -> T:
        return fn(mbid, settings.cache_dir, max_age=max_age)

    result = await bounded_lookup(("read", fn.__name__, mbid), lambda: lookup(ANY_AGE), wait)
    # Kept apart from the read: nobody waits on a refresh, or sees one fail. When the
    # answer is still fresh this is only a disk read.
    _run_once(("refresh", fn.__name__, mbid), lambda: lookup(REFRESH_AFTER))
    return result


def _run_once(key: tuple[str, ...], call: Callable[[], object]) -> asyncio.Task[object]:
    if key in _running:
        return _running[key]
    task = asyncio.create_task(asyncio.to_thread(call))
    _running[key] = task

    def finished(done: asyncio.Task[object]) -> None:
        if _running.get(key) is done:
            del _running[key]
        if not done.cancelled() and done.exception() is not None:
            logger.warning("lookup %s failed: %s", key, done.exception())

    task.add_done_callback(finished)
    return task
