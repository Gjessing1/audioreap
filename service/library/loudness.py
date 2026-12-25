"""How much of the library has its loudness measured, for Library → Maintenance.

The tags in the files are what players use, so they are what is counted. Reading them all
takes a while the first time; after that only what changed is read again, from a small file
in /cache that says what was found and when.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from pathlib import Path

from service.config import settings
from service.library.tagger import has_loudness

logger = logging.getLogger(__name__)

# The longest one request looks. The next one goes on from there.
_BUDGET_S = 10.0
_lock = threading.Lock()


def _cache() -> Path:
    return settings.cache_dir / "loudness.json"


def coverage(paths: list[str], budget: float = _BUDGET_S) -> tuple[int, int] | None:
    """(measured, files there are). None when it needs more time: ask again."""
    if not _lock.acquire(blocking=False):  # another page is counting already
        return None
    try:
        return _count(paths, time.monotonic() + budget)
    finally:
        _lock.release()


def _count(paths: list[str], until: float) -> tuple[int, int] | None:
    try:
        known = json.loads(_cache().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        known = {}
    if not isinstance(known, dict):
        known = {}
    now: dict[str, list] = {}
    fresh, complete = 0, True
    for path in paths:
        try:
            mtime = Path(path).stat().st_mtime
        except OSError:
            continue  # gone from disk: Health says so
        seen = known.get(path)
        if seen and seen[0] == mtime:
            now[path] = seen
        elif time.monotonic() < until:
            now[path] = [mtime, has_loudness(Path(path))]
            fresh += 1
        else:
            complete = False
    if fresh or len(now) != len(known):
        _save(now)
    return (sum(1 for _, measured in now.values() if measured), len(now)) if complete else None


def _save(found: dict[str, list]) -> None:
    path = _cache()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(json.dumps(found), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        logger.debug("loudness count not saved: %s", exc)
