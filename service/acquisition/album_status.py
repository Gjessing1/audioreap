"""Where each album stands: in the library, on its way, or neither.

One status per release group, the same on every device, because it is derived from the
job rows and the index rather than remembered by whoever pressed Get.
"""
from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from service.db.schema import AcquisitionJobRow, AlbumAcquisitionJob

# A request whose track list never arrived. The worker died before creating the tracks,
# or the queue was lost; without a limit the album would say "queued" for ever and
# refuse to be asked for again.
STALLED_AFTER = timedelta(hours=24)

def utc_now() -> datetime:
    """Naive UTC, as the database stores it."""
    return datetime.now(UTC).replace(tzinfo=None)


IN_FLIGHT = ("queued", "downloading", "needs_review")


@dataclass(frozen=True)
class AlbumRequest:
    """The newest download of one release group, folded from its track jobs."""

    job_id: str
    state: str  # queued | downloading | needs_review | failed | done
    total: int
    active: int
    review: int
    failed: int
    done: int


def fold_state(job: AlbumAcquisitionJob, counts: dict[str, int], now: datetime) -> str:
    review, failed, done = (counts.get(s, 0) for s in ("needs_review", "failed", "done"))
    active = sum(counts.values()) - review - failed - done - counts.get("cancelled", 0)
    if active:
        waiting = counts.get("queued", 0) + counts.get("waiting", 0)
        return "queued" if active == waiting and not (review or done or failed) else "downloading"
    if review:
        return "needs_review"
    if counts:
        # Cancelling every track is a decision, not a failure.
        return "failed" if failed else "done"
    if job.track_count:
        # The worker counts the tracks as it creates them, so there were some: either
        # we had them all, or they are settled and cleared from the list.
        return "done"
    if job.state in ("queued", "running"):
        return "failed" if now - job.created_at > STALLED_AFTER else "queued"
    return "failed" if job.state == "failed" else "done"


async def album_requests(
    session: AsyncSession, release_group_ids: Collection[str]
) -> dict[str, AlbumRequest]:
    refs = [f"mbid:{rg_id}" for rg_id in release_group_ids]
    jobs: dict[str, AlbumAcquisitionJob] = {}
    for start in range(0, len(refs), 500):  # stay under SQLite's variable limit
        rows = (await session.execute(
            select(AlbumAcquisitionJob)
            .where(AlbumAcquisitionJob.album_ref.in_(refs[start:start + 500]))
            .order_by(AlbumAcquisitionJob.created_at)
        )).scalars().all()
        jobs.update({row.album_ref.removeprefix("mbid:"): row for row in rows})
    counts = await child_counts(session, [job.id for job in jobs.values()])
    now = utc_now()
    result = {}
    for rg_id, job in jobs.items():
        c = counts.get(job.id, {})
        review, failed, done = (c.get(s, 0) for s in ("needs_review", "failed", "done"))
        result[rg_id] = AlbumRequest(
            job_id=job.id,
            state=fold_state(job, c, now),
            total=sum(c.values()),
            active=max(0, sum(c.values()) - review - failed - done - c.get("cancelled", 0)),
            review=review,
            failed=failed,
            done=done,
        )
    return result


async def child_counts(
    session: AsyncSession, album_job_ids: Collection[str]
) -> dict[str, dict[str, int]]:
    if not album_job_ids:
        return {}
    counts: dict[str, dict[str, int]] = {}
    for album_id, state, count in (await session.execute(
        select(
            AcquisitionJobRow.album_job_id,
            AcquisitionJobRow.state,
            func.count(AcquisitionJobRow.id),
        )
        .where(AcquisitionJobRow.album_job_id.in_(album_job_ids))
        .group_by(AcquisitionJobRow.album_job_id, AcquisitionJobRow.state)
    )).all():
        counts.setdefault(album_id, {})[state] = count
    return counts


def status_json(request: AlbumRequest | None, owned_tracks: int) -> dict[str, object]:
    """What the client shows. Work in progress wins over what is already there, so a
    half-owned album being completed reads as downloading; a past failure does not."""
    if request is not None and request.state in IN_FLIGHT:
        state = request.state
    elif owned_tracks:
        state = "in_library"
    elif request is not None and request.state == "failed":
        state = "failed"
    else:
        state = "missing"
    return {
        "state": state,
        "tracks_in_library": owned_tracks,
        "download": None if request is None or state in ("in_library", "missing") else {
            "id": request.job_id,
            "total": request.total,
            "active": request.active,
            "needs_review": request.review,
            "done": request.done,
            "failed": request.failed,
        },
    }
