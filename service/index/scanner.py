"""Recursive library scanner — index-only authority.

AUTHORITY RULES (scanner never violates these):
  1. Index only: reads files and upserts DB rows. Never writes to files.
  2. No intent: does not rewrite MB IDs, reassign album groupings, or change
     canonical identity established by the pipeline + user approval.
  3. No staging: walks /music only; /music-staging is never touched.
  4. No resurrection: skips .trash and hidden dirs; respects DeletedTrack tombstones.
  5. Tags are truth for library files: album/year/track_number/genre reflect what
     is in the file (written by the pipeline at approval time). The scanner
     propagates tag changes but does NOT set musicbrainz_recording_id — that
     identity is set once by the pipeline and preserved in the Track row.

Full scan processes every file. Incremental skips files whose mtime is
unchanged since the last index run.
"""
import hashlib
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from service.core.identity import make_id
from service.core.normalize import normalize
from service.db.schema import Album, Artist, DeletedTrack, Track, TrackFile
from service.library.tagger import SUPPORTED_EXTENSIONS, TaggedFile, read_tags
from service.metadata.quality import compute_quality_score

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SourceProvenance:
    """Where a file came from, for the ``track_files`` provenance columns.

    Only the acquisition pipeline can know this — it holds the FetchResult that
    produced the file. The scanner's own walk finds files cold and passes None,
    which correctly leaves the columns NULL rather than inventing a source.
    """

    provider: str | None = None
    provider_ref: str | None = None
    source_url: str | None = None

    def __bool__(self) -> bool:
        return bool(self.provider or self.provider_ref or self.source_url)


@dataclass
class ScanResult:
    added: int = 0
    updated: int = 0
    removed: int = 0
    skipped: int = 0
    errors: int = 0

    @property
    def summary(self) -> str:
        """What changed, in words: "3 added, 1 removed"."""
        found = [f"{count} {what}" for count, what in (
            (self.added, "added"), (self.updated, "updated"), (self.removed, "removed")) if count]
        return ", ".join(found) or "no changes"


def _artist_id(name: str) -> str:
    digest = hashlib.sha1(normalize(name).encode()).hexdigest()
    return f"artist:{digest}"


def _album_id(artist_name: str, album_title: str, year: int | None) -> str:
    key = f"{normalize(artist_name)}|{normalize(album_title)}|{year or ''}"
    digest = hashlib.sha1(key.encode()).hexdigest()
    return f"album:{digest}"


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def upsert_artist(
    session: AsyncSession,
    name: str,
    sort_name: str | None = None,
    mb_artist_id: str | None = None,
) -> str:
    """Get-or-create the Artist row for `name`; returns its stable hash ID.

    Public index-layer API — also used by the tag-editing routes, so DB rows
    created from user edits share the scanner's race handling and backfill rules.
    """
    aid = _artist_id(name)
    row = await session.get(Artist, aid)
    if row is None:
        # Savepoint so losing a concurrent-creation race (two approvals of a
        # brand-new artist in separate sessions) doesn't poison the caller's
        # transaction — SQLite serializes writers, so by the time the INSERT
        # fails the winner's row is committed and readable below.
        try:
            async with session.begin_nested():
                session.add(Artist(
                    id=aid,
                    name=name,
                    sort_name=sort_name,
                    musicbrainz_artist_id=mb_artist_id,
                    created_at=_now(),
                    updated_at=_now(),
                ))
                await session.flush()
            return aid
        except IntegrityError:
            row = await session.get(Artist, aid)
            if row is None:
                raise
    if row is not None:
        updated = False
        if sort_name and not row.sort_name:
            row.sort_name = sort_name
            updated = True
        if mb_artist_id and not row.musicbrainz_artist_id:
            row.musicbrainz_artist_id = mb_artist_id
            updated = True
        if updated:
            row.updated_at = _now()
    return aid


