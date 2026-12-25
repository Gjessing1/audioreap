"""Contracts for the Jobs triage queue and review-first ordering."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from jinja2 import Environment, FileSystemLoader
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from service.api.routes.jobs import (
    _REJECTION_META_KEY,
    _job_list_ctx,
    _jobs_origin,
    _jobs_view,
    _match_status,
    _reject_row,
    _restore_rejected_row,
    _source_summary,
)
from service.config import settings
from service.core.job_model import job_row_to_model
from service.core.models import TrackCandidate
from service.db.schema import AcquisitionJobRow, AlbumAcquisitionJob, Base


def _row(
    job_id: str,
    state: str,
    now: datetime,
    *,
    staging_path: Path | None = None,
    meta: dict[str, object] | None = None,
) -> AcquisitionJobRow:
    candidate = TrackCandidate(
        provider="ytdlp",
        provider_ref=f"https://youtu.be/{job_id}",
        title=f"Title {job_id}",
        artist="Test Artist",
    )
    return AcquisitionJobRow(
        id=job_id,
        provider="ytdlp",
        provider_ref=candidate.provider_ref,
        state=state,
        query=f"Test Artist - Title {job_id}",
        candidate_json=candidate.model_dump_json(),
        staging_path=str(staging_path) if staging_path else None,
        resolved_metadata_json=json.dumps(meta) if meta else None,
        created_at=now,
        updated_at=now,
    )


def test_review_and_completed_identity_uses_resolved_metadata() -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    for state in ("needs_review", "done"):
        job = job_row_to_model(_row("resolved", state, now, meta={
            "title": "Matched recording", "artist": "Matched artist", "album": "Matched album",
        }))
        assert job.track_ref.title == "Matched recording"
        assert job.track_ref.artist == "Matched artist"
        assert job.track_ref.album == "Matched album"
    # Until matching finishes, active work still describes the selected source.
    active = job_row_to_model(_row("active", "queued", now, meta={"title": "Not resolved yet"}))
    assert active.track_ref.title == "Title active"
    row = _row("single", "needs_review", now, meta={"album": None})
    candidate = TrackCandidate.model_validate_json(row.candidate_json)
    row.candidate_json = candidate.model_copy(update={"album": "Original source album"}).model_dump_json()
    assert job_row_to_model(row).track_ref.album is None


def test_review_identity_falls_back_for_old_or_malformed_metadata() -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    row = _row("legacy", "needs_review", now)
    for raw in (None, "broken-json", "[]", '{"album": "Album only"}'):
        row.resolved_metadata_json = raw
        job = job_row_to_model(row)
        assert job.track_ref.title == "Title legacy"
        assert job.track_ref.artist == "Test Artist"


async def test_default_queue_is_review_with_counts_and_risk_first_order(
    tmp_path: Path,
) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    now = datetime.now(UTC).replace(tzinfo=None)
    paths = {name: tmp_path / f"{name}.ogg" for name in ("flagged", "probable", "verified")}
    for path in paths.values():
        path.touch()

    common: dict[str, object] = {"title": "Track", "artist": "Artist"}
    async with sessions() as session:
        session.add_all([
            _row(
                "verified",
                "needs_review",
                now,
                staging_path=paths["verified"],
                meta={**common, "mb_match_source": "acoustid"},
            ),
            _row(
                "probable",
                "needs_review",
                now + timedelta(seconds=1),
                staging_path=paths["probable"],
                meta={**common, "mb_match_source": "text_search", "text_search_similarity": 0.7},
            ),
            _row(
                "flagged",
                "needs_review",
                now + timedelta(seconds=2),
                staging_path=paths["flagged"],
                meta={**common, "force_staging_reason": "Artist mismatch"},
            ),
            _row("active", "queued", now),
            _row("failed", "failed", now),
            _row("done", "done", now),
        ])
        await session.commit()
        ctx = await _job_list_ctx(session)

    await engine.dispose()
    assert ctx["jobs_view"] == "review"
    assert ctx["queue_counts"] == {
        "review": 3,
        "active": 1,
        "failed": 1,
        "completed": 1,
    }
    assert [group["job"].id for group in ctx["review_groups"]] == [
        "flagged",
        "probable",
        "verified",
    ]
    # Single tracks are one section of the list, with what each row says about its match.
    [section] = ctx["review_sections"]
    assert (section["type"], section["total_count"], section["flagged_count"]) == ("singles", 3, 1)
    assert [item["match"]["tone"] for item in section["jobs"]] == ["flagged", "probable", "verified"]
    # What can be approved together has a heading of its own, below what can't.
    assert [(p["title"], len(p["jobs"])) for p in section["parts"]] == [("Needs review", 2), ("Ready to approve", 1)]
    assert ctx["review_groups"][0]["reason"] == "Artist mismatch"
    assert "audio fingerprint confirmed" in ctx["review_groups"][2]["reason"]


async def test_explicit_failed_view_is_isolated_and_deep_linkable() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    now = datetime.now(UTC).replace(tzinfo=None)
    async with sessions() as session:
        session.add_all([
            _row("failed", "failed", now),
            _row("done", "done", now),
            _row("active", "downloading", now),
        ])
        await session.commit()
        ctx = await _job_list_ctx(session, "failed")

    templates = Path(__file__).parents[2] / "service" / "templates"
    html = Environment(
        loader=FileSystemLoader(str(templates)), autoescape=True
    ).get_template("partials/job_list.html").render(**ctx)
    await engine.dispose()

    assert ctx["jobs_view"] == "failed"
    assert [job.id for job in ctx["failed_jobs"]] == ["failed"]
    assert ctx["completed"] == []
    assert 'href="/jobs?view=failed"' in html
    assert 'aria-current="page"' in html
    assert "Title failed" in html
    assert "Title done" not in html


def test_queue_default_preference_and_interaction_contracts() -> None:
    assert _jobs_view(None, {"review": 2, "active": 4, "failed": 1, "completed": 9}) == "review"
    assert _jobs_view(None, {"review": 0, "active": 4, "failed": 1, "completed": 9}) == "active"
    assert _jobs_view("completed", {"review": 2, "active": 4, "failed": 1, "completed": 9}) == "completed"

    # Where a job was asked for is a filter, and the old address of that queue still works.
    assert _jobs_origin("jellysonic", None) == ("review", "jellysonic")
    assert _jobs_origin("failed", "web") == ("failed", "web")
    assert _jobs_origin(None, "elsewhere") == (None, "all")

    root = Path(__file__).parents[2]
    app_js = (root / "service" / "static" / "app.js").read_text()
    review = (root / "service" / "templates" / "partials" / "review_card.html").read_text()
    queue = (root / "service" / "templates" / "partials" / "job_list.html").read_text()
    jobs_js = (root / "service" / "static" / "jobs.js").read_text()
    # Approving or rejecting is never one key press away.
    for script in (app_js, jobs_js):
        assert "_focusedReviewCard" not in script
        assert "event.key === 'a'" not in script and "event.key === 'r'" not in script
    assert "reviewSettled" in jobs_js
    assert 'name="advance" value="next"' in review
    assert "data-requires-job-selection disabled" in queue
    assert "window.confirm" not in app_js
    assert "requestConfirmation" in app_js

    base = (root / "service" / "templates" / "base.html").read_text()
    assert 'id="confirm-dialog"' in base
    assert 'aria-labelledby="confirm-dialog-title"' in base


def test_rejected_staging_file_can_be_restored_to_review(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "staging_dir", tmp_path)
    now = datetime.now(UTC).replace(tzinfo=None)
    original = tmp_path / "job-1" / "track.ogg"
    original.parent.mkdir()
    original.write_bytes(b"audio")
    row = _row(
        "reject-me",
        "needs_review",
        now,
        staging_path=original,
        meta={"title": "Track", "artist": "Artist"},
    )

    is_enrichment, can_restore = _reject_row(row)

    assert not is_enrichment
    assert can_restore
    assert row.state == "failed"
    assert row.staging_path is None
    assert not original.exists()
    rejection = json.loads(row.resolved_metadata_json)[_REJECTION_META_KEY]
    trashed = Path(rejection["trash_path"])
    assert trashed.read_bytes() == b"audio"
    assert rejection["original_path"] == str(original)

    _restore_rejected_row(row)

    assert row.state == "needs_review"
    assert row.failure_class is None
    assert row.error is None
    assert row.staging_path == str(original)
    assert original.read_bytes() == b"audio"
    assert _REJECTION_META_KEY not in json.loads(row.resolved_metadata_json)


def test_rejecting_enrichment_never_trashes_library_file(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "staging_dir", tmp_path / "staging")
    now = datetime.now(UTC).replace(tzinfo=None)
    library_file = tmp_path / "music" / "track.ogg"
    library_file.parent.mkdir()
    library_file.write_bytes(b"library audio")
    row = _row(
        "enrichment",
        "needs_review",
        now,
        staging_path=library_file,
        meta={"is_enrichment": True, "title": "Track"},
    )

    is_enrichment, can_restore = _reject_row(row)

    assert is_enrichment
    assert not can_restore
    assert library_file.read_bytes() == b"library audio"
    assert row.state == "failed"


def _classify(tmp_path: Path, meta: dict[str, object]) -> tuple[str, str | None]:
    from service.api.routes.jobs import _classify_review_confidence

    staged = tmp_path / "staged.ogg"
    staged.touch()
    now = datetime.now(UTC).replace(tzinfo=None)
    row = _row("j", "needs_review", now, staging_path=staged, meta=meta)
    return _classify_review_confidence(row, meta)


def test_locked_recording_confirmed_by_fingerprint_is_verified(tmp_path: Path) -> None:
    """A locked recording the fingerprint agreed with is the strongest evidence
    the pipeline produces, and must grade "verified".

    Regression: the classifier keyed off `mb_match_source == "acoustid"`, which
    Path B sets only when the fingerprint *rescued* a text match scoring below
    threshold. Path A keeps `mb_match_source == "locked_recording"` however well
    the fingerprint confirmed it, so every album-batch track graded amber while
    Path B's weakest rescues graded green — the signal read backwards.
    """
    confidence, flag_reason = _classify(tmp_path, {
        "mb_match_source": "locked_recording",
        "mb_from_acoustid": True,
        "acoustid_confidence": 0.97,
    })
    assert confidence == "verified"
    assert flag_reason is None


def test_locked_recording_without_fingerprint_stays_probable(tmp_path: Path) -> None:
    """No fingerprint agreement means the coordinator's pick is unconfirmed."""
    confidence, _ = _classify(tmp_path, {
        "mb_match_source": "locked_recording",
        "mb_from_acoustid": False,
    })
    assert confidence == "probable"


