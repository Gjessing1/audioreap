"""Acquisition job queue: status, review workflow, approval, source replacement."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import ColumnElement, func, select
from sqlalchemy import delete as sa_delete
from sqlalchemy.ext.asyncio import AsyncSession

from service.acquisition.album_status import STALLED_AFTER
from service.acquisition.queue import arq_pool, drop_queued, enqueue_acquire_track
from service.api.comparison import compare_recordings, format_length
from service.api.review_reasons import explain
from service.api.routes.artwork import _fetch_user_art
from service.api.routes.discography import enqueue_albums_again
from service.api.shared import (
    _COMPLETED_STATES,
    _JOBS_COMPLETED_PAGE,
    _do_scans,
    _etag_matches,
    _mb_recording_search,
    _resize_cover,
    _thumb_etag,
    _thumb_headers,
    templates,
)
from service.config import settings
from service.core.job_model import job_row_to_model as _job_to_model
from service.core.models import AcquisitionJob, TrackCandidate
from service.db.schema import (
    AcquisitionJobRow,
    Album,
    AlbumAcquisitionJob,
    Artist,
    PlaylistImport,
    ReplacementRequest,
    Track,
)
from service.db.session import get_session
from service.library import visibility
from service.library.replacements import from_player, list_requests
from service.library.tagger import read_mb_release_id as _read_mb_release_id
from service.library.writer import atomic_place, safe_trash

logger = logging.getLogger(__name__)
router = APIRouter()

_REJECTION_META_KEY = "_audioreap_rejection"

# The review form's fields. Only the ones a request carries are overrides: a field
# that is present but empty clears the tag, one that is absent keeps what was staged.
_REVIEW_FIELDS = ("title", "artist", "album", "year", "track_number", "mb_recording_id", "genre")


def _grouped_jobs(rows: list[AcquisitionJobRow]) -> dict[str, object]:
    """Split job rows by where they are in their life."""
    review, active, failed, completed = [], [], [], []
    for r in rows:
        j = _job_to_model(r)
        if r.state == "needs_review":
            review.append(j)
        elif r.state == "failed":
            failed.append(j)
        elif r.state in ("done", "cancelled"):
            completed.append(j)
        else:
            active.append(j)
    return {
        "review": review,
        # Keyed "active_jobs" (not "active") so it doesn't shadow the nav-highlight
        # key when jobs_page renders {"active": "jobs", **ctx}.
        "active_jobs": active,
        "failed_jobs": failed,
        "completed": completed,
        "completed_has_more": False,
        "completed_next_offset": 0,
    }


_QUEUE_VIEWS = ("review", "active", "failed", "completed")
_ORIGINS = ("all", "web", "jellysonic")


def _state_view(state: str) -> str:
    """Which queue view a job state belongs to."""
    if state == "needs_review":
        return "review"
    if state == "failed":
        return "failed"
    return "completed" if state in ("done", "cancelled") else "active"


def _queue_counts(rows: list[tuple[str, int]]) -> dict[str, int]:
    """Fold raw state counts into the queue's user-facing views."""
    counts = dict.fromkeys(_QUEUE_VIEWS, 0)
    for state, count in rows:
        counts[_state_view(state)] += count
    return counts


def _jobs_view(requested: str | None, counts: dict[str, int]) -> str:
    """Validate an explicit view or choose the highest-value non-empty queue."""
    if requested in counts:
        return requested
    for view in _QUEUE_VIEWS:
        if counts.get(view):
            return view
    return "review"


def _jobs_origin(view: str | None, origin: str | None) -> tuple[str | None, str]:
    """(view, origin) as asked for. Where a job was requested is a filter on every
    view; ``view=jellysonic`` is how it was linked to when it was a view of its own,
    and notifications already on a phone still point there."""
    if view == "jellysonic":
        return "review", "jellysonic"
    return view, origin if origin in _ORIGINS else "all"


def _origin_filter(origin: str) -> list[ColumnElement[bool]]:
    if origin == "jellysonic":
        return [from_player()]
    return [~from_player()] if origin == "web" else []


def _list_query(view: str, origin: str) -> str:
    """The query string that brings this same list back."""
    params = {"view": view}
    if origin != "all":
        params["origin"] = origin
    return urlencode(params)


def _row_resolved_meta(row: AcquisitionJobRow) -> dict:
    """Parsed resolved_metadata_json, or {} when absent/corrupt."""
    if not row.resolved_metadata_json:
        return {}
    try:
        return json.loads(row.resolved_metadata_json)
    except Exception as exc:
        logger.debug("corrupt resolved_metadata_json on job %s: %s", row.id, exc)
        return {}


def _rejection_record(row: AcquisitionJobRow) -> dict[str, str] | None:
    """Return the private trash recovery record stored with a rejected job."""
    record = _row_resolved_meta(row).get(_REJECTION_META_KEY)
    if not isinstance(record, dict):
        return None
    if not isinstance(record.get("trash_path"), str) or not isinstance(
        record.get("original_path"), str
    ):
        return None
    return record


def _path_under(path: Path, root: Path) -> bool:
    """Defend restore against corrupt/tampered path data in the job row."""
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except ValueError:
        return False


def _restore_available(row: AcquisitionJobRow) -> bool:
    record = _rejection_record(row)
    if not record:
        return False
    trash_path = Path(record["trash_path"])
    original_path = Path(record["original_path"])
    return (
        _path_under(trash_path, settings.staging_dir / ".trash")
        and _path_under(original_path, settings.staging_dir)
        and trash_path.exists()
    )


def _job_label(row: AcquisitionJobRow | None, job_id: str) -> str:
    if row is None:
        return job_id[:8]
    return _job_to_model(row).track_ref.title or row.query or job_id[:8]


def _reject_row(row: AcquisitionJobRow, *, bulk: bool = False) -> tuple[bool, bool]:
    """Reject one review row while retaining validated file recovery data."""
    meta = _row_resolved_meta(row)
    is_enrichment = bool(meta.get("is_enrichment"))
    restore_available = False

    if row.staging_path and not is_enrichment:
        original_path = Path(row.staging_path)
        if original_path.exists():
            trash_path = safe_trash(original_path, settings.staging_dir / ".trash")
            meta[_REJECTION_META_KEY] = {
                "trash_path": str(trash_path),
                "original_path": str(original_path),
                "rejected_at": datetime.now(UTC).isoformat(),
            }
            row.resolved_metadata_json = json.dumps(meta)
            restore_available = True

            parent = original_path.parent
            for _ in range(3):
                if parent == settings.staging_dir or not parent.exists():
                    break
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent

    row.state = "failed"
    row.failure_class = "permanent"
    row.error = "Rejected (bulk)" if bulk else "Rejected by user"
    row.staging_path = None
    row.updated_at = datetime.now(UTC).replace(tzinfo=None)
    return is_enrichment, restore_available


def _restore_rejected_row(row: AcquisitionJobRow) -> None:
    """Move a rejected staged file out of Trash and return the job to Review."""
    record = _rejection_record(row)
    if row.state != "failed" or not record:
        raise ValueError("This job no longer has a rejected file to restore")

    trash_path = Path(record["trash_path"])
    original_path = Path(record["original_path"])
    if not _path_under(trash_path, settings.staging_dir / ".trash"):
        raise ValueError("The stored Trash path is invalid")
    if not _path_under(original_path, settings.staging_dir):
        raise ValueError("The stored staging path is invalid")
    if not trash_path.exists():
        raise ValueError("The rejected file is no longer in Trash")
    if original_path.exists():
        raise ValueError("A file already exists at the original staging path")

    atomic_place(trash_path, original_path)
    sidecar = trash_path.parent / f"{trash_path.name}.restore_path"
    try:
        sidecar.unlink(missing_ok=True)
        trash_path.parent.rmdir()
    except OSError:
        pass

    meta = _row_resolved_meta(row)
    meta.pop(_REJECTION_META_KEY, None)
    row.resolved_metadata_json = json.dumps(meta) if meta else None
    row.staging_path = str(original_path)
    row.state = "needs_review"
    row.failure_class = None
    row.error = None
    row.updated_at = datetime.now(UTC).replace(tzinfo=None)


def _classify_review_confidence(row: AcquisitionJobRow, m: dict) -> tuple[str, str | None]:
    """Classify a needs_review job for the job-list confidence border.

    Returns (confidence, flag_reason) where confidence is one of:
      "flagged"  — force_staging_reason set or staging file missing (red border)
      "verified" — AcoustID-confirmed or text_search_similarity ≥ 0.90 (green)
      "probable" — no flags, but below the verified threshold (amber)
    flag_reason is the human-readable reason when flagged, else None.

    `mb_from_acoustid` is checked, not `mb_match_source == "acoustid"`: the latter
    is set only on Path B, and only when the fingerprint *rescued* a text match
    that scored below threshold. A Path A (locked-recording) job whose fingerprint
    confirmed the exact recording — the strongest evidence the pipeline can
    produce — keeps `mb_match_source == "locked_recording"`, so keying off the
    label alone graded the best matches amber and the weakest ones green.
    """
    has_staging = bool(row.staging_path and Path(row.staging_path).exists())
    if not has_staging:
        return "flagged", "Staging file missing — use Re-download"
    if m:
        if m.get("force_staging_reason"):
            return "flagged", m["force_staging_reason"]
        source = m.get("mb_match_source")
        if (
            m.get("mb_from_acoustid")
            or source == "acoustid"
            or (source == "text_search" and (m.get("text_search_similarity") or 0) >= 0.90)
        ):
            return "verified", None
    return "probable", None


def _review_reason(confidence: str, flag_reason: str | None, meta: dict) -> str:
    """One-line explanation shown before a review card is expanded."""
    changes = _enrichment_change_count(meta)
    if changes is not None:
        return f"Review {changes} suggested metadata field{'s' if changes != 1 else ''}"
    if flag_reason:
        return flag_reason
    if confidence == "verified":
        if meta.get("mb_from_acoustid") or meta.get("mb_match_source") == "acoustid":
            return "Ready to approve — audio fingerprint confirmed the match"
        return "Ready to approve — title and artist are a strong match"
    return "Confirm the metadata — this match is below the verified threshold"


def _enrichment_changes(meta: dict) -> list[dict[str, object]]:
    """The fields an enrichment suggestion would change, as they are and as they
    would become. The badge and the comparison are both drawn from this."""
    changes: list[dict[str, object]] = []
    for label, field in (("Title", "title"), ("Artist", "artist")):
        was = meta.get(f"current_{field}")
        if was and was != meta.get(field):
            changes.append({"label": label, "field": field, "was": was, "now": meta.get(field)})
    for label, field in (("Album", "album"), ("Year", "year"), ("Track", "track_number")):
        was = meta.get(f"current_{field}")
        if was is not None and was != meta.get(field):
            changes.append({"label": label, "field": field, "was": was, "now": meta.get(field)})
    recording = meta.get("mb_recording_id")
    if recording and meta.get("current_mb_recording_id") != recording:
        changes.append({
            "label": "Recording ID", "field": "mb_recording_id",
            "was": meta.get("current_mb_recording_id"), "now": recording,
        })
    return changes


def _enrichment_change_count(meta: dict) -> int | None:
    """How many fields an enrichment suggestion would change, or None if not
    an enrichment job."""
    return len(_enrichment_changes(meta)) if meta.get("is_enrichment") else None


