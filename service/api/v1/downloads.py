"""Asking for music. audioreap does the work and keeps its own review step."""
from __future__ import annotations

import asyncio
import logging
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import update

from service.acquisition.album_status import IN_FLIGHT, album_requests, status_json, utc_now
from service.acquisition.queue import queue_candidate
from service.api.routes.acquire import _search_cloud_candidates
from service.api.routes.discography import queue_release, queue_release_track
from service.api.v1.auth import ApiUser
from service.api.v1.common import Mbid, Session, User
from service.api.v1.discovery import SearchText, hidden_artist, load_release
from service.core.models import TrackCandidate
from service.db.schema import AcquisitionJobRow, AlbumAcquisitionJob
from service.library.ownership import owned_track_keys
from service.metadata.musicbrainz import VARIOUS_ARTISTS_NAME, MBReleaseTracks

logger = logging.getLogger(__name__)
router = APIRouter()

# Two people pressing Get at once must not both find the album unrequested. A lock in
# memory is enough because the API runs as a single process.
_requesting = asyncio.Lock()

_SOURCE_HOSTS = ("youtube.com", "youtu.be", "soundcloud.com", "bandcamp.com")


def _refuse_hidden(user: ApiUser, release: MBReleaseTracks) -> None:
    """The download would land in the private library, where this user can't see it."""
    if hidden_artist(user, release.artist):
        raise HTTPException(409, "This artist can't be downloaded from here")


async def _note_requester(
    session: Session,
    table: type[AcquisitionJobRow] | type[AlbumAcquisitionJob],
    job_id: str,
    user: ApiUser,
) -> None:
    """Lists the download under Jellysonic in the Jobs page. An UPDATE of this one
    column, because the worker may be writing to the row already."""
    await session.execute(update(table).where(table.id == job_id).values(requested_by=user.name))
    await session.commit()


@router.post("/albums/{album_id}/download")
async def download_album(album_id: Mbid, user: User, session: Session) -> dict[str, object]:
    """Queue what we lack of an album. Pressing twice changes nothing."""
    release = await load_release(album_id)
    _refuse_hidden(user, release)
    ids, titles = await owned_track_keys(session, album_id, release, release.artist)
    owned = sum(
        1 for t in release.tracks
        if t.recording_id in ids or t.title.lower().strip() in titles
    )

    async with _requesting:
        request = (await album_requests(session, [album_id])).get(album_id)
        if (request is not None and request.state in IN_FLIGHT) or owned == len(release.tracks):
            return {"created": False, "status": status_json(request, owned)}
        if request is not None and request.state == "failed":
            # A stalled request still reads as active to queue_release, which would
            # hand it back instead of starting over.
            await session.execute(
                update(AlbumAcquisitionJob)
                .where(
                    AlbumAcquisitionJob.id == request.job_id,
                    AlbumAcquisitionJob.state.in_(("queued", "running")),
                )
                .values(state="failed", updated_at=utc_now())
            )
        job_id, created, failed = await queue_release(
            session, album_id, artist=release.artist, album_title=release.album_title
        )
        if created:
            await _note_requester(session, AlbumAcquisitionJob, job_id, user)
    if failed:
        raise HTTPException(503, "The download queue can't be reached")
    logger.info("%s asked for %s — %s", user.name, release.artist, release.album_title)
    request = (await album_requests(session, [album_id])).get(album_id)
    return {"created": created, "status": status_json(request, owned)}


@router.post("/albums/{album_id}/tracks/{recording_id}/download")
async def download_track(
    album_id: Mbid, recording_id: Mbid, user: User, session: Session
) -> dict[str, object]:
    """Queue one track of an album, filed under that album."""
    release = await load_release(album_id)
    _refuse_hidden(user, release)
    track = next((t for t in release.tracks if t.recording_id == recording_id), None)
    if track is None:
        raise HTTPException(404, "That track isn't on this album")
    job_id, _candidate, state, created = await queue_release_track(
        session, album_id,
        title=track.title,
        artist=track.artist or release.artist,
        albumartist=VARIOUS_ARTISTS_NAME if release.is_compilation else release.artist,
        album=release.album_title,
        track_number=str(track.number),
        disc_number=str(track.disc or ""),
        duration_seconds=track.duration_seconds,
        recording_id=recording_id,
    )
    if created:
        await _note_requester(session, AcquisitionJobRow, job_id, user)
    return {"created": created, "job": {"id": job_id, "state": state}}


@router.get("/sources")
async def search_sources(
    q: SearchText, user: User, session: Session, offset: Annotated[int, Query(ge=0, le=50)] = 0
) -> dict[str, object]:
    """Songs on YouTube, for music that isn't on a MusicBrainz album."""
    try:
        found = await _search_cloud_candidates(q, session, offset=offset, page_size=10)
    except Exception as exc:
        logger.warning("Source search failed: %s", exc)
        raise HTTPException(503, "YouTube search is unavailable right now") from exc
    return {
        "sources": [
            {
                "url": item["provider_ref"],
                "title": item["title"],
                "artist": item["artist"],
                "duration": item["duration_seconds"],
                "thumbnail_url": item["thumbnail_url"],
                "in_library": item["owned_title"] is not None
                and not hidden_artist(user, str(item["owned_artist"])),
            }
            for item in found
        ]
    }


class SourceRequest(BaseModel):
    """Only a pointer and a description. A TrackCandidate also names files to replace,
    so it is built here and never accepted from a client."""

    url: str = Field(max_length=500)
    title: str | None = Field(default=None, max_length=300)
    artist: str | None = Field(default=None, max_length=300)
    duration: int | None = Field(default=None, ge=0)
    thumbnail_url: str | None = Field(default=None, max_length=1000)


def _is_source(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    return parsed.scheme == "https" and any(
        host == allowed or host.endswith(f".{allowed}") for allowed in _SOURCE_HOSTS
    )


def _is_image(url: str | None) -> bool:
    """Fetched by the worker as a cover fallback, so not just any address."""
    try:
        parsed = urlsplit(url or "")
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    return parsed.scheme == "https" and host.endswith((".ytimg.com", ".sndcdn.com", ".bcbits.com"))


@router.post("/sources/download")
async def download_source(body: SourceRequest, user: User, session: Session) -> dict[str, object]:
    """Queue one song by its address: a search result, or a pasted link."""
    url = body.url.strip()
    if not _is_source(url):
        raise HTTPException(422, "Only YouTube, SoundCloud and Bandcamp links can be downloaded")
    title, artist = (body.title or "").strip(), (body.artist or "").strip()
    candidate = TrackCandidate(
        provider="ytdlp",
        provider_ref=url,
        title=title or url,
        artist=artist or "Unknown",
        duration_seconds=body.duration,
        thumbnail_url=body.thumbnail_url if _is_image(body.thumbnail_url) else None,
    )
    job_id, created = await queue_candidate(
        session, candidate, query=f"{artist} - {title}" if artist and title else url
    )
    if created:
        await _note_requester(session, AcquisitionJobRow, job_id, user)
    row = await session.get(AcquisitionJobRow, job_id)
    logger.info("%s asked for %s", user.name, url)
    return {"created": created, "job": {"id": job_id, "state": row.state if row else "queued"}}
