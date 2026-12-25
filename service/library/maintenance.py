"""The library's own upkeep: what is running, how far it is, and how it went last time.

The worker does the work and the web app shows it, so each task keeps one small file
in /data/maintenance, which both of them mount. Writing it never stops a task: a record
that can't be saved is a missing line on a page, not a failed run.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from service.config import settings

logger = logging.getLogger(__name__)

ACTIVE = ("queued", "running")
# A task that hasn't said anything for this long is looked up in the queue.
_QUIET_S = 60.0


@dataclass(frozen=True)
class Task:
    key: str
    title: str
    about: str
    button: str
    job: str = ""                       # the worker's function; empty = done by the web app
    kwargs: dict[str, Any] = field(default_factory=dict)
    confirm: str = ""


TASKS: dict[str, Task] = {t.key: t for t in (
    Task("covers", "Fetch missing covers",
         "Looks for album covers in the Cover Art Archive and saves them as cover.jpg. The music files are not changed.",
         "Fetch covers", "fetch_missing_covers"),
    Task("lyrics", "Fetch missing lyrics",
         "Looks for lyrics on LRCLIB and saves them as .lrc files beside the music. About one track a second.",
         "Fetch lyrics", "fetch_missing_lyrics"),
    Task("lyrics-synced", "Look for synced lyrics",
         "Tracks that only have plain text get lyrics that follow the music, where LRCLIB has them by now.",
         "Look", "fetch_missing_lyrics", {"upgrade_plain": True}),
    Task("lyrics-words", "Add word timing",
         "Synced lyrics also get the time of each word. Timing and text you changed yourself are kept.",
         "Add", "fetch_missing_lyrics", {"add_word_timing": True}),
    Task("replaygain", "Even out the volume",
         "Measures the loudness of tracks that have not been measured yet, so that players can level it. New downloads are measured by themselves.",
         "Measure", "backfill_replaygain"),
    Task("replaygain-full", "Measure everything again",
         "Only needed after changing how loud the music should be. Takes much longer.",
         "Measure all", "backfill_replaygain", {"full": True},
         "Measure every track again, including those already done?"),
    Task("ytdlp", "Update yt-dlp",
         "The part that downloads. Update it when downloads suddenly start failing.",
         "Update", "update_ytdlp"),
    Task("rescan", "Rescan files",
         "Only needed after adding, moving or removing files outside audioreap.",
         "Rescan"),
)}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _path(key: str) -> Path:
    return settings.data_dir / "maintenance" / f"{TASKS[key].key}.json"


def read(key: str) -> dict[str, Any]:
    """The task's record; empty when it has never run or the file can't be read."""
    try:
        record = json.loads(_path(key).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _save(key: str, record: dict[str, Any]) -> None:
    path = _path(key)
    record["updated_at"] = _now()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(json.dumps(record), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        logger.debug("maintenance record %s not saved: %s", key, exc)


class Run:
    """One run of a task, as the code doing it sees it."""

    def __init__(self, key: str) -> None:
        self.key = key
        self.total = 0
        self.done = 0
        self.summary = ""
        self._record = {"job_id": read(key).get("job_id"), "state": "running", "started_at": _now()}
        self._saved = 0.0
        self.save()

    def save(self, **changes: Any) -> None:
        self._record.update(done=self.done, total=self.total, summary=self.summary, **changes)
        self._saved = time.monotonic()
        _save(self.key, self._record)

    def step(self, count: int = 1) -> None:
        """One more done. Saved every other second at most."""
        self.done += count
        if time.monotonic() - self._saved >= 2:
            self.save()


@contextmanager
def recorded(key: str) -> Iterator[Run]:
    run = Run(key)
    try:
        yield run
    except BaseException as exc:  # also cancelled: the worker stopped, or the time was up
        reason = str(exc) or ("Stopped before it was finished" if not isinstance(exc, Exception) else type(exc).__name__)
        run.summary = reason[:300]
        run.save(state="failed", finished_at=_now())
        raise
    run.save(state="done", finished_at=_now())


async def enqueue(key: str) -> bool:
    """Hand the task to the worker. False when it is already waiting or running."""
    from service.acquisition.queue import arq_pool

    if (await settled(key)).get("state") in ACTIVE:
        return False
    task = TASKS[key]
    job_id = f"maintenance:{key}:{uuid.uuid4().hex[:8]}"
    # Before the worker can pick it up, or its "running" would be overwritten.
    previous = read(key)
    _save(key, {"job_id": job_id, "state": "queued", "queued_at": _now()})
    try:
        async with arq_pool() as redis:
            await redis.enqueue_job(task.job, _job_id=job_id, **task.kwargs)
    except Exception:
        _save(key, previous)
        raise
    return True


async def settled(key: str) -> dict[str, Any]:
    """The record, corrected when it says "running" about something nobody is running."""
    record = read(key)
    if record.get("state") not in ACTIVE or _age(record.get("updated_at")) < _QUIET_S:
        return record
    try:
        from arq.jobs import Job, JobStatus

        from service.acquisition.queue import arq_pool

        async with arq_pool() as redis:
            status = await Job(record.get("job_id") or "", redis).status()
    except Exception as exc:  # the queue can't be asked: what we know is all there is
        logger.debug("maintenance task %s could not be looked up: %s", key, exc)
        return record
    if status not in (JobStatus.not_found, JobStatus.complete):
        return record
    record = read(key)  # it may have finished while we asked
    if record.get("state") in ACTIVE:
        record.update(state="failed", finished_at=_now(), summary="Stopped before it was finished")
        _save(key, record)
    return record


def _age(stamp: str | None) -> float:
    try:
        return (datetime.now(UTC) - datetime.fromisoformat(stamp or "")).total_seconds()
    except (ValueError, TypeError):
        return float("inf")


def ago(stamp: str | None) -> str:
    seconds = _age(stamp)
    if seconds == float("inf"):
        return ""
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            count = int(seconds // size)
            return f"{count} {unit}{'' if count == 1 else 's'} ago"
    return "just now"


async def view(key: str) -> dict[str, Any]:
    """The task and its state, ready for a template."""
    record = await settled(key)
    state, done, total = record.get("state", ""), record.get("done") or 0, record.get("total") or 0
    return {
        "task": TASKS[key],
        "state": state,
        "active": state in ACTIVE,
        "done": done,
        "total": total,
        "percent": min(100, round(done / total * 100)) if total else None,
        "summary": record.get("summary") or "",
        "when": ago(record.get("finished_at")),
    }


async def running() -> list[dict[str, Any]]:
    return [v for v in [await view(key) for key in TASKS] if v["active"]]