async def upsert_album(
    session: AsyncSession,
    artist_id: str,
    title: str,
    year: int | None,
    artist_name: str,
    mb_release_group_id: str | None = None,
    mb_release_id: str | None = None,
) -> str:
    """Get-or-create the Album row; returns its stable hash ID. Public — see upsert_artist."""
    alid = _album_id(artist_name, title, year)
    row = await session.get(Album, alid)
    if row is None:
        # Savepoint: two tracks of a brand-new album approved concurrently both
        # see no Album row and both try to create it. Without this, the loser's
        # UNIQUE violation aborted its whole indexing transaction — the file was
        # on disk but never appeared in the library. See upsert_artist.
        try:
            async with session.begin_nested():
                session.add(Album(
                    id=alid,
                    title=title,
                    year=year,
                    artist_id=artist_id,
                    mb_release_group_id=mb_release_group_id,
                    musicbrainz_release_id=mb_release_id,
                    created_at=_now(),
                    updated_at=_now(),
                ))
                await session.flush()
            return alid
        except IntegrityError:
            row = await session.get(Album, alid)
            if row is None:
                raise
    if row is not None:
        # Backfill MB IDs from the file's tags when the DB column is still NULL —
        # same authority rule as Track.musicbrainz_recording_id: file tags are the
        # source of truth, the scanner only fills gaps and never overwrites. This
        # heals albums whose MB linkage was written to files but never reached the
        # Album row (e.g. discography batches placed before the track-ID fix).
        if mb_release_group_id and not row.mb_release_group_id:
            row.mb_release_group_id = mb_release_group_id
            row.updated_at = _now()
        if mb_release_id and not row.musicbrainz_release_id:
            row.musicbrainz_release_id = mb_release_id
            row.updated_at = _now()
    return alid


async def _drop_stale_files(session: AsyncSession, track_id: str, keep_path: str) -> None:
    """Delete this track's other TrackFile rows whose file is gone from disk.

    ``Track.file`` is uselist=False, so a second row for the same track makes the
    relationship ambiguous and the UI reads whichever one SQLAlchemy happens to
    pick. That happens whenever a re-acquired file lands at a different path than
    the one it replaces (.mp3 -> .ogg). Only rows we can *verify* are gone are
    removed — a present file is never touched here; the full scan owns that sweep.
    """
    rows = (await session.execute(
        select(TrackFile).where(
            TrackFile.track_id == track_id, TrackFile.path != keep_path
        )
    )).scalars().all()
    for row in rows:
        if not Path(row.path).exists():
            await session.delete(row)
            logger.info("Dropped stale file row for %s: %s", track_id, row.path)


async def _upsert_track_file(
    session: AsyncSession,
    tagged: TaggedFile,
    track_id: str,
    file_mtime: float,
    provenance: SourceProvenance | None = None,
) -> bool:
    """Return True if this was a new/updated record."""
    path_str = str(tagged.path)
    result = await session.execute(select(TrackFile).where(TrackFile.path == path_str))
    row = result.scalar_one_or_none()

    if row is not None:
        # Provenance is applied before the mtime short-circuit: a re-approval that
        # rewrote nothing on disk still knows something the row does not.
        if provenance:
            row.provider = provenance.provider
            row.provider_ref = provenance.provider_ref
            row.source_url = provenance.source_url
        if row.file_mtime == file_mtime:
            return bool(provenance)  # otherwise unchanged
        row.codec = tagged.codec
        row.container = tagged.container
        row.bitrate_kbps = tagged.bitrate_kbps
        row.sample_rate_hz = tagged.sample_rate_hz
        row.has_cover_art = tagged.has_cover_art
        row.file_mtime = file_mtime
        return True

    new_file = TrackFile(
        track_id=track_id,
        path=path_str,
        codec=tagged.codec,
        container=tagged.container,
        bitrate_kbps=tagged.bitrate_kbps,
        sample_rate_hz=tagged.sample_rate_hz,
        provider=provenance.provider if provenance else None,
        provider_ref=provenance.provider_ref if provenance else None,
        source_url=provenance.source_url if provenance else None,
        has_cover_art=tagged.has_cover_art,
        file_mtime=file_mtime,
        created_at=_now(),
    )
    session.add(new_file)
    await _drop_stale_files(session, track_id, path_str)
    return True


