"""The JSON API, end to end through the real app and its middleware.

Two things matter more than the shapes. The path is exempt from every gate in front of
the app, so each route must refuse a caller Navidrome doesn't vouch for. And one of the
two users can't see the private library in Navidrome, so the API must not tell them.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from service.api.routes import discography
from service.api.routes import jobs as job_routes
from service.api.v1 import ROUTERS, api_app, auth, discovery
from service.config import settings
from service.db import session as session_module
from service.db.schema import (
    AcquisitionJobRow,
    Album,
    AlbumAcquisitionJob,
    Artist,
    Base,
    Track,
    TrackFile,
)
from service.main import app
from service.metadata import artwork, musicbrainz, revalidate
from service.metadata.musicbrainz import MBReleaseGroup, MBReleaseTracks, MBTrack

NOW = datetime.now(UTC).replace(tzinfo=None)
ARTIST = "5b11f4ce-a62d-471e-81fc-a69a8278c7da"
SECRET_ARTIST = "5b11f4ce-a62d-471e-81fc-a69a8278c7db"
OWNED, WANTED, SECRET = (f"1b022e01-4da6-387b-8658-8678046e4ce{n}" for n in range(3))
REC_A, REC_B = (f"2b022e01-4da6-387b-8658-8678046e4ce{n}" for n in range(2))

OWNER = {"Authorization": "Subsonic u=owner&t=good&s=salt"}
GUEST = {"Authorization": "Subsonic u=guest&t=good&s=salt"}


async def _fake_navidrome(params: dict[str, str]) -> set[str]:
    if params.get("p") == "server" or (params["u"], params.get("t")) == ("owner", "good"):
        return {"1", "2"}
    if params.get("t") == "good":
        return {"1"}
    raise auth._BadSignInError("40")


def _artist(artist_id: str, name: str, mbid: str) -> Artist:
    return Artist(id=artist_id, name=name, musicbrainz_artist_id=mbid,
                  created_at=NOW, updated_at=NOW)


def _job(job_id: str, artist: str, state: str = "needs_review", **extra) -> AcquisitionJobRow:
    return AcquisitionJobRow(
        id=job_id, provider="ytdlp", provider_ref=f"https://youtu.be/{job_id}", state=state,
        candidate_json=json.dumps({"provider": "ytdlp", "provider_ref": job_id,
                                   "title": job_id, "artist": artist}),
        resolved_metadata_json=json.dumps({"title": job_id, "artist": artist,
                                           "albumartist": artist}),
        created_at=NOW, updated_at=NOW, **extra,
    )


@pytest.fixture
async def factory(tmp_path: Path, monkeypatch):  # type: ignore[misc]
    for name in ("music", "data", "cache", "staging"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(settings, "music_dir", tmp_path / "music")
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(settings, "cache_dir", tmp_path / "cache")
    monkeypatch.setattr(settings, "staging_dir", tmp_path / "staging")
    monkeypatch.setattr(settings, "private_subdir", "_private")
    monkeypatch.setattr(settings, "navidrome_user", "owner")
    monkeypatch.setattr(settings, "navidrome_password", "server")
    monkeypatch.setattr(settings, "api_users", "owner, Guest")
    monkeypatch.setattr(auth, "_music_folders", _fake_navidrome)
    auth._checked.clear()
    revalidate._running.clear()

    public = tmp_path / "music/Nirvana/Nevermind/01.ogg"
    secret = tmp_path / "music/_private/Secret Band/Hush/01.ogg"
    for path in (public, secret):
        path.parent.mkdir(parents=True)
        path.touch()

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'api.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    made = async_sessionmaker(engine, expire_on_commit=False)
    async with made() as session, session.begin():
        for key, name, mbid, rg_id, path in (
            ("nirvana", "Nirvana", ARTIST, OWNED, public),
            ("secret", "Secret Band", SECRET_ARTIST, SECRET, secret),
        ):
            session.add(_artist(key, name, mbid))
            session.add(Album(id=f"{key}-album", title="Nevermind" if key == "nirvana" else "Hush",
                              artist_id=key, mb_release_group_id=rg_id,
                              created_at=NOW, updated_at=NOW))
            session.add(Track(id=f"{key}-track", title="One", artist_id=key,
                              album_id=f"{key}-album", created_at=NOW, updated_at=NOW))
            session.add(TrackFile(track_id=f"{key}-track", path=str(path), codec="opus",
                                  container="ogg", created_at=NOW))

    async def override_session():  # type: ignore[override]
        async with made() as s:
            yield s

    monkeypatch.setitem(api_app.dependency_overrides, session_module.get_session, override_session)
    monkeypatch.setattr(session_module, "AsyncSessionLocal", made)

    def releases(mbid, cache_dir, max_age):
        if mbid == SECRET_ARTIST:
            return "Secret Band", [MBReleaseGroup(SECRET, "Hush", 2001, "Album")]
        return "Nirvana", [MBReleaseGroup(OWNED, "Nevermind", 1991, "Album"),
                           MBReleaseGroup(WANTED, "In Utero", 1993, "Album")]

    def tracks(rg_id, cache_dir, max_age):
        artist, title = {OWNED: ("Nirvana", "Nevermind"), WANTED: ("Nirvana", "In Utero"),
                         SECRET: ("Secret Band", "Hush")}[rg_id]
        return MBReleaseTracks(title, "rel", 1993, [
            MBTrack(1, "One", 200, REC_A, artist=artist),
            MBTrack(2, "Two", 210, REC_B, artist=artist),
        ], artist=artist, artist_id=ARTIST)

    monkeypatch.setattr(discovery, "get_artist_release_groups", releases)
    monkeypatch.setattr(discovery, "get_release_group_tracks", tracks)

    class Pool:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def zrem(self, *args):
            return 0

    async def enqueued(*args, **kwargs):
        return None

    monkeypatch.setattr(discography, "arq_pool", Pool)
    monkeypatch.setattr(discography, "enqueue_album_from_mb", enqueued)
    monkeypatch.setattr(job_routes, "arq_pool", Pool)
    monkeypatch.setattr(job_routes, "enqueue_acquire_track", enqueued)

    @asynccontextmanager
    async def no_redis():
        yield None  # approvals proceed unlocked, as they do when Redis is down

    monkeypatch.setattr(job_routes, "_approval_redis", no_redis)
    yield made
    await asyncio.gather(*revalidate._running.values())
    await engine.dispose()


@pytest.fixture
async def client(factory):  # type: ignore[misc]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


# ── The gate ──────────────────────────────────────────────────────────────────

async def test_no_route_answers_without_a_sign_in(client, monkeypatch) -> None:
    """Walks the router, so a route added later can't forget its check."""
    monkeypatch.setattr(settings, "ui_password", "hunter2")  # and basic auth isn't in the way
    routes = [r for router in ROUTERS for r in router.routes if isinstance(r, APIRoute)]
    assert len(routes) > 15
    for route in routes:
        path = route.path
        for name, value in (("album_id", WANTED), ("release_group_id", WANTED),
                            ("artist_id", ARTIST), ("recording_id", REC_A),
                            ("job_id", "x"), ("genre", "rock")):
            path = path.replace(f"{{{name}}}", value)
        for method in route.methods:
            for headers in ({}, {"Authorization": "Subsonic u=owner&t=bad&s=salt"},
                            {"Authorization": "Basic b3duZXI6aHVudGVyMg=="}):
                response = await client.request(
                    method, f"/api/v1{path}?q=abc&name=abc&ids={WANTED}", headers=headers, json={}
                )
                assert response.status_code in (401, 403), (method, path, response.status_code)
                assert "www-authenticate" not in response.headers


