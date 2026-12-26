"""arq job definitions for the acquisition pipeline."""
from __future__ import annotations

import asyncio
import logging
import math
import random
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from service.acquisition.pipeline import run_acquisition
from service.acquisition.ratelimit import YtdlpRateGate
from service.acquisition.states import refusal_kind
from service.core.models import TrackCandidate
from service.db.schema import AcquisitionJobRow
from service.library.maintenance import Run
from service.providers.base import Provider

logger = logging.getLogger(__name__)

ACTIVE_ACQUISITION_STATES = (
    "queued",
    "waiting",
    "downloading",
    "processing",
    "enriching",
    "tagging",
    "importing",
    "placing",
    "staged",
    "needs_review",
)

# Module-level set tracking fire-and-forget progress tasks so they can be
# cancelled cleanly on worker shutdown instead of being abandoned mid-flight.
_bg_tasks: set[asyncio.Task] = set()  # type: ignore[type-arg]


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def create_job(
    session: AsyncSession,
    *,
    provider_name: str,
    provider_ref: str,
    candidate: TrackCandidate,
    query: str | None = None,
    playlist_import_id: str | None = None,
) -> str:
    """Insert a queued job row and return its ID."""
    job_id = str(uuid.uuid4())
    row = AcquisitionJobRow(
        id=job_id,
        provider=provider_name,
        provider_ref=provider_ref,
        state="queued",
        query=query or f"{candidate.artist} - {candidate.title}",
        candidate_json=candidate.model_dump_json(),
        playlist_import_id=playlist_import_id,
        created_at=_now(),
        updated_at=_now(),
    )
    session.add(row)
    await session.flush()
    return job_id


async def create_or_get_active_job(
    session: AsyncSession,
    *,
    provider_name: str,
    provider_ref: str,
    candidate: TrackCandidate,
    query: str | None = None,
    playlist_import_id: str | None = None,
) -> tuple[str, bool]:
    """Return an active job for a provider reference, or create one.

    UI Get actions use this to acknowledge repeated clicks deterministically.
    Completed, failed, and cancelled work is deliberately excluded so a later
    intentional re-acquisition can still create fresh work.
    """
    existing_id = (await session.execute(
        select(AcquisitionJobRow.id)
        .where(
            AcquisitionJobRow.provider == provider_name,
            AcquisitionJobRow.provider_ref == provider_ref,
            AcquisitionJobRow.state.in_(ACTIVE_ACQUISITION_STATES),
        )
        .order_by(AcquisitionJobRow.created_at.desc())
        .limit(1)
    )).scalar_one_or_none()
    if existing_id is not None:
        return existing_id, False

    job_id = await create_job(
        session,
        provider_name=provider_name,
        provider_ref=provider_ref,
        candidate=candidate,
        query=query,
        playlist_import_id=playlist_import_id,
    )
    return job_id, True


async def mark_enqueue_failed(
    session: AsyncSession,
    job_id: str,
    error: Exception,
) -> None:
    """Make a committed-but-not-enqueued job retryable from the UI."""
    row = await session.get(AcquisitionJobRow, job_id)
    if row is None:
        return
    row.state = "failed"
    row.failure_class = "queue_unavailable"
    row.error = f"Queue unavailable: {error}"
    row.updated_at = _now()
    await session.commit()


async def acquire_album(
    ctx: dict[str, object],
    *,
    album_job_id: str,
    provider_name: str,
    album_ref: str,
    candidate_json: str,
    music_dir: str,
    tmp_acquire_dir: str,
    policy: str = "partial_ok",
) -> None:
    """arq job: orchestrate full album acquisition."""
    from service.acquisition.album_pipeline import run_album_acquisition
    from service.core.models import AlbumCandidate

    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]  # type: ignore[assignment]
    provider_registry: dict[str, Provider] = ctx["providers"]  # type: ignore[assignment]

    provider = provider_registry.get(provider_name)
    if provider is None:
        logger.error("Unknown provider %r for album job %s", provider_name, album_job_id)
        return

    album_candidate = AlbumCandidate.model_validate_json(candidate_json)

    # run_album_acquisition manages its own short per-step transactions.
    await run_album_acquisition(
        album_job_id=album_job_id,
        provider=provider,
        album_candidate=album_candidate,
        music_dir=Path(music_dir),
        tmp_acquire_dir=Path(tmp_acquire_dir),
        session_factory=session_factory,
        policy=policy,
    )