def _match_status(
    confidence: str, flag_reason: str | None, meta: dict, *, staged: bool, delta: float | None = None
) -> dict[str, object]:
    """How well a track was identified, said once: the mark on its row and the status in
    its review are the same judgement.

    ``tone`` is one of the review confidences. ``short`` is for the row, ``lines`` for the
    review. ``percent`` is what the deciding signal scored (fingerprint similarity, or how
    alike title and artist are): a technical detail, never shown beside a warning.
    ``delta`` is how many seconds longer the file is than it should be.
    """
    source = meta.get("mb_match_source")
    fingerprint = bool(meta.get("mb_from_acoustid") or source == "acoustid")
    score = None
    if fingerprint:
        score = meta.get("acoustid_confidence")
    elif source == "text_search":
        score = meta.get("text_search_similarity")
    percent = round(score * 100) if isinstance(score, (int, float)) and score else None

    def status(tone: str, label: str, *lines: str, short: str = "") -> dict[str, object]:
        return {
            "tone": tone, "label": label, "short": short or label, "lines": list(lines),
            "percent": percent if tone != "flagged" else None,
        }

    if not staged:
        return status("flagged", "File missing", "Download it again, or replace the source.",
                      short="The file is missing")
    if meta.get("is_enrichment"):
        count = _enrichment_change_count(meta) or 0
        percent = None
        changes = f"{count} suggested change{'' if count == 1 else 's'}"
        if flag_reason:
            return status("flagged", "Suggested metadata", *(r.text for r in explain(flag_reason)), short=changes)
        return status("probable", "Suggested metadata",
                      f"Applying it changes {count} field{'' if count == 1 else 's'} in a file "
                      "that is already in your library.", short=changes)
    if flag_reason:
        reasons = explain(flag_reason, delta)
        return status(
            "flagged", reasons[0].label if len(reasons) == 1 else f"{len(reasons)} things to check",
            *(r.text for r in reasons), short=" · ".join(r.short for r in reasons))
    if fingerprint:
        return status("verified", "Fingerprint match", "The audio itself matches this recording.")
    if source == "manual":
        return status("verified", "Linked by you", "You chose this recording in MusicBrainz.")
    if source == "text_search":
        if confidence == "verified":
            return status("verified", "Strong match", "Title and artist match.")
        return status("probable", "Partial match", "Title and artist match only partly.")
    if source == "locked_recording":
        return status("probable", "Not confirmed", "The audio fingerprint did not confirm the recording.")
    return status("probable", "No match", "Not found in MusicBrainz.")


def _source_summary(row: AcquisitionJobRow, m: dict) -> dict | None:
    """Compact "what did we actually download" line for a review job card.

    Shows the raw source video title (decorations intact), channel, length, and
    version hint chips (live/clean/remix/…) so the user can spot a wrong-version
    pick from the list without opening the review card.
    """
    url = _source_link(row, m)
    title = (m.get("source_title") or "").strip()
    channel = (m.get("source_channel") or "").strip()
    duration = m.get("source_duration_seconds")
    # Legacy jobs may have only the original search entry. Use its *raw* video
    # title only when it refers to this source; candidate.title is normalized
    # metadata and an album coordinator's candidate describes the desired track.
    try:
        candidate = json.loads(row.candidate_json or "{}")
    except (ValueError, TypeError):
        candidate = {}
    if isinstance(candidate, dict) and candidate.get("provider_ref") == url:
        raw = candidate.get("raw_metadata")
        if isinstance(raw, dict):
            title = title or str(raw.get("title") or "").strip()
            channel = channel or str(raw.get("uploader") or raw.get("channel") or "").strip()
            duration = duration or raw.get("duration")
    if not title and not url:
        return None
    hints: list[dict[str, str]] = []
    if title:
        from service.providers.ytdlp import source_title_hints
        hints = source_title_hints(title)
    return {
        "url": url,
        "title": title,
        "channel": channel,
        "duration": format_length(duration),
        "seconds": duration if isinstance(duration, (int, float)) else None,
        "hints": hints,
    }


def _job_art(row: AcquisitionJobRow, meta: dict) -> str:
    """Thumbnail URL for a job under review. It changes when the picture can have,
    so the browser keeps its copy while the list refreshes."""
    try:
        stamp = int(Path(row.staging_path or "").stat().st_mtime) if row.staging_path else 0
    except OSError:
        stamp = 0
    version = f"{stamp}-{(meta.get('mb_release_id') or '')[:8]}"
    return f"/jobs/{row.id}/cover-art?size=128&v={version}"


def _album_ref_art(album_ref: str) -> str:
    """The cover of a requested album, or "" when it isn't one MusicBrainz knows."""
    release_group_id = album_ref.removeprefix("mbid:")
    return f"/images/albums/{release_group_id}" if album_ref.startswith("mbid:") else ""


def _row_art(row: AcquisitionJobRow) -> str:
    """Picture for a job that isn't under review: what is in the library, else the
    cover of the album it was asked for with, else the source's own picture."""
    if row.state == "done" and row.track_id:
        return f"/library/tracks/{row.track_id}/cover-art?size=96"
    try:
        candidate = json.loads(row.candidate_json or "{}")
    except ValueError:
        return ""
    if not isinstance(candidate, dict):
        return ""
    if candidate.get("mb_release_group_id"):
        return f"/images/albums/{candidate['mb_release_group_id']}"
    return str(candidate.get("thumbnail_url") or "")


def _downloaded_seconds(row: AcquisitionJobRow, meta: dict) -> float | None:
    """How long the downloaded file is. One answer for the warning, the comparison and the
    player: what a source says about itself can differ from what came down."""
    known = meta.get("file_duration_seconds")
    if not known and row.staging_path:   # downloaded before that was kept
        from service.library.tagger import read_tags

        tagged = read_tags(Path(row.staging_path))
        known = tagged.duration_seconds if tagged else None
    return known or meta.get("source_duration_seconds") or meta.get("duration_seconds")


def _comparison(
    row: AcquisitionJobRow, meta: dict, src: dict | None, seconds: float | None
) -> dict[str, Any] | None:
    """The review's comparison. A track asked for by its recording is compared with
    that; anything else with the recording it was matched to."""
    if meta.get("is_enrichment"):
        return None
    try:
        candidate = json.loads(row.candidate_json or "{}")
    except ValueError:
        candidate = {}
    asked = isinstance(candidate, dict) and bool(
        candidate.get("mb_recording_id") or candidate.get("album_locked")
    )
    wanted = candidate if asked else meta
    src = src or {}
    # The search result a track was picked from says how long the source is, not how long
    # the recording should be.
    expected = meta.get("expected_duration_seconds") or (wanted.get("duration_seconds") if asked else None)
    got = seconds or src.get("seconds")
    return {
        "wanted_label": "Requested" if asked else "Matched to",
        "delta": got - expected if got and expected else None,
        "lines": compare_recordings(
            title=wanted.get("title") or "",
            artist=wanted.get("artist") or "",
            seconds=expected,
            source_title=src.get("title") or "",
            source_channel=src.get("channel") or "",
            source_seconds=got,
        ),
    }


def _review_item(row: AcquisitionJobRow, meta: dict) -> dict[str, object]:
    """What a needs_review row shows. Everything that draws one uses this, so a row
    looks the same whether it came with the list or replaced itself."""
    confidence, flag_reason = _classify_review_confidence(row, meta)
    # "Staging file missing" is the classifier's own reason, not a staging flag.
    staged = bool(row.staging_path and Path(row.staging_path).exists())
    return {
        "confidence": confidence,
        "review_reason": _review_reason(confidence, flag_reason, meta),
        "enrich_changes": _enrichment_change_count(meta),
        "src": _source_summary(row, meta),
        "match": _match_status(confidence, flag_reason, meta, staged=staged),
        "art": _job_art(row, meta),
        "art_fallback": _row_art(row),
        "track_number": meta.get("track_number"),
    }


def _album_position(row: AcquisitionJobRow, meta: dict) -> dict:
    """Running jobs and older reviews can have their position only on the request."""
    disc = meta.get("disc_number")
    track = meta.get("track_number")
    if row.candidate_json and (not disc or not track):
        try:
            candidate = json.loads(row.candidate_json)
        except ValueError:
            candidate = None
        if isinstance(candidate, dict):
            disc = disc or candidate.get("disc_number")
            track = track or candidate.get("track_number")
    return {
        "disc_number": int(disc) if disc and str(disc).isdecimal() else 1,
        "track_number": int(track) if str(track).isdecimal() else None,
    }


def _album_discs(items: list[dict], *, review: bool = False) -> dict[int | None, list[dict]]:
    """Keep the usual list for a single disc. A later disc needs its label even
    when all the earlier tracks have already left this tab."""
    discs: dict[int, list[dict]] = {}
    for item in items:
        discs.setdefault(item["disc_number"] or 1, []).append(item)
    show_discs = any(disc > 1 for disc in discs)
    if show_discs or review:
        for tracks in discs.values():
            tracks.sort(key=lambda item: item["track_number"] or 999)
    return dict(sorted(discs.items())) if show_discs else {None: discs[1]}


async def _build_review_groups(
    session: AsyncSession,
    review_rows: list[AcquisitionJobRow],
    review_jobs: list[AcquisitionJob],
) -> tuple[list[dict], list[str]]:
    """Group review jobs: album batches together, solo jobs individually.

    Returns (review_groups, safe_ids) where safe_ids are jobs eligible for
    one-click approval (fingerprint or strong text match, no flags, staging file present).

    Each review_group item is either:
      {"type": "single", "job": AcquisitionJob, **_review_item}
      {"type": "album", "album_job_id": str, "label": str, "title": str, "artist": str,
       "art": str, "from_player": bool, "jobs": list, "parts": _parts(…), "clean_ids": list[str],
       "clean_count": int, "flagged_count": int, "total_count": int,
       "placement": _placement(…) or None when there is no private library}
    """
    # Fetch all album jobs in one query
    album_job_ids = {r.album_job_id for r in review_rows if r.album_job_id}
    albums: dict[str, AlbumAcquisitionJob] = {}
    if album_job_ids:
        albums = {aj.id: aj for aj in (await session.execute(
            select(AlbumAcquisitionJob).where(AlbumAcquisitionJob.id.in_(album_job_ids))
        )).scalars().all()}

    album_buckets: dict[str, list[dict]] = {}
    album_metas: dict[str, dict] = {}
    singles: list[dict] = []
    safe_ids: list[str] = []

    for r, j in zip(review_rows, review_jobs):
        meta = _row_resolved_meta(r)
        item = {"job": j, **_review_item(r, meta)}
        item["reason"] = item["review_reason"]
        item["is_flagged"] = item["confidence"] == "flagged"
        item["from_player"] = r.requested_by is not None

        # Safe = confident match + no flags + staging file present.
        # Only standalone (non-album-batch) jobs go into the "Approve N strong"
        # button. Album-batch jobs are approved with their album.
        if item["confidence"] == "verified" and not r.album_job_id:
            safe_ids.append(j.id)

        if r.album_job_id:
            item.update(_album_position(r, meta))
            album_buckets.setdefault(r.album_job_id, []).append(item)
            album_metas.setdefault(r.album_job_id, meta)
        else:
            singles.append({"type": "single", **item})

    # Put items requiring the most judgment first.
    def _item_rank(it: dict) -> int:
        return {"flagged": 0, "probable": 1}.get(it["confidence"], 2)

    singles.sort(key=_item_rank)
    groups: list[dict] = list(singles)
    for ajid, items in album_buckets.items():
        parts = []
        for disc, tracks in _album_discs(items, review=True).items():
            waiting = [item for item in tracks if item["is_flagged"]]
            parts.extend(_parts(tracks, waiting, disc))
        items = [item for part in parts for item in part["jobs"]]
        clean_ids = [it["job"].id for it in items if not it["is_flagged"]]
        album = albums.get(ajid)
        artist = (album.album_artist if album else None) or ""
        title = (album.album_title if album else None) or ""
        groups.append({
            "type": "album",
            "album_job_id": ajid,
            "label": " — ".join(p for p in (artist, title) if p) or ajid[:8],
            "title": title or items[0]["job"].track_ref.album or "Album",
            "artist": artist or items[0]["job"].track_ref.artist,
            # The album's own cover; what its tracks will be saved with when there is none.
            "art": (_album_ref_art(album.album_ref) if album else "") or items[0]["art"],
            "art_fallback": items[0]["art"],
            "from_player": bool(album and album.requested_by),
            "jobs": items,
            "parts": parts,
            "clean_ids": clean_ids,
            "clean_count": len(clean_ids),
            "flagged_count": len(items) - len(clean_ids),
            "total_count": len(items),
            # Who can see it is one decision for the whole album.
            "placement": await _placement(session, album_metas[ajid]) if visibility.enabled() else None,
            "priority": min((_item_rank(it) for it in items), default=2),
        })
    groups.sort(key=lambda group: _item_rank(group) if group["type"] == "single" else group["priority"])
    return groups, safe_ids


def _parts(items: list[dict], waiting: list[dict], disc: int | None = None) -> list[dict]:
    """A group's tracks in the two lists it is shown as: those somebody has to look at, and
    those its button approves. Track 8 before track 1 is then not a sorting mistake."""
    ready = [item for item in items if item not in waiting]
    return [
        {"key": key, "title": title, "jobs": found, "disc": disc}
        for key, title, found in (("waiting", "Needs review", waiting), ("ready", "Ready to approve", ready))
        if found
    ]