async def test_only_named_users_get_in(client, monkeypatch) -> None:
    stranger = {"Authorization": "Subsonic u=homepage&t=good&s=salt"}
    assert (await client.get("/api/v1/me", headers=stranger)).status_code == 403
    assert (await client.get("/api/v1/me", headers=GUEST)).json() == {"user": "guest"}

    auth._checked.clear()
    monkeypatch.setattr(settings, "api_users", "")
    assert (await client.get("/api/v1/me", headers=GUEST)).status_code == 403
    assert (await client.get("/api/v1/me", headers=OWNER)).status_code == 200


async def test_an_outage_is_not_a_refused_sign_in(client, monkeypatch) -> None:
    monkeypatch.undo()
    monkeypatch.setattr(settings, "navidrome_url", "http://127.0.0.1:1")
    auth._checked.clear()
    assert (await client.get("/api/v1/me", headers=OWNER)).status_code == 503


async def test_the_tv_can_call_it_and_the_web_ui_stays_closed(client) -> None:
    preflight = {"Origin": "null", "Access-Control-Request-Method": "POST",
                 "Access-Control-Request-Headers": "authorization"}
    allowed = await client.options(f"/api/v1/albums/{WANTED}/download", headers=preflight)
    assert allowed.status_code == 200
    assert allowed.headers["access-control-allow-origin"] == "*"
    assert "authorization" in allowed.headers["access-control-allow-headers"]
    refused = await client.get("/api/v1/me", headers={"Origin": "null"})
    assert refused.headers["access-control-allow-origin"] == "*"  # or the 401 is unreadable

    page = await client.get("/healthz", headers={"Origin": "null"})
    assert "access-control-allow-origin" not in page.headers