async def enrich_track(
    ctx: dict[str, object],
    *,
    track_id: str,
) -> None:
    """arq job: find MusicBrainz match for a track without a Recording ID.

    Instead of auto-applying, creates a needs_review job so the user can
    inspect and approve (or reject) the suggested metadata.
    """
    import asyncio
    import json
    from pathlib import Path as _Path

    from sqlalchemy import select as _select
    from sqlalchemy.orm import joinedload as _joinedload

    from service.config import settings as _settings
    from service.db.schema import AcquisitionJobRow as _JobRow
    from service.db.schema import Track as _Track
    from service.library.cohesion import albumartist_for_existing_file as _albumartist_for_file
    from service.library.tagger import title_with_guests as _title_with_guests
    from service.metadata.musicbrainz import lookup_recording as _lookup
    from service.metadata.quality import compute_quality_score as _quality

    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]  # type: ignore[assignment]

    async with session_factory() as session, session.begin():
        stmt = (
            _select(_Track)
            .options(
                _joinedload(_Track.artist),
                _joinedload(_Track.album),
                _joinedload(_Track.file),
            )
            .where(_Track.id == track_id)
        )
        track = (await session.execute(stmt)).unique().scalar_one_or_none()
        if track is None or track.musicbrainz_recording_id:
            return
        if not track.file:
            return

        file_path = _Path(track.file.path)
        if not file_path.exists():
            return

        # Check if a pending enrichment suggestion already exists for this track
        existing_enrich = (await session.execute(
            _select(_JobRow).where(
                _JobRow.provider == "enrich",
                _JobRow.provider_ref == track_id,
                _JobRow.state == "needs_review",
            )
        )).scalar_one_or_none()
        if existing_enrich:
            logger.debug("Enrichment suggestion already pending for track %s", track_id)
            return

        lookup_title = track.title
        lookup_artist = track.artist.name
        match = await asyncio.to_thread(
            _lookup, lookup_title, lookup_artist, track.duration_seconds, _settings.cache_dir,
        )
        if match is None and " - " in lookup_title:
            parts = lookup_title.split(" - ", 1)
            split_artist, split_title = parts[0].strip(), parts[1].strip()
            match = await asyncio.to_thread(
                _lookup, split_title, split_artist, track.duration_seconds, _settings.cache_dir,
            )

        if match is None:
            logger.debug("No MB match for track %s", track_id)
            return

        clean_title = match.title or lookup_title
        clean_artist = match.artist or lookup_artist
        # Same rule as the acquisition pipeline: ARTIST keeps the main artist
        # alone, the guest moves into the title, the verbatim credit is kept.
        clean_title = _title_with_guests(clean_title, match.artist_guests)
        # ALBUMARTIST comes from the album this file already sits in, never from
        # the recording's performer: enrichment rewrites tags in place without
        # moving the file, so the performer would split a compilation into one
        # album per track (and rename a single-artist album out from under its
        # unenriched siblings).
        album_artist = await _albumartist_for_file(
            session, file_path, performer=clean_artist, performer_mb_id=match.artist_id,
        )
        hca = bool(track.file.has_cover_art)
        quality = _quality(
            title=clean_title,
            artist=clean_artist,
            album=match.album or (track.album.title if track.album else None),
            year=match.year,
            track_number=match.track_number,
            musicbrainz_recording_id=match.recording_id,
            has_cover_art=hca,
        )

        resolved_metadata = {
            "title": clean_title,
            "artist": clean_artist,
            "albumartist": album_artist.name,
            "original_artist": match.artist_credit,
            "album": match.album,
            "year": match.year,
            "original_year": match.original_year,
            "track_number": match.track_number,
            "disc_number": track.disc_number,
            "duration_seconds": track.duration_seconds,
            "ext": file_path.suffix.lstrip("."),
            "mb_recording_id": match.recording_id,
            "mb_release_id": match.release_id,
            "mb_artist_id": match.artist_id,
            "mb_albumartist_id": album_artist.mb_artist_id,
            "is_compilation": album_artist.is_compilation,
            # The album artist is anchored to an existing grouping — a review-form
            # artist edit or a manual MB pick must not re-derive it.
            "albumartist_locked": album_artist.locked,
            "mb_artist_sort": match.artist_sort,
            "mb_match_source": "text_search",
            "is_enrichment": True,
            "current_title": track.title,
            "current_artist": track.artist.name,
            "current_album": track.album.title if track.album else None,
            "current_year": track.album.year if track.album else None,
            "current_track_number": track.track_number,
            "current_mb_recording_id": track.musicbrainz_recording_id,
            "current_genre": track.genre,
            "quality_score": quality,
        }

        job_id = str(uuid.uuid4())
        job_row = _JobRow(
            id=job_id,
            provider="enrich",
            provider_ref=track_id,
            state="needs_review",
            query=f"{track.artist.name} – {track.title}",
            staging_path=str(file_path),
            resolved_metadata_json=json.dumps(resolved_metadata),
            created_at=_now(),
            updated_at=_now(),
        )
        session.add(job_row)

    logger.info(
        "Created enrichment suggestion %s for track %s → MB %s",
        job_id, track_id, match.recording_id,
    )