async def index_file(
    session: AsyncSession,
    path: Path,
    provenance: SourceProvenance | None = None,
) -> str:
    """Index a single newly-placed file and return its track ID.

    Convenience wrapper for the pipeline. The returned ID is the *actual* row
    identity computed from the placed file's tags — callers must use it to look
    the track up rather than recomputing make_id() with candidate-side values,
    which can diverge (e.g. a duration that crosses the bucket boundary) and
    leave the row unreachable. Returns "" if the file could not be indexed.

    ``provenance`` records which provider/ref/URL fetched this file. Pass it from
    the acquisition pipeline, which is the only caller that knows; omit it for a
    file discovered on disk, where NULL is the honest answer.
    """
    _status, track_id = await _process_file(
        session, path, incremental=False, provenance=provenance
    )
    return track_id


async def _process_file(
    session: AsyncSession,
    path: Path,
    incremental: bool,
    provenance: SourceProvenance | None = None,
) -> tuple[str, str]:
    """Process a single audio file.

    Returns (status, track_id) where status is 'added'|'updated'|'skipped'|'error'.
    track_id is "" when the file was not indexed (error, or skipped before the ID
    was computed).
    """
    try:
        stat = path.stat()
    except OSError:
        return ("error", "")

    file_mtime = stat.st_mtime

    if incremental:
        result = await session.execute(
            select(TrackFile).where(TrackFile.path == str(path))
        )
        existing = result.scalar_one_or_none()
        if existing is not None and existing.file_mtime == file_mtime:
            return ("skipped", existing.track_id or "")

    tagged = read_tags(path)
    if tagged is None:
        return ("error", "")

    # A sidecar cover.jpg in the same directory counts as cover art for the
    # "no cover" filter (Navidrome uses it for the whole album).
    if not tagged.has_cover_art and (path.parent / "cover.jpg").exists():
        tagged.has_cover_art = True

    # Skip files whose MB recording ID matches a tombstone with prevent_reimport=True.
    # A plain (prevent_reimport=False) tombstone only blocks explicit re-acquisition;
    # if the file reappears in /music (e.g. restored from backup, or a previous
    # approval placed it but DB indexing failed), the scanner should pick it up.
    if tagged.mb_recording_id:
        tombstone = (await session.execute(
            select(DeletedTrack).where(DeletedTrack.mb_recording_id == tagged.mb_recording_id)
        )).scalars().first()
        if tombstone is not None and tombstone.prevent_reimport:
            logger.debug("Skipping prevent_reimport recording %s (%s)", tagged.mb_recording_id, path)
            return ("skipped", "")

    artist_name = tagged.albumartist or tagged.artist or "Unknown Artist"
    title = tagged.title or path.stem
    album_title = tagged.album

    artist_id = await upsert_artist(session, artist_name, sort_name=tagged.artist_sort, mb_artist_id=tagged.mb_artist_id)

    album_id: str | None = None
    if album_title:
        album_id = await upsert_album(
            session, artist_id, album_title, tagged.year, artist_name,
            mb_release_id=tagged.mb_release_id,
        )

    track_id = make_id(
        artist=tagged.artist or artist_name,
        title=title,
        duration_seconds=tagged.duration_seconds,
    )

    quality_score = compute_quality_score(
        title=title,
        artist=tagged.artist or artist_name,
        album=album_title,
        year=tagged.year,
        track_number=tagged.track_number,
        musicbrainz_recording_id=None,
        has_cover_art=tagged.has_cover_art,
    )

    track_row = await session.get(Track, track_id)
    track_is_new = track_row is None
    if track_row is None:
        # Recording ID: read from file tag if present. Authority rule #5 still holds —
        # the pipeline's value is never overwritten (see the else branch below).
        track_row = Track(
            id=track_id,
            title=title,
            artist_id=artist_id,
            album_id=album_id,
            artist_credit=tagged.artist,
            duration_seconds=tagged.duration_seconds,
            track_number=tagged.track_number,
            disc_number=tagged.disc_number,
            genre=tagged.genre or None,
            musicbrainz_recording_id=tagged.mb_recording_id or None,
            tag_quality_score=quality_score,
            created_at=_now(),
            updated_at=_now(),
        )
        session.add(track_row)
    else:
        # Update indexable tag fields only. Never overwrite musicbrainz_recording_id
        # set by the pipeline — but populate it from the file tag if it's still NULL
        # (covers pre-existing files imported before the pipeline ran).
        track_row.album_id = album_id
        track_row.artist_credit = tagged.artist
        track_row.track_number = tagged.track_number
        track_row.disc_number = tagged.disc_number
        if tagged.genre:
            track_row.genre = tagged.genre
        if tagged.mb_recording_id and not track_row.musicbrainz_recording_id:
            track_row.musicbrainz_recording_id = tagged.mb_recording_id
        # Preserve MB ID in quality score computation if already enriched
        quality_score = compute_quality_score(
            title=title,
            artist=tagged.artist or artist_name,
            album=album_title,
            year=tagged.year,
            track_number=tagged.track_number,
            musicbrainz_recording_id=track_row.musicbrainz_recording_id,
            has_cover_art=tagged.has_cover_art,
        )
        track_row.tag_quality_score = quality_score
        track_row.updated_at = _now()

    is_new_or_updated = await _upsert_track_file(
        session, tagged, track_id, file_mtime, provenance
    )
    if not is_new_or_updated:
        return ("skipped", track_id)
    return ("added" if track_is_new else "updated", track_id)