# ── Discovery ─────────────────────────────────────────────────────────────────

async def test_an_artist_page_says_where_each_album_stands(client) -> None:
    body = (await client.get(f"/api/v1/artists/{ARTIST}", headers=OWNER)).json()

    assert body["name"] == "Nirvana" and body["in_library"] is True
    states = {a["title"]: a["status"]["state"] for a in body["albums"]}
    assert states == {"Nevermind": "in_library", "In Utero": "missing"}
    assert body["albums"][0]["library"]["title"] == "Nevermind"
    assert body["albums"][1]["library"] is None


async def test_the_private_library_is_invisible_to_who_cannot_see_it(client, factory) -> None:
    async with factory() as session, session.begin():
        session.add(_job("hush", "Secret Band"))
        session.add(_job("lithium", "Nirvana"))

    def states(body):
        return [a["status"]["state"] for a in body["albums"]]

    page = f"/api/v1/artists/{SECRET_ARTIST}"
    assert states((await client.get(page, headers=OWNER)).json()) == ["in_library"]
    guest = (await client.get(page, headers=GUEST)).json()
    assert states(guest) == ["missing"] and guest["in_library"] is False

    album = (await client.get(f"/api/v1/albums/{SECRET}", headers=GUEST)).json()
    assert not any(t["in_library"] for t in album["tracks"])
    assert (await client.post(f"/api/v1/albums/{SECRET}/download", headers=GUEST)).status_code == 409

    async def queue(headers):
        body = (await client.get("/api/v1/jobs", headers=headers)).json()
        return {j["id"] for j in body["jobs"]}, body["counts"]["review"]

    assert await queue(OWNER) == ({"hush", "lithium"}, 2)
    assert await queue(GUEST) == ({"lithium"}, 1)
    assert (await client.get("/api/v1/jobs/hush", headers=GUEST)).status_code == 404
    assert (await client.post("/api/v1/jobs/hush/reject", headers=GUEST)).status_code == 404


async def test_three_self_titled_albums_are_not_all_owned() -> None:
    from service.library.ownership import OwnedAlbum, match_releases

    releases = [MBReleaseGroup(str(n), "Weezer", 1994 + n, "Album") for n in range(3)]
    blue = OwnedAlbum(Album(title="Weezer", mb_release_group_id="0"), [])
    assert set(match_releases(releases, [blue])) == {"0"}


