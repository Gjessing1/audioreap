"""Tracks marked in the player to get another source: a live take where the studio
version was wanted, the clean version instead of the explicit one.

Marking downloads nothing. The mark waits in the Jobs page's Jellysonic queue until a
source is picked there, which starts an ordinary source replacement. It goes away by
itself once that replacement is in the library, and comes back if it fails.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import ColumnElement, and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from service.core.normalize import normalize
from service.db.schema import (
    AcquisitionJobRow,
    AlbumAcquisitionJob,
    Artist,
    ReplacementRequest,
    Track,
)
from service.library.visibility import artist_is_private, is_private_path

# What was wrong, as the player sends it, and what the Jobs page says.
REASONS = {
    "studio": "Studio version",
    "live": "Live version",
    "explicit": "Explicit version",
    "clean": "Clean version",
    "quality": "Better sound",
    "wrong": "Wrong song",
    "other": "Something else",
}

# Helps the source search along; what was typed as a note is for people.
_SEARCH_WORDS = {
    "studio": "official audio", "live": "live", "explicit": "explicit", "clean": "clean",
}

# Guests move between ARTIST and TITLE, so one side can have them and the other not.
_GUESTS = re.compile(r"\s*[(\[](?:feat|ft|featuring)\b[^)\]]*[)\]]", re.IGNORECASE)
_LIVE_NOTE = re.compile(r"\s*[(\[][^)\]]*\blive\b[^)\]]*[)\]]|\s+-\s+live\b.*$", re.IGNORECASE)

_ENDED = ("done", "failed", "cancelled")


@dataclass(frozen=True)
class OpenRequest:
    request: ReplacementRequest
    track: Track | None  # None when the player's song can't be found in our index
    job_state: str | None  # of the replacement under way, if any

    @property
    def is_private(self) -> bool:
        if self.track is not None and self.track.file is not None:
            return is_private_path(Path(self.track.file.path))
        return artist_is_private(self.request.artist)

    @property
    def reason_label(self) -> str:
        return REASONS.get(self.request.reason, self.request.reason)

    @property
    def search_text(self) -> str:
        title = self.request.title
        if self.request.reason == "studio":
            title = _LIVE_NOTE.sub("", title) or title
        words = _SEARCH_WORDS.get(self.request.reason, "")
        return f"{self.request.artist} - {title} {words}".strip()


def _key(text: str | None) -> str:
    return normalize(_GUESTS.sub("", text or ""))


async def find_track(
    session: AsyncSession,
    *,
    title: str,
    artist: str,
    album: str | None,
    duration_seconds: int | None,
    include_private: bool = True,
) -> Track | None:
    """Our row for a song the player describes. Navidrome doesn't tell a Subsonic
    client where the file is, so the tags have to do: they come from the same file."""
    rows = (await session.execute(
        select(Track)
        .join(Track.artist)
        .options(joinedload(Track.artist), joinedload(Track.album), joinedload(Track.file))
        # Enough to not load the whole library; accents and guests are compared below.
        .where(or_(
            # SQL's lower() on both sides: SQLite's only knows ASCII, Python's also "Ø".
            func.lower(Artist.name) == func.lower(artist),
            func.lower(Track.artist_credit) == func.lower(artist),
            Track.album.has(title=album),
        ))
    )).unique().scalars().all()
    wanted = _key(title)
    found = [
        t for t in rows
        if t.file is not None
        and _key(t.title) == wanted
        and (include_private or not is_private_path(Path(t.file.path)))
    ]

    def distance(track: Track) -> tuple[bool, bool, int]:
        names = {_key(track.artist.name), _key(track.artist_credit)}
        return (
            _key(track.album.title if track.album else None) != _key(album),
            _key(artist) not in names,
            abs((track.duration_seconds or 0) - (duration_seconds or 0)),
        )

    best = min(found, key=distance, default=None)
    # The same title on an album of the same name, by somebody else entirely.
    if best is not None and distance(best)[0] and distance(best)[1]:
        return None
    return best


async def add_request(
    session: AsyncSession,
    *,
    song_id: str,
    title: str,
    artist: str,
    album: str | None,
    duration_seconds: int | None,
    reason: str,
    note: str | None,
    user: str,
    include_private: bool,
) -> tuple[ReplacementRequest, bool]:
    """Mark a song, or change why it is marked: (request, created)."""
    track = await find_track(
        session, title=title, artist=artist, album=album,
        duration_seconds=duration_seconds, include_private=include_private,
    )
    row = (await session.execute(
        select(ReplacementRequest).where(ReplacementRequest.song_id == song_id)
    )).scalar_one_or_none()
    created = row is None
    if row is None:
        row = ReplacementRequest(
            id=str(uuid.uuid4()), song_id=song_id, requested_by=user,
            created_at=datetime.now(UTC).replace(tzinfo=None),
        )
        session.add(row)
    row.title, row.artist, row.album = title, artist, album
    row.duration_seconds = duration_seconds
    row.reason, row.note = reason, note
    row.track_id = track.id if track else None
    await session.commit()
    return row, created


async def list_requests(session: AsyncSession) -> list[OpenRequest]:
    """Everything marked, newest first, with its track and the job replacing it."""
    requests = (await session.execute(
        select(ReplacementRequest).order_by(
            ReplacementRequest.created_at.desc(), ReplacementRequest.id
        )
    )).scalars().all()
    states = dict((await session.execute(
        select(AcquisitionJobRow.id, AcquisitionJobRow.state).where(
            AcquisitionJobRow.id.in_([r.job_id for r in requests if r.job_id])
        )
    )).tuples().all())
    tracks = {
        t.id: t for t in (await session.execute(
            select(Track)
            .options(joinedload(Track.artist), joinedload(Track.album), joinedload(Track.file))
            .where(Track.id.in_([r.track_id for r in requests if r.track_id]))
        )).unique().scalars().all()
    }
    items = []
    for request in requests:
        track = tracks.get(request.track_id or "")
        if track is None or track.file is None:
            # Retagged or moved since, which gives a track another id.
            track = await find_track(
                session, title=request.title, artist=request.artist, album=request.album,
                duration_seconds=request.duration_seconds,
            )
        state = states.get(request.job_id or "")
        items.append(OpenRequest(request, track, None if state in _ENDED else state))
    return items


async def link_job(
    session: AsyncSession, track_id: str, job_id: str, request_id: str | None = None
) -> None:
    """A replacement for this track was queued. The caller commits."""
    match = ReplacementRequest.track_id == track_id
    if request_id:
        match = or_(match, ReplacementRequest.id == request_id)
    user = (await session.execute(
        select(ReplacementRequest.requested_by).where(match).limit(1)
    )).scalar_one_or_none()
    if user is None:
        return
    await session.execute(update(ReplacementRequest).where(match).values(job_id=job_id))
    # Its review, should it need one, belongs in the same queue as the mark.
    await session.execute(
        update(AcquisitionJobRow)
        .where(AcquisitionJobRow.id == job_id)
        .values(requested_by=user)
    )


async def settle_job(session: AsyncSession, job_id: str) -> None:
    """The replacement is in the library. The caller commits."""
    await session.execute(
        delete(ReplacementRequest).where(ReplacementRequest.job_id == job_id)
    )


def from_player() -> ColumnElement[bool]:
    """SQL: this job was asked for in the player, by itself or as part of an album."""
    albums = select(AlbumAcquisitionJob.id).where(AlbumAcquisitionJob.requested_by.is_not(None))
    return or_(
        AcquisitionJobRow.requested_by.is_not(None),
        and_(
            AcquisitionJobRow.album_job_id.is_not(None),
            AcquisitionJobRow.album_job_id.in_(albums),
        ),
    )
