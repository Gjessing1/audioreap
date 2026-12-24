"""Reviewing over HTTP: from a track's own review, from its row, and a whole album."""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from service.acquisition import pipeline
from service.api.routes import jobs
from service.config import settings
from service.db.schema import AcquisitionJobRow, Base
from service.db.session import get_session

NOW = datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture
async def placed(monkeypatch) -> dict[str, dict]:
    """What each approval was asked to save; tagging and moving have tests of their own."""
    calls: dict[str, dict] = {}

    async def place(job_id, overrides, session, **kwargs):
        if overrides.get("title") == "Broken":
            raise RuntimeError("Disk full")
        calls[job_id] = overrides
        row = await session.get(AcquisitionJobRow, job_id)
        row.state, row.staging_path = "done", None
        return Path("/music/x.ogg")

    @asynccontextmanager
    async def no_redis():
        yield None

    async def no_scans(*args):
        return None

    monkeypatch.setattr(pipeline, "place_approved_track", place)
    monkeypatch.setattr(jobs, "_approval_redis", no_redis)
    monkeypatch.setattr(jobs, "_do_scans", no_scans)
    return calls


@pytest.fixture
async def client(tmp_path: Path, monkeypatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings, "staging_dir", tmp_path / "staging")
    monkeypatch.setattr(settings, "cache_dir", tmp_path / "cache")
    monkeypatch.setattr(settings, "music_dir", tmp_path / "music")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        for name in ("one", "two"):
            path = tmp_path / "staging" / name / "track.ogg"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"audio")
            session.add(AcquisitionJobRow(
                id=name, provider="ytdlp", provider_ref="ref", state="needs_review", query="q",
                staging_path=str(path), created_at=NOW, updated_at=NOW,
                resolved_metadata_json=json.dumps({"title": name.title(), "artist": "Artist"})))
        await session.commit()

    async def session_dep():
        async with factory() as session:
            yield session

    app = FastAPI()
    app.include_router(jobs.router)
    app.dependency_overrides[get_session] = session_dep
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http
    await engine.dispose()


def _settled(response) -> dict:
    return json.loads(response.headers["HX-Trigger-After-Swap"])["reviewSettled"]


async def test_approving_from_the_list_keeps_the_staged_metadata(client, placed) -> None:
    """A swipe sends no fields. They used to be read as cleared, and the track was
    saved without title or artist."""
    response = await client.post("/jobs/one/approve", headers={"HX-Target": "job-one"})
    assert response.status_code == 200
    assert placed == {"one": {}}
    assert "One" in response.text


async def test_saving_from_a_review_moves_on(client, placed) -> None:
    response = await client.post(
        "/jobs/one/approve", headers={"HX-Target": "review-one"},
        data={"title": "Better", "album": "", "advance": "next"})
    assert response.text == ""
    assert _settled(response) == {"jobId": "one", "openNext": True}
    # An emptied field is a decision; one that was not sent is not.
    assert placed == {"one": {"title": "Better", "album": None}}


async def test_a_failed_save_says_why_where_it_was_pressed(client, placed) -> None:
    review = await client.post(
        "/jobs/one/approve", headers={"HX-Target": "review-one"}, data={"title": "Broken"})
    assert "Not saved: Disk full" in review.text
    assert 'id="review-one"' in review.text
    # Shown as a message too: the user may already be on the next track.
    assert review.headers["X-Feedback-Level"] == "error"
    row = await client.post(
        "/jobs/one/approve", headers={"HX-Target": "job-one"}, data={"title": "Broken"})
    assert 'id="job-one"' in row.text
    assert row.headers["X-Feedback-Level"] == "error"
    assert "Disk full" in row.headers["X-Feedback-Message"]


async def test_approving_several_saves_edits_left_in_their_reviews(client, placed) -> None:
    response = await client.post("/jobs/batch-approve?view=review", data={
        "job_id": ["one", "two"],
        "edits": json.dumps({"two": {"genre": "House", "state": "done"}, "other": {"title": "X"}}),
    })
    assert response.status_code == 200
    assert placed == {"one": {}, "two": {"genre": "House"}}
    assert (await client.post("/jobs/batch-approve", data={"job_id": "one", "edits": "{"})).status_code == 400


async def test_rejecting_in_a_review_can_be_undone(client) -> None:
    response = await client.post("/jobs/one/reject", headers={"HX-Target": "review-one"})
    assert _settled(response)["jobId"] == "one"
    undo = response.headers["X-Feedback-Undo"]
    assert undo == "/jobs/one/restore"
    assert 'id="job-one"' in (await client.post(undo)).text


async def test_a_track_settled_elsewhere_has_no_review(client, placed) -> None:
    await client.post("/jobs/one/approve", headers={"HX-Target": "job-one"})
    response = await client.get("/jobs/one/review-card", headers={"HX-Target": "job-detail"})
    assert response.status_code == 200
    assert "no longer waiting for review" in response.text
    assert "data-review-close" in response.text


async def test_the_list_opens_a_linked_review(client) -> None:
    assert 'data-open-job="one"' in (await client.get("/jobs?job=one")).text
    assert 'data-open-job=""' in (await client.get("/jobs?job=gone")).text


async def test_review_cover_is_the_one_the_file_will_get(client, monkeypatch) -> None:
    from service.metadata import artwork
    asked = []

    async def fetch(**kwargs):
        asked.append(kwargs["release_mbid"])
        return None

    monkeypatch.setattr(artwork, "fetch_artwork", fetch)
    monkeypatch.setattr(jobs, "_no_cover", {})
    # Nothing to look a cover up by, so nothing is asked.
    assert (await client.get("/jobs/one/cover-art?size=128")).status_code == 404
    assert asked == []
