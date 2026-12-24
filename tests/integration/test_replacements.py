"""Songs marked in the player, from the mark to the replaced file.

The mark must reach the right file, stay out of sight of someone who can't see it, and
last exactly as long as the song still has the wrong source.
"""
# ruff: noqa: F811 — pytest hands the imported fixtures in by name
from __future__ import annotations

import pytest
from sqlalchemy import select

from service.api.routes import tracks as track_routes
from service.api.routes.jobs import _job_list_ctx
from service.db.schema import (
    AcquisitionJobRow,
    AlbumAcquisitionJob,
    Artist,
    ReplacementRequest,
    Track,
)
from service.library.replacements import add_request, list_requests, settle_job
from tests.integration.test_api_v1 import (  # noqa: F401
    GUEST,
    NOW,
    OWNER,
    WANTED,
    _job,
    client,
    factory,
)

SONG = {"id": "nd-1", "title": "One", "artist": "Nirvana", "album": "Nevermind",
        "duration": 200, "reason": "studio"}
SECRET_SONG = {**SONG, "id": "nd-2", "artist": "Secret Band", "album": "Hush"}


@pytest.fixture
def queued(monkeypatch):
    class Pool:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def enqueued(*args, **kwargs):
        return None

    monkeypatch.setattr(track_routes, "arq_pool", Pool)
    monkeypatch.setattr(track_routes, "enqueue_acquire_track", enqueued)


async def _marks(client, headers=OWNER):
    return (await client.get("/api/v1/replacements", headers=headers)).json()["replacements"]


async def test_marking_twice_changes_the_reason(client, factory) -> None:
    first = (await client.post("/api/v1/replacements", json=SONG, headers=OWNER)).json()
    assert first["created"] is True
    assert first["replacement"]["state"] == "marked"

    again = await client.post(
        "/api/v1/replacements", json={**SONG, "reason": "explicit", "note": " LP cut "},
        headers=GUEST,
    )
    assert again.json()["created"] is False
    [mark] = await _marks(client)
    assert (mark["song_id"], mark["reason"], mark["note"]) == ("nd-1", "explicit", "LP cut")
    assert mark["requested_by"] == "owner"

    async with factory() as session:
        [item] = await list_requests(session)
    assert item.track.id == "nirvana-track"

    url = f"/api/v1/replacements/{mark['id']}"
    assert (await client.delete(url, headers=OWNER)).status_code == 204
    assert (await client.delete(url, headers=OWNER)).status_code == 404
    assert await _marks(client) == []


async def test_unknown_reason_is_refused(client) -> None:
    response = await client.post(
        "/api/v1/replacements", json={**SONG, "reason": "delete"}, headers=OWNER
    )
    assert response.status_code == 422


async def test_marks_on_the_private_library_stay_private(client) -> None:
    await client.post("/api/v1/replacements", json=SECRET_SONG, headers=OWNER)
    [mark] = await _marks(client)
    assert await _marks(client, GUEST) == []
    response = await client.delete(f"/api/v1/replacements/{mark['id']}", headers=GUEST)
    assert response.status_code == 404
    assert len(await _marks(client)) == 1


@pytest.mark.parametrize(("title", "artist", "album"), [
    ("One (feat. Somebody)", "Nirvana", "Nevermind"),
    ("one", "NIRVANA", None),
])
async def test_finds_the_track_despite_small_differences(factory, title, artist, album) -> None:
    async with factory() as session:
        row, _ = await add_request(
            session, song_id="x", title=title, artist=artist, album=album,
            duration_seconds=None, reason="other", note=None, user="owner", include_private=True,
        )
    assert row.track_id == "nirvana-track"


async def test_finds_an_artist_whose_name_starts_outside_ascii(factory) -> None:
    """SQLite's lower() leaves Ø alone, Python's doesn't."""
    async with factory() as session:
        track = await session.get(Track, "nirvana-track")
        artist = await session.get(Artist, track.artist_id)
        artist.name = "Ørjan Åse"
        track.artist_credit = None
        await session.commit()
        row, _ = await add_request(
            session, song_id="x", title="One", artist="Ørjan Åse", album=None,
            duration_seconds=None, reason="other", note=None, user="owner", include_private=True,
        )
    assert row.track_id == "nirvana-track"


