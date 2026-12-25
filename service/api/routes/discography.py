"""MusicBrainz discography browsing and per-track/album acquisition."""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from service.acquisition.album_status import album_requests, status_json
from service.acquisition.queue import arq_pool, enqueue_album_from_mb, queue_candidate
from service.api.shared import (
    _acquire_ctx,
    _acquisition_batch_receipt,
    _acquisition_receipt,
    _error_badge,
    templates,
)
from service.config import settings
from service.core.models import TrackCandidate
from service.core.normalize import normalize, normalize_album_for_grouping
from service.db.schema import AcquisitionJobRow, AlbumAcquisitionJob, Artist, Track
from service.db.session import get_session
from service.library.ownership import (
    find_local_artist,
    match_releases,
    owned_albums,
    owned_track_keys,
)
from service.library.visibility import is_compilation_artist
from service.metadata.backoff import TransientError
from service.metadata.musicbrainz import (
    MBReleaseGroup,
    get_artist_release_groups,
    get_early_release_groups,
    get_related_artists,
    search_artists,
)
from service.metadata.revalidate import FIRST_LOOKUP_WAIT, StillLookingUpError, cached_lookup
from service.metadata.similar import get_similar_artists
from service.metadata.suggest import Suggestion, build_connected, build_recommendations
from service.providers.ytdlp import yt_search_best as _yt_search_best_shared

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/discography")


def _yt_search_best(
    artist: str,
    title: str,
    duration_seconds: int | None = None,
    n_candidates: int = 10,
    prefer_ytm: bool = True,
) -> tuple[str, float]:
    return _yt_search_best_shared(
        artist, title, duration_seconds, n_candidates, prefer_ytm,
        prefer_explicit=settings.prefer_explicit,
    )


@router.get("", response_class=HTMLResponse)
async def discography_page(
    request: Request, q: str = "", session: AsyncSession = Depends(get_session),
    album: str = "", artist: str = "",
) -> Response:
    # Artists and albums used to be looked up here; the search bar finds both.
    wanted = " ".join(part for part in (q.strip(), artist.strip(), album.strip()) if part)
    if wanted:
        return RedirectResponse("/acquire?" + urlencode({"q": wanted}))
    ctx = await _acquire_ctx(request, "", "discover", session)
    return templates.TemplateResponse(request, "acquire.html", ctx)


async def owned_artist_names(
    session: AsyncSession, include: Callable[[str], bool] = lambda name: True
) -> set[str]:
    """Normalized names of every artist in the local library (owned-marker set)."""
    names = (await session.execute(select(Artist.name))).scalars().all()
    return {normalize(n) for n in names if n and include(n)}