async def test_an_old_answer_is_served_at_once_and_refreshed_behind(tmp_path, monkeypatch) -> None:
    import os

    monkeypatch.setattr(settings, "cache_dir", tmp_path)
    monkeypatch.setattr(musicbrainz, "_mb_call", lambda label, fn: fn())
    monkeypatch.setattr(musicbrainz.musicbrainzngs, "get_artist_by_id",
                        lambda *a, **k: {"artist": {"name": "New"}})
    monkeypatch.setattr(musicbrainz.musicbrainzngs, "browse_release_groups",
                        lambda **k: {"release-group-list": [], "release-group-count": 0})
    key = musicbrainz._release_groups_key(ARTIST)
    musicbrainz._save_cache(tmp_path, key, {"artist_name": "Old", "release_groups": []})
    long_ago = datetime.now().timestamp() - 61 * 86400
    os.utime(musicbrainz._cache_path(tmp_path, key), (long_ago, long_ago))

    lookup = musicbrainz.get_artist_release_groups
    assert (await revalidate.cached_lookup(lookup, ARTIST))[0] == "Old"
    await asyncio.gather(*revalidate._running.values())
    assert (await revalidate.cached_lookup(lookup, ARTIST))[0] == "New"
    await asyncio.gather(*revalidate._running.values())


async def test_a_slow_first_lookup_answers_and_carries_on(client, monkeypatch) -> None:
    import threading

    release = threading.Event()
    calls = []

    def slow(mbid, cache_dir, max_age):
        calls.append(mbid)
        release.wait(10)
        return "Nirvana", [MBReleaseGroup(WANTED, "In Utero", 1993, "Album")]

    monkeypatch.setattr(discovery, "get_artist_release_groups", slow)
    monkeypatch.setattr(revalidate, "FIRST_LOOKUP_WAIT", 0.05)
    page = f"/api/v1/artists/{ARTIST}"
    for _ in range(2):
        response = await client.get(page, headers=OWNER)
        assert response.status_code == 503 and response.headers["retry-after"] == "5"
    assert len(calls) == 1  # the second request joined the first one's lookup
    release.set()
    monkeypatch.setattr(revalidate, "FIRST_LOOKUP_WAIT", 5)
    assert (await client.get(page, headers=OWNER)).status_code == 200


async def test_albums_can_be_had_before_the_rest(client, tmp_path, monkeypatch) -> None:
    import threading

    release = threading.Event()
    single = MBReleaseGroup("33333333-3333-4333-8333-333333333333", "Lithium", 1992, "Single")
    album = MBReleaseGroup(WANTED, "In Utero", 1993, "Album")

    def slow(mbid, cache_dir, max_age):
        release.wait(10)
        musicbrainz._save_cache(cache_dir, musicbrainz._release_groups_key(mbid), {})
        return "Nirvana", [single, album]

    monkeypatch.setattr(settings, "cache_dir", tmp_path)
    monkeypatch.setattr(discovery, "get_artist_release_groups", slow)
    monkeypatch.setattr(discovery, "get_early_release_groups", lambda *a: ("Nirvana", [album]))
    monkeypatch.setattr(discovery, "EARLY_LOOK_INTERVAL", 0.05)
    page = f"/api/v1/artists/{ARTIST}"

    early = (await client.get(f"{page}?early=true", headers=OWNER)).json()
    assert [a["title"] for a in early["albums"]] == ["In Utero"]
    assert early["complete"] is False

    # Without albums to show there is nothing better than "try again".
    monkeypatch.setattr(discovery, "get_early_release_groups", lambda *a: None)
    monkeypatch.setattr(revalidate, "FIRST_LOOKUP_WAIT", 0.1)
    waiting = await client.get(f"{page}?early=true", headers=OWNER)
    assert waiting.status_code == 503 and waiting.headers["retry-after"] == "5"

    release.set()
    monkeypatch.setattr(revalidate, "FIRST_LOOKUP_WAIT", 5)
    rest = (await client.get(page, headers=OWNER)).json()
    assert [a["title"] for a in rest["albums"]] == ["Lithium", "In Utero"]
    assert rest["complete"] is True