def _review_sections(groups: list[dict]) -> list[dict]:
    """Review groups as the list shows them: every album by itself, and the single
    tracks together where the most urgent of them would have been."""
    singles = [group for group in groups if group["type"] == "single"]
    sections: list[dict] = []
    for group in groups:
        if group["type"] == "album":
            sections.append(group)
        elif group is singles[0]:
            sections.append({
                "type": "singles",
                "jobs": singles,
                "total_count": len(singles),
                "flagged_count": sum(1 for item in singles if item["is_flagged"]),
                # Without an album's track list to go by, only a confirmed match is ready.
                "parts": _parts(singles, [item for item in singles if item["confidence"] != "verified"]),
            })
    return sections


async def _synthesize_review_meta(row: AcquisitionJobRow) -> dict:
    """Build resolved_metadata for staged items that pre-date Phase 13."""
    from service.core.models import TrackCandidate
    from service.library.tagger import primary_artist, read_tags
    from service.metadata.musicbrainz import VARIOUS_ARTISTS_NAME

    staging_path = Path(row.staging_path) if row.staging_path else None
    tagged = None
    if staging_path and staging_path.exists():
        tagged = await asyncio.to_thread(read_tags, staging_path)

    candidate: TrackCandidate | None = None
    if row.candidate_json:
        try:
            candidate = TrackCandidate.model_validate_json(row.candidate_json)
        except Exception as exc:
            logger.debug("unparseable candidate_json on job row: %s", exc)

    title = (tagged.title if tagged else None) or (candidate.title if candidate else None) or row.query or "Unknown"
    artist = (tagged.artist if tagged else None) or (candidate.artist if candidate else None) or "Unknown"
    album = (tagged.album if tagged else None) or (candidate.album if candidate else None)
    year = (tagged.year if tagged else None) or (candidate.year if candidate else None)
    track_number = (tagged.track_number if tagged else None) or (candidate.track_number if candidate else None)
    disc_number = (tagged.disc_number if tagged else None)
    duration = (tagged.duration_seconds if tagged else None) or (candidate.duration_seconds if candidate else None)
    ext = (staging_path.suffix.lstrip(".") if staging_path else None) or "ogg"

    mb_release_id: str | None = None
    if staging_path and staging_path.exists():
        mb_release_id = _read_mb_release_id(staging_path)

    genre = (tagged.genre if tagged else None) or None

    albumartist = (
        (tagged.albumartist if tagged else None)
        or (candidate.albumartist if candidate else None)
        or primary_artist(artist)
    )
    is_compilation = bool(album) and (
        (candidate.is_compilation if candidate else False)
        or albumartist.strip().lower() in ("various artists", "various")
    )
    if is_compilation:
        albumartist = VARIOUS_ARTISTS_NAME

    return {
        "title": title,
        "artist": artist,
        "albumartist": albumartist,
        # Pre-dates credit collapsing, so there is nothing it gave up.
        "original_artist": None,
        "album": album,
        "year": year,
        "original_year": None,
        "track_number": track_number,
        "disc_number": disc_number,
        "duration_seconds": duration,
        "ext": ext,
        "mb_recording_id": None,
        "mb_release_id": mb_release_id,
        "mb_artist_id": None,
        "mb_artist_sort": None,
        "acoustid_confidence": None,
        "mb_match_source": None,
        "is_compilation": is_compilation,
        "force_staging_reason": row.error,
        "quality_score": 0.0,
        "thumbnail_url": candidate.thumbnail_url if candidate else None,
        "genre": genre,
    }


def _failed_before_tracks() -> list[ColumnElement[bool]]:
    """Album requests that failed before they had any tracks. track_count is set
    together with the tracks: a "failed" album that has one is an album whose tracks
    were all rejected, which is nothing to retry."""
    return [
        AlbumAcquisitionJob.state == "failed",
        func.coalesce(AlbumAcquisitionJob.track_count, 0) == 0,
    ]


async def _albums_without_tracks(session: AsyncSession) -> list[AlbumAcquisitionJob]:
    """Album requests still waiting for their track list, and those that never got it.
    A queued one that is older than a day was lost, not slow."""
    since = datetime.now(UTC).replace(tzinfo=None) - STALLED_AFTER
    return list((await session.execute(
        select(AlbumAcquisitionJob)
        .where(
            func.coalesce(AlbumAcquisitionJob.track_count, 0) == 0,
            (AlbumAcquisitionJob.state == "failed")
            | (
                AlbumAcquisitionJob.state.in_(("queued", "running"))
                & (AlbumAcquisitionJob.updated_at >= since)
            ),
            ~select(AcquisitionJobRow.id)
            .where(AcquisitionJobRow.album_job_id == AlbumAcquisitionJob.id)
            .exists(),
        )
        .order_by(AlbumAcquisitionJob.created_at.desc())
        .limit(50)
    )).scalars().all())


