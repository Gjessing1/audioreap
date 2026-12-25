"""Finding music: album search, artist pages, recommendations and their pictures."""
from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import musicbrainzngs
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from service.api.routes import acquire, discography, pictures
from service.config import settings
from service.db.schema import Album, Artist, Base, Track, TrackFile
from service.db.session import get_session
from service.library.ownership import owned_matches
from service.metadata import musicbrainz, suggest
from service.metadata.backoff import TransientError
from service.metadata.musicbrainz import MBReleaseGroup, MBReleaseGroupMatch

NOW = datetime.now(UTC).replace(tzinfo=None)
COVER = "00000000-0000-4000-8000-000000000001"


@pytest.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def client(sessions, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "cache_dir", tmp_path)

    async def session_dep():
        async with sessions() as session:
            yield session

    app = FastAPI()
    for module in (acquire, discography, pictures):
        app.include_router(module.router)
    app.dependency_overrides[get_session] = session_dep
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def _own(sessions, artist: str, *albums: tuple[str, str | None]) -> None:
    async with sessions() as session:
        row = Artist(id=artist, name=artist, created_at=NOW, updated_at=NOW)
        session.add(row)
        for title, rg_id in albums:
            album = Album(id=title, title=title, artist=row, mb_release_group_id=rg_id,
                          created_at=NOW, updated_at=NOW)
            track = Track(id=f"{title}-1", title="One", artist=row, album=album, created_at=NOW, updated_at=NOW)
            session.add_all([album, TrackFile(track=track, path=f"/music/{title}.ogg", codec="opus",
                                              container="ogg", created_at=NOW)])
        await session.commit()


# ── Albums ────────────────────────────────────────────────────────────────────

def test_the_well_known_album_comes_before_its_namesakes(monkeypatch, tmp_path) -> None:
    def group(id_: str, score: int, editions: int, **extra) -> dict:
        return {"id": id_, "title": "Nevermind", "ext:score": str(score),
                "release-list": [{}] * editions, "artist-credit": [{"artist": {"name": id_}}], **extra}

    asked = []
    monkeypatch.setattr(musicbrainz, "_mb_call", lambda label, fn: fn())
    monkeypatch.setattr(musicbrainzngs, "search_release_groups", lambda **kwargs: asked.append(kwargs) or {
        "release-group-list": [
            group("namesake", 100, 1), group("live", 100, 20, **{"secondary-type-list": ["Live"]}),
            group("nirvana", 98, 60),
        ]})
    found = musicbrainz.search_albums("nevermind", cache_dir=tmp_path)
    assert [album.release_group_id for album in found] == ["nirvana", "live", "namesake"]
    musicbrainz.search_albums("nevermind", cache_dir=tmp_path)
    assert len(asked) == 1  # cached


def test_an_unreachable_musicbrainz_is_not_an_empty_answer(monkeypatch, tmp_path) -> None:
    def busy(*args):
        raise RuntimeError("busy")

    monkeypatch.setattr(musicbrainz, "_mb_call", busy)
    with pytest.raises(TransientError):
        musicbrainz.search_albums("nevermind", cache_dir=tmp_path)


async def test_owned_albums_are_known_by_id_or_by_title_and_artist(sessions) -> None:
    await _own(sessions, "Nirvana", ("Nevermind", "rg-nevermind"), ("Bleach", None))
    found = [MBReleaseGroupMatch(id_, title, artist, "Album", "", "") for id_, title, artist in (
        ("rg-nevermind", "Nevermind", "Nirvana"), ("rg-bleach", "Bleach", "Nirvana"),
        ("rg-other", "Bleach", "Somebody Else"), ("rg-namesake", "Nevermind", "Nirvana"))]
    async with sessions() as session:
        owned = await owned_matches(session, found)
    assert set(owned) == {"rg-nevermind", "rg-bleach"}


# ── An artist's releases ──────────────────────────────────────────────────────

def _entry(id_: str, title: str, kind: str = "album") -> dict:
    return {"release_group_id": id_, "title": title, "kind": kind}


def test_editions_go_under_the_album_they_are_of() -> None:
    grouped = discography._group_editions([
        _entry("a", "Nevermind"), _entry("b", "Nevermind (Deluxe Edition)"),
        _entry("c", "In Utero (20th Anniversary Edition)"),  # the original isn't listed
        _entry("d", "Nevermind (Deluxe Edition)", "live"),
    ])
    assert [(e["release_group_id"], [x["release_group_id"] for x in e["editions"]]) for e in grouped] == [
        ("a", ["b"]), ("c", []), ("d", [])]


