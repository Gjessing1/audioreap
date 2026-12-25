"""Library: its lists, an album's own page, and the checks on the Health page."""
from __future__ import annotations

import html
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from service.acquisition import queue
from service.api.routes import albums, artists, health, library
from service.api.webui import router
from service.config import settings
from service.db.schema import Album, Artist, Base, Track, TrackFile
from service.db.session import get_session
from service.library import checks, maintenance

NOW = datetime.now(UTC).replace(tzinfo=None)
QUEUED: list[tuple] = []


@pytest.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def client(sessions, monkeypatch, tmp_path):
    for name in ("cache_dir", "data_dir", "music_dir", "staging_dir"):
        monkeypatch.setattr(settings, name, tmp_path / name)
        (tmp_path / name).mkdir()
    monkeypatch.setattr(settings, "lyrics_enabled", False)
    monkeypatch.setattr(health, "_attention_cache", None)

    @asynccontextmanager
    async def pool():
        async def enqueue_job(*args, **kwargs):
            QUEUED.append((args, kwargs))
        yield SimpleNamespace(enqueue_job=enqueue_job)

    async def healthy():
        return True, True

    async def nothing(*_args, **_kwargs):
        return None

    QUEUED.clear()
    monkeypatch.setattr(queue, "arq_pool", pool)
    if hasattr(maintenance, "arq_pool"):
        monkeypatch.setattr(maintenance, "arq_pool", pool)
    monkeypatch.setattr(queue, "queue_health", healthy)
    for module in (albums, artists, library):
        monkeypatch.setattr(module, "_do_scans", nothing)

    async def session_dep():
        async with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session] = session_dep
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def own(sessions, artist: str, album: str | None, *titles: str, on_disk: bool = True,
              cover: bool = False, **track) -> None:
    """Songs in the library, with their files."""
    async with sessions() as session:
        who = await session.get(Artist, artist) or Artist(id=artist, name=artist, created_at=NOW, updated_at=NOW)
        on = Album(id=f"{artist}-{album}", title=album, artist=who, created_at=NOW, updated_at=NOW) if album else None
        session.add(who)
        folder = settings.music_dir / artist / (album or "Singles")
        if on_disk:
            folder.mkdir(parents=True, exist_ok=True)
        bitrate = track.pop("bitrate", 160)
        for title in titles:
            path = folder / f"{title.replace('/', '-')}.ogg"
            if on_disk:
                path.write_bytes(b"audio")
            row = Track(id=f"{artist}-{title}", title=title, artist=who, album=on, created_at=NOW, updated_at=NOW,
                        **{"musicbrainz_recording_id": f"rec-{artist}-{title}", "tag_quality_score": 1.0, **track})
            session.add(TrackFile(track=row, path=str(path), codec="opus", container="ogg", bitrate_kbps=bitrate,
                                  has_cover_art=int(cover), created_at=NOW))
        await session.commit()


def text(response) -> str:
    assert response.status_code == 200, response.text
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", response.text)).split())


# ── The lists ─────────────────────────────────────────────────────────────────


async def test_every_view_has_the_same_navigation_and_an_address(client, sessions) -> None:
    await own(sessions, "Neil Young", "Harvest", "Old Man", genre="Folk")
    for url, tab in {"/library": "Overview", "/library/browse": "Tracks", "/library/albums": "Albums",
                     "/library/artists": "Artists", "/library/genres": "Genres"}.items():
        page = await client.get(url)
        assert page.status_code == 200, url
        current = re.search(r'aria-current="page">([^<]+)', page.text.split('aria-label="Library"')[1])
        assert current and current[1].strip() == tab
        # Health is no way of browsing: it is in the bar, on every one of them.
        assert 'href="/library/health"' in page.text.split("</header>")[0], url


async def test_the_overview_says_how_the_library_is(client, sessions) -> None:
    await own(sessions, "Neil Young", "Harvest", "Old Man", cover=True)
    assert "/library/health/brief" in (await client.get("/library")).text
    assert text(await client.get("/library/health/brief")) == "No critical issues"
    await own(sessions, "Moby", "Play", "Porcelain", on_disk=False, cover=True)
    health._attention_cache = None
    assert text(await client.get("/library/health/brief")) == "1 critical issue"


async def test_every_word_of_a_search_counts_wherever_it_is(client, sessions) -> None:
    await own(sessions, "Neil Young", "Harvest", "Old Man", "Heart of Gold")
    await own(sessions, "Harvest Band", None, "Young")
    page = text(await client.get("/library/browse", params={"q": "neil harvest man"}))
    assert "1 track" in page and "Old Man" in page and "Heart of Gold" not in page