async def _active_batches(
    session: AsyncSession, rows: list[AcquisitionJobRow]
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """(albums, playlists) that the running tracks belong to, with how far each has
    come. One where nothing runs has left the Active view."""
    album_ids = {r.album_job_id for r in rows if r.album_job_id}
    playlist_ids = {r.playlist_import_id for r in rows if r.playlist_import_id and not r.album_job_id}
    if not album_ids and not playlist_ids:
        return [], []

    async def counts_by(column: ColumnElement, ids: set[str]) -> dict[str, dict[str, int]]:
        found: dict[str, dict[str, int]] = {}
        for batch_id, state, count in (await session.execute(
            select(column, AcquisitionJobRow.state, func.count(AcquisitionJobRow.id))
            .where(column.in_(ids))
            .group_by(column, AcquisitionJobRow.state)
        )).all():
            found.setdefault(batch_id, dict.fromkeys(_QUEUE_VIEWS, 0))[_state_view(state)] += count
        return found

    def batch(batch_id: str, counts: dict[str, int], **extra: object) -> dict[str, object]:
        total = sum(counts.values())
        return {
            "id": batch_id, **counts, "total": total,
            "settled": total - counts["active"], **extra,
        }

    albums = {a.id: a for a in (await session.execute(
        select(AlbumAcquisitionJob).where(AlbumAcquisitionJob.id.in_(album_ids))
        .order_by(AlbumAcquisitionJob.created_at.desc())
    )).scalars().all()}
    playlists = {p.id: p for p in (await session.execute(
        select(PlaylistImport).where(PlaylistImport.id.in_(playlist_ids))
        .order_by(PlaylistImport.created_at.desc())
    )).scalars().all()}
    album_counts = await counts_by(AcquisitionJobRow.album_job_id, set(albums))
    playlist_counts = await counts_by(AcquisitionJobRow.playlist_import_id, set(playlists))
    return (
        [
            batch(
                a.id, album_counts[a.id],
                title=a.album_title or a.query or a.id[:8], artist=a.album_artist or "",
                art=_album_ref_art(a.album_ref),
            )
            for a in albums.values()
        ],
        [
            batch(p.id, playlist_counts[p.id], title=p.title or "Untitled Playlist",
                  artist="Playlist", art="")
            for p in playlists.values()
        ],
    )


async def _job_list_ctx(
    session: AsyncSession, requested_view: str | None = None, origin: str | None = None
) -> dict[str, object]:
    """Build one queue view, with counts for the others. ``origin`` narrows all of it
    to what was asked for here ("web") or in the player ("jellysonic")."""
    requested_view, origin = _jobs_origin(requested_view, origin)
    is_player = from_player()
    raw_counts = (await session.execute(
        select(AcquisitionJobRow.state, is_player, func.count(AcquisitionJobRow.id))
        .group_by(AcquisitionJobRow.state, is_player)
    )).all()
    counts_by_origin = {
        "web": _queue_counts([(state, n) for state, player, n in raw_counts if not player]),
        "jellysonic": _queue_counts([(state, n) for state, player, n in raw_counts if player]),
    }
    # Songs marked in the player to get another source wait for somebody just like a
    # finished download does.
    replacement_requests = [r for r in await list_requests(session) if r.job_state is None]
    counts_by_origin["jellysonic"]["review"] += len(replacement_requests)
    # An album request has no tracks until its track list is here: until then it is
    # one thing being worked on, or one thing that failed.
    pending_albums = await _albums_without_tracks(session)
    for album in pending_albums:
        counts_by_origin["jellysonic" if album.requested_by else "web"][
            "failed" if album.state == "failed" else "active"
        ] += 1
    counts_by_origin["all"] = {
        view: counts_by_origin["web"][view] + counts_by_origin["jellysonic"][view]
        for view in _QUEUE_VIEWS
    }
    queue_counts = counts_by_origin[origin]
    view = _jobs_view(requested_view, queue_counts)

    active_stmt = select(AcquisitionJobRow).where(*_origin_filter(origin))
    if view == "review":
        active_stmt = active_stmt.where(AcquisitionJobRow.state == "needs_review")
    elif view == "active":
        active_stmt = active_stmt.where(
            AcquisitionJobRow.state.notin_(_COMPLETED_STATES),
            AcquisitionJobRow.state != "needs_review",
        )
    else:
        active_stmt = active_stmt.where(AcquisitionJobRow.id.is_(None))
    active_rows = (await session.execute(
        active_stmt.order_by(AcquisitionJobRow.created_at.desc()).limit(200)
    )).scalars().all()

    completed_states: tuple[str, ...]
    if view == "failed":
        completed_states = ("failed",)
    elif view == "completed":
        completed_states = ("done", "cancelled")
    else:
        completed_states = ()
    completed_stmt = select(AcquisitionJobRow).where(AcquisitionJobRow.id.is_(None))
    if completed_states:
        completed_stmt = select(AcquisitionJobRow).where(
            AcquisitionJobRow.state.in_(completed_states), *_origin_filter(origin)
        )
    completed_rows = (await session.execute(
        completed_stmt.order_by(
            AcquisitionJobRow.created_at.desc(), AcquisitionJobRow.id.desc()
        ).limit(_JOBS_COMPLETED_PAGE + 1)
    )).scalars().all()
    has_more = len(completed_rows) > _JOBS_COMPLETED_PAGE
    page = list(completed_rows[:_JOBS_COMPLETED_PAGE])
    rows = list(active_rows) + page
    ctx = _grouped_jobs(rows)
    ctx["jobs_view"] = view
    ctx["jobs_origin"] = origin
    ctx["list_qs"] = _list_query(view, origin)
    ctx["queue_counts"] = queue_counts
    ctx["origin_counts"] = {name: counts_by_origin[name][view] for name in _ORIGINS}
    # No filter to show when everything was asked for in the same place.
    ctx["show_origins"] = origin != "all" or any(counts_by_origin["jellysonic"].values())
    ctx["replacement_requests"] = (
        replacement_requests if view == "review" and origin != "web" else []
    )
    ctx["completed_has_more"] = has_more
    ctx["completed_cursor_ts"] = page[-1].created_at.isoformat() if page else ""
    ctx["completed_cursor_id"] = page[-1].id if page else ""
    ctx["rejected_job_ids"] = {
        row.id for row in completed_rows if _restore_available(row)
    }

    # Build structured review groups (album batches + solo items)
    review_rows_only = [r for r in active_rows if r.state == "needs_review"]
    review_jobs_only: list[AcquisitionJob] = ctx["review"]  # type: ignore[assignment]
    review_groups, safe_ids = await _build_review_groups(session, review_rows_only, review_jobs_only)
    ctx["review_groups"] = review_groups
    ctx["review_sections"] = _review_sections(review_groups)
    ctx["safe_review_ids"] = safe_ids
    ctx["safe_review_count"] = len(safe_ids)
    ctx["has_active_jobs"] = bool(
        counts_by_origin["all"]["review"] or counts_by_origin["all"]["active"]
    )

    # What the running jobs are doing, in the list's summary line.
    active_state_rows = (await session.execute(
        select(AcquisitionJobRow.state, func.count(AcquisitionJobRow.id))
        .where(
            AcquisitionJobRow.state.notin_(_COMPLETED_STATES),
            AcquisitionJobRow.state != "needs_review",
            *_origin_filter(origin),
        )
        .group_by(AcquisitionJobRow.state)
    )).all()
    states = {state: count for state, count in active_state_rows}
    ctx["status_counts"] = {
        "downloading": states.pop("downloading", 0),
        "waiting": states.pop("waiting", 0),
        "queued": states.pop("queued", 0),
        "working": sum(states.values()),
    }

    ctx["album_batches"], ctx["playlist_batches"] = (
        await _active_batches(session, list(active_rows))
        if view == "active" else ([], [])
    )
    shown_albums = [
        album for album in pending_albums
        if view == ("failed" if album.state == "failed" else "active")
        and (origin == "all" or (origin == "jellysonic") == bool(album.requested_by))
    ]
    ctx["album_placeholders"] = [
        {
            "album_job_id": album.id,
            "title": album.album_title or album.query or album.id[:8],
            "artist": album.album_artist or "",
            "art": _album_ref_art(album.album_ref),
            "failed": album.state == "failed",
        }
        for album in shown_albums
    ]
    ctx["job_art"] = {
        r.id: _row_art(r) for r in rows if r.state != "needs_review"
    }

    # Running tracks belong under the album or playlist that asked for them, when
    # that has a heading of its own.
    headings = {batch["id"] for batch in [*ctx["album_batches"], *ctx["playlist_batches"]]}
    batch_of = {
        r.id: batch_id for r in active_rows
        for batch_id in [r.album_job_id or r.playlist_import_id] if batch_id in headings
    }
    batches: dict[str, list[dict]] = {batch_id: [] for batch_id in headings}
    for row, job in zip(active_rows, ctx["active_jobs"]):
        if row.id in batch_of:
            item = {"job": job}
            if row.album_job_id:
                item.update(_album_position(row, _row_resolved_meta(row)))
            batches[batch_of[row.id]].append(item)
    ctx["batch_jobs"] = {
        batch["id"]: _album_discs(batches[batch["id"]]) for batch in ctx["album_batches"]
    }
    for batch in ctx["playlist_batches"]:
        ctx["batch_jobs"][batch["id"]] = {None: batches[batch["id"]]}
    ctx["loose_jobs"] = [j for j in ctx["active_jobs"] if j.id not in batch_of]
    return ctx


@router.get("/jobs", response_class=HTMLResponse)
async def jobs_page(
    request: Request,
    view: str | None = Query(None),
    origin: str | None = Query(None),
    job: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    ctx = await _job_list_ctx(session, view, origin)
    # /jobs?job=<id> opens that track's review; one that is settled is just the list.
    row = await session.get(AcquisitionJobRow, job) if job else None
    open_job = row.id if row is not None and row.state == "needs_review" else ""
    return templates.TemplateResponse(
        request, "jobs.html", {"active": "jobs", "open_job": open_job, **ctx}
    )


@router.get("/jobs/list", response_class=HTMLResponse)
async def jobs_list_partial(
    request: Request,
    view: str | None = Query(None),
    origin: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    ctx = await _job_list_ctx(session, view, origin)
    resp = templates.TemplateResponse(request, "partials/job_list.html", ctx)
    if not ctx["has_active_jobs"]:
        resp.headers["HX-Trigger"] = "stopJobPoll"
    return resp


@router.delete("/jobs/replacement-requests/{request_id}", response_class=HTMLResponse)
async def dismiss_replacement_request(
    request: Request,
    request_id: str,
    view: str | None = Query("jellysonic"),
    origin: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """The track is fine as it is after all."""
    await session.execute(
        sa_delete(ReplacementRequest).where(ReplacementRequest.id == request_id)
    )
    await session.commit()
    return templates.TemplateResponse(
        request, "partials/job_list.html", await _job_list_ctx(session, view, origin)
    )


@router.get("/jobs/completed/more", response_class=HTMLResponse)
async def jobs_completed_more(
    request: Request,
    view: str = "completed",
    origin: str | None = None,
    after_ts: str = "",
    after_id: str = "",
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Return additional completed job cards, cursor-paginated by (created_at, id)."""
    from datetime import datetime as _dt
    states = ("failed",) if view == "failed" else ("done", "cancelled")
    _, origin = _jobs_origin(view, origin)
    stmt = (
        select(AcquisitionJobRow)
        .where(AcquisitionJobRow.state.in_(states), *_origin_filter(origin))
        .order_by(AcquisitionJobRow.created_at.desc(), AcquisitionJobRow.id.desc())
        .limit(_JOBS_COMPLETED_PAGE + 1)
    )
    if after_ts:
        try:
            cursor_dt = _dt.fromisoformat(after_ts)
            if after_id:
                stmt = stmt.where(
                    (AcquisitionJobRow.created_at < cursor_dt)
                    | ((AcquisitionJobRow.created_at == cursor_dt) & (AcquisitionJobRow.id < after_id))
                )
            else:
                stmt = stmt.where(AcquisitionJobRow.created_at < cursor_dt)
        except ValueError:
            pass
    rows = (await session.execute(stmt)).scalars().all()
    has_more = len(rows) > _JOBS_COMPLETED_PAGE
    page = list(rows[:_JOBS_COMPLETED_PAGE])
    jobs = [_job_to_model(r) for r in page]
    next_ts = page[-1].created_at.isoformat() if page else ""
    next_id = page[-1].id if page else ""
    return templates.TemplateResponse(
        request, "partials/jobs_completed_more.html",
        {"completed": jobs, "completed_has_more": has_more,
         "completed_cursor_ts": next_ts, "completed_cursor_id": next_id,
         "job_art": {row.id: _row_art(row) for row in page},
         "jobs_view": view, "list_qs": _list_query(view, origin),
         "rejected_job_ids": {row.id for row in page if _restore_available(row)}},
    )


@router.get("/jobs/status/{job_id}", response_class=HTMLResponse)
async def job_status_partial(
    request: Request,
    job_id: str,
    in_batch: bool = False,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    row = await session.get(AcquisitionJobRow, job_id)
    if row is None:
        raise HTTPException(404)
    ctx: dict[str, object] = {"job": _job_to_model(row), "art": _row_art(row), "in_batch": in_batch}
    if row.state == "needs_review":
        ctx.update(_review_item(row, _row_resolved_meta(row)))
    resp = templates.TemplateResponse(request, "partials/job_card.html", ctx)
    # Only active jobs self-poll this endpoint, so a non-active state here means the
    # job just transitioned. Tell the page to re-group it into the correct section
    # (Needs Review / Completed) immediately instead of waiting for the 12s poll.
    if row.state in ("needs_review", *_COMPLETED_STATES):
        resp.headers["HX-Trigger"] = "jobsChanged"
    return resp


async def retry_row(session: AsyncSession, row: AcquisitionJobRow) -> None:
    """Send a job back to the worker with its existing source. 503 if Redis is down."""
    if not row.candidate_json:
        raise HTTPException(400, "No candidate data")
    try:
        async with arq_pool() as redis:
            await enqueue_acquire_track(
                redis, row.id,
                provider_name=row.provider,
                provider_ref=row.provider_ref,
                candidate_json=row.candidate_json,
                unique_retry=True,
            )
        row.state = "queued"
        row.failure_class = None
        row.error = None
        # Stuck-job recovery judges by this; an old stamp would queue it a second time.
        row.updated_at = datetime.now(UTC).replace(tzinfo=None)
        await session.commit()
    except Exception as exc:
        raise HTTPException(503, str(exc)) from exc


async def cancel_row(session: AsyncSession, row: AcquisitionJobRow) -> None:
    """Cancel a job that has not finished. The worker drops it at its next step."""
    try:
        async with arq_pool() as redis:
            await drop_queued(redis, row.id)
    except Exception as exc:
        logger.debug("best-effort dequeue failed: %s", exc)

    row.state = "cancelled"
    row.error = "Cancelled by user"
    row.updated_at = datetime.now(UTC).replace(tzinfo=None)
    await session.commit()


async def reject_row(session: AsyncSession, row: AcquisitionJobRow) -> tuple[bool, bool]:
    """Move a staged download to Trash: (was an enrichment, can be restored)."""
    restore_available = False
    try:
        is_enrichment, restore_available = _reject_row(row)
        await session.commit()
    except Exception as exc:
        logger.error("Reject failed for %s: %s", row.id, exc)
        if restore_available:
            try:
                _restore_rejected_row(row)
            except Exception:
                logger.error("Compensating restore failed for %s", row.id, exc_info=True)
        await session.rollback()
        raise HTTPException(500, f"Could not reject the staged file: {exc}") from exc
    return is_enrichment, restore_available


async def restore_row(session: AsyncSession, row: AcquisitionJobRow) -> None:
    """Bring a rejected download back to review."""
    try:
        _restore_rejected_row(row)
        await session.commit()
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:
        logger.error("Restore failed for %s: %s", row.id, exc)
        raise HTTPException(500, f"Could not restore the staged file: {exc}") from exc


@router.post("/jobs/retry/{job_id}", response_class=HTMLResponse)
async def retry_job(
    request: Request,
    job_id: str,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    row = await session.get(AcquisitionJobRow, job_id)
    if row is None:
        raise HTTPException(404)
    await retry_row(session, row)
    return templates.TemplateResponse(
        request, "partials/job_card.html", {"job": _job_to_model(row)}
    )


@router.post("/jobs/cancel/{job_id}", response_class=HTMLResponse)
async def cancel_job(
    request: Request,
    job_id: str,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    row = await session.get(AcquisitionJobRow, job_id)
    if row is None:
        raise HTTPException(404)
    if row.state in _COMPLETED_STATES:
        return templates.TemplateResponse(
            request, "partials/job_card.html", {"job": _job_to_model(row)}
        )
    await cancel_row(session, row)

    # The card was self-polling from the Active section; tell the page to
    # re-group so it drops into Completed instead of lingering up top.
    resp = templates.TemplateResponse(
        request, "partials/job_card.html", {"job": _job_to_model(row)}
    )
    resp.headers["HX-Trigger"] = "jobsChanged"
    return resp


@router.get("/nav/review-count", response_class=HTMLResponse)
async def nav_review_count(
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Badge span for the nav bar: what is waiting for the user in Jobs → Review."""
    count = (
        await session.execute(
            select(func.count(AcquisitionJobRow.id))
            .where(AcquisitionJobRow.state == "needs_review")
        )
    ).scalar_one()
    count += sum(1 for r in await list_requests(session) if r.job_state is None)
    # One poll serves both Jobs badges: this span replaces the top nav's, and the
    # bottom tab bar's copy is swapped out-of-band (base.html) — no second poll.
    badge = ' class="nav-badge"' if count else ""
    text = count or ""
    return HTMLResponse(
        f'<span id="nav-review-badge"{badge} hx-get="/nav/review-count" hx-trigger="every 30s, jobsChanged from:body delay:1s" hx-swap="outerHTML">{text}</span>'
        f'<span id="tab-review-badge"{badge} hx-swap-oob="true">{text}</span>'
    )


@router.get("/jobs/{job_id}/review-card", response_class=HTMLResponse)
async def review_card(
    request: Request,
    job_id: str,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    row = await session.get(AcquisitionJobRow, job_id)
    if row is None or row.state != "needs_review":
        return _review_notice(request, job_id, "This track is no longer waiting for review.")

    if row.resolved_metadata_json:
        meta = json.loads(row.resolved_metadata_json)
    elif row.staging_path:
        meta = await _synthesize_review_meta(row)
        row.resolved_metadata_json = json.dumps(meta)
        row.state = "needs_review"
        row.updated_at = datetime.now(UTC).replace(tzinfo=None)
        await session.commit()
    else:
        raise HTTPException(400, "Job not reviewable")

    # Full context (source link/description, autocomplete lists, batch label,
    # consistency warnings) — same builder every other review-card render uses.
    ctx = await _review_card_ctx(request, session, job_id, row, meta)
    return templates.TemplateResponse(request, "partials/review_card.html", ctx)


async def _review_autocomplete_names(
    session: AsyncSession, meta: dict
) -> tuple[list[str], list[str], list[str]]:
    """Datalist options for the review form: (genres, artist names, album names).

    Album names are scoped to the card's albumartist/artist when that artist is
    already in the library, falling back to all album titles."""
    from sqlalchemy import distinct as _distinct

    genre_rows = (await session.execute(
        select(_distinct(Track.genre)).where(Track.genre.isnot(None)).order_by(Track.genre)
    )).scalars().all()
    genres = [g for g in genre_rows if g]

    artist_name_rows = (await session.execute(
        select(_distinct(Artist.name)).order_by(Artist.name)
    )).scalars().all()
    artist_names = [n for n in artist_name_rows if n]

    current_aa = (meta.get("albumartist") or meta.get("artist") or "").strip()
    if current_aa:
        scoped = (await session.execute(
            select(_distinct(Album.title))
            .join(Artist, Album.artist_id == Artist.id)
            .where(Artist.name == current_aa)
            .order_by(Album.title)
        )).scalars().all()
        album_names = [t for t in scoped if t] if scoped else []
    else:
        album_names = []
    if not album_names:
        all_albums = (await session.execute(
            select(_distinct(Album.title)).order_by(Album.title)
        )).scalars().all()
        album_names = [t for t in all_albums if t]
    return genres, artist_names, album_names


async def _album_batch_review_ctx(
    session: AsyncSession,
    job_id: str,
    row: AcquisitionJobRow,
    meta: dict,
    is_enrichment: bool,
) -> tuple[int | None, str | None, str | None]:
    """Album-batch extras for a review card:
    (expected track number from the original candidate, albumartist-consistency
    warning against sibling tracks still in review, batch label)."""
    if not row.album_job_id:
        return None, None, None

    candidate_track_number: int | None = None
    if row.candidate_json:
        try:
            from service.core.models import TrackCandidate as _TC
            candidate_track_number = _TC.model_validate_json(row.candidate_json).track_number
        except Exception as exc:
            logger.debug("candidate_json parse for track number failed: %s", exc)

    album_consistency_warning: str | None = None
    if not is_enrichment:
        siblings = (await session.execute(
            select(AcquisitionJobRow.resolved_metadata_json)
            .where(
                AcquisitionJobRow.album_job_id == row.album_job_id,
                AcquisitionJobRow.id != job_id,
                AcquisitionJobRow.state == "needs_review",
                AcquisitionJobRow.resolved_metadata_json.isnot(None),
            )
        )).scalars().all()
        this_aa = (meta.get("albumartist") or "").lower().strip()
        if this_aa and siblings:
            sibling_aas = set()
            for sib_json in siblings:
                try:
                    sib_meta = json.loads(sib_json)
                    sib_aa = (sib_meta.get("albumartist") or "").lower().strip()
                    if sib_aa:
                        sibling_aas.add(sib_aa)
                except Exception as exc:
                    logger.debug("sibling metadata parse failed: %s", exc)
            other_aas = sibling_aas - {this_aa}
            if other_aas:
                album_consistency_warning = (
                    f"Album artist mismatch: this track has \"{meta.get('albumartist')}\""
                    f" but {len(other_aas)} other track(s) in this batch differ."
                )

    album_batch_label: str | None = None
    from service.db.schema import AlbumAcquisitionJob as _AlbumJob
    album_job = await session.get(_AlbumJob, row.album_job_id)
    if album_job:
        parts = [p for p in [album_job.album_artist, album_job.album_title] if p]
        album_batch_label = " — ".join(parts) if parts else row.album_job_id[:8]

    return candidate_track_number, album_consistency_warning, album_batch_label


def _source_link(row: AcquisitionJobRow, meta: dict) -> str:
    """Link to the actual media the audio came from so the user can validate the
    pick at a glance (catches wrong-artist auto-picks). Prefer the canonical URL
    captured at fetch time; fall back to provider_ref when it's already a real URL
    (ghost/legacy rows) but never expose a bare `ytsearch1:` query."""
    from urllib.parse import urlsplit

    for value in (meta.get("source_url"), row.provider_ref):
        url = (value or "").strip()
        try:
            parsed = urlsplit(url)
            if parsed.scheme in ("http", "https") and parsed.hostname:
                return url
        except ValueError:
            continue
    return ""


def _from_review(request: Request) -> bool:
    """The request came from a track's review, not from its row in the list."""
    return request.headers.get("HX-Target", "").startswith("review-")


def _settled_response(
    job_id: str, message: str, *, state: str, open_next: bool = True, undo: str = ""
) -> HTMLResponse:
    """A track's review is over: say what happened, let the page move on to the next
    track, and have the list catch up. Header values are ASCII, so no titles."""
    headers = {
        "X-Feedback-Message": message,
        "HX-Trigger": json.dumps({"jobsChanged": {"jobId": job_id, "state": state}}),
        "HX-Trigger-After-Swap": json.dumps({
            "reviewSettled": {"jobId": job_id, "openNext": open_next}
        }),
    }
    if undo:
        headers["X-Feedback-Undo"] = undo
    return HTMLResponse("", headers=headers)


async def _review_card_ctx(
    request: Request,
    session: AsyncSession,
    job_id: str,
    row: AcquisitionJobRow,
    meta: dict,
    *,
    show_mb_search: bool = False,
) -> dict:
    """Build complete template context for review_card.html."""
    staging_exists = bool(row.staging_path and Path(row.staging_path).exists())
    is_enrichment = bool(meta.get("is_enrichment"))

    genres, artist_names, album_names = await _review_autocomplete_names(session, meta)
    candidate_track_number, album_consistency_warning, album_batch_label = (
        await _album_batch_review_ctx(session, job_id, row, meta, is_enrichment)
    )

    from service.library.tagger import parse_artists as _parse_artists
    parsed_artists = _parse_artists(meta.get("artist") or "")
    show_multi_artists = len(parsed_artists) > 1

    source_url = _source_link(row, meta)

    force_reason = meta.get("force_staging_reason") or ""
    show_src_panel = not is_enrichment and (
        (staging_exists and "title mismatch" in force_reason.lower())
        or (not staging_exists and "no confident" in force_reason.lower())
    )
    confidence, flag_reason = _classify_review_confidence(row, meta)
    seconds = await asyncio.to_thread(_downloaded_seconds, row, meta)
    comparison = _comparison(row, meta, _source_summary(row, meta), seconds)

    return {
        "job_id": job_id,
        "meta": meta,
        "query": row.query or "",
        "staging_exists": staging_exists,
        "genres": genres,
        "is_enrichment": is_enrichment,
        "album_consistency_warning": album_consistency_warning,
        "album_batch_label": album_batch_label,
        "parsed_artists": parsed_artists,
        "show_multi_artists": show_multi_artists,
        "show_mb_search": show_mb_search,
        "show_src_panel": show_src_panel,
        "source_url": source_url,
        "comparison": comparison,
        "length": format_length(seconds),
        "seconds": seconds or 0,
        "artist_names": artist_names,
        "album_names": album_names,
        "candidate_track_number": candidate_track_number,
        "changes": _enrichment_changes(meta) if is_enrichment else [],
        "confidence": confidence,
        "match": _match_status(confidence, flag_reason, meta, staged=staging_exists,
                               delta=comparison["delta"] if comparison else None),
        "art": f"/jobs/{job_id}/cover-art" if staging_exists else "",
        "art_fallback": _row_art(row) or meta.get("thumbnail_url") or "",
    }


async def _placement(session: AsyncSession, meta: dict) -> dict[str, object]:
    """Where a track with this metadata will be saved: the path, the album it joins,
    and which library that is in. Reads only."""
    from service.library.cohesion import find_canonical_album, stable_albumartist
    from service.library.layout import track_path
    from service.library.tagger import primary_artist

    artist = meta.get("artist") or "Unknown"
    album = str(meta.get("album") or "").strip() or None
    year = meta.get("year")
    albumartist = meta.get("albumartist") or primary_artist(artist)

    # Album cohesion: does this join an existing album, and will the albumartist be
    # normalised to a locally-established name?
    asked_album = album
    canonical_album: str | None = None
    normalised_aa: str | None = None
    if album:
        stable_aa = await stable_albumartist(session, albumartist, meta.get("mb_artist_id") or None)
        if stable_aa != albumartist:
            normalised_aa = stable_aa
        albumartist = stable_aa
        canonical = await find_canonical_album(
            session, album, albumartist, meta.get("mb_release_group_id") or None
        )
        if canonical is not None:
            canonical_album, albumartist, canonical_year, _ = canonical
            album = canonical_album
            if canonical_year is not None:
                year = canonical_year

    # Shared vs private library — the same decision place_approved_track makes.
    if meta.get("is_replacement") and meta.get("replace_path"):
        private, reason = visibility.is_private_path(Path(meta["replace_path"])), "replacement"
    else:
        private, reason = await visibility.resolve_placement(
            session, album=album, albumartist=albumartist, override=meta.get("visibility"),
        )
    dest = track_path(
        visibility.library_root(private),
        artist=artist,
        album=album,
        year=year,
        track_number=meta.get("track_number"),
        disc_number=meta.get("disc_number"),
        title=meta.get("title") or "Unknown",
        ext=meta.get("ext") or "ogg",
        albumartist=albumartist,
    )
    return {
        "dest": str(dest),
        "joins_existing": canonical_album is not None,
        "canonical_album": canonical_album,
        "asked_album": asked_album,
        "normalised_aa": normalised_aa,
        "is_single": album is None,
        "visibility_on": reason != "off",
        "is_private": private,
        "visibility_reason": reason,
        "visibility_locked": reason in ("compilation", "existing_album", "replacement"),
    }


@router.get("/jobs/{job_id}/dest-preview", response_class=HTMLResponse)
async def job_dest_preview(
    request: Request,
    job_id: str,
    title: str | None = Query(None),
    artist: str | None = Query(None),
    album: str | None = Query(None),
    year: str | None = Query(None),
    track_number: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Read-only preview of where an approved track will land and how it will group.

    Computes the destination path via track_path() and the album-cohesion outcome
    via find_canonical_album()/stable_albumartist() — all pure / DB-read-only, no
    side effects. The review card hx-gets this on load and on metadata edits so the
    user sees the destination before approving.
    """
    row = await session.get(AcquisitionJobRow, job_id)
    meta = _row_resolved_meta(row) if row is not None else {}
    # Enrichment edits a file already in /music — no move/grouping preview applies.
    if row is None or not meta or meta.get("is_enrichment"):
        return HTMLResponse("")

    def _int(v: str) -> int | None:
        try:
            return int(v.strip()) if v.strip() else None
        except ValueError:
            return None

    # What the form says, where it says anything, over what was staged.
    edits: dict[str, object] = {
        name: value for name, value in
        (("title", title), ("artist", artist), ("album", album)) if value is not None
    }
    edits |= {
        name: _int(value) for name, value in
        (("year", year), ("track_number", track_number)) if value is not None
    }
    return templates.TemplateResponse(
        request, "partials/dest_preview.html",
        {
            "job_id": job_id,
            "in_album_batch": bool(row.album_job_id),
            **await _placement(session, {**meta, **edits}),
        },
    )


def _visibility_choice(form: Mapping[str, object]) -> str:
    choice = str(form.get("visibility") or "")
    if choice not in (visibility.PRIVATE, visibility.SHARED):
        raise HTTPException(400, "visibility must be 'private' or 'shared'")
    return choice


async def _store_visibility(session: AsyncSession, row: AcquisitionJobRow, choice: str) -> None:
    """Keep the shared/private choice for a track, and for every other track of its
    album still in review, so approving them one by one can never split the album
    across the two libraries."""
    rows = {row.id: row}
    if row.album_job_id:
        rows |= {r.id: r for r in (await session.execute(
            select(AcquisitionJobRow).where(
                AcquisitionJobRow.album_job_id == row.album_job_id,
                AcquisitionJobRow.state == "needs_review",
            )
        )).scalars()}
    for r in rows.values():
        meta = _row_resolved_meta(r)
        if meta:
            r.resolved_metadata_json = json.dumps({**meta, "visibility": choice})
    await session.commit()


@router.post("/jobs/{job_id}/visibility", response_class=HTMLResponse)
async def job_set_visibility(
    request: Request,
    job_id: str,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """The review's "Visible to". Answers with the refreshed preview."""
    form = await request.form()
    choice = _visibility_choice(form)
    row = await session.get(AcquisitionJobRow, job_id)
    if row is None or not row.resolved_metadata_json:
        raise HTTPException(404)
    await _store_visibility(session, row, choice)

    def _field(name: str) -> str | None:
        v = form.get(name)
        return None if v is None else str(v)

    return await job_dest_preview(
        request, job_id,
        title=_field("title"), artist=_field("artist"), album=_field("album"),
        year=_field("year"), track_number=_field("track_number"),
        session=session,
    )


@router.post("/jobs/albums/{album_job_id}/visibility", response_class=HTMLResponse)
async def album_set_visibility(
    request: Request,
    album_job_id: str,
    view: str | None = Query(None),
    origin: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """An album's "Visible to", in the list. An open review of one of its tracks
    refreshes what it says about it."""
    choice = _visibility_choice(await request.form())
    row = (await session.execute(
        select(AcquisitionJobRow).where(
            AcquisitionJobRow.album_job_id == album_job_id,
            AcquisitionJobRow.state == "needs_review",
        ).limit(1)
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "Nothing of this album is waiting for review")
    await _store_visibility(session, row, choice)
    response = templates.TemplateResponse(
        request, "partials/job_list.html", await _job_list_ctx(session, view, origin)
    )
    response.headers["HX-Trigger"] = "audioreap-visibility"
    return response


@router.delete("/jobs/albums/{album_job_id}", response_class=HTMLResponse)
async def dismiss_failed_album(
    request: Request,
    album_job_id: str,
    view: str | None = Query("failed"),
    origin: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Forget an album request that never got as far as having tracks."""
    await session.execute(
        sa_delete(AlbumAcquisitionJob)
        .where(AlbumAcquisitionJob.id == album_job_id, *_failed_before_tracks())
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return templates.TemplateResponse(
        request, "partials/job_list.html", await _job_list_ctx(session, view, origin)
    )


@router.post("/jobs/albums/{album_job_id}/retry", response_class=HTMLResponse)
async def retry_failed_album(
    request: Request,
    album_job_id: str,
    view: str | None = Query("failed"),
    origin: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    rows = (await session.execute(
        select(AlbumAcquisitionJob)
        .where(AlbumAcquisitionJob.id == album_job_id, *_failed_before_tracks())
    )).scalars().all()
    if rows and await enqueue_albums_again(session, list(rows)):
        raise HTTPException(503, "The download queue can't be reached")
    return templates.TemplateResponse(
        request, "partials/job_list.html", await _job_list_ctx(session, view, origin)
    )


@asynccontextmanager
async def _approval_redis() -> AsyncIterator[object | None]:
    """arq redis pool for per-job approval locks; yields None when Redis is
    unavailable (approvals then proceed unlocked, best-effort)."""
    pool = None
    try:
        from arq import create_pool
        from arq.connections import RedisSettings
        pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
    except Exception:
        pool = None
    try:
        yield pool
    finally:
        if pool is not None:
            try:
                await pool.aclose()
            except Exception as exc:
                logger.debug("redis pool close failed: %s", exc)


@asynccontextmanager
async def _approval_lock(redis, job_id: str) -> AsyncIterator[bool]:
    """Hold the per-job approval lock while the body runs.

    Guards against concurrent approvals of the same job (a double-clicked
    Approve button, or a batch racing a single approve): the winner moves the
    staging file and sets state=done, an unguarded loser would then hit
    "Staged file missing" and bounce the row back to needs_review. Yields False
    when another approval already holds the lock — the caller must skip.
    Redis being unavailable (or erroring) degrades to True: proceed unlocked.
    The lock is released on exit rather than left to the 60s expiry so a
    failed job can be re-approved immediately.
    """
    key = f"approve_lock:{job_id}"
    locked = False
    acquired = True
    if redis is not None:
        try:
            locked = bool(await redis.set(key, "1", ex=60, nx=True))
            acquired = locked
        except Exception:
            acquired = True
    try:
        yield acquired
    finally:
        if locked:
            try:
                await redis.delete(key)
            except Exception as exc:
                logger.debug("approval lock release failed: %s", exc)


async def _rollback_failed_approval(
    session: AsyncSession, job_id: str, exc: Exception
) -> None:
    """After place_approved_track raised: roll back the partial transaction and
    undo the intermediate "placing" state so the job returns to the review
    queue (with the error recorded) instead of being stuck mid-import."""
    try:
        await session.rollback()
        row = await session.get(AcquisitionJobRow, job_id)
        if row:
            if row.state in ("placing", "importing"):
                row.state = "needs_review"
            row.error = str(exc)[:200]
            await session.commit()
    except Exception:
        logger.debug("Rollback after failed approval of %s failed", job_id, exc_info=True)


async def approve_rows(
    session: AsyncSession,
    job_ids: list[str],
    overrides: Mapping[str, dict[str, str | None]] | None = None,
) -> list[dict[str, str]]:
    """Approve jobs with their stored metadata, or with the review-form fields given
    for them in ``overrides``; one outcome per job, in order.

    Failures are recorded on their own row and never stop the rest of the batch.
    """
    from service.acquisition.pipeline import place_approved_track

    done_count = 0
    outcomes: list[dict[str, str]] = []

    async def _noop_scan() -> None:
        # One Navidrome scan at the end of the batch instead of one per track.
        return None

    # Album identities of approved discography-batch tracks — healed for Navidrome
    # splits once the batch lands (a source-swap or year/MBID drift can fragment it).
    heal_targets: set[tuple[str, str]] = set()
    async with _approval_redis() as _redis:
        for jid in job_ids:
            async with _approval_lock(_redis, jid) as acquired:
                initial_row = await session.get(AcquisitionJobRow, jid)
                label = _job_label(initial_row, jid)
                if not acquired:
                    # Another approval for this job is already in flight — skip it
                    # rather than racing (and clobbering) that placement.
                    outcomes.append({
                        "id": jid,
                        "label": label,
                        "status": "failed",
                        "message": "Approval is already in progress",
                    })
                    continue
                if initial_row is not None and initial_row.state not in (
                    "needs_review", "placing", "importing"
                ):
                    # Settled from another device since the list was drawn. Leave the
                    # row alone: recording an error on a finished job would be wrong.
                    outcomes.append({
                        "id": jid,
                        "label": label,
                        "status": "failed",
                        "message": "No longer waiting for review",
                    })
                    continue
                try:
                    await place_approved_track(
                        jid, (overrides or {}).get(jid, {}), session,
                        scan_trigger=_noop_scan, mark_progress=True,
                    )
                    await session.commit()
                    try:
                        _r = await session.get(AcquisitionJobRow, jid)
                        if _r and _r.album_job_id and _r.resolved_metadata_json:
                            _m = json.loads(_r.resolved_metadata_json)
                            _alb = (_m.get("album") or "").strip()
                            _aa = (_m.get("albumartist") or _m.get("artist") or "").strip()
                            if _alb and _aa:
                                heal_targets.add((_alb, _aa))
                    except Exception as exc:
                        logger.debug("heal-target metadata parse failed: %s", exc)
                    done_count += 1
                    outcomes.append({
                        "id": jid,
                        "label": label,
                        "status": "success",
                        "message": "Approved",
                    })
                except Exception as exc:
                    logger.error("Batch approve failed for %s: %s", jid, exc)
                    await _rollback_failed_approval(session, jid, exc)
                    outcomes.append({
                        "id": jid,
                        "label": label,
                        "status": "failed",
                        "message": str(exc)[:200],
                    })

    # Auto-heal Navidrome album splits for any discography batch that just landed.
    scanned = False
    if heal_targets:
        from service.library.cohesion import auto_heal_album_splits
        healed = 0
        for _alb, _aa in heal_targets:
            try:
                healed += await auto_heal_album_splits(
                    session, _alb, _aa, settings.music_dir / ".trash", settings.music_dir
                )
                await session.commit()
            except Exception as exc:
                logger.warning("Auto-heal failed for %r / %r: %s", _alb, _aa, exc)
                try:
                    await session.rollback()
                except Exception as rb_exc:
                    logger.debug("rollback after auto-heal failure also failed: %s", rb_exc)
        if healed:
            await _do_scans()
            scanned = True

    # Single Navidrome scan for the whole batch (per-track scans were suppressed).
    if done_count and not scanned:
        await _do_scans()

    return outcomes


@router.post("/jobs/batch-approve", response_class=HTMLResponse)
async def batch_approve(
    request: Request,
    view: str | None = Query(None),
    origin: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Approve multiple needs_review jobs at once using their stored metadata."""
    form = await request.form()
    job_ids: list[str] = list(form.getlist("job_id"))  # type: ignore[arg-type]

    # Edits made in a review but not saved from it: approving the album saves them too.
    overrides: dict[str, dict[str, str | None]] = {}
    try:
        edits = json.loads(str(form.get("edits") or "{}"))
    except ValueError as exc:
        raise HTTPException(400, "edits is not valid JSON") from exc
    if isinstance(edits, dict):
        overrides = {
            jid: _submitted_overrides(values)
            for jid, values in edits.items() if jid in job_ids and isinstance(values, dict)
        }
    outcomes = await approve_rows(session, job_ids, overrides)

    ctx = await _job_list_ctx(session, view, origin)
    ctx["batch_result"] = {
        "action": "approve",
        "success_count": sum(item["status"] == "success" for item in outcomes),
        "failed_count": sum(item["status"] == "failed" for item in outcomes),
        "items": outcomes,
        "undo_ids": [],
    }
    return templates.TemplateResponse(request, "partials/job_list.html", ctx)


def _submitted_overrides(values: Mapping[str, object]) -> dict[str, str | None]:
    """Review-form fields a request actually carries. Approving straight from the list
    sends none, and must keep the staged metadata rather than clear all of it."""
    return {
        field: str(values[field]).strip() or None
        for field in _REVIEW_FIELDS if field in values
    }


def _review_notice(request: Request, job_id: str, message: str) -> HTMLResponse:
    """Stands in for a review or a row whose job is no longer waiting for anybody:
    settled on another device, or by the worker, since the list was drawn."""
    in_list = request.headers.get("HX-Target", "").startswith("job-") and (
        request.headers.get("HX-Target") != "job-detail"
    )
    response = templates.TemplateResponse(
        request, "partials/review_notice.html",
        {"root_id": f"job-{job_id}" if in_list else f"review-{job_id}",
         "message": message, "in_list": in_list},
    )
    response.headers["HX-Trigger"] = json.dumps({"jobsChanged": {"jobId": job_id}})
    return response


async def _approve_failed(
    request: Request, session: AsyncSession, job_id: str, message: str
) -> HTMLResponse:
    """Show why the file was not saved, where the user pressed the button."""
    row = await session.get(AcquisitionJobRow, job_id)
    if row is not None and row.state == "needs_review":
        meta = _row_resolved_meta(row)
        if _from_review(request):
            ctx = await _review_card_ctx(request, session, job_id, row, meta)
            ctx["error"] = message
            response = templates.TemplateResponse(request, "partials/review_card.html", ctx)
        else:
            response = templates.TemplateResponse(
                request, "partials/job_card.html",
                {"job": _job_to_model(row), **_review_item(row, meta)},
            )
    else:
        response = _review_notice(request, job_id, message)
    response.headers["X-Feedback-Level"] = "error"
    response.headers["X-Feedback-Message"] = (
        message.encode("ascii", "replace").decode().replace("\n", " ")[:300]
    )
    return response


@router.post("/jobs/{job_id}/approve", response_class=HTMLResponse)
async def approve_job(
    request: Request,
    job_id: str,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    from service.acquisition.pipeline import place_approved_track

    form = await request.form()
    overrides = _submitted_overrides(form)

    async with _approval_redis() as _redis:
        async with _approval_lock(_redis, job_id) as acquired:
            if not acquired:
                return await _approve_failed(
                    request, session, job_id, "Approval already in progress for this job."
                )
            try:
                await place_approved_track(job_id, overrides, session, mark_progress=True)
                await session.commit()
            except Exception as exc:
                logger.error("Approve job %s failed: %s", job_id, exc)
                await _rollback_failed_approval(session, job_id, exc)
                return await _approve_failed(request, session, job_id, f"Not saved: {exc}")

    # ReplayGain already ran inside place_approved_track — no second ffmpeg pass.

    if _from_review(request):
        return _settled_response(
            job_id, "Approved. It is in your library now.", state="done",
            open_next=form.get("advance") == "next",
        )

    # Build a brief fade-out confirmation instead of showing the done card
    row = await session.get(AcquisitionJobRow, job_id)
    meta = _row_resolved_meta(row) if row else {}
    import html as _html
    # Title/album originate from free-text search or the downloaded file's own
    # tags — escape before interpolating into HTML.
    placed_title = meta.get("title") or (row.query if row else "") or "Track"
    placed_album = meta.get("album") or ""
    dest_hint = f" → {placed_album}" if placed_album else ""
    response = HTMLResponse(
        f'<div id="job-{job_id}" class="job-placed-feedback">'
        f'✓ Approved {_html.escape(placed_title + dest_hint)}'
        f'</div>'
    )
    response.headers["HX-Trigger"] = json.dumps({
        "jobsChanged": {"jobId": job_id, "state": "done"},
    })
    return response


@router.post("/jobs/{job_id}/reject", response_class=HTMLResponse)
async def reject_job(
    request: Request,
    job_id: str,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    row = await session.get(AcquisitionJobRow, job_id)
    if row is None:
        raise HTTPException(404)

    label = _job_label(row, job_id)
    is_enrichment, restore_available = await reject_row(session, row)
    if _from_review(request):
        return _settled_response(
            job_id,
            "Suggestion dismissed." if is_enrichment else
            "Rejected.",
            state="failed",
            undo=f"/jobs/{job_id}/restore" if restore_available else "",
        )
    return templates.TemplateResponse(
        request,
        "partials/job_rejected_feedback.html",
        {
            "job_id": job_id,
            "label": label,
            "is_enrichment": is_enrichment,
            "restore_available": restore_available,
        },
    )


@router.post("/jobs/{job_id}/restore", response_class=HTMLResponse)
async def restore_rejected_job(
    request: Request,
    job_id: str,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    row = await session.get(AcquisitionJobRow, job_id)
    if row is None:
        raise HTTPException(404)
    await restore_row(session, row)

    response = templates.TemplateResponse(
        request,
        "partials/job_card.html",
        {
            "job": _job_to_model(row),
            "rejected_job_ids": set(),
            **_review_item(row, _row_resolved_meta(row)),
        },
    )
    response.headers["HX-Trigger"] = json.dumps({
        "jobsChanged": {"jobId": job_id, "state": "needs_review"}
    })
    return response


@router.post("/jobs/bulk-action", response_class=HTMLResponse)
async def jobs_bulk_action(
    request: Request,
    view: str | None = Query(None),
    origin: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Reject or dismiss multiple selected jobs at once."""
    form = await request.form()
    job_ids: list[str] = list(form.getlist("job_id"))  # type: ignore[arg-type]
    action: str = str(form.get("action", "reject"))

    outcomes: list[dict[str, str]] = []
    undo_ids: list[str] = []
    for jid in job_ids:
        label = jid[:8]
        try:
            row = await session.get(AcquisitionJobRow, jid)
            if row is None:
                raise ValueError("Job not found")
            label = _job_label(row, jid)
            changed = False
            if action == "reject" and row.state == "needs_review":
                _, can_restore = _reject_row(row, bulk=True)
                if can_restore:
                    undo_ids.append(jid)
                changed = True
            elif action == "cancel" and row.state in ("queued", "waiting", "downloading", "processing", "tagging", "importing"):
                try:
                    async with arq_pool() as redis:
                        await redis.zrem("arq:queue", f"acquire:{jid}")
                except Exception as exc:
                    logger.debug("best-effort dequeue failed: %s", exc)
                row.state = "cancelled"
                row.error = "Cancelled (bulk)"
                changed = True
            elif action == "dismiss" and row.state in _COMPLETED_STATES:
                await session.delete(row)
                changed = True
            if not changed:
                raise ValueError(f"Job is not eligible for {action}")
            row.updated_at = datetime.now(UTC).replace(tzinfo=None)
            await session.commit()
            outcomes.append({
                "id": jid,
                "label": label,
                "status": "success",
                "message": {"reject": "Rejected", "cancel": "Cancelled", "dismiss": "Dismissed"}.get(action, "Completed"),
            })
        except Exception as exc:
            logger.error("Bulk action %s failed for %s: %s", action, jid, exc)
            if jid in undo_ids:
                undo_ids.remove(jid)
                try:
                    _restore_rejected_row(row)
                except Exception:
                    logger.error("Compensating restore failed for %s", jid, exc_info=True)
            try:
                await session.rollback()
            except Exception as rb_exc:
                logger.debug("rollback after bulk-action failure also failed: %s", rb_exc)
            outcomes.append({
                "id": jid,
                "label": label,
                "status": "failed",
                "message": str(exc)[:200],
            })

    ctx = await _job_list_ctx(session, view, origin)
    ctx["batch_result"] = {
        "action": action,
        "success_count": sum(item["status"] == "success" for item in outcomes),
        "failed_count": sum(item["status"] == "failed" for item in outcomes),
        "items": outcomes,
        "undo_ids": undo_ids,
    }
    return templates.TemplateResponse(request, "partials/job_list.html", ctx)


@router.post("/jobs/bulk-restore", response_class=HTMLResponse)
async def bulk_restore_rejected_jobs(
    request: Request,
    view: str | None = Query(None),
    origin: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    form = await request.form()
    job_ids: list[str] = list(form.getlist("job_id"))  # type: ignore[arg-type]
    outcomes: list[dict[str, str]] = []
    for jid in job_ids:
        row = await session.get(AcquisitionJobRow, jid)
        label = _job_label(row, jid)
        try:
            if row is None:
                raise ValueError("Job not found")
            _restore_rejected_row(row)
            await session.commit()
            outcomes.append({
                "id": jid, "label": label, "status": "success",
                "message": "Restored to Review",
            })
        except Exception as exc:
            await session.rollback()
            outcomes.append({
                "id": jid, "label": label, "status": "failed",
                "message": str(exc)[:200],
            })

    ctx = await _job_list_ctx(session, view, origin)
    ctx["batch_result"] = {
        "action": "restore",
        "success_count": sum(item["status"] == "success" for item in outcomes),
        "failed_count": sum(item["status"] == "failed" for item in outcomes),
        "items": outcomes,
        "undo_ids": [],
    }
    return templates.TemplateResponse(request, "partials/job_list.html", ctx)


@router.post("/jobs/{job_id}/requeue", response_class=HTMLResponse)
async def requeue_job(
    request: Request,
    job_id: str,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Re-download a job whose staging file is missing. Resets to queued and enqueues."""
    row = await session.get(AcquisitionJobRow, job_id)
    if row is None:
        raise HTTPException(404)
    if not row.candidate_json:
        raise HTTPException(400, "No candidate data to re-queue")

    # Carry forward any MB recording ID the user set during review so the
    # pipeline can lock onto it rather than running a fresh text search.
    candidate_json = row.candidate_json
    if row.resolved_metadata_json:
        try:
            from service.core.models import TrackCandidate as _TC
            resolved = json.loads(row.resolved_metadata_json)
            mb_id = resolved.get("mb_recording_id")
            if mb_id:
                cand = _TC.model_validate_json(candidate_json)
                cand = cand.model_copy(update={"musicbrainz_recording_id": mb_id})
                candidate_json = cand.model_dump_json()
        except Exception as exc:
            logger.debug("carrying resolved MB id into candidate_json failed: %s", exc)

    try:
        async with arq_pool() as redis:
            await enqueue_acquire_track(
                redis, job_id,
                provider_name=row.provider,
                provider_ref=row.provider_ref,
                candidate_json=candidate_json,
            )
        row.state = "queued"
        row.staging_path = None
        row.resolved_metadata_json = None
        row.error = None
        row.updated_at = datetime.now(UTC).replace(tzinfo=None)
        await session.commit()
    except Exception as exc:
        raise HTTPException(503, str(exc)) from exc

    if _from_review(request):
        return _settled_response(
            job_id, "Downloading it again. It comes back to Review when it is ready.",
            state="queued",
        )
    return templates.TemplateResponse(
        request, "partials/job_card.html", {"job": _job_to_model(row)}
    )


@router.get("/jobs/{job_id}/mb-search", response_class=HTMLResponse)
async def job_mb_search(
    request: Request,
    job_id: str,
    q: str = "",
    limit: int = 10,
    duration: int | None = None,
) -> HTMLResponse:
    return await _mb_recording_search(request, q, limit, duration, job_id=job_id)


@router.post("/jobs/{job_id}/mb-apply", response_class=HTMLResponse)
async def job_mb_apply(
    request: Request,
    job_id: str,
    recording_id: str = Form(""),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Fetch a specific MB recording and update this job's resolved metadata."""
    if not recording_id.strip():
        raise HTTPException(400, "recording_id required")

    row = await session.get(AcquisitionJobRow, job_id)
    if row is None or not row.resolved_metadata_json:
        raise HTTPException(404)

    from service.metadata.musicbrainz import get_recording_by_id
    mb = await asyncio.to_thread(
        get_recording_by_id, recording_id.strip(), settings.cache_dir
    )
    if mb is None:
        raise HTTPException(502, "Could not fetch recording from MusicBrainz")

    meta = json.loads(row.resolved_metadata_json)
    meta["mb_recording_id"] = mb.recording_id
    meta["mb_release_id"] = mb.release_id
    meta["mb_artist_id"] = mb.artist_id
    meta["mb_artist_sort"] = mb.artist_sort
    meta["mb_match_source"] = "manual"
    from service.library.tagger import primary_artist as _primary_artist
    meta["title"] = mb.title or meta.get("title")
    meta["artist"] = mb.artist or meta.get("artist")
    # Sans featuring credit — "A feat. B" as ALBUMARTIST would split the album
    # into a separate featuring artist. An album artist anchored to an album that
    # already exists on disk (enrichment) is left alone: this recording's
    # performer is not that album's artist, and the file cannot move.
    if not meta.get("albumartist_locked"):
        meta["albumartist"] = (
            _primary_artist(mb.artist) if mb.artist else meta.get("albumartist")
        )
    if mb.album:
        meta["album"] = mb.album
    if mb.year:
        meta["year"] = mb.year
    if mb.track_number:
        meta["track_number"] = mb.track_number

    row.resolved_metadata_json = json.dumps(meta)
    row.error = None
    row.updated_at = datetime.now(UTC).replace(tzinfo=None)
    await session.commit()

    ctx = await _review_card_ctx(request, session, job_id, row, meta, show_mb_search=True)
    return templates.TemplateResponse(request, "partials/review_card.html", ctx)


@router.delete("/jobs/dismiss/{job_id}", response_class=HTMLResponse)
async def dismiss_job(
    request: Request,
    job_id: str,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    row = await session.get(AcquisitionJobRow, job_id)
    if row is not None and row.state in _COMPLETED_STATES:
        await session.delete(row)
        await session.commit()
    return HTMLResponse("")


@router.get("/jobs/{job_id}/suggest-track-number", response_class=HTMLResponse)
async def suggest_track_number(
    request: Request,
    job_id: str,
    album: str = "",
    title: str = "",
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Find the best-matching track in an existing album and return the track number as an HTML snippet."""
    from service.search.matcher import title_similarity

    if not album or not title:
        return HTMLResponse("")

    tracks = (await session.execute(
        select(Track.title, Track.track_number)
        .join(Track.album)
        .where(Album.title.ilike(f"%{album.strip()}%"), Track.track_number.isnot(None))
    )).all()

    if not tracks:
        return HTMLResponse("")

    best = max(tracks, key=lambda r: title_similarity(r.title, title))
    if title_similarity(best.title, title) < 0.6:
        return HTMLResponse("")

    return HTMLResponse(
        f'<span style="font-size:11px;color:var(--t3);margin-left:4px">'
        f'→ track {best.track_number} in library</span>'
    )


@router.post("/jobs/retry-all-failed", response_class=HTMLResponse)
async def retry_all_failed(
    request: Request,
    view: str | None = Query(None),
    origin: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    rows = (
        await session.execute(
            select(AcquisitionJobRow).where(
                AcquisitionJobRow.state == "failed",
                AcquisitionJobRow.candidate_json.isnot(None),
                *_origin_filter(_jobs_origin(view, origin)[1]),
            )
        )
    ).scalars().all()

    wanted = _jobs_origin(view, origin)[1]
    albums = [
        album for album in await _albums_without_tracks(session)
        if album.state == "failed"
        and (wanted == "all" or (wanted == "jellysonic") == bool(album.requested_by))
    ]
    if albums and await enqueue_albums_again(session, albums):
        raise HTTPException(503, "The download queue can't be reached")

    if rows:
        try:
            async with arq_pool() as redis:
                for row in rows:
                    await enqueue_acquire_track(
                        redis, row.id,
                        provider_name=row.provider,
                        provider_ref=row.provider_ref,
                        candidate_json=row.candidate_json,
                        unique_retry=True,
                    )
                    row.state = "queued"
                    row.failure_class = None
                    row.error = None
            await session.commit()
        except Exception as exc:
            raise HTTPException(503, str(exc)) from exc

    return templates.TemplateResponse(
        request, "partials/job_list.html", await _job_list_ctx(session, view, origin)
    )


@router.delete("/jobs/clear", response_class=HTMLResponse)
async def clear_done_jobs(
    request: Request,
    view: str | None = Query(None),
    origin: str | None = Query(None),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    await session.execute(
        sa_delete(AcquisitionJobRow).where(
            AcquisitionJobRow.state.in_(("done", "cancelled")),
            *_origin_filter(_jobs_origin(view, origin)[1]),
        ).execution_options(synchronize_session=False)
    )
    await session.commit()
    return templates.TemplateResponse(
        request, "partials/job_list.html", await _job_list_ctx(session, view, origin)
    )


@router.get("/jobs/{job_id}/stream")
async def stream_staged_job(
    job_id: str,
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Stream a staged audio file for preview during review."""
    from fastapi.responses import FileResponse
    row = await session.get(AcquisitionJobRow, job_id)
    if not row or not row.staging_path:
        raise HTTPException(404)
    path = Path(row.staging_path)
    if not path.exists():
        raise HTTPException(404)
    ext = path.suffix.lower()
    media_map = {".ogg": "audio/ogg", ".mp3": "audio/mpeg", ".flac": "audio/flac",
                 ".opus": "audio/ogg", ".m4a": "audio/mp4", ".aac": "audio/aac"}
    return FileResponse(path, media_type=media_map.get(ext, "audio/ogg"))


@router.get("/jobs/{job_id}/search-source", response_class=HTMLResponse)
async def job_search_source(
    request: Request,
    job_id: str,
    q: str = "",
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Ranked YouTube source pool for the review card's "Different source" panel.

    Auto-loads (no ``q``) with the track's own artist/title when the panel opens, or
    re-searches with a free-text ``q``. Either way the results are scored and sorted
    with the same logic the auto-picker used (`yt_search_ranked`), so the user can
    validate or swap the pick and see what the model had to choose from.
    """
    row = await session.get(AcquisitionJobRow, job_id)
    if row is None:
        raise HTTPException(404)

    meta: dict = {}
    if row.resolved_metadata_json:
        try:
            meta = json.loads(row.resolved_metadata_json)
        except Exception:
            meta = {}

    # What we *want* (drives scoring); fall back to the original candidate.
    want_artist = (meta.get("artist") or "").strip()
    want_title = (meta.get("title") or "").strip()
    want_dur = meta.get("duration_seconds")
    if not want_title and row.candidate_json:
        try:
            from service.core.models import TrackCandidate as _TC
            cand = _TC.model_validate_json(row.candidate_json)
            want_artist = want_artist or (cand.artist or "")
            want_title = want_title or (cand.title or "")
            want_dur = want_dur or cand.duration_seconds
        except Exception as exc:
            logger.debug("candidate_json parse for source-search hints failed: %s", exc)

    # The source currently in use — mark it so it isn't offered as a "swap to".
    current_url = (meta.get("source_url") or "").strip()
    if not current_url:
        pr = (row.provider_ref or "").strip()
        if pr.startswith(("http://", "https://")):
            current_url = pr

    query = q.strip() or f"{want_artist} {want_title}".strip()
    candidates: list[dict] = []
    if query:
        try:
            from service.providers.ytdlp import yt_search_ranked
            candidates = await asyncio.to_thread(
                yt_search_ranked, want_artist, want_title, want_dur,
                query=query, prefer_explicit=settings.prefer_explicit,
            )
        except Exception as exc:
            logger.warning("Source search failed: %s", exc)
    for c in candidates:
        c["is_current"] = bool(current_url) and c.get("provider_ref") == current_url

    return templates.TemplateResponse(
        request, "partials/source_replace_results.html",
        {"candidates": candidates, "q": q, "job_id": job_id,
         "source_codec": meta.get("source_codec"),
         "source_bitrate_kbps": meta.get("source_bitrate_kbps")},
    )


@router.post("/jobs/{job_id}/replace-source", response_class=HTMLResponse)
async def replace_job_source(
    request: Request,
    job_id: str,
    provider_ref: str = Form(...),
    candidate_json: str = Form(""),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Trash staged file, update provider_ref, re-queue download."""
    row = await session.get(AcquisitionJobRow, job_id)
    if row is None:
        raise HTTPException(404)
    # Trash existing staged file
    if row.staging_path:
        try:
            p = Path(row.staging_path)
            if p.exists():
                safe_trash(p, settings.staging_dir / ".trash")
        except Exception as exc:
            logger.warning("trashing previous staged file failed: %s", exc)
    # Preserve the ORIGINAL candidate's identity (locked recording ID, album,
    # track number, release group) and swap only the download pointer. Overwriting
    # candidate_json wholesale with the raw YouTube search result dropped the album
    # lock — re-acquired album tracks then lost their MB link and fragmented the
    # album (the "song I replaced lost its musicbrainz link" report). Only the
    # source pointer and its quality hints should change.
    from service.core.models import TrackCandidate as _TC
    base: _TC | None = None
    if row.candidate_json:
        try:
            base = _TC.model_validate_json(row.candidate_json)
        except Exception:
            base = None
    if base is not None:
        update: dict[str, object] = {"provider_ref": provider_ref}
        if candidate_json:
            try:
                picked = _TC.model_validate_json(candidate_json)
                update["thumbnail_url"] = picked.thumbnail_url
                update["raw_metadata"] = picked.raw_metadata
            except Exception as exc:
                logger.debug("carrying thumbnail/raw_metadata from picked source failed: %s", exc)
        row.candidate_json = base.model_copy(update=update).model_dump_json()
    elif candidate_json:
        # No original candidate to anchor to — fall back to the picked source.
        row.candidate_json = candidate_json
    row.provider_ref = provider_ref
    row.staging_path = None
    row.resolved_metadata_json = None
    row.state = "queued"
    row.error = None
    row.updated_at = datetime.now(UTC).replace(tzinfo=None)
    await session.flush()
    try:
        async with arq_pool() as redis:
            await enqueue_acquire_track(
                redis, job_id,
                provider_name=row.provider,
                provider_ref=provider_ref,
                candidate_json=row.candidate_json or "{}",
            )
        await session.commit()
    except Exception as exc:
        raise HTTPException(503, str(exc)) from exc
    if _from_review(request):
        return _settled_response(
            job_id, "Downloading the new source. The track comes back to Review when it is ready.",
            state="queued",
        )
    return templates.TemplateResponse(
        request, "partials/job_card.html", {"job": _job_to_model(row)}
    )


@router.get("/jobs/{job_id}/fix-source", response_class=HTMLResponse)
async def fix_failed_source(
    request: Request,
    job_id: str,
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Manual intervention for a permanently failed job.

    A job that resolved to a dead/unavailable video will fail every retry against
    the same ``provider_ref``. This exposes the same source-replacement panel the
    review card uses, so the user can swap to a different YouTube version (or paste
    a URL) without losing the track's locked metadata. The panel POSTs to the
    existing ``/jobs/{id}/replace-source`` endpoint, which re-queues the download.
    """
    row = await session.get(AcquisitionJobRow, job_id)
    if row is None:
        raise HTTPException(404)

    meta: dict = {}
    if row.resolved_metadata_json:
        try:
            meta = json.loads(row.resolved_metadata_json)
        except Exception:
            meta = {}

    want_artist = (meta.get("artist") or "").strip()
    want_title = (meta.get("title") or "").strip()
    if row.candidate_json:
        try:
            from service.core.models import TrackCandidate as _TC
            cand = _TC.model_validate_json(row.candidate_json)
            want_artist = want_artist or (cand.artist or "")
            want_title = want_title or (cand.title or "")
        except Exception as exc:
            logger.debug("candidate_json parse for source-search hints failed: %s", exc)

    source_url = (meta.get("source_url") or "").strip()
    if not source_url:
        pr = (row.provider_ref or "").strip()
        if pr.startswith(("http://", "https://")):
            source_url = pr

    return templates.TemplateResponse(
        request, "partials/failed_source_card.html",
        {"job_id": job_id, "want_artist": want_artist, "want_title": want_title,
         "source_url": source_url, "error": row.error},
    )


# Covers nobody has, so a list that refreshes itself doesn't ask for them every time.
_NO_COVER_TTL_S = 600.0
_no_cover: dict[str, float] = {}


async def _proposed_cover(row: AcquisitionJobRow) -> bytes | None:
    """The cover this job's file will get when it is approved. Staged files rarely
    have one yet: it is fetched and embedded on approval, from the same cache."""
    meta = _row_resolved_meta(row)
    release_id, thumbnail = meta.get("mb_release_id"), meta.get("thumbnail_url")
    key = f"{release_id}|{thumbnail}"
    if not (release_id or thumbnail) or _no_cover.get(key, 0.0) > time.monotonic():
        return None
    from service.metadata.artwork import fetch_artwork
    art: bytes | None = None
    try:
        art = await fetch_artwork(
            release_mbid=release_id, thumbnail_url=thumbnail, cache_dir=settings.cache_dir
        )
    except Exception as exc:
        logger.debug("review cover for %s failed: %s", row.id, exc)
    if art is None:
        _no_cover[key] = time.monotonic() + _NO_COVER_TTL_S
    return art


@router.get("/jobs/{job_id}/cover-art")
async def job_cover_art(
    job_id: str,
    session: AsyncSession = Depends(get_session),
    size: Annotated[int | None, Query(ge=32, le=512)] = None,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    """Cover for a job under review: embedded in the staged file, or else the one it
    will be given. ?size=N answers with a cached thumbnail, as the track route does."""
    from service.library.tagger import read_cover_art_bytes

    row = await session.get(AcquisitionJobRow, job_id)
    if not row or not row.staging_path:
        raise HTTPException(404)
    path = Path(row.staging_path)
    if not path.exists():
        raise HTTPException(404)

    thumb: Path | None = None
    if size is not None:
        release = (_row_resolved_meta(row).get("mb_release_id") or "none")[:36]
        thumb = settings.cache_dir / "thumbs" / f"job-{job_id}-{release}_{size}.jpg"
        if thumb.exists() and thumb.stat().st_mtime >= path.stat().st_mtime:
            etag = _thumb_etag(thumb)
            if _etag_matches(if_none_match, etag):
                return Response(status_code=304, headers=_thumb_headers(etag))
            data = await asyncio.to_thread(thumb.read_bytes)
            return Response(data, media_type="image/jpeg", headers=_thumb_headers(etag))

    art = await asyncio.to_thread(read_cover_art_bytes, path) or await _proposed_cover(row)
    if not art:
        raise HTTPException(404, headers={"Cache-Control": f"private, max-age={int(_NO_COVER_TTL_S)}"})
    if thumb is not None and size is not None:
        data = await asyncio.to_thread(_resize_cover, art, size, thumb)
        if data:
            return Response(data, media_type="image/jpeg", headers=_thumb_headers(_thumb_etag(thumb)))
    return Response(art, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.post("/jobs/{job_id}/apply-art", response_class=HTMLResponse)
async def job_apply_art(
    request: Request,
    job_id: str,
    art_url: str = Form(...),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Download art from a URL and embed it into the staging file for a review job."""
    from service.library.tagger import write_tags as _write_tags

    row = await session.get(AcquisitionJobRow, job_id)
    if not row or not row.staging_path:
        raise HTTPException(404)
    staging_path = Path(row.staging_path)
    if not staging_path.exists():
        raise HTTPException(404, "Staging file not on disk")

    art, err = await _fetch_user_art(art_url)
    if err is not None:
        return err

    await asyncio.to_thread(_write_tags, staging_path, artwork_bytes=art)

    oob_img = (
        f'<img src="/jobs/{job_id}/cover-art?t={int(time.time())}" '
        f'id="rv-cover-img-{job_id}" hx-swap-oob="true" onerror="artFallback(this)" alt="">'
    )
    return HTMLResponse(
        f'<span class="badge badge-done">Cover saved</span>{oob_img}',
        headers={"HX-Trigger": json.dumps({"jobsChanged": {"jobId": job_id}})},
    )
