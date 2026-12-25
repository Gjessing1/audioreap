"""Finding music: artists, their full discographies, track lists and suggestions."""
from __future__ import annotations

import asyncio
import json
import time
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import select

from service.acquisition.album_status import album_requests, status_json
from service.api.routes.discography import for_you_builder, owned_artist_names
from service.api.v1.auth import ApiUser
from service.api.v1.common import Mbid, Session, User, album_cover_url, artist_image_url
from service.config import settings
from service.core.normalize import normalize
from service.db.schema import AcquisitionJobRow
from service.library.ownership import (
    OwnedAlbum,
    find_local_artist,
    match_releases,
    owned_albums,
    owned_track_counts,
    owned_track_keys,
)
from service.library.visibility import artist_is_private
from service.metadata import revalidate
from service.metadata.musicbrainz import (
    MBArtist,
    MBReleaseGroup,
    MBReleaseTracks,
    get_artist_release_groups,
    get_early_release_groups,
    get_related_artists,
    get_release_group_tracks,
    knows_all_release_groups,
    search_artists,
    search_artists_by_tag,
    search_release_groups,
)
from service.metadata.revalidate import StillLookingUpError, bounded_lookup, cached_lookup

router = APIRouter()

EARLY_LOOK_INTERVAL = 0.5  # seconds between looks at what a running lookup has found

SearchText = Annotated[str, Query(min_length=2, max_length=200)]


def hidden_artist(user: ApiUser, name: str | None) -> bool:
    """An artist this user's Navidrome doesn't show them, so neither may we."""
    return not user.sees_private and artist_is_private(name)


async def _owned_names(session: Session, user: ApiUser) -> set[str]:
    return await owned_artist_names(session, include=lambda name: not hidden_artist(user, name))


def _artist_json(artist_id: str, name: str, owned: set[str], **extra: object) -> dict[str, object]:
    return {
        "id": artist_id,
        "name": name,
        "in_library": normalize(name) in owned,
        "image_url": artist_image_url(name),
        **extra,
    }


async def _find_artists(name: str) -> list[MBArtist]:
    return await bounded_lookup(
        ("artists", name), lambda: search_artists(name, 8, settings.cache_dir)
    )


@router.get("/me")
async def me(user: User) -> dict[str, object]:
    """Is the sign-in good, and is audioreap there at all."""
    return {"user": user.name}


@router.get("/search")
async def search(q: SearchText, user: User, session: Session) -> dict[str, object]:
    """Artists and albums from MusicBrainz, whether or not we have them."""
    artists, albums = await asyncio.gather(
        _find_artists(q),
        bounded_lookup(("albums", q), lambda: search_release_groups(
            "", q, 12, settings.cache_dir, albums_only=True
        )),
    )
    owned = await _owned_names(session, user)
    requests = await album_requests(session, [a.release_group_id for a in albums])
    results = []
    for a in albums:
        artist = await find_local_artist(session, a.artist)
        have = await owned_albums(session, artist, include_private=user.sees_private)
        local = next(
            (o for o in have if o.album.mb_release_group_id == a.release_group_id), None
        )
        hidden = hidden_artist(user, a.artist)
        results.append({
            "id": a.release_group_id,
            "title": a.title,
            "artist": a.artist,
            "year": int(a.year) if a.year.isdigit() else None,
            "type": a.release_type,
            "disambiguation": a.disambiguation or None,
            "cover_url": album_cover_url(a.release_group_id),
            "status": status_json(
                None if hidden else requests.get(a.release_group_id),
                len(local.tracks) if local else 0,
            ),
        })
    return {
        "artists": [
            _artist_json(a.artist_id, a.name, owned, disambiguation=a.disambiguation)
            for a in artists
        ],
        "albums": results,
    }