def test_flag_still_wins_over_fingerprint_confirmation(tmp_path: Path) -> None:
    """A wrong-track gate outranks the fingerprint — the review gate is not
    something a confirmation signal may talk its way past."""
    confidence, flag_reason = _classify(tmp_path, {
        "mb_match_source": "locked_recording",
        "mb_from_acoustid": True,
        "force_staging_reason": "Title mismatch: expected “A”, got “B”",
    })
    assert confidence == "flagged"
    assert flag_reason is not None


def test_path_b_acoustid_rescue_still_verified(tmp_path: Path) -> None:
    """The pre-existing Path B behaviour is unchanged."""
    confidence, _ = _classify(tmp_path, {
        "mb_match_source": "acoustid",
        "mb_from_acoustid": True,
    })
    assert confidence == "verified"


def test_source_summary_uses_raw_video_title_for_legacy_jobs() -> None:
    row = _row("source", "needs_review", datetime.now(UTC))
    candidate = json.loads(row.candidate_json)
    candidate["raw_metadata"] = {
        "title": "Test Artist - The Original Upload (Live)",
        "channel": "Official Channel", "duration": 201,
    }
    row.candidate_json = json.dumps(candidate)
    src = _source_summary(row, {})
    assert src["title"] == "Test Artist - The Original Upload (Live)"
    assert src["url"] == row.provider_ref
    assert src["channel"] == "Official Channel"
    assert src["duration"] == "3:21"

    # A replacement must never inherit the old video's identity.
    src = _source_summary(row, {"source_url": "https://youtu.be/replacement"})
    assert src["title"] == ""
    assert src["channel"] == ""


