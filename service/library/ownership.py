"""Which MusicBrainz releases and tracks the local library already holds.

Shared by the discography web page and the JSON API, so "in library" means the same
thing in both. ``include_private=False`` answers for someone whose Navidrome account
cannot see the private library (``library/visibility.py``): for them those files do
not exist.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from service.core.normalize import normalize
from service.db.schema import Album, Artist, Track
from service.library.visibility import is_private_path
from service.metadata.musicbrainz import MBReleaseGroup, MBReleaseGroupMatch, MBReleaseTracks
from service.search.matcher import title_similarity

_ARTIST_MATCH = 0.85
_ALBUM_MATCH = 0.80


def _visible(track: Track, include_private: bool) -> bool:
    return include_private or track.file is None or not is_private_path(Path(track.file.path))


@dataclass(frozen=True)
class OwnedAlbum:
    album: Album
    tracks: list[Track]

    @property
    def cover_track_id(self) -> str | None:
        return next((t.id for t in self.tracks if t.file), None)


async def find_local_artist(
    session: AsyncSession, name: str, mbid: str | None = None
) -> Artist | None:
    """The library's row for a MusicBrainz artist: by MBID, else the closest name."""
    if mbid:
        row = (await session.execute(
            select(Artist).where(Artist.musicbrainz_artist_id == mbid).limit(1)
        )).scalars().first()
        if row is not None:
            return row
    words = name.split()
    if not words:
        return None
    rows = (await session.execute(
        select(Artist).where(Artist.name.ilike(f"%{words[0]}%"))
    )).scalars().all()
    best = max(rows, key=lambda a: title_similarity(a.name, name), default=None)
    if best is None or title_similarity(best.name, name) < _ARTIST_MATCH:
        return None
    return best


async def owned_albums(
    session: AsyncSession, artist: Artist | None, *, include_private: bool = True
) -> list[OwnedAlbum]:
    if artist is None:
        return []
    rows = (await session.execute(
        select(Album)
        .options(joinedload(Album.tracks).joinedload(Track.file))
        .where(Album.artist_id == artist.id)
    )).unique().scalars().all()
    owned = []
    for album in rows:
        tracks = [t for t in album.tracks if _visible(t, include_private)]
        if tracks:
            owned.append(OwnedAlbum(album, tracks))
    return owned


async def owned_track_counts(
    session: AsyncSession, release_group_ids: Iterable[str], *, include_private: bool = True
) -> dict[str, int]:
    """Tracks held per release group, for albums linked to one. Downloads always are."""
    albums = (await session.execute(
        select(Album)
        .options(joinedload(Album.tracks).joinedload(Track.file))
        .where(Album.mb_release_group_id.in_(list(release_group_ids)))
    )).unique().scalars().all()
    counts: dict[str, int] = {}
    for album in albums:
        held = sum(1 for t in album.tracks if _visible(t, include_private))
        counts[album.mb_release_group_id or ""] = counts.get(album.mb_release_group_id or "", 0) + held
    return counts


async def owned_matches(
    session: AsyncSession, found: Iterable[MBReleaseGroupMatch]
) -> dict[str, int]:
    """Release-group ID → how many of its tracks we have, for albums by any artist.

    By release-group ID, and by title and artist for local albums linked to none.
    """
    found = list(found)
    counts = await owned_track_counts(session, [m.release_group_id for m in found])
    unlinked = (await session.execute(
        select(Album.title, Artist.name, func.count(Track.id))
        .join(Album.artist).join(Album.tracks).join(Track.file)
        .where(Album.mb_release_group_id.is_(None))
        .group_by(Album.id)
    )).all()
    by_name = {(normalize(title), normalize(artist)): n for title, artist, n in unlinked}
    for match in found:
        held = by_name.get((normalize(match.title), normalize(match.artist)))
        if held:
            counts.setdefault(match.release_group_id, held)
    return {rg_id: n for rg_id, n in counts.items() if n}


def match_releases(
    releases: Sequence[MBReleaseGroup], owned: Iterable[OwnedAlbum]
) -> dict[str, OwnedAlbum]:
    """Release-group ID → the local album that holds it.

    The release-group ID decides when the local album has one. Titles are the fallback
    for albums that don't — and never for one linked to another release in this same
    list, or an artist with three self-titled albums would own all of them.
    """
    listed = {rg.release_group_id for rg in releases}
    by_id: dict[str, OwnedAlbum] = {}
    by_title: list[tuple[str, OwnedAlbum]] = []
    for item in owned:
        rg_id = item.album.mb_release_group_id
        if rg_id and rg_id in listed:
            by_id[rg_id] = item
        else:
            by_title.append((normalize(item.album.title), item))

    matched: dict[str, OwnedAlbum] = {}
    for rg in releases:
        if rg.release_group_id in by_id:
            matched[rg.release_group_id] = by_id[rg.release_group_id]
            continue
        title = normalize(rg.title)
        score, best = max(
            ((title_similarity(title, local), item) for local, item in by_title),
            key=lambda pair: pair[0],
            default=(0.0, None),
        )
        if best is not None and score >= _ALBUM_MATCH:
            matched[rg.release_group_id] = best
    return matched


async def owned_track_keys(
    session: AsyncSession,
    release_group_id: str,
    release: MBReleaseTracks,
    artist: str,
    *,
    include_private: bool = True,
) -> tuple[set[str], set[str]]:
    """(recording IDs, lower-cased titles) of this release's tracks we already have.

    Titles cover other pressings, whose recordings carry different IDs. They come only
    from this album: by release group, else by the closest artist + album name.
    """
    recording_ids = [t.recording_id for t in release.tracks if t.recording_id]
    rows = (await session.execute(
        select(Track).options(joinedload(Track.file))
        .where(Track.musicbrainz_recording_id.in_(recording_ids))
    )).unique().scalars().all() if recording_ids else []
    owned_ids = {
        t.musicbrainz_recording_id for t in rows
        if t.musicbrainz_recording_id and _visible(t, include_private)
    }

    album_tracks = (await session.execute(
        select(Track).options(joinedload(Track.file)).join(Track.album)
        .where(Album.mb_release_group_id == release_group_id)
    )).unique().scalars().all()
    if not album_tracks and release.album_title and artist.strip():
        candidates = (await session.execute(
            select(Artist).where(Artist.name.ilike(f"%{artist.split()[0]}%"))
        )).scalars().all()
        best: OwnedAlbum | None = None
        best_score = 0.0
        for row in candidates:
            if title_similarity(row.name, artist) < 0.80:
                continue
            for item in await owned_albums(session, row):
                score = title_similarity(
                    normalize(item.album.title), normalize(release.album_title)
                )
                if score > best_score:
                    best_score, best = score, item
        if best is not None and best_score >= 0.75:
            album_tracks = best.tracks
    owned_titles = {
        t.title.lower().strip() for t in album_tracks if _visible(t, include_private)
    }
    return owned_ids, owned_titles