async def _collect_known_paths(session: AsyncSession) -> set[str]:
    result = await session.execute(select(TrackFile.path))
    return {row for (row,) in result}


async def scan(
    session: AsyncSession,
    music_dir: Path,
    *,
    incremental: bool = False,
    batch_size: int = 100,
) -> ScanResult:
    """Walk music_dir and upsert all audio files into the DB.

    incremental=True skips files whose path+mtime matches an existing record.
    Files deleted from disk are marked missing (TrackFile removed) on full scan.
    """
    result = ScanResult()

    known_paths = await _collect_known_paths(session) if not incremental else set()
    seen_paths: set[str] = set()

    batch: list[Path] = []

    async def flush() -> None:
        for p in batch:
            status, _ = await _process_file(session, p, incremental)
            if status == "added":
                result.added += 1
            elif status == "updated":
                result.updated += 1
            elif status == "skipped":
                result.skipped += 1
            else:
                result.errors += 1
                logger.warning("Could not read tags: %s", p)
        await session.flush()
        batch.clear()

    for dirpath, dirnames, filenames in os.walk(music_dir):
        dirnames[:] = [d for d in dirnames if not d.startswith('.')]
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            seen_paths.add(str(path))
            batch.append(path)
            if len(batch) >= batch_size:
                await flush()

    if batch:
        await flush()

    if not incremental:
        removed_paths = known_paths - seen_paths
        for path_str in removed_paths:
            await session.execute(delete(TrackFile).where(TrackFile.path == path_str))
            result.removed += 1
            logger.info("Removed missing file from index: %s", path_str)
        await session.flush()
        # Cascade: remove Track rows that no longer have any TrackFile. Runs on
        # every full scan — not only when a file was removed this pass — so stray
        # fileless Track rows (e.g. ghosts left behind by a source replacement)
        # are swept even when nothing changed on disk.
        orphan_track_ids = (
            await session.execute(
                select(Track.id).where(~Track.id.in_(select(TrackFile.track_id)))
            )
        ).scalars().all()
        if orphan_track_ids:
            await session.execute(delete(Track).where(Track.id.in_(orphan_track_ids)))
            logger.info("Removed %d orphaned (fileless) Track rows", len(orphan_track_ids))
            await session.flush()
            # Cascade: remove Album rows with no remaining tracks
            await session.execute(
                delete(Album).where(~Album.id.in_(select(Track.album_id).where(Track.album_id.is_not(None))))
            )
            # Cascade: remove Artist rows with no remaining tracks
            await session.execute(
                delete(Artist).where(~Artist.id.in_(select(Track.artist_id)))
            )
            await session.flush()

    logger.info(
        "Scan complete: added=%d updated=%d skipped=%d removed=%d errors=%d",
        result.added,
        result.updated,
        result.skipped,
        result.removed,
        result.errors,
    )
    return result