async def acquire_album_from_mb(
    ctx: dict[str, object],
    *,
    album_job_id: str,
    release_group_id: str,
    artist_name: str,
    music_dir: str,
    tmp_acquire_dir: str,
    sources: dict[str, str] | None = None,
) -> None:
    """arq job: acquire all tracks of an MB release group as a coordinated album.

    ``sources`` is what an earlier attempt found before YouTube refused, by "disc-number".

    Unlike independent acquire_track jobs, this job:
    - Fetches the definitive track list from MB (title, position, recording ID)
    - Creates child jobs with album metadata locked into the candidate, preventing
      the pipeline from re-routing tracks to a different album folder based on
      which MB release shows up first in text search results.
    - Skips tracks already owned by MB recording ID.
    """
    import asyncio as _asyncio
    from datetime import timedelta as _timedelta

    from arq import create_pool
    from arq.connections import RedisSettings
    from sqlalchemy import select as _select

    from service.config import settings as _settings
    from service.db.schema import (
        AcquisitionJobRow as _JobRow,
    )
    from service.db.schema import (
        AlbumAcquisitionJob as _AlbumJob,
    )
    from service.db.schema import (
        ImportSession as _ImportSession,
    )
    from service.db.schema import (
        Track as _Track,
    )
    from service.metadata.musicbrainz import (
        VARIOUS_ARTISTS_MBID,
        VARIOUS_ARTISTS_NAME,
        get_release_group_tracks,
    )

    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]  # type: ignore[assignment]

    # ── 1. Fetch track list from MB (blocking, cached) ─────────────────────
    try:
        mb_release = await _asyncio.to_thread(
            get_release_group_tracks, release_group_id, _settings.cache_dir
        )
        album_title = mb_release.album_title
        release_id = mb_release.release_id
        mb_year = mb_release.year
        mb_tracks = mb_release.tracks
    except Exception as exc:
        logger.error("Album job %s: MB track fetch failed: %s", album_job_id, exc)
        async with session_factory() as session, session.begin():
            row = await session.get(_AlbumJob, album_job_id)
            if row:
                row.state = "failed"
        return

    if not mb_tracks:
        logger.warning("Album job %s: no tracks found for release group %s", album_job_id, release_group_id)
        async with session_factory() as session, session.begin():
            row = await session.get(_AlbumJob, album_job_id)
            if row:
                row.state = "failed"
        return

    # Year: MB release group is authoritative; fall back to whatever was stored in the job row
    year_val: int | None = mb_year
    if year_val is None:
        async with session_factory() as session:
            album_row = await session.get(_AlbumJob, album_job_id)
            if album_row and album_row.candidate_json:
                try:
                    import json
                    data = json.loads(album_row.candidate_json)
                    year_val = data.get("year")
                except Exception:
                    pass

    # A various-artists compilation must be filed under one shared album artist.
    # `artist_name` is whichever artist's discography the request came in
    # through, which on a compilation is at best one of many performers.
    if mb_release.is_compilation:
        album_artist = VARIOUS_ARTISTS_NAME
        # Only MusicBrainz' own Various Artists entity may be written as the
        # album artist's MBID. A compilation caught by the differing-performers
        # heuristic still carries some real artist's ID, and writing that under
        # the name "Various Artists" would tell Navidrome they are the same artist.
        album_artist_id = (
            mb_release.artist_id if mb_release.artist_id == VARIOUS_ARTISTS_MBID else None
        )
        logger.info(
            "Album job %s: release group %s is a compilation — filing under %r",
            album_job_id, release_group_id, album_artist,
        )
    else:
        album_artist = mb_release.artist or artist_name
        album_artist_id = mb_release.artist_id

    # ── 2. Check which tracks are already owned by MB recording ID ─────────
    owned_recording_ids: set[str] = set()
    rids = [t.recording_id for t in mb_tracks if t.recording_id]
    if rids:
        async with session_factory() as session:
            existing = (await session.execute(
                _select(_Track).where(_Track.musicbrainz_recording_id.in_(rids))
            )).scalars().all()
            owned_recording_ids = {r.musicbrainz_recording_id for r in existing if r.musicbrainz_recording_id}

    # ── 3. Score YouTube sources — network calls, so BEFORE any transaction ────
    # yt_search_best takes seconds per track; running it inside the transaction
    # below used to hold SQLite's write lock open for a minute+ on a full album,
    # starving every other writer.
    from service.providers.ytdlp import YouTubeRefusedError
    from service.providers.ytdlp import is_compound_title as _is_compound
    from service.providers.ytdlp import normalize_search_title as _search_title
    from service.providers.ytdlp import yt_search_best as _yt_search_best
    prefer_explicit: bool = getattr(_settings, "prefer_explicit", True)

    # These searches count towards YouTube's limit as well: a pause between them, and none at
    # all while it refuses us. The rest of the album is then looked up when that is over.
    pool = ctx.get("redis") if _settings.ytdlp_rate_limit_enabled else None
    gate = YtdlpRateGate(pool, _settings) if pool is not None else None
    found = dict(sources or {})

    async def _continue_later(until: float) -> None:
        wait = max(until - time.time(), 0) + random.uniform(5, 60)
        async with session_factory() as session, session.begin():
            album = await session.get(_AlbumJob, album_job_id)
            if album:
                album.updated_at = _now()
        await pool.enqueue_job(  # type: ignore[union-attr]
            "acquire_album_from_mb",
            album_job_id=album_job_id,
            release_group_id=release_group_id,
            artist_name=artist_name,
            music_dir=music_dir,
            tmp_acquire_dir=tmp_acquire_dir,
            sources=found,
            _job_id=f"album:{album_job_id}:{uuid.uuid4().hex[:8]}",
            _defer_by=_timedelta(seconds=wait),
        )
        logger.info(
            "Album job %s: YouTube is paused, %d sources found so far, continuing in %.0f s",
            album_job_id, len(found), wait,
        )

    searched = False
    planned: list[tuple[object, str]] = []  # (mb_track, search_ref)
    for t in mb_tracks:
        if t.recording_id and t.recording_id in owned_recording_ids:
            continue
        key = f"{t.disc}-{t.number}"
        if key in found:
            planned.append((t, found[key]))
            continue
        if gate is not None:
            paused_until = await gate.paused_until()
            if paused_until:
                await _continue_later(paused_until)
                return
            if searched:
                await _asyncio.sleep(random.uniform(*_SEARCH_PAUSE_SECONDS))
        searched = True
        # Search for the track's own PERFORMER. On a compilation the album artist
        # is "Various Artists", which as a search term matches nothing.
        track_artist = t.artist or album_artist
        # MB's title is catalogue text, not a search term: it carries the work a
        # cue came from ("… (The English Surgeon)") and packs multi-work CD tracks
        # into one entry. Both stay in the tags and go for the query.
        search_title = _search_title(t.title)
        # A compound entry's length covers every work in it, so it describes
        # nothing findable — better no duration signal than a wrong one.
        search_duration = None if _is_compound(t.title) else t.duration_seconds
        # Score top YouTube Music candidates instead of taking yt-dlp's #1 blindly
        try:
            yt_url, yt_score = await _asyncio.to_thread(
                _yt_search_best,
                track_artist,
                search_title,
                search_duration,
                10,
                True,
                prefer_explicit,
                raise_refused=gate is not None,
            )
        except YouTubeRefusedError as exc:
            await gate.penalize(refusal_kind(str(exc)) or "throttle")  # type: ignore[union-attr]
            await _continue_later(await gate.paused_until())  # type: ignore[union-attr]
            return
        # Fall back to unscored search when no result scored high enough
        if yt_score < 0.35:
            search_ref = f"ytsearch1:{track_artist} {search_title}"
        else:
            search_ref = yt_url
        found[key] = search_ref
        planned.append((t, search_ref))

    # ── 4. Create import session + child jobs, COMMIT, then enqueue ────────────
    # The child rows must be committed before the arq jobs exist: a worker that
    # picked up a child before this transaction committed saw no row and silently
    # dropped the job (the rate gate treats a missing row as cancelled), so
    # tracks vanished from batches.
    queued: list[tuple[str, str, str]] = []  # (job_id, search_ref, candidate_json)

    async with session_factory() as session, session.begin():
        # Create a persistent ImportSession so provenance is queryable later
        import_session = _ImportSession(
            id=str(uuid.uuid4()),
            session_type="album",
            user_intent="album",
            strict_album_mode=True,
            target_release_group=release_group_id,
            target_release=release_id,
            album_job_id=album_job_id,
            title=album_title,
            artist=album_artist,
            created_at=_now(),
        )
        session.add(import_session)
        await session.flush()
        import_session_id = import_session.id

        for t, search_ref in planned:
            track_artist = t.artist or album_artist
            candidate = TrackCandidate(
                provider="ytdlp",
                provider_ref=search_ref,
                title=t.title,
                artist=track_artist,
                artist_credit=t.artist_credit,
                albumartist=album_artist,
                mb_albumartist_id=album_artist_id,
                is_compilation=mb_release.is_compilation,
                album=album_title,
                year=year_val,
                track_number=t.number,
                disc_number=t.disc,
                duration_seconds=t.duration_seconds,
                mb_release_id=release_id,
                mb_recording_id=t.recording_id,
                mb_artist_id=t.artist_id,
                mb_release_group_id=release_group_id,
                album_locked=True,
            )
            job_id = await create_job(
                session,
                provider_name="ytdlp",
                provider_ref=search_ref,
                candidate=candidate,
                query=f"{track_artist} - {t.title}",
            )
            # Stamp album relationship + import session provenance
            child_row = await session.get(_JobRow, job_id)
            if child_row:
                child_row.album_job_id = album_job_id
                child_row.import_session_id = import_session_id
                child_row.acquired_from_release_group = release_group_id
                child_row.acquired_from_release = release_id
            queued.append((job_id, search_ref, candidate.model_dump_json()))

        # Update album job state
        album_row = await session.get(_AlbumJob, album_job_id)
        if album_row:
            album_row.state = "running"
            album_row.track_count = len(mb_tracks)

    # Rows are committed — now hand the children to arq. Reuse the worker's own
    # pool when available. They come due at the pace the rate gate lets them through, so
    # that they wait in the queue and not in the worker's few places.
    redis = ctx.get("redis")
    _own_redis = redis is None
    if _own_redis:
        redis = await create_pool(RedisSettings.from_dsn(_settings.redis_url))
    try:
        for i, (job_id, search_ref, candidate_json) in enumerate(queued):
            await redis.enqueue_job(
                "acquire_track",
                job_id=job_id,
                provider_name="ytdlp",
                provider_ref=search_ref,
                candidate_json=candidate_json,
                music_dir=music_dir,
                tmp_acquire_dir=tmp_acquire_dir,
                _job_id=f"acquire:{job_id}",
                _defer_by=_timedelta(seconds=i * _settings.ytdlp_min_download_interval_seconds),
            )
    finally:
        if _own_redis:
            await redis.aclose()
    logger.info(
        "Album job %s (%s): queued %d tracks, %d already owned",
        album_job_id, album_title, len(queued), len(owned_recording_ids),
    )