async def test_same_title_by_somebody_else_is_no_match(factory) -> None:
    async with factory() as session:
        row, _ = await add_request(
            session, song_id="x", title="One", artist="U2", album="Achtung Baby",
            duration_seconds=None, reason="other", note=None, user="owner", include_private=True,
        )
        [item] = await list_requests(session)
    assert row.track_id is None
    assert item.track is None


async def test_studio_search_leaves_the_live_note_out(factory) -> None:
    async with factory() as session:
        for number, title in enumerate(("One (Live at Reading)", "One - Live", "Live Forever")):
            await add_request(
                session, song_id=str(number), title=title, artist="A", album=None,
                duration_seconds=None, reason="studio", note=None, user="owner",
                include_private=True,
            )
        found = {item.search_text for item in await list_requests(session)}
    assert found == {"A - One official audio", "A - Live Forever official audio"}


async def test_a_mark_lasts_until_its_replacement_is_placed(client, factory, queued) -> None:
    await client.post("/api/v1/replacements", json=SONG, headers=OWNER)
    [mark] = await _marks(client)

    page = await client.get("/jobs/list?view=jellysonic")
    assert "Studio version" in page.text
    assert "Nirvana - One official audio" in page.text

    response = await client.post(
        "/library/tracks/nirvana-track/queue-url-replacement",
        data={"url": "https://youtu.be/studio", "request_id": mark["id"]},
    )
    assert response.status_code == 200
    assert (await _marks(client))[0]["state"] == "downloading"
    again = await client.post("/api/v1/replacements", json=SONG, headers=OWNER)
    assert again.json()["replacement"]["state"] == "downloading"
    assert "Studio version" not in (await client.get("/jobs/list?view=jellysonic")).text

    async with factory() as session:
        job = (await session.execute(select(AcquisitionJobRow))).scalar_one()
        assert job.requested_by == "owner"
        # A failed download leaves the song as it was, so the mark is due again.
        job.state = "failed"
        await session.commit()
    assert (await _marks(client))[0]["state"] == "marked"

    async with factory() as session:
        await settle_job(session, job.id)
        await session.commit()
        assert (await session.execute(select(ReplacementRequest))).first() is None


async def test_dismissing_in_the_jobs_page(client) -> None:
    await client.post("/api/v1/replacements", json=SONG, headers=OWNER)
    [mark] = await _marks(client)
    page = await client.delete(f"/jobs/replacement-requests/{mark['id']}")
    assert "Nothing from Jellysonic" in page.text
    assert await _marks(client) == []


async def test_downloads_from_the_player_can_be_told_apart(client, factory) -> None:
    response = await client.post(f"/api/v1/albums/{WANTED}/download", headers=GUEST)
    assert response.json()["created"] is True
    async with factory() as session:
        album = (await session.execute(select(AlbumAcquisitionJob))).scalar_one()
        assert album.requested_by == "guest"
        album.state = "done"
        session.add_all([
            _job("album-track", "Nirvana", album_job_id=album.id),
            _job("own-song", "Nirvana", requested_by="owner"),
            _job("from-here", "Nirvana"),
            AlbumAcquisitionJob(id="mine", provider="ytdlp", album_ref="mbid:x", state="done",
                                policy="partial_ok", created_at=NOW, updated_at=NOW),
            _job("from-here-album", "Nirvana", album_job_id="mine"),
        ])
        await session.commit()

        everything = await _job_list_ctx(session, "review")
        web = await _job_list_ctx(session, "review", "web")
        player = await _job_list_ctx(session, "review", "jellysonic")
        # How that queue was linked to when it was a view of its own.
        old_link = await _job_list_ctx(session, "jellysonic")

    assert len(everything["review"]) == 4
    assert {job.id for job in web["review"]} == {"from-here", "from-here-album"}
    assert {job.id for job in player["review"]} == {"album-track", "own-song"}
    assert old_link["list_qs"] == player["list_qs"] == "view=review&origin=jellysonic"
    assert everything["origin_counts"] == {"all": 4, "web": 2, "jellysonic": 2}
    assert everything["show_origins"] is True
