"""Web-layer helpers for enqueuing arq jobs on a throw-away Redis pool.

Every acquire route used to open its own pool with ten lines of boilerplate;
these helpers keep the pool lifecycle and the acquire_track kwarg envelope in
one place. Error handling stays at the call site — some routes answer a dead
queue with HTTP 503, others with an inline error badge.
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from service.config import settings
from service.core.models import TrackCandidate

logger = logging.getLogger(__name__)


@asynccontextmanager
async def arq_pool() -> AsyncIterator:
    """Yield a fresh arq Redis pool and close it afterwards."""
    from arq import create_pool
    from arq.connections import RedisSettings

    redis = await create_pool(RedisSettings.from_dsn(settings.redis_url))
    try:
        yield redis
    finally:
        await redis.aclose()


async def queue_health() -> tuple[bool, bool]:
    """(the queue answers, a worker is taking jobs from it)"""
    import redis.asyncio as aioredis

    try:
        client = aioredis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=2)
        try:
            beat = await client.get("audioreap:worker:heartbeat")
        finally:
            await client.aclose()
    except Exception as exc:
        logger.debug("queue health probe failed: %s", exc)
        return False, False
    try:
        # The worker writes naive UTC, once a minute.
        age = datetime.now(UTC).replace(tzinfo=None) - datetime.fromisoformat((beat or b"").decode())
    except ValueError:
        return True, False
    return True, age < timedelta(minutes=2)


async def running_concurrency() -> int | None:
    """How many downloads the running worker takes at once; None when nobody says."""
    import redis.asyncio as aioredis

    try:
        client = aioredis.from_url(settings.redis_url, socket_connect_timeout=1, socket_timeout=1)
        try:
            return int(await client.get("audioreap:worker:max_jobs"))
        finally:
            await client.aclose()
    except Exception as exc:
        logger.debug("worker concurrency unknown: %s", exc)
        return None


async def queued_job_ids(redis) -> set[str]:
    """Download jobs that arq still has ahead of it: due later, or waiting for a free worker.
    One that a worker had started is not among them."""
    from arq.constants import default_queue_name, in_progress_key_prefix

    keys = [k.decode() if isinstance(k, bytes) else k
            for k in await redis.zrange(default_queue_name, 0, -1)]
    keys = [k for k in keys if k.startswith("acquire:")]
    return {k.split(":")[1] for k in keys if not await redis.exists(in_progress_key_prefix + k)}


async def drop_queued(redis, job_id: str) -> None:
    """Take every waiting attempt at a job out of the queue, so that it can't run twice."""
    from arq.constants import default_queue_name

    try:
        for key in await redis.zrange(default_queue_name, 0, -1):
            name = key.decode() if isinstance(key, bytes) else key
            if name == f"acquire:{job_id}" or name.startswith(f"acquire:{job_id}:"):
                await redis.zrem(default_queue_name, key)
    except Exception as exc:
        logger.debug("best-effort dequeue failed: %s", exc)


async def enqueue_acquire_track(
    redis,
    job_id: str,
    *,
    provider_name: str,
    provider_ref: str,
    candidate_json: str,
    unique_retry: bool = False,
) -> None:
    """Enqueue one acquire_track job.

    `unique_retry=True` appends a random suffix to the arq job ID so arq's NX
    dedup doesn't block a retry while the prior attempt's key lingers in Redis.
    """
    arq_job_id = f"acquire:{job_id}"
    if unique_retry:
        await drop_queued(redis, job_id)
        arq_job_id += f":{uuid.uuid4().hex[:8]}"
    await redis.enqueue_job(
        "acquire_track",
        job_id=job_id,
        provider_name=provider_name,
        provider_ref=provider_ref,
        candidate_json=candidate_json,
        music_dir=str(settings.music_dir),
        tmp_acquire_dir=str(settings.tmp_acquire_dir),
        _job_id=arq_job_id,
    )


async def enqueue_album_from_mb(
    redis,
    album_job_id: str,
    *,
    release_group_id: str,
    artist_name: str,
    job_key_prefix: str = "album",
) -> None:
    """Enqueue one acquire_album_from_mb job (album batch coordinator)."""
    await redis.enqueue_job(
        "acquire_album_from_mb",
        album_job_id=album_job_id,
        release_group_id=release_group_id,
        artist_name=artist_name,
        music_dir=str(settings.music_dir),
        tmp_acquire_dir=str(settings.tmp_acquire_dir),
        _job_id=f"{job_key_prefix}:{album_job_id}",
    )


async def queue_candidate(
    session: AsyncSession, candidate: TrackCandidate, *, query: str
) -> tuple[str, bool]:
    """Create (or reuse) the job for one candidate and hand it to the worker.

    Returns (job_id, created). Raises 503 when Redis is unreachable; the row is then
    left failed and retryable rather than claiming to be queued.
    """
    from service.acquisition.jobs import create_or_get_active_job, mark_enqueue_failed

    job_id, created = await create_or_get_active_job(
        session,
        provider_name=candidate.provider,
        provider_ref=candidate.provider_ref,
        candidate=candidate,
        query=query,
    )
    await session.commit()
    if created:
        try:
            async with arq_pool() as redis:
                await enqueue_acquire_track(
                    redis, job_id,
                    provider_name=candidate.provider,
                    provider_ref=candidate.provider_ref,
                    candidate_json=candidate.model_dump_json(),
                )
        except Exception as exc:
            await mark_enqueue_failed(session, job_id, exc)
            raise HTTPException(503, f"Queue unavailable: {exc}") from exc
    return job_id, created