_RETRY_DELAYS = [30, 120, 600]  # seconds: 30s, 2 min, 10 min
_MAX_RETRIES = len(_RETRY_DELAYS)

# Between two searches for an album's sources: from, to.
_SEARCH_PAUSE_SECONDS = (2.0, 5.0)
# A download due sooner than this waits in the worker, with a countdown. Anything longer goes
# back to the queue: the worker has two places, and other work to do in a pause of hours.
_LONGEST_HELD_WAIT = 60.0
# A slot this long past is void. After a restart every parked download would hold one, and
# they would all start at once.
_SLOT_GRACE = 15.0

# A child track job is "terminal" once it can no longer change on its own.
# needs_review is NOT terminal — it waits on a user decision (approve → done,
# reject → failed), so an album with tracks still awaiting review is genuinely
# still in progress.
_CHILD_TERMINAL_STATES = frozenset({"done", "failed", "cancelled"})


async def reconcile_album_jobs(ctx: dict[str, object]) -> None:
    """Periodic job: advance `running` album jobs to a terminal state.

    `acquire_album_from_mb` sets the parent `AlbumAcquisitionJob` to ``running``
    after queuing child `acquire_track` jobs, but the children finish (or get
    approved/rejected) independently — nothing ever moved the parent on. Album
    rows lingered in ``running`` forever, the discography status poll showed
    "running" indefinitely, and stale rows accumulated.

    Once every child job is terminal, mark the album:
      - ``done``    — all children placed (or nothing left to acquire)
      - ``partial`` — at least one placed, at least one failed/cancelled
      - ``failed``  — nothing placed

    Albums with any child still queued/downloading/needs_review are left as-is.
    """
    from sqlalchemy import func as _func
    from sqlalchemy import select as _select

    from service.db.schema import AlbumAcquisitionJob as _AlbumJob

    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]  # type: ignore[assignment]

    async with session_factory() as session, session.begin():
        albums = (await session.execute(
            _select(_AlbumJob).where(_AlbumJob.state == "running")
        )).scalars().all()

        for album in albums:
            counts: dict[str, int] = dict((await session.execute(
                _select(AcquisitionJobRow.state, _func.count(AcquisitionJobRow.id))
                .where(AcquisitionJobRow.album_job_id == album.id)
                .group_by(AcquisitionJobRow.state)
            )).all())
            total = sum(counts.values())
            terminal = sum(c for s, c in counts.items() if s in _CHILD_TERMINAL_STATES)

            # Still in flight (some child queued/downloading/needs_review) — wait.
            # An album with zero children means every track was already owned at
            # queue time, so it's complete.
            if total and terminal < total:
                continue

            done = counts.get("done", 0)
            if done == total:  # includes the zero-children "all owned" case
                new_state = "done"
            elif done:
                new_state = "partial"
            else:
                new_state = "failed"

            album.state = new_state
            album.updated_at = _now()
            logger.info(
                "Album job %s (%s): all children terminal → %s (%d placed / %d total)",
                album.id, album.album_title or album.album_ref, new_state, done, total,
            )


