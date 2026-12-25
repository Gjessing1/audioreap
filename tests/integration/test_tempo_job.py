"""Library maintenance → Detect tempo: every track without a BPM gets one, the others are left alone."""
from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from service.acquisition.jobs import detect_missing_tempo
from service.config import settings
from service.db.schema import Artist, Base, Track, TrackFile
from service.library import maintenance, tempo
from service.library.tagger import read_tags, write_tags


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def test_only_what_has_no_tempo_is_measured(sessions, tmp_path, monkeypatch, fixture_audio_dir: Path) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    scan = AsyncMock()
    monkeypatch.setattr("service.navidrome.client.trigger_scan", scan)
    files = {name: tmp_path / f"{name}.wav" for name in ("new", "known", "unclear", "gone")}
    async with sessions() as session, session.begin():
        now = datetime(2026, 1, 1)
        session.add(Artist(id="a", name="A", created_at=now, updated_at=now))
        for name, path in files.items():
            session.add(Track(id=name, title=name, artist_id="a", created_at=now, updated_at=now))
            session.add(TrackFile(track_id=name, path=str(path), codec="pcm", container="wav", created_at=now))
            if name != "gone":
                shutil.copy(fixture_audio_dir / "tone_1s.wav", path)
                write_tags(path, title=name)
    write_tags(files["known"], bpm=90)
    looked_at: list[float] = []
    monkeypatch.setattr(tempo, "_decode", lambda path, start: path.stem)
    monkeypatch.setattr(tempo, "estimate", lambda stem: looked_at.append(stem) or (124 if stem == "new" else None))

    await detect_missing_tempo({"session_factory": sessions})

    assert sorted(looked_at) == ["new", "unclear"]
    assert [read_tags(files[name]).bpm for name in ("new", "known", "unclear")] == [124, 90, None]
    assert (await maintenance.view("tempo"))["summary"] == "BPM added to 1 track, 1 without a clear beat"
    scan.assert_awaited_once()

    # Nothing new to say is no reason to have Navidrome look.
    await detect_missing_tempo({"session_factory": sessions})
    scan.assert_awaited_once()
