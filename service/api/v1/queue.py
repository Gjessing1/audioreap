"""The download queue and its review gate, in the few steps a player needs.

Listen, approve, reject, try again. Correcting tags, picking another source and
re-matching stay in audioreap's own review card.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from service.acquisition.album_status import STALLED_AFTER, utc_now
from service.api.routes import jobs as job_routes
from service.api.v1.auth import ApiUser, require_signature, signed_url
from service.api.v1.common import Session, User
from service.core.job_model import job_row_to_model
from service.db import session as db
from service.db.schema import AcquisitionJobRow, AlbumAcquisitionJob
from service.library.visibility import PRIVATE, artist_is_private, is_private_path

logger = logging.getLogger(__name__)
router = APIRouter()

View = Literal["review", "active", "failed", "completed"]
_FINISHED = ("done", "failed", "cancelled")
# Placing moves the file into the library; cancelling then would leave it half recorded.
_CANCELLABLE = (
    "queued", "waiting", "downloading", "processing", "enriching", "tagging", "importing",
)

# Batches keep running after the answer; the set keeps them from being collected.
_approving: set[asyncio.Task[None]] = set()


def _view_of(state: str) -> View:
    if state == "needs_review":
        return "review"
    if state == "failed":
        return "failed"
    return "completed" if state in _FINISHED else "active"


def _is_hidden(user: ApiUser, row: AcquisitionJobRow, meta: dict) -> bool:
    """A job for music that is, or is about to be, in the private library."""
    if user.sees_private:
        return False
    try:
        candidate = json.loads(row.candidate_json or "{}")
    except ValueError:
        candidate = {}
    replaces = meta.get("replace_path") or candidate.get("replace_path")
    if meta.get("visibility") == PRIVATE or (replaces and is_private_path(Path(replaces))):
        return True
    if meta.get("is_enrichment") and row.staging_path and is_private_path(Path(row.staging_path)):
        return True
    return any(
        artist_is_private(source.get("albumartist") or source.get("artist"))
        for source in (meta, candidate)
    )


def _actions(row: AcquisitionJobRow) -> list[str]:
    """What may be done with a job now. The client offers exactly these."""
    if row.state == "needs_review":
        staged = bool(row.staging_path and Path(row.staging_path).exists())
        if staged:
            return ["approve", "reject"]
        # No file was ever staged when no source was good enough; downloading the same
        # poor match wouldn't help, so choosing one is left to audioreap's review card.
        return ["retry", "reject"] if row.staging_path else ["reject"]
    if row.state == "failed":
        actions = ["retry"] if row.candidate_json else []
        if job_routes._restore_available(row):
            actions.append("restore")
        return [*actions, "dismiss"]
    if row.state in _FINISHED:
        return ["dismiss"]
    return ["cancel"] if row.state in _CANCELLABLE else []


def _job_json(row: AcquisitionJobRow, meta: dict) -> dict[str, object]:
    ref = job_row_to_model(row).track_ref
    job: dict[str, object] = {
        "id": row.id,
        "view": _view_of(row.state),
        "state": row.state,
        "progress": row.progress,
        "title": ref.title,
        "artist": ref.artist,
        "album": ref.album,
        "album_job_id": row.album_job_id,
        "error": row.error,
        "created_at": f"{row.created_at.isoformat()}Z",
        "updated_at": f"{row.updated_at.isoformat()}Z",
        "actions": _actions(row),
        "review": None,
    }
    if row.state == "needs_review":
        confidence, flag = job_routes._classify_review_confidence(row, meta)
        staged = bool(row.staging_path and Path(row.staging_path).exists())
        job["review"] = {
            "confidence": confidence,  # verified | probable | flagged
            "reason": job_routes._review_reason(confidence, flag, meta),
            "source": job_routes._source_summary(row, meta),
            "stream_url": signed_url(f"/jobs/{row.id}/stream", expires=True) if staged else None,
            "cover_url": signed_url(f"/jobs/{row.id}/cover", expires=True) if staged else None,
        }
    return job


@router.get("/jobs")
async def list_jobs(
    user: User,
    session: Session,
    view: View = "review",
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> dict[str, object]:
    """One view of the queue, newest first, with counts for the others."""
    open_rows = (await session.execute(
        select(AcquisitionJobRow)
        .where(AcquisitionJobRow.state.notin_(("done", "cancelled")))
        .order_by(AcquisitionJobRow.created_at.desc(), AcquisitionJobRow.id)
    )).scalars().all()
    rows = [r for r in open_rows if not _is_hidden(user, r, job_routes._row_resolved_meta(r))]
    counts = Counter(_view_of(r.state) for r in rows)
    if view == "completed":
        done = (await session.execute(
            select(AcquisitionJobRow)
            .where(AcquisitionJobRow.state.in_(("done", "cancelled")))
            .order_by(AcquisitionJobRow.updated_at.desc(), AcquisitionJobRow.id)
            .limit(limit)
        )).scalars().all()
        shown = [r for r in done if not _is_hidden(user, r, job_routes._row_resolved_meta(r))]
    else:
        shown = [r for r in rows if _view_of(r.state) == view][:limit]
    return {
        "counts": {v: counts[v] for v in ("review", "active", "failed")},
        "jobs": [_job_json(r, job_routes._row_resolved_meta(r)) for r in shown],
        "albums": await _albums_json(session, user, shown, with_unstarted=view == "active"),
    }


async def _albums_json(
    session: AsyncSession, user: ApiUser, rows: list[AcquisitionJobRow], *, with_unstarted: bool
) -> list[dict[str, object]]:
    """The albums the listed jobs belong to, so the client can group them. The active
    view adds those whose tracks don't exist yet: asked for, not started."""
    ids = {r.album_job_id for r in rows if r.album_job_id}
    albums = list((await session.execute(
        select(AlbumAcquisitionJob).where(AlbumAcquisitionJob.id.in_(ids))
    )).scalars().all())
    if with_unstarted:
        waiting = (await session.execute(
            select(AlbumAcquisitionJob).where(
                AlbumAcquisitionJob.state.in_(("queued", "running")),
                AlbumAcquisitionJob.id.notin_(ids),
                # Set once the tracks are created; without it they are still to come.
                func.coalesce(AlbumAcquisitionJob.track_count, 0) == 0,
                AlbumAcquisitionJob.created_at > utc_now() - STALLED_AFTER,
            )
        )).scalars().all()
        albums += [
            a for a in waiting if user.sees_private or not artist_is_private(a.album_artist)
        ]
    return [
        {
            "id": a.id,
            "title": a.album_title,
            "artist": a.album_artist,
            "release_group_id": a.album_ref.removeprefix("mbid:")
            if a.album_ref.startswith("mbid:") else None,
        }
        for a in albums
    ]