async def acquire_track(
    ctx: dict[str, object],
    *,
    job_id: str,
    provider_name: str,
    provider_ref: str,
    candidate_json: str,
    music_dir: str,
    tmp_acquire_dir: str,
    slot: float | None = None,
) -> None:
    """arq job: run the full acquisition pipeline for one track.

    ``slot`` is the start this download claimed from the rate gate before it was parked."""
    from datetime import timedelta

    from arq import create_pool
    from arq.connections import RedisSettings

    from service.config import settings as _settings

    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]  # type: ignore[assignment]
    provider_registry: dict[str, Provider] = ctx["providers"]  # type: ignore[assignment]

    provider = provider_registry.get(provider_name)
    if provider is None:
        logger.error("Unknown provider %r for job %s", provider_name, job_id)
        return

    candidate = TrackCandidate.model_validate_json(candidate_json)

    async with session_factory() as session:
        row = await session.get(AcquisitionJobRow, job_id)
        if row is not None and row.state == "cancelled":
            logger.info("Job %s was cancelled before pickup; skipping", job_id)
            return

    # Progress callback: writes row.progress to DB (throttled by ytdlp hook to ~5% steps)
    async def _write_progress(fraction: float) -> None:
        try:
            async with session_factory() as s, s.begin():
                r = await s.get(AcquisitionJobRow, job_id)
                if r and r.state == "downloading":
                    r.progress = fraction
                    # Heartbeat: a progressing download is alive. Without this,
                    # updated_at goes stale during long downloads and the stuck-job
                    # recovery flags a healthy job as failed, re-queueing it while
                    # this worker is still running it (double download).
                    r.updated_at = _now()
        except Exception:
            pass

    def on_progress(fraction: float) -> None:
        task = asyncio.create_task(_write_progress(fraction))
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)

    # Reuse the worker's own arq pool for the rate gate and retry re-enqueue;
    # only build (and later close) a private pool if ctx lacks one.
    redis = ctx.get("redis")
    _own_redis = redis is None
    if _own_redis:
        redis = await create_pool(RedisSettings.from_dsn(_settings.redis_url))
    gate = YtdlpRateGate(redis, _settings)
    try:
        # ── Rate gate ──────────────────────────────────────────────────────────
        paced = _settings.ytdlp_rate_limit_enabled and provider_name == "ytdlp"
        if paced:
            outcome = await _await_rate_slot(session_factory, gate, job_id, slot)
            if outcome == "cancelled":
                return
            if outcome != "go":
                await redis.enqueue_job(
                    "acquire_track",
                    job_id=job_id,
                    provider_name=provider_name,
                    provider_ref=provider_ref,
                    candidate_json=candidate_json,
                    music_dir=music_dir,
                    tmp_acquire_dir=tmp_acquire_dir,
                    slot=outcome,
                    _job_id=f"acquire:{job_id}:slot{uuid.uuid4().hex[:8]}",
                    _defer_until=datetime.fromtimestamp(outcome, UTC),
                )
                return

        # run_acquisition manages its own short per-stage transactions — no
        # session (and no SQLite write lock) is held across the download.
        await run_acquisition(
            job_id=job_id,
            provider=provider,
            provider_ref=provider_ref,
            candidate=candidate,
            tmp_acquire_dir=Path(tmp_acquire_dir),
            session_factory=session_factory,
            on_progress=on_progress,
        )

        # ── Feed the outcome back to the gate ──────────────────────────────────
        refused = None
        if paced:
            async with session_factory() as s:
                r = await s.get(AcquisitionJobRow, job_id)
                final_state = r.state if r else None
                final_err = (r.error or "") if r else ""
            refused = refusal_kind(final_err) if final_state == "failed" else None
            if refused:
                await gate.penalize(refused)
            elif final_state in ("needs_review", "done"):
                await gate.reward()

        # ── Auto-retry on transient failures ───────────────────────────────────
        retry_attempt: int | None = None
        delay_seconds: int = 0
        async with session_factory() as session, session.begin():
            row = await session.get(AcquisitionJobRow, job_id)
            if row is None or row.state != "failed" or row.failure_class != "transient":
                return
            if row.retry_count >= _MAX_RETRIES:
                logger.warning("Job %s: max retries reached (%d), leaving as failed", job_id, row.retry_count)
                return

            # After a refusal the gate decides when: this one is the first to try again.
            delay_seconds = 0 if refused else _RETRY_DELAYS[row.retry_count]
            row.retry_count += 1
            retry_attempt = row.retry_count
            row.state = "queued"
            row.error = f"Transient failure — retry {retry_attempt}/{_MAX_RETRIES} in {delay_seconds}s"
            row.updated_at = _now()

        if retry_attempt is None:
            return

        logger.info("Job %s: transient failure, scheduling retry %d/%d in %ds", job_id, retry_attempt, _MAX_RETRIES, delay_seconds)
        await redis.enqueue_job(
            "acquire_track",
            job_id=job_id,
            provider_name=provider_name,
            provider_ref=provider_ref,
            candidate_json=candidate_json,
            music_dir=music_dir,
            tmp_acquire_dir=tmp_acquire_dir,
            _job_id=f"acquire:{job_id}:r{retry_attempt}",
            _defer_by=timedelta(seconds=delay_seconds),
        )
    finally:
        if _own_redis:
            await redis.aclose()


async def _await_rate_slot(
    session_factory: async_sessionmaker[AsyncSession],
    gate: YtdlpRateGate,
    job_id: str,
    slot: float | None = None,
) -> Literal["go", "cancelled"] | float:
    """Wait for this download's turn: "go", "cancelled", or, when that is too far off to
    hold a worker for, the time it is due.

    The job is "waiting" meanwhile, with a message that says why.
    """
    if slot is not None and slot < time.time() - _SLOT_GRACE:
        slot = None
    while True:
        # Looked at every time: YouTube may refuse another download while this one waits.
        paused_until = await gate.paused_until()
        if slot is None or slot < paused_until:
            slot = await gate.reserve()
        remaining = slot - time.time()
        if remaining <= 1.0:
            return "go"
        park = remaining > _LONGEST_HELD_WAIT
        if paused_until:
            message = f"YouTube is refusing downloads. Paused, tries again within {_in_words(remaining)}"
        elif park:
            message = f"Taking it slowly, so that YouTube doesn't block us. Starts within {_in_words(remaining)}"
        else:
            message = f"Taking it slowly, so that YouTube doesn't block us. Starts in {math.ceil(remaining)} s"
        # Best-effort: a momentary "database is locked" must not abort the job.
        try:
            async with session_factory() as s, s.begin():
                r = await s.get(AcquisitionJobRow, job_id)
                if r is None or r.state == "cancelled":
                    return "cancelled"
                r.state = "waiting"
                r.error = message
                r.updated_at = _now()
        except Exception as exc:
            logger.debug("Waiting message skipped for %s: %s", job_id, exc)
        if park:
            return slot
        # The list asks every 3 s, so the countdown moves.
        await asyncio.sleep(min(remaining - 1.0, 3.0))


def _in_words(seconds: float) -> str:
    """How long, rounded up: "1 minute", "12 minutes", "3 hours"."""
    minutes = math.ceil(seconds / 60)
    if minutes < 90:
        return f"{minutes} minute{'' if minutes == 1 else 's'}"
    return f"{math.ceil(minutes / 60)} hours"


_GC_TERMINAL_STATES = frozenset({"done", "failed", "rejected", "cancelled"})
_GC_MAX_AGE_DAYS = 7
# MB cache files untouched this long are pruned. Must stay past the 60-day cache TTL,
# with room to spare: the JSON API still answers from an expired entry while it refreshes.
_MB_CACHE_MAX_AGE_DAYS = 90
# Phones that haven't asked for this long no longer have the app.
_PUSH_DEVICE_MAX_AGE_DAYS = 90


