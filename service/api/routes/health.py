"""Library → Health: the checks, a page for each with its fixes, and the library's maintenance."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from service.acquisition import queue
from service.api.shared import NOT_STORED, _error_badge, _get_track_with_file, templates
from service.config import settings
from service.db.schema import Artist, Track, TrackFile
from service.db.session import get_session
from service.library import checks, loudness, maintenance
from service.library.writer import safe_trash
from service.library.writer import trash_empty_album_dir as _trash_empty_album_dir

logger = logging.getLogger(__name__)
router = APIRouter()

# The most a list shows. Its heading says so when there are more.
_LIST_MAX = 100
_LOUDNESS = ("replaygain", "replaygain-full")


async def _library_attention_counts(session: AsyncSession) -> dict[str, int]:
    """What every check found. Only the ``critical`` ones make it to the badge."""
    return await checks.counts(session)


def _attention_total(counts: dict[str, int]) -> int:
    """Issues and not what they found: "340 tracks" says nothing about how much there is to do."""
    return sum(1 for c in checks.CHECKS if c.group == "critical" and counts.get(c.key))


# (monotonic timestamp, total). Counting looks at every album and every file on disk,
# which is too much for every open tab to ask for every two minutes.
_attention_cache: tuple[float, int] | None = None
_ATTENTION_TTL_S = 300.0


def _attention_badge(total: int) -> str:
    # On the way to Health from the Library pages, and not in the navigation: a badge there
    # means that something is waiting for you.
    poll = 'hx-get="/nav/attention-count" hx-trigger="every 120s" hx-swap="outerHTML"'
    badge = f' class="tab__count tab__count--attention" aria-label="{total} critical"' if total else ""
    return f'<span id="nav-attention-badge"{badge} {poll}>{total or ""}</span>'


@router.get("/nav/attention-count", response_class=HTMLResponse)
async def nav_attention_count(
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """The number on the way to Health: what needs attention, not what could be better."""
    return HTMLResponse(_attention_badge(await _critical_count(session)))


@router.get("/library/health/brief", response_class=HTMLResponse)
async def library_health_brief(session: AsyncSession = Depends(get_session)) -> HTMLResponse:
    """The line under Health on the overview."""
    total = await _critical_count(session)
    if not total:
        return HTMLResponse("No critical issues")
    return HTMLResponse(f'<span class="text-warn">{total} critical issue{"" if total == 1 else "s"}</span>')


async def _critical_count(session: AsyncSession) -> int:
    global _attention_cache
    now = time.monotonic()
    if _attention_cache is not None and now - _attention_cache[0] < _ATTENTION_TTL_S:
        total = _attention_cache[1]
    else:
        total = _attention_total(await _library_attention_counts(session))
        _attention_cache = (now, total)
    return total


async def _health_ctx(session: AsyncSession) -> dict:
    """The page's findings: every check with its count, and what is running."""
    global _attention_cache

    counts = await _library_attention_counts(session)
    total = _attention_total(counts)
    _attention_cache = (time.monotonic(), total)
    queue_ok, worker_ok = await queue.queue_health()
    found = [{"check": c, "count": counts[c.key]} for c in checks.CHECKS if c.key in counts]
    return {
        "found": found,
        "wrong": [f for f in found if f["count"] and f["check"].group == "critical"],
        "better": checks.by_importance([f for f in found if f["count"] and f["check"].group == "optional"]),
        "passed": [f for f in found if not f["count"]],
        "critical": total,
        "optional": sum(1 for f in found if f["count"] and f["check"].group == "optional"),
        "queue_ok": queue_ok,
        "worker_ok": worker_ok,
        "running": [t for t in await maintenance.running() if t["task"].where.startswith("/library")],
    }