# ── Downloads ─────────────────────────────────────────────────────────────────

async def _album_jobs(factory) -> int:
    async with factory() as session:
        return (await session.execute(select(func.count(AlbumAcquisitionJob.id)))).scalar_one()


async def test_getting_an_album_twice_queues_it_once(client, factory) -> None:
    url = f"/api/v1/albums/{WANTED}/download"
    both = await asyncio.gather(client.post(url, headers=OWNER), client.post(url, headers=GUEST))

    assert sorted(r.json()["created"] for r in both) == [False, True]
    assert {r.json()["status"]["state"] for r in both} == {"queued"}
    assert await _album_jobs(factory) == 1

    # Still once when every track is downloaded and waiting for review.
    async with factory() as session, session.begin():
        job = (await session.execute(select(AlbumAcquisitionJob))).scalar_one()
        job.state = "running"
        session.add(_job("one", "Nirvana", album_job_id=job.id))
    again = (await client.post(url, headers=OWNER)).json()
    assert again["created"] is False and again["status"]["state"] == "needs_review"
    assert await _album_jobs(factory) == 1

    polled = (await client.get(f"/api/v1/albums/status?ids={WANTED},{OWNED}", headers=GUEST)).json()
    assert polled["albums"][WANTED]["download"]["needs_review"] == 1
    assert OWNED not in polled["albums"]


@pytest.mark.parametrize("state,age", [("failed", 0), ("queued", 2), ("running", 2)])
async def test_a_failed_or_stalled_album_can_be_asked_for_again(client, factory, state, age) -> None:
    async with factory() as session, session.begin():
        session.add(AlbumAcquisitionJob(
            id="old", provider="ytdlp", album_ref=f"mbid:{WANTED}", state=state,
            created_at=NOW - timedelta(days=age), updated_at=NOW,
        ))
    page = (await client.get(f"/api/v1/artists/{ARTIST}", headers=OWNER)).json()
    assert page["albums"][1]["status"]["state"] == "failed"

    response = (await client.post(f"/api/v1/albums/{WANTED}/download", headers=OWNER)).json()
    assert response["created"] is True and response["status"]["state"] == "queued"
    assert await _album_jobs(factory) == 2


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:4533/x", "https://youtube.com.evil.example/watch", "file:///etc/passwd",
    "https://evilyoutube.com/x", "ytsearch1:x",
])
async def test_only_music_sites_can_be_downloaded_from(client, url) -> None:
    response = await client.post("/api/v1/sources/download", headers=OWNER, json={"url": url})
    assert response.status_code == 422


# ── Queue ─────────────────────────────────────────────────────────────────────

async def test_reject_and_restore(client, factory, tmp_path) -> None:
    staged = tmp_path / "staging/song.ogg"
    staged.write_bytes(b"OggS")
    async with factory() as session, session.begin():
        session.add(_job("song", "Nirvana", staging_path=str(staged)))

    job = (await client.get("/api/v1/jobs/song", headers=OWNER)).json()
    assert job["actions"] == ["approve", "reject"]
    audio = await client.get(job["review"]["stream_url"])  # an <audio> element sends no header
    assert audio.status_code == 200 and audio.content == b"OggS"
    assert (await client.get(job["review"]["stream_url"].replace("song", "other"))).status_code == 403

    rejected = (await client.post("/api/v1/jobs/song/reject", headers=OWNER)).json()
    assert rejected["state"] == "failed" and "restore" in rejected["actions"]
    assert not staged.exists()
    assert (await client.post("/api/v1/jobs/song/reject", headers=OWNER)).status_code == 409
    restored = (await client.post("/api/v1/jobs/song/restore", headers=OWNER)).json()
    assert restored["state"] == "needs_review" and staged.exists()