@router.get("/artists/lookup")
async def lookup_artist(
    name: Annotated[str, Query(min_length=1, max_length=200)], user: User, session: Session
) -> dict[str, object]:
    """The MusicBrainz ID for a name — Navidrome's similar artists often have none."""
    local = await find_local_artist(session, name)
    if local is not None and local.musicbrainz_artist_id and not hidden_artist(user, local.name):
        return {"id": local.musicbrainz_artist_id, "name": local.name}
    wanted = normalize(name)
    for artist in await _find_artists(name):
        if normalize(artist.name) == wanted:
            return {"id": artist.artist_id, "name": artist.name}
    raise HTTPException(404, "MusicBrainz has no artist by this name")


async def _releases_so_far(artist_id: str) -> tuple[str, list[MBReleaseGroup]]:
    """Every release, or else the official albums as soon as those are known."""
    give_up = time.monotonic() + revalidate.FIRST_LOOKUP_WAIT
    while True:
        try:
            return await cached_lookup(
                get_artist_release_groups, artist_id, wait=EARLY_LOOK_INTERVAL
            )
        except StillLookingUpError:
            found = get_early_release_groups(artist_id, settings.cache_dir)
            if found is not None:
                return found
            if time.monotonic() >= give_up:
                raise


@router.get("/artists/{artist_id}")
async def artist_page(
    artist_id: Mbid, user: User, session: Session, early: bool = False
) -> dict[str, object]:
    """Every release by an artist, oldest first, each with where it stands.

    ``early`` is for callers that can take the albums first and ask again for the rest.
    """
    if early:
        name, releases = await _releases_so_far(artist_id)
    else:
        name, releases = await cached_lookup(get_artist_release_groups, artist_id)
    if not releases and name == "Unknown Artist":
        raise HTTPException(503, "MusicBrainz can't be reached")

    local = await find_local_artist(session, name, artist_id)
    have = await owned_albums(session, local, include_private=user.sees_private)
    matches = match_releases(releases, have)
    requests = {} if hidden_artist(user, local.name if local else name) else (
        await album_requests(session, [rg.release_group_id for rg in releases])
    )
    return {
        "id": artist_id,
        "name": name,
        "in_library": bool(have),
        "complete": knows_all_release_groups(artist_id, settings.cache_dir),
        "image_url": artist_image_url(name),
        "albums": [
            {
                "id": rg.release_group_id,
                "title": rg.title,
                "year": rg.year,
                "type": rg.release_type,
                "cover_url": album_cover_url(rg.release_group_id),
                "library": _library_json(matches.get(rg.release_group_id)),
                "status": status_json(
                    requests.get(rg.release_group_id),
                    len(matches[rg.release_group_id].tracks)
                    if rg.release_group_id in matches else 0,
                ),
            }
            for rg in releases
        ],
    }


def _library_json(owned: OwnedAlbum | None) -> dict[str, object] | None:
    """How to find the owned album in Navidrome: its tags, as written to the files."""
    if owned is None:
        return None
    return {
        "title": owned.album.title,
        "year": owned.album.year,
        "musicbrainz_release_id": owned.album.musicbrainz_release_id,
    }


@router.get("/artists/{artist_id}/related")
async def related_artists(artist_id: Mbid, user: User, session: Session) -> dict[str, object]:
    """Members, side projects and collaborations — MusicBrainz has no "similar"."""
    related = await cached_lookup(get_related_artists, artist_id)
    owned = await _owned_names(session, user)
    return {
        "artists": [
            _artist_json(r.artist_id, r.name, owned, relation=r.relation) for r in related
        ]
    }


async def load_release(release_group_id: str) -> MBReleaseTracks:
    release = await cached_lookup(get_release_group_tracks, release_group_id)
    if not release.tracks:
        raise HTTPException(503, "MusicBrainz has no track list for this album right now")
    return release