async def test_a_percent_sign_is_only_a_percent_sign(client, sessions) -> None:
    await own(sessions, "Neil Young", "Harvest", "100% Mine", "Old Man")
    page = text(await client.get("/library/browse", params={"q": "%"}))
    assert "1 track" in page and "100% Mine" in page and "Old Man" not in page


async def test_what_narrows_the_list_is_shown_and_can_be_removed(client, sessions) -> None:
    await own(sessions, "Neil Young", None, "Old Man", genre="Folk")
    page = await client.get("/library/browse", params={"q": "old", "f": "singles", "genre": "Folk", "sort": "title"})
    links = [html.unescape(u) for u in re.findall(r'chip--remove" href="([^"]+)"', page.text)]
    assert links == ["/library/browse?f=singles&genre=Folk&sort=title", "/library/browse?q=old&genre=Folk&sort=title",
                     "/library/browse?q=old&f=singles&sort=title"]
    assert re.search(r'href="/library/browse\?sort=title" data-clear-all', page.text)


async def test_an_empty_list_says_whether_it_is_the_search(client, sessions) -> None:
    assert "No tracks yet" in text(await client.get("/library/browse"))
    await own(sessions, "Neil Young", "Harvest", "Old Man")
    assert "No tracks match Clear all" in text(await client.get("/library/browse", params={"q": "zzz"}))


async def test_the_next_page_keeps_the_filters_and_the_count(client, sessions) -> None:
    await own(sessions, "Neil Young", None, *[f"Song {i:03}" for i in range(80)], genre="Folk")
    await own(sessions, "Moby", None, "Porcelain", genre="Electronic")
    first = await client.get("/library/browse/results", params={"genre": "Folk"})
    assert "Showing 75 of 80 tracks" in text(first)
    assert first.headers["HX-Replace-Url"] == "/library/browse?genre=Folk"
    more = html.unescape(re.search(r'hx-get="(/library/browse/results\?[^"]+)"', first.text)[1])
    second = await client.get(more)
    assert second.text.count('class="browse-row"') == 5 and "Porcelain" not in second.text
    assert 'id="shown-count" hx-swap-oob="true">80<' in second.text
    assert "HX-Replace-Url" not in second.headers


async def test_an_unknown_filter_or_order_is_no_filter(client, sessions) -> None:
    await own(sessions, "Neil Young", "Harvest", "Old Man")
    assert "1 track" in text(await client.get("/library/browse", params={"f": "nonsense", "sort": "nonsense"}))


async def test_albums_and_artists_are_found_and_counted_too(client, sessions) -> None:
    await own(sessions, "Neil Young", "Harvest", "Old Man")
    await own(sessions, "Moby", "Play", "Porcelain")
    albums_ = await client.get("/library/albums", params={"q": "young harvest"})
    assert "1 album" in text(albums_) and "Play" not in text(albums_)
    assert 'href="/library/albums/Neil Young-Harvest"' in albums_.text
    artists_ = text(await client.get("/library/artists", params={"q": "mob"}))
    assert "1 artist" in artists_ and "Neil" not in artists_


async def test_the_layout_is_remembered(client, sessions) -> None:
    await own(sessions, "Neil Young", "Harvest", "Old Man")
    assert 'data-layout="list"' in (await client.get("/library/albums/list", params={"view": "list"})).text
    assert 'data-layout="list"' in (await client.get("/library/albums")).text


# ── An album ──────────────────────────────────────────────────────────────────


async def test_an_album_has_a_page(client, sessions) -> None:
    await own(sessions, "Neil Young", "Harvest", "Old Man", "Don't Let It Bring You Down")
    page = await client.get("/library/albums/Neil Young-Harvest")
    assert "Harvest" in text(page) and "2 tracks" in text(page)
    assert "data-title=\"Don&#39;t Let It Bring You Down\"" in page.text
    assert (await client.get("/library/albums/none")).status_code == 404
    old = await client.get("/library/albums", params={"open": "Neil Young-Harvest"})
    assert old.status_code == 307 and old.headers["location"] == "/library/albums/Neil%20Young-Harvest"


async def test_forms_on_the_album_page_are_not_inside_each_other(client, sessions) -> None:
    await own(sessions, "Neil Young", "Harvest", "Old Man")
    depth = 0
    for tag in re.findall(r"</?form\b", (await client.get("/library/albums/Neil Young-Harvest")).text):
        depth += 1 if tag == "<form" else -1
        assert depth in (0, 1)


