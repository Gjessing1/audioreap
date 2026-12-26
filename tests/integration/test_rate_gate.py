"""Keeping YouTube from blocking us: the gate, and what jobs do when it is closed."""
from __future__ import annotations

import time
from datetime import timedelta
from types import SimpleNamespace

import fakeredis
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from service.acquisition import jobs, ratelimit
from service.acquisition.queue import drop_queued, queued_job_ids
from service.acquisition.ratelimit import YtdlpRateGate
from service.acquisition.states import BLOCKED_MESSAGE
from service.config import settings
from service.core.models import TrackCandidate
from service.db.schema import AcquisitionJobRow, AlbumAcquisitionJob, Base
from service.providers import ytdlp

PACE = SimpleNamespace(
    ytdlp_min_download_interval_seconds=30, ytdlp_max_download_interval_seconds=300,
    ytdlp_rate_cooldown_seconds=600, ytdlp_block_cooldown_seconds=3600,
)


class Queue(fakeredis.FakeAsyncRedis):
    """Redis, and what was handed to arq."""

    def __init__(self) -> None:
        super().__init__()
        self.jobs: list[SimpleNamespace] = []

    async def enqueue_job(self, name: str, **kwargs: object) -> None:
        self.jobs.append(SimpleNamespace(name=name, **kwargs))


@pytest.fixture
def redis() -> Queue:
    return Queue()


@pytest.fixture
def gate(redis: Queue) -> YtdlpRateGate:
    return YtdlpRateGate(redis, PACE)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The gate's own idea of now."""
    now = SimpleNamespace(value=time.time())
    monkeypatch.setattr(ratelimit.time, "time", lambda: now.value)
    return now


@pytest.fixture
async def db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ── The gate ───────────────────────────────────────────────────────────────

async def test_downloads_are_spaced_out_irregularly(gate, clock) -> None:
    slots = [await gate.reserve() for _ in range(20)]
    gaps = [b - a for a, b in zip(slots, slots[1:], strict=False)]
    assert slots[0] == pytest.approx(clock.value, abs=0.01)
    assert all(30 * 0.7 - 0.01 <= gap <= 30 * 1.4 + 0.01 for gap in gaps)
    assert len({round(gap, 1) for gap in gaps}) > 5


async def test_a_block_stops_everything_and_doubles_each_time(gate, clock) -> None:
    lengths = []
    for _ in range(7):
        await gate.penalize("block")
        until = await gate.paused_until()
        assert await gate.reserve() >= until - 0.01
        lengths.append(round((until - clock.value) / 3600))
        clock.value = until + 1
        await gate.reward()   # one that went well doesn't make a block forgotten
    assert lengths == [1, 2, 4, 8, 16, 24, 24]


async def test_two_refusals_at_once_are_one_strike(gate, clock) -> None:
    await gate.penalize("throttle")
    await gate.penalize("throttle")
    assert await gate.paused_until() - clock.value == pytest.approx(600, abs=1)


async def test_a_block_during_a_throttle_lengthens_the_pause_and_never_the_reverse(gate, clock) -> None:
    await gate.penalize("throttle")
    await gate.penalize("block")
    await gate.penalize("throttle")
    assert await gate.paused_until() - clock.value == pytest.approx(3600, abs=1)


async def test_success_eases_a_throttle(gate, clock, redis) -> None:
    await gate.penalize("throttle")
    assert float(await redis.get("ar:rl:interval")) == 45
    clock.value += 601
    for _ in range(10):
        await gate.reward()
    assert float(await redis.get("ar:rl:interval")) == 30
    await gate.penalize("throttle")
    assert await gate.paused_until() - clock.value == pytest.approx(600, abs=1)


# ── A download ─────────────────────────────────────────────────────────────

CANDIDATE = TrackCandidate(provider="ytdlp", provider_ref="https://youtu.be/YrTTTxiuER8", title="T", artist="A")