@router.get("/albums/status")
async def album_statuses(
    ids: Annotated[str, Query(max_length=8000)], user: User, session: Session
) -> dict[str, object]:
    """Download progress for the albums on screen, cheap enough to poll.

    Only albums that were ever asked for appear; the rest have nothing to report.
    """
    wanted = {i.strip() for i in ids.split(",") if i.strip()}
    requests = await album_requests(session, wanted)
    names = await album_artists(session, requests)
    owned = await owned_track_counts(session, requests, include_private=user.sees_private)
    return {
        "albums": {
            rg_id: status_json(request, owned.get(rg_id, 0))
            for rg_id, request in requests.items()
            if not hidden_artist(user, names.get(rg_id))
        }
    }


async def album_artists(session: Session, requests: dict) -> dict[str, str]:
    from service.db.schema import AlbumAcquisitionJob

    by_job = {request.job_id: rg_id for rg_id, request in requests.items()}
    rows = (await session.execute(
        select(AlbumAcquisitionJob.id, AlbumAcquisitionJob.album_artist)
        .where(AlbumAcquisitionJob.id.in_(by_job))
    )).all()
    return {by_job[job_id]: artist or "" for job_id, artist in rows}


@router.get("/albums/{album_id}")
async def album_page(album_id: Mbid, user: User, session: Session) -> dict[str, object]:
    """An album's track list, and what we have of it."""
    release = await load_release(album_id)
    ids, titles = await owned_track_keys(
        session, album_id, release, release.artist, include_private=user.sees_private
    )
    hidden = hidden_artist(user, release.artist)
    jobs = {} if hidden else await _track_jobs(session, album_id)
    request = None if hidden else (await album_requests(session, [album_id])).get(album_id)
    tracks = [
        {
            "recording_id": t.recording_id,
            "title": t.title,
            "artist": t.artist,
            "number": t.number,
            "disc": t.disc,
            "duration": t.duration_seconds,
            "in_library": t.recording_id in ids or t.title.lower().strip() in titles,
            "job": jobs.get(t.recording_id or ""),
        }
        for t in release.tracks
    ]
    return {
        "id": album_id,
        "title": release.album_title,
        "artist": {"id": release.artist_id, "name": release.artist},
        "year": release.year,
        "compilation": release.is_compilation,
        "cover_url": album_cover_url(album_id),
        "status": status_json(request, sum(1 for t in tracks if t["in_library"])),
        "tracks": tracks,
    }


async def _track_jobs(session: Session, album_id: str) -> dict[str, dict[str, str]]:
    """Recording ID → its newest unfinished job, from album and single downloads alike."""
    rows = (await session.execute(
        select(AcquisitionJobRow)
        .where(
            AcquisitionJobRow.candidate_json.contains(album_id),
            AcquisitionJobRow.state.notin_(("done", "cancelled")),
        )
        .order_by(AcquisitionJobRow.created_at)
    )).scalars().all()
    jobs = {}
    for row in rows:
        recording_id = json.loads(row.candidate_json or "{}").get("mb_recording_id")
        if recording_id:
            jobs[recording_id] = {"id": row.id, "state": row.state}
    return jobs


@router.get("/discover")
async def discover(user: User, session: Session) -> dict[str, object]:
    """Artists we don't have, connected to the ones we do. Slow the first time."""
    build = await for_you_builder(session, include=lambda name: not hidden_artist(user, name))
    suggestions = await bounded_lookup(("discover", str(user.sees_private)), build)
    return {
        "artists": [
            _artist_json(s.artist_id, s.name, set(), reasons=s.reasons) for s in suggestions
        ]
    }


@router.get("/genres/{genre}")
async def genre_artists(genre: str, user: User, session: Session) -> dict[str, object]:
    tag = genre.strip().lower()
    artists = await bounded_lookup(
        ("genre", tag), lambda: search_artists_by_tag(tag, 20, settings.cache_dir)
    )
    owned = await _owned_names(session, user)
    return {
        "artists": [
            _artist_json(a.artist_id, a.name, owned, disambiguation=a.disambiguation, genres=a.tags)
            for a in artists
        ]
    }
