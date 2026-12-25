"""What could be wrong with the library, or better: the checks behind Library → Health.

A check counts, and has a list of what it counted. ``attention`` is something you would
want to fix; ``improve`` is something that could be better and never will be for all of
it. Only the first is ever shown as a number outside the Health page.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from service.config import settings
from service.db.schema import Album, Artist, Track, TrackFile


@dataclass(frozen=True)
class Check:
    key: str            # also the address of its list: /library/health/<key>
    group: str          # attention | improve
    title: str
    unit: str           # what is counted, one of them
    impact: str         # why it matters, in one sentence
    advice: str = ""    # said when this is the first thing to do
    tasks: tuple[str, ...] = ()     # maintenance tasks that help
    suppressed: str = ""            # the Tracks filter with what was marked OK

    def count_label(self, count: int) -> str:
        return f"{count} {self.unit}{'' if count == 1 else 's'}"


# In the order they should be dealt with.
CHECKS: tuple[Check, ...] = (
    Check("missing-files", "attention", "Missing files", "track",
          "The library lists these tracks, but the files are gone, so they can't be played.",
          "Get them again, or remove them from the list."),
    Check("splits", "attention", "Split albums", "album",
          "One album stored in several folders shows up as several albums.",
          "Merge the folders. You decide for each album."),
    Check("dupes", "attention", "Duplicate tracks", "track",
          "The same recording is stored more than once.",
          "Choose which copy to keep. The others go to Trash."),
    Check("artist-credits", "attention", "Artists that split an album", "track",
          "The track names another artist than its album, so players list that artist separately.",
          "Set them to the album's artist, or leave the ones that are right."),
    # Not attention: an ordinary 128 kbps download measures a little under it, and often
    # there is nothing better to find.
    Check("low-bitrate", "improve", "Low bitrate", "track",
          "Below the bitrate you set as the minimum, so there may be a better-sounding source.",
          suppressed="low_bitrate_suppressed"),
    Check("no-mbid", "improve", "Not identified", "track",
          "Without a MusicBrainz ID a track can't be matched to its album or recognised as a duplicate."),
    Check("no-cover", "improve", "Albums without a cover", "album",
          "Shown as an empty square in every player.", tasks=("covers",)),
    Check("low-quality", "improve", "Incomplete details", "track",
          "Several details are missing, such as the year, the track number or the album.",
          suppressed="quality_suppressed"),
    Check("no-lyrics", "improve", "Tracks without lyrics", "track",
          "Instrumentals will always be here.", tasks=("lyrics", "lyrics-synced", "lyrics-words")),
)
CHECKS_BY_KEY = {c.key: c for c in CHECKS}


def low_bitrate():
    return (
        TrackFile.bitrate_kbps.is_not(None),
        TrackFile.bitrate_kbps < settings.min_bitrate_kbps,
        or_(Track.bitrate_suppressed.is_(None), Track.bitrate_suppressed == 0),
    )


def low_quality():
    from service.metadata.quality import LOW_QUALITY_THRESHOLD

    return (
        Track.tag_quality_score.is_not(None),
        Track.tag_quality_score < LOW_QUALITY_THRESHOLD,
        or_(Track.quality_suppressed.is_(None), Track.quality_suppressed == 0),
    )


def duplicate_recordings():
    """The recording IDs that more than one file has."""
    return (
        select(Track.musicbrainz_recording_id)
        .join(Track.file)
        .where(Track.musicbrainz_recording_id.is_not(None))
        .group_by(Track.musicbrainz_recording_id)
        .having(func.count(Track.id) > 1)
    )


async def counts(session: AsyncSession) -> dict[str, int]:
    """How much each check found, by its key."""
    async def tracks(*conditions: object) -> int:
        return (await session.execute(
            select(func.count(Track.id)).join(Track.file).where(*conditions)
        )).scalar_one()

    found = {
        "splits": len(await split_albums(session)),
        "dupes": (await session.execute(
            select(func.count()).select_from(duplicate_recordings().subquery())
        )).scalar_one(),
        "artist-credits": len(await artist_credit_mismatches(session)),
        "low-bitrate": await tracks(*low_bitrate()),
        "no-mbid": await tracks(Track.musicbrainz_recording_id.is_(None)),
        "no-cover": len(await albums_without_cover(session)),
        "low-quality": await tracks(*low_quality()),
    }
    paths = [Path(p) for p in (await session.execute(select(TrackFile.path))).scalars()]
    found["missing-files"], found["no-lyrics"] = await asyncio.to_thread(_look_on_disk, paths)
    if not settings.lyrics_enabled:
        del found["no-lyrics"]
    return found


def _look_on_disk(paths: list[Path]) -> tuple[int, int]:
    from service.metadata.lyrics import has_lyrics_sidecar

    missing = [p for p in paths if not p.exists()]
    return len(missing), sum(not has_lyrics_sidecar(p) for p in paths) - sum(
        not has_lyrics_sidecar(p) for p in missing)


async def split_albums(session: AsyncSession) -> list[list[dict]]:
    """Albums split across several rows because the artist or title is written differently.

    Each group has the one with the most tracks first: the others are merged into it.
    """
    from service.core.normalize import normalize

    rows = (await session.execute(
        select(Album.id, Album.title, Album.year, Artist.name, func.count(Track.id))
        .join(Artist, Artist.id == Album.artist_id)
        .join(Track, Track.album_id == Album.id)
        .group_by(Album.id, Album.title, Album.year, Artist.name)
    )).all()
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for album_id, title, year, artist, ntracks in rows:
        groups[(normalize(title), normalize(artist))].append(
            {"id": album_id, "title": title, "year": year, "artist": artist, "ntracks": ntracks})
    return [
        sorted(albums, key=lambda a: a["ntracks"], reverse=True)
        for albums in groups.values() if len(albums) > 1
    ]


async def artist_credit_mismatches(session: AsyncSession) -> list[Track]:
    """Tracks whose per-file ARTIST tag differs from the album artist.

    The scanner keys Artist rows on ALBUMARTIST, so these credits are invisible
    as artists in audioreap — but Subsonic clients read the ARTIST tag directly
    and surface them as separate artists (e.g. "Vitamin String Quartet" on a
    Ramin Djawadi album). Featuring credits ("Main feat. Guest") and
    compilations (Various Artists) are intentional and excluded.
    """
    from service.core.normalize import normalize as _norm
    from service.library.tagger import primary_artist as _primary_artist

    rows = (await session.execute(
        select(Track)
        .options(joinedload(Track.artist), joinedload(Track.album), joinedload(Track.file))
        .join(Track.artist)
        .where(
            Track.artist_credit.is_not(None),
            Track.album_id.is_not(None),
            Track.artist_credit != Artist.name,
        )
        .order_by(Artist.name, Track.title)
    )).unique().scalars().all()

    out: list[Track] = []
    for t in rows:
        credit = (t.artist_credit or "").strip()
        albumartist = (t.artist.name or "").strip() if t.artist else ""
        if not credit or not albumartist:
            continue
        if _norm(albumartist) == "various artists":
            continue  # compilation — per-track credits are the point
        if _norm(credit) == _norm(albumartist):
            continue  # case/punctuation-only difference
        if _norm(_primary_artist(credit)) == _norm(albumartist):
            continue  # "Main feat. Guest" under Main — by design
        out.append(t)
    return out


async def albums_without_cover(session: AsyncSession) -> list[tuple[Album, Path]]:
    """Albums with no picture in any file and no cover.jpg beside them, with their folder."""
    pictured = (
        select(Track.album_id).join(Track.file)
        .where(TrackFile.has_cover_art == 1, Track.album_id.is_not(None))
    )
    rows = (await session.execute(
        select(Album, func.min(TrackFile.path))
        .join(Track, Track.album_id == Album.id).join(TrackFile, TrackFile.track_id == Track.id)
        .options(joinedload(Album.artist))
        .where(Album.id.not_in(pictured))
        .group_by(Album.id).order_by(Album.title)
    )).all()

    def bare() -> list[tuple[Album, Path]]:
        folders = [(album, Path(path).parent) for album, path in rows]
        return [(album, folder) for album, folder in folders
                if folder.is_dir() and not (folder / "cover.jpg").exists()]

    return await asyncio.to_thread(bare)


async def tracks_missing_on_disk(session: AsyncSession) -> list[Track]:
    rows = (await session.execute(
        select(Track)
        .options(joinedload(Track.artist), joinedload(Track.album), joinedload(Track.file))
        .join(Track.file).order_by(Track.title)
    )).unique().scalars().all()
    return await asyncio.to_thread(lambda: [t for t in rows if not Path(t.file.path).exists()])


async def tracks_without_lyrics(session: AsyncSession) -> list[Track]:
    from service.metadata.lyrics import has_lyrics_sidecar

    rows = (await session.execute(
        select(Track)
        .options(joinedload(Track.artist), joinedload(Track.album), joinedload(Track.file))
        .join(Track.artist).join(Track.file).order_by(Artist.name, Track.title)
    )).unique().scalars().all()

    def without() -> list[Track]:
        paths = [(t, Path(t.file.path)) for t in rows]
        return [t for t, p in paths if p.exists() and not has_lyrics_sidecar(p)]

    return await asyncio.to_thread(without)
