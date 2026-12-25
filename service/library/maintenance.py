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
    button: str
    where: str                          # the one page it is started from
    idle: str = ""                      # said until it has run once
    about: str = ""                     # for the page it is on, never the row
    job: str = ""                       # the worker's function; empty = done by the web app
    kwargs: dict[str, Any] = field(default_factory=dict)
    confirm: str = ""


_LYRICS = "/library/health/no-lyrics"
_LOUDNESS = "/library/maintenance/loudness"
TASKS: dict[str, Task] = {t.key: t for t in (
    Task("covers", "Find missing covers", "Find", "/library/health/no-cover",
         "From the Cover Art Archive",
         "Covers are saved as cover.jpg in the album’s folder. The music files are not changed.",
         "fetch_missing_covers"),
    Task("lyrics", "Find missing lyrics", "Find", _LYRICS, "From LRCLIB, about one track a second",
         "Lyrics are saved in a separate file beside the music.", "fetch_missing_lyrics"),
    Task("lyrics-synced", "Upgrade to synced lyrics", "Upgrade", _LYRICS, "For tracks with plain text only",
         job="fetch_missing_lyrics", kwargs={"upgrade_plain": True}),
    Task("lyrics-words", "Add word timing", "Add", _LYRICS, "For tracks with synced lyrics",
         "Timing and text you changed yourself are kept.", "fetch_missing_lyrics", {"add_word_timing": True}),
    Task("replaygain", "Measure new tracks", "Measure", _LOUDNESS, "Only tracks without a measurement",
         job="backfill_replaygain"),
    Task("replaygain-full", "Measure all tracks again", "Measure all", _LOUDNESS, "Can take hours",
         job="backfill_replaygain", kwargs={"full": True},
         confirm="Measure every track again? This can take hours, and changes the loudness tags in all files."),
    Task("tempo", "Detect tempo", "Detect", "/library/maintenance", "Adds BPM to tracks without it",
         job="detect_missing_tempo"),
    Task("ytdlp", "Download engine", "Update", "/settings/server", job="update_ytdlp"),
    Task("rescan", "Scan library", "Rescan", "/library/maintenance",
         "Finds music that was added or changed outside Audioreap"),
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
        previous = read(key)
        self._record = {"job_id": previous.get("job_id"), "state": "running", "started_at": _now(),
                        "last_ok": _last_ok(previous)}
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
    now = _now()
    run.save(state="done", finished_at=now, last_ok=now)


async def enqueue(key: str) -> bool:
    """Hand the task to the worker. False when it is already waiting or running."""
    from service.acquisition.queue import arq_pool

    if (await settled(key)).get("state") in ACTIVE:
        return False
    task = TASKS[key]
    job_id = f"maintenance:{key}:{uuid.uuid4().hex[:8]}"
    # Before the worker can pick it up, or its "running" would be overwritten.
    previous = read(key)
    _save(key, {"job_id": job_id, "state": "queued", "queued_at": _now(), "last_ok": _last_ok(previous)})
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


def _last_ok(record: dict[str, Any]) -> str | None:
    """When it last went well, which a failure since then doesn't change."""
    return record.get("last_ok") or (record.get("finished_at") if record.get("state") == "done" else None)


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


def _engine_version() -> str:
    from service.providers import ytdlp_update

    try:
        return f"Version {ytdlp_update.version()}"
    except Exception:
        return "Version unknown"


def _status(task: Task, state: str, when: str, summary: str) -> str:
    """The one line under the title while nothing is going on."""
    if state == "failed":
        return f"Failed {when}" + (f": {summary}" if summary else "")
    if task.key == "ytdlp":  # the version is what matters, however it got there
        return _engine_version() + (f" · checked {when}" if state == "done" else "")
    if state == "done":
        when = when[:1].upper() + when[1:]
        return f"{when} · {summary}" if summary else when
    return task.idle


async def view(key: str) -> dict[str, Any]:
    """The task and its state, ready for a template."""
    record = await settled(key)
    state, done, total = record.get("state", ""), record.get("done") or 0, record.get("total") or 0
    when, summary = ago(record.get("finished_at")), record.get("summary") or ""
    return {
        "task": TASKS[key],
        "state": state,
        "active": state in ACTIVE,
        "done": done,
        "total": total,
        "percent": min(100, round(done / total * 100)) if total else None,
        "summary": summary,
        "when": when,
        "last_ok": _last_ok(record),
        "last_ok_ago": ago(_last_ok(record)),
        "status": _status(TASKS[key], state, when, summary),
    }


async def running() -> list[dict[str, Any]]:
    return [v for v in [await view(key) for key in TASKS] if v["active"]]
