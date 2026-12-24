"""Songs marked in the player as the wrong version, to be replaced later.

Marking is all a player does. Finding and choosing the other source is detailed work,
so that happens in audioreap's own Jobs page (library/replacements.py).
"""
from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

from service.api.v1.auth import ApiUser
from service.api.v1.common import Session, User
from service.db.schema import ReplacementRequest
from service.library.replacements import OpenRequest, add_request, list_requests

logger = logging.getLogger(__name__)
router = APIRouter()


class Mark(BaseModel):
    """A song as Navidrome describes it. ``id`` is Navidrome's."""

    id: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=500)
    artist: str = Field(min_length=1, max_length=500)
    album: str | None = Field(default=None, max_length=500)
    duration: int | None = Field(default=None, ge=0)
    reason: Literal["studio", "live", "explicit", "clean", "quality", "wrong", "other"]
    note: str | None = Field(default=None, max_length=500)


def _state(job_state: str | None) -> str:
    if job_state is None:
        return "marked"
    return "needs_review" if job_state == "needs_review" else "downloading"


def _request_json(row: ReplacementRequest, job_state: str | None) -> dict[str, object]:
    return {
        "id": row.id,
        "song_id": row.song_id,
        "title": row.title,
        "artist": row.artist,
        "album": row.album,
        "reason": row.reason,
        "note": row.note,
        "requested_by": row.requested_by,
        "state": _state(job_state),
        "created_at": f"{row.created_at.isoformat()}Z",
    }


async def _visible(session: Session, user: ApiUser) -> list[OpenRequest]:
    return [
        item for item in await list_requests(session) if user.sees_private or not item.is_private
    ]


@router.get("/replacements")
async def list_marks(user: User, session: Session) -> dict[str, object]:
    """What is marked and not replaced yet, by anyone in the household."""
    return {
        "replacements": [
            _request_json(item.request, item.job_state) for item in await _visible(session, user)
        ]
    }


@router.post("/replacements")
async def mark(body: Mark, user: User, session: Session) -> dict[str, object]:
    """Mark a song. Marking it again changes the reason and the note."""
    row, created = await add_request(
        session,
        song_id=body.id,
        title=body.title.strip(),
        artist=body.artist.strip(),
        album=(body.album or "").strip() or None,
        duration_seconds=body.duration,
        reason=body.reason,
        note=(body.note or "").strip() or None,
        user=user.name,
        include_private=user.sees_private,
    )
    logger.info("%s marked %s — %s: %s", user.name, row.artist, row.title, row.reason)
    # Marked before, it may have a replacement under way already.
    job_state = next(
        (i.job_state for i in await list_requests(session) if i.request.id == row.id), None
    )
    return {"created": created, "replacement": _request_json(row, job_state)}


@router.delete("/replacements/{request_id}", status_code=204)
async def unmark(request_id: str, user: User, session: Session) -> Response:
    """Take a mark away. A download that is already replacing the song goes on."""
    item = next((i for i in await _visible(session, user) if i.request.id == request_id), None)
    if item is None:
        raise HTTPException(404, "No such mark")
    await session.delete(item.request)
    await session.commit()
    return Response(status_code=204)