async def gc_staging(ctx: dict[str, object]) -> None:
    """Daily clean-up: staging files of jobs settled over 7 days ago go to Trash, and
    devices and MusicBrainz answers nobody uses any more are forgotten."""
    import os
    from datetime import timedelta

    from sqlalchemy import select as _select

    from service.config import settings as _settings
    from service.library.writer import safe_trash

    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]  # type: ignore[assignment]
    cutoff = _now() - timedelta(days=_GC_MAX_AGE_DAYS)
    trash_dir = _settings.music_dir / ".trash"
    trashed = 0
    cleared = 0

    async with session_factory() as session, session.begin():
        rows = (await session.execute(
            _select(AcquisitionJobRow).where(
                AcquisitionJobRow.state.in_(list(_GC_TERMINAL_STATES)),
                AcquisitionJobRow.staging_path.isnot(None),
                AcquisitionJobRow.updated_at < cutoff,
            )
        )).scalars().all()

        for row in rows:
            path = Path(row.staging_path)  # type: ignore[arg-type]
            if path.exists():
                try:
                    safe_trash(path, trash_dir)
                    trashed += 1
                except Exception as exc:
                    logger.warning("gc_staging: could not trash %s: %s", path, exc)
            row.staging_path = None
            cleared += 1

    try:
        from service.push.devices import forget_silent_devices
        async with session_factory() as session, session.begin():
            forgotten = await forget_silent_devices(
                session, timedelta(days=_PUSH_DEVICE_MAX_AGE_DAYS)
            )
        if forgotten:
            logger.info("gc_staging: forgot %d devices that stopped asking", forgotten)
    except Exception as exc:
        logger.warning("gc_staging: device sweep failed: %s", exc)

    logger.info("gc_staging: cleared %d staging paths (%d files trashed)", cleared, trashed)

    # Prune stale MusicBrainz cache files. The cache TTL is 60 days, so any file
    # not rewritten in well over that window belongs to something we haven't looked at
    # in a long time (an album we no longer own, a one-off search, …). Files for
    # albums you actually open get re-fetched and their mtime refreshed, so they
    # survive — the cache stays scoped to the live library. ("cleanup others")
    try:
        mb_cache = _settings.cache_dir / "musicbrainz"
        if mb_cache.is_dir():
            stale_before = (_now() - timedelta(days=_MB_CACHE_MAX_AGE_DAYS)).timestamp()
            pruned = 0
            for f in mb_cache.iterdir():
                try:
                    if f.is_file() and f.stat().st_mtime < stale_before:
                        f.unlink()
                        pruned += 1
                except OSError:
                    pass
            if pruned:
                logger.info("gc_staging: pruned %d stale MusicBrainz cache files", pruned)
    except Exception as exc:
        logger.warning("gc_staging: MB cache prune failed: %s", exc)


async def fix_all_album_tags(ctx: dict[str, object]) -> None:
    """Optional daily sweep: re-apply canonical album tags to every album so Navidrome
    keeps each one as a single entry (the per-album "Fix file tags" action, run for the
    whole library). Opt-in via the ``auto_fix_tags_enabled`` setting — a no-op when off.
    """
    from sqlalchemy import select as _select
    from sqlalchemy.orm import joinedload as _jl

    from service.config import load_config_overrides
    from service.config import settings as _settings
    from service.db.schema import Album as _Album
    from service.db.schema import Track as _Track
    from service.library.cohesion import apply_album_tags

    # Re-read runtime overrides so a UI toggle takes effect without a worker restart.
    load_config_overrides()
    if not _settings.auto_fix_tags_enabled:
        return

    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]  # type: ignore[assignment]
    total_albums = 0
    total_files = 0
    async with session_factory() as session:
        albums = (await session.execute(
            _select(_Album).options(
                _jl(_Album.artist), _jl(_Album.tracks).joinedload(_Track.file)
            )
        )).unique().scalars().all()
        for album in albums:
            try:
                total_files += await apply_album_tags(album)
                album.updated_at = _now()
                total_albums += 1
            except Exception as exc:
                logger.warning("fix_all_album_tags: album %s failed: %s", album.id, exc)
        await session.commit()

    logger.info("fix_all_album_tags: retagged %d files across %d albums", total_files, total_albums)

    # One scan + Navidrome sync at the end so the rewritten tags surface.
    try:
        from service.index.scanner import scan
        from service.navidrome.client import trigger_scan
        async with session_factory() as session, session.begin():
            # The rewritten files have a new mtime. What is gone from disk stays listed
            # under Missing files: forgetting it is for a scan somebody asked for.
            await scan(session, _settings.music_dir, incremental=True)
        await trigger_scan(
            _settings.navidrome_url, _settings.navidrome_user, _settings.navidrome_password
        )
    except Exception as exc:
        logger.warning("fix_all_album_tags: post-scan failed: %s", exc)


async def fetch_missing_covers(ctx: dict[str, object]) -> None:
    """arq job: save a cover.jpg for every album that has none, from the Cover Art Archive."""
    from service.library import maintenance

    with maintenance.recorded("covers") as run:
        await _fetch_missing_covers(ctx, run)


async def _fetch_missing_covers(ctx: dict[str, object], run: Run) -> None:
    from service.config import settings as _s
    from service.library.checks import albums_without_cover
    from service.library.tagger import write_cover_jpg as _write_cover_jpg
    from service.metadata.artwork import fetch_artwork as _fetch_artwork

    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]  # type: ignore[assignment]
    async with session_factory() as session:
        missing = await albums_without_cover(session)
    linked = [(a, d) for a, d in missing if a.musicbrainz_release_id or a.mb_release_group_id]
    run.total = len(linked)
    run.save()

    fetched = 0
    for album, album_dir in linked:
        # Prefer the stored release; a release group names its main one (cached).
        release_mbid = album.musicbrainz_release_id
        try:
            if not release_mbid:
                from service.metadata.musicbrainz import get_release_group_tracks as _get_rg
                release_mbid = (await asyncio.to_thread(
                    _get_rg, album.mb_release_group_id, _s.cache_dir
                )).release_id
            art = await _fetch_artwork(release_mbid=release_mbid, cache_dir=_s.cache_dir)
            if art:
                _write_cover_jpg(album_dir, art)
                fetched += 1
        except Exception as exc:
            logger.debug("fetch_missing_covers: %s failed: %s", album.title, exc)
        run.step()

    parts = [f"{fetched} cover{'' if fetched == 1 else 's'} saved"]
    if len(linked) > fetched:
        parts.append(f"{len(linked) - fetched} not found")
    if len(missing) > len(linked):
        parts.append(f"{len(missing) - len(linked)} not linked to MusicBrainz")
    run.summary = ", ".join(parts)
    logger.info("fetch_missing_covers: %s", run.summary)


