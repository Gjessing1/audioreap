"""Settings: a page for each category, and every value saved by itself."""
from __future__ import annotations

import html
import re
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from service.acquisition import queue
from service.api import preferences
from service.api.routes import settings as routes
from service.api.webui import router
from service.config import CONFIG_EDITABLE_KEYS, settings
from service.db.schema import Base
from service.db.session import get_session

SECRETS = {"navidrome_password": "hunter2-nd", "ui_password": "hunter2-ui", "acoustid_api_key": "hunter2-ac",
           "spotify_client_secret": "hunter2-sp", "ui_username": "hunter2-user"}


def text(answer) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", answer.text)).split())


@pytest.fixture
async def client(monkeypatch, tmp_path):
    for name in ("cache_dir", "data_dir", "music_dir", "staging_dir"):
        monkeypatch.setattr(settings, name, tmp_path / name)
        (tmp_path / name).mkdir()
    for key in CONFIG_EDITABLE_KEYS:   # saving changes the shared object
        monkeypatch.setattr(settings, key, getattr(settings, key))
    for key, value in SECRETS.items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(settings, "redis_url", "redis://me:hunter2-redis@redis:6379/0")

    async def two():
        return 2

    async def healthy():
        return True, True

    async def connected():
        return "ok"

    monkeypatch.setattr(queue, "running_concurrency", two)
    monkeypatch.setattr(queue, "queue_health", healthy)
    monkeypatch.setattr(routes, "_navidrome_state", connected)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def session_dep():
        async with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session] = session_dep
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
    await engine.dispose()


PAGES = ["/settings", *(f"/settings/{p.key}" for p in preferences.PAGES),
         "/settings/advanced/youtube", "/settings/advanced/configuration", "/settings/server/status"]


async def test_no_page_shows_a_password_or_a_key(client) -> None:
    for url in PAGES:
        page = await client.get(url)
        assert page.status_code == 200, url
        assert "hunter2" not in page.text, url
    assert "redis://redis:6379/0" in (await client.get("/settings/advanced/configuration")).text


async def test_ordinary_pages_leave_out_how_it_is_built(client) -> None:
    for page in ("", "/appearance", "/notifications", "/downloads", "/library", "/server", "/about"):
        said = text(await client.get("/settings" + page)).lower()
        for word in ("container", "docker", "environment", "config_overrides", "wrapper", "differs from default"):
            assert word not in said, (page, word)


async def test_every_result_leads_to_something_that_is_there(client) -> None:
    for entry in preferences._entries():
        url, _, anchor = entry.url.partition("#")
        page = await client.get(url)
        assert page.status_code == 200, entry
        assert not anchor or f'id="{anchor}"' in page.text, entry


async def test_a_setting_is_saved_alone_and_answers_with_its_row(client) -> None:
    saved = await client.post("/settings/values/rescan_interval_minutes", data={"value": "1440"})
    assert "Daily" in text(saved) and "<html" not in saved.text
    await client.post("/settings/values/min_bitrate_kbps", data={"value": "custom", "custom": "160"})
    assert (settings.rescan_interval_minutes, settings.min_bitrate_kbps) == (1440, 160)
    assert "160 kbps" in text(await client.get("/settings/library"))


async def test_a_switch_that_is_off_sends_nothing(client) -> None:
    await client.post("/settings/values/lyrics_enabled", data={"value": "true"})
    assert settings.lyrics_enabled is True
    await client.post("/settings/values/lyrics_enabled")
    assert settings.lyrics_enabled is False


async def test_what_cannot_be_saved_says_why(client, monkeypatch) -> None:
    wrong = await client.post("/settings/values/rescan_interval_minutes", data={"value": "custom", "custom": "9999"})
    assert wrong.status_code == 422 and "from 1 to 1440" in wrong.json()["detail"]
    assert (await client.post("/settings/values/navidrome_password", data={"value": "x"})).status_code == 404

    def full(_changes):
        raise OSError("disk full")
    monkeypatch.setattr(routes, "save_config_overrides", full)
    failed = await client.post("/settings/values/lyrics_enabled")
    assert failed.status_code == 500 and "Not saved" in failed.json()["detail"]


async def test_a_restart_is_only_mentioned_while_it_is_needed(client) -> None:
    assert "Restart" in text(await client.post("/settings/values/worker_concurrency", data={"value": "4"}))
    assert "Restart" in text(await client.get("/settings/downloads"))
    assert "Restart" not in text(await client.post("/settings/values/worker_concurrency", data={"value": "2"}))


async def test_resetting_one_and_a_whole_page(client) -> None:
    await client.post("/settings/values/min_bitrate_kbps", data={"value": "320"})
    await client.post("/settings/values/worker_concurrency", data={"value": "4"})
    await client.post("/settings/values/rescan_interval_minutes", data={"value": "60"})
    left = await client.post("/settings/values/min_bitrate_kbps/reset")
    assert "Minimum bitrate" not in text(left) and "Concurrent downloads" in text(left)
    page = await client.post("/settings/downloads/reset")
    assert settings.worker_concurrency == 2 and settings.rescan_interval_minutes == 60
    assert "Automatic library scan" not in text(page)   # that is on the other page
    assert (await client.post("/settings/about/reset")).status_code == 404


async def test_search_keeps_its_address(client) -> None:
    found = await client.get("/settings/search?q=dark&view=library")
    assert found.headers["HX-Replace-Url"] == "/settings/library?q=dark" and "Theme" in text(found)
    cleared = await client.get("/settings/search?q=&root=true&view=appearance")
    assert cleared.headers["HX-Replace-Url"] == "/settings" and "About Audioreap" in text(cleared)


async def test_sign_in_is_stored_for_us_only_and_never_shown(client) -> None:
    path = "/settings/advanced/youtube"
    assert (await client.post(path, data={"cookies": "hello"})).status_code == 422
    saved = await client.post(path, data={"cookies": ".youtube.com\tTRUE\t/\tTRUE\t0\tSID\ttop-secret"})
    file = next(settings.data_dir.rglob("*cookies*"))
    assert "Signed in" in text(saved) and "top-secret" not in saved.text and "top-secret" in file.read_text()
    assert file.stat().st_mode & 0o077 == 0
    assert "top-secret" not in (await client.get(path)).text
    assert "Not signed in" in text(await client.post(path + "/remove")) and not file.exists()


async def test_the_old_addresses_lead_to_the_new(client) -> None:
    assert (await client.get("/admin/config")).headers["location"] == "/settings"
    assert (await client.get("/health")).headers["location"] == "/settings/server"
    assert (await client.get("/settings/nonsense")).status_code == 404


@pytest.mark.parametrize(("status", "body", "state"), [
    (200, {"subsonic-response": {"status": "ok"}}, "ok"),
    (200, {"subsonic-response": {"status": "failed"}}, "refused"),
    (502, {}, "unreachable"),
])
async def test_navidrome_can_answer_and_still_refuse_us(monkeypatch, status, body, state) -> None:
    import httpx

    async def get(*_args, **_kwargs):
        return SimpleNamespace(status_code=status, json=lambda: body)
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    assert await routes._navidrome_state() == state