def test_source_summary_does_not_invent_original_title_or_link() -> None:
    row = _row("source", "needs_review", datetime.now(UTC))
    row.provider_ref = "ytsearch1:Artist Desired Track"
    assert _source_summary(row, {}) is None
    src = _source_summary(row, {"source_url": "javascript:alert(1)", "source_title": "Upload"})
    assert src["url"] == ""
    assert src["title"] == "Upload"


def test_match_status_says_one_thing_per_track() -> None:
    def status(confidence: str, meta: dict[str, object], flag: str | None = None, staged: bool = True):
        found = _match_status(confidence, flag, meta, staged=staged)
        return found["tone"], found["label"], found["percent"]

    fingerprint = {"mb_match_source": "locked_recording", "mb_from_acoustid": True, "acoustid_confidence": .97}
    assert status("verified", fingerprint) == ("verified", "Fingerprint match", 97)
    # A warning is not softened by the score next to it.
    assert status("flagged", fingerprint, "Expected 3:44, got 2:30") == ("flagged", "Check this track", None)
    text = {"mb_match_source": "text_search", "text_search_similarity": .93}
    assert status("verified", text) == ("verified", "Strong match", 93)
    assert status("probable", {"mb_match_source": "locked_recording"}) == ("probable", "Not confirmed", None)
    assert status("verified", {"mb_match_source": "manual"})[1] == "Linked by you"
    assert status("probable", {}) == ("probable", "No match", None)
    assert status("flagged", fingerprint, "Staging file missing", staged=False)[1] == "File missing"
    enrichment = {"is_enrichment": True, "title": "New", "current_title": "Old"}
    assert status("probable", enrichment) == ("probable", "Suggested metadata", None)
    assert _match_status("probable", None, enrichment, staged=True)["short"] == "1 suggested change"