async def _add_job(db, job_id: str = "one", **fields: object) -> None:
    now = jobs._now()
    async with db() as session, session.begin():
        session.add(AcquisitionJobRow(**{
            "id": job_id, "provider": "ytdlp", "provider_ref": CANDIDATE.provider_ref, "state": "queued",
            "candidate_json": CANDIDATE.model_dump_json(), "created_at": now, "updated_at": now, **fields,
        }))


async def _job(db, job_id: str = "one") -> AcquisitionJobRow:
    async with db() as session:
        return await session.get(AcquisitionJobRow, job_id)


async def _run(db, redis: Queue, slot: float | None = None) -> None:
    await jobs.acquire_track(
        {"session_factory": db, "providers": {"ytdlp": object()}, "redis": redis},
        job_id="one", provider_name="ytdlp", provider_ref=CANDIDATE.provider_ref,
        candidate_json=CANDIDATE.model_dump_json(), music_dir="/m", tmp_acquire_dir="/t", slot=slot,
    )


@pytest.fixture
def downloads(db, monkeypatch) -> SimpleNamespace:
    """Stands in for the download: ends in ``outcome``, and counts."""
    fake = SimpleNamespace(count=0, outcome=("needs_review", None))

    async def run_acquisition(**_: object) -> None:
        fake.count += 1
        async with db() as session, session.begin():
            row = await session.get(AcquisitionJobRow, "one")
            row.state, row.error = fake.outcome
            row.failure_class = "transient" if row.state == "failed" else None

    monkeypatch.setattr(jobs, "run_acquisition", run_acquisition)
    return fake


async def test_the_bot_check_pauses_everything_and_the_download_comes_back(db, redis, downloads) -> None:
    await _add_job(db)
    downloads.outcome = ("failed", BLOCKED_MESSAGE)
    await _run(db, redis)

    until = await YtdlpRateGate(redis, settings).paused_until()
    assert until - time.time() == pytest.approx(settings.ytdlp_block_cooldown_seconds, abs=5)
    assert (await _job(db)).state == "queued"
    assert redis.jobs[0].name == "acquire_track"

    # Its next turn: too early, so it goes back to the queue instead of holding the worker.
    await _run(db, redis)
    assert downloads.count == 1
    row = await _job(db)
    assert row.state == "waiting"
    assert "refusing" in row.error
    parked = redis.jobs[1]
    assert parked.slot >= until - 0.01
    assert parked._defer_until.timestamp() == pytest.approx(parked.slot, abs=0.01)


async def test_a_parked_download_keeps_its_slot(db, redis, downloads) -> None:
    await _add_job(db, state="waiting")
    await redis.set("ar:rl:next", time.time() + 5000)   # others are in line behind it
    await _run(db, redis, slot=time.time())
    assert downloads.count == 1


async def test_slots_that_passed_during_a_restart_are_void(db, redis, downloads) -> None:
    await _add_job(db, state="waiting")
    await redis.set("ar:rl:next", time.time() + 5000)
    await _run(db, redis, slot=time.time() - 600)
    assert downloads.count == 0
    assert redis.jobs[0].slot > time.time() + 4000


async def test_a_slot_doesnt_count_when_youtube_refused_meanwhile(db, redis, downloads) -> None:
    await _add_job(db, state="waiting")
    await YtdlpRateGate(redis, settings).penalize("block")
    await _run(db, redis, slot=time.time())
    assert downloads.count == 0


@pytest.mark.parametrize(("seconds", "words"), [
    (40, "1 minute"), (601, "11 minutes"), (3600, "60 minutes"), (7000, "2 hours"),
])
def test_how_long_in_words(seconds: float, words: str) -> None:
    assert jobs._in_words(seconds) == words


# ── The queue ──────────────────────────────────────────────────────────────