async def compute_album_replaygain(ctx: dict[str, object], album_id: str) -> None:
    """arq job: analyze one album's files together and write ReplayGain 2.0 tags.

    Enqueued (debounced via arq's ``_job_id`` dedup) from ``place_approved_track``
    after each album track lands — album gain can't be computed per-track since
    it depends on every track in the release. Re-running is idempotent: rsgain
    always re-scans and overwrites the whole file set from what's currently on
    disk, so a later track landing (or a track being replaced) just re-levels
    the album, siblings included.
    """
    from sqlalchemy import select as _select
    from sqlalchemy.orm import joinedload as _jl

    from service.db.schema import Track as _Track
    from service.library.tagger import run_rsgain

    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]  # type: ignore[assignment]
    async with session_factory() as session:
        tracks = (await session.execute(
            _select(_Track).options(_jl(_Track.file)).where(_Track.album_id == album_id)
        )).unique().scalars().all()

    paths = [Path(t.file.path) for t in tracks if t.file and Path(t.file.path).exists()]
    if not paths:
        return
    ok = await asyncio.to_thread(run_rsgain, paths, album=True)
    if ok:
        logger.info("compute_album_replaygain: tagged %d files for album %s", len(paths), album_id)
    else:
        logger.warning("compute_album_replaygain: rsgain failed for album %s (%d files)", album_id, len(paths))


async def backfill_replaygain(ctx: dict[str, object], full: bool = False) -> None:
    """arq job: sweep the whole existing library and write ReplayGain tags for
    anything that predates this feature (or was added outside the acquire flow).

    Albums are batched per-release so REPLAYGAIN_ALBUM_GAIN/PEAK reflects the
    whole release; singles are batched in chunks with no album flag, since the
    Singles folder holds multiple unrelated releases per artist and must never
    be gain-grouped together. Uses rsgain's --skip-existing so a re-run only
    costs time on files that still lack tags — safe to trigger repeatedly (e.g.
    from Library maintenance, Loudness) as new tracks get added.

    full=True forces skip_existing=False, so every file is retagged even if it
    already carries ReplayGain info — needed after changing the target loudness
    (e.g. -18 -> -14 LUFS), since existing tags would otherwise be skipped and
    never recomputed against the new target.
    """
    from service.library import maintenance

    with maintenance.recorded("replaygain-full" if full else "replaygain") as run:
        await _backfill_replaygain(ctx, run, full)


async def _backfill_replaygain(ctx: dict[str, object], run: Run, full: bool) -> None:
    from sqlalchemy import select as _select
    from sqlalchemy.orm import joinedload as _jl

    from service.db.schema import Album as _Album
    from service.db.schema import Track as _Track
    from service.library.tagger import run_rsgain

    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]  # type: ignore[assignment]

    failed_files = 0
    albums_done = 0
    album_files = 0
    async with session_factory() as session:
        albums = (await session.execute(
            _select(_Album).options(_jl(_Album.tracks).joinedload(_Track.file))
        )).unique().scalars().all()
        singles = (await session.execute(
            _select(_Track).options(_jl(_Track.file)).where(_Track.album_id.is_(None))
        )).unique().scalars().all()
    by_album = [
        (album, [Path(t.file.path) for t in album.tracks if t.file and Path(t.file.path).exists()])
        for album in albums
    ]
    single_paths = [Path(t.file.path) for t in singles if t.file and Path(t.file.path).exists()]
    run.total = sum(len(paths) for _, paths in by_album) + len(single_paths)
    run.save()

    for album, paths in by_album:
        if not paths:
            continue
        ok = await asyncio.to_thread(run_rsgain, paths, album=True, skip_existing=not full)
        if ok:
            albums_done += 1
            album_files += len(paths)
        else:
            failed_files += len(paths)
            logger.warning("backfill_replaygain: rsgain failed for album %s (%d files)", album.id, len(paths))
        run.step(len(paths))

    single_files = 0
    chunk_size = 50
    for i in range(0, len(single_paths), chunk_size):
        chunk = single_paths[i : i + chunk_size]
        ok = await asyncio.to_thread(run_rsgain, chunk, album=False, skip_existing=not full)
        if ok:
            single_files += len(chunk)
        else:
            failed_files += len(chunk)
            logger.warning("backfill_replaygain: rsgain failed for a singles chunk (%d files)", len(chunk))
        run.step(len(chunk))

    checked = album_files + single_files
    run.summary = f"{checked} track{'' if checked == 1 else 's'} {'measured' if full else 'checked'}"
    if failed_files:
        run.summary += f", {failed_files} could not be measured"
    logger.info(
        "backfill_replaygain: tagged %d files across %d albums, %d single files",
        album_files, albums_done, single_files,
    )


async def detect_missing_tempo(ctx: dict[str, object]) -> None:
    """arq job: measure the BPM of every track that has none, and write it to the file.

    New downloads get theirs before the review; this is for what was there already. A
    track whose tempo isn't clear stays without, and is tried again the next time.
    """
    from service.db.schema import TrackFile as _TrackFile
    from service.library import maintenance, tempo
    from service.library.tagger import read_tags
    from service.navidrome.client import trigger_scan

    def bpm_of(path: Path) -> int | None:
        tags = read_tags(path)
        return tags.bpm if tags else None

    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]  # type: ignore[assignment]
    with maintenance.recorded("tempo") as run:
        async with session_factory() as session:
            paths = [Path(p) for p in (await session.execute(select(_TrackFile.path))).scalars()]
        run.total = len(paths)
        run.save()
        found = unclear = 0
        for path in paths:
            if await asyncio.to_thread(path.exists) and not await asyncio.to_thread(bpm_of, path):
                if await asyncio.to_thread(tempo.tag, path):
                    found += 1
                else:
                    unclear += 1
            run.step()
        run.summary = f"BPM added to {found} track{'' if found == 1 else 's'}"
        if unclear:
            run.summary += f", {unclear} without a clear beat"
        logger.info("detect_missing_tempo: %s", run.summary)
    if found:
        try:
            await trigger_scan()
        except Exception as exc:
            logger.warning("detect_missing_tempo: Navidrome trigger failed: %s", exc)