async def test_names_in_merge_candidates_are_escaped(client, sessions) -> None:
    await own(sessions, "Neil Young", "Harvest", "Old Man")
    await own(sessions, "<b>Bad</b>", "<img src=x>", "Song")
    for url in ("/library/albums/merge-candidates", "/library/artists/merge-candidates"):
        found = await client.get(url, params={"q": "b", "canonical": "Neil Young"})
        assert "<b>Bad" not in found.text and "<img" not in found.text and "&lt;b&gt;Bad" in found.text


async def test_merging_shows_the_album_or_stays_on_the_list(client, sessions, monkeypatch) -> None:
    async def merged(*_args):
        return None
    monkeypatch.setattr("service.library.cohesion.merge_albums", merged)
    assert (await client.post("/library/albums/a/merge/b")).headers["HX-Redirect"] == "/library/albums/a"
    stayed = await client.post("/library/albums/a/merge/b?stay=1")
    assert "HX-Redirect" not in stayed.headers and stayed.text == ""


# ── Health ────────────────────────────────────────────────────────────────────


async def test_the_overview_has_what_is_wrong_first_and_what_is_fine_folded_away(client, sessions) -> None:
    await own(sessions, "Neil Young", "Harvest", "Old Man", on_disk=False, cover=True)
    await own(sessions, "Moby", "Play", "Porcelain", "Natural Blues", cover=True, musicbrainz_recording_id="same")
    page = await client.get("/library/health")
    assert "2 critical issues" in text(page)
    wrong, clear = page.text.split('id="passed-checks"')
    assert 'href="/library/health/dupes"' in wrong and 'href="/library/health/splits"' in clear
    # Why it matters is on the check's own page.
    about = checks.CHECKS_BY_KEY["dupes"].about
    assert about not in text(page) and about in text(await client.get("/library/health/dupes"))


async def test_what_could_be_better_is_not_critical_and_is_still_said(client, sessions) -> None:
    await own(sessions, "Neil Young", "Harvest", "Old Man", musicbrainz_recording_id=None, bitrate=64)
    said = text(await client.get("/library/health"))
    assert "Library healthy No critical issues Improvements" in said and "Unidentified tracks" in said
    assert "tab__count" not in (await client.get("/nav/attention-count")).text


async def test_a_stopped_worker_is_more_important_than_any_file(client, sessions, monkeypatch) -> None:
    async def stopped():
        return True, False
    monkeypatch.setattr(queue, "queue_health", stopped)
    await own(sessions, "Neil Young", "Harvest", "Old Man", on_disk=False)
    assert "Downloads are not running" in text(await client.get("/library/health"))


async def test_every_check_counts_what_its_list_shows(client, sessions, monkeypatch) -> None:
    monkeypatch.setattr(settings, "lyrics_enabled", True)
    await own(sessions, "Neil Young", "Harvest", "Old Man", "Alabama", musicbrainz_recording_id="same", artist_credit="Someone Else")
    await own(sessions, "neil young", "harvest", "Gone", on_disk=False, musicbrainz_recording_id=None,
              bitrate=64, tag_quality_score=.2)
    async with sessions() as session:
        counts = await checks.counts(session)
    assert counts == {"missing-files": 1, "splits": 1, "dupes": 1, "artist-credits": 2, "low-bitrate": 1,
                      "no-mbid": 1, "no-cover": 1, "low-quality": 1, "no-lyrics": 2}
    for check in checks.CHECKS:
        listed = await client.get(f"/library/health/{check.key}/list")
        assert listed.status_code == 200, check.key
        rows = {"splits": "fix-group", "dupes": "fix-group", "no-cover": "list-row\"", "no-lyrics": "list-row list-row--plain"}
        assert listed.text.count(f'class="{rows.get(check.key, "fix-row" + chr(34))}') == counts[check.key], check.key


async def test_a_cover_beside_the_music_is_a_cover(client, sessions) -> None:
    await own(sessions, "Neil Young", "Harvest", "Old Man")
    async with sessions() as session:
        assert [album.title for album, _ in await checks.albums_without_cover(session)] == ["Harvest"]
        (settings.music_dir / "Neil Young" / "Harvest" / "cover.jpg").write_bytes(b"jpg")
        assert await checks.albums_without_cover(session) == []


async def test_a_long_list_says_how_much_of_it_is_shown(client, sessions) -> None:
    await own(sessions, "Neil Young", None, *[f"Song {i}" for i in range(130)], musicbrainz_recording_id=None)
    assert "The first 100 of 130." in text(await client.get("/library/health/no-mbid/list"))