async def test_recovery_leaves_downloads_alone_that_are_not_due_yet(db, redis) -> None:
    from service.worker import _recover_stuck_jobs

    long_ago = jobs._now() - timedelta(hours=2)
    for job_id, state in (("parked", "waiting"), ("line", "queued"), ("died", "waiting"), ("lost", "queued")):
        await _add_job(db, job_id, state=state, updated_at=long_ago)
    await redis.zadd("arq:queue", {"acquire:parked:slot1": 1, "acquire:line": 1, "acquire:died": 1})
    await redis.set("arq:in-progress:acquire:died", 1)   # its worker is gone

    await _recover_stuck_jobs(db, redis)
    assert sorted(job.job_id for job in redis.jobs) == ["died", "lost"]
    assert (await _job(db, "parked")).retry_count == 0


async def test_a_job_is_taken_out_of_the_queue_with_all_its_attempts(redis) -> None:
    await redis.zadd("arq:queue", {"acquire:a": 1, "acquire:a:slot1": 2, "acquire:ab": 3, "album:a": 4})
    await drop_queued(redis, "a")
    assert await queued_job_ids(redis) == {"ab"}
    assert await redis.zcard("arq:queue") == 2


# ── An album's sources ─────────────────────────────────────────────────────

async def test_an_album_stops_searching_when_refused_and_goes_on_where_it_was(db, redis, monkeypatch) -> None:
    from service.metadata import musicbrainz

    tracks = [SimpleNamespace(
        recording_id=f"rec-{n}", artist="A", artist_id=None, artist_credit=None, title=f"Song {n}",
        duration_seconds=200, number=n, disc=1) for n in (1, 2, 3)]
    release = SimpleNamespace(
        album_title="Album", release_id="rel", year=2001, tracks=tracks, is_compilation=False,
        artist="A", artist_id=None)
    monkeypatch.setattr(musicbrainz, "get_release_group_tracks", lambda *_: release)
    monkeypatch.setattr(jobs, "_SEARCH_PAUSE_SECONDS", (0, 0))
    async with db() as session, session.begin():
        session.add(AlbumAcquisitionJob(
            id="album", provider="mb", album_ref="rg", state="queued",
            created_at=jobs._now(), updated_at=jobs._now()))

    searched: list[str] = []
    refusing = True

    def search(artist, title, *_, raise_refused=False):
        searched.append(title)
        if refusing and title == "Song 2":
            assert raise_refused
            raise ytdlp.YouTubeRefusedError("HTTP Error 429: Too Many Requests")
        return f"https://youtu.be/{title}", 0.9

    monkeypatch.setattr(ytdlp, "yt_search_best", search)
    request = {"album_job_id": "album", "release_group_id": "rg", "artist_name": "A",
               "music_dir": "/m", "tmp_acquire_dir": "/t"}
    ctx = {"session_factory": db, "redis": redis}

    await jobs.acquire_album_from_mb(ctx, **request)
    assert searched == ["Song 1", "Song 2"]
    [later] = redis.jobs
    assert later.name == "acquire_album_from_mb"
    assert later._defer_by.total_seconds() >= settings.ytdlp_rate_cooldown_seconds
    assert later.sources == {"1-1": "https://youtu.be/Song 1"}

    # Still paused: not one search.
    redis.jobs.clear()
    await jobs.acquire_album_from_mb(ctx, **request, sources=later.sources)
    assert len(searched) == 2
    assert [job.name for job in redis.jobs] == ["acquire_album_from_mb"]

    redis.jobs.clear()
    refusing = False
    await redis.delete("ar:rl:cooldown")
    await jobs.acquire_album_from_mb(ctx, **request, sources=later.sources)
    assert searched[2:] == ["Song 2", "Song 3"]
    assert [job.name for job in redis.jobs] == ["acquire_track"] * 3
    gap = settings.ytdlp_min_download_interval_seconds
    assert [job._defer_by.total_seconds() for job in redis.jobs] == [0, gap, 2 * gap]