async def fetch_missing_lyrics(
    ctx: dict[str, object], upgrade_plain: bool = False, add_word_timing: bool = False
) -> None:
    """arq job: fetch lyrics from LRCLIB and write .lrc sidecars.

    Writes a synced (or plain) .lrc next to each audio file — Navidrome serves
    these over the Subsonic API. Audio file tags are never modified. Paces
    requests to stay polite to LRCLIB.

    Three modes:

    * default — fetch lyrics for every track *missing* a sidecar; skips files
      that already have one.
    * ``upgrade_plain=True`` — only re-checks tracks whose sidecar is
      *plain text*, and rewrites it only when LRCLIB now has a *synced*
      version. Tracks that are missing or already synced are skipped. The disk
      cache is bypassed in this mode so newly-contributed synced lyrics are
      actually discovered (the cache can't tell synced from plain on its own).
    * ``add_word_timing=True`` — only re-checks *synced* sidecars that don't say
      when each word is sung, and rewrites one only when LRCLIB has that for the
      same text. Hand-made timing shifts are kept (see ``fit_word_timing``).
    """
    from service.library import maintenance

    key = "lyrics-words" if add_word_timing else "lyrics-synced" if upgrade_plain else "lyrics"
    with maintenance.recorded(key) as run:
        await _fetch_missing_lyrics(ctx, run, upgrade_plain, add_word_timing)


async def _fetch_missing_lyrics(
    ctx: dict[str, object], run: Run, upgrade_plain: bool, add_word_timing: bool
) -> None:
    from pathlib import Path

    from sqlalchemy import select as _select
    from sqlalchemy.orm import joinedload as _jl

    from service.config import settings as _s
    from service.db.schema import Track as _Track
    from service.db.schema import TrackFile as _TF
    from service.metadata.lyrics import (
        fetch_lyrics as _fetch_lyrics,
    )
    from service.metadata.lyrics import (
        fit_word_timing as _fit_word_timing,
    )
    from service.metadata.lyrics import (
        has_lyrics_sidecar as _has_sidecar,
    )
    from service.metadata.lyrics import (
        has_word_marks as _has_word_marks,
    )
    from service.metadata.lyrics import (
        lrc_sidecar_path as _lrc_path,
    )
    from service.metadata.lyrics import (
        sidecar_is_synced as _is_synced,
    )
    from service.metadata.lyrics import (
        write_lrc_sidecar as _write_lrc,
    )

    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]  # type: ignore[assignment]

    async with session_factory() as session:
        tracks = (await session.execute(
            _select(_Track)
            .join(_Track.file)
            .options(_jl(_Track.artist), _jl(_Track.file))
        )).unique().scalars().all()

    run.total = len(tracks)
    run.save()
    fetched = 0
    skipped = 0
    missed = 0
    for track in tracks:
        run.step()
        if not track.file:
            continue
        path = Path(track.file.path)
        if not path.exists():
            continue
        current = ""
        if add_word_timing:
            if _is_synced(path):
                current = _lrc_path(path).read_text(encoding="utf-8")
            if not current or _has_word_marks(current):
                skipped += 1
                continue
        elif upgrade_plain:
            # Only plain sidecars are candidates; skip missing and already-synced.
            if not _has_sidecar(path) or _is_synced(path):
                skipped += 1
                continue
        elif _has_sidecar(path):
            skipped += 1
            continue
        artist = track.artist.name if track.artist else None
        try:
            lyrics = await _fetch_lyrics(
                artist=artist,
                title=track.title,
                duration_seconds=track.duration_seconds,
                # Bypass the cache when upgrading — it stores only best() text and
                # would keep handing back the old plain version.
                cache_dir=None if upgrade_plain or add_word_timing else _s.cache_dir,
            )
        except Exception as exc:
            logger.debug("fetch_missing_lyrics: %s failed: %s", track.title, exc)
            lyrics = None
        if add_word_timing:
            words = lyrics.synced if lyrics is not None else None
            better = _fit_word_timing(current, words) if words and _has_word_marks(words) else None
            if better and await asyncio.to_thread(_write_lrc, path, better):
                fetched += 1
            else:
                missed += 1
        elif upgrade_plain:
            # Only rewrite when we actually got a synced upgrade.
            if lyrics is not None and lyrics.synced:
                if await asyncio.to_thread(_write_lrc, path, lyrics.synced):
                    fetched += 1
            else:
                missed += 1
        elif lyrics is not None and lyrics.best:
            if await asyncio.to_thread(_write_lrc, path, lyrics.best):
                fetched += 1
        else:
            missed += 1
        # Be polite to LRCLIB — a steady trickle, not a burst. It answers 429 to
        # several requests a second.
        await asyncio.sleep(1.0)

    if add_word_timing:
        run.summary = f"{fetched} got word timing, {missed} had none to get"
        logger.info(
            "fetch_missing_lyrics(words): upgraded=%d skipped=%d no-words=%d",
            fetched, skipped, missed,
        )
    elif upgrade_plain:
        run.summary = f"{fetched} became synced, {missed} had none to get"
        logger.info(
            "fetch_missing_lyrics(upgrade): upgraded=%d skipped=%d no-synced=%d",
            fetched, skipped, missed,
        )
    else:
        run.summary = f"{fetched} found, {missed} not found"
        logger.info(
            "fetch_missing_lyrics: fetched=%d skipped=%d no-match=%d", fetched, skipped, missed
        )


async def update_ytdlp(ctx: dict[str, object]) -> None:
    """arq job: update yt-dlp here, in the container that downloads."""
    from service.library import maintenance
    from service.providers import ytdlp_update

    with maintenance.recorded("ytdlp") as run:
        before, after = await asyncio.to_thread(ytdlp_update.update)
        run.summary = f"{before} is the newest" if before == after else f"Updated from {before} to {after}"
    logger.info("update_ytdlp: %s", run.summary)