async def test_after_a_fix_the_numbers_follow(client, sessions) -> None:
    await own(sessions, "Neil Young", "Harvest", "Old Man", on_disk=False, cover=True)
    assert "Missing files" in text(await client.get("/library/health"))
    async with sessions() as session:
        await session.execute(delete(TrackFile))
        await session.execute(delete(Track))
        await session.commit()
    counts = await client.get("/library/health/counts")
    assert counts.text.count("hx-swap-oob") == len(checks.CHECKS) - 1 + 1   # no lyrics; and the summary
    assert "No critical issues" in text(counts)
    # A check's own page asks for its own number.
    one = await client.get("/library/health/counts?check=missing-files")
    assert one.text.count("hx-swap-oob") == 1 and 'id="state-missing-files"' in one.text


async def test_a_check_that_does_not_exist_is_not_a_page(client) -> None:
    assert (await client.get("/library/health/nonsense")).status_code == 404


async def test_every_task_is_on_one_page_only(client, sessions, monkeypatch) -> None:
    monkeypatch.setattr(settings, "lyrics_enabled", True)
    pages = ["/library/health", "/library/maintenance", "/library/maintenance/loudness", "/library/trash",
             *(f"/library/health/{c.key}" for c in checks.CHECKS)]
    found = {url: (await client.get(url)).text for url in pages}
    for task in maintenance.TASKS.values():
        on = [url for url, html in found.items() if f'id="task-{task.key}"' in html]
        assert on == ([] if task.key == "ytdlp" else [task.where]), task.key
        assert "Not run yet" not in "".join(found.values())


async def test_maintenance_says_how_things_stand(client, sessions) -> None:
    said = text(await client.get("/library/maintenance"))
    assert "Trash Empty" in said and "Finds music that was added" in said and "Related" not in said
    folder = settings.music_dir / ".trash" / "20261225T101500"
    folder.mkdir(parents=True)
    (folder / "Old.ogg").write_bytes(b"x" * 3 * 1024 * 1024)
    with maintenance.recorded("rescan") as run:
        run.summary = "2 added"
    said = text(await client.get("/library/maintenance"))
    assert "1 file · 3 MB" in said and "Last scan: just now · 2 added" in said
    assert "Old.ogg" in (await client.get("/library/trash")).text
    listed = await client.get("/library/trash/list")
    assert "Old.ogg" in listed.text and "<html" not in listed.text


async def test_loudness_says_how_much_is_measured(client, sessions, monkeypatch) -> None:
    await own(sessions, "Neil Young", "Harvest", "Old Man", "Alabama")
    monkeypatch.setattr("service.library.loudness.has_loudness", lambda path: "Alabama" in path.name)
    url = "/library/maintenance/loudness/coverage"
    counted = await client.get(url)
    assert text(counted) == "1 of 2 tracks measured" and "hx-get" not in counted.text
    maintenance._save("replaygain", {"state": "running", "done": 5, "total": 40})
    going = await client.get(url)
    assert text(going) == "Measuring: 5 of 40" and "hx-get" in going.text


async def test_starting_maintenance_queues_it_and_its_row_follows(client, sessions) -> None:
    started = await client.post("/library/health/tasks/covers")
    assert QUEUED[0][0][0] == "fetch_missing_covers"
    assert 'hx-trigger="every 3s"' in started.text and "Waiting for its turn" in text(started)
    with maintenance.recorded("covers") as run:
        run.total, run.summary = 1, "1 found"
    ended = await client.get("/library/health/tasks/covers")
    assert "1 found" in text(ended) and "every 3s" not in ended.text
    assert ended.headers["HX-Trigger"] == "healthChanged"
    assert (await client.post("/library/health/tasks/nonsense")).status_code == 404


async def test_a_queue_that_is_down_is_said(client, sessions, monkeypatch) -> None:
    async def down(_key):
        raise ConnectionError("refused")
    monkeypatch.setattr(maintenance, "enqueue", down)
    answer = await client.post("/library/health/tasks/covers")
    assert answer.headers["X-Feedback-Level"] == "error" and "queue" in answer.headers["X-Feedback-Message"]


async def test_rescan_reports_what_it_found(client, sessions) -> None:
    await own(sessions, "Neil Young", "Harvest", "Old Man", on_disk=False)
    done = await client.post("/library/rescan")
    assert "1 removed" in done.headers["X-Feedback-Message"] and done.headers["HX-Trigger"] == "libraryChanged"
    assert "1 removed" in text(await client.get("/library/health/tasks/rescan"))