async def _load(session: AsyncSession, user: ApiUser, job_id: str) -> AcquisitionJobRow:
    row = await session.get(AcquisitionJobRow, job_id)
    if row is None or _is_hidden(user, row, job_routes._row_resolved_meta(row)):
        raise HTTPException(404, "No such job")
    return row


async def _load_for(
    session: AsyncSession, user: ApiUser, job_id: str, action: str
) -> AcquisitionJobRow:
    row = await _load(session, user, job_id)
    if action not in _actions(row):
        # Usually someone else got there first; the client should refresh its list.
        raise HTTPException(409, f"Can't {action} this download any more")
    return row


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, user: User, session: Session) -> dict[str, object]:
    row = await _load(session, user, job_id)
    return _job_json(row, job_routes._row_resolved_meta(row))


class ApproveMany(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=200)


@router.post("/jobs/approve", status_code=202)
async def approve_many(body: ApproveMany, user: User, session: Session) -> dict[str, object]:
    """Approve several at once. Answers before they are placed — an album takes longer
    than a proxy will wait — so poll the queue: a job that fails stays in review with
    its ``error`` set."""
    accepted = []
    for job_id in dict.fromkeys(body.ids):
        row = await session.get(AcquisitionJobRow, job_id)
        if (
            row is not None
            and not _is_hidden(user, row, job_routes._row_resolved_meta(row))
            and "approve" in _actions(row)
        ):
            accepted.append(job_id)
    if accepted:
        task = asyncio.create_task(_approve_in_background(accepted))
        _approving.add(task)
        task.add_done_callback(_approving.discard)
    return {"accepted": accepted}


async def _approve_in_background(job_ids: list[str]) -> None:
    try:
        async with db.AsyncSessionLocal() as session:
            await job_routes.approve_rows(session, job_ids)
    except Exception:
        logger.exception("Approving %d jobs stopped early", len(job_ids))


@router.post("/jobs/{job_id}/approve")
async def approve(job_id: str, user: User, session: Session) -> dict[str, object]:
    """Tag the file and move it into the library."""
    await _load_for(session, user, job_id, "approve")
    outcome = (await job_routes.approve_rows(session, [job_id]))[0]
    if outcome["status"] != "success":
        raise HTTPException(409, outcome["message"])
    return await _after(session, job_id)


async def _after(session: AsyncSession, job_id: str) -> dict[str, object]:
    row = await session.get(AcquisitionJobRow, job_id)
    if row is None:
        raise HTTPException(404, "No such job")
    return _job_json(row, job_routes._row_resolved_meta(row))


def _simple_action(
    name: str, run: Callable[[AsyncSession, AcquisitionJobRow], Awaitable[object]], doc: str
) -> None:
    async def endpoint(job_id: str, user: User, session: Session) -> dict[str, object]:
        row = await _load_for(session, user, job_id, name)
        await run(session, row)
        return await _after(session, job_id)

    endpoint.__name__ = f"{name}_job"
    endpoint.__doc__ = doc
    router.post(f"/jobs/{{job_id}}/{name}")(endpoint)


_simple_action("reject", job_routes.reject_row, "Move the file to Trash; restore undoes it.")
_simple_action("restore", job_routes.restore_row, "Bring a rejected file back to review.")
_simple_action("retry", job_routes.retry_row, "Download it again from the same source.")
_simple_action("cancel", job_routes.cancel_row, "Stop a download that hasn't finished.")


@router.delete("/jobs/{job_id}", status_code=204)
async def dismiss(job_id: str, user: User, session: Session) -> Response:
    """Forget a finished job. The music itself is not touched."""
    row = await _load_for(session, user, job_id, "dismiss")
    await session.delete(row)
    await session.commit()
    return Response(status_code=204)


@router.get("/jobs/{job_id}/stream")
async def stream(job_id: str, request: Request, session: Session) -> Response:
    """The staged file, to listen before approving."""
    require_signature(f"/jobs/{job_id}/stream", request)
    return await job_routes.stream_staged_job(job_id, session)


@router.get("/jobs/{job_id}/cover")
async def cover(job_id: str, request: Request, session: Session) -> Response:
    require_signature(f"/jobs/{job_id}/cover", request)
    return await job_routes.job_cover_art(job_id, session)
