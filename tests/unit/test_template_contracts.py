"""Template variable contract tests.

Renders each partial template with the minimal required context and asserts:
1. No Jinja2 UndefinedError is raised (all required variables are provided)
2. The output is non-empty HTML

Run from host (Jinja2 is stdlib-adjacent, no FastAPI stack needed):
  PYTHONPATH=. python3 -m pytest tests/unit/test_template_contracts.py -v

If a template requires a new variable, add it to the context dict below.
These tests fail loudly when a context key is renamed or removed.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from service.api.comparison import compare_recordings
from service.api.routes.jobs import _match_status

TEMPLATES_DIR = Path(__file__).parent.parent.parent / "service" / "templates"

env = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    undefined=StrictUndefined,  # raise on any missing variable
    autoescape=True,
)

# ── Shared stubs ─────────────────────────────────────────────────────────────

_JOB = {
    "id": "abc12345-0000-0000-0000-000000000000",
    "state": "needs_review",
    "progress": None,
    "error": None,
    "is_replacement": False,
    "created_at": "2026-01-01T00:00:00",
    "updated_at": "2026-01-01T00:00:00",
    "track_ref": {
        "internal_id": "track:test",
        "source": "cloud",
        "status": "acquiring",
        "title": "Test Track",
        "artist": "Test Artist",
        "album": None,
        "duration_seconds": 180,
        "provider": "ytdlp",
        "provider_ref": "https://youtu.be/test",
        "local_path": None,
        "musicbrainz_recording_id": None,
        "quality": None,
    },
}

# Minimal job — expose attribute access as dict-like for the templates
class _Obj:
    """Simple namespace object so templates can do both job.x and job['x']."""
    def __init__(self, d: dict[str, Any]) -> None:
        for k, v in d.items():
            if isinstance(v, dict):
                setattr(self, k, _Obj(v))
            else:
                setattr(self, k, v)
    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)
    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)
    def __contains__(self, key: str) -> bool:
        return hasattr(self, key)


def _job() -> _Obj:
    return _Obj(_JOB)


def _meta() -> dict:
    return {
        "title": "Test Track",
        "artist": "Test Artist",
        "albumartist": "Test Artist",
        "original_artist": None,
        "album": "Test Album",
        "year": 2024,
        "original_year": 2024,
        "track_number": 1,
        "disc_number": None,
        "duration_seconds": 180,
        "ext": "ogg",
        "mb_recording_id": None,
        "mb_release_id": None,
        "mb_artist_id": None,
        "mb_artist_sort": None,
        "isrc": None,
        "acoustid_confidence": None,
        "text_search_similarity": None,
        "mb_match_source": None,
        "mb_release_group_id": None,
        "source_codec": "opus",
        "source_bitrate_kbps": 160,
        "is_compilation": False,
        "force_staging_reason": None,
        "quality_score": 0.7,
        "thumbnail_url": None,
        "mb_genres": [],
        "candidates": [],
        "genre": None,
        "current_title": None,
        "current_artist": None,
        "current_album": None,
        "current_year": None,
        "current_track_number": None,
        "current_mb_recording_id": None,
        "prov_title": "candidate",
        "prov_artist": "candidate",
        "prov_album": "candidate",
        "prov_year": "candidate",
        "prov_recording": "none",
    }


# ── Tests ─────────────────────────────────────────────────────────────────────

def _render(template_name: str, ctx: dict) -> str:
    t = env.get_template(template_name)
    return t.render(**ctx)


def _review_ctx(**overrides: Any) -> dict:
    """Full review_card context mirroring webui._review_card_ctx() return keys."""
    ctx: dict[str, Any] = {
        "job_id": "abc12345",
        "meta": _meta(),
        "query": "Test Artist - Test Track",
        "staging_exists": True,
        "genres": [],
        "is_enrichment": False,
        "album_consistency_warning": None,
        "album_batch_label": None,
        "parsed_artists": ["Test Artist"],
        "show_multi_artists": False,
        "show_mb_search": False,
        "show_src_panel": False,
        "source_url": "https://www.youtube.com/watch?v=test",
        "artist_names": ["Test Artist"],
        "album_names": ["Test Album"],
        "candidate_track_number": None,
        "comparison": None,
        "length": "3:00",
        "error": None,
    }
    ctx.update(overrides)
    ctx.setdefault("match", _match_status(
        "probable", ctx["meta"]["force_staging_reason"], ctx["meta"], staged=ctx["staging_exists"]))
    return ctx


def test_job_card_needs_review() -> None:
    html = _render("partials/job_card.html", {"job": _job()})
    assert "Test Track" in html


def test_job_card_done() -> None:
    j = _job()
    j.state = "done"
    j.track_ref.status = "available"
    html = _render("partials/job_card.html", {"job": j})
    assert "done" in html


def test_job_card_failed() -> None:
    j = _job()
    j.state = "failed"
    j.error = "Some error occurred"
    html = _render("partials/job_card.html", {"job": j})
    assert "failed" in html
    # Failed jobs expose the manual source-replacement entry point.
    assert "/fix-source" in html


def test_failed_source_card() -> None:
    html = _render("partials/failed_source_card.html", {
        "job_id": "abc12345",
        "want_artist": "Daft Punk",
        "want_title": "Derezzed",
        "source_url": "https://youtube.com/watch?v=dead",
        "error": "Video unavailable",
    })
    assert "Daft Punk" in html
    assert "Derezzed" in html
    assert "Video unavailable" in html
    assert "/jobs/abc12345/search-source" in html


def test_unified_search_shell_fans_out_to_providers() -> None:
    html = _render("partials/jump_results.html", {
        "q": "Test Artist",
        "artists": [],
        "albums": [],
        "tracks": [],
        "review_jobs": [],
        "cover_ids": {},
        "playlists": [],
        "playlist_url": None,
        "direct_url": None,
    })
    assert "/nav/jump/musicbrainz" in html
    assert "/nav/jump/youtube" in html


def test_unified_search_playlist_url_action() -> None:
    url = "https://open.spotify.com/playlist/abc123"
    html = _render("partials/jump_results.html", {
        "q": url,
        "artists": [],
        "albums": [],
        "tracks": [],
        "review_jobs": [],
        "cover_ids": {},
        "playlists": [],
        "playlist_url": url,
        "direct_url": None,
    })
    assert "Preview and import this playlist" in html
    assert "/nav/jump/youtube" not in html


def test_unified_musicbrainz_results() -> None:
    artist = _Obj({
        "artist_id": "mb-artist-id",
        "name": "Test Artist",
        "disambiguation": "electronic duo",
        "score": 0.96,
    })
    html = _render("partials/jump_musicbrainz_results.html", {
        "artists": [artist], "q": "Test Artist", "error": None, "owned_ids": {"mb-artist-id"},
    })
    assert 'href="/discography/mb-artist-id' in html
    assert "In library" in html
    assert "96%" not in html  # which artist it is, the user knows


def test_unified_youtube_results_can_acquire() -> None:
    candidate = {
        "provider_ref": "https://youtu.be/test",
        "candidate_json": '{"provider":"ytdlp"}',
        "thumbnail_url": None,
        "title": "Test Track",
        "artist": "Test Artist",
        "duration_seconds": 185,
        "owned_title": None,
    }
    html = _render("partials/jump_youtube_results.html", {
        "candidates": [candidate], "q": "Test Artist", "error": None,
    })
    assert 'hx-post="/api/acquire"' in html
    assert "3:05" in html


def test_acquire_jobs_round_trip_state_contract() -> None:
    project_root = Path(__file__).parents[2]
    app_js = (project_root / "service" / "static" / "app.js").read_text()
    jobs = (project_root / "service" / "templates" / "jobs.html").read_text()
    receipt = (
        project_root / "service" / "templates" / "partials" / "acquisition_receipt.html"
    ).read_text()

    assert "ar-acquire-return-state" in app_js
    assert "scrollY" in app_js
    assert "data-acquire-jobs-link" in receipt
    assert 'id="jobs-back-to-acquire"' in jobs


def test_review_card_minimal() -> None:
    html = _render("partials/review_card.html", _review_ctx())
    assert "Test Track" in html
    assert "approve-btn-abc12345" in html


def test_review_shows_original_title_and_direct_source_link() -> None:
    comparison = {"wanted_label": "Requested", "lines": compare_recordings(
        title="Original Upload", artist="Artist", seconds=240,
        source_title="Artist — Original Upload (Official Video)", source_channel="Channel",
        source_seconds=201,
    )}
    html = _render("partials/review_card.html", _review_ctx(
        comparison=comparison, source_url="https://www.youtube.com/watch?v=original"))
    assert "Artist — Original Upload (Official Video)" in html
    assert 'href="https://www.youtube.com/watch?v=original"' in html
    assert "Open source ↗" in html
    assert 'target="_blank" rel="noopener noreferrer"' in html
    assert "3:21" in html and "4:00" in html
    assert "(−0:39)" in html


def test_review_row_opens_the_review_and_shows_a_risky_source() -> None:
    job = _job()
    html = _render("partials/job_card.html", {
        "job": job, "src": {"hints": [{"label": "Live", "kind": "warn"}]}})
    assert f'href="/jobs?job={job.id}"' in html
    assert "data-review-open" in html
    assert "Live" in html


def test_review_keeps_technical_details_folded_and_fields_in_the_form() -> None:
    meta = {**_meta(), "mb_recording_id": "aaaabbbb-0000-0000-0000-000000000000"}
    html = _render("partials/review_card.html", _review_ctx(meta=meta))
    folded = html[html.index("<details"):html.index("</details>")]
    assert "aaaabbbb-0000-0000-0000-000000000000" in folded
    assert "Saved as" in folded and "opus" in folded
    assert "<details open" not in html
    # The fields are outside the form element, so each has to name it.
    for name in ("title", "artist", "album", "year", "track_number", "genre", "mb_recording_id"):
        field = html[html.index(f'id="rv-{name}-abc12345"'):]
        assert 'form="rv-form-abc12345"' in field[:field.index(">")], name


def test_jobs_batch_result_names_failures_and_offers_reject_undo() -> None:
    html = _render("partials/jobs_batch_result.html", {
        "jobs_view": "review",
        "batch_result": {
            "action": "reject",
            "success_count": 1,
            "failed_count": 1,
            "items": [
                {"id": "ok", "label": "Good Track", "status": "success", "message": "Moved to Trash"},
                {"id": "bad", "label": "Bad Track", "status": "failed", "message": "File is busy"},
            ],
            "undo_ids": ["ok"],
        },
    })
    assert "1 track rejected" in html
    assert "1 failed" in html
    assert "Bad Track" in html
    assert "File is busy" in html
    assert "/jobs/bulk-restore" in html
    assert ">Undo</button>" in html


def test_rejected_job_card_prefers_restore_over_redownload() -> None:
    job = _job()
    job.state = "failed"
    job.error = "Rejected by user"
    html = _render("partials/job_card.html", {
        "job": job,
        "rejected_job_ids": {job.id},
    })
    assert f'/jobs/{job.id}/restore' in html
    assert "Restore" in html
    assert f'/jobs/retry/{job.id}' not in html
    assert f'/jobs/{job.id}/fix-source' not in html


def test_review_card_shows_the_credit_artist_gave_up() -> None:
    """A collapsed compilation performer must stay visible before approving."""
    meta = _meta()
    meta["artist"] = "Various Artists"
    meta["is_compilation"] = True
    meta["original_artist"] = "Mahalia Jackson"
    html = _render("partials/review_card.html", _review_ctx(meta=meta))
    assert "Mahalia Jackson" in html
    assert "ORIGINALARTIST" in html


def test_review_card_acoustid_verified() -> None:
    meta = _meta()
    meta["mb_match_source"] = "acoustid"
    meta["acoustid_confidence"] = 0.92
    meta["mb_recording_id"] = "aaaabbbb-0000-0000-0000-000000000000"
    html = _render("partials/review_card.html", _review_ctx(meta=meta))
    assert "Fingerprint match" in html
    assert "92%" in html


def test_review_card_text_match() -> None:
    meta = _meta()
    meta["mb_match_source"] = "text_search"
    meta["text_search_similarity"] = 0.81
    html = _render("partials/review_card.html", _review_ctx(meta=meta))
    assert "Partial match" in html
    assert "81%" in html


def test_review_card_missing_staging() -> None:
    html = _render("partials/review_card.html",
                   _review_ctx(query="", staging_exists=False))
    assert "Download again" in html and "Approve" not in html


def test_review_card_with_album_batch() -> None:
    html = _render("partials/review_card.html", _review_ctx(
        query="",
        genres=["Rock", "Pop"],
        album_consistency_warning="Album artist mismatch: ...",
        album_batch_label="The Beatles — Abbey Road",
    ))
    assert "Abbey Road" in html


def test_review_card_flagged_with_album_batch() -> None:
    meta = _meta()
    meta["force_staging_reason"] = "Artist mismatch: expected 'Beatles', fingerprint says 'Lennon'"
    meta["album"] = "Abbey Road"
    html = _render("partials/review_card.html", _review_ctx(
        meta=meta,
        query="",
        album_batch_label="The Beatles — Abbey Road",
    ))
    assert "Check this track" in html
    assert "Add to album" in html and 'data-keep-album="Abbey Road"' in html
    assert "Approve anyway" in html   # the warning is overridden, and the button says so


def test_browse_row() -> None:
    class _Track:
        id = "test:track:1"
        title = "Test Track"
        artist_id = "artist:1"
        album_id = "album:1"
        duration_seconds = 180
        track_number = 1
        musicbrainz_recording_id = None
        tag_quality_score = 0.75
        genre = None
        quality_suppressed = False
        bitrate_suppressed = False
        stop = None

        class artist:
            name = "Test Artist"

        class album:
            title = "Test Album"
            year = 2024

        class file:
            has_cover_art = False
            codec = "opus"
            bitrate_kbps = 160

    html = _render("partials/browse_row.html",
                   {"t": _Track(), "settings": _Obj({"min_bitrate_kbps": 128})})
    assert "Test Track" in html
    assert 'href="/library/albums/album:1"' in html
    assert "etails missing" not in html  # quality_score 0.75 >= 0.7


def test_browse_row_no_file() -> None:
    class _Track:
        id = "test:track:2"
        title = "No File Track"
        artist_id = "artist:1"
        duration_seconds = None
        track_number = None
        musicbrainz_recording_id = None
        tag_quality_score = 0.3
        genre = None
        quality_suppressed = False
        bitrate_suppressed = False
        stop = None

        class artist:
            name = "Test Artist"

        album = None
        file = None

    html = _render("partials/browse_row.html",
                   {"t": _Track(), "settings": _Obj({"min_bitrate_kbps": 128})})
    assert "No File Track" in html
    assert "Most details missing" in html  # quality_score 0.3 < 0.4
    assert "playTrack" not in html


def test_a_title_with_quotes_reaches_the_player_whole() -> None:
    """It travels as data: in the code of the button, the apostrophe would end it."""
    html = env.from_string(
        '{% from "partials/media.html" import play_button %}{{ play_button("t", title) }}'
    ).render(title="Don't Stop \"Now\"")
    assert 'data-title="Don&#39;t Stop &#34;Now&#34;"' in html
    assert 'onclick="playTrack(this.dataset.id, this.dataset.title)"' in html


def test_job_card_confidence_border() -> None:
    """needs_review cards render a colour-coded confidence chip + data attribute."""
    for conf, label in (("verified", "verified"), ("probable", "probable"), ("flagged", "flagged")):
        html = _render("partials/job_card.html", {"job": _job(), "confidence": conf})
        assert f'data-confidence="{conf}"' in html
        assert label in html


def test_dest_preview() -> None:
    html = _render("partials/dest_preview.html", {
        "dest": "/music/Radiohead/OK Computer (1997)/03 - Paranoid Android.ogg",
        "joins_existing": True,
        "canonical_album": "OK Computer",
        "asked_album": "Ok computer",
        "normalised_aa": None,
        "job_id": "job-1",
        "visibility_on": False,
        "is_private": False,
        "visibility_reason": "off",
        "visibility_locked": False,
        "in_album_batch": False,
        "is_single": False,
    })
    assert "Paranoid Android" in html
    assert "OK Computer" in html


def test_genre_list_filterable() -> None:
    html = _render("partials/genre_list.html", {
        "genres": [{"name": "Electronic", "count": 12}, {"name": "Jazz", "count": 3}],
        "untagged_count": 5,
    })
    assert "Electronic" in html
    assert 'data-genre-name="electronic"' in html
    assert 'href="/library/browse?genre=Electronic"' in html
    assert 'href="/library/browse?f=no_genre"' in html


def _edit_track(**over: Any) -> _Obj:
    base = {
        "id": "test:track:edit",
        "title": "Edit Me",
        "artist_id": "artist:1",
        "track_number": 3,
        "musicbrainz_recording_id": None,
        "tag_quality_score": 0.3,   # low → "Quality OK" control shows
        "quality_suppressed": False,
        "bitrate_suppressed": False,
        "genre": None,
        "artist": {"name": "Edit Artist"},
        "album": {"title": "Edit Album", "year": 2024,
                  "musicbrainz_release_id": None, "mb_release_group_id": None},
        "file": {"codec": "opus", "bitrate_kbps": 96, "has_cover_art": False,
                 "path": "/music/x.ogg", "provider_ref": "yt:abc"},
    }
    base.update(over)
    return _Obj(base)


def _edit_ctx(**over: Any) -> dict:
    ctx: dict[str, Any] = {
        "track": _edit_track(),
        "genre": None,
        "genres": [],
        "artist_names": ["Edit Artist"],
        "album_names": ["Edit Album"],
        "provider_ref": "yt:abc",
        "bitrate_kbps": 96,
        "min_bitrate_kbps": 128,
        "source_album_id": "",
        "row": "",
        "row_id": "browse-track_edit",
        "lyrics_status": None,
    }
    ctx.update(over)
    return ctx


def test_track_editor_renders() -> None:
    html = _render("partials/track_editor.html", _edit_ctx())
    assert 'value="Edit Me"' in html
    # Low quality + low bitrate → both suppression controls present
    assert "Details are fine" in html
    assert "Bitrate is fine" in html
    assert "from_edit=true" in html
    # Save answers with the row it was opened from
    assert 'hx-target="#browse-track_edit"' in html


def test_track_editor_suppressed() -> None:
    html = _render("partials/track_editor.html",
                   _edit_ctx(track=_edit_track(quality_suppressed=True, bitrate_suppressed=True)))
    assert "Check the details again" in html
    assert "Check the bitrate again" in html


def test_every_editor_field_has_a_label() -> None:
    html = _render("partials/track_editor.html", _edit_ctx())
    for name in ("title", "artist", "album", "year", "track_number", "genre", "mb_recording_id"):
        field = html[:html.index(f'name="{name}"')]
        assert field.rindex("<label") > field.rfind("</label>"), name


def test_dest_preview_single() -> None:
    html = _render("partials/dest_preview.html", {
        "dest": "/music/Singles/Aphex Twin/Avril 14th.ogg",
        "joins_existing": False,
        "canonical_album": None,
        "asked_album": "Recovery",
        "normalised_aa": None,
        "job_id": "job-1",
        "visibility_on": False,
        "is_private": False,
        "visibility_reason": "off",
        "visibility_locked": False,
        "in_album_batch": False,
        "is_single": True,
    })
    assert "single" in html.lower()


def _dest_vis_ctx(**over: Any) -> dict:
    ctx: dict[str, Any] = {
        "job_id": "job-1",
        "dest": "/music/_private/Eminem/Recovery (2010)/01 - Cold Wind Blows.ogg",
        "joins_existing": False,
        "canonical_album": None,
        "asked_album": "Recovery",
        "normalised_aa": None,
        "is_single": False,
        "visibility_on": True,
        "is_private": True,
        "visibility_reason": "artist_folder",
        "visibility_locked": False,
        "in_album_batch": False,
    }
    ctx.update(over)
    return ctx


def test_dest_preview_visibility_choice() -> None:
    html = _render("partials/dest_preview.html", _dest_vis_ctx())
    assert 'hx-post="/jobs/job-1/visibility"' in html
    assert re.search(r'aria-pressed="true"[^>]*>Only me<', html)
    assert re.search(r'aria-pressed="false"[^>]*>Everyone<', html)


def test_dest_preview_of_an_album_track_follows_the_album() -> None:
    html = _render("partials/dest_preview.html", _dest_vis_ctx(in_album_batch=True))
    assert "/visibility" not in html
    assert "Visible only to you" in html and "on the album" in html


def test_dest_preview_visibility_locked() -> None:
    html = _render("partials/dest_preview.html", _dest_vis_ctx(
        is_private=False, visibility_reason="compilation", visibility_locked=True,
    ))
    assert "/visibility" not in html
    assert "Visible to everyone, like every compilation" in html


# ── Lyrics panel ─────────────────────────────────────────────────────────────


def _lyrics_ctx(**over: Any) -> dict:
    ctx: dict[str, Any] = {
        "track": _Obj({"id": "track:lyr", "title": "Lyr", "duration_seconds": 200}),
        "lyrics_status": "synced",
        "lyrics_text": "[00:12.00] First line\n[00:15.50] Second line",
        "message": "",
        "message_kind": "ok",
        "sync_open": False,
    }
    ctx.update(over)
    return ctx


def test_lyrics_panel_synced_has_sync_preview() -> None:
    html = _render("partials/lyrics_panel.html", _lyrics_ctx())
    assert "Adjust the timing" in html
    assert 'data-scrubber="track:lyr"' in html   # the page's own player, not a second one
    assert 'name="offset"' in html
    assert 'value="offset"' in html  # Apply
    assert "data-lyrics-sync>" in html  # closed by default


def test_lyrics_panel_sync_open_after_offset() -> None:
    html = _render("partials/lyrics_panel.html", _lyrics_ctx(sync_open=True))
    assert "data-lyrics-sync open>" in html


@pytest.mark.parametrize("status", [None, "plain"])
def test_lyrics_panel_without_times_hides_sync(status: str | None) -> None:
    html = _render("partials/lyrics_panel.html", _lyrics_ctx(lyrics_status=status, lyrics_text=""))
    assert "Adjust the timing" not in html
    assert "Save lyrics" in html


# ── Artist credit mismatches (Library Health) ────────────────────────────────


def test_health_artist_credits_renders() -> None:
    html = _render("partials/health_artist_credits.html", {
        "tracks": [{
            "id": "track:vsq",
            "title": "Something I Can Never Have",
            "credit": "Vitamin String Quartet",
            "albumartist": "Ramin Djawadi",
            "album": "Westworld Season 2",
        }],
    })
    assert "Vitamin String Quartet" in html
    assert "Set to Ramin Djawadi" in html
    assert "Repair all" in html


def test_health_artist_credits_empty() -> None:
    html = _render("partials/health_artist_credits.html", {"tracks": []})
    assert "same artist as its album" in html