def test_three_albums_with_one_name_stay_three_albums() -> None:
    assert len(discography._group_editions([_entry(id_, "Weezer") for id_ in "abc"])) == 3


async def test_studio_albums_are_shown_first_and_nothing_is_queued_by_a_tap(client, monkeypatch) -> None:
    releases = [
        MBReleaseGroup("rg-live", "Live in Moscow", 1984, "Live", True),
        MBReleaseGroup("rg-album", "Honky Château", 1972, "Album", True),
        MBReleaseGroup("rg-bootleg", "Rare Demos", 1970, "Album", False),
    ]
    monkeypatch.setattr(discography, "get_artist_release_groups", lambda *a, **k: ("Elton John", releases))
    html = (await client.get("/discography/artist-id/releases")).text
    assert "Elton John" in html and "Honky Château" in html
    assert html.index("Albums") < html.index("Live")
    bootleg = html[html.index("Rare Demos") - 900:html.index("Rare Demos")]
    assert "unofficial" in bootleg
    assert "acquire-missing" not in html


async def test_an_artist_known_by_name_only(client, monkeypatch) -> None:
    page = await client.get("/discography/by-name", params={"name": "Justice"})
    assert page.status_code == 200 and "/discography/by-name/releases?name=Justice" in page.text

    monkeypatch.setattr(discography, "search_artists", lambda *args: [
        musicbrainz.MBArtist("other", "Justice (tribute)", None, 1.0),
        musicbrainz.MBArtist("justice-id", "Justice", None, 0.9)])
    asked = []
    monkeypatch.setattr(discography, "get_artist_release_groups",
                        lambda mbid, *a, **k: asked.append(mbid) or ("Justice", []))
    assert (await client.get("/discography/by-name/releases", params={"name": "Justice"})).status_code == 200
    assert set(asked) == {"justice-id"}


async def test_old_addresses_lead_to_the_search_bar(client) -> None:
    for old, new in [
        ("/discography?q=daft%20punk", "/acquire?q=daft+punk"),
        ("/discography?album=Homework&artist=Daft%20Punk", "/acquire?q=Daft+Punk+Homework"),
    ]:
        response = await client.get(old)
        assert (response.status_code, response.headers["location"]) == (307, new)


# ── Recommendations ───────────────────────────────────────────────────────────

def test_recommendations_say_why_and_never_name_what_is_owned(monkeypatch) -> None:
    similar = {"Air": ["Phoenix", "Daft Punk", "Zero 7"], "Daft Punk": ["Phoenix", "Justice"]}
    monkeypatch.setattr(suggest, "get_similar_artists", lambda name, cache_dir: similar[name])
    found = suggest.build_recommendations(["Air", "Daft Punk", "AIR"], {"air", "daft punk"}, None)
    assert [(s.name, s.reasons) for s in found.top] == [("Phoenix", ["Similar to Air and Daft Punk"])]
    assert [(seed, [s.name for s in rest]) for seed, rest in found.sections] == [
        ("Air", ["Zero 7"]), ("Daft Punk", ["Justice"])]
    assert not found.unreachable


async def test_discover_says_when_the_service_is_unreachable(sessions, client, monkeypatch) -> None:
    def down(name, cache_dir):
        raise TransientError("down")

    await _own(sessions, "Air", ("Moon Safari", None))
    monkeypatch.setattr(suggest, "get_similar_artists", down)
    response = await client.get("/discography/for-you")
    assert response.status_code == 200 and "again" in response.text.lower()


# ── Pictures ──────────────────────────────────────────────────────────────────

async def test_pictures_are_served_from_here(client, monkeypatch, tmp_path) -> None:
    picture = tmp_path / "picture.jpg"
    picture.write_bytes(b"jpeg")
    monkeypatch.setattr(pictures, "release_group_cover", AsyncMock(return_value=picture))
    monkeypatch.setattr(pictures, "artist_portrait", AsyncMock(return_value=None))
    found = await client.get(f"/images/albums/{COVER}")
    assert found.content == b"jpeg" and "max-age" in found.headers["cache-control"]
    assert (await client.get("/images/artists", params={"name": "Nobody"})).status_code == 404
    assert (await client.get("/images/albums/..%2Fsecret")).status_code in (404, 422)

    monkeypatch.setattr(pictures, "release_group_cover", AsyncMock(side_effect=TransientError("down")))
    missing = await client.get(f"/images/albums/{COVER}")
    assert missing.status_code == 503 and "cache-control" not in missing.headers
