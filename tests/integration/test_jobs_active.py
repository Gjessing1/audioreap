"""Jobs → Active lists what is running and nothing else, and every count on the page
is the number of things its tab shows."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from service.api.routes import discography, jobs
from service.config import settings
from service.db.schema import AcquisitionJobRow, AlbumAcquisitionJob, Base, PlaylistImport
from service.db.session import get_session

NOW = datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def client(sessions):
    async def session_dep():
        async with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(jobs.router)
    app.dependency_overrides[get_session] = session_dep
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


def _album(id_: str, state: str, tracks: int | None = None, age: timedelta = timedelta(), **extra):
    return AlbumAcquisitionJob(
        id=id_, provider="ytdlp", album_ref=f"mbid:{id_}", album_title=f"Album {id_}",
        album_artist="Artist", track_count=tracks, state=state,
        created_at=NOW - age, updated_at=NOW - age, **extra,
    )


def _track(id_: str, state: str, album: str | None = None, playlist: str | None = None, **extra):
    return AcquisitionJobRow(
        id=id_, provider="ytdlp", provider_ref=f"https://youtu.be/{id_}", state=state, query=f"Track {id_}",
        album_job_id=album, playlist_import_id=playlist, created_at=NOW, updated_at=NOW, **extra,
    )


async def _add(sessions, *rows) -> None:
    async with sessions() as session:
        session.add_all(rows)
        await session.commit()


async def _ctx(sessions, view: str, origin: str | None = None) -> dict:
    async with sessions() as session:
        return await jobs._job_list_ctx(session, view, origin)


async def test_only_albums_with_running_tracks_are_active(sessions, client) -> None:
    await _add(
        sessions,
        _album("busy", "running", 4), _track("a", "downloading", "busy"), _track("b", "done", "busy"),
        _track("c", "needs_review", "busy"), _track("d", "failed", "busy"),
        _album("waits", "running", 1), _track("e", "needs_review", "waits"),   # only the user is missing
        _album("rejected", "failed", 2),                                       # its tracks were dismissed
        _album("lost", "queued", None, timedelta(days=90)),
        PlaylistImport(id="settled", url="u", title="Settled", source="youtube", track_count=1,
                       created_at=NOW, updated_at=NOW),
        _track("f", "done", playlist="settled"),
    )
    ctx = await _ctx(sessions, "active")
    assert [b["id"] for b in ctx["album_batches"]] == ["busy"]
    assert ctx["playlist_batches"] == [] and ctx["album_placeholders"] == []
    assert ctx["queue_counts"] == {"review": 2, "active": 1, "failed": 1, "completed": 2}
    batch = ctx["album_batches"][0]
    assert (batch["settled"], batch["total"]) == (3, 4)

    html = (await client.get("/jobs/list?view=active")).text
    assert 'aria-valuenow="3"' in html and "3 of 4 downloaded" in html
    assert "0 " not in html.split('id="album-busy"')[1].split("</header>")[0].replace("100 ", "")
    assert "Album waits" not in html and "Album rejected" not in html and "Settled" not in html


async def test_album_jobs_show_disc_numbers_even_when_only_disc_two_is_left(sessions, client) -> None:
    def position(disc, track):
        return json.dumps({"disc_number": disc, "track_number": track})

    await _add(
        sessions, _album("set", "running", 5),
        _track("one", "queued", "set", candidate_json=position(1, 1)),
        _track("two", "downloading", "set", candidate_json=position(2, 1)),
        _track("done", "done", "set", resolved_metadata_json=position(1, 2)),
        _track("later", "needs_review", "set", resolved_metadata_json=position(2, 3)),
        _track("earlier", "needs_review", "set", candidate_json=position(2, 2)),
    )
    active = (await client.get("/jobs/list?view=active")).text
    assert active.index("Disc 1") < active.index('id="job-one"') < active.index("Disc 2") < active.index('id="job-two"')

    review = (await client.get("/jobs/list?view=review")).text
    assert "Disc 2 · Needs review (2)" in review
    assert "Disc 1" not in review
    assert review.index('id="job-earlier"') < review.index('id="job-later"')


async def test_nothing_running_says_so_and_points_to_review(sessions, client) -> None:
    await _add(sessions, _album("waits", "running", 1), _track("e", "needs_review", "waits"))
    html = (await client.get("/jobs/list?view=active")).text
    assert "Nothing is downloading" in html
    assert "Review 1 track<" in html


async def test_an_album_without_its_track_list_is_one_thing_in_one_tab(sessions, client, monkeypatch) -> None:
    await _add(sessions, _album("new", "queued"), _album("broken", "failed", None, requested_by="someone"))
    active, failed = await _ctx(sessions, "active"), await _ctx(sessions, "failed")
    assert [p["album_job_id"] for p in active["album_placeholders"]] == ["new"]
    assert [p["album_job_id"] for p in failed["album_placeholders"]] == ["broken"]
    assert active["queue_counts"]["active"] == active["queue_counts"]["failed"] == 1
    assert (await _ctx(sessions, "failed", "web"))["queue_counts"]["failed"] == 0

    redis = AsyncMock()
    monkeypatch.setattr("arq.create_pool", AsyncMock(return_value=redis))
    html = (await client.post("/jobs/albums/broken/retry?view=failed")).text
    assert "Nothing has failed" in html
    redis.enqueue_job.assert_awaited_once()
    async with sessions() as session:
        assert (await session.get(AlbumAcquisitionJob, "broken")).state == "queued"


async def test_a_failed_album_can_be_removed_but_a_running_one_cannot(sessions, client) -> None:
    await _add(sessions, _album("new", "queued"), _album("broken", "failed"), _album("old", "failed", 3))
    for id_ in ("new", "broken", "old"):
        assert (await client.delete(f"/jobs/albums/{id_}?view=failed")).status_code == 200
    async with sessions() as session:
        assert await session.get(AlbumAcquisitionJob, "new")
        assert await session.get(AlbumAcquisitionJob, "old")
        assert await session.get(AlbumAcquisitionJob, "broken") is None


async def test_who_sees_an_album_is_decided_once_for_all_its_tracks(
    sessions, client, monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(settings, "music_dir", tmp_path)
    monkeypatch.setattr(settings, "private_subdir", "_private")
    meta = json.dumps({"title": "T", "artist": "Artist", "album": "Album", "ext": "ogg"})
    await _add(
        sessions, _album("album", "running", 2),
        *(_track(id_, "needs_review", "album", resolved_metadata_json=meta) for id_ in ("a", "b")),
        _track("done", "done", "album", resolved_metadata_json=meta),
    )
    html = (await client.get("/jobs/list?view=review")).text
    assert '<option value="shared" selected>' in html
    response = await client.post("/jobs/albums/album/visibility?view=review", data={"visibility": "private"})
    assert '<option value="private" selected>' in response.text
    assert response.headers["HX-Trigger"] == "audioreap-visibility"
    async with sessions() as session:
        stored = {id_: json.loads((await session.get(AcquisitionJobRow, id_)).resolved_metadata_json)
                  for id_ in ("a", "b", "done")}
    assert [stored[id_].get("visibility") for id_ in ("a", "b", "done")] == ["private", "private", None]
    preview = (await client.get("/jobs/a/dest-preview")).text
    assert "Visible only to you" in preview and "/_private/" in preview
    assert (await client.post("/jobs/albums/album/visibility", data={"visibility": "?"})).status_code == 400
    assert (await client.post("/jobs/albums/none/visibility", data={"visibility": "shared"})).status_code == 404


async def test_retry_all_includes_albums(sessions, client, monkeypatch) -> None:
    await _add(sessions, _album("broken", "failed"))
    retried = AsyncMock(return_value=[])
    monkeypatch.setattr(jobs, "enqueue_albums_again", retried)
    assert (await client.post("/jobs/retry-all-failed?view=failed")).status_code == 200
    assert [row.id for row in retried.await_args.args[1]] == ["broken"]
    assert discography.enqueue_albums_again is not retried