async def test_an_album_is_one_section_with_its_flagged_tracks_first(tmp_path: Path) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    now = datetime.now(UTC).replace(tzinfo=None)
    async with sessions() as session:
        session.add(AlbumAcquisitionJob(
            id="album", provider="musicbrainz", album_ref="mbid:x", album_title="Discovery",
            album_artist="Daft Punk", state="done", created_at=now, updated_at=now))
        for number in (3, 1, 2):
            path = tmp_path / f"{number}.ogg"
            path.touch()
            row = _row(f"t{number}", "needs_review", now, staging_path=path, meta={
                "title": f"Track {number}", "artist": "Daft Punk", "track_number": number,
                "mb_from_acoustid": True, "force_staging_reason": "Too long" if number == 3 else None})
            row.album_job_id = "album"
            session.add(row)
        await session.commit()
        ctx = await _job_list_ctx(session, "review")
    await engine.dispose()
    [album] = ctx["review_sections"]
    assert (album["title"], album["artist"]) == ("Discovery", "Daft Punk")
    assert [item["job"].id for item in album["jobs"]] == ["t3", "t1", "t2"]
    assert album["clean_ids"] == ["t1", "t2"]


def test_a_wrong_length_is_said_as_the_difference_and_other_warnings_stay() -> None:
    from service.api.routes.jobs import _match_status

    wrong = "Duration mismatch: expected 4:58, got 3:12 — may be a different version"
    alone = _match_status("flagged", wrong, {}, staged=True, delta=-106)
    assert alone["label"] == "Duration mismatch"
    assert alone["short"] == "1 minute 46 seconds shorter than expected"
    assert alone["lines"] == ["Downloaded version is 1 minute 46 seconds shorter. It may be another version of the song."]
    both = _match_status("flagged", f"{wrong} | Something else", {}, staged=True, delta=-106)
    assert both["label"] == "2 things to check" and both["lines"][1:] == ["Something else"]
    # Without the measured difference, what the pipeline wrote has both lengths.
    assert _match_status("flagged", wrong, {}, staged=True)["lines"] == alone["lines"]


def test_one_length_for_the_warning_the_comparison_and_the_player(tmp_path) -> None:
    from types import SimpleNamespace

    from service.api.routes.jobs import _downloaded_seconds

    gone = SimpleNamespace(staging_path=str(tmp_path / "gone.ogg"))
    assert _downloaded_seconds(gone, {"file_duration_seconds": 192, "source_duration_seconds": 298}) == 192
    assert _downloaded_seconds(gone, {"source_duration_seconds": 298}) == 298
    assert _downloaded_seconds(gone, {}) is None