async def test_approving_an_album_answers_first_and_skips_what_is_settled(
    client, factory, tmp_path, monkeypatch
) -> None:
    from service.acquisition import pipeline

    placed = []

    async def place(job_id, overrides, session, **kwargs):
        if job_id == "broken":
            raise ValueError("disk full")
        placed.append(job_id)
        (await session.get(AcquisitionJobRow, job_id)).state = "done"

    async def no_scan():
        return None

    monkeypatch.setattr(pipeline, "place_approved_track", place)
    monkeypatch.setattr(job_routes, "_do_scans", no_scan)
    async with factory() as session, session.begin():
        for name in ("a", "b", "broken", "finished"):
            path = tmp_path / f"staging/{name}.ogg"
            path.touch()
            session.add(_job(name, "Nirvana", "done" if name == "finished" else "needs_review",
                             staging_path=str(path)))

    response = await client.post(
        "/api/v1/jobs/approve", headers=OWNER,
        json={"ids": ["a", "b", "a", "broken", "finished", "nope"]},
    )
    assert response.status_code == 202
    assert response.json() == {"accepted": ["a", "b", "broken"]}
    from service.api.v1 import queue
    await asyncio.gather(*queue._approving)
    assert placed == ["a", "b"]

    left = (await client.get("/api/v1/jobs", headers=OWNER)).json()["jobs"]
    assert [(j["id"], j["error"]) for j in left] == [("broken", "disk full")]

    # A second approval that lost the race leaves the finished job as it was.
    async with factory() as session:
        outcome = (await job_routes.approve_rows(session, ["a"]))[0]
        assert outcome["status"] == "failed"
        assert (await session.get(AcquisitionJobRow, "a")).error is None


async def test_cancel_retry_and_dismiss(client, factory) -> None:
    async with factory() as session, session.begin():
        session.add(_job("slow", "Nirvana", "downloading"))
        session.add(_job("dead", "Nirvana", "failed"))
        session.add(_job("moving", "Nirvana", "placing"))

    assert (await client.post("/api/v1/jobs/moving/cancel", headers=OWNER)).status_code == 409
    assert (await client.post("/api/v1/jobs/slow/cancel", headers=OWNER)).json()["state"] == "cancelled"
    assert (await client.post("/api/v1/jobs/dead/retry", headers=OWNER)).json()["state"] == "queued"
    assert (await client.delete("/api/v1/jobs/slow", headers=OWNER)).status_code == 204
    active = (await client.get("/api/v1/jobs?view=active", headers=OWNER)).json()
    assert {j["id"] for j in active["jobs"]} == {"moving", "dead"}


async def test_albums_cleared_from_the_list_are_not_still_active(client, factory) -> None:
    async with factory() as session, session.begin():
        for name, tracks, age in (("new", 0, 0), ("cleared", 12, 0), ("lost", 0, 3)):
            session.add(AlbumAcquisitionJob(
                id=name, provider="ytdlp", album_ref=f"mbid:{name}", album_artist="Nirvana",
                state="running", track_count=tracks,
                created_at=NOW - timedelta(days=age), updated_at=NOW,
            ))
    body = (await client.get("/api/v1/jobs?view=active", headers=OWNER)).json()
    assert [a["id"] for a in body["albums"]] == ["new"]

    states = (await client.get("/api/v1/albums/status?ids=new,cleared,lost", headers=OWNER)).json()
    assert {k: v["state"] for k, v in states["albums"].items()} == {
        "new": "queued", "cleared": "missing", "lost": "failed",
    }


# ── Images ────────────────────────────────────────────────────────────────────

async def test_images_need_a_signature_and_misses_are_remembered(client, monkeypatch) -> None:
    calls = []

    async def fetch(client, url, **kwargs):
        calls.append(url)
        return None

    monkeypatch.setattr(artwork, "get_with_backoff", fetch)
    url = auth.signed_url(f"/images/albums/{WANTED}")
    assert (await client.get(url)).status_code == 404
    assert (await client.get(url)).status_code == 404
    assert len(calls) == 1
    assert (await client.get(url.replace(WANTED, OWNED))).status_code == 403
    assert (settings.data_dir / "api_signing_key").stat().st_mode & 0o777 == 0o600