@router.get("/genre-search", response_class=HTMLResponse)
async def discography_genre_search(
    request: Request,
    q: str = "",
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Browse MB artists by genre/tag — the 'surprise me' discovery mode.

    Same result target as the artist-name search; each hit deep-links into the
    artist's discography. Owned artists are badged so unexplored names stand out.
    """
    if not q.strip():
        return HTMLResponse("")

    from service.metadata.musicbrainz import search_artists_by_tag

    artists = await asyncio.to_thread(
        search_artists_by_tag, q.strip().lower(), 20, settings.cache_dir
    )
    owned = await owned_artist_names(session)
    return templates.TemplateResponse(
        request, "partials/genre_artist_results.html",
        {
            "artists": artists,
            "q": q,
            "owned_names": {a.artist_id for a in artists if normalize(a.name) in owned},
        },
    )


async def _seed_artists(
    session: AsyncSession, include: Callable[[str], bool] = lambda name: True
) -> list[tuple[str, str]]:
    """(MusicBrainz ID or "", name) of our artists, the ones with the most tracks first."""
    rows = (await session.execute(
        select(Artist.musicbrainz_artist_id, Artist.name)
        .join(Track, Track.artist_id == Artist.id)
        .group_by(Artist.id)
        .order_by(func.count(Track.id).desc())
    )).all()
    return [
        (mbid or "", name) for mbid, name in rows
        if name and include(name) and not is_compilation_artist(name)
    ]


async def for_you_builder(
    session: AsyncSession, include: Callable[[str], bool] = lambda name: True
) -> Callable[[], list[Suggestion]]:
    """The blocking lookup of un-owned artists connected to the library, ready to run in
    a thread. ``include`` filters the artists the suggestions may be based on.

    Seeds = the most-owned artists with MB IDs plus the library's top genres; ranking
    happens in metadata/suggest.py.
    """
    from service.metadata.suggest import MAX_SEED_ARTISTS, MAX_SEED_GENRES, build_for_you

    seeds = [
        (mbid, name) for mbid, name in await _seed_artists(session, include) if mbid
    ][:MAX_SEED_ARTISTS]

    genres = (await session.execute(
        select(Track.genre)
        .where(Track.genre.is_not(None), Track.genre != "")
        .group_by(Track.genre)
        .order_by(func.count(Track.id).desc())
        .limit(MAX_SEED_GENRES)
    )).scalars().all()

    if not seeds and not genres:
        return list  # empty/unlinked library

    owned = await owned_artist_names(session)
    return lambda: build_for_you(seeds, list(genres), owned, settings.cache_dir)


@router.get("/for-you", response_class=HTMLResponse)
async def discography_for_you(
    request: Request, session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """What to listen to next: artists similar to ours, each with the reason."""
    seeds = [name for _mbid, name in await _seed_artists(session)]
    owned = await owned_artist_names(session)
    found = await asyncio.to_thread(build_recommendations, seeds, owned, settings.cache_dir)
    return templates.TemplateResponse(
        request, "partials/for_you_rail.html", {"found": found, "has_artists": bool(seeds)}
    )


@router.get("/connected", response_class=HTMLResponse)
async def discography_connected(
    request: Request, session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Bands, members and side projects around our artists. After the recommendations,
    because a cold cache costs a second per artist."""
    seeds = [(mbid, name) for mbid, name in await _seed_artists(session) if mbid]
    owned = await owned_artist_names(session)
    artists = await asyncio.to_thread(build_connected, seeds, owned, settings.cache_dir)
    return templates.TemplateResponse(
        request, "partials/connected_rail.html", {"artists": artists}
    )


@router.get("/{artist_mbid}/related", response_class=HTMLResponse)
async def discography_related_artists(
    request: Request, artist_mbid: str, name: str = "",
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Who sounds alike, and who has played together: two answers, two sections."""
    related, similar = await asyncio.gather(
        asyncio.to_thread(get_related_artists, artist_mbid, settings.cache_dir),
        asyncio.to_thread(_similar_or_none, name),
    )
    owned = await owned_artist_names(session)
    return templates.TemplateResponse(
        request, "partials/related_artists.html",
        {
            "similar": [(n, normalize(n) in owned) for n in similar],
            "groups": [
                (title, [(r, normalize(r.name) in owned) for r in related if r.kind == kind])
                for kind, title in (("group", "Members and projects"), ("guest", "Has played with"))
            ],
        },
    )


def _similar_or_none(name: str) -> list[str]:
    try:
        return get_similar_artists(name, settings.cache_dir) if name.strip() else []
    except TransientError as exc:
        logger.info("No similar artists for %r: %s", name, exc)
        return []


@router.get("/{artist_mbid}/{release_group_id}/tracks", response_class=HTMLResponse)
async def discography_tracklist(
    request: Request,
    artist_mbid: str,
    release_group_id: str,
    artist: str = "",
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Return an HTML partial with the MB tracklist for a release group."""
    from service.metadata.musicbrainz import VARIOUS_ARTISTS_NAME, get_release_group_tracks

    rel = await asyncio.to_thread(
        get_release_group_tracks, release_group_id, settings.cache_dir
    )
    album_title, release_id, tracks = rel.album_title, rel.release_id, rel.tracks
    if artist_mbid == "album":
        artist = rel.artist or artist

    owned_recording_ids, owned_titles = await owned_track_keys(
        session, release_group_id, rel, artist
    )

    return templates.TemplateResponse(
        request, "partials/release_tracklist.html",
        {
            "artist": artist,
            "artist_mbid": artist_mbid,
            "release_group_id": release_group_id,
            "album_title": album_title,
            # What ALBUMARTIST must be for every track on this release. On a
            # various-artists compilation that is the shared name, not whichever
            # artist's discography the user browsed in through.
            "album_artist": VARIOUS_ARTISTS_NAME if rel.is_compilation else artist,
            "release_id": release_id,
            "tracks": tracks,
            "year": rel.year,
            "owned_recording_ids": owned_recording_ids,
            "owned_titles": owned_titles,
        },
    )


async def _create_ghost_review_job(
    session: AsyncSession,
    candidate: TrackCandidate,
    provider_ref: str,
    yt_score: float,
    query: str,
) -> tuple[str, bool]:
    """Park an unmatched discography track in needs_review with no staging file.

    The review card will have the source search panel open so the user can
    paste a URL or search manually. This keeps the track visible in the
    queue — never silently skipped.
    """
    import json as _json

    from service.acquisition.jobs import ACTIVE_ACQUISITION_STATES, _now

    existing = (await session.execute(
        select(AcquisitionJobRow).where(
            AcquisitionJobRow.provider == "ytdlp",
            AcquisitionJobRow.provider_ref == provider_ref,
            AcquisitionJobRow.state.in_(ACTIVE_ACQUISITION_STATES),
        ).order_by(AcquisitionJobRow.created_at.desc()).limit(1)
    )).scalar_one_or_none()
    if existing is not None:
        return existing.id, False

    ghost_meta = {
        "title": candidate.title,
        "artist": candidate.artist,
        "album": candidate.album,
        "track_number": candidate.track_number,
        "duration_seconds": candidate.duration_seconds,
        "mb_recording_id": candidate.mb_recording_id,
        "force_staging_reason": (
            f"No confident YouTube match found (score: {yt_score:.2f}) — "
            f"search for the correct track or paste a YouTube link below"
        ),
    }
    job_id = str(uuid.uuid4())
    session.add(AcquisitionJobRow(
        id=job_id,
        provider="ytdlp",
        provider_ref=provider_ref,
        state="needs_review",
        query=query,
        candidate_json=candidate.model_dump_json(),
        resolved_metadata_json=_json.dumps(ghost_meta),
        staging_path=None,
        created_at=_now(),
        updated_at=_now(),
    ))
    await session.commit()
    return job_id, True


def _single_track_candidate(
    release_group_id: str,
    provider_ref: str,
    *,
    title: str,
    artist: str,
    album: str,
    track_number: str,
    disc_number: str,
    duration_seconds: int | None,
    recording_id: str,
    albumartist: str = "",
) -> TrackCandidate:
    """Build the locked TrackCandidate for a single discography-tracklist row."""
    effective_albumartist = albumartist.strip() or artist or "Unknown"
    return TrackCandidate(
        provider="ytdlp",
        provider_ref=provider_ref,
        title=title or "Unknown",
        artist=artist or "Unknown",
        # The performer and the album artist part ways on a compilation, so the
        # album artist travels separately rather than being read off `artist`.
        albumartist=effective_albumartist,
        is_compilation=effective_albumartist.strip().lower() in ("various artists", "various"),
        album=album or None,
        track_number=int(track_number) if track_number.isdigit() else None,
        disc_number=int(disc_number) if disc_number.isdigit() else None,
        duration_seconds=duration_seconds,
        mb_recording_id=recording_id or None,
        # Same lock the album-batch coordinator applies: keep the track anchored
        # to this album under the main discography artist. Without it, a track
        # whose MB credit is "Main feat. Guest" becomes the albumartist and the
        # album fragments into a separate featuring artist. The path segment can
        # also be a release id or local album id (album-page fallback), so only
        # store it when it's an MBID-shaped UUID.
        mb_release_group_id=(
            release_group_id
            if re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", release_group_id or "")
            else None
        ),
        album_locked=True,
    )


@router.get("/{artist_mbid}/{release_group_id}/source-preview", response_class=HTMLResponse)
async def discography_source_preview(
    request: Request,
    artist_mbid: str,
    release_group_id: str,
    title: str = "",
    artist: str = "",
    duration_seconds: str = "",
    row_id: str = "",
) -> HTMLResponse:
    """Score the YouTube source for one tracklist row *without* downloading it.

    Runs the same scorer the acquire-track auto-picker uses (yt_search_ranked is
    a superset pool of yt_search_best) and renders the winning candidate inline,
    so the user sees source quality before committing to a download.
    """
    from service.providers.ytdlp import yt_search_ranked

    dur_s = int(duration_seconds) if duration_seconds.isdigit() else None
    ranked = await asyncio.to_thread(
        yt_search_ranked,
        artist or "Unknown",
        title or "Unknown",
        dur_s,
        prefer_explicit=settings.prefer_explicit,
    )
    return templates.TemplateResponse(
        request, "partials/yt_source_preview.html",
        {"best": ranked[0] if ranked else None, "row_id": row_id},
    )


async def queue_release_track(
    session: AsyncSession,
    release_group_id: str,
    *,
    title: str,
    artist: str,
    albumartist: str = "",
    album: str = "",
    track_number: str = "",
    disc_number: str = "",
    duration_seconds: int | None = None,
    recording_id: str = "",
) -> tuple[str, TrackCandidate, str, bool]:
    """Pick a source for one track of a release and queue it.

    Returns (job_id, candidate, state, created). Raises 503 when the queue is down.
    """
    # Pre-search YouTube Music for the best-matching studio result, filtering
    # out live concerts, tributes, and covers.
    provider_ref, yt_score = await asyncio.to_thread(
        _yt_search_best,
        artist or "Unknown",
        title or "Unknown",
        duration_seconds,
    )

    candidate = _single_track_candidate(
        release_group_id, provider_ref,
        title=title, artist=artist, albumartist=albumartist, album=album,
        track_number=track_number, disc_number=disc_number,
        duration_seconds=duration_seconds, recording_id=recording_id,
    )
    query = f"{artist} – {title}"

    # No candidate scored above the confidence floor — park it for review.
    if yt_score < 0.35:
        job_id, created = await _create_ghost_review_job(
            session, candidate, provider_ref, yt_score, query=query
        )
        return job_id, candidate, "needs_review", created

    job_id, created = await queue_candidate(session, candidate, query=query)
    row = await session.get(AcquisitionJobRow, job_id)
    return job_id, candidate, row.state if row else "queued", created


@router.post("/{artist_mbid}/{release_group_id}/acquire-track", response_class=HTMLResponse)
async def discography_acquire_single_track(
    request: Request,
    artist_mbid: str,
    release_group_id: str,
    recording_id: str = Form(""),
    title: str = Form(""),
    artist: str = Form(""),
    albumartist: str = Form(""),
    album: str = Form(""),
    track_number: str = Form(""),
    disc_number: str = Form(""),
    duration_seconds: str = Form(""),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Queue acquisition of a single track from the discography tracklist."""
    job_id, candidate, state, created = await queue_release_track(
        session, release_group_id,
        title=title, artist=artist, albumartist=albumartist, album=album,
        track_number=track_number, disc_number=disc_number,
        duration_seconds=int(duration_seconds) if duration_seconds.isdigit() else None,
        recording_id=recording_id,
    )
    return _acquisition_receipt(
        request,
        job_id=job_id,
        title=candidate.title,
        artist=candidate.artist,
        state=state,
        created=created,
    )


async def queue_release(
    session: AsyncSession,
    release_group_id: str,
    *,
    artist: str,
    album_title: str,
) -> tuple[str, bool, bool]:
    """Queue a coordinated download of a whole release: (album_job_id, created, failed).

    ``failed`` means the queue was unreachable; the row is kept so it can be retried.
    """
    from service.acquisition.album_pipeline import create_or_get_active_album_job
    from service.core.models import AlbumCandidate

    # Create the coordinator row before Redis sees its ID. The Jobs page can
    # now acknowledge the album even while the worker is fetching its tracklist.
    album_candidate = AlbumCandidate(
        provider="ytdlp",
        provider_ref=f"mbid:{release_group_id}",
        album_title=album_title,
        album_artist=artist or "Unknown",
        tracks=[],
    )
    album_job_id, created = await create_or_get_active_album_job(
        session,
        provider_name="ytdlp",
        album_ref=f"mbid:{release_group_id}",
        album_candidate=album_candidate,
        query=f"{artist} — {album_title or 'album'}",
    )
    await session.commit()

    failed = False
    if created:
        try:
            async with arq_pool() as redis:
                await enqueue_album_from_mb(
                    redis, album_job_id,
                    release_group_id=release_group_id,
                    artist_name=artist or "Unknown",
                    job_key_prefix="album_mb",
                )
        except Exception as exc:
            logger.error("Discography acquire failed: %s", exc)
            row = await session.get(AlbumAcquisitionJob, album_job_id)
            if row is not None:
                row.state = "failed"
                row.updated_at = datetime.now(UTC).replace(tzinfo=None)
                await session.commit()
            failed = True

    return album_job_id, created, failed


@router.post("/{artist_mbid}/{release_group_id}/acquire", response_class=HTMLResponse)
async def discography_acquire_album(
    request: Request,
    artist_mbid: str,
    release_group_id: str,
    artist: str = Form(""),
    album_title: str = Form(""),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Queue a coordinated album acquisition via the acquire_album_from_mb job.

    All tracks get the album metadata locked into their candidate so they land
    in the correct folder regardless of which MB release shows first in search.
    """
    album_job_id, _created, failed = await queue_release(
        session, release_group_id, artist=artist, album_title=album_title
    )

    return _acquisition_batch_receipt(
        request,
        batch_id=album_job_id,
        title=album_title or f"{artist or 'Unknown artist'} album",
        queued_count=0 if failed else 1,
        failed_count=1 if failed else 0,
        jobs_anchor=f"album-{album_job_id}",
        unit="album",
        retry_url="/discography/retry-albums" if failed else None,
        retry_ids=[album_job_id] if failed else None,
        failed_items=([
            {
                "id": album_job_id,
                "title": album_title or "Album",
                "artist": artist or "Unknown artist",
            }
        ] if failed else None),
    )


@router.get("/album-status/{album_job_id}", response_class=HTMLResponse)
async def discography_album_status(
    request: Request,
    album_job_id: str,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Polling endpoint: returns a status badge for an in-progress album acquisition."""

    album = await session.get(AlbumAcquisitionJob, album_job_id)
    if album is None:
        return _error_badge("Not found", level="fail")

    # Count child track jobs
    child_counts = (await session.execute(
        select(AcquisitionJobRow.state, func.count(AcquisitionJobRow.id))
        .where(AcquisitionJobRow.album_job_id == album_job_id)
        .group_by(AcquisitionJobRow.state)
    )).all()
    counts: dict[str, int] = {state: cnt for state, cnt in child_counts}
    total = sum(counts.values())
    review = counts.get("needs_review", 0)
    done = counts.get("done", 0)
    active = total - review - done - counts.get("failed", 0) - counts.get("cancelled", 0)

    if album.state in ("failed", "cancelled"):
        return _error_badge("Failed", level="fail")

    if review > 0 or done > 0:
        # Terminal or near-terminal: stop polling by not including hx-trigger
        parts = []
        if done:
            parts.append(f"{done} placed")
        if review:
            parts.append(f'<a href="/jobs">{review} to review</a>')
        if active:
            parts.append(f"{active} in progress")
        label = " · ".join(parts)
        badge = "badge-done" if not review and not active else "badge-busy"
        return HTMLResponse(f'<span class="badge {badge}">{label}</span>')

    # Still running: keep polling
    if active:
        label = f"Downloading ({active}/{total or '…'})"
    else:
        label = "Queued…"
    return HTMLResponse(
        f'<span id="disco-status-{album_job_id}"'
        f' hx-get="/discography/album-status/{album_job_id}"'
        f' hx-trigger="every 5s"'
        f' hx-swap="outerHTML"'
        f' class="badge badge-queued">{label}</span>'
    )


# What an artist's releases are divided into, in this order. The first with anything in it
# is what the page opens on, so that is the studio albums whenever there are any.
RELEASE_KINDS = (
    ("album", "Albums"),
    ("ep", "EPs"),
    ("single", "Singles"),
    ("live", "Live"),
    ("compilation", "Compilations"),
    ("soundtrack", "Soundtracks"),
    ("other", "Other"),
    ("unofficial", "Unofficial"),
)
_KIND_OF_TYPE = {
    "Album": "album", "EP": "ep", "Single": "single", "Live": "live",
    "Compilation": "compilation", "Soundtrack": "soundtrack",
}


async def _artist_releases(artist_mbid: str, wait: float) -> tuple[str, list[MBReleaseGroup], bool]:
    """(name, releases, complete). Incomplete when the official albums are in but the rest
    is still being fetched; raises StillLookingUpError when nothing is worth showing yet."""
    try:
        name, releases = await cached_lookup(get_artist_release_groups, artist_mbid, wait=wait)
        return name, releases, True
    except StillLookingUpError:
        early = get_early_release_groups(artist_mbid, settings.cache_dir)
        if early is None:
            raise
        return *early, False


async def _release_entries(
    session: AsyncSession, artist_mbid: str, wait: float = FIRST_LOOKUP_WAIT
) -> tuple[str, list[dict], bool]:
    """(artist name, releases oldest first, complete), each release with what we have of it.

    Ownership is anchored on release-group ID when the local Album row has one, falling
    back to title similarity.
    """
    artist_name, release_groups, complete = await _artist_releases(artist_mbid, wait)
    local_artist = await find_local_artist(session, artist_name, artist_mbid)
    matches = match_releases(release_groups, await owned_albums(session, local_artist))
    requests = await album_requests(session, [rg.release_group_id for rg in release_groups])

    entries = []
    for rg in release_groups:
        local = matches.get(rg.release_group_id)
        owned_tracks = len(local.tracks) if local else 0
        status = status_json(requests.get(rg.release_group_id), owned_tracks)
        entries.append({
            "release_group_id": rg.release_group_id,
            "title": rg.title,
            "year": rg.year,
            "release_type": rg.release_type,
            "kind": _KIND_OF_TYPE.get(rg.release_type, "other") if rg.official else "unofficial",
            "state": status["state"],
            "owned_track_count": owned_tracks,
            # Owned releases show local art instead of asking Cover Art Archive.
            "cover_track_id": local.cover_track_id if local else None,
        })
    return artist_name, entries, complete


def _group_editions(entries: list[dict]) -> list[dict]:
    """"Nevermind (Deluxe Edition)" goes under "Nevermind": each entry gets the list of
    its other ``editions``. Only a title that says it is an edition is moved, because an
    artist can have three different albums with the very same name."""
    originals: dict[tuple[str, str], dict] = {}
    for entry in entries:
        key = (entry["kind"], normalize(entry["title"]))
        originals.setdefault(key, entry)
        entry["editions"] = []
    result = []
    for entry in entries:
        base = normalize_album_for_grouping(entry["title"])
        original = originals.get((entry["kind"], base))
        if base != normalize(entry["title"]) and original is not None and original is not entry:
            original["editions"].append(entry)
        else:
            result.append(entry)
    return result


@router.post("/{artist_mbid}/acquire-selected", response_class=HTMLResponse)
async def discography_acquire_selected(
    request: Request,
    artist_mbid: str,
    release_group_ids: list[str] = Form([]),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Queue the releases that were selected on the page, except those we have.

    Needs no local Artist row: it works before anything by the artist is owned.
    """
    try:
        artist_name, entries, _ = await _release_entries(session, artist_mbid)
    except StillLookingUpError:
        return _error_badge("MusicBrainz is slow to answer. Try again in a moment.")

    wanted = set(release_group_ids)
    release_entries = [r for r in entries if r["release_group_id"] in wanted]
    if not release_entries:
        return _error_badge("Nothing was selected")

    unowned = [r for r in release_entries if not r["owned_track_count"]]
    if not unowned:
        return HTMLResponse('<span class="badge badge-done">Everything selected is already in your library</span>')

    from service.acquisition.album_pipeline import create_or_get_active_album_job
    from service.core.models import AlbumCandidate

    batches: list[tuple[str, dict[str, object], bool]] = []
    for release in unowned:
        candidate = AlbumCandidate(
            provider="ytdlp",
            provider_ref=f"mbid:{release['release_group_id']}",
            album_title=str(release["title"]),
            album_artist=artist_name,
            tracks=[],
        )
        album_job_id, created = await create_or_get_active_album_job(
            session,
            provider_name="ytdlp",
            album_ref=candidate.provider_ref,
            album_candidate=candidate,
            query=f"{artist_name} — {candidate.album_title}",
        )
        batches.append((album_job_id, release, created))
    await session.commit()

    queued_ids = {album_job_id for album_job_id, _release, created in batches if not created}
    failed_ids: list[str] = []
    try:
        async with arq_pool() as redis:
            for album_job_id, release, created in batches:
                if not created:
                    continue
                try:
                    await enqueue_album_from_mb(
                        redis,
                        album_job_id,
                        release_group_id=str(release["release_group_id"]),
                        artist_name=artist_name,
                    )
                    queued_ids.add(album_job_id)
                except Exception:
                    failed_ids.append(album_job_id)
    except Exception:
        failed_ids.extend(
            album_job_id for album_job_id, _release, created in batches
            if created
            and album_job_id not in queued_ids and album_job_id not in failed_ids
        )

    if failed_ids:
        now = datetime.now(UTC).replace(tzinfo=None)
        failed_rows = (await session.execute(
            select(AlbumAcquisitionJob).where(AlbumAcquisitionJob.id.in_(failed_ids))
        )).scalars().all()
        for row in failed_rows:
            row.state = "failed"
            row.updated_at = now
        await session.commit()

    first_id = batches[0][0]
    return _acquisition_batch_receipt(
        request,
        batch_id=first_id,
        title=f"{artist_name} discography",
        queued_count=len(queued_ids),
        owned_count=len(release_entries) - len(unowned),
        failed_count=len(failed_ids),
        jobs_anchor=f"album-{first_id}",
        unit="release",
        retry_url="/discography/retry-albums" if failed_ids else None,
        retry_ids=failed_ids,
        failed_items=[
            {
                "id": album_job_id,
                "title": str(release["title"]),
                "artist": artist_name,
            }
            for album_job_id, release, _created in batches
            if album_job_id in failed_ids
        ],
    )


async def enqueue_albums_again(
    session: AsyncSession, rows: list[AlbumAcquisitionJob]
) -> list[str]:
    """Send failed album requests to the worker again. Returns those it could not."""
    queued_ids: set[str] = set()
    failed_ids: list[str] = []
    try:
        async with arq_pool() as redis:
            for row in rows:
                release_group_id = row.album_ref.removeprefix("mbid:")
                try:
                    await enqueue_album_from_mb(
                        redis,
                        row.id,
                        release_group_id=release_group_id,
                        artist_name=row.album_artist or "Unknown",
                        job_key_prefix=f"album_retry_{uuid.uuid4().hex[:8]}",
                    )
                    row.state = "queued"
                    row.updated_at = datetime.now(UTC).replace(tzinfo=None)
                    queued_ids.add(row.id)
                except Exception:
                    failed_ids.append(row.id)
    except Exception:
        failed_ids.extend(
            row.id for row in rows
            if row.id not in queued_ids and row.id not in failed_ids
        )
    await session.commit()
    return failed_ids


@router.post("/retry-albums", response_class=HTMLResponse)
async def discography_retry_albums(
    request: Request,
    batch_ids: list[str] = Form([]),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Retry album coordinators that failed before reaching the worker."""

    rows = (await session.execute(
        select(AlbumAcquisitionJob).where(
            AlbumAcquisitionJob.id.in_(batch_ids),
            AlbumAcquisitionJob.state == "failed",
        )
    )).scalars().all()
    if not rows:
        return _error_badge("No failed album batches to retry")

    failed_ids = await enqueue_albums_again(session, list(rows))

    first = rows[0]
    return _acquisition_batch_receipt(
        request,
        batch_id=first.id,
        title=(
            f"{first.album_artist} album batch"
            if len(rows) == 1
            else f"{first.album_artist or 'Artist'} discography"
        ),
        queued_count=len(rows) - len(failed_ids),
        failed_count=len(failed_ids),
        jobs_anchor=f"album-{first.id}",
        unit="release",
        retry_url="/discography/retry-albums" if failed_ids else None,
        retry_ids=failed_ids,
        failed_items=[
            {
                "id": row.id,
                "title": row.album_title or "Album",
                "artist": row.album_artist or "Unknown artist",
            }
            for row in rows
            if row.id in failed_ids
        ],
    )


@router.get("/by-name", response_class=HTMLResponse)
async def discography_by_name(request: Request, name: str) -> Response:
    """The page of an artist we only know the name of, such as a similar one."""
    if not name.strip():
        return RedirectResponse("/discography")
    return _artist_page(request, name.strip(), "/discography/by-name/releases?" + urlencode({"name": name.strip()}))


@router.get("/by-name/releases", response_class=HTMLResponse)
async def discography_by_name_releases(
    request: Request, name: str, session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    artist = await find_local_artist(session, name)
    if artist is not None and artist.musicbrainz_artist_id and normalize(artist.name) == normalize(name):
        return await discography_releases(request, artist.musicbrainz_artist_id, session=session)
    found = await asyncio.to_thread(search_artists, name, 8, settings.cache_dir)
    match = next((a for a in found if normalize(a.name) == normalize(name)), None)
    if match is None:
        return templates.TemplateResponse(
            request, "partials/discography_message.html",
            {
                "message": f"MusicBrainz didn't find an artist called “{name}”.",
                "action": ("Search for it", "/acquire?" + urlencode({"q": name})),
            },
        )
    return await discography_releases(request, match.artist_id, session=session)


@router.get("/{artist_mbid}", response_class=HTMLResponse)
async def discography_view(
    request: Request, artist_mbid: str, name: str = "", session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """An artist's own page. It opens at once; the releases follow (discography_releases)."""
    if not name:
        name = (await session.execute(
            select(Artist.name).where(Artist.musicbrainz_artist_id == artist_mbid).limit(1)
        )).scalar_one_or_none() or ""
    return _artist_page(request, name, f"/discography/{quote(artist_mbid, safe='')}/releases")


def _artist_page(request: Request, name: str, releases_url: str) -> HTMLResponse:
    return templates.TemplateResponse(
        request, "discography.html",
        {"active": "acquire", "artist_name": name, "releases_url": releases_url,
         "back_url": "/acquire"},
    )


@router.get("/{artist_mbid}/releases", response_class=HTMLResponse)
async def discography_releases(
    request: Request, artist_mbid: str, embed: bool = False,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Everything an artist has released. ``embed`` is for the artist's page in Library,
    which has said who it is about already."""
    url = f"/discography/{artist_mbid}/releases" + ("?embed=1" if embed else "")
    try:
        artist_name, entries, complete = await _release_entries(session, artist_mbid, wait=4.0)
    except StillLookingUpError:
        return templates.TemplateResponse(
            request, "partials/discography_message.html", {"looking": True, "retry_url": url}
        )
    if not entries and artist_name == "Unknown Artist":
        return templates.TemplateResponse(
            request, "partials/discography_message.html",
            {"message": "MusicBrainz can't be reached right now.", "retry_url": url},
        )

    releases = _group_editions(entries)
    counts = {kind: sum(1 for r in releases if r["kind"] == kind) for kind, _ in RELEASE_KINDS}
    local = await find_local_artist(session, artist_name, artist_mbid)
    return templates.TemplateResponse(
        request, "partials/discography_content.html",
        {
            "artist_name": artist_name,
            "artist_mbid": artist_mbid,
            "releases": releases,
            "kinds": [(kind, label, counts[kind]) for kind, label in RELEASE_KINDS if counts[kind]],
            "owned_count": sum(1 for r in entries if r["owned_track_count"]),
            "library_url": f"/library/artists/{local.id}" if local and not embed else None,
            "complete": complete,
            "url": url,
            "embed": embed,
        },
    )
