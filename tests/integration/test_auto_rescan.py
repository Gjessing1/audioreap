"""The scan the worker does by itself. It used to throw away what it found."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from service import worker
from service.config import settings
from service.db.schema import Artist, Base
from service.index.scanner import ScanResult
from service.library import maintenance


@pytest.fixture
async def sessions(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "rescan_interval_minutes", 60)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/db.sqlite")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    redis = AsyncMock()
    redis.get.return_value = None
    monkeypatch.setattr("redis.asyncio.from_url", lambda *_a, **_k: redis)
    monkeypatch.setattr("service.navidrome.client.trigger_scan", AsyncMock())
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def test_what_it_finds_is_kept_and_recorded(sessions, monkeypatch) -> None:
    from service.index.scanner import upsert_artist

    async def scan(session, _folder, *, incremental=False):
        assert incremental   # a scan nobody asked for never forgets files
        await upsert_artist(session, "Neil Young")
        return ScanResult(added=3)
    monkeypatch.setattr("service.index.scanner.scan", scan)
    await worker.auto_rescan({"session_factory": sessions})
    async with sessions() as session:
        assert (await session.execute(select(Artist.name))).scalars().all() == ["Neil Young"]
    record = await maintenance.view("rescan")
    assert record["state"] == "done" and record["summary"] == "3 added" and record["last_ok"]


async def test_a_scan_that_fails_is_said(sessions, monkeypatch) -> None:
    monkeypatch.setattr("service.index.scanner.scan", AsyncMock(side_effect=OSError("no such folder")))
    await worker.auto_rescan({"session_factory": sessions})
    record = await maintenance.view("rescan")
    assert record["state"] == "failed" and "no such folder" in record["summary"]