@router.get("/library/health", response_class=HTMLResponse)
async def library_health_page(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    return templates.TemplateResponse(
        request, "library_health.html",
        {"active": "library", **await _health_ctx(session)}, headers=NOT_STORED)


@router.get("/library/health/counts", response_class=HTMLResponse)
async def library_health_counts(
    request: Request,
    check: str = "",
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """The numbers again, each put in its place, after something was fixed. A check's own
    page asks for that check only."""
    ctx = await _health_ctx(session)
    if check:
        ctx["found"] = [f for f in ctx["found"] if f["check"].key == check]
    return HTMLResponse(
        templates.get_template("partials/health_counts.html").render({**ctx, "one": bool(check)}))


@router.get("/library/maintenance", response_class=HTMLResponse)
async def library_maintenance_page(request: Request) -> HTMLResponse:
    """What can be done to the library as a whole. What belongs to a check is on its page."""
    return templates.TemplateResponse(request, "library_maintenance.html", {
        "active": "library",
        "rescan": await maintenance.view("rescan"),
        "tempo": await maintenance.view("tempo"),
        "trash": await asyncio.to_thread(_trash_summary),
    }, headers=NOT_STORED)


@router.get("/library/maintenance/loudness", response_class=HTMLResponse)
async def library_loudness_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "library_loudness.html", {
        "active": "library", "tasks": [await maintenance.view(key) for key in _LOUDNESS]}, headers=NOT_STORED)


@router.get("/library/maintenance/loudness/coverage", response_class=HTMLResponse)
async def loudness_coverage(request: Request, session: AsyncSession = Depends(get_session)) -> HTMLResponse:
    """How many tracks are measured. Asked for after the page, because the first time every
    file is read; it asks again until all of them are."""
    status, active = await _loudness_status()
    paths = list((await session.execute(select(TrackFile.path))).scalars())
    counted = None if active else await asyncio.to_thread(loudness.coverage, paths)
    return templates.TemplateResponse(request, "partials/loudness_coverage.html", {
        "status": status, "active": active, "counted": counted}, headers=NOT_STORED)


async def _loudness_status() -> tuple[str, bool]:
    """The latest of the two ways to measure, and whether one of them is going."""
    tasks = [await maintenance.view(key) for key in _LOUDNESS]
    for task in tasks:
        if task["active"]:
            return f"Measuring: {task['done']} of {task['total']}" if task["total"] else "Measuring…", True
    records = [r for r in map(maintenance.read, _LOUDNESS) if r.get("finished_at")]
    if not records:
        return "", False
    last = max(records, key=lambda r: r["finished_at"])
    return (f"Last run failed {maintenance.ago(last['finished_at'])}" if last.get("state") == "failed" else ""), False


def _trash_summary() -> str:
    from service.api.routes.library import trash_items, trash_size

    items = [item for group in trash_items() for item in group]
    return trash_size(items)


# ── Maintenance ──────────────────────────────────────────────────────────────


async def _task_row(request: Request, key: str, *, message: str = "", level: str = "") -> HTMLResponse:
    headers = {}
    if message:  # one line of plain ASCII, whatever an exception says
        headers["X-Feedback-Message"] = " ".join(message.split()).encode("ascii", "replace").decode()
    if level:
        headers["X-Feedback-Level"] = level
    return templates.TemplateResponse(
        request, "partials/maintenance_task.html", {"t": await maintenance.view(key)}, headers=headers)


@router.get("/library/health/tasks/{key}", response_class=HTMLResponse)
async def maintenance_task(request: Request, key: str) -> HTMLResponse:
    """One task's row; it asks for itself while the task is going."""
    if key not in maintenance.TASKS:
        raise HTTPException(404)
    response = await _task_row(request, key)
    if maintenance.read(key).get("state") not in maintenance.ACTIVE:
        response.headers["HX-Trigger"] = "healthChanged"  # it just ended: count again
    return response


async def _update_own_ytdlp() -> None:
    """The web app searches with its own copy; the worker's is the one that is reported."""
    from service.providers import ytdlp_update

    try:
        await asyncio.to_thread(ytdlp_update.update)
    except Exception as exc:
        logger.warning("yt-dlp update in the web app failed: %s", exc)


@router.post("/library/health/tasks/{key}", response_class=HTMLResponse)
async def start_maintenance_task(
    request: Request,
    key: str,
    background: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    if key not in maintenance.TASKS:
        raise HTTPException(404)
    title = maintenance.TASKS[key].title
    if key == "rescan":
        from service.api.routes.library import rescan_library

        try:
            summary = await rescan_library(session)
        except Exception as exc:
            return await _task_row(request, key, message=f"Rescan failed: {exc}", level="error")
        return await _task_row(request, key, message=f"Rescan finished: {summary}")
    try:
        started = await maintenance.enqueue(key)
    except Exception as exc:
        logger.warning("maintenance task %s not queued: %s", key, exc)
        return await _task_row(request, key, message="Could not reach the job queue. See Settings, Server.", level="error")
    if key == "ytdlp" and started:
        background.add_task(_update_own_ytdlp)
    response = await _task_row(
        request, key, message=f"{title}: started." if started else f"{title}: already running.")
    response.background = background
    return response


# ── Lists ────────────────────────────────────────────────────────────────────


def _track_rows(tracks: list[Track]) -> list[dict]:
    return [
        {
            "id": t.id,
            "title": t.title,
            "artist": t.artist.name if t.artist else "",
            "album": t.album.title if t.album else None,
            "bitrate_kbps": t.file.bitrate_kbps if t.file else None,
            "codec": t.file.codec if t.file else None,
            "quality_score": t.tag_quality_score,
            # Either reference is enough to get it again from where it came from.
            "provider_ref": (t.file.source_url or t.file.provider_ref) if t.file else None,
        }
        for t in tracks
    ]


async def _listed(session: AsyncSession, *conditions: object, order: object) -> tuple[list[dict], int]:
    """The first tracks that match, and how many there are."""
    from sqlalchemy import func

    total = (await session.execute(
        select(func.count(Track.id)).join(Track.file).where(*conditions)
    )).scalar_one()
    rows = (await session.execute(
        select(Track)
        .options(joinedload(Track.artist), joinedload(Track.album), joinedload(Track.file))
        .join(Track.file).join(Track.artist)
        .where(*conditions).order_by(order, Artist.name, Track.title).limit(_LIST_MAX)
    )).unique().scalars().all()
    return _track_rows(rows), total


@router.get("/library/health/dupes/list", response_class=HTMLResponse)
async def library_health_dupes(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """HTMX partial: duplicate tracks (same MB recording_id, multiple files)."""
    from collections import defaultdict

    dupe_rids = (await session.execute(checks.duplicate_recordings())).scalars().all()

    groups: list[dict] = []
    if dupe_rids:
        rows = (await session.execute(
            select(Track)
            .options(joinedload(Track.artist), joinedload(Track.album), joinedload(Track.file))
            .join(Track.file)
            .where(Track.musicbrainz_recording_id.in_(dupe_rids))
            .order_by(Track.musicbrainz_recording_id, TrackFile.bitrate_kbps.desc().nulls_last())
        )).unique().scalars().all()

        by_rid: dict[str, list[Track]] = defaultdict(list)
        for t in rows:
            by_rid[t.musicbrainz_recording_id].append(t)  # type: ignore[index]

        for rid, tracks in by_rid.items():
            groups.append({
                "recording_id": rid,
                "title": tracks[0].title,
                "artist": tracks[0].artist.name,
                "tracks": [
                    {
                        "id": t.id,
                        "path": t.file.path if t.file else "",
                        "codec": t.file.codec if t.file else "",
                        "bitrate_kbps": t.file.bitrate_kbps if t.file else None,
                        "has_cover_art": bool(t.file.has_cover_art) if t.file else False,
                        "quality_score": t.tag_quality_score,
                    }
                    for t in tracks
                ],
            })

    return templates.TemplateResponse(
        request, "partials/health_dupes.html", {"groups": groups}
    )


@router.post("/library/health/dupes/keep-best", response_class=HTMLResponse)
async def dupes_keep_best(
    request: Request,
    recording_id: str = Form(...),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Keep the highest-bitrate copy; trash all lower-quality duplicates."""
    rows = (await session.execute(
        select(Track)
        .options(joinedload(Track.file))
        .join(Track.file)
        .where(Track.musicbrainz_recording_id == recording_id)
        .order_by(TrackFile.bitrate_kbps.desc().nulls_last(), Track.tag_quality_score.desc().nulls_last())
    )).unique().scalars().all()

    if len(rows) <= 1:
        return HTMLResponse("")  # nothing to do, remove the card

    for track in rows[1:]:  # keep rows[0], trash the rest
        if track.file:
            file_path = Path(track.file.path)
            album_dir = file_path.parent
            if file_path.exists():
                try:
                    safe_trash(file_path, settings.music_dir / ".trash")
                except Exception as exc:
                    logger.warning("Trash failed for %s: %s", file_path, exc)
            _trash_empty_album_dir(album_dir, settings.music_dir / ".trash")
            await session.delete(track.file)
        await session.delete(track)

    await session.commit()
    return HTMLResponse("")  # remove the group card on success


@router.get("/library/health/splits/list", response_class=HTMLResponse)
async def library_health_splits(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Albums in several folders because the artist's name varies."""
    return templates.TemplateResponse(
        request, "partials/health_splits.html", {"groups": await checks.split_albums(session)})


@router.get("/library/health/no-mbid/list", response_class=HTMLResponse)
async def library_health_no_mbid(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    tracks, total = await _listed(
        session, Track.musicbrainz_recording_id.is_(None), order=Track.tag_quality_score.asc().nulls_first())
    return templates.TemplateResponse(
        request, "partials/health_no_mbid.html", {"tracks": tracks, "total": total})


@router.get("/library/health/low-bitrate/list", response_class=HTMLResponse)
async def library_health_low_bitrate(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    tracks, total = await _listed(session, *checks.low_bitrate(), order=TrackFile.bitrate_kbps.asc())
    return templates.TemplateResponse(
        request, "partials/health_low_bitrate.html",
        {"tracks": tracks, "total": total, "min_bitrate_kbps": settings.min_bitrate_kbps})


@router.get("/library/health/low-quality/list", response_class=HTMLResponse)
async def library_health_low_quality(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    tracks, total = await _listed(session, *checks.low_quality(), order=Track.tag_quality_score.asc())
    return templates.TemplateResponse(
        request, "partials/health_low_quality.html", {"tracks": tracks, "total": total})


@router.get("/library/health/missing-files/list", response_class=HTMLResponse)
async def library_health_missing_files(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Tracks in the database whose file is gone from disk."""
    missing = await checks.tracks_missing_on_disk(session)
    return templates.TemplateResponse(
        request, "partials/health_missing_files.html",
        {"tracks": _track_rows(missing[:_LIST_MAX]), "total": len(missing)})


@router.get("/library/health/no-cover/list", response_class=HTMLResponse)
async def library_health_no_cover(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    albums = [album for album, _folder in await checks.albums_without_cover(session)]
    return templates.TemplateResponse(
        request, "partials/health_no_cover.html", {"albums": albums[:_LIST_MAX], "total": len(albums)})


@router.get("/library/health/no-lyrics/list", response_class=HTMLResponse)
async def library_health_no_lyrics(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    tracks = await checks.tracks_without_lyrics(session)
    return templates.TemplateResponse(
        request, "partials/health_no_lyrics.html",
        {"tracks": _track_rows(tracks[:_LIST_MAX]), "total": len(tracks)})


@router.get("/library/health/artist-credits/list", response_class=HTMLResponse)
async def library_health_artist_credits(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Tracks whose ARTIST tag names somebody else than the album artist."""
    mismatches = await checks.artist_credit_mismatches(session)
    tracks = [
        {
            "id": t.id,
            "title": t.title,
            "credit": t.artist_credit,
            "albumartist": t.artist.name if t.artist else "",
            "album": t.album.title if t.album else None,
        }
        for t in mismatches
    ]
    return templates.TemplateResponse(
        request, "partials/health_artist_credits.html", {"tracks": tracks})


async def _fix_artist_credit(session: AsyncSession, track: Track) -> str | None:
    """Set the file's ARTIST tag to the album artist. Returns an error or None.

    Writes ONLY the ARTIST tag (never ALBUMARTIST — album grouping is already
    correct for these tracks) and mirrors the change into Track.artist_credit.

    Two tags travel with it. MUSICBRAINZ_ARTISTID still names the performer we
    just wrote out, and Navidrome keys artist identity on the MBID as much as on
    the name — leaving it would re-split the artist this repair just merged. And
    the credit being replaced is preserved in ORIGINALARTIST, so the substitution
    is visible in the file and can be undone.
    """
    from service.library.tagger import write_tags as _write_tags

    if not track.file:
        return "no file"
    albumartist = track.artist.name if track.artist else None
    if not albumartist:
        return "no album artist"
    fp = Path(track.file.path)
    if not fp.exists():
        return "file missing on disk"
    replaced_credit = (track.artist_credit or "").strip()
    try:
        await asyncio.to_thread(
            _write_tags, fp,
            artist=albumartist,
            mb_artist_id=(track.artist.musicbrainz_artist_id if track.artist else None),
            original_artist=(
                replaced_credit if replaced_credit and replaced_credit != albumartist else None
            ),
        )
    except Exception as exc:  # mutagen failures are per-file, keep going
        return str(exc)
    track.artist_credit = albumartist
    track.updated_at = datetime.now(UTC).replace(tzinfo=None)
    try:
        track.file.file_mtime = fp.stat().st_mtime
    except OSError:
        pass
    return None


@router.post("/library/health/artist-credits/{internal_id}/fix", response_class=HTMLResponse)
async def fix_artist_credit(
    request: Request,
    internal_id: str,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """One-click: rewrite this track's ARTIST tag to the album artist."""
    track = await _get_track_with_file(session, internal_id)
    err = await _fix_artist_credit(session, track)
    if err:
        failed = _error_badge(f"{track.title}: {err}", level="fail")
        failed.headers["HX-Reswap"] = "none"  # the row stays: nothing was fixed
        return failed
    await session.commit()
    try:
        from service.navidrome.client import trigger_scan
        await trigger_scan()
    except Exception as exc:
        logger.debug("best-effort Navidrome scan trigger failed: %s", exc)
    return HTMLResponse("")  # row disappears from the list


@router.post("/library/health/artist-credits/fix-all", response_class=HTMLResponse)
async def fix_all_artist_credits(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Rewrite the ARTIST tag to the album artist for every mismatched track."""
    mismatches = await checks.artist_credit_mismatches(session)
    fixed, failed = 0, 0
    for t in mismatches:
        if await _fix_artist_credit(session, t) is None:
            fixed += 1
        else:
            failed += 1
    await session.commit()
    if fixed:
        try:
            from service.navidrome.client import trigger_scan
            await trigger_scan()
        except Exception as exc:
            logger.debug("best-effort Navidrome scan trigger failed: %s", exc)
    # Re-render the list (anything that failed stays visible)
    return await library_health_artist_credits(request, session)


@router.post("/library/health/reset-lyrics-misses", response_class=HTMLResponse)
async def reset_lyrics_misses(request: Request) -> HTMLResponse:
    """Delete cached LRCLIB miss markers so previously-missed tracks are retried.

    A miss marker (``\\x00MISS``) is written when LRCLIB has no lyrics for a track,
    so the next backfill skips re-hitting the API. Clearing them forces a fresh
    lookup — useful after LRCLIB gains new lyrics, or to recover from any markers
    written before transient errors were excluded from caching. Real lyric files
    are left untouched.
    """
    lyrics_cache = settings.cache_dir / "lyrics"
    cleared = 0
    try:
        def _purge() -> int:
            n = 0
            if not lyrics_cache.is_dir():
                return 0
            for p in lyrics_cache.glob("*.lrc"):
                try:
                    if p.read_text(encoding="utf-8") == "\x00MISS":
                        p.unlink()
                        n += 1
                except OSError:
                    continue
            return n
        cleared = await asyncio.to_thread(_purge)
    except Exception as exc:
        return _error_badge(f"Reset failed: {exc}")
    return HTMLResponse("", headers={
        "X-Feedback-Message": f"{cleared} track{'' if cleared == 1 else 's'} will be looked up again."})


# Last: the addresses above are not checks.
@router.get("/library/health/{key}", response_class=HTMLResponse)
async def library_health_check(request: Request, key: str) -> HTMLResponse:
    """One check: why it matters, what helps, and the list of what it found."""
    if key not in checks.CHECKS_BY_KEY:
        raise HTTPException(404)
    check = checks.CHECKS_BY_KEY[key]
    return templates.TemplateResponse(request, "library_check.html", {
        "active": "library", "check": check,
        "tasks": [await maintenance.view(task) for task in check.tasks],
        "min_bitrate_kbps": settings.min_bitrate_kbps,
    }, headers=NOT_STORED)
